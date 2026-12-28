"""字幕管线引擎：ffmpeg 双路输出 + VAD + ASR + 批量翻译 + SRT 注入。无 GUI 依赖。"""

import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from core import config
from core.hls_reader import HlsFeeder
from core.sources import is_hls_url, resolve_live_detail
from core.transport import TcpBridge
from test_asr import build_recognizer
from test_vad_asr import make_vad

ROOT = Path(__file__).parent.parent
SRT_PATH = ROOT / "assets" / "live.srt"
_SRT_LOCK = threading.Lock()

SYSTEM = (
    "你是直播字幕翻译。把用户给的外语字幕翻译成简体中文，口语化、简洁，"
    "只输出译文，不要任何解释。专有名词保留原文或用常见译名。"
    "如给出【前文】【后文】，仅作上下文参考，只翻译【待翻译】部分，译文不要包含前后文内容。"
)
BATCH_SYSTEM = (
    "你是直播字幕翻译。用户给出若干编号的外语字幕片段，逐段翻译成简体中文，"
    "口语化、简洁，专有名词保留原文或用常见译名。"
    "每段可能附【前文】【后文】作上下文参考，只翻译【待翻译】部分，译文不要包含前后文内容。"
    '只输出 JSON 对象 {"translations": ["译文1", "译文2"]}，'
    "数组长度与输入段数严格一致，每段独立翻译，不要合并。"
)


def _yt_video_id(url):
    from urllib.parse import urlparse, parse_qs

    try:
        p = urlparse(url)
        if "youtu.be" in p.netloc:
            vid = p.path.strip("/").split("/")[0]
            if len(vid) == 11:
                return vid
        q = parse_qs(p.query)
        if q.get("v") and len(q["v"][0]) == 11:
            return q["v"][0]
        parts = [x for x in p.path.split("/") if x]
        for i, seg in enumerate(parts):
            if seg in ("live", "shorts", "embed") and i + 1 < len(parts) and len(parts[i + 1]) == 11:
                return parts[i + 1]
    except Exception:
        pass
    m = re.search(r"(?:v=|youtu\.be/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def srt_ts(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


class Translator:
    def __init__(self, model=None, cfg=None):
        import httpx

        cfg = cfg if cfg is not None else config.load()
        if not cfg.get("api_base_url") or not cfg.get("api_key"):
            imp = config.import_from_pi()
            if imp:
                cfg.update(imp)
                config.save(cfg)
            else:
                raise RuntimeError(
                    f"未配置翻译 API。请编辑 {config.config_path()} 填写 "
                    "api_base_url / api_key / model（详见 README），或在 GUI 设置中配置。"
                )
        self.url = cfg["api_base_url"].rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": "Bearer " + cfg["api_key"]}
        self.model = model or cfg.get("model") or "deepseek-flash"
        self.client = httpx.Client(timeout=60)
        self.context = []

    def translate(self, text):
        return self.translate_batch([(text, "", "")])[0]

    def translate_batch(self, items):
        texts = [it[0] for it in items]
        messages = [{"role": "system", "content": BATCH_SYSTEM if len(items) > 1 else SYSTEM}]
        for src, dst in self.context[-2:]:
            messages.append({"role": "user", "content": src})
            messages.append({"role": "assistant", "content": dst})

        def fmt(i, text, left, right):
            s = f"{i}. " if len(items) > 1 else ""
            if left:
                s += f"【前文】{left}\n"
            s += f"【待翻译】{text}"
            if right:
                s += f"\n【后文】{right}"
            return s

        user = "\n\n".join(fmt(i + 1, t, l, r) for i, (t, l, r) in enumerate(items))
        messages.append({"role": "user", "content": user})
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": 1024,
            "stream": False,
            "thinking": {"type": "disabled"},
        }
        if len(items) > 1:
            body["response_format"] = {"type": "json_object"}
        r = self.client.post(self.url, json=body, headers=self.headers)
        r.raise_for_status()
        out = (r.json()["choices"][0]["message"].get("content") or "").strip()
        if len(texts) == 1:
            results = [out]
        else:
            results = self._parse_batch(out, len(texts))
            if results is None:
                with open(ROOT / "assets" / "mt_debug.log", "a") as f:
                    f.write(f"--- n={len(texts)}\n{out}\n")
                results = [self.translate(t) for t in texts]
        self.context.append((user, " ".join(results)))
        return results

    @staticmethod
    def _parse_batch(out, n):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", out.strip())
        try:
            obj = json.loads(cleaned)
            arr = obj.get("translations") if isinstance(obj, dict) else obj
            if isinstance(arr, list) and len(arr) == n and all(str(x).strip() for x in arr):
                return [str(x).strip() for x in arr]
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        try:
            obj = json.loads(cleaned.replace("])", "]}"))
            arr = obj.get("translations") if isinstance(obj, dict) else obj
            if isinstance(arr, list) and len(arr) == n and all(str(x).strip() for x in arr):
                return [str(x).strip() for x in arr]
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', cleaned)
        quoted = [q for q in quoted if q != "translations"]
        if len(quoted) == n and all(q.strip() for q in quoted):
            return [q.strip() for q in quoted]
        parts = [p.strip() for p in cleaned.split("|||")]
        if len(parts) == n and all(parts):
            return parts
        lines = [re.sub(r"^\d+[.、]\s*", "", l).strip() for l in cleaned.splitlines() if l.strip()]
        if len(lines) == n:
            return lines
        parts = re.split(r"(?<=[。！？!?…])\s+", cleaned)
        parts = [re.sub(r"^\d+[.、]\s*", "", p).strip() for p in parts if p.strip()]
        if len(parts) == n:
            return parts
        return None

    def warmup(self):
        try:
            self.client.post(
                self.url,
                json={
                    "model": self.model,
                    "messages": [{"role": "user", "content": "回复：好"}],
                    "max_tokens": 8,
                    "thinking": {"type": "disabled"},
                },
                headers=self.headers,
            )
        except Exception:
            pass


class Pipeline:
    def __init__(self, args, player, log=print):
        self.args = args
        self.player = player
        self.log = log
        self.translator = Translator(args.model)
        self.asr_queue = queue.Queue(maxsize=8)
        self.mt_queue = queue.Queue(maxsize=8)
        self.events = []
        self.offset = args.offset
        self.t0 = None
        self.unpaused = False
        self.finished = threading.Event()
        self.stop_event = threading.Event()
        self.pause_until = None
        self.pause_start = None
        self.sub_added = False
        self.last_tail = ""
        self.audio_fed = 0.0
        self.lock = threading.Lock()
        self.stats = {"segments": 0, "late": 0, "asr": 0.0, "mt": 0.0, "stalls": 0}
        self.error = None
        self.feeder = None
        self.chat_client = None
        self.t_unpause = None
        self._guard_paused = False
        self._guard_deadline = 0.0
        self._last_guard = 0.0
        self._height_switch_lock = threading.Lock()

    def _wake_workers(self):
        for q in (self.asr_queue, self.mt_queue):
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def request_stop(self):
        self.stop_event.set()
        self._wake_workers()
        if self.chat_client is not None:
            self.chat_client.stop()
        self.player.stop()

    def _buffer_guard_tick(self):
        if self.args.local or self.feeder is None or not self.unpaused or self.stop_event.is_set():
            return
        if not config.load().get("buffer_guard", True):
            return
        now = time.time()
        if self._guard_paused and self.stop_event.is_set():
            self._guard_paused = False
            return
        cd = self.player.cache_duration()
        pfc = self.player.paused_for_cache() if hasattr(self.player, "paused_for_cache") else False
        if self._guard_paused:
            if (isinstance(cd, (int, float)) and cd >= 6.0 and not pfc) or now >= self._guard_deadline:
                try:
                    self.player.set_pause(False)
                except Exception:
                    pass
                self._guard_paused = False
                self.log("🛡 护底完成，恢复连续播放")
            return
        # 只在 mpv 未自行进入饿停(pfc=0)但缓存贴地（<2.2s）时介入；20s 冷却，单次最多 6s，开播前 8s 不触发
        if (
            not pfc and isinstance(cd, (int, float)) and cd < 2.2
            and now - self._last_guard > 20.0 and (now - (self.t_unpause or now)) > 8.0
        ):
            try:
                self.player.set_pause(True)
            except Exception:
                return
            self._guard_paused = True
            self._guard_deadline = now + 6.0
            self._last_guard = now
            self.log("🛡 缓存偏薄（<2.2s），做一次简短护底缓冲避免连续微卡…")

    def program_time_now(self):
        if not self.unpaused or self.feeder is None or not self.feeder.pdt_origin:
            return None
        try:
            pos = self.player.time_pos()
        except Exception:
            return None
        if pos is None:
            return None
        return self.feeder.pdt_origin + float(pos)

    def switch_resolution(self, height):
        """热切换清晰度：仅替换 HlsFeeder 尚未下载的后续分片源，不重开播放器。"""
        with self._height_switch_lock:
            if self.args.local or self.feeder is None or self.stop_event.is_set():
                self.log("当前不是正在播放的直播 HLS，清晰度已保存、将在下次开播时生效")
                return False
            try:
                from core.sources import resolve_hls_variant

                new_m3u8, new_hdrs, actual_h, fps = resolve_hls_variant(self.args.url, int(height), log=self.log)
                if self.stop_event.is_set() or self.feeder is None:
                    return False
                self.feeder.switch_variant(new_m3u8, new_hdrs, log=self.log)
                self.args.height = int(height)
                self.log(f"✔ 清晰度已热切换为 {actual_h}p（新拉取的片段生效，已缓冲内容保持原清晰度）")
                return True
            except Exception as e:
                self.log(f"!! 清晰度切换失败（不影响当前播放）: {e}")
                return False

    def chat_delay_estimate(self):
        pt = self.program_time_now()
        if pt is None:
            return None
        lag = time.time() - pt
        return lag if 0 <= lag <= 600 else None

    def poll_chat(self, max_items=60):
        if self.chat_client is None or not self.unpaused or self.stop_event.is_set():
            return []
        pt = self.program_time_now()
        if pt is None:
            pt = time.time() - (getattr(self.args, "delay", 9.0) + 12.0)
        return self.chat_client.pop_due(pt, max_items=max_items)

    def mpv_time_now(self):
        if not self.unpaused:
            return 0.0
        try:
            p = self.player.time_pos()
            if p is not None:
                return float(p)
        except Exception:
            pass
        return None

    def stall(self, seconds):
        self.stats["stalls"] += 1
        self.log(f"⏸ 自适应延迟：暂停 {seconds:.1f}s 等翻译追上")
        self.pause_start = time.time()
        self.pause_until = self.pause_start + seconds
        try:
            self.player.set_pause(True)
        except Exception:
            return
        threading.Timer(seconds, self._resume).start()

    def _resume(self):
        self.pause_until = None
        try:
            self.player.set_pause(False)
        except Exception:
            pass

    def _event_body(self, ev):
        mode = getattr(self.args, "sub_mode", "bilingual")
        _, _, zh, jp = ev[0], ev[1], ev[2], ev[3]
        if mode == "original":
            return jp
        if mode == "translation":
            return zh or ""
        return f"{zh}\n{{\\fs30\\c&HBBBBBB&}}{jp}" if zh else jp

    def write_srt(self):
        # 只写磁盘 SRT 供外部查看，不再触发 mpv 字幕轨 reload（reload 会触发 demuxer cascade seek 造成卡顿）
        try:
            with self.lock:
                lines = []
                idx = 0
                for ev in sorted(self.events, key=lambda e: e[0]):
                    body = self._event_body(ev)
                    if not body:
                        continue
                    idx += 1
                    lines.append(f"{idx}\n{srt_ts(ev[0])} --> {srt_ts(ev[1])}\n{body}\n\n")
                data = "".join(lines)
            with _SRT_LOCK:
                if self.stop_event.is_set():
                    return
                tmp = SRT_PATH.with_name(f".live-{os.getpid()}-{id(self):x}.tmp")
                tmp.write_text(data)
                tmp.replace(SRT_PATH)
        except Exception as e:
            now = time.time()
            if now - getattr(self, "_last_srt_err", 0) > 30:
                self._last_srt_err = now
                self.log(f"!! 字幕文件写入异常（已忽略，不影响识别/播放）: {e}")

    @staticmethod
    def _ass_escape(s):
        return s.replace("{", "｛").replace("}", "｝").replace("\n", "\\N")

    @staticmethod
    def _wrap_disp_width(text, max_units):
        out = []
        for para in text.splitlines() or [""]:
            cur = []
            units = 0
            for ch in para:
                u = 2 if ord(ch) > 0x2E7F else 1
                if units + u > max_units and cur:
                    out.append("".join(cur))
                    cur = []
                    units = 0
                cur.append(ch)
                units += u
            if cur or not out:
                out.append("".join(cur))
        return out

    def _osd_ass_text(self, ev):
        mode = getattr(self.args, "sub_mode", "bilingual")
        zh, jp = ev[2], ev[3]
        prefix = "{\\an2\\pos(640,662)\\bord2\\shad1\\c&HFFFFFF&\\3c&H000000&\\fs44}"
        small = "{\\fs30\\c&HBBBBBB&}"

        def esc_lines(lines):
            return "\\N".join(self._ass_escape(x) for x in lines)

        if mode == "translation":
            return prefix + esc_lines(self._wrap_disp_width(zh, 46)) if zh else ""
        if mode == "original":
            return prefix + esc_lines(self._wrap_disp_width(jp, 64))
        if zh:
            zh_txt = esc_lines(self._wrap_disp_width(zh, 46))
            jp_txt = esc_lines(self._wrap_disp_width(jp, 66)[:2])
            return f"{prefix}{zh_txt}\\N{small}{jp_txt}"
        return prefix + esc_lines(self._wrap_disp_width(jp, 64))

    def osd_loop(self):
        last_shown = None
        while not self.stop_event.is_set():
            now = self.mpv_time_now() if self.unpaused else None
            ass = ""
            if now is not None:
                with self.lock:
                    for ev in self.events:
                        if ev[0] <= now <= ev[1]:
                            ass = self._osd_ass_text(ev)
            if ass != last_shown and hasattr(self.player, "osd_overlay"):
                self.player.osd_overlay(ass)
                last_shown = ass
            self.stop_event.wait(0.08)
        if hasattr(self.player, "clear_overlay"):
            self.player.clear_overlay()

    def audio_reader(self, proc, bridge):
        try:
            stream = bridge.accept_pcm() if bridge else proc.stdout
            self._audio_reader(stream)
            if bridge:
                stream.close()
        except Exception as e:
            self.log(f"!! 音频读取异常: {e}")
            try:
                self.asr_queue.put_nowait(None)
            except queue.Full:
                pass

    def _audio_reader(self, stream):
        import wave

        vad = make_vad(max_speech=self.args.max_speech, min_silence=0.45)
        window = 512
        carry = np.zeros(0, dtype=np.float32)
        total_fed = 0
        fed_since_hard = 0
        vad_base = 0
        hard_limit = int(self.args.max_speech * 16000)
        cap = wave.open(str(ROOT / "assets" / "capture.wav"), "wb")
        cap.setnchannels(1)
        cap.setsampwidth(2)
        cap.setframerate(16000)
        while True:
            if self.stop_event.is_set():
                break
            raw = stream.read(window * 2)
            if not raw:
                break
            if self.t0 is None:
                self.t0 = time.time()
            cap.writeframes(raw)
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            buf = np.concatenate([carry, samples])
            n = len(buf) // window * window
            for i in range(0, n, window):
                vad.accept_waveform(buf[i : i + window])
            carry = buf[n:]
            total_fed += n
            fed_since_hard += n
            self.audio_fed += n / 16000
            self.drain_vad(vad, vad_base)
            if fed_since_hard >= hard_limit:
                cs = vad.current_segment
                if cs is not None and len(cs.samples) >= 3200:
                    self.enqueue_chunks((vad_base + cs.start) / 16000, np.array(cs.samples, dtype=np.float32))
                vad.reset()
                vad_base = total_fed
                fed_since_hard = 0
        vad.flush()
        self.drain_vad(vad, vad_base)
        cap.close()
        try:
            self.asr_queue.put_nowait(None)
        except queue.Full:
            pass

    def drain_vad(self, vad, base):
        while not vad.empty():
            seg = vad.front
            start = (base + seg.start) / 16000
            samples = np.array(seg.samples, dtype=np.float32)
            vad.pop()
            if len(samples) < 16000 * 0.2:
                continue
            self.enqueue_chunks(start, samples)

    def enqueue_chunks(self, start, samples):
        chunk = int(self.args.max_speech * 16000)
        for i in range(0, len(samples), chunk):
            piece = samples[i : i + chunk]
            if len(piece) < 16000 * 0.2:
                break
            try:
                self.asr_queue.put((start + i / 16000, piece), timeout=1)
            except queue.Full:
                self.log("!! ASR 队列满，丢弃一段")

    def asr_worker(self):
        try:
            os.setpriority(os.PRIO_PROCESS, 0, 10)
        except OSError:
            pass
        try:
            rec = build_recognizer()
            warm = rec.create_stream()
            warm.accept_waveform(16000, np.zeros(16000, dtype=np.float32))
            rec.decode_stream(warm)
        except Exception as e:
            self.error = f"ASR 模型加载失败: {e}"
            self.log(f"!! {self.error}")
            self.stop_event.set()
            try:
                self.mt_queue.put_nowait(None)
            except queue.Full:
                pass
            return
        while not self.stop_event.is_set():
            item = self.asr_queue.get()
            if item is None or self.stop_event.is_set():
                break
            start, samples = item
            t = time.perf_counter()
            try:
                stream = rec.create_stream()
                stream.accept_waveform(16000, samples)
                rec.decode_stream(stream)
                text = stream.result.text.strip()
            except Exception as e:
                self.log(f"!! ASR 解码异常，跳过: {e}")
                continue
            elapsed = time.perf_counter() - t
            if "<asr_text>" in text:
                text = text.split("<asr_text>")[-1].strip()
            text = re.sub(r"^language\s+\S+\s*", "", text).strip()
            if not text:
                self.log("[drop] ASR 空结果")
                continue
            has_kana = re.search(r"[぀-ヿ]", text)
            has_cjk = re.search(r"[一-鿿]", text)
            if not has_kana and has_cjk and len(text) > 4:
                self.log(f"[drop] 疑似中文误识别: {text}")
                continue
            end = start + len(samples) / 16000
            self.stats["asr"] += elapsed
            self.log(f"[ASR {elapsed:5.2f}s] {text}")
            try:
                self.add_event(start, end, "", text)
                self.stats["segments"] += 1
                self.write_srt()
            except Exception as e:
                self.log(f"!! 字幕事件写入异常，跳过: {e}")
            if self.args.raw:
                continue
            try:
                self.mt_queue.put((start, end, text), timeout=1)
            except queue.Full:
                self.log("!! 翻译队列满，丢弃一句")
        try:
            self.mt_queue.put_nowait(None)
        except queue.Full:
            pass

    def mt_worker(self):
        try:
            done = False
            while not done and not self.stop_event.is_set():
                item = self.mt_queue.get()
                if item is None or self.stop_event.is_set():
                    break
                batch = [item]
                deadline = time.time() + self.args.batch_wait
                while len(batch) < self.args.batch_size:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    try:
                        nxt = self.mt_queue.get(timeout=remaining)
                    except queue.Empty:
                        break
                    if nxt is None:
                        done = True
                        break
                    batch.append(nxt)
                if self.stop_event.is_set():
                    break
                t = time.perf_counter()
                items = []
                prev_tail = self.last_tail
                for i, (start, end, text) in enumerate(batch):
                    right = batch[i + 1][2][:15] if i + 1 < len(batch) else ""
                    items.append((text, prev_tail, right))
                    prev_tail = text[-15:]
                try:
                    zhs = self.translator.translate_batch(items)
                except Exception as e:
                    self.log(f"!! 翻译失败: {e}")
                    zhs = [x[2] for x in batch]
                self.last_tail = batch[-1][2][-15:]
                elapsed = time.perf_counter() - t
                self.stats["mt"] += elapsed
                self.log(f"[MT {elapsed:5.2f}s x{len(batch)}]")
                for (start, end, text), zh in zip(batch, zhs):
                    if not zh:
                        zh = text
                    self.log(f"  [{start:6.2f}-{end:6.2f}] {zh}")
                    self.fill_translation(start, zh)
                self.write_srt()
        finally:
            self.finished.set()

    def add_event(self, start, end, zh, jp):
        off = self.offset
        a = start + off
        b = end + off + 0.3
        now = self.mpv_time_now()
        if now is not None and a < now - 0.5:
            late_by = now - a
            self.stats["late"] += 1
            if self.args.stall and late_by > 1.0 and self.pause_until is None:
                self.stall(min(late_by + 1.5, 8.0))
            else:
                a = max(a, (now or 0) + 0.1)
                b = max(b, a + max(2.0, end - start))
        with self.lock:
            cutoff = (now or 0.0) - 30.0
            self.events = [ev for ev in self.events if ev[1] >= cutoff][-500:]
            for ev in self.events:
                if ev[0] < a and ev[1] > a:
                    ev[1] = max(ev[0] + 0.5, a)
            b = max(b, a + 1.0)
            self.events.append([a, b, zh, jp, start, end])

    def fill_translation(self, raw_start, zh):
        now = self.mpv_time_now()
        with self.lock:
            for ev in self.events:
                if abs(ev[4] - raw_start) < 0.01:
                    if now is not None and ev[1] < now:
                        break
                    ev[2] = zh
                    break

    def run(self):
        args = self.args
        SRT_PATH.parent.mkdir(exist_ok=True)
        SRT_PATH.write_text("")
        self.ff_log = open(ROOT / "assets" / "ffmpeg.log", "w")
        bridge = None
        ff_proc = None
        feeder = None
        try:
            if args.local:
                media = str(Path(args.local).resolve())
                ffmpeg_cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin",
                    "-re", "-i", media,
                    "-vn", "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
                ]
                ff_proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=self.ff_log)
                self.player.start(media)
            else:
                self.log("解析直播流地址...")
                yt_vid = _yt_video_id(args.url)
                if yt_vid:
                    try:
                        from core.youtube_chat import YouTubeChat

                        self.chat_client = YouTubeChat(yt_vid, log=self.log)
                        self.chat_client.start()
                        self.log("YouTube 实时聊天已启动（弹幕随视频延迟同步，仅原文不翻译）")
                    except Exception as e:
                        self.log(f"!! 聊天室初始化异常（不影响播放）: {e}")
                        self.chat_client = None
                urls, inputs, headers_list = resolve_live_detail(args.url, args.height, log=self.log)
                bridge = TcpBridge()
                vi, ai = ("0", "0") if len(urls) == 1 else ("0", "1")
                if len(urls) == 1 and is_hls_url(urls[0]):
                    fast_start = bool(config.load().get("fast_start", True))
                    backlog_secs = min(22.0, max(6.0, float(args.delay) + 4.0)) if fast_start else None
                    feeder = HlsFeeder(
                        urls[0], headers=headers_list[0], log=self.log, start_backlog_secs=backlog_secs
                    )
                    self.feeder = feeder
                    feeder.start()
                    self.log(f"HLS 并发预拉已启动（worker={feeder.workers}，超时重下 {feeder.seg_timeout}s）")
                    input_part = ["-f", "mpegts", "-i", feeder.tcp_url()]
                else:
                    input_part = inputs
                ffmpeg_cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
                    *input_part,
                    "-map", f"{vi}:v", "-c:v", "copy",
                    "-map", f"{ai}:a", "-c:a", "aac", "-b:a", "128k",
                    "-f", "matroska", "-flush_packets", "1", bridge.ffmpeg_url(bridge.av_port),
                    "-map", f"{ai}:a", "-af", "aresample=async=1000:first_pts=0",
                    "-f", "s16le", "-ar", "16000", "-ac", "1", bridge.ffmpeg_url(bridge.pcm_port),
                ]
                ff_env = None
                proxy = config.get_proxy()
                if proxy:
                    ff_env = dict(os.environ, http_proxy=proxy, https_proxy=proxy, no_proxy="127.0.0.1,localhost")
                ff_proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.DEVNULL, stderr=self.ff_log, env=ff_env)
                if getattr(self.player, "embedded", False):
                    sock = bridge.accept_av()
                    self.player.start(f"fd://{sock.fileno()}")
                else:
                    self.player.start("-", bridge)

            self.offset = 0.0 if args.local else args.offset
            threading.Thread(target=self.translator.warmup, daemon=True).start()
            threading.Thread(target=self.audio_reader, args=(ff_proc, bridge), daemon=True).start()
            threading.Thread(target=self.asr_worker, daemon=True).start()
            threading.Thread(target=self.mt_worker, daemon=True).start()
            threading.Thread(target=self.osd_loop, name="Pipeline.osd_loop", daemon=True).start()

            while self.t0 is None:
                if self.stop_event.is_set():
                    return
                if ff_proc.poll() is not None:
                    self.error = "ffmpeg 启动失败，见 assets/ffmpeg.log"
                    self.log("!! " + self.error)
                    return
                if not self.player.alive():
                    self.error = "播放器启动失败，见 assets/mpv.log"
                    self.log("!! " + self.error)
                    return
                self.stop_event.wait(0.1)

            fast_start = bool(config.load().get("fast_start", True)) and not args.local
            reason = "固定等待"
            t_wait0 = time.time()
            if fast_start:
                target_cd = max(8.0, float(args.delay))
                hard_cap = max(float(args.delay) * 1.5, float(args.delay) + 4.0)
                reason = f"媒体缓存达标({target_cd:.0f}s)"
                while True:
                    if self.stop_event.is_set():
                        return
                    if not self.player.alive():
                        self.error = "播放器在缓冲阶段退出"
                        self.log("!! " + self.error)
                        return
                    if ff_proc.poll() is not None:
                        self.error = "ffmpeg 在缓冲阶段退出"
                        self.log("!! " + self.error)
                        return
                    elapsed_w = time.time() - t_wait0
                    cd_now = self.player.cache_duration()
                    if isinstance(cd_now, (int, float)) and cd_now >= target_cd and elapsed_w >= 1.5:
                        break
                    if elapsed_w >= hard_cap:
                        reason = f"预热兜底上限 {hard_cap:.1f}s"
                        break
                    self.stop_event.wait(0.15)
            else:
                deadline = self.t0 + args.delay
                while time.time() < deadline:
                    if self.stop_event.is_set():
                        return
                    if not self.player.alive():
                        self.error = "播放器在缓冲阶段退出"
                        self.log("!! " + self.error)
                        return
                    self.stop_event.wait(0.2)
            try:
                self.player.set_pause(False)
            except Exception as e:
                self.error = f"播放器控制失败: {e}"
                self.log("!! " + self.error)
                return
            self.unpaused = True
            self.t_unpause = time.time()
            cd = self.player.cache_duration()
            cd_s = f"{cd:.1f}s" if isinstance(cd, (int, float)) else "?"
            warmup_s = time.time() - self.t0
            self.log(f"▶ 开始播放（首帧后预热 {warmup_s:.1f}s [{reason}]，实际已缓存媒体 {cd_s}，设定延迟 {args.delay}s）")

            start_wall = time.time()
            last_dbg = 0.0
            while not self.finished.is_set() and self.player.alive() and not self.stop_event.is_set():
                if args.duration and time.time() - start_wall > args.duration:
                    self.log(f"⏹ 达到测试时长 {args.duration}s，停止")
                    break
                if self.unpaused and time.time() - last_dbg > 15:
                    last_dbg = time.time()
                    cd = self.player.cache_duration()
                    cd_s = f"{cd:.1f}s" if isinstance(cd, (int, float)) else "?"
                    self.log(f"[sync] pos={self.player.time_pos()} 缓存={cd_s} audio_fed={self.audio_fed:.1f}")
                if ff_proc.poll() is not None:
                    self.log(f"[exit] ffmpeg 退出 code={ff_proc.returncode}")
                    break
                self._buffer_guard_tick()
                self.stop_event.wait(0.5)
            if not self.stop_event.is_set():
                if not self.player.alive():
                    self.finished.wait(timeout=10)
                deadline = time.time() + args.delay + 30
                while self.player.alive() and not self.stop_event.is_set() and time.time() < deadline:
                    if self.player.eof_reached():
                        break
                    time.sleep(0.5)
                if not self.stop_event.is_set():
                    time.sleep(1.5)
        except Exception as e:
            self.error = str(e)
            self.log(f"!! 管线异常: {e}")
        finally:
            self.stop_event.set()
            self._guard_paused = False
            self._wake_workers()
            if ff_proc is not None:
                try:
                    ff_proc.kill()
                    ff_proc.wait(timeout=3)
                except Exception:
                    pass
            if self.chat_client is not None:
                self.chat_client.stop()
            if hasattr(self.player, "clear_overlay"):
                self.player.clear_overlay()
            self.player.stop()
            if feeder is not None:
                feeder.stop()
            if bridge is not None:
                bridge.close()
            if getattr(self, "ff_log", None) is not None:
                try:
                    self.ff_log.close()
                except OSError:
                    pass
            self.finished.set()
            s = self.stats
            n = max(1, s["segments"])
            self.log(
                f"统计: {s['segments']} 句, 迟到 {s['late']} 句, "
                f"平均ASR {s['asr']/n:.2f}s, 平均翻译 {s['mt']/n:.2f}s"
            )