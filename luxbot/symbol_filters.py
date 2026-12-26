from __future__ import annotations

"""Binance LOT_SIZE / PRICE_FILTER / MIN_NOTIONAL — snap quantity and price before sending."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _step_of(value: Any) -> Decimal:
    d = _dec(value)
    if d <= 0:
        return Decimal("0")
    return d.normalize()


def _round_mode(rounding: str) -> str:
    if rounding == "down":
        return ROUND_DOWN
    if rounding == "up":
        return ROUND_CEILING
    return ROUND_HALF_UP


def snap_to_step(value: float, step: float, *, rounding: str = "down") -> float:
    step_d = _step_of(step)
    if step_d <= 0:
        return float(value)
    n = (_dec(value) / step_d).to_integral_value(rounding=_round_mode(rounding))
    return float(n * step_d)


def format_to_step(value: float, step: float, *, rounding: str = "down") -> str:
    """Decimal string matching the step's precision (no scientific notation)."""
    step_d = _step_of(step)
    val = _dec(value)
    if step_d <= 0:
        return format(val.normalize(), "f")
    snapped = (val / step_d).to_integral_value(rounding=_round_mode(rounding)) * step_d
    exp = step_d.as_tuple().exponent
    prec = -exp if isinstance(exp, int) and exp < 0 else 0
    return f"{snapped:.{prec}f}"


def fmt_plain(value: Any) -> str:
    """Human-readable quantity/price string without floating-point dust."""
    try:
        return format(_dec(value).normalize(), "f")
    except Exception:
        return str(value)


@dataclass
class SymbolFilters:
    symbol: str = ""
    step_size: float = 0.0
    min_qty: float = 0.0
    max_qty: float = 0.0
    market_step_size: float = 0.0
    market_min_qty: float = 0.0
    market_max_qty: float = 0.0
    tick_size: float = 0.0
    min_price: float = 0.0
    max_price: float = 0.0
    min_notional: float = 0.0


def parse_symbol_info(info: dict[str, Any] | None) -> SymbolFilters:
    info = info or {}
    filt = SymbolFilters(symbol=str(info.get("symbol") or "").upper())
    for row in info.get("filters") or []:
        if not isinstance(row, dict):
            continue
        ft = str(row.get("filterType") or "")
        if ft == "LOT_SIZE":
            filt.step_size = float(_dec(row.get("stepSize")))
            filt.min_qty = float(_dec(row.get("minQty")))
            filt.max_qty = float(_dec(row.get("maxQty")))
        elif ft == "MARKET_LOT_SIZE":
            filt.market_step_size = float(_dec(row.get("stepSize")))
            filt.market_min_qty = float(_dec(row.get("minQty")))
            filt.market_max_qty = float(_dec(row.get("maxQty")))
        elif ft == "PRICE_FILTER":
            filt.tick_size = float(_dec(row.get("tickSize")))
            filt.min_price = float(_dec(row.get("minPrice")))
            filt.max_price = float(_dec(row.get("maxPrice")))
        elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
            n = row.get("notional", row.get("minNotional"))
            v = float(_dec(n))
            if v > 0:
                filt.min_notional = v
    if filt.step_size <= 0:
        try:
            qp = int(info.get("quantityPrecision"))
        except (TypeError, ValueError):
            qp = -1
        if qp >= 0:
            filt.step_size = float(Decimal(10) ** -qp)
            if filt.min_qty <= 0:
                filt.min_qty = filt.step_size
    if filt.tick_size <= 0:
        try:
            pp = int(info.get("pricePrecision"))
        except (TypeError, ValueError):
            pp = -1
        if pp >= 0:
            filt.tick_size = float(Decimal(10) ** -pp)
    return filt


def _lot_for_order(filt: SymbolFilters, order_type: str) -> tuple[float, float, float]:
    marketish = str(order_type or "").upper() in (
        "MARKET",
        "STOP_MARKET",
        "TAKE_PROFIT_MARKET",
    )
    if marketish and filt.market_step_size > 0:
        return (
            filt.market_step_size,
            filt.market_min_qty or filt.min_qty,
            filt.market_max_qty or filt.max_qty,
        )
    return filt.step_size, filt.min_qty, filt.max_qty


def snap_order(
    *,
    qty: float,
    price: float | None,
    stop_price: float | None,
    ref_price: float | None,
    order_type: str,
    filt: SymbolFilters,
    price_rounding: str = "nearest",
) -> dict[str, Any]:
    """Floor qty to stepSize; round prices to tickSize; reject below minQty or MIN_NOTIONAL."""
    step, min_qty, max_qty = _lot_for_order(filt, order_type)
    qty_f = float(qty or 0)
    if step > 0:
        qty_f = snap_to_step(qty_f, step, rounding="down")
    if max_qty > 0 and qty_f > max_qty:
        qty_f = snap_to_step(max_qty, step, rounding="down") if step > 0 else max_qty

    px = float(price) if price is not None else None
    sp = float(stop_price) if stop_price is not None else None
    if filt.tick_size > 0:
        if px is not None and px > 0:
            px = snap_to_step(px, filt.tick_size, rounding=price_rounding)
        if sp is not None and sp > 0:
            sp = snap_to_step(sp, filt.tick_size, rounding="nearest")

    qty_str = (
        format_to_step(qty_f, step, rounding="down")
        if step > 0
        else format(Decimal(str(qty_f)), "f")
    )
    price_str = (
        format_to_step(px, filt.tick_size, rounding=price_rounding)
        if px is not None and filt.tick_size > 0
        else None
    )
    stop_str = (
        format_to_step(sp, filt.tick_size, rounding="nearest")
        if sp is not None and filt.tick_size > 0
        else None
    )

    if qty_f <= 0 or (min_qty > 0 and qty_f + 1e-15 < min_qty):
        return {
            "ok": False,
            "qty": qty_f,
            "price": px,
            "stop_price": sp,
            "qty_str": qty_str,
            "price_str": price_str,
            "stop_str": stop_str,
            "error": f"rounded qty {qty_str} below symbol minQty ({fmt_plain(min_qty)})",
        }

    mark = None
    for cand in (ref_price, px, sp):
        try:
            v = float(cand) if cand is not None else 0.0
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            mark = v
            break
    if filt.min_notional > 0 and mark and mark > 0:
        notional = qty_f * mark
        if notional + 1e-12 < filt.min_notional:
            return {
                "ok": False,
                "qty": qty_f,
                "price": px,
                "stop_price": sp,
                "qty_str": qty_str,
                "price_str": price_str,
                "stop_str": stop_str,
                "error": f"notional {notional:.2f} USDT below symbol minNotional ({filt.min_notional:g} USDT)",
            }

    return {
        "ok": True,
        "qty": qty_f,
        "price": px,
        "stop_price": sp,
        "qty_str": qty_str,
        "price_str": price_str,
        "stop_str": stop_str,
        "error": "",
    }
