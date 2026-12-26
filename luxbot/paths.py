from __future__ import annotations

"""Local configuration storage and strict OS file-permission helpers for LuxBot."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_DIRNAME = ".luxbot"


def luxbot_home() -> Path:
    """Return the local state directory (`~/.luxbot` or `$LUXBOT_HOME`)."""
    env = (os.environ.get("LUXBOT_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / DEFAULT_DIRNAME


def default_config_path() -> Path:
    return luxbot_home() / "config.json"


def lock_file_permissions(path: Path) -> None:
    """Restrict config file readability to the current OS user."""
    try:
        if sys.platform == "win32":
            username = os.environ.get("USERNAME") or ""
            domain = os.environ.get("USERDOMAIN") or ""
            principal = f"{domain}\\{username}" if domain and username else username
            if principal:
                subprocess.run(
                    [
                        "icacls",
                        str(path),
                        "/inheritance:r",
                        "/grant:r",
                        f"{principal}:(F)",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
        else:
            os.chmod(path, 0o600)
    except Exception:
        pass


def default_config() -> dict[str, Any]:
    return {
        "lang": "",
        "armed": False,
        "exchange": {
            "adapter": "binance",
            "venue": "binance_futures_demo",
            "api_key": "",
            "api_secret": "",
            "note": "",
        },
        "source": {
            "stream_enabled": False,
            "stream_url": "",
            "stream_api_key": "",
            "webhook_enabled": False,
            "webhook_host": "127.0.0.1",
            "webhook_port": 8788,
            "webhook_secret": "",
            "close_on_exit_signal": False,
        },
        "sizing": {
            "method": "risk_pct",
            "capital_source": "available",
            "equity": 1000.0,
            "avail_pct": 50.0,
            "risk_pct": 1.0,
            "risk_usd": 10.0,
            "leverage": 10.0,
            "leverage_mode": "max",
            "max_slippage_pct": 0.3,
            "fallback_stop_pct": 1.0,
            "taker_fee_pct": 0.05,
        },
        "limits": {
            "max_positions": 5,
            "session_loss_usd": 0.0,
            "session_profit_usd": 0.0,
            "session_loss_source": "wallet",
            "session_profit_source": "margin",
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_config_path()
    base = default_config()
    if not target.is_file():
        return base
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(base, raw)
    except Exception:
        pass
    return base


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    target = Path(path) if path is not None else default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(target.parent, 0o700)
        except Exception:
            pass
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lock_file_permissions(tmp)
    tmp.replace(target)
    lock_file_permissions(target)
    return target
