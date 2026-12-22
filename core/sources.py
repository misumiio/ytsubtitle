"""直播源解析：yt-dlp 提取 ffmpeg 输入参数（YouTube / Bilibili）。"""

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from core import config

_venv_ytdlp = Path(sys.executable).parent / "yt-dlp"
YTDLP = str(_venv_ytdlp) if _venv_ytdlp.exists() else "yt-dlp"
YTDLP_EXTRA = ["--remote-components", "ejs:github"] if _venv_ytdlp.exists() else []

_RESOLVE_CACHE = {}
_CACHE_TTL = 60.0


def _extract_error(stderr):
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    errs = [l for l in lines if "ERROR:" in l]
    msg = (errs[-1] if errs else (lines[-1] if lines else "未知错误"))
    msg = msg.split("ERROR:")[-1].strip()
    msg = re.sub(r"^\[[^\]]+\]\s*[^:]+:\s*", "", msg)
    if "This live event has ended" in msg:
        return "直播已结束（This live event has ended）"
    if "Sign in to confirm" in msg or "not a bot" in msg:
        return "YouTube 触发机器人风控（可在设置中指定 Cookies 浏览器，或稍后重试）"
    if "Private video" in msg or "Join this channel" in msg or "members-only" in msg:
        return f"视频权限受限：{msg[:160]}"
    return msg[:220]


def _run_ytdlp(args, timeout=18):
    cmd = [YTDLP, *YTDLP_EXTRA, *args]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"yt-dlp 解析超时（{timeout}s），请检查网络或稍后重试")
    if p.returncode != 0:
        raise RuntimeError(_extract_error(p.stderr))
    return p.stdout


def _check_is_live(info):
    if "is_live" not in info or info.get("is_live"):
        return
    ls = info.get("live_status") or ""
    if ls == "is_upcoming":
        raise RuntimeError("直播尚未开始（预约直播还未开播）")
    raise RuntimeError("直播已结束（该链接当前不是直播中状态，可能是回放录像）")


def _detect_browsers():
    home = Path.home()
    cands = [
        ("firefox", [home / ".mozilla" / "firefox"]),
        ("chrome", [home / ".config" / "google-chrome"]),
        ("chromium", [home / ".config" / "chromium"]),
    ]
    found = []
    for name, dirs in cands:
        if any(d.exists() for d in dirs):
            found.append(name)
    return found


def is_hls_url(url):
    u = (url or "").lower()
    return "m3u8" in u or "hls" in u


def _is_m3u8(url, proto=""):
    return "m3u8" in (proto or "") or is_hls_url(url)


def _single_input(fmt):
    u = fmt["url"]
    inp = []
    hdrs = fmt.get("http_headers") or {}
    if hdrs:
        header_str = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        inp += ["-headers", header_str]
    if _is_m3u8(u, fmt.get("protocol")):
        inp += ["-live_start_index", "-1"]
    inp += ["-i", u]
    return [u], inp, [dict(hdrs)]


def _has_video(fmt):
    v = fmt.get("vcodec")
    return bool(v and v != "none")


def _has_audio(fmt):
    a = fmt.get("acodec")
    return bool(a and a != "none")


def _select_youtube(info, height):
    fmts = info.get("formats") or []
    combined = [f for f in fmts if _has_video(f) and _has_audio(f)]
    hls_combined = [f for f in combined if _is_m3u8(f["url"], f.get("protocol"))]
    pool = hls_combined or combined
    within = [f for f in pool if (f.get("height") or 0) <= height]
    if within:
        best = max(within, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        return _single_input(best)

    vids = [f for f in fmts if _has_video(f) and not _has_audio(f) and (f.get("height") or 0) <= height]
    vids_hls = [f for f in vids if _is_m3u8(f["url"], f.get("protocol"))]
    vids = vids_hls or vids
    auds = [f for f in fmts if _has_audio(f) and not _has_video(f)]
    if vids and auds:
        v = max(vids, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        a = max(auds, key=lambda f: (f.get("tbr") or 0, f.get("abr") or 0))
        urls, inputs, hdrs_list = [], [], []
        for fmt in (v, a):
            u2, in2, hd2 = _single_input(fmt)
            urls += u2
            inputs += in2
            hdrs_list += hd2
        return urls, inputs, hdrs_list

    if pool:
        best = min(pool, key=lambda f: abs((f.get("height") or 0) - height))
        return _single_input(best)
    raise RuntimeError("未找到可用的视频流格式")


def resolve_live(url, height, log=None):
    urls, inputs, _ = resolve_live_detail(url, height, log=log)
    return urls, inputs


def resolve_live_detail(url, height, log=None):
    """返回 (urls, ffmpeg_inputs, headers_list)。优先选 height 以内单流音视频 HLS；失败回退浏览器 cookies + web client。"""
    cfg = config.load()
    cookies_cfg = (cfg.get("cookies_from_browser") or "").strip()

    key = (url, int(height or 0), cookies_cfg)
    cached = _RESOLVE_CACHE.get(key)
    now = time.time()
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1], list(cached[2]), list(cached[3])

    def attempt(extra, timeout=18):
        out = _run_ytdlp([*extra, "-J", url], timeout=timeout)
        return json.loads(out)

    try:
        if "bilibili.com" in url:
            info = attempt([])
            _check_is_live(info)
            fmts = info["formats"]
            m3u8 = [f for f in fmts if "m3u8" in (f.get("protocol") or "")]
            fmt = (m3u8 or fmts)[0]
            urls, inputs, headers_list = _single_input(fmt)
        else:
            try:
                info = attempt([])
            except RuntimeError as e1:
                browsers = [cookies_cfg] if cookies_cfg else _detect_browsers()
                info = None
                last_err = e1
                for br in browsers:
                    if log:
                        log(f"匿名解析失败（{e1}），尝试使用 {br} cookies 重试...")
                    try:
                        info = attempt([
                            "--cookies-from-browser", br,
                            "--extractor-args", "youtube:player_client=web",
                        ], timeout=45)
                        break
                    except RuntimeError as e2:
                        last_err = e2
                if info is None:
                    raise last_err
            _check_is_live(info)
            urls, inputs, headers_list = _select_youtube(info, int(height or 720))
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"解析直播地址失败: {e}") from e

    _RESOLVE_CACHE[key] = (now, urls, list(inputs), list(headers_list))
    return urls, inputs, headers_list
