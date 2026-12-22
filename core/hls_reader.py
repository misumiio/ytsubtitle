"""并发 HLS 拉流前端：多连接预拉分片 + 慢连接超时重下 + 按序拼接 MPEG-TS 经本地 TCP 喂给 ffmpeg。

ffmpeg 自带 HLS demuxer 严格单连接串行拉片，单个分片抽风卡 20s 会直接饿穿播放器缓存。
本模块用固定 worker 池并发下载后续分片，单分片超过 seg_timeout 秒即中止换新连接重试，
并严格按 media sequence 顺序拼接 TS 字节流（MPEG-TS 原生支持分片拼接），通过 localhost TCP
输出给 ffmpeg，背压与播放端自然联动。
"""

import socket
import threading
import time

import httpx

UA_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)


def parse_m3u8(text):
    urls = []
    durs = []
    seq_base = 0
    dur_val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq_base = int(line.split(":", 1)[1].strip())
        elif line.startswith("#EXTINF:"):
            try:
                dur_val = float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                dur_val = None
        elif not line.startswith("#"):
            urls.append(line)
            durs.append(dur_val if dur_val and dur_val > 0 else 2.0)
            dur_val = None
    return {seq_base + i: u for i, u in enumerate(urls)}, durs, seq_base


class HlsFeeder:
    def __init__(self, m3u8_url, headers=None, log=None, workers=6, lookahead_secs=24.0, seg_timeout=7.0, max_buffer_mb=150):
        self.url = m3u8_url
        self.log = log or (lambda _m: None)
        self.workers = workers
        self.lookahead_secs = lookahead_secs
        self.seg_timeout = seg_timeout
        self.max_buffer_bytes = max_buffer_mb * 1024 * 1024

        hdrs = dict(headers or {})
        hdrs.setdefault("User-Agent", UA_DEFAULT)
        self.client = httpx.Client(
            headers=hdrs,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=workers + 4, max_keepalive_connections=workers + 4),
            timeout=httpx.Timeout(10.0, connect=4.0),
        )

        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.segs = {}
        self.durs = {}
        self.done = {}
        self.inflight = {}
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
                r = self.client.get(self.url, timeout=httpx.Timeout(8.0, connect=4.0))
                if r.status_code == 200 and time.time() - t0 <= self.seg_timeout + 2:
                    m, durs, base = parse_m3u8(r.text)
                    if m:
                        with self.cond:
                            self.segs.update(m)
                            self.durs.update({base + i: d for i, d in enumerate(durs)})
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
        # 从倒数第 3 段起播（约落后播放列表末端 ~6s），不盲信 -1 丢失可用库存
        self.cursor = max(keys[0], keys[-3])
        with self.cond:
            self.segs = {k: v for k, v in self.segs.items() if k >= self.cursor}
            self.durs = {k: v for k, v in self.durs.items() if k >= self.cursor}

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

    def _worker_loop(self):
        while not self.stop_event.is_set():
            task = None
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
                        self.inflight[task] = time.time()
                        break
                    self.cond.wait(timeout=0.3)
            if task is None:
                continue

            url = self.segs.get(task)
            ok = False
            for _ in range(4):
                if self.stop_event.is_set():
                    break
                t0 = time.time()
                try:
                    chunks = []
                    with self.client.stream("GET", url, timeout=httpx.Timeout(8.0, connect=4.0)) as resp:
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
                        if task not in self.done:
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
                self.inflight.pop(task, None)
                self.cond.notify_all()
            if not ok and not self.stop_event.is_set():
                self.stop_event.wait(0.3)

    def _playlist_loop(self):
        while not self.stop_event.is_set():
            self.stop_event.wait(max(1.0, self.seg_dur * 0.8))
            if self.stop_event.is_set():
                break
            t0 = time.time()
            try:
                r = self.client.get(self.url, timeout=httpx.Timeout(8.0, connect=4.0))
                if r.status_code != 200 or time.time() - t0 > self.seg_timeout + 2:
                    continue
                m, durs, base = parse_m3u8(r.text)
                if not m:
                    continue
                with self.cond:
                    self.segs.update(m)
                    for i, d in enumerate(durs):
                        self.durs[base + i] = d
                    self.seg_dur = max(1.0, sum(durs) / len(durs))
                    min_avail = min(self.segs.keys())
                    if min_avail > self.cursor and self.cursor not in self.done:
                        skipped = min_avail - self.cursor
                        self.cursor = min_avail
                        self.stats["skips"] += skipped
                        self.log(f"!! HLS 过期未下载分片，跳过 {skipped} 段追齐直播窗口")
                    # 清理窗口外已完成分片索引记录（保留内存上限已由 done_bytes 控制）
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
