#!/bin/sh
"exec" "$(dirname $0)/.venv/bin/python" "$0" "$@"
"""ytsub CLI: YouTube/B站直播 / 本地视频 延迟翻译字幕。

用法:
  ./ytsub.py <直播URL> [--delay 8.5] [--height 360]
  ./ytsub.py --local video.mp4
  ./ytsub.py --show-config

配置见 README.md（配置文件路径可用 --show-config 打印）。
GUI 版本入口: ./ytsub_gui.py
"""

import argparse
import json

from core import config
from core.pipeline import Pipeline
from core.player import ExternalPlayer


def build_args(argv=None):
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
    ap.add_argument("--sub-mode", choices=["original", "bilingual", "translation"], default=None,
                    help="字幕模式：原文/双语/仅翻译")
    ap.add_argument("--show-config", action="store_true", help="打印配置文件路径与当前配置后退出")
    args = ap.parse_args(argv)
    cfg = config.load()
    if args.show_config:
        safe = dict(cfg)
        if safe.get("api_key"):
            safe["api_key"] = "<已设置，隐藏>"
        print(f"配置文件: {config.config_path()}")
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        return None
    for key in ("delay", "max_speech", "model", "batch_wait", "batch_size", "height", "sub_mode"):
        if getattr(args, key) is None:
            setattr(args, key, cfg[key])
    if not args.url and not args.local:
        ap.error("需要 URL 或 --local")
    return args


def main():
    args = build_args()
    if args is None:
        return
    player = ExternalPlayer(headless=args.headless)
    Pipeline(args, player).run()


if __name__ == "__main__":
    main()