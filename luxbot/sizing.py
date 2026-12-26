from __future__ import annotations

"""Risk-based position sizing and session balance-stop rules for LuxBot."""

from dataclasses import asdict, dataclass
from typing import Any

CAPITAL_FIXED = "fixed"
CAPITAL_AVAILABLE = "available"
_CAPITAL_SOURCES = frozenset({CAPITAL_FIXED, CAPITAL_AVAILABLE})
_CAPITAL_ALIASES = {
    "live": CAPITAL_AVAILABLE,
    "realtime": CAPITAL_AVAILABLE,
    "balance": CAPITAL_AVAILABLE,
    "avail": CAPITAL_AVAILABLE,
}

RISK_PCT = "risk_pct"
RISK_USD = "risk_usd"
METHODS = (RISK_PCT, RISK_USD)

AVAIL_PCT_DEFAULT = 50.0
AVAIL_PCT_MAX = 100.0
SLIPPAGE_PCT_MAX = 20.0

BALANCE_WALLET = "wallet"
BALANCE_MARGIN = "margin"
DEFAULT_TAKER_FEE_PCT = 0.05


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _pos(value: Any, default: float = 0.0) -> float:
    return max(0.0, _f(value, default))


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def normalize_method(value: Any) -> str:
    m = str(value or RISK_PCT).strip().lower()
    return m if m in METHODS else RISK_PCT


def normalize_capital_source(value: Any) -> str:
    s = str(value or CAPITAL_AVAILABLE).strip().lower()
    s = _CAPITAL_ALIASES.get(s, s)
    return s if s in _CAPITAL_SOURCES else CAPITAL_AVAILABLE


def normalize_leverage_mode(value: Any) -> str:
    s = str(value or "").strip().lower()
    if s in ("custom", "fixed"):
        return "custom"
    return "max"


def normalize_balance_source(value: Any, default: str = BALANCE_WALLET) -> str:
    raw = str(value or "").strip().lower()
    if raw == "wallet":
        return BALANCE_WALLET
    if raw == "margin":
        return BALANCE_MARGIN
    return BALANCE_MARGIN if default == BALANCE_MARGIN else BALANCE_WALLET


def clamp_avail_pct(value: Any, default: float = AVAIL_PCT_DEFAULT) -> float:
    if value is None or value == "":
        pct = float(default)
    else:
        pct = _f(value, default)
    if pct <= 0:
        return 0.0
    return min(pct, AVAIL_PCT_MAX)


def clamp_slippage_pct(value: Any) -> float:
    if value is None or value == "" or isinstance(value, bool):
        return 0.0
    pct = _f(value, 0.0)
    if pct <= 0:
        return 0.0
    return round(min(pct, SLIPPAGE_PCT_MAX), 4)


@dataclass
class SizingConfig:
    method: str = RISK_PCT
    capital_source: str = CAPITAL_AVAILABLE
    equity: float = 1_000.0
    avail_pct: float = AVAIL_PCT_DEFAULT
    risk_pct: float = 1.0
    risk_usd: float = 10.0
    leverage: float = 10.0
    leverage_mode: str = "max"  # "max" | "custom"
    max_slippage_pct: float = 0.3  # 0 = off; >0 = LIMIT IOC cap %
    fallback_stop_pct: float = 1.0
    taker_fee_pct: float = DEFAULT_TAKER_FEE_PCT

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "SizingConfig":
        d = d or {}
        return cls(
            method=normalize_method(d.get("method")),
            capital_source=normalize_capital_source(
                d.get("capital_source", d.get("capital_mode"))
            ),
            equity=_pos(d.get("equity"), 1_000.0),
            avail_pct=clamp_avail_pct(d.get("avail_pct")),
            risk_pct=_pos(d.get("risk_pct"), 1.0),
            risk_usd=_pos(d.get("risk_usd"), 10.0),
            leverage=max(1.0, _f(d.get("leverage"), 10.0)),
            leverage_mode=normalize_leverage_mode(d.get("leverage_mode")),
            max_slippage_pct=clamp_slippage_pct(d.get("max_slippage_pct")),
            fallback_stop_pct=_pos(d.get("fallback_stop_pct", d.get("stop_pct")), 1.0),
            taker_fee_pct=_pos(d.get("taker_fee_pct"), DEFAULT_TAKER_FEE_PCT),
        )


@dataclass
class Limits:
    max_positions: int = 5
    session_loss_usd: float = 0.0
    session_profit_usd: float = 0.0
    session_loss_source: str = BALANCE_WALLET
    session_profit_source: str = BALANCE_MARGIN

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Limits":
        d = d or {}
        return cls(
            max_positions=max(0, _int(d.get("max_positions"), 5)),
            session_loss_usd=_pos(d.get("session_loss_usd"), 0.0),
            session_profit_usd=_pos(d.get("session_profit_usd"), 0.0),
            session_loss_source=normalize_balance_source(
                d.get("session_loss_source"), BALANCE_WALLET
            ),
            session_profit_source=normalize_balance_source(
                d.get("session_profit_source"), BALANCE_MARGIN
            ),
        )


def balance_stop_hit(
    *,
    anchor: dict[str, Any] | None,
    current: dict[str, Any] | None,
    limits: Limits,
) -> str:
    """Return reason string if session loss or profit target is reached, else ''."""
    if not isinstance(anchor, dict) or not isinstance(current, dict):
        return ""
    if limits.session_loss_usd > 0:
        src = normalize_balance_source(limits.session_loss_source, BALANCE_WALLET)
        try:
            now = float(current[src])
            base = float(anchor[src])
            if now <= base - limits.session_loss_usd:
                return f"session loss limit reached (-{limits.session_loss_usd:g} USDT on {src})"
        except (KeyError, TypeError, ValueError):
            pass
    if limits.session_profit_usd > 0:
        src = normalize_balance_source(limits.session_profit_source, BALANCE_MARGIN)
        try:
            now = float(current[src])
            base = float(anchor[src])
            if now >= base + limits.session_profit_usd:
                return f"session profit target reached (+{limits.session_profit_usd:g} USDT on {src})"
        except (KeyError, TypeError, ValueError):
            pass
    return ""


def resolve_equity(
    config: SizingConfig, *, available_balance: float | None = None
) -> dict[str, Any]:
    src = normalize_capital_source(config.capital_source)
    fixed = _pos(config.equity)
    if src == CAPITAL_FIXED:
        return {"ok": fixed > 0, "equity": fixed, "source": CAPITAL_FIXED}

    pct = clamp_avail_pct(config.avail_pct)
    if pct <= 0:
        return {"ok": False, "equity": 0.0, "source": "none", "error": "no_avail_pct"}
    if available_balance is None:
        return {
            "ok": False,
            "equity": 0.0,
            "source": "none",
            "error": "no_available_balance",
            "avail_pct": pct,
        }
    live = _f(available_balance, -1.0)
    if live < 0:
        return {
            "ok": False,
            "equity": 0.0,
            "source": "none",
            "error": "no_available_balance",
            "avail_pct": pct,
        }
    used = live * (pct / 100.0)
    return {
        "ok": used > 0,
        "equity": used,
        "source": "available_balance",
        "live_balance": live,
        "avail_pct": pct,
    }


def compute_sizing(
    config: SizingConfig,
    *,
    price: float,
    stop_pct: float | None = None,
    tp_pct: float | None = None,
    available_balance: float | None = None,
    effective_leverage: float | None = None,
    cap_by_leverage: bool = True,
) -> dict[str, Any]:
    """Compute contract quantity and post-fee risk/reward breakdown."""
    method = normalize_method(config.method)
    px = _pos(price)
    if px <= 0:
        return {"ok": False, "error": "bad_price", "method": method}

    eq_info = resolve_equity(config, available_balance=available_balance)
    equity = _pos(eq_info.get("equity"))
    if method == RISK_PCT and not eq_info.get("ok"):
        return {
            "ok": False,
            "error": eq_info.get("error") or "no_equity",
            "method": method,
            "equity_source": eq_info.get("source"),
        }

    stop = abs(_f(stop_pct, 0.0))
    if stop <= 0:
        stop = _pos(config.fallback_stop_pct, 0.0)
    if stop <= 0:
        return {"ok": False, "error": "no_stop_distance", "method": method}

    lev = max(1.0, _pos(effective_leverage if effective_leverage is not None else config.leverage, 1.0))
    stop_distance = px * (stop / 100.0)

    if method == RISK_PCT:
        target_loss = equity * (_pos(config.risk_pct) / 100.0)
        raw_qty = target_loss / stop_distance if stop_distance > 0 else 0.0
        basis = f"risk {target_loss:,.2f} USDT at SL ({config.risk_pct:g}% of {equity:,.2f} USDT)"
    else:
        target_loss = _pos(config.risk_usd)
        raw_qty = target_loss / stop_distance if stop_distance > 0 else 0.0
        basis = f"risk {target_loss:,.2f} USDT at SL"

    if raw_qty <= 0:
        return {"ok": False, "error": "zero_qty", "method": method, "basis": basis}

    qty = raw_qty
    capped_by: list[str] = []
    if cap_by_leverage and equity > 0:
        buying_power = equity * lev
        if qty * px > buying_power:
            qty = buying_power / px
            capped_by.append("margin_capacity")

    qty = round(qty, 8)
    notional = qty * px
    margin_used = notional / lev
    fee_rate = _pos(config.taker_fee_pct, DEFAULT_TAKER_FEE_PCT) / 100.0
    fee_usd = notional * fee_rate * 2.0

    loss_at_stop = qty * stop_distance
    tp = abs(_f(tp_pct, 0.0)) if tp_pct is not None else 0.0
    profit_at_tp = (qty * px * (tp / 100.0)) if tp > 0 else None

    return {
        "ok": True,
        "method": method,
        "basis": basis,
        "qty": qty,
        "raw_qty": raw_qty,
        "price": px,
        "notional": round(notional, 4),
        "margin_used": round(margin_used, 4),
        "leverage": lev,
        "equity": round(equity, 4),
        "equity_source": eq_info.get("source"),
        "stop_pct": round(stop, 4),
        "tp_pct": round(tp, 4) if tp > 0 else None,
        "loss_at_stop": round(loss_at_stop, 4),
        "profit_at_tp": round(profit_at_tp, 4) if profit_at_tp is not None else None,
        "fee_usd": round(fee_usd, 4),
        "net_loss_at_stop": round(loss_at_stop + fee_usd, 4),
        "net_profit_at_tp": (
            round(profit_at_tp - fee_usd, 4) if profit_at_tp is not None else None
        ),
        "capped_by": capped_by,
    }
