"""跨平台配置系统。

配置文件位置（人类与 agent 均可直接编辑此 JSON 文件）：
  Linux:   $XDG_CONFIG_HOME/ytsubtitle/config.json （默认 ~/.config/ytsubtitle/config.json）
  macOS:   ~/Library/Application Support/ytsubtitle/config.json
  Windows: %APPDATA%/ytsubtitle/config.json

字段说明见 README.md。GUI 设置对话框编辑的也是同一份文件。
token 仅存于此文件（POSIX 权限 0600），绝不进入日志/打包产物。
"""

import json
import os
import sys
from pathlib import Path

APP = "ytsubtitle"

DEFAULTS = {
    "api_base_url": "",
    "api_key": "",
    "model": "deepseek-flash",
    "asr_model_dir": "",
    "delay": 8.0,
    "height": 720,
    "max_speech": 6.0,
    "batch_wait": 0.8,
    "batch_size": 3,
    "sub_mode": "bilingual",
    "cookies_from_browser": "firefox",
    "proxy": "",
    "fast_start": True,
    "buffer_guard": True,
}


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / APP


def config_path() -> Path:
    return config_dir() / "config.json"


def load() -> dict:
    cfg = dict(DEFAULTS)
    p = config_path()
    if p.exists():
        try:
            cfg.update(json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    return cfg


def get_proxy(cfg: dict | None = None) -> str | None:
    c = cfg if cfg is not None else load()
    v = str(c.get("proxy") or "").strip()
    return v or None


def save(cfg: dict):
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = config_path()
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(p, 0o600)


def import_from_pi():
    """一次性便利迁移：从本机 pi 配置读取 ustc provider。非运行时依赖。"""
    p = Path.home() / ".pi" / "agent" / "models.json"
    if not p.exists():
        return None
    try:
        prov = json.loads(p.read_text(encoding="utf-8"))["providers"]["ustc"]
    except (json.JSONDecodeError, OSError, KeyError):
        return None
    key = prov.get("apiKey", "")
    if key.startswith("$"):
        key = os.environ.get(key[1:], "")
    if not prov.get("baseUrl") or not key:
        return None
    return {
        "api_base_url": prov["baseUrl"].rstrip("/"),
        "api_key": key,
        "model": "deepseek-flash",
    }


def default_asr_dir() -> str:
    p = Path.home() / ".local/share/vinput/models/sherpa-onnx/qwen3-asr-0.6b-int8"
    return str(p) if p.exists() else ""


def resolve_asr_dir(cfg: dict) -> str:
    return cfg.get("asr_model_dir") or default_asr_dir()