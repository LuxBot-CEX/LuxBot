from __future__ import annotations

"""Local Binance Futures USDT-M (Live & Demo) REST adapter for LuxBot.

API keys remain strictly on the local machine and are only used to sign
HTTPS requests sent directly to official Binance Futures endpoints.
"""

import hashlib
import hmac
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from luxbot.paths import normalize_exchange_slots, slot_has_keys
from luxbot.symbol_filters import SymbolFilters, parse_symbol_info, snap_order

VENUE_LIVE = "binance_futures"
VENUE_DEMO = "binance_futures_demo"

FAPI_LIVE = "https://fapi.binance.com"
FAPI_DEMO = "https://demo-fapi.binance.com"

FILLS_LOG_MAX_BYTES = 32 * 1024 * 1024
FILLS_LOG_KEEP_BYTES = 16 * 1024 * 1024

_FUTURES_ALGO_TYPES = frozenset(
    {"STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT", "TRAILING_STOP_MARKET"}
)
_ORDER_PRICE_KEYS = ("avgPrice", "price", "stopPrice", "triggerPrice", "actualPrice")
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
)


def normalize_venue(raw: Any, *, demo: bool = False) -> str:
    text = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    if demo or text in (VENUE_DEMO, "binance_future_demo", "demo", "testnet"):
        return VENUE_DEMO
    return VENUE_LIVE


def venue_label(venue: Any) -> str:
    return (
        "Binance Futures Demo"
        if normalize_venue(venue) == VENUE_DEMO
        else "Binance Futures Live"
    )


def venue_base_url(venue: Any) -> str:
    return FAPI_DEMO if normalize_venue(venue) == VENUE_DEMO else FAPI_LIVE


def trim_fills_log(
    path: Path,
    *,
    max_bytes: int = FILLS_LOG_MAX_BYTES,
    keep_bytes: int = FILLS_LOG_KEEP_BYTES,
) -> None:
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= max_bytes:
        return
    keep = max(1, min(int(keep_bytes), int(max_bytes)))
    tmp = path.with_name(path.name + ".tmp")
    try:
        with path.open("rb") as src:
            src.seek(max(0, size - keep))
            data = src.read()
        nl = data.find(b"\n")
        if 0 <= nl < len(data) - 1:
            data = data[nl + 1 :]
        with tmp.open("wb") as dst:
            dst.write(data)
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def append_fills_log(path: Path, row: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        trim_fills_log(path)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _trade_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def positive_px(v: Any) -> float | None:
    if isinstance(v, str) and not v.strip():
        return None
    x = _trade_float(v)
    if x is None or x <= 0:
        return None
    return x


def order_fill_price(raw: dict[str, Any] | None) -> float | None:
    if not isinstance(raw, dict):
        return None
    for key in _ORDER_PRICE_KEYS:
        px = positive_px(raw.get(key))
        if px is not None:
            return px
    return None


def _side_binance(side: str) -> str:
    s = (side or "").strip().lower()
    if s in ("short", "sell"):
        return "SELL"
    return "BUY"


def _fmt_qty(qty: float) -> str:
    q = float(qty)
    if q >= 1:
        s = f"{q:.6f}".rstrip("0").rstrip(".")
    else:
        s = f"{q:.8f}".rstrip("0").rstrip(".")
    return s or "0"


def _normalize_order_status(raw: dict[str, Any]) -> str:
    status = str(raw.get("status") or raw.get("algoStatus") or "UNKNOWN").lower()
    if status in ("filled", "triggered", "finished", "executed", "completed"):
        return "filled"
    if status in (
        "new",
        "partially_filled",
        "pending_new",
        "waiting",
        "pending",
        "live",
        "working",
        "new_order",
        "triggering",
    ):
        return "submitted"
    if status in ("canceled", "cancelled", "expired", "rejected"):
        return "canceled" if status != "rejected" else "rejected"
    return status or "ok"


def parse_future_account_numbers(acc: dict[str, Any]) -> dict[str, float | None]:
    def one(key: str) -> float | None:
        if key not in acc or acc.get(key) in (None, ""):
            return None
        try:
            return float(acc[key])
        except (TypeError, ValueError):
            return None

    return {
        "wallet": one("totalWalletBalance"),
        "margin": one("totalMarginBalance"),
        "available": one("availableBalance"),
    }


def _position_risk_rows(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, dict) or not raw.get("ok"):
        return None
    rows: Any = None
    if isinstance(raw.get("raw"), list):
        rows = raw["raw"]
    elif isinstance(raw.get("positions"), list):
        rows = raw["positions"]
    elif isinstance(raw.get("symbol"), str):
        rows = [raw]
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


@dataclass
class OrderResult:
    ok: bool
    order_id: str
    symbol: str
    side: str
    qty: float
    price: float | None
    status: str
    note: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ExchangeAPI(Protocol):
    def place_market(
        self, *, symbol: str, side: str, qty: float, ref_price: float | None = None
    ) -> OrderResult: ...

    def place_limit_ioc(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        ref_price: float | None = None,
    ) -> OrderResult: ...

    def place_reduce_market(
        self, *, symbol: str, side: str, qty: float
    ) -> OrderResult: ...

    def place_take_profit(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult: ...

    def place_stop_loss(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult: ...

    def cancel_order(self, *, symbol: str, order_id: str) -> OrderResult: ...

    def get_order(self, *, symbol: str, order_id: str) -> OrderResult: ...

    def get_available_balance(self, *, asset: str = "USDT") -> dict[str, Any]: ...


class MockExchange:
    """In-memory deterministic exchange adapter for dry-run tests."""

    def __init__(
        self,
        data_dir: Path,
        *,
        name: str = "mock",
        mock_available: float = 10_000.0,
    ) -> None:
        self.name = name
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.data_dir / "fills.jsonl"
        self.n_orders = 0
        self._open: dict[str, dict[str, Any]] = {}
        self._filled: dict[str, dict[str, Any]] = {}
        self._mock_quotes: dict[str, tuple[float, float]] = {}
        self._filters_by_symbol: dict[str, SymbolFilters] = {}
        self.mock_available = float(mock_available)
        self.fail_entry: bool = False
        self.fail_sl_code: int | None = None
        self.fail_sl_always: bool = False

    def get_symbol_filters(self, symbol: str) -> SymbolFilters | None:
        sym = str(symbol or "").upper().replace("/", "")
        return self._filters_by_symbol.get(sym)

    def get_book_ticker(self, symbol: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
        del timeout
        sym = str(symbol or "").upper().replace("/", "")
        q = self._mock_quotes.get(sym)
        if not q:
            return None
        return {"ok": True, "symbol": sym, "bid": float(q[0]), "ask": float(q[1])}

    def get_available_balance(self, *, asset: str = "USDT") -> dict[str, Any]:
        bal = max(0.0, float(self.mock_available))
        return {
            "ok": True,
            "asset": (asset or "USDT").upper(),
            "available": bal,
            "wallet": bal,
            "margin": bal,
            "source": "mock",
        }

    def get_future_account_numbers(self, *, timeout: float = 10.0) -> dict[str, Any]:
        del timeout
        bal = max(0.0, float(self.mock_available))
        return {"ok": True, "wallet": bal, "margin": bal, "available": bal}

    def open_position_snapshot(self) -> dict[str, Any] | None:
        return {"count": 0, "symbols": []}

    def set_leverage(self, *, symbol: str, leverage: float) -> dict[str, Any]:
        return {"ok": True, "symbol": symbol, "leverage": int(leverage)}

    def place_market(
        self, *, symbol: str, side: str, qty: float, ref_price: float | None = None
    ) -> OrderResult:
        self.n_orders += 1
        sym = str(symbol).upper().replace("/", "")
        filt = self.get_symbol_filters(sym)
        if filt is not None:
            snapped = snap_order(
                qty=qty,
                price=None,
                stop_price=None,
                ref_price=ref_price,
                order_type="MARKET",
                filt=filt,
            )
            if not snapped.get("ok"):
                return OrderResult(
                    ok=False,
                    order_id="",
                    symbol=sym,
                    side=side,
                    qty=float(snapped["qty"]),
                    price=ref_price,
                    status="rejected",
                    note=str(snapped.get("error") or "filter rejected"),
                )
            qty = float(snapped["qty"])
        if self.fail_entry or qty <= 0:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="rejected",
                note="mock entry rejected",
            )
        oid = uuid.uuid4().hex[:12]
        res = OrderResult(
            ok=True,
            order_id=oid,
            symbol=sym,
            side=side,
            qty=float(qty),
            price=float(ref_price) if ref_price is not None else None,
            status="filled",
            note="mock market fill",
            raw={"adapter": self.name, "type": "market"},
        )
        append_fills_log(self.log_path, res.to_dict())
        return res

    def place_limit_ioc(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        ref_price: float | None = None,
    ) -> OrderResult:
        self.n_orders += 1
        sym = str(symbol).upper().replace("/", "")
        filt = self.get_symbol_filters(sym)
        if filt is not None:
            rounding = "down" if _side_binance(side) == "BUY" else "up"
            snapped = snap_order(
                qty=qty,
                price=price,
                stop_price=None,
                ref_price=ref_price if ref_price is not None else price,
                order_type="LIMIT",
                filt=filt,
                price_rounding=rounding,
            )
            if not snapped.get("ok"):
                return OrderResult(
                    ok=False,
                    order_id="",
                    symbol=sym,
                    side=side,
                    qty=float(snapped["qty"]),
                    price=ref_price,
                    status="rejected",
                    note=str(snapped.get("error") or "filter rejected"),
                )
            qty = float(snapped["qty"])
            if snapped.get("price") is not None:
                price = float(snapped["price"])
        if self.fail_entry:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="rejected",
                note="mock entry rejected",
            )
        q = self._mock_quotes.get(sym)
        is_buy = _side_binance(side) == "BUY"
        if q is not None:
            mkt_px = float(q[1]) if is_buy else float(q[0])
            crossed = (
                (mkt_px <= float(price) + 1e-12)
                if is_buy
                else (mkt_px >= float(price) - 1e-12)
            )
            if not crossed:
                return OrderResult(
                    ok=False,
                    order_id=uuid.uuid4().hex[:12],
                    symbol=sym,
                    side=side,
                    qty=0.0,
                    price=None,
                    status="expired_ioc",
                    note="IOC canceled: market price exceeded max slippage cap",
                    raw={"status": "EXPIRED", "executedQty": "0"},
                )
            fill_px = mkt_px
        else:
            fill_px = float(ref_price if ref_price is not None else price)
        oid = uuid.uuid4().hex[:12]
        res = OrderResult(
            ok=True,
            order_id=oid,
            symbol=sym,
            side=side,
            qty=float(qty),
            price=fill_px,
            status="filled",
            note="mock limit ioc fill",
            raw={"status": "FILLED", "executedQty": str(qty)},
        )
        append_fills_log(self.log_path, res.to_dict())
        return res

    def place_reduce_market(
        self, *, symbol: str, side: str, qty: float
    ) -> OrderResult:
        self.n_orders += 1
        oid = uuid.uuid4().hex[:12]
        res = OrderResult(
            ok=True,
            order_id=oid,
            symbol=str(symbol).upper().replace("/", ""),
            side=side,
            qty=float(qty),
            price=None,
            status="filled",
            note="mock reduce-only market fill",
            raw={"reduce_only": True},
        )
        append_fills_log(self.log_path, res.to_dict())
        return res

    def place_stop_loss(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult:
        self.n_orders += 1
        sym = str(symbol).upper().replace("/", "")
        if self.fail_sl_code is not None:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=stop_price,
                status="rejected",
                note="Order would immediately trigger." if self.fail_sl_code == -2021 else "SL rejected",
                raw={"code": self.fail_sl_code, "msg": "Order would immediately trigger."},
            )
        if self.fail_sl_always:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=stop_price,
                status="rejected",
                note="mock SL permanent failure",
                raw={"code": -1111, "msg": "Precision is over the maximum"},
            )
        return self._place_prot(symbol=sym, side=side, qty=qty, stop_price=stop_price, kind="stop_loss")

    def place_take_profit(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult:
        self.n_orders += 1
        sym = str(symbol).upper().replace("/", "")
        return self._place_prot(symbol=sym, side=side, qty=qty, stop_price=stop_price, kind="take_profit")

    def _place_prot(
        self, *, symbol: str, side: str, qty: float, stop_price: float, kind: str
    ) -> OrderResult:
        oid = uuid.uuid4().hex[:12]
        res = OrderResult(
            ok=True,
            order_id=oid,
            symbol=symbol,
            side=side,
            qty=float(qty),
            price=float(stop_price),
            status="submitted",
            note=f"mock {kind} @ {stop_price}",
            raw={"type": kind, "stop_price": stop_price},
        )
        self._open[oid] = res.to_dict()
        append_fills_log(self.log_path, res.to_dict())
        return res

    def cancel_order(self, *, symbol: str, order_id: str) -> OrderResult:
        oid = str(order_id or "")
        prev = self._open.pop(oid, None)
        if not prev:
            return OrderResult(
                ok=False,
                order_id=oid,
                symbol=str(symbol).upper(),
                side="",
                qty=0.0,
                price=None,
                status="not_found",
                note="not open",
            )
        return OrderResult(
            ok=True,
            order_id=oid,
            symbol=str(symbol).upper(),
            side=str(prev.get("side") or ""),
            qty=float(prev.get("qty") or 0),
            price=prev.get("price"),
            status="canceled",
            note="mock canceled",
        )

    def get_order(self, *, symbol: str, order_id: str) -> OrderResult:
        oid = str(order_id or "")
        prev = self._open.get(oid)
        if prev:
            return OrderResult(
                ok=True,
                order_id=oid,
                symbol=str(symbol).upper(),
                side=str(prev.get("side") or ""),
                qty=float(prev.get("qty") or 0),
                price=prev.get("price"),
                status="submitted",
            )
        done = self._filled.get(oid)
        if done:
            return OrderResult(
                ok=True,
                order_id=oid,
                symbol=str(symbol).upper(),
                side=str(done.get("side") or ""),
                qty=float(done.get("qty") or 0),
                price=done.get("price"),
                status="filled",
            )
        return OrderResult(
            ok=False,
            order_id=oid,
            symbol=str(symbol).upper(),
            side="",
            qty=0.0,
            price=None,
            status="not_found",
        )

    def find_open_stop_order(self, *, symbol: str, exit_side: str) -> str:
        del symbol, exit_side
        return ""


class BinanceFuturesExchange:
    """Binance USD-M Futures Live & Demo REST execution client."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        data_dir: Path,
        venue: str = VENUE_LIVE,
        base_url: str | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.data_dir / "fills.jsonl"
        trim_fills_log(self.log_path)
        self.venue_code = normalize_venue(venue)
        self.base = (base_url or venue_base_url(self.venue_code)).rstrip("/")
        self.n_orders = 0
        self._order_path = "/fapi/v1/order"
        self._filters_by_symbol: dict[str, SymbolFilters] = {}
        self._filters_ts: float = 0.0

    def _public_get(self, path: str, timeout: float = 12.0) -> dict[str, Any]:
        url = f"{self.base}{path}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = json.loads(r.read().decode() or "{}")
            return raw if isinstance(raw, dict) else {"ok": False}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def get_symbol_filters(self, symbol: str) -> SymbolFilters | None:
        sym = str(symbol or "").upper().replace("/", "")
        now = time.time()
        cached = self._filters_by_symbol.get(sym)
        fresh = self._filters_ts == 0 or (now - self._filters_ts) < 3600
        if isinstance(cached, SymbolFilters) and fresh:
            return cached
        raw = self._public_get("/fapi/v1/exchangeInfo")
        symbols = raw.get("symbols") if isinstance(raw.get("symbols"), list) else []
        if not symbols:
            return cached if isinstance(cached, SymbolFilters) else None
        self._filters_by_symbol = {}
        self._filters_ts = now
        found = None
        for row in symbols:
            if not isinstance(row, dict):
                continue
            parsed = parse_symbol_info(row)
            if parsed.symbol:
                self._filters_by_symbol[parsed.symbol] = parsed
            if parsed.symbol == sym:
                found = parsed
        return found or self._filters_by_symbol.get(sym)

    def get_book_ticker(self, symbol: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
        sym = str(symbol or "").upper().replace("/", "")
        if not sym:
            return None
        url = f"{self.base}/fapi/v1/ticker/bookTicker?symbol={urllib.parse.quote(sym)}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = json.loads(r.read().decode() or "{}")
            if not isinstance(raw, dict):
                return None
            bid = positive_px(raw.get("bidPrice"))
            ask = positive_px(raw.get("askPrice"))
            if bid is None or ask is None:
                return None
            return {"ok": True, "symbol": sym, "bid": bid, "ask": ask}
        except Exception:
            return None

    def read_symbol_max_leverage(self, symbol: str, *, timeout: float = 8.0) -> int | None:
        sym = str(symbol or "").upper().replace("/", "")
        raw = self._signed_raw(
            method="GET",
            path="/fapi/v1/leverageBracket",
            params={"symbol": sym},
            timeout=timeout,
        )
        if not isinstance(raw, dict) or not raw.get("ok"):
            return None
        data = raw.get("raw")
        rows: list[Any] = []
        if isinstance(data, list) and data and isinstance(data[0], dict):
            rows = data[0].get("brackets") or []
        elif isinstance(raw.get("brackets"), list):
            rows = raw.get("brackets") or []
        mx = 0
        for b in rows:
            if not isinstance(b, dict):
                continue
            try:
                mx = max(mx, int(float(b.get("initialLeverage") or 0)))
            except (TypeError, ValueError):
                continue
        return mx if mx > 0 else None

    def set_leverage(self, *, symbol: str, leverage: float) -> dict[str, Any]:
        try:
            lev = max(1, min(125, int(float(leverage))))
        except (TypeError, ValueError):
            lev = 5
        return self._signed_raw(
            method="POST",
            path="/fapi/v1/leverage",
            params={"symbol": str(symbol).upper().replace("/", ""), "leverage": lev},
        )

    def get_future_account_numbers(self, *, timeout: float = 15.0) -> dict[str, Any]:
        acc = self._signed_raw(
            method="GET", path="/fapi/v2/account", params={}, timeout=float(timeout)
        )
        if not acc.get("ok"):
            return {"ok": False, "error": acc.get("error") or "balance_fetch_failed"}
        return {"ok": True, **parse_future_account_numbers(acc)}

    def get_available_balance(self, *, asset: str = "USDT") -> dict[str, Any]:
        want = (asset or "USDT").upper()
        acc = self._signed_raw(method="GET", path="/fapi/v2/account", params={})
        if acc.get("ok"):
            try:
                avail = float(acc.get("availableBalance") or 0)
                wallet = float(
                    acc.get("totalWalletBalance")
                    or acc.get("totalMarginBalance")
                    or avail
                )
                margin = float(acc.get("totalMarginBalance") or wallet)
                return {
                    "ok": True,
                    "asset": want,
                    "available": avail,
                    "wallet": wallet,
                    "margin": margin,
                    "source": "binance_futures_account",
                }
            except (TypeError, ValueError):
                pass
        raw = self._signed_raw(method="GET", path="/fapi/v2/balance", params={})
        if not raw.get("ok"):
            return {
                "ok": False,
                "asset": want,
                "available": 0.0,
                "error": acc.get("error") or raw.get("error") or "balance_fetch_failed",
            }
        items = raw.get("raw") if isinstance(raw.get("raw"), list) else []
        for row in items:
            if not isinstance(row, dict):
                continue
            if str(row.get("asset") or "").upper() != want:
                continue
            avail = float(row.get("availableBalance") or row.get("maxWithdrawAmount") or 0)
            wallet = float(row.get("balance") or row.get("walletBalance") or avail)
            return {
                "ok": True,
                "asset": want,
                "available": avail,
                "wallet": wallet,
                "margin": wallet,
                "source": "binance_futures_balance",
            }
        return {"ok": False, "asset": want, "available": 0.0, "error": f"asset_{want}_not_found"}

    def open_position_snapshot(self) -> dict[str, Any] | None:
        raw = self._signed_raw(method="GET", path="/fapi/v2/positionRisk", params={})
        rows = _position_risk_rows(raw)
        if rows is None:
            return None
        symbols: list[str] = []
        details: list[dict[str, Any]] = []
        for row in rows:
            try:
                amt = float(row.get("positionAmt") or 0)
            except (TypeError, ValueError):
                amt = 0.0
            if abs(amt) <= 0:
                continue
            sym = str(row.get("symbol") or "").upper().replace("/", "")
            side = "LONG" if amt > 0 else "SHORT"
            symbols.append(sym)
            details.append(
                {
                    "symbol": sym,
                    "side": side,
                    "qty": abs(amt),
                    "entry_price": positive_px(row.get("entryPrice")),
                    "unrealized_pnl": _trade_float(row.get("unRealizedProfit")),
                }
            )
        return {"count": len(details), "symbols": symbols, "positions": details}

    def position_side_qty(self, *, symbol: str, side: str) -> dict[str, Any] | None:
        sym = str(symbol or "").upper().replace("/", "")
        want = "short" if str(side or "").lower() == "short" else "long"
        raw = self._signed_raw(
            method="GET", path="/fapi/v2/positionRisk", params={"symbol": sym}
        )
        rows = _position_risk_rows(raw)
        if rows is None:
            return None
        qty = 0.0
        for row in rows:
            if str(row.get("symbol") or "").upper().replace("/", "") != sym:
                continue
            try:
                amt = float(row.get("positionAmt") or 0)
            except (TypeError, ValueError):
                continue
            ps = str(row.get("positionSide") or "BOTH").upper()
            if ps == "LONG":
                row_side, mag = "long", abs(amt)
            elif ps == "SHORT":
                row_side, mag = "short", abs(amt)
            elif amt > 0:
                row_side, mag = "long", amt
            elif amt < 0:
                row_side, mag = "short", abs(amt)
            else:
                continue
            if row_side == want and mag > 0:
                qty += mag
        return {"open": qty > 0, "qty": qty}

    def place_market(
        self, *, symbol: str, side: str, qty: float, ref_price: float | None = None
    ) -> OrderResult:
        return self._order(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type="MARKET",
            price=None,
            ref_price=ref_price,
        )

    def place_reduce_market(
        self, *, symbol: str, side: str, qty: float
    ) -> OrderResult:
        return self._order(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type="MARKET",
            price=None,
            ref_price=None,
            reduce_only=True,
            skip_filters=True,
        )

    def place_limit_ioc(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        ref_price: float | None = None,
    ) -> OrderResult:
        rounding = "down" if _side_binance(side) == "BUY" else "up"
        return self._order(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type="LIMIT",
            price=price,
            ref_price=ref_price if ref_price is not None else price,
            time_in_force="IOC",
            price_rounding=rounding,
        )

    def place_take_profit(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult:
        return self._order(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type="TAKE_PROFIT_MARKET",
            price=None,
            ref_price=stop_price,
            stop_price=stop_price,
            close_position=True,
        )

    def place_stop_loss(
        self, *, symbol: str, side: str, qty: float, stop_price: float
    ) -> OrderResult:
        return self._order(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type="STOP_MARKET",
            price=None,
            ref_price=stop_price,
            stop_price=stop_price,
            close_position=True,
        )

    def cancel_order(self, *, symbol: str, order_id: str) -> OrderResult:
        oid = str(order_id or "")
        sym = str(symbol).upper().replace("/", "")
        if oid:
            algo = self._signed(
                method="DELETE",
                path="/fapi/v1/algoOrder",
                params={"symbol": sym, "algoId": oid},
                side="",
                qty=0.0,
                ref_price=None,
                note_prefix="cancel-algo",
            )
            if algo.ok:
                return algo
        return self._signed(
            method="DELETE",
            path=self._order_path,
            params={"symbol": sym, "orderId": oid},
            side="",
            qty=0.0,
            ref_price=None,
            note_prefix="cancel",
        )

    def get_order(self, *, symbol: str, order_id: str) -> OrderResult:
        oid = str(order_id or "")
        sym = str(symbol).upper().replace("/", "")
        algo: OrderResult | None = None
        if oid:
            algo = self._signed(
                method="GET",
                path="/fapi/v1/algoOrder",
                params={"symbol": sym, "algoId": oid},
                side="",
                qty=0.0,
                ref_price=None,
                note_prefix="get-algo",
            )
            if algo.ok or algo.status == "error":
                return algo
        reg = self._signed(
            method="GET",
            path=self._order_path,
            params={"symbol": sym, "orderId": oid},
            side="",
            qty=0.0,
            ref_price=None,
            note_prefix="get",
        )
        if reg.ok or reg.status == "error":
            return reg
        return algo if (algo is not None and oid) else reg

    def find_open_stop_order(self, *, symbol: str, exit_side: str) -> str:
        sym = str(symbol or "").upper().replace("/", "")
        if not sym:
            return ""
        want_side = _side_binance(exit_side)
        for path, id_key in (
            ("/fapi/v1/openAlgoOrders", "algoId"),
            ("/fapi/v1/openOrders", "orderId"),
        ):
            raw = self._signed_raw(method="GET", path=path, params={"symbol": sym})
            if not isinstance(raw, dict) or not raw.get("ok"):
                continue
            rows = raw.get("raw")
            if isinstance(rows, dict):
                rows = rows.get("orders") or rows.get("data") or []
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                otype = str(row.get("orderType") or row.get("type") or "").upper()
                if otype not in ("STOP_MARKET", "STOP"):
                    continue
                rside = str(row.get("side") or "").upper()
                if rside and rside != want_side:
                    continue
                is_close = str(row.get("closePosition") or "").lower() == "true" or (
                    row.get("closePosition") is True
                )
                is_reduce = str(row.get("reduceOnly") or "").lower() == "true" or (
                    row.get("reduceOnly") is True
                )
                if not (is_close or is_reduce):
                    continue
                found_id = str(
                    row.get(id_key) or row.get("algoId") or row.get("orderId") or ""
                ).strip()
                if found_id:
                    return found_id
        return ""

    def _sign(self, query: str) -> str:
        return hmac.new(
            self.api_secret.encode("utf-8"),
            query.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _signed_raw(
        self, *, method: str, path: str, params: dict[str, Any], timeout: float = 20.0
    ) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            return {"ok": False, "error": "missing_keys"}
        p = dict(params)
        p["timestamp"] = int(time.time() * 1000)
        p.setdefault("recvWindow", 5000)
        query = urllib.parse.urlencode(p)
        sig = self._sign(query)
        url = f"{self.base}{path}?{query}&signature={sig}"
        req = urllib.request.Request(
            url, method=method, data=b"" if method == "POST" else None
        )
        req.add_header("X-MBX-APIKEY", self.api_key)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = json.loads(r.read().decode() or "{}")
            if isinstance(raw, dict):
                raw["ok"] = True
                return raw
            return {"ok": True, "raw": raw}
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                err = json.loads(body)
            except Exception:
                err = {"body": body}
            full_msg = str(err.get("msg") or body)
            return {
                "ok": False,
                "error": full_msg[:300],
                "code": err.get("code"),
                "ip": extract_exchange_ip(full_msg),
            }
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def _signed(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, Any],
        side: str,
        qty: float,
        ref_price: float | None,
        note_prefix: str = "",
    ) -> OrderResult:
        sym = str(params.get("symbol") or "")
        if not self.api_key or not self.api_secret:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="rejected",
                note="missing api_key/api_secret in local config",
            )
        p = dict(params)
        p["timestamp"] = int(time.time() * 1000)
        p.setdefault("recvWindow", 5000)
        query = urllib.parse.urlencode(p)
        sig = self._sign(query)
        url = f"{self.base}{path}?{query}&signature={sig}"
        req = urllib.request.Request(
            url, method=method, data=b"" if method == "POST" else None
        )
        req.add_header("X-MBX-APIKEY", self.api_key)
        if method in ("POST", "DELETE"):
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = json.loads(r.read().decode() or "{}")
            if not isinstance(raw, dict):
                raw = {"raw": raw}
            st = _normalize_order_status(raw)
            avg = order_fill_price(raw)
            oid = str(
                raw.get("orderId")
                or raw.get("algoId")
                or raw.get("clientAlgoId")
                or raw.get("clientOrderId")
                or params.get("orderId")
                or params.get("algoId")
                or ""
            )
            qty_out = float(
                raw.get("origQty")
                or raw.get("executedQty")
                or raw.get("quantity")
                or qty
                or 0
            )
            ok_flag = True
            note_txt = f"binance futures {note_prefix}".strip()
            if str(params.get("timeInForce") or "").upper() == "IOC":
                exec_q = _trade_float(raw.get("executedQty"))
                if exec_q is not None and exec_q > 0:
                    qty_out = float(exec_q)
                    if st in ("canceled", "expired"):
                        st = "filled"
                elif st in ("canceled", "expired", "rejected") or (
                    exec_q is not None and exec_q <= 0
                ):
                    ok_flag = False
                    qty_out = 0.0
                    st = "expired_ioc"
                    note_txt = "IOC canceled: market price exceeded max slippage cap"
            res = OrderResult(
                ok=ok_flag,
                order_id=oid,
                symbol=sym,
                side=side or str(raw.get("side") or "").lower(),
                qty=qty_out,
                price=avg,
                status=st,
                note=note_txt,
                raw=raw,
            )
            append_fills_log(self.log_path, res.to_dict())
            return res
        except urllib.error.HTTPError as e:
            http_code = int(getattr(e, "code", 0) or 0)
            body = e.read().decode(errors="replace")
            try:
                err = json.loads(body)
            except Exception:
                err = {"body": body}
            b_code = err.get("code") if isinstance(err, dict) else None
            if (
                http_code >= 500
                or http_code in (408, 429)
                or b_code in (-1000, -1001, -1003, -1006, -1007, -1008, -1016, -1021)
            ):
                err_status = "error"
            elif b_code in (-2013, -2026):
                err_status = "not_found"
            else:
                err_status = "rejected"
            return OrderResult(
                ok=False,
                order_id=str(params.get("orderId") or params.get("algoId") or ""),
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status=err_status,
                note=str(err.get("msg") or body)[:300],
                raw=err if isinstance(err, dict) else {},
            )
        except Exception as e:
            return OrderResult(
                ok=False,
                order_id=str(params.get("orderId") or params.get("algoId") or ""),
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="error",
                note=str(e)[:300],
            )

    def _order(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        order_type: str,
        price: float | None,
        ref_price: float | None,
        stop_price: float | None = None,
        reduce_only: bool = False,
        close_position: bool = False,
        skip_filters: bool = False,
        time_in_force: str = "GTC",
        price_rounding: str = "nearest",
    ) -> OrderResult:
        self.n_orders += 1
        sym = str(symbol).upper().replace("/", "")
        if not self.api_key or not self.api_secret:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="rejected",
                note="missing api_key/api_secret",
            )
        if qty <= 0 and not close_position:
            return OrderResult(
                ok=False,
                order_id="",
                symbol=sym,
                side=side,
                qty=qty,
                price=ref_price,
                status="rejected",
                note="qty<=0",
            )

        qty_str = _fmt_qty(qty)
        price_str = _fmt_qty(float(price or 0)) if price is not None else None
        stop_str = (
            _fmt_qty(float(stop_price or ref_price or 0))
            if (stop_price is not None or ref_price is not None)
            else None
        )
        filt = None if skip_filters else self.get_symbol_filters(sym)
        if close_position:
            tick = float(getattr(filt, "tick_size", 0) or 0) if filt is not None else 0.0
            if tick <= 0:
                return OrderResult(
                    ok=False,
                    order_id="",
                    symbol=sym,
                    side=side,
                    qty=qty,
                    price=ref_price if ref_price is not None else stop_price,
                    status="rejected",
                    note=f"symbol {sym} not available on this venue",
                )
        if filt is not None:
            snapped = snap_order(
                qty=qty,
                price=price,
                stop_price=stop_price,
                ref_price=ref_price,
                order_type=order_type,
                filt=filt,
                price_rounding=price_rounding,
            )
            qty = float(snapped["qty"])
            if snapped.get("price") is not None:
                price = snapped["price"]
            if snapped.get("stop_price") is not None:
                stop_price = snapped["stop_price"]
            qty_str = str(snapped.get("qty_str") or qty_str)
            if snapped.get("price_str"):
                price_str = snapped["price_str"]
            if snapped.get("stop_str"):
                stop_str = snapped["stop_str"]
            if close_position and not stop_str:
                return OrderResult(
                    ok=False,
                    order_id="",
                    symbol=sym,
                    side=side,
                    qty=qty,
                    price=ref_price if ref_price is not None else stop_price,
                    status="rejected",
                    note=f"missing tickSize for {sym}",
                )
            if not close_position and not snapped.get("ok"):
                return OrderResult(
                    ok=False,
                    order_id="",
                    symbol=sym,
                    side=side,
                    qty=qty,
                    price=ref_price if ref_price is not None else stop_price,
                    status="rejected",
                    note=str(snapped.get("error") or "symbol filter check failed"),
                )

        if str(order_type).upper() in _FUTURES_ALGO_TYPES:
            return self._send_algo_order(
                symbol=sym,
                side=side,
                qty=qty,
                qty_str=qty_str,
                order_type=str(order_type).upper(),
                stop_str=stop_str,
                stop_price=stop_price,
                ref_price=ref_price,
                reduce_only=reduce_only,
                close_position=close_position,
            )

        params: dict[str, Any] = {
            "symbol": sym,
            "side": _side_binance(side),
            "type": order_type,
            "quantity": qty_str,
        }
        if order_type == "LIMIT":
            params["timeInForce"] = str(time_in_force or "GTC").upper()
            params["price"] = price_str or _fmt_qty(float(price or 0))
        if order_type == "MARKET" or (
            order_type == "LIMIT" and str(time_in_force or "").upper() == "IOC"
        ):
            params["newOrderRespType"] = "RESULT"
        if reduce_only:
            params["reduceOnly"] = "true"

        return self._signed(
            method="POST",
            path=self._order_path,
            params=params,
            side=side,
            qty=qty,
            ref_price=ref_price if ref_price is not None else stop_price,
            note_prefix=order_type.lower(),
        )

    def _send_algo_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        qty_str: str,
        order_type: str,
        stop_str: str | None,
        stop_price: float | None,
        ref_price: float | None,
        reduce_only: bool,
        close_position: bool = False,
    ) -> OrderResult:
        trigger = stop_str or _fmt_qty(float(stop_price or ref_price or 0))
        params: dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": _side_binance(side),
            "type": order_type,
            "triggerPrice": trigger,
            "workingType": "CONTRACT_PRICE",
        }
        if close_position:
            params["closePosition"] = "true"
        else:
            params["quantity"] = qty_str
            if reduce_only:
                params["reduceOnly"] = "true"
        return self._signed(
            method="POST",
            path="/fapi/v1/algoOrder",
            params=params,
            side=side,
            qty=qty,
            ref_price=ref_price if ref_price is not None else stop_price,
            note_prefix=f"algo {order_type.lower()}",
        )


def build_exchange(cfg: dict[str, Any], data_dir: Path) -> ExchangeAPI:
    ex = cfg.get("exchange") if isinstance(cfg.get("exchange"), dict) else {}
    adapter = str(ex.get("adapter") or "binance").lower()
    if adapter == "mock":
        sizing = cfg.get("sizing") if isinstance(cfg.get("sizing"), dict) else {}
        return MockExchange(
            data_dir,
            name="mock",
            mock_available=float(sizing.get("equity") or 10_000.0),
        )
    slots = normalize_exchange_slots(cfg)
    primary = slots[0] if slot_has_keys(slots[0]) else (slots[1] if slot_has_keys(slots[1]) else slots[0])
    venue = normalize_venue(primary.get("venue"), demo=bool(ex.get("demo")))
    return BinanceFuturesExchange(
        api_key=str(primary.get("api_key") or ""),
        api_secret=str(primary.get("api_secret") or ""),
        data_dir=data_dir,
        venue=venue,
        base_url=str(ex.get("base_url") or "") or None,
    )


def build_slot_exchanges(cfg: dict[str, Any], data_dir: Path) -> dict[int, ExchangeAPI]:
    """Build exchange adapters keyed by slot number (1 and 2) for all configured slots."""
    ex = cfg.get("exchange") if isinstance(cfg.get("exchange"), dict) else {}
    if str(ex.get("adapter") or "binance").lower() == "mock":
        return {1: build_exchange(cfg, data_dir)}
    slots = normalize_exchange_slots(cfg)
    out: dict[int, ExchangeAPI] = {}
    for idx, slot in enumerate(slots, start=1):
        if slot_has_keys(slot) and not bool(slot.get("disabled")):
            out[idx] = BinanceFuturesExchange(
                api_key=str(slot.get("api_key") or ""),
                api_secret=str(slot.get("api_secret") or ""),
                data_dir=data_dir,
                venue=normalize_venue(slot.get("venue")),
            )
    if not out:
        out[1] = build_exchange(cfg, data_dir)
    return out


def probe_slot_snapshot(
    slot: dict[str, Any],
    *,
    data_dir: Path,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Fetch account health, wallet/available USDT, and open positions in parallel for 1 API slot."""
    if not slot_has_keys(slot):
        return {"state": "missing", "detail": "", "wallet": None, "available": None, "margin": None, "open_count": 0, "open_symbols": []}
    venue = normalize_venue(slot.get("venue"))
    client = BinanceFuturesExchange(
        api_key=str(slot.get("api_key") or ""),
        api_secret=str(slot.get("api_secret") or ""),
        data_dir=data_dir,
        venue=venue,
    )

    def _acc() -> dict[str, Any]:
        return client._signed_raw(method="GET", path="/fapi/v2/account", params={}, timeout=timeout)

    def _pos() -> dict[str, Any] | None:
        return client.open_position_snapshot()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_acc = pool.submit(_acc)
        f_pos = pool.submit(_pos)
        acc = f_acc.result()
        snap = f_pos.result()

    if not isinstance(acc, dict) or not acc.get("ok"):
        err = classify_exchange_error(
            str(acc.get("error") or "") if isinstance(acc, dict) else "",
            code=acc.get("code") if isinstance(acc, dict) else None,
            ip=str(acc.get("ip") or "") if isinstance(acc, dict) else "",
        )
        return {"state": "error", "detail": err, "wallet": None, "available": None, "margin": None, "open_count": 0, "open_symbols": []}

    nums = parse_future_account_numbers(acc)
    return {
        "state": "ok",
        "detail": venue_label(venue),
        "wallet": nums.get("wallet"),
        "available": nums.get("available"),
        "margin": nums.get("margin"),
        "open_count": int(snap.get("count") or 0) if isinstance(snap, dict) else 0,
        "open_symbols": list(snap.get("symbols") or []) if isinstance(snap, dict) else [],
    }


def probe_all_slots_parallel(
    cfg: dict[str, Any], *, data_dir: Path, timeout: float = 5.0
) -> dict[int, dict[str, Any]]:
    """Probe both API slots concurrently so total wall-clock latency stays under 1 single RTT."""
    ex = cfg.get("exchange") if isinstance(cfg.get("exchange"), dict) else {}
    if str(ex.get("adapter") or "binance").lower() == "mock":
        m = build_exchange(cfg, data_dir)
        bal = m.get_available_balance(asset="USDT")
        return {
            1: {
                "state": "ok",
                "detail": "Mock Exchange",
                "wallet": bal.get("wallet"),
                "available": bal.get("available"),
                "margin": bal.get("margin"),
                "open_count": 0,
                "open_symbols": [],
            },
            2: {"state": "missing", "detail": "", "wallet": None, "available": None, "margin": None, "open_count": 0, "open_symbols": []},
        }
    slots = normalize_exchange_slots(cfg)
    results: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = {
            idx: pool.submit(probe_slot_snapshot, slot, data_dir=data_dir, timeout=timeout)
            for idx, slot in enumerate(slots, start=1)
        }
        for idx, fut in futs.items():
            try:
                results[idx] = fut.result()
            except Exception as exc:
                results[idx] = {
                    "state": "error",
                    "detail": classify_exchange_error(str(exc)),
                    "wallet": None,
                    "available": None,
                    "margin": None,
                    "open_count": 0,
                    "open_symbols": [],
                }
    return results


def extract_exchange_ip(text: str) -> str:
    raw = text or ""
    marked = re.search(r"(?i)request\s*ip\s*[:=]\s*(\S+)", raw)
    if marked:
        hit = _IPV4_RE.search(marked.group(1).strip(" .,;"))
        if hit:
            return hit.group(0)
    hit = _IPV4_RE.search(raw)
    return hit.group(0) if hit else ""


def classify_exchange_error(msg: str, *, code: Any = None, ip: str = "") -> str:
    m = (msg or "").lower()
    c = str(code or "")
    found = (ip or "").strip() or extract_exchange_ip(msg or "")
    if "missing_keys" in m:
        return "API key not configured"
    if c == "-1022" or "signature" in m:
        return "Invalid API secret (signature mismatch)"
    if c == "-2014" or "api-key format" in m:
        return "Invalid API key format"
    if c == "-1021" or "timestamp" in m or "recvwindow" in m:
        return "System clock out of sync (-1021)"
    if c == "-1003" or "too many" in m or "rate limit" in m:
        return "Exchange rate limit (-1003)"
    if any(w in m for w in ("timed out", "timeout", "unreachable", "connection")):
        return "Network timeout reaching Binance"
    if c == "-2015" or "invalid api-key" in m or "whitelist" in m or "untrusted ip" in m:
        if found:
            return f"Rejected by Binance (check key/Futures permission/IP {found})"
        return "Rejected by Binance (check key, Futures permission, or IP whitelist)"
    return f"Rejected by Binance ({found})" if found else "Rejected by Binance"


def probe_exchange_api(
    cfg: dict[str, Any], *, timeout: float = 6.0
) -> tuple[str, str]:
    """Verify local API credentials directly against Binance."""
    ex = cfg.get("exchange") if isinstance(cfg.get("exchange"), dict) else {}
    key = str(ex.get("api_key") or "").strip()
    secret = str(ex.get("api_secret") or "").strip()
    if not key or not secret:
        return "missing", "API key not configured"
    if str(ex.get("adapter") or "").lower() == "mock":
        return "ok", "Mock Exchange"
    venue = normalize_venue(ex.get("venue"), demo=bool(ex.get("demo")))
    tmp_dir = Path(tempfile.gettempdir()) / f"luxbot-probe-{os.getpid()}"
    client = BinanceFuturesExchange(
        api_key=key,
        api_secret=secret,
        data_dir=tmp_dir,
        venue=venue,
    )
    raw = client._signed_raw(
        method="GET", path="/fapi/v2/account", params={}, timeout=timeout
    )
    if raw.get("ok"):
        return "ok", venue_label(venue)
    return (
        "error",
        classify_exchange_error(
            str(raw.get("error") or ""),
            code=raw.get("code"),
            ip=str(raw.get("ip") or ""),
        ),
    )


def verify_key_against_venues(
    api_key: str, api_secret: str, chosen_venue: str, *, timeout: float = 5.0
) -> tuple[bool, str, dict[str, Any] | None]:
    """Cross-verify Live vs Demo keys and return (ok, detail, initial_snapshot_or_None)."""
    target = normalize_venue(chosen_venue)
    tmp_dir = Path(tempfile.gettempdir()) / f"luxbot-probe-{os.getpid()}"
    slot_try = {"api_key": api_key, "api_secret": api_secret, "venue": target}
    snap = probe_slot_snapshot(slot_try, data_dir=tmp_dir, timeout=timeout)
    if snap.get("state") == "ok":
        return True, str(snap.get("detail") or venue_label(target)), snap

    opposite = VENUE_DEMO if target == VENUE_LIVE else VENUE_LIVE
    opp_cfg = {
        "exchange": {"api_key": api_key, "api_secret": api_secret, "venue": opposite}
    }
    opp_st, _ = probe_exchange_api(opp_cfg, timeout=3.5)
    if opp_st == "ok":
        if target == VENUE_LIVE:
            return (
                False,
                "This key belongs to Binance Futures Demo — please select Demo venue instead of Live.",
                None,
            )
        return (
            False,
            "This key belongs to Binance Futures Live (real funds) — refusing to attach it to Demo mode.",
            None,
        )
    return False, str(snap.get("detail") or "Rejected by Binance"), None
