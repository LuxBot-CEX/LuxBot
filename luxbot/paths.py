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
    """Restrict config file readability to the current OS user (strictly windowless on Windows)."""
    try:
        if sys.platform == "win32":
            username = os.environ.get("USERNAME") or ""
            domain = os.environ.get("USERDOMAIN") or ""
            principal = f"{domain}\\{username}" if domain and username else username
            if principal:
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                subprocess.run(
                    [
                        "icacls",
                        str(path),
                        "/inheritance:r",
                        "/grant:r",
                        f"{principal}:(F)",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    startupinfo=si,
                    creationflags=0x08000000,  # CREATE_NO_WINDOW
                    check=False,
                    timeout=5,
                )
        else:
            os.chmod(path, 0o600)
    except Exception:
        pass


def empty_slot(venue: str = "binance_futures_demo") -> dict[str, Any]:
    return {
        "venue": str(venue or "binance_futures_demo"),
        "api_key": "",
        "api_secret": "",
        "note": "",
        "disabled": False,
    }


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
            "slots": [empty_slot(), empty_slot()],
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


def normalize_exchange_slots(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Ensure `cfg['exchange']['slots']` always has 2 normalized slot dicts and mirrors slot 1."""
    ex = cfg.get("exchange")
    if not isinstance(ex, dict):
        ex = {"adapter": "binance", "venue": "binance_futures_demo", "api_key": "", "api_secret": "", "note": ""}
        cfg["exchange"] = ex

    raw_slots = ex.get("slots")
    slots: list[dict[str, Any]] = []
    if isinstance(raw_slots, list):
        for i in range(2):
            item = raw_slots[i] if i < len(raw_slots) and isinstance(raw_slots[i], dict) else empty_slot()
            slots.append(
                {
                    "venue": str(item.get("venue") or "binance_futures_demo"),
                    "api_key": str(item.get("api_key") or "").strip(),
                    "api_secret": str(item.get("api_secret") or "").strip(),
                    "note": str(item.get("note") or "").strip()[:60],
                    "disabled": bool(item.get("disabled", False)),
                }
            )
    else:
        slots = [empty_slot(), empty_slot()]

    # Migrate legacy top-level key into slot 1 if slot 1 is empty
    top_k = str(ex.get("api_key") or "").strip()
    top_s = str(ex.get("api_secret") or "").strip()
    if top_k and top_s and not (slots[0]["api_key"] and slots[0]["api_secret"]):
        slots[0]["api_key"] = top_k
        slots[0]["api_secret"] = top_s
        slots[0]["venue"] = str(ex.get("venue") or "binance_futures_demo")
        slots[0]["note"] = str(ex.get("note") or "").strip()[:60]
        slots[0]["disabled"] = False

    # Mirror primary active slot into top-level fields for backward compatibility
    primary = slots[0] if (slots[0]["api_key"] and slots[0]["api_secret"]) else (
        slots[1] if (slots[1]["api_key"] and slots[1]["api_secret"]) else slots[0]
    )
    ex["slots"] = slots
    ex["venue"] = primary["venue"]
    ex["api_key"] = primary["api_key"]
    ex["api_secret"] = primary["api_secret"]
    ex["note"] = primary["note"]
    return slots


def slot_has_keys(slot: dict[str, Any] | None) -> bool:
    if not isinstance(slot, dict):
        return False
    return bool(str(slot.get("api_key") or "").strip() and str(slot.get("api_secret") or "").strip())


def set_exchange_slot(
    cfg: dict[str, Any],
    slot_num: int,
    *,
    venue: str,
    api_key: str,
    api_secret: str,
    note: str = "",
) -> list[dict[str, Any]]:
    slots = normalize_exchange_slots(cfg)
    idx = 0 if int(slot_num) != 2 else 1
    slots[idx] = {
        "venue": str(venue or "binance_futures_demo"),
        "api_key": str(api_key or "").strip(),
        "api_secret": str(api_secret or "").strip(),
        "note": str(note or "").strip()[:60],
        "disabled": False,
    }
    cfg["exchange"]["slots"] = slots
    return normalize_exchange_slots(cfg)


def clear_exchange_slot(cfg: dict[str, Any], slot_num: int) -> list[dict[str, Any]]:
    slots = normalize_exchange_slots(cfg)
    idx = 0 if int(slot_num) != 2 else 1
    slots[idx] = empty_slot()
    cfg["exchange"]["slots"] = slots
    return normalize_exchange_slots(cfg)


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_config_path()
    base = default_config()
    if not target.is_file():
        normalize_exchange_slots(base)
        return base
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = _deep_merge(base, raw)
            normalize_exchange_slots(merged)
            return merged
    except Exception:
        pass
    normalize_exchange_slots(base)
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
