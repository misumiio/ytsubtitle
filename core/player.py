"""播放器抽象：外部 mpv 进程（CLI）与 libmpv 嵌入渲染（GUI）统一接口。"""

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

SOCK_PATH = "/tmp/ytsub-mpv.sock"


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


class ExternalPlayer:
    """独立 mpv 窗口 + JSON IPC（CLI 模式）。"""

    embedded = False

    def __init__(self, headless=False, log_dir=None):
        self.headless = headless
        self.log_dir = Path(log_dir) if log_dir else Path(__file__).parent.parent / "assets"
        self.ipc = MpvIPC(SOCK_PATH)
        self.proc = None
        self.returncode = None

    def start(self, media, bridge=None):
        if Path(SOCK_PATH).exists():
            os.unlink(SOCK_PATH)
        cmd = [
            "mpv", "--input-ipc-server=" + SOCK_PATH,
            "--pause", "--cache=yes", "--demuxer-max-bytes=200MiB",
            "--cache-secs=60", "--demuxer-readahead-secs=60",
            "--hwdec=auto",
            "--force-window=immediate", "--sub-auto=no", "--no-osc",
            "--keep-open=always", "--sid=no",
            "--sub-font=Noto Sans CJK SC", "--sub-font-size=44",
            "--sub-pos=92", "--sub-border-size=2", "--sub-shadow-offset=1",
        ]
        if self.headless:
            cmd += ["--vo=null", "--ao=null", "--no-terminal"]
        cmd.append(media)
        log = open(self.log_dir / "mpv.log", "w")
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if bridge else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
        )
        if bridge:
            bridge.start_av_bridge(self.proc.stdin)
        self.ipc.connect()

    def set_pause(self, p):
        self.ipc.cmd("set_property", "pause", bool(p))

    def time_pos(self):
        return self.ipc.get("time-pos")

    def cache_duration(self):
        return self.ipc.get("demuxer-cache-duration")

    def paused_for_cache(self):
        return bool(self.ipc.get("paused-for-cache"))

    def sub_add(self, path):
        self.ipc.cmd("sub-add", str(path), "select")

    def sub_reload(self):
        self.ipc.cmd("sub-reload")

    def show_text(self, text, ms):
        self.ipc.cmd("show-text", text, str(ms))

    def osd_overlay(self, data):
        try:
            if data:
                self.ipc.cmd("osd-overlay", 7, "ass-events", data, 1280, 720, 10)
            else:
                self.ipc.cmd("osd-overlay", 7, "none", "", 0, 0, 0)
        except Exception:
            pass

    def clear_overlay(self):
        self.osd_overlay(None)

    def eof_reached(self):
        return self.ipc.get("eof-reached")

    def alive(self):
        if self.proc is None:
            return False
        rc = self.proc.poll()
        if rc is not None:
            self.returncode = rc
            return False
        return True

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()


class EmbeddedPlayer:
    """libmpv 渲染进 Qt 控件（GUI 模式）。media 为文件路径或 fd://N。"""

    embedded = True

    def __init__(self, mpv_core):
        self.mpv = mpv_core
        self._stopped = False
        self.returncode = None
        self._sub_path = None
        self._sub_id = None

    def start(self, media, bridge=None):
        self._stopped = False
        self.mpv.set("pause", True)
        self.mpv.command("loadfile", str(media), "replace")

    def set_pause(self, p):
        if not self._stopped:
            self.mpv.set("pause", bool(p))

    def time_pos(self):
        if self._stopped:
            return None
        return self.mpv.get("time-pos", 5)

    def cache_duration(self):
        if self._stopped:
            return None
        return self.mpv.get("demuxer-cache-duration", 5)

    def paused_for_cache(self):
        if self._stopped:
            return False
        return bool(self.mpv.get("paused-for-cache", 3))

    def sub_add(self, path):
        if self._stopped:
            return
        self._sub_path = str(path)
        self.mpv.command("sub-add", str(path), "select")
        self._sub_id = self.mpv.get("current-tracks/sub/id", 4)

    def sub_reload(self):
        # libmpv 的 sub-reload 与渲染上下文交互会崩溃；先挂新轨再删旧轨，避免中间出现无字幕帧
        if self._stopped or not self._sub_path:
            return
        old_id = self._sub_id
        self.sub_add(self._sub_path)
        if old_id is not None and old_id != self._sub_id:
            self.mpv.command("sub-remove", str(old_id))

    def show_text(self, text, ms):
        if not self._stopped:
            self.mpv.command("show-text", text, str(ms))

    def osd_overlay(self, data):
        if self._stopped:
            return
        try:
            if data:
                self.mpv.command("osd-overlay", 7, "ass-events", data, 1280, 720, 10)
            else:
                self.mpv.command("osd-overlay", 7, "none", "", 0, 0, 0)
        except Exception:
            pass

    def clear_overlay(self):
        try:
            self.mpv.command("osd-overlay", 7, "none", "", 0, 0, 0)
        except Exception:
            pass

    def eof_reached(self):
        if self._stopped:
            return True
        return self.mpv.get("eof-reached", 3)

    def alive(self):
        return not self._stopped

    def stop(self):
        if not self._stopped:
            self.clear_overlay()
        self._stopped = True
        try:
            self.mpv.command("stop")
        except Exception:
            pass