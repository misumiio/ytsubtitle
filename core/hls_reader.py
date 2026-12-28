"""并发 HLS 拉流前端：多连接预拉分片 + 慢连接超时重下 + 按序拼接 MPEG-TS 经本地 TCP 喂给 ffmpeg。

ffmpeg 自带 HLS demuxer 严格单连接串行拉片，单个分片抽风卡 20s 会直接饿穿播放器缓存。
本模块用固定 worker 池并发下载后续分片，单分片超过 seg_timeout 秒即中止换新连接重试，
并严格按 media sequence 顺序拼接 TS 字节流（MPEG-TS 原生支持分片拼接），通过 localhost TCP
输出给 ffmpeg，背压与播放端自然联动。
"""

import socket
import threading
import time
from datetime import datetime

import httpx

from core import config

UA_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)


def _parse_iso_ts(s):
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_playlist(text):
    urls = []
    durs = []
    pdts = {}
    seq_base = 0
    dur_val = None
    cur_pdt = None
    cur_dur = 2.0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq_base = int(line.split(":", 1)[1].strip())
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            ts = _parse_iso_ts(line.split(":", 1)[1])
            if ts is not None:
                cur_pdt = ts
        elif line.startswith("#EXTINF:"):
            try:
                dur_val = float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                dur_val = None
        elif not line.startswith("#"):
            d = dur_val if dur_val and dur_val > 0 else 2.0
            urls.append(line)
            durs.append(d)
            if cur_pdt is not None:
                seq = seq_base + len(urls) - 1
                pdts[seq] = cur_pdt
                cur_pdt += d
            cur_dur = d
            dur_val = None
    return {seq_base + i: u for i, u in enumerate(urls)}, durs, pdts, seq_base


def parse_m3u8(text):
    m, durs, _, base = parse_playlist(text)
    return m, durs, base


class HlsFeeder:
    def __init__(self, m3u8_url, headers=None, log=None, workers=6, lookahead_secs=24.0, seg_timeout=5.0, max_buffer_mb=150, start_backlog_secs=None):
        self.url = m3u8_url
        self.headers = {}
        self.log = log or (lambda _m: None)
        self.workers = workers
        self.lookahead_secs = lookahead_secs
        self.seg_timeout = seg_timeout
        self.max_buffer_bytes = max_buffer_mb * 1024 * 1024
        self.start_backlog_secs = start_backlog_secs

        hdrs = dict(headers or {})
        hdrs.setdefault("User-Agent", UA_DEFAULT)
        self.headers = hdrs
        self.client = httpx.Client(
            headers=hdrs,
            follow_redirects=True,
            proxy=config.get_proxy(),
            trust_env=False,
            limits=httpx.Limits(max_connections=workers + 4, max_keepalive_connections=workers + 4),
            timeout=httpx.Timeout(10.0, connect=4.0),
        )

        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.segs = {}
        self.durs = {}
        self.pdts = {}
        self.pdt_origin = None
        self.done = {}
        self.inflight = {}
        self._epoch = 0
        self.seg_dur = 2.0
        self.cursor = 0
        self.stop_event = threading.Event()
        self.stats = {"downloaded_mb": 0.0, "segments": 0, "retries": 0, "skips": 0}

        self._listener = None
        self.port = None
        self._threads = []
        self._writer_thread = None

    def _fetch_playlist(self):
        last_err = None
        for _ in range(4):
            if self.stop_event.is_set():
                break
            t0 = time.time()
            try:
                r = self.client.get(self.url, headers=self.headers, timeout=httpx.Timeout(8.0, connect=4.0))
                if r.status_code == 200 and time.time() - t0 <= self.seg_timeout + 2:
                    m, durs, pdts, base = parse_playlist(r.text)
                    if m:
                        with self.cond:
                            self.segs.update(m)
                            self.durs.update({base + i: d for i, d in enumerate(durs)})
                            self.pdts.update(pdts)
                            self.seg_dur = max(1.0, sum(durs) / len(durs))
                            self.cond.notify_all()
                        return m
            except Exception as e:
                last_err = e
            self.stop_event.wait(0.5)
        raise RuntimeError(f"获取 HLS 播放列表失败: {last_err or '播放列表为空'}")

    def start(self):
        m = self._fetch_playlist()
        keys = sorted(m.keys())
        # 默认从倒数第 3 段起播；开启 start_backlog_secs 时提前到 DVR 窗口内 delay 秒前的历史分片，便于立即并发拉库存
        self.cursor = max(keys[0], keys[-3])
        if self.start_backlog_secs and self.pdts:
            last_pdt = self.pdts.get(keys[-1])
            if last_pdt is not None:
                target_pdt = last_pdt + self.seg_dur - float(self.start_backlog_secs)
                chosen = [k for k in keys if self.pdts.get(k, 1e18) <= target_pdt]
                self.cursor = max(chosen) if chosen else keys[0]
        self.pdt_origin = self.pdts.get(self.cursor)
        with self.cond:
            self.segs = {k: v for k, v in self.segs.items() if k >= self.cursor}
            self.durs = {k: v for k, v in self.durs.items() if k >= self.cursor}
            self.pdts = {k: v for k, v in self.pdts.items() if k >= self.cursor}
            if self.pdt_origin is not None:
                end_est = self.pdts.get(keys[-1], self.pdt_origin) + self.seg_dur
                self.stats["start_backlog_behind_end_s"] = round(end_est - self.pdt_origin, 2)

        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self._listener.settimeout(1.0)
        self.port = self._listener.getsockname()[1]

        for i in range(self.workers):
            t = threading.Thread(target=self._worker_loop, name=f"HlsFeeder-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        tp = threading.Thread(target=self._playlist_loop, name="HlsFeeder-playlist", daemon=True)
        tp.start()
        self._threads.append(tp)

        self._writer_thread = threading.Thread(target=self._writer_loop, name="HlsFeeder-writer", daemon=True)
        self._writer_thread.start()
        return self.port

    def tcp_url(self):
        return f"tcp://127.0.0.1:{self.port}"

    def switch_variant(self, m3u8_url, headers=None, log=None):
        """热切换 HLS 变体源：已写出分片与预下载中即将发出的 2 段保持原清晰度，其余后续分片换为新变体。

        YouTube 各档位 HLS 的 sequence、PDT、TS PTS 已实测一致，因此同一 cursor 上直接换 URL
        可保持时间戳与音画连续；刷新线程随后也改用新的 self.url。
        """
        logf = log or self.log
        r = self.client.get(
            m3u8_url, headers=(dict(headers or self.headers)), timeout=httpx.Timeout(10.0, connect=4.0)
        )
        if r.status_code != 200:
            raise RuntimeError(f"获取新清晰度播放列表失败 HTTP {r.status_code}")
        m, durs, pdts, base = parse_playlist(r.text)
        if not m:
            raise RuntimeError("新清晰度播放列表为空")
        with self.cond:
            self._epoch += 1
            epoch = self._epoch
            self.url = m3u8_url
            if headers is not None:
                self.headers = dict(headers)
                if "User-Agent" not in self.headers:
                    self.headers["User-Agent"] = UA_DEFAULT
            # 已写入播放器的（< cursor）不动；预下载队列里仅保留接下来 2 段已下好的（约 4s），
            # 更远的预下载段让位给新清晰度立即重拉，避免用户切清晰度后要等二十多秒才看到效果
            cur = self.cursor
            for k in list(self.done.keys()):
                if k < cur or k >= cur + 2:
                    self.done.pop(k, None)
            for task, ep in list(self.inflight.items()):
                if ep != epoch:
                    self.inflight.pop(task, None)
            d_map = {base + i: d for i, d in enumerate(durs)}
            swapped = 0
            for k in list(m.keys()):
                if k >= self.cursor and k not in self.done:
                    self.segs[k] = m[k]
                    self.durs[k] = d_map.get(k, self.durs.get(k, self.seg_dur))
                    if k in pdts:
                        self.pdts[k] = pdts[k]
                    swapped += 1
            for k in list(self.segs.keys()):
                if k >= self.cursor and k not in self.done and k not in m:
                    self.segs.pop(k, None)
                    self.durs.pop(k, None)
            self.seg_dur = max(1.0, sum(durs) / len(durs))
            self.cond.notify_all()
        logf(f"清晰度流源已热切换（替换 {swapped} 个后续分片源，播放器已有缓冲保持不变）")
        return swapped

    def _worker_loop(self):
        while not self.stop_event.is_set():
            task = None
            url = None
            with self.cond:
                while not self.stop_event.is_set():
                    max_ahead = max(4, int(self.lookahead_secs / max(0.5, self.seg_dur)))
                    done_bytes = sum(len(v) for v in self.done.values())
                    cand = [
                        s for s in sorted(self.segs.keys())
                        if self.cursor <= s < self.cursor + max_ahead
                        and s not in self.done and s not in self.inflight
                    ]
                    if cand and done_bytes < self.max_buffer_bytes and len(self.inflight) < self.workers:
                        task = cand[0]
                        epoch = self._epoch
                        self.inflight[task] = epoch
                        url = self.segs.get(task)
                        break
                    self.cond.wait(timeout=0.3)
            if task is None:
                continue

            ok = False
            for _ in range(2):
                if self.stop_event.is_set():
                    break
                with self.cond:
                    if epoch != self._epoch:
                        break
                t0 = time.time()
                try:
                    chunks = []
                    with self.client.stream("GET", url, headers=self.headers, timeout=httpx.Timeout(8.0, connect=4.0)) as resp:
                        if resp.status_code != 200:
                            raise RuntimeError(f"HTTP {resp.status_code}")
                        for chunk in resp.iter_bytes(65536):
                            chunks.append(chunk)
                            if time.time() - t0 > self.seg_timeout:
                                raise RuntimeError("segment timeout, reconnect")
                    data = b"".join(chunks)
                    if not data:
                        raise RuntimeError("empty segment")
                    with self.cond:
                        if epoch == self._epoch and task >= self.cursor and task not in self.done:
                            self.done[task] = data
                            self.stats["segments"] += 1
                            self.stats["downloaded_mb"] += len(data) / (1024 * 1024)
                        self.cond.notify_all()
                    ok = True
                    break
                except Exception:
                    with self.cond:
                        self.stats["retries"] += 1
                    self.stop_event.wait(0.2)
            with self.cond:
                if self.inflight.get(task) == epoch:
                    self.inflight.pop(task, None)
                self.cond.notify_all()
            if not ok and not self.stop_event.is_set():
                self.stop_event.wait(0.15)

    def _playlist_loop(self):
        while not self.stop_event.is_set():
            # 按目标周期（~seg_dur）对齐刷新：扣掉本次拉取耗时，避免慢请求后又叠 1.6s 空等
            t_start = time.time()
            self.stop_event.wait(max(0.5, min(self.seg_dur, self.seg_dur - 1.0)))
            if self.stop_event.is_set():
                break
            fetch_t0 = time.time()
            try:
                r = self.client.get(self.url, headers=self.headers, timeout=httpx.Timeout(6.0, connect=3.0))
                if r.status_code != 200 or time.time() - fetch_t0 > self.seg_timeout + 2:
                    continue
                m, durs, pdts, base = parse_playlist(r.text)
                if not m:
                    continue
                with self.cond:
                    self.segs.update(m)
                    for i, d in enumerate(durs):
                        self.durs[base + i] = d
                    self.pdts.update(pdts)
                    self.seg_dur = max(1.0, sum(durs) / len(durs))
                    # 跳过判断必须基于本次最新列表的最小 seq（m 的键），不能被 self.segs 里残留的旧键掩盖
                    min_avail = min(m.keys())
                    if min_avail > self.cursor and self.cursor not in self.done:
                        skipped = min_avail - self.cursor
                        self.cursor = min_avail
                        self.stats["skips"] += skipped
                        for k in [k for k in self.done.keys() if k < self.cursor]:
                            self.done.pop(k, None)
                        self.log(f"!! HLS 窗口前滑跳过 {skipped} 个过期未下载分片（cursor 追至 {min_avail}）")
                    # 清理早于 cursor 的陈旧键，保持 segs 干净且与游标一致
                    for k in [k for k in self.segs.keys() if k < self.cursor]:
                        self.segs.pop(k, None)
                        self.durs.pop(k, None)
                    for k in [k for k in self.pdts if k < self.cursor - 30]:
                        self.pdts.pop(k, None)
                    self.cond.notify_all()
            except Exception:
                pass

    def _writer_loop(self):
        conn = None
        try:
            while not self.stop_event.is_set():
                try:
                    self._listener.settimeout(1.0)
                    conn, _ = self._listener.accept()
                    break
                except socket.timeout:
                    continue
            if conn is None:
                return
            self._conn = conn
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            while not self.stop_event.is_set():
                with self.cond:
                    while self.cursor not in self.done and not self.stop_event.is_set():
                        self.cond.wait(timeout=0.5)
                    if self.stop_event.is_set():
                        break
                    data = self.done.pop(self.cursor)
                    self.cursor += 1
                    self.cond.notify_all()
                conn.sendall(data)
        except OSError:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            self._conn = None

    def buffered_seconds(self):
        with self.lock:
            s = self.cursor
            tot = 0.0
            while s in self.done:
                tot += self.durs.get(s, self.seg_dur)
                s += 1
            return tot

    def stop(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        for s in (getattr(self, "_listener", None), getattr(self, "_conn", None)):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        try:
            self.client.close()
        except Exception:
            pass
