from __future__ import annotations

"""Interactive CLI/TUI, self-updater, and headless runner for LuxBot."""

import argparse
import getpass
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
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
from luxbot.paths import default_config_path, load_config, luxbot_home, save_config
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

GITHUB_ZIP_URL = "https://github.com/LuxBot-CEX/LuxBot/archive/refs/heads/main.zip"

SLASH_COMMANDS_EN: tuple[tuple[str, str], ...] = (
    ("/api", "Configure Binance Futures Live or Demo API keys"),
    ("/source", "Configure outbound SSE/WS stream & local HTTP webhook"),
    ("/position", "Configure position sizing, leverage, slippage & risk caps"),
    ("/arm", "Enable live/demo order execution"),
    ("/disarm", "Pause order execution (keep signal listeners active)"),
    ("/test", "Dry-run a JSON signal against current sizing & exchange filters"),
    ("/status", "Refresh exchange wallet balance, positions & listener status"),
    ("/logs", "Display recent execution activity"),
    ("/lang", "Switch interface language (English / Tiếng Việt)"),
    ("/update", "Update LuxBot to the latest release from GitHub"),
    ("/help", "Show all slash commands"),
    ("/quit", "Stop listeners and exit LuxBot"),
)

SLASH_COMMANDS_VI: tuple[tuple[str, str], ...] = (
    ("/api", "Cấu hình khóa API Binance Futures (Sàn thật hoặc Demo)"),
    ("/source", "Cấu hình nguồn nhận tín hiệu (SSE/WS Stream & Local Webhook)"),
    ("/position", "Cấu hình vốn, rủi ro chạm SL, đòn bẩy, chống trượt giá IOC"),
    ("/arm", "Bật chế độ tự động đặt lệnh lên sàn"),
    ("/disarm", "Tạm dừng đặt lệnh (vẫn giữ kết nối lắng nghe tín hiệu)"),
    ("/test", "Chạy thử gói JSON để kiểm tra khối lượng & bộ lọc sàn (không gửi lệnh)"),
    ("/status", "Làm mới số dư ví, vị thế đang mở và trạng thái kết nối"),
    ("/logs", "Xem nhật ký thực thi gần nhất"),
    ("/lang", "Chuyển ngôn ngữ hiển thị (Tiếng Việt / English)"),
    ("/update", "Cập nhật LuxBot bản mới nhất từ GitHub"),
    ("/help", "Hiển thị danh sách lệnh `/`"),
    ("/quit", "Ngắt kết nối và thoát LuxBot"),
)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _mask_key(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return "(not set)"
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


def self_update(archive_url: str = GITHUB_ZIP_URL) -> tuple[bool, str]:
    """Update LuxBot in-place from GitHub archive (or git pull if inside a git clone)."""
    pkg_dir = Path(__file__).resolve().parent
    repo_parent = pkg_dir.parent

    if (repo_parent / ".git").is_dir():
        try:
            proc = subprocess.run(
                ["git", "pull", "--ff-only"],
                cwd=str(repo_parent),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"Git repository updated ({proc.stdout.strip() or 'up to date'})."
            return False, f"git pull failed: {proc.stderr.strip() or proc.stdout.strip()}"
        except Exception as exc:
            return False, f"git pull error: {exc}"

    app_dir = luxbot_home() / "app"
    target_root = repo_parent if (repo_parent / "luxbot" / "__init__.py").is_file() else app_dir
    tmp_dir = Path(tempfile.mkdtemp(prefix="luxbot-upd-"))
    try:
        zip_path = tmp_dir / "main.zip"
        req = urllib.request.Request(archive_url, headers={"User-Agent": f"LuxBot/{__version__}"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            zip_path.write_bytes(resp.read())

        unz = tmp_dir / "unz"
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                dest = (unz / member).resolve()
                if not str(dest).startswith(str(unz.resolve())):
                    return False, "Unsafe archive path rejected"
            zf.extractall(unz)

        roots = [p for p in unz.iterdir() if p.is_dir()]
        if not roots or not (roots[0] / "luxbot" / "__init__.py").is_file():
            return False, "Downloaded archive does not contain luxbot package"

        src_root = roots[0]
        target_root.mkdir(parents=True, exist_ok=True)
        dest_pkg = target_root / "luxbot"
        staging_pkg = target_root / "luxbot.new"
        old_pkg = target_root / "luxbot.old"
        for p in (staging_pkg, old_pkg):
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
        shutil.copytree(src_root / "luxbot", staging_pkg)
        if dest_pkg.exists():
            dest_pkg.rename(old_pkg)
        staging_pkg.rename(dest_pkg)
        shutil.rmtree(old_pkg, ignore_errors=True)

        for meta in ("README.md", "LICENSE", "SECURITY.md", "pyproject.toml", "config.example.json"):
            src_m = src_root / meta
            if src_m.is_file():
                shutil.copy2(src_m, target_root / meta)

        return True, f"Updated LuxBot files in {target_root}. Restart `luxbot` to load new code."
    except Exception as exc:
        return False, f"Update failed: {exc}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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

    @property
    def is_vi(self) -> bool:
        return str(self.cfg.get("lang") or "en").strip().lower() == "vi"

    def _slash_palette(self) -> str:
        cmds = SLASH_COMMANDS_VI if self.is_vi else SLASH_COMMANDS_EN
        title = "Bảng lệnh LuxBot" if self.is_vi else "LuxBot Commands"
        lines = [f"{DIM}┌── {title} {'─' * max(1, 63 - len(title))}┐{RESET}"]
        for cmd, desc in cmds:
            lines.append(f"  {CYAN}{cmd:<11}{RESET} {desc}")
        lines.append(f"{DIM}└─────────────────────────────────────────────────────────────────────┘{RESET}")
        return "\n".join(lines)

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
        vi = self.is_vi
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
                ok_word = "Đã kết nối" if vi else "Connected"
                api_status = f"{GREEN}{ok_word}{RESET} ({_mask_key(str(ex.get('api_key') or ''))})"
                bal = self.engine.exchange.get_available_balance(asset="USDT")
                if bal.get("ok"):
                    if vi:
                        wallet_txt = (
                            f"Ví {float(bal.get('wallet') or 0):,.2f} USDT · "
                            f"Khả dụng {float(bal.get('available') or 0):,.2f} USDT"
                        )
                    else:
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
            sec_mode = "HMAC/Bearer" if self.webhook.secret else ("nội bộ 127.0.0.1" if vi else "unauthenticated loopback")
            wh_txt = f"{GREEN}http://{self.webhook.host}:{self.webhook.port}/webhook{RESET} ({sec_mode})"

        st_txt = f"{DIM}OFF{RESET}"
        if self.stream:
            color = GREEN if self.stream.connected else YELLOW
            st_txt = f"{color}{self.stream.state}{RESET} · {self.stream.url}"
        elif bool(src.get("stream_enabled")) and src.get("stream_url"):
            st_txt = f"{YELLOW}configured{RESET} · {src.get('stream_url')}"

        if vi:
            cap_desc = (
                f"Khả dụng × {sz.avail_pct:g}%"
                if sz.capital_source == CAPITAL_AVAILABLE
                else f"Cố định {sz.equity:,.2f} USDT"
            )
            risk_desc = (
                f"Lỗ SL {sz.risk_pct:g}% vốn"
                if sz.method == RISK_PCT
                else f"Lỗ SL {sz.risk_usd:,.2f} USDT"
            )
            lev_desc = "Tối đa sàn" if sz.leverage_mode == "max" else f"{sz.leverage:g}x"
            slip_desc = f"LIMIT IOC ≤ {sz.max_slippage_pct:g}%" if sz.max_slippage_pct > 0 else "Market (tắt giới hạn trượt)"
            arm_badge = (
                f"{GREEN}{BOLD}● ĐANG BẬT ĐẶT LỆNH{RESET}"
                if self.engine.armed
                else f"{YELLOW}{BOLD}○ ĐANG TẮT ĐẶT LỆNH (CHỈ NGHE){RESET}"
            )
            subtitle = "Trình thực thi Futures cục bộ"
            hint = "Gõ `/` để mở bảng lệnh, `/lang` đổi ngôn ngữ, hoặc `/help`."
        else:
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
            subtitle = "Local CEX Futures Execution Client"
            hint = "Type `/` to open the command menu, `/lang` for EN/VI, or `/help`."

        print(f"\n{BOLD}═══════════════════════════════════════════════════════════════════════{RESET}")
        print(f"  {BOLD}LuxBot v{__version__}{RESET} · {subtitle}   {arm_badge}")
        print(f"{BOLD}═══════════════════════════════════════════════════════════════════════{RESET}")
        print(f"  {'Sàn giao dịch' if vi else 'Exchange    '} : {BOLD}{v_full}{RESET} · {api_status}")
        print(f"  {'Số dư ví     ' if vi else 'Balances    '} : {wallet_txt}")
        print(f"  {'Vị thế mở    ' if vi else 'Positions   '} : {pos_txt}")
        print(f"  {'Luồng Stream ' if vi else 'Stream In   '} : {st_txt}")
        print(f"  {'Webhook nhận ' if vi else 'Webhook In  '} : {wh_txt}")
        print(f"  {'Khối lượng   ' if vi else 'Sizing      '} : {cap_desc} · {risk_desc} · {'Đòn bẩy' if vi else 'Leverage'} {lev_desc}")
        print(f"  {'Bảo vệ lệnh  ' if vi else 'Protection  '} : SL-First ON · {slip_desc} · Exit-Close {'ON' if src.get('close_on_exit_signal') else 'OFF'}")
        print(f"  {'Tệp cấu hình ' if vi else 'Config File '} : {DIM}{self.config_path}{RESET}")
        print(f"{DIM}  {hint}{RESET}\n")

    def _prompt(self, label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default != "" else ""
        val = input(f"  {label}{suffix}: ").strip()
        return val if val != "" else default

    def cmd_lang(self, arg: str = "") -> None:
        choice = arg.strip().lower()
        if choice not in ("en", "vi"):
            cur = "2" if self.is_vi else "1"
            print(f"\n{BOLD}── Language / Ngôn ngữ ──{RESET}")
            print("  1) English")
            print("  2) Tiếng Việt")
            sel = self._prompt("Select / Chọn (1 or 2)", cur)
            choice = "vi" if sel == "2" else "en"
        self.cfg["lang"] = choice
        save_config(self.cfg, self.config_path)
        self.print_dashboard(probe_live=False)

    def cmd_api(self) -> None:
        vi = self.is_vi
        ex = dict(self.cfg.get("exchange") or {})
        cur_venue = str(ex.get("venue") or VENUE_DEMO)
        print(f"\n{BOLD}── {'Cấu hình khóa API Binance Futures' if vi else 'Configure Binance Futures API'} ──{RESET}")
        print("  1) Binance Futures Live (https://fapi.binance.com)")
        print("  2) Binance Futures Demo (https://demo-fapi.binance.com)")
        default_choice = "2" if cur_venue == VENUE_DEMO else "1"
        choice = self._prompt("Chọn sàn (1 hoặc 2)" if vi else "Select venue (1 or 2)", default_choice)
        venue = VENUE_DEMO if choice == "2" else VENUE_LIVE

        note = self._prompt("Ghi chú tài khoản (tùy chọn)" if vi else "Account label / note (optional)", str(ex.get("note") or ""))
        api_key = self._prompt("API Key", "").strip()
        if not api_key:
            print(f"  {YELLOW}{'Đã hủy (API Key để trống).' if vi else 'Canceled (API Key left blank).'}{RESET}")
            return
        api_secret = getpass.getpass("  API Secret (ẩn): " if vi else "  API Secret (hidden): ").strip()
        if not api_secret:
            print(f"  {YELLOW}{'Đã hủy (API Secret để trống).' if vi else 'Canceled (API Secret left blank).'}{RESET}")
            return

        print("  Đang kiểm tra khóa trực tiếp với Binance (đối chiếu Live/Demo)..." if vi else "  Verifying key directly with Binance (Live/Demo cross-check)...")
        ok, detail = verify_key_against_venues(api_key, api_secret, venue)
        if not ok:
            print(f"  {RED}× {'Xác thực thất bại' if vi else 'Verification failed'}: {detail}{RESET}")
            return

        ex["adapter"] = "binance"
        ex["venue"] = venue
        ex["api_key"] = api_key
        ex["api_secret"] = api_secret
        ex["note"] = note[:60]
        self.cfg["exchange"] = ex
        save_config(self.cfg, self.config_path)
        self.engine.reload_exchange()
        print(f"  {GREEN}✓ {'Đã lưu và xác thực' if vi else 'Saved and verified'} {detail} ({self.config_path}){RESET}")

    def cmd_source(self) -> None:
        vi = self.is_vi
        src = dict(self.cfg.get("source") or {})
        print(f"\n{BOLD}── {'Cấu hình Nguồn nhận tín hiệu' if vi else 'Configure Signal Sources'} ──{RESET}")
        print("  [1] Outbound Stream (SSE https://... | WebSocket wss://...)")
        en_stream = self._prompt(
            "Bật kết nối Stream ra ngoài? (y/n)" if vi else "Enable outbound stream? (y/n)",
            "y" if src.get("stream_enabled") else "n",
        ).lower()
        src["stream_enabled"] = en_stream.startswith("y")
        if src["stream_enabled"]:
            src["stream_url"] = self._prompt(
                "Stream URL (SSE / WS)", str(src.get("stream_url") or "")
            )
            masked_tok = _mask_key(str(src.get("stream_api_key") or ""))
            prompt_tok = (
                f"  Stream Bearer/API Key (ẩn, Enter để giữ {masked_tok}): "
                if vi
                else f"  Stream Bearer/API Key (hidden, Enter to keep {masked_tok}): "
            )
            new_tok = getpass.getpass(prompt_tok).strip()
            if new_tok:
                src["stream_api_key"] = new_tok

        print("\n  [2] Local HTTP Webhook Server (POST /webhook)")
        en_wh = self._prompt(
            "Bật máy chủ Webhook cục bộ? (y/n)" if vi else "Enable local HTTP webhook? (y/n)",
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
            masked_wh = _mask_key(str(src.get("webhook_secret") or ""))
            wh_sec = getpass.getpass(
                f"  Webhook Secret (ẩn, Enter giữ {masked_wh}, '-' để xóa): "
                if vi
                else f"  Webhook HMAC/Bearer Secret (hidden, Enter to keep {masked_wh}, '-' to clear): "
            ).strip()
            if wh_sec == "-":
                src["webhook_secret"] = ""
            elif wh_sec:
                src["webhook_secret"] = wh_sec

        en_exit = self._prompt(
            "Tự đóng vị thế khi nhận tín hiệu thoát (tpsl.hit / close)? (y/n)"
            if vi
            else "Close open position when an external exit/tpsl.hit signal arrives? (y/n)",
            "y" if src.get("close_on_exit_signal") else "n",
        ).lower()
        src["close_on_exit_signal"] = en_exit.startswith("y")

        self.cfg["source"] = src
        save_config(self.cfg, self.config_path)
        self.start_listeners()
        print(f"  {GREEN}✓ {'Đã cập nhật và khởi động lại bộ nhận tín hiệu.' if vi else 'Signal sources updated and restarted.'}{RESET}")

    def cmd_position(self) -> None:
        vi = self.is_vi
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))
        print(f"\n{BOLD}── {'Cấu hình Khối lượng & Quản trị rủi ro' if vi else 'Configure Position Sizing & Risk Guards'} ──{RESET}")

        cap_choice = self._prompt(
            "Nguồn vốn: 1) % Số dư khả dụng thực tế  2) Vốn cố định USDT"
            if vi
            else "Capital base: 1) Live Available USDT %  2) Fixed USDT",
            "1" if sz.capital_source == CAPITAL_AVAILABLE else "2",
        )
        if cap_choice == "2":
            sz.capital_source = CAPITAL_FIXED
            sz.equity = max(1.0, float(self._prompt("Vốn cố định (USDT)" if vi else "Fixed capital (USDT)", f"{sz.equity:g}")))
        else:
            sz.capital_source = CAPITAL_AVAILABLE
            sz.avail_pct = max(
                1.0,
                min(100.0, float(self._prompt("% Số dư khả dụng dùng tính lệnh (1-100)" if vi else "Percent of available USDT to allocate (1-100)", f"{sz.avail_pct:g}"))),
            )

        m_choice = self._prompt(
            "Rủi ro chạm SL: 1) Theo % vốn  2) Số tiền USDT cố định"
            if vi
            else "SL Risk mode: 1) % of capital lost at SL  2) Fixed USDT lost at SL",
            "1" if sz.method == RISK_PCT else "2",
        )
        if m_choice == "2":
            sz.method = RISK_USD
            sz.risk_usd = max(0.1, float(self._prompt("Mức lỗ tối đa khi chạm SL (USDT)" if vi else "Target loss at SL (USDT)", f"{sz.risk_usd:g}")))
        else:
            sz.method = RISK_PCT
            sz.risk_pct = max(0.05, float(self._prompt("Mức lỗ tối đa khi chạm SL (%)" if vi else "Target loss at SL (%)", f"{sz.risk_pct:g}")))

        lev_choice = self._prompt(
            "Đòn bẩy: 1) Tối đa theo từng mã trên sàn  2) Cố định tùy chỉnh"
            if vi
            else "Leverage mode: 1) Exchange Max per symbol  2) Custom fixed leverage",
            "1" if sz.leverage_mode == "max" else "2",
        )
        if lev_choice == "2":
            sz.leverage_mode = "custom"
            sz.leverage = max(1.0, min(125.0, float(self._prompt("Đòn bẩy cố định (1-125)" if vi else "Custom leverage (1-125)", f"{sz.leverage:g}"))))
        else:
            sz.leverage_mode = "max"

        sz.max_slippage_pct = max(
            0.0,
            min(
                20.0,
                float(
                    self._prompt(
                        "Giới hạn trượt giá vào lệnh % qua LIMIT IOC (0 = tắt)"
                        if vi
                        else "Max entry slippage % via LIMIT IOC (0 = disable IOC cap)",
                        f"{sz.max_slippage_pct:g}",
                    )
                ),
            ),
        )
        lim.max_positions = max(
            0, int(self._prompt("Số vị thế mở đồng thời tối đa (0 = không giới hạn)" if vi else "Max concurrent open positions (0 = unlimited)", str(lim.max_positions)))
        )
        lim.session_loss_usd = max(
            0.0, float(self._prompt("Tự dừng khi lỗ phiên chạm USDT (0 = tắt)" if vi else "Session auto-stop loss in USDT (0 = off)", f"{lim.session_loss_usd:g}"))
        )
        lim.session_profit_usd = max(
            0.0, float(self._prompt("Tự dừng khi lời phiên chạm USDT (0 = tắt)" if vi else "Session auto-stop profit in USDT (0 = off)", f"{lim.session_profit_usd:g}"))
        )

        self.cfg["sizing"] = sz.to_dict()
        self.cfg["limits"] = lim.to_dict()
        save_config(self.cfg, self.config_path)
        print(f"  {GREEN}✓ {'Đã lưu thiết lập khối lượng & bảo vệ lệnh.' if vi else 'Position sizing & protection settings saved.'}{RESET}")

    def cmd_arm(self) -> None:
        vi = self.is_vi
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        if not str(ex.get("api_key") or "").strip():
            print(f"  {RED}× {'Hãy cài đặt khóa API bằng `/api` trước khi bật đặt lệnh.' if vi else 'Configure an API key first with `/api` before arming.'}{RESET}")
            return
        st, detail = probe_exchange_api(self.cfg, timeout=5.0)
        if st != "ok":
            print(f"  {RED}× {'Kiểm tra API sàn thất bại' if vi else 'Exchange API check failed'}: {detail}{RESET}")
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

    def cmd_update(self) -> None:
        print("  Downloading latest LuxBot from GitHub...")
        ok, msg = self_update()
        color = GREEN if ok else RED
        mark = "✓" if ok else "×"
        print(f"  {color}{mark} {msg}{RESET}")

    def run_interactive(self) -> int:
        self.start_listeners()
        self.print_dashboard(probe_live=True)
        while True:
            try:
                line = read_line(f"{CYAN}luxbot>{RESET} ", on_slash=self._slash_palette)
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
                print(self._slash_palette())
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
            elif cmd == "/lang":
                self.cmd_lang(rest)
            elif cmd == "/update":
                self.cmd_update()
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
    _ensure_utf8_stdio()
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
        "--update",
        action="store_true",
        help="Update LuxBot to the latest GitHub release and exit",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"luxbot {__version__}",
    )
    args = parser.parse_args(argv)
    if args.update:
        ok, msg = self_update()
        print(msg)
        return 0 if ok else 1

    cfg_path = Path(args.config).expanduser().resolve() if args.config else default_config_path()
    app = LuxBotApp(cfg_path)
    if args.headless:
        return app.run_headless(force_arm=bool(args.arm))
    if args.arm:
        app.cmd_arm()
    return app.run_interactive()
