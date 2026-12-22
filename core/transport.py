"""跨平台内存传输层：localhost TCP 桥接，替代 POSIX 专有的 FIFO。

Python 监听两个本地端口，ffmpeg 以客户端模式连入：
  av 端口  → matroska(视频+音频) 流，桥接进 mpv 的 stdin（mpv 播放 "-"）
  pcm 端口 → 16kHz 单声道 PCM，交给 VAD/ASR
数据全程在内存（socket 缓冲 + 管道缓冲），零磁盘写入，Linux/macOS/Windows 一致。
"""

import socket
import threading


def _alloc_ports(n):
    socks, ports = [], []
    for _ in range(n):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        ports.append(s.getsockname()[1])
        socks.append(s)
    for s in socks:
        s.close()
    return ports


class TcpBridge:
    def __init__(self):
        self.av_port, self.pcm_port = _alloc_ports(2)
        self._av_listener = self._listen(self.av_port)
        self._pcm_listener = self._listen(self.pcm_port)
        self._av_conn = None
        self.pcm_stream = None

    @staticmethod
    def _listen(port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s

    def accept_av(self, timeout=120):
        self._av_listener.settimeout(timeout)
        conn, _ = self._av_listener.accept()
        self._av_conn = conn
        return conn

    def accept_pcm(self, timeout=120):
        self._pcm_listener.settimeout(timeout)
        conn, _ = self._pcm_listener.accept()
        self.pcm_stream = conn.makefile("rb")
        return self.pcm_stream

    def start_av_bridge(self, mpv_stdin):
        def run():
            try:
                self._av_listener.settimeout(120)
                conn, _ = self._av_listener.accept()
            except OSError:
                return
            self._av_conn = conn
            with conn:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    try:
                        mpv_stdin.write(data)
                        mpv_stdin.flush()
                    except (BrokenPipeError, OSError):
                        break
            try:
                mpv_stdin.close()
            except OSError:
                pass

        threading.Thread(target=run, daemon=True).start()

    def ffmpeg_url(self, port):
        return f"tcp://127.0.0.1:{port}"

    def close(self):
        for s in (self._av_listener, self._pcm_listener, self._av_conn):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if self.pcm_stream is not None:
            try:
                self.pcm_stream.close()
            except OSError:
                pass