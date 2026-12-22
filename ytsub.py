#!/bin/sh
"exec" "$(dirname $0)/.venv/bin/python" "$0" "$@"
"""ytsub: YouTube/本地视频 延迟播放 + 本地ASR + LLM整句翻译字幕.

用法:
  .venv/bin/python ytsub.py <直播URL> [--delay 8.5] [--height 360] [--offset 0]
  .venv/bin/python ytsub.py --local assets/bili_test.wav [--delay 8]

环境准备:
  uv venv --python 3.12 .venv
  uv pip install --python .venv/bin/python -r requirements.txt
  mkdir -p assets && curl -sL -o assets/silero_vad.onnx \
    https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx
  ASR 模型复用 fcitx5-vinput 已下载的 Qwen3-ASR 0.6B INT8
  (~/.local/share/vinput/models/sherpa-onnx/qwen3-asr-0.6b-int8)。
  翻译 API 从 ~/.pi/agent/models.json 的 ustc provider 读取，
  token 走环境变量 DEEPSEEK_USTC_KEY。系统需 mpv / yt-dlp / ffmpeg。
"""

import argparse
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sherpa_onnx

from core import config
from core.transport import TcpBridge
from test_asr import build_recognizer
from test_vad_asr import make_vad

ROOT = Path(__file__).parent
SRT_PATH = ROOT / "assets" / "live.srt"
SOCK_PATH = "/tmp/ytsub-mpv.sock"
_venv_ytdlp = Path(sys.executable).parent / "yt-dlp"
YTDLP = str(_venv_ytdlp) if _venv_ytdlp.exists() else "yt-dlp"
YTDLP_EXTRA = ["--remote-components", "ejs:github"] if _venv_ytdlp.exists() else []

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


def srt_ts(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


class MpvIPC:
    def __init__(self, path):
        self.path = path
        self.sock = None
        self.lock = threading.Lock()
        self._rid = 0

    def connect(self, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self.path)
                s.settimeout(3)
                self.sock = s
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("mpv IPC 连接超时")

    def cmd(self, *args):
        with self.lock:
            self._rid += 1
            rid = self._rid
            self.sock.sendall(
                (json.dumps({"command": list(args), "request_id": rid}) + "\n").encode()
            )
            buf = b""
            while True:
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if d.get("request_id") == rid and "error" in d:
                        return d
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise RuntimeError("mpv IPC 断开")
                buf += chunk

    def get(self, prop):
        r = self.cmd("get_property", prop)
        return r.get("data") if r.get("error") == "success" else None


class Translator:
    def __init__(self, model=None, cfg=None):
        import httpx

        cfg = cfg if cfg is not None else config.load()
        if not cfg.get("api_base_url") or not cfg.get("api_key"):
            imp = config.import_from_pi()
            if imp:
                cfg.update(imp)
                config.save(cfg)
                print(f"已从 pi 配置一次性迁移 API 设置到 {config.config_path()}", flush=True)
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
                print("!! 批量解析失败，逐句重试", flush=True)
                with open(ROOT / "assets" / "mt_debug.log", "a") as f:
                    f.write(f"--- n={len(texts)}\n{out}\n")
                results = [self.translate(t) for t in texts]
        self.context.append((user, " ".join(results)))
        return results

    @staticmethod
    def _parse_batch(out, n):
        import re

        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", out.strip())
        try:
            obj = json.loads(cleaned)
            arr = obj.get("translations") if isinstance(obj, dict) else obj
            if isinstance(arr, list) and len(arr) == n and all(str(x).strip() for x in arr):
                return [str(x).strip() for x in arr]
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        # 模型偶发 JSON 笔误（如 ])} ），修复后重试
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
        # 模型偶尔把多段译文用"句号+空格"连成一段；正常译文句号后不带空格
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
    def __init__(self, args):
        self.args = args
        self.ipc = MpvIPC(SOCK_PATH)
        self.translator = Translator(args.model)
        self.asr_queue = queue.Queue(maxsize=8)
        self.mt_queue = queue.Queue(maxsize=8)
        self.events = []
        self.offset = args.offset
        self.t0 = None
        self.t1 = None
        self.p0 = None
        self.unpaused = False
        self.finished = threading.Event()
        self.paused_total = 0.0
        self.pause_start = None
        self.pause_until = None
        self.sub_added = False
        self.last_tail = ""
        self.audio_fed = 0.0
        self.lock = threading.Lock()
        self.stats = {"segments": 0, "late": 0, "asr": 0.0, "mt": 0.0, "stalls": 0}

    def mpv_time_now(self):
        if not self.unpaused:
            return self.p0
        try:
            p = self.ipc.get("time-pos")
            if p is not None:
                return float(p)
        except Exception:
            pass
        return None

    def stall(self, seconds):
        self.stats["stalls"] += 1
        print(f"⏸ 自适应延迟：暂停 {seconds:.1f}s 等翻译追上", flush=True)
        self.pause_start = time.time()
        self.pause_until = self.pause_start + seconds
        try:
            self.ipc.cmd("set_property", "pause", True)
        except Exception:
            return
        threading.Timer(seconds, self._resume).start()

    def _resume(self):
        self.paused_total += time.time() - self.pause_start
        self.pause_until = None
        try:
            self.ipc.cmd("set_property", "pause", False)
        except Exception:
            pass

    def write_srt(self):
        with self.lock:
            lines = []
            for i, ev in enumerate(sorted(self.events, key=lambda e: e[0]), 1):
                start, end, zh, jp = ev[0], ev[1], ev[2], ev[3]
                if zh:
                    body = f"{zh}\n{{\\fs30\\c&HBBBBBB&}}{jp}"
                else:
                    body = jp
                lines.append(f"{i}\n{srt_ts(start)} --> {srt_ts(end)}\n{body}\n\n")
            tmp = SRT_PATH.with_suffix(".tmp")
            tmp.write_text("".join(lines))
            tmp.replace(SRT_PATH)
            try:
                if not self.sub_added:
                    self.ipc.cmd("sub-add", str(SRT_PATH), "select")
                    self.sub_added = True
                else:
                    self.ipc.cmd("sub-reload")
            except Exception:
                pass

    def audio_reader(self, proc, bridge):
        try:
            stream = bridge.accept_pcm() if bridge else proc.stdout
            self._audio_reader(stream)
            if bridge:
                stream.close()
        except Exception:
            import traceback
            traceback.print_exc()
            self.asr_queue.put(None)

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
            # 不用 flush（sherpa 内部循环缓冲 bug 会吞音频）；
            # 到上限直接取当前段并 reset，自己维护绝对时间基准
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
        self.asr_queue.put(None)

    def drain_vad(self, vad, base):
        while not vad.empty():
            seg = vad.front
            start = (base + seg.start) / 16000
            samples = np.array(seg.samples, dtype=np.float32)
            vad.pop()
            if len(samples) < 16000 * 0.2:
                print(f"[drop] 段过短 {len(samples)/16000:.2f}s", flush=True)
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
                print("!! ASR 队列满，丢弃一段", flush=True)

    def asr_worker(self):
        # 降低优先级：onnxruntime 推理线程会自旋占核，避免饿死 mpv 音频/渲染线程
        try:
            os.setpriority(os.PRIO_PROCESS, 0, 10)
        except OSError:
            pass
        rec = build_recognizer()
        warm = rec.create_stream()
        warm.accept_waveform(16000, np.zeros(16000, dtype=np.float32))
        rec.decode_stream(warm)
        while True:
            item = self.asr_queue.get()
            if item is None:
                self.mt_queue.put(None)
                break
            start, samples = item
            t = time.perf_counter()
            stream = rec.create_stream()
            stream.accept_waveform(16000, samples)
            rec.decode_stream(stream)
            elapsed = time.perf_counter() - t
            text = stream.result.text.strip()
            if "<asr_text>" in text:
                text = text.split("<asr_text>")[-1].strip()
            text = re.sub(r"^language\s+\S+\s*", "", text).strip()
            if not text:
                print("[drop] ASR 空结果", flush=True)
                continue
            # sherpa-onnx 的 Qwen3-ASR 不暴露语言锁定：无假名的纯汉字长句
            # 按中文误识别丢弃；英文和短汉字句保留
            has_kana = re.search(r"[\u3040-\u30ff]", text)
            has_cjk = re.search(r"[\u4e00-\u9fff]", text)
            if not has_kana and has_cjk and len(text) > 4:
                print(f"[drop] 疑似中文误识别: {text}", flush=True)
                continue
            end = start + len(samples) / 16000
            self.stats["asr"] += elapsed
            print(f"[ASR {elapsed:5.2f}s] {text}", flush=True)
            self.add_event(start, end, "", text)
            self.stats["segments"] += 1
            self.write_srt()
            if self.args.raw:
                continue
            try:
                self.mt_queue.put((start, end, text), timeout=1)
            except queue.Full:
                print("!! 翻译队列满，丢弃一句", flush=True)

    def mt_worker(self):
        done = False
        while not done:
            item = self.mt_queue.get()
            if item is None:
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
                print(f"!! 翻译失败: {e}", flush=True)
                zhs = [x[2] for x in batch]
            self.last_tail = batch[-1][2][-15:]
            elapsed = time.perf_counter() - t
            self.stats["mt"] += elapsed
            print(f"[MT {elapsed:5.2f}s x{len(batch)}]", flush=True)
            for (start, end, text), zh in zip(batch, zhs):
                if not zh:
                    zh = text
                print(f"  [{start:6.2f}-{end:6.2f}] {zh}", flush=True)
                self.fill_translation(start, zh)
            self.write_srt()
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
                        print(f"[fill-skip] 过期 raw={raw_start:.2f} ev_end={ev[1]:.2f} now={now:.2f}", flush=True)
                        break
                    ev[2] = zh
                    break
            else:
                print(f"[fill-skip] 无匹配 raw={raw_start:.2f}", flush=True)

    def run(self):
        args = self.args
        if Path(SOCK_PATH).exists():
            os.unlink(SOCK_PATH)
        SRT_PATH.parent.mkdir(exist_ok=True)
        SRT_PATH.write_text("")

        mpv_cmd = [
            "mpv", "--input-ipc-server=" + SOCK_PATH,
            "--pause", "--cache=yes", "--demuxer-max-bytes=200MiB",
            "--cache-secs=60", "--demuxer-readahead-secs=60",
            "--force-window=immediate", "--sub-auto=no", "--no-osc",
            "--keep-open=always", "--sid=no",
            "--sub-font=Noto Sans CJK SC", "--sub-font-size=44",
            "--sub-pos=92", "--sub-border-size=2", "--sub-shadow-offset=1",
        ]
        if args.headless:
            mpv_cmd += ["--vo=null", "--ao=null", "--no-terminal"]

        self.mpv_log = open(ROOT / "assets" / "mpv.log", "w")
        self.ff_log = open(ROOT / "assets" / "ffmpeg.log", "w")
        bridge = None

        if args.local:
            media = str(Path(args.local).resolve())
            ffmpeg_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin",
                "-re", "-i", media,
                "-vn", "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
            ]
            ff_proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=self.ff_log)
            mpv_cmd.append(media)
            mpv_proc = subprocess.Popen(mpv_cmd, stdout=subprocess.DEVNULL, stderr=self.mpv_log)
        else:
            print("解析直播流地址...", flush=True)
            if "bilibili.com" in args.url:
                info = json.loads(subprocess.run(
                    [YTDLP, *YTDLP_EXTRA, "-J", args.url],
                    capture_output=True, text=True, check=True,
                ).stdout)
                fmts = info["formats"]
                m3u8 = [f for f in fmts if "m3u8" in (f.get("protocol") or "")]
                fmt = (m3u8 or fmts)[0]
                urls = [fmt["url"]]
                hdrs = fmt.get("http_headers") or {}
                header_str = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
                inputs = ["-headers", header_str, "-i", fmt["url"]]
            else:
                urls = subprocess.run(
                    [YTDLP, *YTDLP_EXTRA, "-f", f"bv*[height<={args.height}]+ba/b", "-g", args.url],
                    capture_output=True, text=True, check=True,
                ).stdout.strip().splitlines()
                inputs = []
                for u in urls:
                    inputs += ["-i", u]
            bridge = TcpBridge()
            vi, ai = ("0", "0") if len(urls) == 1 else ("0", "1")
            # 单读取者：视频+音频 remux 进 matroska 经 TCP 桥接进 mpv stdin，
            # 同一路音频同时解成 PCM 经另一 TCP 端口给 ASR。两条输出共享原点，offset 恒 0。
            ffmpeg_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
                *inputs,
                "-map", f"{vi}:v", "-c:v", "copy",
                "-map", f"{ai}:a", "-c:a", "aac", "-b:a", "128k",
                "-f", "matroska", "-flush_packets", "1", bridge.ffmpeg_url(bridge.av_port),
                "-map", f"{ai}:a", "-af", "aresample=async=1000:first_pts=0",
                "-f", "s16le", "-ar", "16000", "-ac", "1", bridge.ffmpeg_url(bridge.pcm_port),
            ]
            ff_proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.DEVNULL, stderr=self.ff_log)
            mpv_cmd.append("-")
            mpv_proc = subprocess.Popen(mpv_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.mpv_log)
            bridge.start_av_bridge(mpv_proc.stdin)

        self.offset = 0.0 if args.local else args.offset
        self.p0, self.t1 = 0.0, time.time()

        self.ipc.connect()
        threading.Thread(target=self.translator.warmup, daemon=True).start()
        threading.Thread(target=self.audio_reader, args=(ff_proc, bridge), daemon=True).start()
        threading.Thread(target=self.asr_worker, daemon=True).start()
        threading.Thread(target=self.mt_worker, daemon=True).start()

        while self.t0 is None:
            if ff_proc.poll() is not None:
                print("!! ffmpeg 启动失败，见 assets/ffmpeg.log", flush=True)
                mpv_proc.terminate()
                return
            if mpv_proc.poll() is not None:
                print(f"!! mpv 启动失败 code={mpv_proc.returncode}，见 assets/mpv.log", flush=True)
                ff_proc.kill()
                return
            time.sleep(0.1)

        wait = max(0.0, self.t0 + args.delay - time.time())
        deadline = time.time() + wait
        while time.time() < deadline:
            if mpv_proc.poll() is not None:
                print(f"!! mpv 在缓冲阶段退出 code={mpv_proc.returncode}，见 assets/mpv.log", flush=True)
                ff_proc.kill()
                return
            time.sleep(0.2)
        try:
            self.ipc.cmd("set_property", "pause", False)
        except Exception as e:
            print(f"!! mpv IPC 失败（{e}），mpv 可能已退出", flush=True)
            ff_proc.kill()
            mpv_proc.terminate()
            return
        self.unpaused = True
        self.t1 = time.time()
        print(f"▶ 开始播放（落后直播约 {args.delay}s）", flush=True)

        try:
            start_wall = time.time()
            last_dbg = 0.0
            while not self.finished.is_set() and mpv_proc.poll() is None:
                if args.duration and time.time() - start_wall > args.duration:
                    print(f"⏹ 达到测试时长 {args.duration}s，停止", flush=True)
                    break
                if self.unpaused and time.time() - last_dbg > 15:
                    last_dbg = time.time()
                    pos = self.ipc.get("time-pos")
                    print(
                        f"[sync] mpv_pos={pos} audio_fed={self.audio_fed:.1f} offset={self.offset:.2f}",
                        flush=True,
                    )
                if ff_proc.poll() is not None:
                    print(f"[exit] ffmpeg 退出 code={ff_proc.returncode}", flush=True)
                    break
                time.sleep(0.5)
            if mpv_proc.poll() is not None:
                print(f"[exit] mpv 退出 code={mpv_proc.returncode}", flush=True)
                self.finished.wait(timeout=15)
            else:
                print("[exit] 管线完成", flush=True)
            deadline = time.time() + args.delay + 30
            while mpv_proc.poll() is None and time.time() < deadline:
                if self.ipc.get("eof-reached"):
                    break
                time.sleep(0.5)
            time.sleep(1.5)
        except KeyboardInterrupt:
            pass
        finally:
            ff_proc.kill()
            mpv_proc.terminate()
            if bridge is not None:
                bridge.close()
            s = self.stats
            n = max(1, s["segments"])
            print(
                f"\n统计: {s['segments']} 句, 迟到 {s['late']} 句, "
                f"自适应暂停 {s['stalls']} 次, "
                f"平均ASR {s['asr']/n:.2f}s, 平均翻译 {s['mt']/n:.2f}s",
                flush=True,
            )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", help="YouTube/B站 直播 URL")
    ap.add_argument("--local", help="本地媒体文件（测试模式）")
    ap.add_argument("--delay", type=float, default=None)
    ap.add_argument("--max-speech", type=float, default=None, help="VAD 强制分段上限(秒)")
    ap.add_argument("--offset", type=float, default=0.0, help="手动字幕时间偏移(秒)")
    ap.add_argument("--model", default=None)
    ap.add_argument("--batch-wait", type=float, default=None, help="攒批等待秒数")
    ap.add_argument("--batch-size", type=int, default=None, help="单次请求最多合并句数")
    ap.add_argument("--headless", action="store_true", help="无窗口模式（自动测试用）")
    ap.add_argument("--duration", type=float, default=0, help="测试时长上限(秒)，0=不限")
    ap.add_argument("--height", type=int, default=None, help="视频分辨率上限")
    ap.add_argument("--stall", action="store_true", help="允许暂停视频等翻译（默认不允许）")
    ap.add_argument("--raw", action="store_true", help="只显示原文字幕，不翻译（同步调试用）")
    ap.add_argument("--show-config", action="store_true", help="打印配置文件路径与当前配置后退出")
    args = ap.parse_args()
    cfg = config.load()
    if args.show_config:
        safe = dict(cfg)
        if safe.get("api_key"):
            safe["api_key"] = "<已设置，隐藏>"
        print(f"配置文件: {config.config_path()}")
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        return
    for key in ("delay", "max_speech", "model", "batch_wait", "batch_size", "height"):
        if getattr(args, key) is None:
            setattr(args, key, cfg[key])
    if not args.url and not args.local:
        ap.error("需要 URL 或 --local")
    Pipeline(args).run()


if __name__ == "__main__":
    main()
