"""Configuration paths and helpers for TailSendBox."""
from __future__ import annotations

import json
import os
import shutil
import socket
from pathlib import Path

BASE_DIR = Path(
    os.environ.get("TAILSENDBOX_HOME") or Path(__file__).resolve().parent.parent
).resolve()
CONFIG_PATH = BASE_DIR / "config.json"
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "queue.db"

TAILSCALE_EXE_CANDIDATES = (
    Path(r"C:\Program Files\Tailscale\tailscale.exe"),
    Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    Path("/usr/bin/tailscale"),
    Path("/usr/local/bin/tailscale"),
)

DEFAULT_CONFIG = {
    "port": 53318,
    "localsend_port": 53317,
    "sender_alias": f"TailSendBox-{socket.gethostname()}",
    "default_target": "all",
    "default_mode": "auto",
    "prefer_localsend": True,
    "fallback_taildrop": True,
    "auto_push": True,
    "poll_interval_sec": 5,
    "watch_interval_sec": 3,
    "max_attempts": 5,
    "retry_backoff_sec": 30,
    "auth_token": "",
    "max_upload_mb": 2048,
    "outbox_dir": str(BASE_DIR / "outbox"),
    "upload_dir": str(BASE_DIR / "upload"),
    "extra_watch_dirs": [],
    "search_roots": [],
    "tailscale_exe": "",
    "devices": [],
}


def find_tailscale_exe() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in TAILSCALE_EXE_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    return None


def load_config(config_path: str | Path | None = None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg["devices"] = list(DEFAULT_CONFIG["devices"])
    cfg["extra_watch_dirs"] = list(DEFAULT_CONFIG["extra_watch_dirs"])
    cfg["search_roots"] = list(DEFAULT_CONFIG["search_roots"])
    target_path = Path(config_path) if config_path is not None else CONFIG_PATH
    try:
        with target_path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            cfg.update(loaded)
    except (OSError, ValueError):
        pass
    # Normalize mode / default_mode compatibility
    if "mode" in cfg and "default_mode" not in cfg:
        cfg["default_mode"] = cfg["mode"]
    elif "default_mode" in cfg and "mode" not in cfg:
        cfg["mode"] = cfg["default_mode"]
    if not cfg.get("tailscale_exe"):
        exe = find_tailscale_exe()
        if exe:
            cfg["tailscale_exe"] = exe
    return cfg


def save_config(cfg: dict, config_path: str | Path | None = None) -> None:
    target_path = Path(config_path) if config_path is not None else CONFIG_PATH
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with target_path.open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def ensure_dirs(cfg: dict) -> None:
    paths = [
        DATA_DIR,
        Path(cfg.get("outbox_dir") or (BASE_DIR / "outbox")),
        Path(cfg.get("upload_dir") or (BASE_DIR / "upload")),
    ]
    for path in paths:
        Path(path).mkdir(parents=True, exist_ok=True)
