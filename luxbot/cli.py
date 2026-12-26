from __future__ import annotations

"""Interactive CLI/TUI and headless runner for LuxBot."""

import argparse
import getpass
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from luxbot import __version__
from luxbot.engine import ExecutionEngine
from luxbot.exchange import (
    VENUE_DEMO,
    VENUE_LIVE,
    probe_exchange_api,
    venue_label,
    verify_key_against_venues,
)
from luxbot.keys import read_line
from luxbot.paths import default_config_path, load_config, save_config
from luxbot.signals import LocalWebhookServer, SignalStreamClient
from luxbot.sizing import (
    CAPITAL_AVAILABLE,
    CAPITAL_FIXED,
    RISK_PCT,
    RISK_USD,
    Limits,
    SizingConfig,
)

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
RESET = "\033[0m"

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/api", "Configure Binance Futures Live or Demo API keys"),
    ("/source", "Configure outbound SSE/WS stream & local HTTP webhook"),
    ("/position", "Configure position sizing, leverage, slippage & risk caps"),
    ("/arm", "Enable live/demo order execution"),
    ("/disarm", "Pause order execution (keep signal listeners active)"),
    ("/test", "Dry-run a JSON signal against current sizing & exchange filters"),
    ("/status", "Refresh exchange wallet balance, positions & listener status"),
    ("/logs", "Display recent execution activity"),
    ("/help", "Show all slash commands"),
    ("/quit", "Stop listeners and exit LuxBot"),
)


def _slash_palette() -> str:
    lines = [f"{DIM}┌── LuxBot Commands ──────────────────────────────────────────────────┐{RESET}"]
    for cmd, desc in SLASH_COMMANDS:
        lines.append(f"  {CYAN}{cmd:<11}{RESET} {desc}")
    lines.append(f"{DIM}└─────────────────────────────────────────────────────────────────────┘{RESET}")
    return "\n".join(lines)


def _mask_key(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return "(not set)"
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


class LuxBotApp:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.data_dir = config_path.parent
        self.cfg = load_config(config_path)
        self._print_lock = threading.Lock()
        self.engine = ExecutionEngine(
            self.cfg,
            data_dir=self.data_dir,
            config_path=config_path,
            on_log=self._async_log,
        )
        self.webhook: LocalWebhookServer | None = None
        self.stream: SignalStreamClient | None = None

    def _async_log(self, line: str) -> None:
        with self._print_lock:
            sys.stdout.write(f"\r\033[2K{line}\n")
            sys.stdout.flush()

    def start_listeners(self) -> None:
        self.stop_listeners()
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        if bool(src.get("webhook_enabled", True)):
            self.webhook = LocalWebhookServer(
                host=str(src.get("webhook_host") or "127.0.0.1"),
                port=int(src.get("webhook_port") or 8788),
                secret=str(src.get("webhook_secret") or ""),
                on_signal=self.engine.handle_signal,
                on_log=self.engine.log,
            )
            if self.webhook.start():
                auth_tag = "HMAC/Bearer ON" if self.webhook.secret else "no-secret (local only)"
                self.engine.log(
                    f"[WEBHOOK] Listening on http://{self.webhook.host}:{self.webhook.port}/webhook ({auth_tag})"
                )

        stream_url = str(src.get("stream_url") or "").strip()
        if bool(src.get("stream_enabled")) and stream_url:
            self.stream = SignalStreamClient(
                url=stream_url,
                api_key=str(src.get("stream_api_key") or ""),
                on_signal=self.engine.handle_signal,
                on_log=self.engine.log,
            )
            self.stream.start()
        self.engine.start_watchdog()

    def stop_listeners(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            self.stream = None
        if self.webhook is not None:
            self.webhook.stop()
            self.webhook = None
        self.engine.stop_watchdog()

    def print_dashboard(self, *, probe_live: bool = True) -> None:
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))

        v_name = venue_label(ex.get("venue"))
        note = str(ex.get("note") or "").strip()
        v_full = f"{v_name} ({note})" if note else v_name

        wallet_txt = "—"
        pos_txt = "—"
        api_status = _mask_key(str(ex.get("api_key") or ""))
        if probe_live and str(ex.get("api_key") or "").strip():
            st, detail = probe_exchange_api(self.cfg, timeout=5.0)
            if st == "ok":
                api_status = f"{GREEN}Connected{RESET} ({_mask_key(str(ex.get('api_key') or ''))})"
                bal = self.engine.exchange.get_available_balance(asset="USDT")
                if bal.get("ok"):
                    wallet_txt = (
                        f"Wallet {float(bal.get('wallet') or 0):,.2f} USDT · "
                        f"Available {float(bal.get('available') or 0):,.2f} USDT"
                    )
                snap_fn = getattr(self.engine.exchange, "open_position_snapshot", None)
                snap = snap_fn() if callable(snap_fn) else None
                if isinstance(snap, dict):
                    cap = f"/{lim.max_positions}" if lim.max_positions > 0 else ""
                    syms = ", ".join(snap.get("symbols") or [])
                    pos_txt = f"{snap.get('count', 0)}{cap}" + (f" ({syms})" if syms else "")
            else:
                api_status = f"{RED}{detail}{RESET}"

        wh_txt = f"{DIM}OFF{RESET}"
        if self.webhook and self.webhook.running:
            sec_mode = "HMAC/Bearer" if self.webhook.secret else "unauthenticated loopback"
            wh_txt = f"{GREEN}http://{self.webhook.host}:{self.webhook.port}/webhook{RESET} ({sec_mode})"

        st_txt = f"{DIM}OFF{RESET}"
        if self.stream:
            color = GREEN if self.stream.connected else YELLOW
            st_txt = f"{color}{self.stream.state}{RESET} · {self.stream.url}"
        elif bool(src.get("stream_enabled")) and src.get("stream_url"):
            st_txt = f"{YELLOW}configured{RESET} · {src.get('stream_url')}"

        cap_desc = (
            f"Available × {sz.avail_pct:g}%"
            if sz.capital_source == CAPITAL_AVAILABLE
            else f"Fixed {sz.equity:,.2f} USDT"
        )
        risk_desc = (
            f"{sz.risk_pct:g}% capital at SL"
            if sz.method == RISK_PCT
            else f"{sz.risk_usd:,.2f} USDT at SL"
        )
        lev_desc = "Exchange Max" if sz.leverage_mode == "max" else f"{sz.leverage:g}x"
        slip_desc = f"LIMIT IOC ≤ {sz.max_slippage_pct:g}%" if sz.max_slippage_pct > 0 else "Market (no IOC cap)"
        arm_badge = (
            f"{GREEN}{BOLD}● ARMED — EXECUTING ORDERS{RESET}"
            if self.engine.armed
            else f"{YELLOW}{BOLD}○ DISARMED — OBSERVING ONLY{RESET}"
        )

        print(f"\n{BOLD}═══════════════════════════════════════════════════════════════════════{RESET}")
        print(f"  {BOLD}LuxBot v{__version__}{RESET} · Local CEX Futures Execution Client   {arm_badge}")
        print(f"{BOLD}═══════════════════════════════════════════════════════════════════════{RESET}")
        print(f"  Exchange    : {BOLD}{v_full}{RESET} · {api_status}")
        print(f"  Balances    : {wallet_txt}")
        print(f"  Positions   : {pos_txt}")
        print(f"  Stream In   : {st_txt}")
        print(f"  Webhook In  : {wh_txt}")
        print(f"  Sizing      : {cap_desc} · Risk {risk_desc} · Leverage {lev_desc}")
        print(f"  Protection  : SL-First ON · {slip_desc} · Exit-Close {'ON' if src.get('close_on_exit_signal') else 'OFF'}")
        print(f"  Config File : {DIM}{self.config_path}{RESET}")
        print(f"{DIM}  Type `/` to open the command menu, or `/help` for all commands.{RESET}\n")

    def _prompt(self, label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default != "" else ""
        val = input(f"  {label}{suffix}: ").strip()
        return val if val != "" else default

    def cmd_api(self) -> None:
        ex = dict(self.cfg.get("exchange") or {})
        cur_venue = str(ex.get("venue") or VENUE_DEMO)
        print(f"\n{BOLD}── Configure Binance Futures API ──{RESET}")
        print("  1) Binance Futures Live (https://fapi.binance.com)")
        print("  2) Binance Futures Demo (https://demo-fapi.binance.com)")
        default_choice = "2" if cur_venue == VENUE_DEMO else "1"
        choice = self._prompt("Select venue (1 or 2)", default_choice)
        venue = VENUE_DEMO if choice == "2" else VENUE_LIVE

        note = self._prompt("Account label / note (optional)", str(ex.get("note") or ""))
        api_key = self._prompt("API Key", "").strip()
        if not api_key:
            print(f"  {YELLOW}Canceled (API Key left blank).{RESET}")
            return
        api_secret = getpass.getpass("  API Secret (hidden): ").strip()
        if not api_secret:
            print(f"  {YELLOW}Canceled (API Secret left blank).{RESET}")
            return

        print("  Verifying key directly with Binance (Live/Demo cross-check)...")
        ok, detail = verify_key_against_venues(api_key, api_secret, venue)
        if not ok:
            print(f"  {RED}× Verification failed: {detail}{RESET}")
            return

        ex["adapter"] = "binance"
        ex["venue"] = venue
        ex["api_key"] = api_key
        ex["api_secret"] = api_secret
        ex["note"] = note[:60]
        self.cfg["exchange"] = ex
        save_config(self.cfg, self.config_path)
        self.engine.reload_exchange()
        print(f"  {GREEN}✓ Saved and verified {detail} in {self.config_path}{RESET}")

    def cmd_source(self) -> None:
        src = dict(self.cfg.get("source") or {})
        print(f"\n{BOLD}── Configure Signal Sources ──{RESET}")
        print("  [1] Outbound Stream Consumer (SSE https://... or WebSocket wss://...)")
        en_stream = self._prompt(
            "Enable outbound stream? (y/n)",
            "y" if src.get("stream_enabled") else "n",
        ).lower()
        src["stream_enabled"] = en_stream.startswith("y")
        if src["stream_enabled"]:
            src["stream_url"] = self._prompt(
                "Stream URL (SSE or WS)", str(src.get("stream_url") or "")
            )
            new_tok = getpass.getpass(
                f"  Stream Bearer/API Key (hidden, Enter to keep {_mask_key(str(src.get('stream_api_key') or ''))}): "
            ).strip()
            if new_tok:
                src["stream_api_key"] = new_tok

        print("\n  [2] Local HTTP Webhook Server (POST /webhook)")
        en_wh = self._prompt(
            "Enable local HTTP webhook? (y/n)",
            "y" if src.get("webhook_enabled", True) else "n",
        ).lower()
        src["webhook_enabled"] = en_wh.startswith("y")
        if src["webhook_enabled"]:
            src["webhook_host"] = self._prompt(
                "Bind host", str(src.get("webhook_host") or "127.0.0.1")
            )
            try:
                src["webhook_port"] = int(
                    self._prompt("Bind port", str(src.get("webhook_port") or 8788))
                )
            except ValueError:
                src["webhook_port"] = 8788
            wh_sec = getpass.getpass(
                f"  Webhook HMAC/Bearer Secret (hidden, Enter to keep {_mask_key(str(src.get('webhook_secret') or ''))}, '-' to clear): "
            ).strip()
            if wh_sec == "-":
                src["webhook_secret"] = ""
            elif wh_sec:
                src["webhook_secret"] = wh_sec

        en_exit = self._prompt(
            "Close open position when an external exit/tpsl.hit signal arrives? (y/n)",
            "y" if src.get("close_on_exit_signal") else "n",
        ).lower()
        src["close_on_exit_signal"] = en_exit.startswith("y")

        self.cfg["source"] = src
        save_config(self.cfg, self.config_path)
        self.start_listeners()
        print(f"  {GREEN}✓ Signal sources updated and restarted.{RESET}")

    def cmd_position(self) -> None:
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))
        print(f"\n{BOLD}── Configure Position Sizing & Risk Guards ──{RESET}")

        cap_choice = self._prompt(
            "Capital base: 1) Live Available USDT %  2) Fixed USDT",
            "1" if sz.capital_source == CAPITAL_AVAILABLE else "2",
        )
        if cap_choice == "2":
            sz.capital_source = CAPITAL_FIXED
            sz.equity = max(1.0, float(self._prompt("Fixed capital (USDT)", f"{sz.equity:g}")))
        else:
            sz.capital_source = CAPITAL_AVAILABLE
            sz.avail_pct = max(
                1.0,
                min(100.0, float(self._prompt("Percent of available USDT to allocate (1-100)", f"{sz.avail_pct:g}"))),
            )

        m_choice = self._prompt(
            "SL Risk mode: 1) % of capital lost at SL  2) Fixed USDT lost at SL",
            "1" if sz.method == RISK_PCT else "2",
        )
        if m_choice == "2":
            sz.method = RISK_USD
            sz.risk_usd = max(0.1, float(self._prompt("Target loss at SL (USDT)", f"{sz.risk_usd:g}")))
        else:
            sz.method = RISK_PCT
            sz.risk_pct = max(0.05, float(self._prompt("Target loss at SL (%)", f"{sz.risk_pct:g}")))

        lev_choice = self._prompt(
            "Leverage mode: 1) Exchange Max per symbol  2) Custom fixed leverage",
            "1" if sz.leverage_mode == "max" else "2",
        )
        if lev_choice == "2":
            sz.leverage_mode = "custom"
            sz.leverage = max(1.0, min(125.0, float(self._prompt("Custom leverage (1-125)", f"{sz.leverage:g}"))))
        else:
            sz.leverage_mode = "max"

        sz.max_slippage_pct = max(
            0.0,
            min(
                20.0,
                float(
                    self._prompt(
                        "Max entry slippage % via LIMIT IOC (0 = disable IOC cap)",
                        f"{sz.max_slippage_pct:g}",
                    )
                ),
            ),
        )
        lim.max_positions = max(
            0, int(self._prompt("Max concurrent open positions (0 = unlimited)", str(lim.max_positions)))
        )
        lim.session_loss_usd = max(
            0.0, float(self._prompt("Session auto-stop loss in USDT (0 = off)", f"{lim.session_loss_usd:g}"))
        )
        lim.session_profit_usd = max(
            0.0, float(self._prompt("Session auto-stop profit in USDT (0 = off)", f"{lim.session_profit_usd:g}"))
        )

        self.cfg["sizing"] = sz.to_dict()
        self.cfg["limits"] = lim.to_dict()
        save_config(self.cfg, self.config_path)
        print(f"  {GREEN}✓ Position sizing & protection settings saved.{RESET}")

    def cmd_arm(self) -> None:
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        if not str(ex.get("api_key") or "").strip():
            print(f"  {RED}× Configure an API key first with `/api` before arming.{RESET}")
            return
        st, detail = probe_exchange_api(self.cfg, timeout=5.0)
        if st != "ok":
            print(f"  {RED}× Exchange API check failed: {detail}{RESET}")
            return
        self.engine.arm()

    def cmd_test(self, arg: str = "") -> None:
        sample = (
            arg.strip()
            or '{"event":"action.triggered","symbol":"BTCUSDT","side":"LONG","entry_price":95000,"tp_pct":2.0,"sl_pct":1.0}'
        )
        res = self.engine.dry_run_signal(sample)
        print(f"\n{BOLD}── Dry-Run Signal Check (No Order Sent) ──{RESET}")
        print(json.dumps(res, indent=2, ensure_ascii=False))

    def run_interactive(self) -> int:
        self.start_listeners()
        self.print_dashboard(probe_live=True)
        while True:
            try:
                line = read_line(f"{CYAN}luxbot>{RESET} ", on_slash=_slash_palette)
            except (KeyboardInterrupt, EOFError):
                print()
                break
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""

            if cmd in ("/quit", "/exit", "quit", "exit"):
                break
            elif cmd in ("/help", "help", "/"):
                print(_slash_palette())
            elif cmd == "/api":
                self.cmd_api()
            elif cmd == "/source":
                self.cmd_source()
            elif cmd in ("/position", "/risk", "/sizing"):
                self.cmd_position()
            elif cmd == "/arm":
                self.cmd_arm()
            elif cmd == "/disarm":
                self.engine.disarm("user /disarm command")
            elif cmd == "/test":
                self.cmd_test(rest)
            elif cmd == "/status":
                self.print_dashboard(probe_live=True)
            elif cmd == "/logs":
                for row in self.engine.recent_logs(30):
                    print(" ", row)
            else:
                print(f"  Unknown command `{cmd}`. Type `/help` to view commands.")

        self.stop_listeners()
        return 0

    def run_headless(self, *, force_arm: bool = False) -> int:
        stop_event = threading.Event()

        def _on_sig(signum: int, frame: Any) -> None:
            del signum, frame
            stop_event.set()

        signal.signal(signal.SIGINT, _on_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _on_sig)

        if force_arm:
            self.engine.arm()
        self.start_listeners()
        self.print_dashboard(probe_live=True)
        self.engine.log("[HEADLESS] LuxBot daemon running. Press Ctrl+C to stop.")
        try:
            while not stop_event.wait(1.0):
                pass
        finally:
            self.stop_listeners()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="luxbot",
        description="LuxBot — Open-source local CEX Futures execution client for generic JSON webhooks and signal streams.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (default: ~/.luxbot/config.json)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without interactive prompt (for systemd / VPS / Docker)",
    )
    parser.add_argument(
        "--arm",
        action="store_true",
        help="Arm order execution on startup",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"luxbot {__version__}",
    )
    args = parser.parse_args(argv)
    cfg_path = Path(args.config).expanduser().resolve() if args.config else default_config_path()
    app = LuxBotApp(cfg_path)
    if args.headless:
        return app.run_headless(force_arm=bool(args.arm))
    if args.arm:
        app.cmd_arm()
    return app.run_interactive()
