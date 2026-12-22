"""直播源解析：yt-dlp 提取 ffmpeg 输入参数（YouTube / Bilibili）。"""

import json
import subprocess
import sys
from pathlib import Path

_venv_ytdlp = Path(sys.executable).parent / "yt-dlp"
YTDLP = str(_venv_ytdlp) if _venv_ytdlp.exists() else "yt-dlp"
YTDLP_EXTRA = ["--remote-components", "ejs:github"] if _venv_ytdlp.exists() else []


def resolve_live(url, height):
    """返回 (urls, ffmpeg_inputs)。B站走 -J 取格式+防盗链头，YouTube 走 -g。
    HLS 输入加 -live_start_index -1 从最新分段起播，避免落后直播边缘十几秒再追赶。"""
    if "bilibili.com" in url:
        info = json.loads(subprocess.run(
            [YTDLP, *YTDLP_EXTRA, "-J", url],
            capture_output=True, text=True, check=True,
        ).stdout)
        fmts = info["formats"]
        m3u8 = [f for f in fmts if "m3u8" in (f.get("protocol") or "")]
        fmt = (m3u8 or fmts)[0]
        hdrs = fmt.get("http_headers") or {}
        header_str = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        inputs = ["-headers", header_str]
        if "m3u8" in (fmt.get("protocol") or ""):
            inputs += ["-live_start_index", "-1"]
        inputs += ["-i", fmt["url"]]
        return [fmt["url"]], inputs
    urls = subprocess.run(
        [YTDLP, *YTDLP_EXTRA, "-f", f"bv*[height<={height}]+ba/b", "-g", url],
        capture_output=True, text=True, check=True,
    ).stdout.strip().splitlines()
    inputs = []
    for u in urls:
        if "hls" in u.lower() or ".m3u8" in u.lower():
            inputs += ["-live_start_index", "-1"]
        inputs += ["-i", u]
    return urls, inputs