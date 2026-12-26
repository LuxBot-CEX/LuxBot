from __future__ import annotations

"""Local Futures execution coordinator with 2-API-slot load balancing & failover for LuxBot.

Safety invariants:
1. Deduplicates `signal_id` across concurrent stream and webhook transports.
2. Enforces `armed` gate, per-slot `max_positions`, and session profit/loss balance stops.
3. Balances entries across configured API slots (API 1 & API 2), overflowing cleanly when
   one slot reaches `max_positions` or already holds the symbol.
4. Enforces `LIMIT IOC` entry slippage cap when `max_slippage_pct > 0`.
5. Places exchange-native Stop-Loss (`STOP_MARKET`) BEFORE Take-Profit (`TAKE_PROFIT_MARKET`):
   - Handles `-2021` (`Order would immediately trigger`) via instant reduce-only Market cut.
   - Handles `-4130` duplicate close-stop by verifying the existing open stop order.
   - Retries transient SL errors up to 3 times; if SL still fails, immediately flattens
     the unprotected position via reduce-only Market and disarms execution.
6. Circuit breaker: disarms after 3 consecutive exchange entry rejections.
7. Background watchdog cleans up sibling TP/SL conditional orders once a position closes.
"""

import collections
import threading
import time
from pathlib import Path
from typing import Any, Callable

from luxbot.daemon import append_persistent_log, read_persistent_logs
from luxbot.exchange import (
    ExchangeAPI,
    OrderResult,
    build_slot_exchanges,
    positive_px,
)
from luxbot.paths import save_config
from luxbot.signals import NormalizedSignal, normalize_signal_payload
from luxbot.sizing import (
    CAPITAL_AVAILABLE,
    Limits,
    SizingConfig,
    balance_stop_hit,
    compute_sizing,
)
from luxbot.symbol_filters import fmt_plain, snap_order


class ExecutionEngine:
    _SL_RETRY_MAX = 3
    _SL_RETRY_DELAYS = (0.35, 0.7)
    _EMERGENCY_CLOSE_RETRIES = 2
    _EMERGENCY_CLOSE_DELAY = 0.25

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        data_dir: Path,
        config_path: Path | None = None,
        exchange: ExchangeAPI | None = None,
        slot_exchanges: dict[int, ExchangeAPI] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.data_dir = data_dir
        self.config_path = config_path
        self.on_log = on_log

        if slot_exchanges:
            self.slot_exchanges: dict[int, ExchangeAPI] = dict(slot_exchanges)
        elif exchange is not None:
            self.slot_exchanges = {1: exchange}
        else:
            self.slot_exchanges = build_slot_exchanges(cfg, data_dir)
        self.exchange: ExchangeAPI = self._primary_exchange()

        self._lock = threading.RLock()
        self._seen_ids: collections.OrderedDict[str, float] = collections.OrderedDict()
        # key: (slot_num, symbol) -> pos record; also tracked by symbol -> slot_num
        self._positions: dict[str, dict[str, Any]] = {}
        self._consec_entry_fails = 0
        self._balance_anchors: dict[int, dict[str, Any]] = {}
        self._logs: collections.deque[str] = collections.deque(maxlen=200)
        for old_line in read_persistent_logs(self.data_dir, limit=80):
            self._logs.append(old_line)

        self._stop_watchdog = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

        if bool(self.cfg.get("armed")):
            self._capture_balance_anchors()

    def _primary_exchange(self) -> ExchangeAPI:
        if 1 in self.slot_exchanges:
            return self.slot_exchanges[1]
        return next(iter(self.slot_exchanges.values()))

    @property
    def armed(self) -> bool:
        return bool(self.cfg.get("armed"))

    def recent_logs(self, limit: int = 30) -> list[str]:
        with self._lock:
            items = list(self._logs)
        return items[-limit:]

    def reload_logs_from_disk(self, limit: int = 80) -> bool:
        """Sync recent logs from `luxbot.log` when attached to a running background daemon."""
        disk_lines = read_persistent_logs(self.data_dir, limit=limit)
        with self._lock:
            cur = list(self._logs)[-limit:]
            if disk_lines == cur:
                return False
            self._logs.clear()
            for ln in disk_lines:
                self._logs.append(ln)
            return True

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        with self._lock:
            self._logs.append(line)
        append_persistent_log(self.data_dir, line)
        if self.on_log:
            self.on_log(line)

    def reload_exchange(self) -> None:
        with self._lock:
            self.slot_exchanges = build_slot_exchanges(self.cfg, self.data_dir)
            self.exchange = self._primary_exchange()

    def start_watchdog(self, interval_s: float = 8.0) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._stop_watchdog.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            args=(interval_s,),
            name="luxbot-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._stop_watchdog.set()

    def arm(self) -> tuple[bool, str]:
        with self._lock:
            self.cfg["armed"] = True
            self._consec_entry_fails = 0
            if self.config_path is not None:
                save_config(self.cfg, self.config_path)
        self._capture_balance_anchors()
        slots_str = "+".join(f"API {n}" for n in sorted(self.slot_exchanges))
        self.log(f"[ARMED] Order execution ENABLED ({slots_str}).")
        return True, "Execution armed"

    def disarm(self, reason: str = "manual disarm") -> None:
        with self._lock:
            was_armed = bool(self.cfg.get("armed"))
            self.cfg["armed"] = False
            if self.config_path is not None:
                try:
                    save_config(self.cfg, self.config_path)
                except Exception:
                    pass
        if was_armed:
            self.log(f"[DISARMED] Order execution PAUSED ({reason}).")

    def _capture_balance_anchors(self) -> None:
        for slot_n, exch in list(self.slot_exchanges.items()):
            fn = getattr(exch, "get_future_account_numbers", None)
            if callable(fn):
                try:
                    nums = fn(timeout=8.0)
                    if isinstance(nums, dict) and nums.get("ok"):
                        self._balance_anchors[slot_n] = nums
                except Exception:
                    pass

    def _mark_seen(self, signal_id: str) -> bool:
        if not signal_id:
            return True
        with self._lock:
            if signal_id in self._seen_ids:
                return False
            self._seen_ids[signal_id] = time.time()
            while len(self._seen_ids) > 2048:
                self._seen_ids.popitem(last=False)
            return True

    def _slot_tag(self, slot_n: int) -> str:
        return f"[API {slot_n}] " if len(self.slot_exchanges) > 1 else ""

    def handle_signal(
        self, sig: NormalizedSignal, transport: str = "stream"
    ) -> dict[str, Any]:
        if sig.kind == "invalid":
            return {"ok": False, "error": sig.error}
        if sig.kind == "heartbeat":
            return {"ok": True, "skipped": True, "reason": "heartbeat"}
        if not self._mark_seen(sig.signal_id):
            return {"ok": True, "skipped": True, "reason": "duplicate_signal_id"}

        if sig.kind == "exit":
            return self._handle_exit_signal(sig, transport)
        return self._handle_entry_signal(sig, transport)

    def _handle_exit_signal(
        self, sig: NormalizedSignal, transport: str
    ) -> dict[str, Any]:
        src_cfg = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        close_enabled = bool(src_cfg.get("close_on_exit_signal", False))
        if not self.armed or not close_enabled:
            self.log(
                f"[{transport.upper()}] Exit signal {sig.symbol} ({sig.outcome}) observed "
                f"(close_on_exit={'ON' if close_enabled else 'OFF'}, armed={'ON' if self.armed else 'OFF'})."
            )
            return {"ok": True, "skipped": True, "reason": "exit_close_disabled_or_disarmed"}

        with self._lock:
            tracked = self._positions.get(sig.symbol)

        slot_n = int(tracked.get("slot") or 1) if tracked else next(iter(sorted(self.slot_exchanges)))
        exch = self.slot_exchanges.get(slot_n) or self._primary_exchange()
        side = sig.side or (str(tracked.get("side")) if tracked else "")
        qty = float(tracked.get("qty") or 0.0) if tracked else 0.0

        pos_fn = getattr(exch, "position_side_qty", None)
        if callable(pos_fn) and side:
            live_pos = pos_fn(symbol=sig.symbol, side=side)
            if isinstance(live_pos, dict):
                if not live_pos.get("open"):
                    self._cleanup_tracked_position(sig.symbol)
                    return {"ok": True, "skipped": True, "reason": "position_already_flat"}
                qty = float(live_pos.get("qty") or qty)

        if qty <= 0 or not side:
            return {"ok": True, "skipped": True, "reason": "no_matching_open_position"}

        exit_side = "short" if side == "long" else "long"
        res = exch.place_reduce_market(symbol=sig.symbol, side=exit_side, qty=qty)
        if res.ok:
            self._cleanup_tracked_position(sig.symbol, cancel_legs=True)
            self.log(
                f"[EXIT] {self._slot_tag(slot_n)}Closed {sig.symbol} ({side.upper()}) qty={fmt_plain(qty)} on {sig.outcome} signal."
            )
            return {"ok": True, "closed": True, "slot": slot_n, "order_id": res.order_id}

        self.log(f"[EXIT] {self._slot_tag(slot_n)}Failed to close {sig.symbol}: {res.note}")
        return {"ok": False, "slot": slot_n, "error": res.note}

    def _resolve_symbol_leverage(
        self,
        exch: ExchangeAPI,
        symbol: str,
        sizing_cfg: SizingConfig,
        *,
        apply_on_exchange: bool,
    ) -> float:
        lev = sizing_cfg.leverage
        if sizing_cfg.leverage_mode == "max":
            max_fn = getattr(exch, "read_symbol_max_leverage", None)
            if callable(max_fn):
                mx = max_fn(symbol)
                if isinstance(mx, (int, float)) and mx > 0:
                    lev = float(mx)
        if apply_on_exchange:
            set_fn = getattr(exch, "set_leverage", None)
            if callable(set_fn):
                try:
                    set_fn(symbol=symbol, leverage=lev)
                except Exception:
                    pass
        return max(1.0, float(lev))

    def _select_slot_for_entry(
        self, symbol: str, limits_cfg: Limits
    ) -> tuple[int | None, ExchangeAPI | None, str]:
        """Fill API 1 first up to max_positions; overflow to API 2 only when API 1 is full."""
        candidates: list[tuple[int, ExchangeAPI]] = []

        with self._lock:
            local_by_slot: dict[int, list[str]] = {n: [] for n in self.slot_exchanges}
            for sym, rec in self._positions.items():
                sn = int(rec.get("slot") or 1)
                if sn in local_by_slot:
                    local_by_slot[sn].append(sym)

        slot_counts: dict[int, int] = {}
        all_open_syms: set[str] = set()
        for slot_n in sorted(self.slot_exchanges):
            exch = self.slot_exchanges[slot_n]
            snap_fn = getattr(exch, "open_position_snapshot", None)
            snap = snap_fn() if callable(snap_fn) else None

            if isinstance(snap, dict):
                open_syms = {str(s).upper() for s in (snap.get("symbols") or [])}
                open_syms.update(local_by_slot.get(slot_n) or [])
                open_count = max(int(snap.get("count") or 0), len(local_by_slot.get(slot_n) or []))
            else:
                open_syms = set(local_by_slot.get(slot_n) or [])
                open_count = len(open_syms)

            all_open_syms.update(open_syms)
            slot_counts[slot_n] = open_count

        # Never open the same symbol simultaneously across API 1 and API 2
        if symbol in all_open_syms:
            return None, None, "symbol_already_open"

        for slot_n in sorted(self.slot_exchanges):
            exch = self.slot_exchanges[slot_n]
            if limits_cfg.max_positions > 0 and slot_counts[slot_n] >= limits_cfg.max_positions:
                continue
            candidates.append((slot_n, exch))

        if not candidates:
            return None, None, "max_positions_reached"

        # Strict slot priority: API 1 first, overflow to API 2 only when API 1 reaches max_positions
        chosen_n, chosen_exch = candidates[0]
        return chosen_n, chosen_exch, ""

    def dry_run_signal(self, raw_payload: Any) -> dict[str, Any]:
        sig = (
            raw_payload
            if isinstance(raw_payload, NormalizedSignal)
            else normalize_signal_payload(raw_payload)
        )
        if sig.kind != "entry":
            return {"ok": False, "error": sig.error or f"signal kind is '{sig.kind}', expected 'entry'"}

        exch = self._primary_exchange()
        sizing_cfg = SizingConfig.from_dict(self.cfg.get("sizing"))
        avail_bal: float | None = None
        if sizing_cfg.capital_source == CAPITAL_AVAILABLE:
            bal = exch.get_available_balance(asset="USDT")
            if bal.get("ok"):
                avail_bal = float(bal.get("available") or 0.0)

        ref_px = sig.entry_price
        quote_fn = getattr(exch, "get_book_ticker", None)
        quote = quote_fn(sig.symbol) if callable(quote_fn) else None
        if ref_px is None and isinstance(quote, dict):
            ref_px = float(quote["ask"] if sig.side == "long" else quote["bid"])
        if not ref_px or ref_px <= 0:
            return {"ok": False, "error": "missing entry_price and live bookTicker unavailable"}

        lev = self._resolve_symbol_leverage(exch, sig.symbol, sizing_cfg, apply_on_exchange=False)
        sized = compute_sizing(
            sizing_cfg,
            price=ref_px,
            stop_pct=sig.sl_pct,
            tp_pct=sig.tp_pct,
            available_balance=avail_bal,
            effective_leverage=lev,
        )
        if not sized.get("ok"):
            return {"ok": False, "error": sized.get("error"), "sizing": sized}

        filt_fn = getattr(exch, "get_symbol_filters", None)
        filt = filt_fn(sig.symbol) if callable(filt_fn) else None
        snapped: dict[str, Any] = {"ok": True, "qty": sized["qty"], "qty_str": fmt_plain(sized["qty"])}
        if filt is not None:
            snapped = snap_order(
                qty=float(sized["qty"]),
                price=ref_px,
                stop_price=None,
                ref_price=ref_px,
                order_type="LIMIT" if sizing_cfg.max_slippage_pct > 0 else "MARKET",
                filt=filt,
            )
            if not snapped.get("ok"):
                return {"ok": False, "error": snapped.get("error"), "sizing": sized}

        ioc_cap_px = None
        if sizing_cfg.max_slippage_pct > 0:
            ioc_cap_px = (
                ref_px * (1.0 + sizing_cfg.max_slippage_pct / 100.0)
                if sig.side == "long"
                else ref_px * (1.0 - sizing_cfg.max_slippage_pct / 100.0)
            )

        return {
            "ok": True,
            "symbol": sig.symbol,
            "side": sig.side.upper(),
            "active_slots": sorted(self.slot_exchanges.keys()),
            "entry_price": ref_px,
            "tp_price": sig.tp_price,
            "sl_price": sig.sl_price,
            "qty": snapped["qty"],
            "qty_str": snapped["qty_str"],
            "notional_usd": round(float(snapped["qty"]) * ref_px, 4),
            "leverage": lev,
            "ioc_cap_price": round(ioc_cap_px, 8) if ioc_cap_px else None,
            "sizing": sized,
        }

    def _handle_entry_signal(
        self, sig: NormalizedSignal, transport: str
    ) -> dict[str, Any]:
        if not self.armed:
            self.log(
                f"[{transport.upper()}] Signal {sig.symbol} {sig.side.upper()} @ {sig.entry_price or 'MKT'} "
                f"(TP={sig.tp_price} SL={sig.sl_price}) skipped — DISARMED."
            )
            return {"ok": False, "skipped": True, "reason": "disarmed"}

        sizing_cfg = SizingConfig.from_dict(self.cfg.get("sizing"))
        limits_cfg = Limits.from_dict(self.cfg.get("limits"))

        # 1. Pick eligible least-loaded API slot (API 1 or API 2)
        slot_n, exch, reject_reason = self._select_slot_for_entry(sig.symbol, limits_cfg)
        if slot_n is None or exch is None:
            if reject_reason == "symbol_already_open":
                self.log(f"[SKIP] {sig.symbol} already has an open position on active API slot(s).")
            else:
                self.log(f"[SKIP] {sig.symbol}: all API slots reached max_positions ({limits_cfg.max_positions}).")
            return {"ok": False, "skipped": True, "reason": reject_reason}

        stag = self._slot_tag(slot_n)

        # 2. Session profit/loss balance stop check for selected slot
        if limits_cfg.session_loss_usd > 0 or limits_cfg.session_profit_usd > 0:
            num_fn = getattr(exch, "get_future_account_numbers", None)
            if callable(num_fn):
                cur_nums = num_fn(timeout=8.0)
                if isinstance(cur_nums, dict) and cur_nums.get("ok"):
                    anchor = self._balance_anchors.setdefault(slot_n, cur_nums)
                    stop_reason = balance_stop_hit(
                        anchor=anchor,
                        current=cur_nums,
                        limits=limits_cfg,
                    )
                    if stop_reason:
                        self.disarm(f"API {slot_n}: {stop_reason}")
                        return {"ok": False, "skipped": True, "reason": "session_balance_stop"}

        # 3. Live bookTicker check (slippage pre-flight & TP/SL boundary check)
        quote_fn = getattr(exch, "get_book_ticker", None)
        quote = quote_fn(sig.symbol) if callable(quote_fn) else None
        live_px: float | None = None
        if isinstance(quote, dict) and quote.get("ok"):
            live_px = float(quote["ask"] if sig.side == "long" else quote["bid"])

        ref_px = sig.entry_price or live_px
        if not ref_px or ref_px <= 0:
            self.log(f"[SKIP] {stag}{sig.symbol}: missing entry_price and no live bookTicker quote.")
            return {"ok": False, "skipped": True, "reason": "no_reference_price"}

        tp_px = sig.tp_price
        sl_px = sig.sl_price
        if tp_px is None and sig.tp_pct:
            tp_px = (
                ref_px * (1.0 + sig.tp_pct / 100.0)
                if sig.side == "long"
                else ref_px * (1.0 - sig.tp_pct / 100.0)
            )
        if sl_px is None and sig.sl_pct:
            sl_px = (
                ref_px * (1.0 - sig.sl_pct / 100.0)
                if sig.side == "long"
                else ref_px * (1.0 + sig.sl_pct / 100.0)
            )

        if live_px is not None:
            if sig.side == "long":
                if (sl_px and live_px <= sl_px) or (tp_px and live_px >= tp_px):
                    self.log(f"[SKIP] {stag}{sig.symbol}: live ask {live_px} outside SL/TP ({sl_px}..{tp_px}).")
                    return {"ok": False, "skipped": True, "reason": "price_outside_tpsl"}
            else:
                if (sl_px and live_px >= sl_px) or (tp_px and live_px <= tp_px):
                    self.log(f"[SKIP] {stag}{sig.symbol}: live bid {live_px} outside TP/SL ({tp_px}..{sl_px}).")
                    return {"ok": False, "skipped": True, "reason": "price_outside_tpsl"}

            if sizing_cfg.max_slippage_pct > 0 and sig.entry_price:
                dev_pct = abs(live_px - sig.entry_price) / sig.entry_price * 100.0
                if dev_pct > sizing_cfg.max_slippage_pct + 1e-9:
                    self.log(
                        f"[SKIP] {stag}{sig.symbol}: deviation {dev_pct:.2f}% exceeds max_slippage {sizing_cfg.max_slippage_pct:g}%."
                    )
                    return {
                        "ok": False,
                        "skipped": True,
                        "reason": "slippage_exceeded",
                        "deviation_pct": round(dev_pct, 4),
                    }

        # 4. Resolve available balance, symbol leverage, and contract sizing on chosen slot
        avail_bal: float | None = None
        if sizing_cfg.capital_source == CAPITAL_AVAILABLE:
            bal = exch.get_available_balance(asset="USDT")
            if not bal.get("ok"):
                self.log(f"[ERROR] {stag}{sig.symbol}: unable to fetch USDT balance ({bal.get('error')}).")
                return {"ok": False, "error": "balance_fetch_failed"}
            avail_bal = float(bal.get("available") or 0.0)

        lev = self._resolve_symbol_leverage(exch, sig.symbol, sizing_cfg, apply_on_exchange=True)
        stop_pct = sig.sl_pct
        if (stop_pct is None or stop_pct <= 0) and sl_px and ref_px > 0:
            stop_pct = abs(ref_px - sl_px) / ref_px * 100.0

        sized = compute_sizing(
            sizing_cfg,
            price=ref_px,
            stop_pct=stop_pct,
            tp_pct=sig.tp_pct,
            available_balance=avail_bal,
            effective_leverage=lev,
        )
        if not sized.get("ok"):
            self.log(f"[SKIP] {stag}{sig.symbol}: sizing rejected ({sized.get('error')}).")
            return {"ok": False, "error": sized.get("error")}

        qty = float(sized["qty"])

        # 5. Submit Entry Order (LIMIT IOC when max_slippage_pct > 0, else MARKET)
        if sizing_cfg.max_slippage_pct > 0 and sig.entry_price and sig.entry_price > 0:
            if sig.side == "long":
                cap_px = sig.entry_price * (1.0 + sizing_cfg.max_slippage_pct / 100.0)
                if tp_px and cap_px >= tp_px:
                    cap_px = sig.entry_price + (tp_px - sig.entry_price) * 0.9
            else:
                cap_px = sig.entry_price * (1.0 - sizing_cfg.max_slippage_pct / 100.0)
                if tp_px and cap_px <= tp_px:
                    cap_px = sig.entry_price - (sig.entry_price - tp_px) * 0.9
            entry_res = exch.place_limit_ioc(
                symbol=sig.symbol,
                side=sig.side,
                qty=qty,
                price=cap_px,
                ref_price=sig.entry_price,
            )
        else:
            entry_res = exch.place_market(
                symbol=sig.symbol,
                side=sig.side,
                qty=qty,
                ref_price=ref_px,
            )

        is_ioc_cancel = (not entry_res.ok) and entry_res.status == "expired_ioc"
        if not entry_res.ok:
            if is_ioc_cancel:
                self.log(
                    f"[IOC-CANCEL] {stag}{sig.symbol} {sig.side.upper()}: canceled (exceeded {sizing_cfg.max_slippage_pct:g}% slippage cap)."
                )
                return {"ok": False, "skipped": True, "reason": "expired_ioc"}

            with self._lock:
                self._consec_entry_fails += 1
                fails = self._consec_entry_fails
            self.log(f"[REJECTED] {stag}{sig.symbol} {sig.side.upper()} entry failed: {entry_res.note}")
            if fails >= 3:
                with self._lock:
                    self._consec_entry_fails = 0
                self.disarm("3 consecutive exchange entry rejections (circuit breaker)")
            return {"ok": False, "slot": slot_n, "error": entry_res.note}

        with self._lock:
            self._consec_entry_fails = 0

        filled_qty = float(entry_res.qty or qty)
        fill_px = positive_px(entry_res.price) or ref_px
        self.log(
            f"[ENTRY OK] {stag}{sig.symbol} {sig.side.upper()} qty={fmt_plain(filled_qty)} @ {fmt_plain(fill_px)} "
            f"(id={entry_res.order_id}, {lev:g}x)"
        )

        if sig.tp_price is None and sig.tp_pct and fill_px > 0:
            tp_px = (
                fill_px * (1.0 + sig.tp_pct / 100.0)
                if sig.side == "long"
                else fill_px * (1.0 - sig.tp_pct / 100.0)
            )
        if sig.sl_price is None and sig.sl_pct and fill_px > 0:
            sl_px = (
                fill_px * (1.0 - sig.sl_pct / 100.0)
                if sig.side == "long"
                else fill_px * (1.0 + sig.sl_pct / 100.0)
            )

        exit_side = "short" if sig.side == "long" else "long"
        pos_record: dict[str, Any] = {
            "slot": slot_n,
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "side": sig.side,
            "exit_side": exit_side,
            "qty": filled_qty,
            "entry_price": fill_px,
            "entry_order_id": entry_res.order_id,
            "sl_price": sl_px,
            "tp_price": tp_px,
            "sl_order_id": "",
            "tp_order_id": "",
            "opened_at": time.time(),
        }

        # 6. SL-FIRST INVARIANT: Place STOP_MARKET before TAKE_PROFIT_MARKET on chosen slot
        if sl_px and sl_px > 0:
            sl_res, sl_err = self._place_sl_with_retry(
                exch=exch,
                symbol=sig.symbol,
                exit_side=exit_side,
                qty=filled_qty,
                sl_px=sl_px,
            )
            if sl_res and sl_res.ok:
                pos_record["sl_order_id"] = sl_res.order_id
                self.log(
                    f"[SL OK] {stag}{sig.symbol} STOP_MARKET @ {fmt_plain(sl_px)} (id={sl_res.order_id})"
                )
            elif self._is_existing_close_stop_error(sl_res, sl_err):
                find_fn = getattr(exch, "find_open_stop_order", None)
                existing_id = (
                    find_fn(symbol=sig.symbol, exit_side=exit_side)
                    if callable(find_fn)
                    else ""
                )
                if existing_id:
                    pos_record["sl_order_id"] = existing_id
                    self.log(f"[SL OK] {stag}{sig.symbol} attached to open stop (id={existing_id})")
                else:
                    return self._emergency_flatten_and_disarm(
                        exch, pos_record, reason=sl_err or "duplicate_stop_unverified"
                    )
            elif self._is_immediate_trigger_error(sl_res, sl_err):
                cut_ok, cut_res = self._reduce_market_with_retry(
                    exch=exch, symbol=sig.symbol, exit_side=exit_side, qty=filled_qty
                )
                if cut_ok:
                    self.log(
                        f"[SL CUT -2021] {stag}{sig.symbol}: price crossed SL {fmt_plain(sl_px)} — closed via reduce-only Market."
                    )
                    return {
                        "ok": True,
                        "slot": slot_n,
                        "entry_order_id": entry_res.order_id,
                        "immediate_sl_cut": True,
                        "close_order_id": cut_res.order_id if cut_res else "",
                    }
                return self._emergency_flatten_and_disarm(
                    exch, pos_record, reason="immediate_sl_cut_failed"
                )
            else:
                return self._emergency_flatten_and_disarm(
                    exch, pos_record, reason=sl_err or "sl_placement_failed"
                )

        # 7. Place TAKE_PROFIT_MARKET after SL is confirmed active
        if tp_px and tp_px > 0:
            tp_res = exch.place_take_profit(
                symbol=sig.symbol,
                side=exit_side,
                qty=filled_qty,
                stop_price=tp_px,
            )
            if tp_res.ok:
                pos_record["tp_order_id"] = tp_res.order_id
                self.log(
                    f"[TP OK] {stag}{sig.symbol} TAKE_PROFIT_MARKET @ {fmt_plain(tp_px)} (id={tp_res.order_id})"
                )
            else:
                self.log(
                    f"[TP WARN] {stag}{sig.symbol} TP rejected ({tp_res.note}); position remains SL-protected."
                )

        with self._lock:
            self._positions[sig.symbol] = pos_record

        return {
            "ok": True,
            "slot": slot_n,
            "symbol": sig.symbol,
            "side": sig.side,
            "qty": filled_qty,
            "entry_price": fill_px,
            "entry_order_id": entry_res.order_id,
            "sl_order_id": pos_record["sl_order_id"],
            "tp_order_id": pos_record["tp_order_id"],
        }

    @staticmethod
    def _is_immediate_trigger_error(res: OrderResult | None, err_text: str = "") -> bool:
        raw = getattr(res, "raw", None)
        if isinstance(raw, dict) and raw.get("code") == -2021:
            return True
        low = (
            f"{err_text} {getattr(res, 'note', '')} "
            f"{raw.get('msg') if isinstance(raw, dict) else ''}"
        ).lower()
        return "would immediately trigger" in low or "-2021" in low

    @staticmethod
    def _is_existing_close_stop_error(res: OrderResult | None, err_text: str = "") -> bool:
        raw = getattr(res, "raw", None)
        if isinstance(raw, dict) and raw.get("code") == -4130:
            return True
        low = (
            f"{err_text} {getattr(res, 'note', '')} "
            f"{raw.get('msg') if isinstance(raw, dict) else ''}"
        ).lower()
        return (
            "closeposition in the direction is existing" in low
            or "open stop or take profit order with gte" in low
            or "-4130" in low
        )

    def _place_sl_with_retry(
        self,
        *,
        exch: ExchangeAPI,
        symbol: str,
        exit_side: str,
        qty: float,
        sl_px: float,
    ) -> tuple[OrderResult | None, str]:
        last_res: OrderResult | None = None
        last_err = ""
        for attempt in range(1, self._SL_RETRY_MAX + 1):
            try:
                res = exch.place_stop_loss(
                    symbol=symbol, side=exit_side, qty=qty, stop_price=sl_px
                )
                last_res = res
                if res.ok:
                    return res, ""
                last_err = res.note or "sl_rejected"
                if self._is_existing_close_stop_error(res, last_err):
                    break
                if self._is_immediate_trigger_error(res, last_err):
                    if attempt == 1:
                        time.sleep(0.1)
                        continue
                    break
            except Exception as exc:
                last_err = str(exc)
            if attempt < self._SL_RETRY_MAX:
                wait_s = self._SL_RETRY_DELAYS[
                    min(attempt - 1, len(self._SL_RETRY_DELAYS) - 1)
                ]
                time.sleep(wait_s)
        return last_res, last_err or "sl_failed"

    def _reduce_market_with_retry(
        self, *, exch: ExchangeAPI, symbol: str, exit_side: str, qty: float
    ) -> tuple[bool, OrderResult | None]:
        last_res: OrderResult | None = None
        for attempt in range(1, self._EMERGENCY_CLOSE_RETRIES + 1):
            try:
                res = exch.place_reduce_market(symbol=symbol, side=exit_side, qty=qty)
                last_res = res
                if res.ok:
                    return True, res
            except Exception:
                pass
            if attempt < self._EMERGENCY_CLOSE_RETRIES:
                time.sleep(self._EMERGENCY_CLOSE_DELAY)
        return False, last_res

    def _emergency_flatten_and_disarm(
        self, exch: ExchangeAPI, pos: dict[str, Any], *, reason: str
    ) -> dict[str, Any]:
        sym = str(pos["symbol"])
        slot_n = int(pos.get("slot") or 1)
        stag = self._slot_tag(slot_n)
        exit_side = str(pos["exit_side"])
        qty = float(pos["qty"])
        closed, close_res = self._reduce_market_with_retry(
            exch=exch, symbol=sym, exit_side=exit_side, qty=qty
        )
        if closed:
            alert = (
                f"EMERGENCY {stag}{sym}: SL failed ({reason}) — "
                "flattened via reduce-only Market & DISARMED."
            )
        else:
            alert = (
                f"CRITICAL {stag}{sym}: SL failed ({reason}) AND emergency close failed — "
                "DISARMED, check Binance immediately!"
            )
        self.log(f"[ALERT] {alert}")
        self.disarm(f"SL protection failure on {sym}")
        return {
            "ok": False,
            "slot": slot_n,
            "emergency_closed": closed,
            "reason": reason,
            "close_order_id": close_res.order_id if close_res else "",
        }

    def _cleanup_tracked_position(
        self, symbol: str, *, cancel_legs: bool = False
    ) -> None:
        with self._lock:
            pos = self._positions.pop(symbol, None)
        if not pos or not cancel_legs:
            return
        slot_n = int(pos.get("slot") or 1)
        exch = self.slot_exchanges.get(slot_n) or self._primary_exchange()
        for k in ("sl_order_id", "tp_order_id"):
            oid = str(pos.get(k) or "").strip()
            if oid:
                try:
                    exch.cancel_order(symbol=symbol, order_id=oid)
                except Exception:
                    pass

    def _watchdog_loop(self, interval_s: float) -> None:
        while not self._stop_watchdog.wait(interval_s):
            with self._lock:
                items = list(self._positions.items())
            if not items:
                continue
            for sym, pos in items:
                slot_n = int(pos.get("slot") or 1)
                exch = self.slot_exchanges.get(slot_n) or self._primary_exchange()
                pos_fn = getattr(exch, "position_side_qty", None)
                if not callable(pos_fn):
                    continue
                try:
                    live = pos_fn(symbol=sym, side=str(pos.get("side") or "long"))
                    if isinstance(live, dict) and not live.get("open"):
                        self._cleanup_tracked_position(sym, cancel_legs=True)
                        self.log(
                            f"[WATCHDOG] {self._slot_tag(slot_n)}{sym} closed — canceled sibling TP/SL leg."
                        )
                except Exception:
                    pass
