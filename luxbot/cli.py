from __future__ import annotations

"""Interactive 2-column TUI/CLI, first-run onboarding, self-updater, and headless runner for LuxBot."""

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
from luxbot.ui import (
    BOLD,
    BRIGHT_CYAN,
    CYAN,
    DIM,
    GRAY,
    GREEN,
    RED,
    RESET,
    WHITE,
    YELLOW,
    alt_screen,
    clear_screen,
    colorize_log_line,
    enable_vt_mode,
    join_columns,
    pad_line,
    pick_option,
    render_box,
    render_box_lines,
    split_left_right,
    term_size,
    term_width,
)

GITHUB_ZIP_URL = "https://github.com/LuxBot-CEX/LuxBot/archive/refs/heads/main.zip"
WIDE_MIN_WIDTH = 102

SLASH_COMMANDS_EN: tuple[tuple[str, str], ...] = (
    ("/api", "Connect Binance Futures Live or Demo API keys"),
    ("/source", "Configure SSE / WebSocket stream or local Webhook"),
    ("/position", "Configure capital, SL risk, leverage & slippage guard"),
    ("/arm", "Enable automatic order execution"),
    ("/disarm", "Pause order execution (keep listeners running)"),
    ("/test", "Dry-run a JSON signal without placing any order"),
    ("/status", "Refresh exchange wallet balance, positions & listeners"),
    ("/logs", "Show full recent execution activity logs"),
    ("/lang", "Switch interface language (English / Tiếng Việt)"),
    ("/update", "Update LuxBot to the latest release from GitHub"),
    ("/quit", "Stop listeners and exit LuxBot"),
)

SLASH_COMMANDS_VI: tuple[tuple[str, str], ...] = (
    ("/api", "Gắn khóa API Binance Futures (Sàn thật hoặc Demo)"),
    ("/source", "Cài đặt nguồn nhận tín hiệu (Stream SSE/WS hoặc Webhook)"),
    ("/position", "Cài đặt vốn, rủi ro chạm SL, đòn bẩy & giới hạn trượt giá"),
    ("/arm", "Bật chế độ tự động đặt lệnh lên sàn"),
    ("/disarm", "Tạm dừng đặt lệnh (vẫn giữ kết nối lắng nghe tín hiệu)"),
    ("/test", "Chạy thử gói JSON để kiểm tra khối lượng (không gửi lệnh)"),
    ("/status", "Làm mới số dư ví, vị thế đang mở và trạng thái kết nối"),
    ("/logs", "Xem toàn bộ nhật ký hoạt động chi tiết"),
    ("/lang", "Đổi ngôn ngữ hiển thị (Tiếng Việt / English)"),
    ("/update", "Cập nhật LuxBot bản mới nhất từ GitHub"),
    ("/quit", "Ngắt kết nối và thoát LuxBot"),
)


def _ensure_utf8_stdio() -> None:
    enable_vt_mode()
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _mask_key(val: str, *, empty_label: str = "not set") -> str:
    s = (val or "").strip()
    if not s:
        return empty_label
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}…{s[-4:]}"


def _read_version_from_init(init_path: Path) -> str:
    try:
        txt = init_path.read_text(encoding="utf-8")
        for ln in txt.splitlines():
            if ln.strip().startswith("__version__"):
                return ln.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return __version__


def self_update(
    archive_url: str = GITHUB_ZIP_URL, *, vi: bool = False
) -> tuple[bool, bool, str]:
    """Update LuxBot in-place from GitHub archive. Returns (ok, changed, message)."""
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
            out_txt = (proc.stdout or "").strip()
            if proc.returncode == 0:
                changed = "already up to date" not in out_txt.lower()
                if not changed:
                    msg = (
                        f"LuxBot đã ở bản mới nhất (v{__version__}). Gõ 'luxbot' để mở."
                        if vi
                        else f"LuxBot is already up to date (v{__version__}). Run 'luxbot' to start."
                    )
                else:
                    msg = (
                        f"Đã cập nhật kho Git ({out_txt}). Gõ 'luxbot' để mở bản mới."
                        if vi
                        else f"Git repository updated ({out_txt}). Run 'luxbot' to start."
                    )
                return True, changed, msg
            return False, False, f"git pull failed: {proc.stderr.strip() or out_txt}"
        except Exception as exc:
            return False, False, f"git pull error: {exc}"

    app_dir = luxbot_home() / "app"
    target_root = repo_parent if (repo_parent / "luxbot" / "__init__.py").is_file() else app_dir
    sha_file = target_root / ".release_sha"
    local_sha = sha_file.read_text(encoding="utf-8").strip() if sha_file.is_file() else ""
    tmp_dir = Path(tempfile.mkdtemp(prefix="luxbot-upd-"))
    try:
        zip_path = tmp_dir / "main.zip"
        req = urllib.request.Request(archive_url, headers={"User-Agent": f"LuxBot/{__version__}"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            zip_path.write_bytes(resp.read())

        unz = tmp_dir / "unz"
        with zipfile.ZipFile(zip_path, "r") as zf:
            remote_sha = (zf.comment or b"").decode("ascii", errors="ignore").strip()
            for member in zf.namelist():
                dest = (unz / member).resolve()
                if not str(dest).startswith(str(unz.resolve())):
                    return False, False, "Unsafe archive path rejected"
            zf.extractall(unz)

        roots = [p for p in unz.iterdir() if p.is_dir()]
        if not roots or not (roots[0] / "luxbot" / "__init__.py").is_file():
            return False, False, "Downloaded archive does not contain luxbot package"

        src_root = roots[0]
        new_ver = _read_version_from_init(src_root / "luxbot" / "__init__.py")
        short_sha = remote_sha[:7] if remote_sha else ""
        sha_tag = f" · {short_sha}" if short_sha else ""

        if remote_sha and local_sha and remote_sha == local_sha and new_ver == __version__:
            msg = (
                f"LuxBot đã ở bản mới nhất (v{new_ver}{sha_tag}). Gõ 'luxbot' để mở."
                if vi
                else f"LuxBot is already up to date (v{new_ver}{sha_tag}). Run 'luxbot' to start."
            )
            return True, False, msg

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
        if remote_sha:
            sha_file.write_text(remote_sha + "\n", encoding="utf-8")

        ver_diff = f"v{__version__} → v{new_ver}" if new_ver != __version__ else f"v{new_ver}"
        msg = (
            f"Đã cập nhật LuxBot ({ver_diff}{sha_tag}). Gõ 'luxbot' để mở giao diện mới."
            if vi
            else f"Updated LuxBot ({ver_diff}{sha_tag}). Run 'luxbot' to launch the updated version."
        )
        return True, True, msg
    except Exception as exc:
        return False, False, f"Update failed: {exc}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class LuxBotApp:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.data_dir = config_path.parent
        self.cfg = load_config(config_path)
        self._print_lock = threading.Lock()
        self._interactive = False
        self._in_prompt = False
        self._palette_open = False
        # (start_row_1based, visible_rows, inner_width) of the Activity box for in-place redraw
        self._activity_geo: tuple[int, int, int] | None = None
        self._notice: tuple[str, str] | None = None  # (kind: ok|warn|err, text)
        self.engine = ExecutionEngine(
            self.cfg,
            data_dir=self.data_dir,
            config_path=config_path,
            on_log=self._on_engine_log,
        )
        self.webhook: LocalWebhookServer | None = None
        self.stream: SignalStreamClient | None = None

    @property
    def is_vi(self) -> bool:
        return str(self.cfg.get("lang") or "en").strip().lower() == "vi"

    def _set_notice(self, kind: str, text: str) -> None:
        self._notice = (kind, text) if text else None

    def _slash_items(self) -> tuple[tuple[str, str], ...]:
        return SLASH_COMMANDS_VI if self.is_vi else SLASH_COMMANDS_EN

    def _render_slash_palette(
        self,
        items: Any = None,
        selected_idx: int = 0,
        typed: str = "/",
    ) -> str:
        vi = self.is_vi
        cmds = list(items) if items is not None else list(self._slash_items())
        title = "Bảng lệnh LuxBot" if vi else "LuxBot Commands"
        if typed and len(typed) > 1:
            title += f" · lọc '{typed}'" if vi else f" · filter '{typed}'"
        w = min(80, term_width())
        rows: list[str] = []
        if not cmds:
            rows.append(
                f"  {YELLOW}! {'Không tìm thấy lệnh khớp. Nhấn Backspace để sửa.' if vi else 'No matching command. Press Backspace to edit.'}{RESET}"
            )
        else:
            for i, (cmd, desc) in enumerate(cmds):
                if i == selected_idx:
                    rows.append(f"{BRIGHT_CYAN}{BOLD}❯ {cmd:<10}{RESET} {BOLD}{WHITE}{desc}{RESET}")
                else:
                    rows.append(f"  {CYAN}{cmd:<10}{RESET} {DIM}{desc}{RESET}")
        rows.append("")
        hint = (
            "↑/↓ chọn · Enter chạy · Tab điền lệnh · Esc đóng"
            if vi
            else "↑/↓ select · Enter run · Tab complete · Esc close"
        )
        rows.append(f"  {GRAY}{hint}{RESET}")
        return render_box(rows, title=title, width=w, border_color=CYAN)

    def _set_palette_state(self, is_open: bool) -> None:
        self._palette_open = is_open

    def _build_activity_rows(self, max_rows: int) -> list[str]:
        vi = self.is_vi
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        has_api = bool(str(ex.get("api_key") or "").strip() and str(ex.get("api_secret") or "").strip())
        has_source = bool(
            (src.get("stream_enabled") and str(src.get("stream_url") or "").strip())
            or src.get("webhook_enabled")
        )

        recent = self.engine.recent_logs(max_rows)
        if recent:
            return [colorize_log_line(r) for r in recent[-max_rows:]]

        if not has_api or not has_source:
            if vi:
                return [
                    f"{BOLD}{WHITE}Bắt đầu nhanh (3 bước):{RESET}",
                    "",
                    f"  {GREEN if has_api else BRIGHT_CYAN}{'✓' if has_api else '1.'}{RESET} {BOLD}/api{RESET}      Gắn khóa API Binance Futures (nên thử Demo trước)",
                    f"  {GREEN if has_source else BRIGHT_CYAN}{'✓' if has_source else '2.'}{RESET} {BOLD}/source{RESET}   Nối luồng Stream (SSE / WebSocket) hoặc bật Webhook",
                    f"  {BRIGHT_CYAN}3.{RESET} {BOLD}/position{RESET} Chỉnh mức rủi ro SL & đòn bẩy — rồi gõ {BOLD}/arm{RESET}",
                    "",
                    f"{DIM}Mọi tín hiệu nhận được và lệnh khớp sẽ tự động cuộn tại khung này.{RESET}",
                ]
            return [
                f"{BOLD}{WHITE}Quick Start (3 steps):{RESET}",
                "",
                f"  {GREEN if has_api else BRIGHT_CYAN}{'✓' if has_api else '1.'}{RESET} {BOLD}/api{RESET}      Connect Binance Futures Live or Demo API keys",
                f"  {GREEN if has_source else BRIGHT_CYAN}{'✓' if has_source else '2.'}{RESET} {BOLD}/source{RESET}   Connect an SSE / WebSocket stream or local Webhook",
                f"  {BRIGHT_CYAN}3.{RESET} {BOLD}/position{RESET} Tune SL risk & leverage — then type {BOLD}/arm{RESET}",
                "",
                f"{DIM}Incoming signals and order executions stream live inside this pane.{RESET}",
            ]

        return [
            f"{DIM}{'Chưa có hoạt động nào. Gõ /test để chạy thử gói JSON mẫu.' if vi else 'No activity yet. Type /test to dry-run a sample JSON signal.'}{RESET}"
        ]

    def _on_engine_log(self, line: str) -> None:
        if not self._interactive:
            with self._print_lock:
                sys.stdout.write(f"  {colorize_log_line(line)}\n")
                sys.stdout.flush()
            return
        if not self._in_prompt or self._palette_open or not self._activity_geo:
            return
        start_row, vis_rows, inner_w = self._activity_geo
        rows = self._build_activity_rows(vis_rows)
        if len(rows) < vis_rows:
            rows.extend([""] * (vis_rows - len(rows)))
        else:
            rows = rows[-vis_rows:]

        buf = ["\033[s"]  # save cursor at `luxbot ❯ ...`
        for idx, row_text in enumerate(rows):
            buf.append(f"\033[{start_row + idx};3H{pad_line(row_text, inner_w)}")
        buf.append("\033[u")  # restore cursor seamlessly
        with self._print_lock:
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

    def ensure_first_run_language(self) -> None:
        cur = str(self.cfg.get("lang") or "").strip().lower()
        if cur in ("vi", "en"):
            return
        idx = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}v{__version__}{RESET}",
            header_right=f"{GRAY}CEX Futures Execution Client{RESET}",
            prompt_title="Chọn ngôn ngữ hiển thị  /  Choose interface language",
            options=[
                ("Tiếng Việt", "Giao diện & hướng dẫn bằng tiếng Việt"),
                ("English", "English terminal interface & prompts"),
            ],
            hint="↑ / ↓ hoặc bấm phím 1 / 2 rồi nhấn Enter  ·  Arrows or 1 / 2 + Enter",
            default_index=0,
        )
        self.cfg["lang"] = "vi" if idx == 0 else "en"
        save_config(self.cfg, self.config_path)

    def start_listeners(self) -> None:
        self.stop_listeners()
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        if bool(src.get("webhook_enabled", False)):
            self.webhook = LocalWebhookServer(
                host=str(src.get("webhook_host") or "127.0.0.1"),
                port=int(src.get("webhook_port") or 8788),
                secret=str(src.get("webhook_secret") or ""),
                on_signal=self.engine.handle_signal,
                on_log=self.engine.log,
            )
            if self.webhook.start():
                auth_tag = "HMAC/Bearer ON" if self.webhook.secret else "loopback only"
                self.engine.log(
                    f"[WEBHOOK] Listening on http://{self.webhook.host}:{self.webhook.port}/webhook ({auth_tag})"
                )

        stream_url = str(src.get("stream_url") or "").strip()
        if bool(src.get("stream_enabled", False)) and stream_url:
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

    def _build_overview_rows(self, *, probe_live: bool, compact_sidebar: bool) -> list[str]:
        vi = self.is_vi
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))

        has_api = bool(str(ex.get("api_key") or "").strip() and str(ex.get("api_secret") or "").strip())
        has_stream = bool(src.get("stream_enabled") and str(src.get("stream_url") or "").strip())
        has_webhook = bool(src.get("webhook_enabled"))

        # ── 1. Exchange ──
        v_name = venue_label(ex.get("venue"))
        note = str(ex.get("note") or "").strip()
        v_full = f"{v_name} · {note}" if note else v_name
        ex_rows: list[str] = []
        if not has_api:
            if compact_sidebar:
                ex_rows.append(f"{YELLOW}!{RESET}  {'Chưa gắn khóa sàn' if vi else 'Exchange API not set'}")
                ex_rows.append(f"   {DIM}{'Gõ /api nối Binance Demo / Thật' if vi else 'Type /api for Binance Demo / Live'}{RESET}")
            else:
                ex_rows.append(
                    f"{YELLOW}!{RESET}  {'Chưa gắn khóa sàn' if vi else 'Exchange API not set'}"
                    f"  {DIM}→ {'Gõ /api để kết nối Binance Futures (Demo / Thật)' if vi else 'Type /api to connect Binance Futures (Demo / Live)'}{RESET}"
                )
        else:
            masked = _mask_key(str(ex.get("api_key") or ""))
            if probe_live:
                st, detail = probe_exchange_api(self.cfg, timeout=5.0)
                if st == "ok":
                    ex_rows.append(f"{GREEN}●{RESET}  {BOLD}{WHITE}{v_full}{RESET}")
                    bal = self.engine.exchange.get_available_balance(asset="USDT")
                    if bal.get("ok"):
                        if vi:
                            ex_rows.append(
                                f"   Ví {WHITE}{float(bal.get('wallet') or 0):,.2f}{RESET} · Khả dụng {GREEN}{float(bal.get('available') or 0):,.2f} USDT{RESET}"
                            )
                        else:
                            ex_rows.append(
                                f"   Wallet {WHITE}{float(bal.get('wallet') or 0):,.2f}{RESET} · Avail {GREEN}{float(bal.get('available') or 0):,.2f} USDT{RESET}"
                            )
                    snap_fn = getattr(self.engine.exchange, "open_position_snapshot", None)
                    snap = snap_fn() if callable(snap_fn) else None
                    if isinstance(snap, dict):
                        cap = f"/{lim.max_positions}" if lim.max_positions > 0 else ""
                        syms = ", ".join(snap.get("symbols") or [])
                        lbl = "Vị thế mở" if vi else "Positions"
                        ex_rows.append(
                            f"   {lbl}: {WHITE}{snap.get('count', 0)}{cap}{RESET}" + (f" ({syms})" if syms else "")
                        )
                else:
                    ex_rows.append(f"{RED}×{RESET}  {BOLD}{v_full}{RESET}")
                    ex_rows.append(f"   {RED}{detail}{RESET} {GRAY}({masked}){RESET}")
            else:
                ex_rows.append(f"{GREEN}●{RESET}  {BOLD}{WHITE}{v_full}{RESET} {GRAY}({masked}){RESET}")

        # ── 2. Signal Sources ──
        src_rows: list[str] = []
        if not has_stream and not has_webhook:
            if compact_sidebar:
                src_rows.append(f"{YELLOW}!{RESET}  {'Chưa cài nguồn nhận' if vi else 'Signal source not set'}")
                src_rows.append(f"   {DIM}{'Gõ /source nối Stream hoặc Webhook' if vi else 'Type /source for Stream or Webhook'}{RESET}")
            else:
                src_rows.append(
                    f"{YELLOW}!{RESET}  {'Chưa cài nguồn nhận' if vi else 'Signal source not set'}"
                    f"  {DIM}→ {'Gõ /source để nối Stream (SSE/WS) hoặc Webhook' if vi else 'Type /source for SSE/WS stream or Webhook'}{RESET}"
                )
        else:
            if has_stream:
                if self.stream and self.stream.connected:
                    st_lbl = f"{GREEN}{'Đã kết nối' if vi else 'Connected'}{RESET}"
                    st_icon = f"{GREEN}●{RESET}"
                else:
                    st_lbl = f"{YELLOW}{self.stream.state if self.stream else ('Đang nối' if vi else 'Connecting')}{RESET}"
                    st_icon = f"{YELLOW}…{RESET}"
                src_rows.append(f"{st_icon}  Stream  : {st_lbl}")
                if not compact_sidebar:
                    src_rows[-1] += f" {DIM}{src.get('stream_url')}{RESET}"
            else:
                src_rows.append(f"{GRAY}○  Stream  : {'Chưa bật' if vi else 'Off'}{RESET}")

            if has_webhook:
                if self.webhook and self.webhook.running:
                    sec_s = "HMAC" if self.webhook.secret else ("nội bộ" if vi else "local")
                    src_rows.append(
                        f"{GREEN}●{RESET}  Webhook : {GREEN}{self.webhook.host}:{self.webhook.port}{RESET} {DIM}({sec_s}){RESET}"
                    )
                else:
                    err = self.webhook.last_error if self.webhook else ""
                    src_rows.append(f"{RED}×{RESET}  Webhook : {RED}{err or ('Chưa chạy' if vi else 'Stopped')}{RESET}")
            else:
                src_rows.append(f"{GRAY}○  Webhook : {'Chưa bật' if vi else 'Off'}{RESET}")

        # ── 3. Sizing & Protection ──
        if vi:
            cap_desc = (
                f"{sz.avail_pct:g}% khả dụng"
                if sz.capital_source == CAPITAL_AVAILABLE
                else f"Cố định {sz.equity:,.0f}U"
            )
            risk_desc = f"SL {sz.risk_pct:g}%" if sz.method == RISK_PCT else f"SL {sz.risk_usd:,.1f}U"
            lev_desc = "Tối đa sàn" if sz.leverage_mode == "max" else f"{sz.leverage:g}x"
            slip_desc = f"IOC ≤ {sz.max_slippage_pct:g}%" if sz.max_slippage_pct > 0 else "Market"
            pos_cap = f"Tối đa {lim.max_positions} vị thế" if lim.max_positions > 0 else "Không giới hạn"
            exit_s = "Bật" if src.get("close_on_exit_signal") else "Tắt"
            if compact_sidebar:
                sz_rows = [
                    f"   Vốn     : {WHITE}{cap_desc}{RESET} {GRAY}·{RESET} Rủi ro {WHITE}{risk_desc}{RESET}",
                    f"   Đòn bẩy : {WHITE}{lev_desc}{RESET} {GRAY}·{RESET} {pos_cap}",
                    f"   Bảo vệ  : {GREEN}SL trước{RESET} {GRAY}·{RESET} {WHITE}{slip_desc}{RESET}",
                    f"   Thoát   : Đóng theo tín hiệu: {WHITE}{exit_s}{RESET}",
                ]
            else:
                sz_rows = [
                    f"   Vốn: {WHITE}{cap_desc}{RESET} {GRAY}·{RESET} Rủi ro: {WHITE}{risk_desc}{RESET} {GRAY}·{RESET} Đòn bẩy: {WHITE}{lev_desc}{RESET}",
                    f"   Bảo vệ: {GREEN}SL trước{RESET} {GRAY}·{RESET} Trượt: {WHITE}{slip_desc}{RESET} {GRAY}·{RESET} {pos_cap} {GRAY}·{RESET} Đóng thoát: {exit_s}",
                ]
        else:
            cap_desc = (
                f"{sz.avail_pct:g}% avail"
                if sz.capital_source == CAPITAL_AVAILABLE
                else f"Fixed {sz.equity:,.0f}U"
            )
            risk_desc = f"SL {sz.risk_pct:g}%" if sz.method == RISK_PCT else f"SL {sz.risk_usd:,.1f}U"
            lev_desc = "Exchange Max" if sz.leverage_mode == "max" else f"{sz.leverage:g}x"
            slip_desc = f"IOC ≤ {sz.max_slippage_pct:g}%" if sz.max_slippage_pct > 0 else "Market"
            pos_cap = f"Max {lim.max_positions} pos" if lim.max_positions > 0 else "Unlimited"
            exit_s = "ON" if src.get("close_on_exit_signal") else "OFF"
            if compact_sidebar:
                sz_rows = [
                    f"   Capital  : {WHITE}{cap_desc}{RESET} {GRAY}·{RESET} Risk {WHITE}{risk_desc}{RESET}",
                    f"   Leverage : {WHITE}{lev_desc}{RESET} {GRAY}·{RESET} {pos_cap}",
                    f"   Guards   : {GREEN}SL-First{RESET} {GRAY}·{RESET} {WHITE}{slip_desc}{RESET}",
                    f"   Exit Sig : Close on exit: {WHITE}{exit_s}{RESET}",
                ]
            else:
                sz_rows = [
                    f"   Capital: {WHITE}{cap_desc}{RESET} {GRAY}·{RESET} Risk: {WHITE}{risk_desc}{RESET} {GRAY}·{RESET} Leverage: {WHITE}{lev_desc}{RESET}",
                    f"   Guards : {GREEN}SL-First{RESET} {GRAY}·{RESET} Slippage: {WHITE}{slip_desc}{RESET} {GRAY}·{RESET} {pos_cap} {GRAY}·{RESET} Exit-Close: {exit_s}",
                ]

        return [
            f"{BOLD}{CYAN}{'1. Kết nối sàn' if vi else '1. Exchange'}{RESET} {GRAY}(/api){RESET}",
            *ex_rows,
            "",
            f"{BOLD}{CYAN}{'2. Nguồn tín hiệu' if vi else '2. Signal Sources'}{RESET} {GRAY}(/source){RESET}",
            *src_rows,
            "",
            f"{BOLD}{CYAN}{'3. Khối lượng & Bảo vệ' if vi else '3. Sizing & Guards'}{RESET} {GRAY}(/position){RESET}",
            *sz_rows,
        ]

    def render_dashboard_text(
        self,
        *,
        probe_live: bool = True,
        width: int | None = None,
        height: int | None = None,
    ) -> str:
        vi = self.is_vi
        cols, rows = term_size()
        w = width if width is not None else term_width()
        h = height if height is not None else rows

        # ── Header Card (rows 1..3) ──
        subtitle = "Trình thực thi Futures cục bộ" if vi else "Local CEX Futures Execution Client"
        head_left = f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}v{__version__}{RESET}  {DIM}·  {subtitle}{RESET}"
        if self.engine.armed:
            arm_badge = f"{GREEN}{BOLD}[ ● {'Đang bật đặt lệnh' if vi else 'ARMED'} ]{RESET}"
        else:
            arm_badge = f"{YELLOW}{BOLD}[ ○ {'Đang tắt đặt lệnh' if vi else 'DISARMED'} ]{RESET}"
        head_lines = render_box_lines(
            [split_left_right(head_left, arm_badge, w - 4)],
            width=w,
            border_color=CYAN if self.engine.armed else GRAY,
        )

        # Notice / footer takes 2–3 rows at bottom
        footer_rows: list[str] = []
        if self._notice:
            nk, nt = self._notice
            nc = GREEN if nk == "ok" else (RED if nk == "err" else YELLOW)
            mark = "✓" if nk == "ok" else ("×" if nk == "err" else "!")
            footer_rows.append(f"  {nc}{mark} {nt}{RESET}")
        hint_line = (
            f"  {DIM}Gõ {RESET}{BRIGHT_CYAN}/{RESET}{DIM} mở bảng lệnh · {RESET}{CYAN}/status{RESET}{DIM} làm mới · {RESET}{CYAN}/logs{RESET}{DIM} nhật ký · {RESET}{CYAN}/lang{RESET}{DIM} ngôn ngữ · {RESET}{CYAN}/quit{RESET}{DIM} thoát{RESET}"
            if vi
            else f"  {DIM}Type {RESET}{BRIGHT_CYAN}/{RESET}{DIM} for menu · {RESET}{CYAN}/status{RESET}{DIM} refresh · {RESET}{CYAN}/logs{RESET}{DIM} full logs · {RESET}{CYAN}/lang{RESET}{DIM} lang · {RESET}{CYAN}/quit{RESET}{DIM} exit{RESET}"
        )
        footer_rows.append(hint_line)
        reserved_bottom = len(footer_rows) + 2  # footer + prompt row + 1 breathing row

        if w >= WIDE_MIN_WIDTH:
            # ── Wide 2-Column Layout: Left = Recent Activity | Right = System Overview ──
            right_w = min(48, max(42, int(w * 0.41)))
            left_w = w - right_w - 1

            ov_rows = self._build_overview_rows(probe_live=probe_live, compact_sidebar=True)
            avail_inner = max(len(ov_rows), min(max(12, h - 3 - 2 - reserved_bottom), 22))
            act_rows = self._build_activity_rows(avail_inner)

            left_box = render_box_lines(
                act_rows,
                title="Hoạt động gần đây" if vi else "Recent Activity",
                width=left_w,
                inner_height=avail_inner,
                tail=True,
                border_color=GRAY,
            )
            right_box = render_box_lines(
                ov_rows,
                title="Tổng quan trạng thái" if vi else "System Overview",
                width=right_w,
                inner_height=avail_inner,
                tail=False,
                border_color=CYAN if self.engine.armed else GRAY,
            )
            body_lines = join_columns(left_box, right_box, gap=" ")
            # Header = rows 1..3, split top border = row 4, first inner row = row 5
            self._activity_geo = (5, avail_inner, left_w - 4)
        else:
            # ── Narrow Stacked Layout: Pinned Overview top + Fixed-height Activity bottom ──
            ov_rows = self._build_overview_rows(probe_live=probe_live, compact_sidebar=False)
            ov_box = render_box_lines(
                ov_rows,
                title="Tổng quan trạng thái" if vi else "System Overview",
                width=w,
                border_color=CYAN if self.engine.armed else GRAY,
            )
            used_rows = len(head_lines) + len(ov_box) + reserved_bottom + 2
            act_inner = max(4, min(10, h - used_rows))
            act_rows = self._build_activity_rows(act_inner)
            act_box = render_box_lines(
                act_rows,
                title="Hoạt động gần đây" if vi else "Recent Activity",
                width=w,
                inner_height=act_inner,
                tail=True,
                border_color=GRAY,
            )
            body_lines = [*ov_box, *act_box]
            act_start_row = len(head_lines) + len(ov_box) + 2  # +1 for top border, +1 for 1-based
            self._activity_geo = (act_start_row, act_inner, w - 4)

        return "\n".join([*head_lines, *body_lines, *footer_rows])

    def paint_dashboard(self, *, probe_live: bool = True, clear: bool = True) -> None:
        with self._print_lock:
            if clear:
                clear_screen()
            sys.stdout.write(self.render_dashboard_text(probe_live=probe_live) + "\n")
            sys.stdout.flush()
            self._notice = None

    def _prompt(self, label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default != "" else ""
        val = input(f"  {label}{suffix}: ").strip()
        return val if val != "" else default

    def cmd_lang(self, arg: str = "") -> None:
        choice = arg.strip().lower()
        if choice not in ("en", "vi"):
            idx = pick_option(
                header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}v{__version__}{RESET}",
                header_right=f"{GRAY}Language / Ngôn ngữ{RESET}",
                prompt_title="Chọn ngôn ngữ hiển thị  /  Choose interface language",
                options=[
                    ("Tiếng Việt", "Giao diện & hướng dẫn bằng tiếng Việt"),
                    ("English", "English terminal interface & prompts"),
                ],
                hint="↑ / ↓ hoặc bấm 1 / 2 + Enter",
                default_index=0 if self.is_vi else 1,
            )
            choice = "vi" if idx == 0 else "en"
        self.cfg["lang"] = choice
        save_config(self.cfg, self.config_path)
        self._set_notice("ok", "Đã chuyển ngôn ngữ sang Tiếng Việt." if choice == "vi" else "Interface language switched to English.")
        self.paint_dashboard(probe_live=False, clear=True)

    def cmd_api(self) -> None:
        vi = self.is_vi
        ex = dict(self.cfg.get("exchange") or {})
        cur_venue = str(ex.get("venue") or VENUE_DEMO)
        idx = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /api{RESET}",
            header_right=f"{GRAY}{'Kết nối Binance Futures' if vi else 'Binance Futures API'}{RESET}",
            prompt_title="Chọn môi trường sàn giao dịch" if vi else "Select Binance Futures environment",
            options=[
                ("Binance Futures Demo", "Tài khoản thử nghiệm — demo-fapi.binance.com" if vi else "Paper funds — demo-fapi.binance.com"),
                ("Binance Futures Live", "Tài khoản tiền thật — fapi.binance.com" if vi else "Real funds — fapi.binance.com"),
                ("Quay lại màn hình chính" if vi else "Back to dashboard", ""),
            ],
            hint="↑ / ↓ hoặc bấm 1–3 + Enter" if vi else "Arrows or 1–3 + Enter",
            default_index=0 if cur_venue == VENUE_DEMO else 1,
        )
        if idx == 2:
            self.paint_dashboard(probe_live=False, clear=True)
            return
        venue = VENUE_DEMO if idx == 0 else VENUE_LIVE

        clear_screen()
        w = min(74, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}{venue_label(venue)}{RESET}",
                    f"{DIM}{'Khóa API chỉ lưu cục bộ trên máy bạn (không gửi đi đâu ngoài Binance).' if vi else 'Keys stay strictly on this machine and only sign requests to Binance.'}{RESET}",
                ],
                title="Nhập khóa API" if vi else "Enter API Credentials",
                width=w,
                border_color=CYAN,
            )
        )
        print()
        note = self._prompt("Ghi chú tài khoản (tùy chọn)" if vi else "Account label (optional)", str(ex.get("note") or ""))
        api_key = self._prompt("API Key", "").strip()
        if not api_key:
            self._set_notice("warn", "Đã hủy cài đặt API." if vi else "API setup canceled.")
            self.paint_dashboard(probe_live=False, clear=True)
            return
        api_secret = getpass.getpass("  API Secret (ẩn khi gõ): " if vi else "  API Secret (hidden): ").strip()
        if not api_secret:
            self._set_notice("warn", "Đã hủy cài đặt API." if vi else "API setup canceled.")
            self.paint_dashboard(probe_live=False, clear=True)
            return

        print(f"\n  {DIM}{'Đang kiểm tra khóa trực tiếp với Binance (đối chiếu Live/Demo)...' if vi else 'Verifying credentials with Binance (Live/Demo cross-check)...'}{RESET}")
        ok, detail = verify_key_against_venues(api_key, api_secret, venue)
        if not ok:
            self._set_notice("err", f"{'Xác thực thất bại' if vi else 'Verification failed'}: {detail}")
            self.paint_dashboard(probe_live=False, clear=True)
            return

        ex["adapter"] = "binance"
        ex["venue"] = venue
        ex["api_key"] = api_key
        ex["api_secret"] = api_secret
        ex["note"] = note[:60]
        self.cfg["exchange"] = ex
        save_config(self.cfg, self.config_path)
        self.engine.reload_exchange()
        self._set_notice("ok", f"{'Đã lưu & kết nối thành công' if vi else 'Saved & verified'}: {detail}")
        self.paint_dashboard(probe_live=True, clear=True)

    def cmd_source(self) -> None:
        vi = self.is_vi
        src = dict(self.cfg.get("source") or {})
        idx = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /source{RESET}",
            header_right=f"{GRAY}{'Nguồn tín hiệu JSON' if vi else 'JSON Signal Sources'}{RESET}",
            prompt_title="Chọn cách LuxBot nhận tín hiệu" if vi else "Choose how LuxBot receives JSON signals",
            options=[
                ("Luồng Stream (SSE / WebSocket)" if vi else "Outbound Stream (SSE / WebSocket)", "Chủ động nối tới URL nguồn tín hiệu" if vi else "Connect out to an SSE or WebSocket URL"),
                ("Máy chủ Webhook cục bộ (HTTP POST)" if vi else "Local HTTP Webhook Server", "Mở cổng cục bộ nhận gói JSON POST" if vi else "Listen locally on /webhook with HMAC/Bearer"),
                ("Bật cả Stream + Webhook" if vi else "Enable both Stream & Webhook", "Chạy song song & tự lọc trùng signal_id" if vi else "Dual transport with automatic deduplication"),
                ("Tắt tất cả nguồn nhận" if vi else "Disable all sources", ""),
                ("Quay lại màn hình chính" if vi else "Back to dashboard", ""),
            ],
            hint="↑ / ↓ hoặc bấm 1–5 + Enter" if vi else "Arrows or 1–5 + Enter",
            default_index=0,
        )
        if idx == 4:
            self.paint_dashboard(probe_live=False, clear=True)
            return

        if idx == 3:
            src["stream_enabled"] = False
            src["webhook_enabled"] = False
            self.cfg["source"] = src
            save_config(self.cfg, self.config_path)
            self.start_listeners()
            self._set_notice("ok", "Đã tắt các nguồn nhận tín hiệu." if vi else "All signal sources disabled.")
            self.paint_dashboard(probe_live=False, clear=True)
            return

        use_stream = idx in (0, 2)
        use_wh = idx in (1, 2)
        clear_screen()
        w = min(74, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}{'Thiết lập thông số kết nối' if vi else 'Configure Signal Connection'}{RESET}",
                    f"{DIM}{'Nhấn Enter để giữ giá trị hiện tại trong ngoặc vuông [ ].' if vi else 'Press Enter to keep existing values shown in [ ].'}{RESET}",
                ],
                title="Nguồn tín hiệu (/source)" if vi else "Signal Source (/source)",
                width=w,
                border_color=CYAN,
            )
        )
        print()

        src["stream_enabled"] = use_stream
        if use_stream:
            src["stream_url"] = self._prompt(
                "URL luồng tín hiệu (SSE https://... hoặc WS wss://...)" if vi else "Stream URL (SSE https://... or WS wss://...)",
                str(src.get("stream_url") or ""),
            )
            masked_tok = _mask_key(str(src.get("stream_api_key") or ""), empty_label="chưa cài" if vi else "not set")
            new_tok = getpass.getpass(
                f"  API Key / Bearer Token (ẩn, Enter để giữ [{masked_tok}]): "
                if vi
                else f"  API Key / Bearer Token (hidden, Enter to keep [{masked_tok}]): "
            ).strip()
            if new_tok:
                src["stream_api_key"] = new_tok

        src["webhook_enabled"] = use_wh
        if use_wh:
            src["webhook_host"] = self._prompt(
                "Địa chỉ bind (mặc định 127.0.0.1)" if vi else "Bind host",
                str(src.get("webhook_host") or "127.0.0.1"),
            )
            try:
                src["webhook_port"] = int(
                    self._prompt("Cổng lắng nghe (port)" if vi else "Bind port", str(src.get("webhook_port") or 8788))
                )
            except ValueError:
                src["webhook_port"] = 8788
            masked_wh = _mask_key(str(src.get("webhook_secret") or ""), empty_label="không khóa" if vi else "none")
            wh_sec = getpass.getpass(
                f"  Secret xác thực HMAC/Bearer (ẩn, Enter giữ [{masked_wh}], '-' để bỏ): "
                if vi
                else f"  Webhook HMAC/Bearer Secret (hidden, Enter to keep [{masked_wh}], '-' to clear): "
            ).strip()
            if wh_sec == "-":
                src["webhook_secret"] = ""
            elif wh_sec:
                src["webhook_secret"] = wh_sec

        en_exit = self._prompt(
            "Tự đóng vị thế khi nhận tín hiệu thoát (tpsl.hit / close)? (y/n)"
            if vi
            else "Close open position on external exit/tpsl.hit signal? (y/n)",
            "y" if src.get("close_on_exit_signal") else "n",
        ).lower()
        src["close_on_exit_signal"] = en_exit.startswith("y")

        self.cfg["source"] = src
        save_config(self.cfg, self.config_path)
        self.start_listeners()
        self._set_notice("ok", "Đã lưu và khởi động lại bộ nhận tín hiệu." if vi else "Signal sources saved and started.")
        self.paint_dashboard(probe_live=False, clear=True)

    def cmd_position(self) -> None:
        vi = self.is_vi
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))
        clear_screen()
        w = min(74, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}{'Cấu hình Khối lượng & Quản trị rủi ro' if vi else 'Position Sizing & Risk Guards'}{RESET}",
                    f"{DIM}{'Nhấn Enter để giữ nguyên giá trị đang chọn trong ngoặc vuông [ ].' if vi else 'Press Enter to keep current values shown in [ ].'}{RESET}",
                ],
                title="Vị thế (/position)" if vi else "Position (/position)",
                width=w,
                border_color=CYAN,
            )
        )
        print()

        cap_choice = self._prompt(
            "Nguồn vốn: 1) % Số dư khả dụng  2) Vốn cố định USDT"
            if vi
            else "Capital base: 1) Live Available %  2) Fixed USDT",
            "1" if sz.capital_source == CAPITAL_AVAILABLE else "2",
        )
        if cap_choice == "2":
            sz.capital_source = CAPITAL_FIXED
            sz.equity = max(1.0, float(self._prompt("Vốn cố định (USDT)" if vi else "Fixed capital (USDT)", f"{sz.equity:g}")))
        else:
            sz.capital_source = CAPITAL_AVAILABLE
            sz.avail_pct = max(
                1.0,
                min(100.0, float(self._prompt("% Số dư khả dụng phân bổ (1-100)" if vi else "Percent of available USDT (1-100)", f"{sz.avail_pct:g}"))),
            )

        m_choice = self._prompt(
            "Rủi ro chạm SL: 1) % vốn  2) Số USDT cố định"
            if vi
            else "SL Risk mode: 1) % of capital  2) Fixed USDT",
            "1" if sz.method == RISK_PCT else "2",
        )
        if m_choice == "2":
            sz.method = RISK_USD
            sz.risk_usd = max(0.1, float(self._prompt("Mức lỗ tại SL (USDT)" if vi else "Loss at SL (USDT)", f"{sz.risk_usd:g}")))
        else:
            sz.method = RISK_PCT
            sz.risk_pct = max(0.05, float(self._prompt("Mức lỗ tại SL (%)" if vi else "Loss at SL (%)", f"{sz.risk_pct:g}")))

        lev_choice = self._prompt(
            "Đòn bẩy: 1) Tối đa theo mã trên sàn  2) Cố định tùy chỉnh"
            if vi
            else "Leverage: 1) Exchange max per symbol  2) Custom fixed",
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
                        else "Max entry slippage % via LIMIT IOC (0 = off)",
                        f"{sz.max_slippage_pct:g}",
                    )
                ),
            ),
        )
        lim.max_positions = max(
            0, int(self._prompt("Số vị thế mở đồng thời tối đa (0 = không giới hạn)" if vi else "Max open positions (0 = unlimited)", str(lim.max_positions)))
        )
        lim.session_loss_usd = max(
            0.0, float(self._prompt("Tự dừng khi lỗ phiên chạm USDT (0 = tắt)" if vi else "Session loss stop USDT (0 = off)", f"{lim.session_loss_usd:g}"))
        )
        lim.session_profit_usd = max(
            0.0, float(self._prompt("Tự dừng khi lời phiên chạm USDT (0 = tắt)" if vi else "Session profit stop USDT (0 = off)", f"{lim.session_profit_usd:g}"))
        )

        self.cfg["sizing"] = sz.to_dict()
        self.cfg["limits"] = lim.to_dict()
        save_config(self.cfg, self.config_path)
        self._set_notice("ok", "Đã lưu cấu hình khối lượng & quản trị rủi ro." if vi else "Position sizing & protection saved.")
        self.paint_dashboard(probe_live=False, clear=True)

    def cmd_arm(self) -> None:
        vi = self.is_vi
        ex = self.cfg.get("exchange") if isinstance(self.cfg.get("exchange"), dict) else {}
        if not str(ex.get("api_key") or "").strip():
            self._set_notice("err", "Hãy gắn khóa API bằng /api trước khi bật đặt lệnh." if vi else "Configure an API key with /api before arming.")
            self.paint_dashboard(probe_live=False, clear=True)
            return
        st, detail = probe_exchange_api(self.cfg, timeout=5.0)
        if st != "ok":
            self._set_notice("err", f"{'Kiểm tra API sàn thất bại' if vi else 'Exchange API check failed'}: {detail}")
            self.paint_dashboard(probe_live=False, clear=True)
            return
        self.engine.arm()
        self._set_notice("ok", "Đã BẬT chế độ tự động đặt lệnh lên sàn." if vi else "Order execution ARMED.")
        self.paint_dashboard(probe_live=True, clear=True)

    def cmd_test(self, arg: str = "") -> None:
        sample = (
            arg.strip()
            or '{"event":"action.triggered","symbol":"BTCUSDT","side":"LONG","entry_price":95000,"tp_pct":2.0,"sl_pct":1.0}'
        )
        res = self.engine.dry_run_signal(sample)
        title = "Chạy thử tín hiệu (không gửi lệnh lên sàn)" if self.is_vi else "Dry-Run Signal Simulation (No Order Sent)"
        pretty = json.dumps(res, indent=2, ensure_ascii=False).splitlines()
        clear_screen()
        print()
        print(render_box(pretty, title=title, width=term_width(), border_color=CYAN))
        print(f"\n  {DIM}{'Gõ /status để về màn hình chính, hoặc gõ / để mở bảng lệnh.' if self.is_vi else 'Type /status to return to dashboard, or / for menu.'}{RESET}\n")

    def cmd_update(self) -> bool:
        vi = self.is_vi
        print(f"  {DIM}{'Đang kiểm tra bản mới nhất trên GitHub…' if vi else 'Checking latest release on GitHub…'}{RESET}")
        ok, changed, msg = self_update(vi=vi)
        if ok and changed:
            print(f"  {GREEN}✓ {msg}{RESET}")
            return True
        self._set_notice("ok" if ok else "err", msg)
        self.paint_dashboard(probe_live=False, clear=True)
        return False

    def run_interactive(self) -> int:
        self._interactive = True
        respawn = False
        prompt_str = f"  {BRIGHT_CYAN}{BOLD}luxbot{RESET} {GRAY}❯{RESET} "
        with alt_screen():
            self.ensure_first_run_language()
            self.start_listeners()
            self.paint_dashboard(probe_live=True, clear=True)
            while True:
                try:
                    self._in_prompt = True
                    line = read_line(
                        prompt_str,
                        slash_items=self._slash_items(),
                        render_box_fn=self._render_slash_palette,
                        on_palette_state=self._set_palette_state,
                        on_hide_redraw=lambda: self.paint_dashboard(probe_live=False, clear=True),
                    )
                except (KeyboardInterrupt, EOFError):
                    print()
                    break
                finally:
                    self._in_prompt = False

                if not line:
                    self.paint_dashboard(probe_live=False, clear=True)
                    continue
                parts = line.split(None, 1)
                cmd = parts[0].lower()
                rest = parts[1] if len(parts) > 1 else ""

                if cmd in ("/quit", "/exit", "quit", "exit"):
                    break
                elif cmd in ("/help", "help", "/"):
                    clear_screen()
                    print()
                    print(self._render_slash_palette(self._slash_items(), 0, "/"))
                    print(f"\n  {DIM}{'Gõ lệnh bên dưới hoặc /status để về màn hình chính.' if self.is_vi else 'Type a command below or /status to return to dashboard.'}{RESET}\n")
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
                    self._set_notice("warn", "Đã tạm dừng đặt lệnh (vẫn giữ lắng nghe tín hiệu)." if self.is_vi else "Order execution DISARMED.")
                    self.paint_dashboard(probe_live=False, clear=True)
                elif cmd == "/test":
                    self.cmd_test(rest)
                elif cmd == "/status":
                    self.paint_dashboard(probe_live=True, clear=True)
                elif cmd == "/logs":
                    rows = [colorize_log_line(r) for r in self.engine.recent_logs(24)] or [
                        f"{DIM}{'Chưa có nhật ký hoạt động nào.' if self.is_vi else 'No activity logs yet.'}{RESET}"
                    ]
                    clear_screen()
                    print()
                    print(render_box(rows, title="Nhật ký hoạt động" if self.is_vi else "Activity Logs", width=term_width(), border_color=CYAN))
                    print(f"\n  {DIM}{'Gõ /status để quay lại màn hình chính, hoặc gõ / để mở bảng lệnh.' if self.is_vi else 'Type /status to return to dashboard, or / for commands.'}{RESET}\n")
                elif cmd == "/lang":
                    self.cmd_lang(rest)
                elif cmd == "/update":
                    if self.cmd_update():
                        respawn = True
                        break
                else:
                    msg = (
                        f"Không nhận diện được lệnh `{cmd}`. Gõ `/` để xem danh sách lệnh."
                        if self.is_vi
                        else f"Unknown command `{cmd}`. Type `/` to view available commands."
                    )
                    self._set_notice("warn", msg)
                    self.paint_dashboard(probe_live=False, clear=True)

            self.stop_listeners()

        if respawn:
            return subprocess.call(
                [sys.executable, "-m", "luxbot", "--config", str(self.config_path)]
            )
        return 0

    def run_headless(self, *, force_arm: bool = False) -> int:
        self._interactive = False
        if not str(self.cfg.get("lang") or "").strip():
            self.cfg["lang"] = "en"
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
        print(self.render_dashboard_text(probe_live=True))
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
    cfg_path = Path(args.config).expanduser().resolve() if args.config else default_config_path()
    if args.update:
        cur_cfg = load_config(cfg_path)
        is_vi = str(cur_cfg.get("lang") or "").strip().lower() == "vi"
        ok, _changed, msg = self_update(vi=is_vi)
        color = GREEN if ok else RED
        mark = "✓" if ok else "×"
        print(f"  {color}{mark} {msg}{RESET}")
        return 0 if ok else 1

    app = LuxBotApp(cfg_path)
    if args.headless:
        return app.run_headless(force_arm=bool(args.arm))
    if args.arm:
        app.cmd_arm()
    return app.run_interactive()
