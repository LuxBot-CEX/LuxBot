from __future__ import annotations

"""Interactive 2-column TUI/CLI with 2 API slots, instant Esc cancel, and async balance sync."""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from luxbot import __version__
from luxbot.daemon import (
    clear_daemon_state,
    format_uptime,
    get_daemon_state,
    is_autostart_enabled,
    pop_daemon_command,
    read_persistent_logs,
    send_daemon_command,
    set_autostart,
    start_background_daemon,
    stop_background_daemon,
    write_daemon_state,
)
from luxbot.engine import ExecutionEngine
from luxbot.exchange import (
    VENUE_DEMO,
    VENUE_LIVE,
    normalize_venue,
    probe_all_slots_parallel,
    venue_label,
    verify_key_against_venues,
)
from luxbot.keys import read_line, read_prompt, read_secret
from luxbot.paths import (
    clear_exchange_slot,
    default_config_path,
    load_config,
    luxbot_home,
    normalize_exchange_slots,
    save_config,
    set_exchange_slot,
    slot_has_keys,
)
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
    ("/api", "Configure Binance Futures API 1 & API 2 (Live / Demo)"),
    ("/source", "Configure Signal API (SSE/WS) or local Webhook"),
    ("/position", "Configure capital, SL risk, leverage & slippage guard"),
    ("/arm", "Enable automatic order execution"),
    ("/disarm", "Pause order execution (keep listeners running)"),
    ("/bg", "Run LuxBot in background (safe to close terminal) & autostart"),
    ("/test", "Dry-run a JSON signal without placing any order"),
    ("/status", "Refresh exchange wallet balances, positions & listeners"),
    ("/logs", "Show full recent execution activity logs"),
    ("/lang", "Switch interface language (English / Tiếng Việt)"),
    ("/update", "Update LuxBot to the latest release from GitHub"),
    ("/quit", "Exit dashboard (keeps background daemon running if active)"),
)

SLASH_COMMANDS_VI: tuple[tuple[str, str], ...] = (
    ("/api", "Quản lý khóa API 1 & API 2 Binance Futures (Sàn thật / Demo)"),
    ("/source", "Cài đặt Signal API (SSE/WS) hoặc Webhook cục bộ"),
    ("/position", "Cài đặt vốn, rủi ro chạm SL, đòn bẩy & giới hạn trượt giá"),
    ("/arm", "Bật chế độ tự động đặt lệnh lên sàn"),
    ("/disarm", "Tạm dừng đặt lệnh (vẫn giữ kết nối lắng nghe tín hiệu)"),
    ("/bg", "Chế độ chạy nền (tắt cửa sổ vẫn chạy 24/7) & tự mở cùng máy"),
    ("/test", "Chạy thử gói JSON để kiểm tra khối lượng (không gửi lệnh)"),
    ("/status", "Làm mới số dư ví, vị thế đang mở và trạng thái kết nối"),
    ("/logs", "Xem toàn bộ nhật ký hoạt động chi tiết"),
    ("/lang", "Đổi ngôn ngữ hiển thị (Tiếng Việt / English)"),
    ("/update", "Cập nhật LuxBot bản mới nhất từ GitHub"),
    ("/quit", "Thoát bảng điều khiển (nếu đang chạy nền thì vẫn chạy tiếp)"),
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
        self._activity_geo: tuple[int, int, int] | None = None
        # (start_row_1based, visible_rows, start_col_1based, inner_width) of right overview panel
        self._overview_geo: tuple[int, int, int, int] | None = None
        self._slot_snaps: dict[int, dict[str, Any]] = {}
        self._syncing_slots = False
        self._notice: tuple[str, str] | None = None
        self._is_daemon_worker = False
        self._bg_cache: dict[str, Any] | None = None
        self._exit_banner: list[str] = []
        self._stop_follower = threading.Event()
        self._follower_thread: threading.Thread | None = None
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

    def _any_slot_configured(self) -> bool:
        return any(slot_has_keys(s) for s in normalize_exchange_slots(self.cfg))

    def _build_activity_rows(self, max_rows: int) -> list[str]:
        vi = self.is_vi
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        has_api = self._any_slot_configured()
        has_source = bool(
            (src.get("stream_enabled") and str(src.get("stream_url") or "").strip())
            or (
                src.get("webhook_enabled")
                and (
                    str(src.get("webhook_secret") or "").strip()
                    or (self.webhook is not None and self.webhook.received_count > 0)
                )
            )
        )

        recent = self.engine.recent_logs(max_rows)
        if recent:
            return [colorize_log_line(r) for r in recent[-max_rows:]]

        if not has_api or not has_source:
            if vi:
                return [
                    f"{BOLD}{WHITE}Bắt đầu nhanh (3 bước):{RESET}",
                    "",
                    f"  {GREEN if has_api else BRIGHT_CYAN}{'✓' if has_api else '1.'}{RESET} {BOLD}/api{RESET}      Gắn khóa API 1 / API 2 Binance Futures (nên thử Demo trước)",
                    f"  {GREEN if has_source else BRIGHT_CYAN}{'✓' if has_source else '2.'}{RESET} {BOLD}/source{RESET}   Nối Signal API (URL + Key) hoặc bật Webhook cục bộ",
                    f"  {BRIGHT_CYAN}3.{RESET} {BOLD}/position{RESET} Chỉnh mức rủi ro SL & đòn bẩy — rồi gõ {BOLD}/arm{RESET}",
                    "",
                    f"{DIM}Mọi tín hiệu nhận được và lệnh khớp sẽ tự động cuộn tại khung này.{RESET}",
                ]
            return [
                f"{BOLD}{WHITE}Quick Start (3 steps):{RESET}",
                "",
                f"  {GREEN if has_api else BRIGHT_CYAN}{'✓' if has_api else '1.'}{RESET} {BOLD}/api{RESET}      Connect API 1 / API 2 Binance Futures (Live or Demo)",
                f"  {GREEN if has_source else BRIGHT_CYAN}{'✓' if has_source else '2.'}{RESET} {BOLD}/source{RESET}   Connect Signal API (URL + Key) or local Webhook",
                f"  {BRIGHT_CYAN}3.{RESET} {BOLD}/position{RESET} Tune SL risk & leverage — then type {BOLD}/arm{RESET}",
                "",
                f"{DIM}Incoming signals and order executions stream live inside this pane.{RESET}",
            ]

        return [
            f"{DIM}{'Chưa có hoạt động nào. Gõ /test để chạy thử gói JSON mẫu.' if vi else 'No activity yet. Type /test to dry-run a sample JSON signal.'}{RESET}"
        ]

    def _bg_state(self, *, refresh: bool = False) -> dict[str, Any] | None:
        if self._is_daemon_worker:
            return None
        if refresh or self._bg_cache is None:
            self._bg_cache = get_daemon_state(self.data_dir)
        return self._bg_cache

    def _notify_daemon_reload(self) -> None:
        if not self._is_daemon_worker and get_daemon_state(self.data_dir) is not None:
            send_daemon_command(self.data_dir, "reload")
            self._bg_cache = get_daemon_state(self.data_dir)

    def _repaint_activity_in_place(self) -> None:
        if not self._interactive or not self._in_prompt or self._palette_open or not self._activity_geo:
            return
        start_row, vis_rows, inner_w = self._activity_geo
        rows = self._build_activity_rows(vis_rows)
        if len(rows) < vis_rows:
            rows.extend([""] * (vis_rows - len(rows)))
        else:
            rows = rows[-vis_rows:]

        buf = ["\033[s"]
        for idx, row_text in enumerate(rows):
            buf.append(f"\033[{start_row + idx};3H{pad_line(row_text, inner_w)}")
        buf.append("\033[u")
        with self._print_lock:
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

    def _on_engine_log(self, line: str) -> None:
        if not self._interactive:
            with self._print_lock:
                sys.stdout.write(f"  {colorize_log_line(line)}\n")
                sys.stdout.flush()
            return
        self._repaint_activity_in_place()

    def _repaint_overview_in_place(self) -> None:
        """Update Right Overview card in-place without clearing screen or interrupting prompt input."""
        if not self._interactive or not self._in_prompt or self._palette_open or not self._overview_geo:
            return
        start_row, vis_rows, start_col, inner_w = self._overview_geo
        compact = start_col > 4
        ov_rows = self._build_overview_rows(compact_sidebar=compact)
        if len(ov_rows) < vis_rows:
            ov_rows.extend([""] * (vis_rows - len(ov_rows)))
        else:
            ov_rows = ov_rows[:vis_rows]
        buf = ["\033[s"]
        for idx, row_text in enumerate(ov_rows):
            buf.append(f"\033[{start_row + idx};{start_col}H{pad_line(row_text, inner_w)}")
        buf.append("\033[u")
        with self._print_lock:
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

    def refresh_slots_async(self) -> None:
        """Probe both API slots in parallel in the background so UI never freezes or flashes blank."""
        if not self._any_slot_configured():
            self._slot_snaps = {}
            self._syncing_slots = False
            return
        self._syncing_slots = True

        def _worker() -> None:
            try:
                snaps = probe_all_slots_parallel(self.cfg, data_dir=self.data_dir, timeout=5.0)
                self._slot_snaps = snaps
            finally:
                self._syncing_slots = False
            self._repaint_overview_in_place()

        threading.Thread(target=_worker, name="luxbot-slot-sync", daemon=True).start()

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
        if not self._is_daemon_worker:
            bg = get_daemon_state(self.data_dir)
            self._bg_cache = bg
            if bg is not None:
                send_daemon_command(self.data_dir, "reload")
                return
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        if bool(src.get("webhook_enabled", False)):
            self.webhook = LocalWebhookServer(
                host=str(src.get("webhook_host") or "127.0.0.1"),
                port=int(src.get("webhook_port") or 8788),
                secret=str(src.get("webhook_secret") or ""),
                on_signal=self.engine.handle_signal,
                on_log=self.engine.log,
                on_state_change=self._repaint_overview_in_place,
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
                on_state_change=self._repaint_overview_in_place,
            )
            self.stream.start()
        self.engine.start_watchdog()

    def stop_listeners(self) -> None:
        if self.stream is not None:
            self.stream.on_state_change = None
            self.stream.stop()
            self.stream = None
        if self.webhook is not None:
            self.webhook.on_state_change = None
            self.webhook.stop()
            self.webhook = None
        self.engine.stop_watchdog()

    def _stream_status_summary(self) -> str:
        vi = self.is_vi
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        url = str(src.get("stream_url") or "").strip()
        if not (src.get("stream_enabled") and url):
            return "Chưa cài" if vi else "Not configured"
        bg = self._bg_state()
        if bg is not None:
            proto = str(bg.get("stream_transport") or ("WS" if url.lower().startswith(("ws://", "wss://")) else "SSE"))
            sk = str(bg.get("stream_status_kind") or "")
            err = str(bg.get("stream_last_error") or "")
            if bg.get("stream_connected"):
                return f"{'Đã kết nối' if vi else 'Connected'} ({proto})"
            if sk == "auth_error":
                return f"{'Sai khóa' if vi else 'Auth error'} ({err or '401'})"
            if sk == "error":
                base = "Mất kết nối" if vi else "Disconnected"
                return f"{base} ({err})" if err else base
            return "Đang kết nối…" if vi else "Connecting…"
        st = self.stream
        if st and st.connected:
            proto = st.transport or ("WS" if url.lower().startswith(("ws://", "wss://")) else "SSE")
            return f"{'Đã kết nối' if vi else 'Connected'} ({proto})"
        if st and st.status_kind == "auth_error":
            err = st.last_error or "401"
            return f"{'Sai khóa' if vi else 'Auth error'} ({err})"
        if st and st.status_kind == "error":
            err = st.last_error
            base = "Mất kết nối" if vi else "Disconnected"
            return f"{base} ({err})" if err else base
        return "Đang kết nối…" if vi else "Connecting…"

    def _webhook_status_summary(self) -> str:
        vi = self.is_vi
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        if not src.get("webhook_enabled"):
            return "Chưa cài" if vi else "Not configured"
        bg = self._bg_state()
        if bg is not None:
            port_bg = int(bg.get("webhook_port") or src.get("webhook_port") or 8788)
            if not bg.get("webhook_running"):
                return f"{'Lỗi mở cổng' if vi else 'Bind error'} :{port_bg}"
            rc_bg = int(bg.get("webhook_received_count") or 0)
            if rc_bg > 0:
                at_bg = f" ({bg.get('webhook_last_received_at')})" if bg.get("webhook_last_received_at") else ""
                unit = "gói" if vi else "pkt"
                return f":{port_bg} · {rc_bg} {unit}{at_bg}"
            if bg.get("webhook_last_auth_error"):
                return f"{'Sai Secret' if vi else 'Bad secret'} (:{port_bg})"
            return f"Chờ POST :{port_bg} (0 gói)" if vi else f"Waiting :{port_bg} (0 pkt)"
        wh = self.webhook
        port = wh.port if wh else int(src.get("webhook_port") or 8788)
        if not wh or not wh.running:
            return f"{'Lỗi mở cổng' if vi else 'Bind error'} :{port}"
        if wh.received_count > 0:
            at = f" ({wh.last_received_at})" if wh.last_received_at else ""
            unit = "gói" if vi else "pkt"
            return f":{port} · {wh.received_count} {unit}{at}"
        if wh.last_auth_error:
            return f"{'Sai Secret' if vi else 'Bad secret'} (:{port})"
        return (
            f"Chờ POST :{port} (0 gói)"
            if vi
            else f"Waiting :{port} (0 pkt)"
        )

    def _build_overview_rows(self, *, compact_sidebar: bool) -> list[str]:
        vi = self.is_vi
        slots = normalize_exchange_slots(self.cfg)
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))

        has_any_api = any(slot_has_keys(s) for s in slots)
        has_stream = bool(src.get("stream_enabled") and str(src.get("stream_url") or "").strip())
        has_webhook = bool(src.get("webhook_enabled"))

        # ── 1. Exchange (API 1 & API 2) ──
        ex_rows: list[str] = []
        if not has_any_api:
            if compact_sidebar:
                ex_rows.append(f"{YELLOW}!{RESET}  {'Chưa gắn khóa sàn (API 1 / API 2)' if vi else 'No API keys set (API 1 / API 2)'}")
                ex_rows.append(f"   {DIM}{'Gõ /api nối Binance Demo / Thật' if vi else 'Type /api for Binance Demo / Live'}{RESET}")
            else:
                ex_rows.append(
                    f"{YELLOW}!{RESET}  {'Chưa gắn khóa sàn' if vi else 'Exchange API not set'}"
                    f"  {DIM}→ {'Gõ /api để kết nối API 1 / API 2 Binance Futures' if vi else 'Type /api to connect API 1 / API 2 Binance Futures'}{RESET}"
                )
        else:
            for idx, slot in enumerate(slots, start=1):
                if not slot_has_keys(slot):
                    ex_rows.append(
                        f"{GRAY}○  API {idx} · {'Chưa cài (/api thêm)' if vi else 'Not set (/api to add)'}{RESET}"
                    )
                    continue
                is_demo = normalize_venue(slot.get("venue")) == VENUE_DEMO
                v_short = "Demo" if is_demo else ("Thật" if vi else "Live")
                note = str(slot.get("note") or "").strip()
                tag = f"API {idx} · {v_short}" + (f" ({note})" if note else "")
                snap = self._slot_snaps.get(idx)
                if snap is None:
                    sync_lbl = ("đang đồng bộ…" if vi else "syncing…") if self._syncing_slots else _mask_key(str(slot.get("api_key") or ""))
                    ex_rows.append(f"{YELLOW}…{RESET}  {BOLD}{WHITE}{tag}{RESET}")
                    ex_rows.append(f"   {DIM}{sync_lbl}{RESET}")
                elif snap.get("state") == "ok":
                    cap = f"/{lim.max_positions}" if lim.max_positions > 0 else ""
                    pos_n = int(snap.get("open_count") or 0)
                    ex_rows.append(
                        f"{GREEN}●{RESET}  {BOLD}{WHITE}{tag}{RESET} {GRAY}· {pos_n}{cap} {'vị thế' if vi else 'pos'}{RESET}"
                    )
                    w_val = snap.get("wallet")
                    a_val = snap.get("available")
                    if w_val is not None and a_val is not None:
                        if vi:
                            ex_rows.append(
                                f"   Ví {WHITE}{float(w_val):,.2f}{RESET} · Khả dụng {GREEN}{float(a_val):,.2f}U{RESET}"
                            )
                        else:
                            ex_rows.append(
                                f"   Wallet {WHITE}{float(w_val):,.2f}{RESET} · Avail {GREEN}{float(a_val):,.2f}U{RESET}"
                            )
                else:
                    ex_rows.append(f"{RED}×{RESET}  {BOLD}{tag}{RESET}")
                    ex_rows.append(f"   {RED}{snap.get('detail') or 'Error'}{RESET}")

        # ── 2. Signal Sources (4 clear states: Off / Waiting / Connected / Error) ──
        src_rows: list[str] = []
        bg = self._bg_state()
        stream_url_s = str(src.get("stream_url") or "").strip()
        if has_stream:
            st = self.stream
            s_conn = bool(bg.get("stream_connected")) if bg is not None else bool(st and st.connected)
            s_kind = str(bg.get("stream_status_kind") or "") if bg is not None else str(st.status_kind if st else "")
            s_err = str(bg.get("stream_last_error") or "") if bg is not None else str(st.last_error if st else "")
            s_tr = (
                str(bg.get("stream_transport") or "")
                if bg is not None
                else str(st.transport if st else "")
            ) or ("WS" if stream_url_s.lower().startswith(("ws://", "wss://")) else "SSE")
            if s_conn:
                line = f"{GREEN}●{RESET}  Signal API: {GREEN}{'Đã kết nối' if vi else 'Connected'} ({s_tr}){RESET}"
            elif s_kind == "auth_error":
                err = s_err or "401"
                line = f"{RED}×{RESET}  Signal API: {RED}{'Sai khóa' if vi else 'Auth error'} ({err}){RESET}"
            elif s_kind == "error":
                err_tail = f" {DIM}({s_err}){RESET}" if s_err else ""
                line = f"{RED}×{RESET}  Signal API: {RED}{'Mất kết nối' if vi else 'Disconnected'}{RESET}{err_tail}"
            else:
                line = f"{YELLOW}…{RESET}  Signal API: {YELLOW}{'Đang kết nối…' if vi else 'Connecting…'}{RESET}"
            if not compact_sidebar:
                line += f" {DIM}{stream_url_s}{RESET}"
            src_rows.append(line)
        else:
            src_rows.append(f"{GRAY}○  Signal API: {'Chưa cài' if vi else 'Not set'}{RESET}")

        if has_webhook:
            wh = self.webhook
            port = (
                int(bg.get("webhook_port") or src.get("webhook_port") or 8788)
                if bg is not None
                else (wh.port if wh else int(src.get("webhook_port") or 8788))
            )
            host = wh.host if wh else str(src.get("webhook_host") or "127.0.0.1")
            wh_running = bool(bg.get("webhook_running")) if bg is not None else bool(wh and wh.running)
            wh_rc = int(bg.get("webhook_received_count") or 0) if bg is not None else int(wh.received_count if wh else 0)
            wh_at = str(bg.get("webhook_last_received_at") or "") if bg is not None else str(wh.last_received_at if wh else "")
            wh_bad = bool(bg.get("webhook_last_auth_error")) if bg is not None else bool(wh and wh.last_auth_error)
            wh_has_sec = bool(str(src.get("webhook_secret") or "").strip())
            if not wh_running:
                err_lbl = f"{'Lỗi mở cổng' if vi else 'Bind error'} :{port}"
                src_rows.append(f"{RED}×{RESET}  Webhook   : {RED}{err_lbl}{RESET}")
            elif wh_rc > 0:
                at_s = f" ({wh_at})" if wh_at else ""
                unit = "gói" if vi else "pkt"
                line = f"{GREEN}●{RESET}  Webhook   : {GREEN}:{port} · {wh_rc} {unit}{at_s}{RESET}"
                if not compact_sidebar:
                    sec_s = "HMAC" if wh_has_sec else ("nội bộ" if vi else "local")
                    line += f" {DIM}({host} · {sec_s}){RESET}"
                src_rows.append(line)
            elif wh_bad:
                src_rows.append(
                    f"{RED}×{RESET}  Webhook   : {RED}{'Sai Secret' if vi else 'Bad secret'} (:{port}){RESET}"
                )
            else:
                wait_lbl = f"Chờ POST :{port} (0 gói)" if vi else f"Waiting :{port} (0 pkt)"
                line = f"{YELLOW}◐{RESET}  Webhook   : {YELLOW}{wait_lbl}{RESET}"
                if not compact_sidebar:
                    sec_s = "có HMAC · chờ tín hiệu" if (vi and wh_has_sec) else (
                        "HMAC on · awaiting POST" if wh_has_sec else (
                            "cổng cục bộ · chưa gắn nguồn" if vi else "local port · no source yet"
                        )
                    )
                    line += f" {DIM}({host} · {sec_s}){RESET}"
                    src_rows.append(line)
                else:
                    src_rows.append(line)
                    if wh_has_sec:
                        sub = f"{host} · có HMAC · chờ tín hiệu" if vi else f"{host} · HMAC on · awaiting POST"
                    else:
                        sub = "Cổng cục bộ · chưa gắn nguồn" if vi else "Local port · no source yet"
                    src_rows.append(f"   {DIM}{sub}{RESET}")
        elif not has_stream:
            src_rows.append(f"{GRAY}○  Webhook   : {'Đang tắt' if vi else 'Off'}{RESET}")

        if not has_stream and not has_webhook:
            src_rows.append(
                f"   {DIM}{'Gõ /source nối Signal API hoặc Webhook' if vi else 'Type /source for Signal API / Webhook'}{RESET}"
            )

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
            pos_cap = f"{lim.max_positions} vị thế/API" if lim.max_positions > 0 else "Không giới hạn"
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
            pos_cap = f"{lim.max_positions} pos/API" if lim.max_positions > 0 else "Unlimited"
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
        probe_live: bool = False,
        width: int | None = None,
        height: int | None = None,
    ) -> str:
        if probe_live and self._any_slot_configured():
            self._slot_snaps = probe_all_slots_parallel(self.cfg, data_dir=self.data_dir, timeout=5.0)
        vi = self.is_vi
        _cols, rows = term_size()
        w = width if width is not None else term_width()
        h = height if height is not None else rows

        bg = self._bg_state(refresh=True)
        bg_pid = int(bg.get("pid") or 0) if bg is not None else 0
        is_armed = bool(bg.get("armed")) if bg is not None else self.engine.armed

        subtitle = "Trình thực thi Futures cục bộ" if vi else "Local CEX Futures Execution Client"
        head_left = f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}v{__version__}{RESET}  {DIM}·  {subtitle}{RESET}"
        bg_tag = (f"{BRIGHT_CYAN}{'Chạy nền' if vi else 'BG'} #{bg_pid}{RESET} · " if bg_pid > 0 else "")
        if is_armed:
            arm_badge = f"{BOLD}[ {bg_tag}{GREEN}● {'Đang bật đặt lệnh' if vi else 'ARMED'}{RESET}{BOLD} ]{RESET}"
        else:
            arm_badge = f"{BOLD}[ {bg_tag}{YELLOW}○ {'Đang tắt đặt lệnh' if vi else 'DISARMED'}{RESET}{BOLD} ]{RESET}"
        head_lines = render_box_lines(
            [split_left_right(head_left, arm_badge, w - 4)],
            width=w,
            border_color=CYAN if (is_armed or bg_pid > 0) else GRAY,
        )

        footer_rows: list[str] = []
        if self._notice:
            nk, nt = self._notice
            nc = GREEN if nk == "ok" else (RED if nk == "err" else YELLOW)
            mark = "✓" if nk == "ok" else ("×" if nk == "err" else "!")
            footer_rows.append(f"  {nc}{mark} {nt}{RESET}")
        quit_lbl_vi = "đóng bảng (vẫn chạy nền)" if bg_pid > 0 else "thoát"
        quit_lbl_en = "detach (keep BG)" if bg_pid > 0 else "exit"
        hint_line = (
            f"  {DIM}Gõ {RESET}{BRIGHT_CYAN}/{RESET}{DIM} bảng lệnh · {RESET}{CYAN}/bg{RESET}{DIM} chạy nền · {RESET}{CYAN}/status{RESET}{DIM} làm mới · {RESET}{CYAN}/logs{RESET}{DIM} nhật ký · {RESET}{CYAN}/quit{RESET}{DIM} {quit_lbl_vi}{RESET}"
            if vi
            else f"  {DIM}Type {RESET}{BRIGHT_CYAN}/{RESET}{DIM} menu · {RESET}{CYAN}/bg{RESET}{DIM} background · {RESET}{CYAN}/status{RESET}{DIM} refresh · {RESET}{CYAN}/logs{RESET}{DIM} logs · {RESET}{CYAN}/quit{RESET}{DIM} {quit_lbl_en}{RESET}"
        )
        footer_rows.append(hint_line)
        reserved_bottom = len(footer_rows) + 2

        if w >= WIDE_MIN_WIDTH:
            right_w = min(48, max(42, int(w * 0.41)))
            left_w = w - right_w - 1

            ov_rows = self._build_overview_rows(compact_sidebar=True)
            avail_inner = max(len(ov_rows), min(max(13, h - 3 - 2 - reserved_bottom), 22))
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
            self._activity_geo = (5, avail_inner, left_w - 4)
            # Right card content starts at col: left_w + 1 (gap) + 2 ("│ ") + 1 (1-based) = left_w + 4
            self._overview_geo = (5, avail_inner, left_w + 4, right_w - 4)
        else:
            ov_rows = self._build_overview_rows(compact_sidebar=False)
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
            act_start_row = len(head_lines) + len(ov_box) + 2
            self._activity_geo = (act_start_row, act_inner, w - 4)
            self._overview_geo = (len(head_lines) + 2, len(ov_rows), 3, w - 4)

        return "\n".join([*head_lines, *body_lines, *footer_rows])

    def paint_dashboard(self, *, refresh_bg: bool = False, clear: bool = True) -> None:
        """Render dashboard immediately with ZERO blank-screen wait; optionally sync balances in background."""
        frame = self.render_dashboard_text(probe_live=False)
        with self._print_lock:
            if clear:
                clear_screen()
            sys.stdout.write(frame + "\n")
            sys.stdout.flush()
            self._notice = None
        if refresh_bg:
            self.refresh_slots_async()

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
                hint="↑ / ↓ hoặc bấm 1 / 2 + Enter · Esc quay lại",
                default_index=0 if self.is_vi else 1,
                allow_escape=True,
            )
            if idx < 0:
                self.paint_dashboard(clear=True)
                return
            choice = "vi" if idx == 0 else "en"
        self.cfg["lang"] = choice
        save_config(self.cfg, self.config_path)
        self._set_notice("ok", "Đã chuyển ngôn ngữ sang Tiếng Việt." if choice == "vi" else "Interface language switched to English.")
        self.paint_dashboard(clear=True)

    def _slot_menu_desc(self, slot_num: int, slot: dict[str, Any]) -> str:
        vi = self.is_vi
        if not slot_has_keys(slot):
            return "Chưa cài đặt" if vi else "Not configured"
        v_name = venue_label(slot.get("venue"))
        note = str(slot.get("note") or "").strip()
        snap = self._slot_snaps.get(slot_num)
        extra = ""
        if snap and snap.get("state") == "ok" and snap.get("wallet") is not None:
            extra = f" · {float(snap['wallet']):,.0f} USDT"
        return f"{v_name}" + (f" ({note})" if note else "") + extra

    def cmd_api(self) -> None:
        vi = self.is_vi
        slots = normalize_exchange_slots(self.cfg)
        has_any = any(slot_has_keys(s) for s in slots)

        menu_opts: list[tuple[str, str]] = [
            ("API 1 (Chính)" if vi else "API 1 (Primary)", self._slot_menu_desc(1, slots[0])),
            ("API 2 (Tràn lệnh khi API 1 đầy)" if vi else "API 2 (Overflow when API 1 is full)", self._slot_menu_desc(2, slots[1])),
        ]
        if has_any:
            menu_opts.append(("Xóa khóa API 1 / API 2" if vi else "Remove API 1 / API 2 key", ""))
        menu_opts.append(("Quay lại màn hình chính" if vi else "Back to dashboard", "Esc"))

        pick = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /api{RESET}",
            header_right=f"{GRAY}{'Hỗ trợ 2 khóa API song song' if vi else 'Dual API Slot Support'}{RESET}",
            prompt_title="Chọn khe khóa API Binance Futures" if vi else "Select Binance Futures API Slot",
            options=menu_opts,
            hint="↑ / ↓ hoặc bấm số + Enter · Esc để quay lại màn hình chính" if vi else "Arrows or number + Enter · Esc to return",
            default_index=0,
            allow_escape=True,
        )
        if pick < 0 or pick == len(menu_opts) - 1:
            self.paint_dashboard(clear=True)
            return

        if has_any and pick == 2:
            rm_pick = pick_option(
                header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /api{RESET}",
                header_right=f"{GRAY}{'Xóa khóa API' if vi else 'Remove API Key'}{RESET}",
                prompt_title="Chọn khe API muốn xóa" if vi else "Select API slot to clear",
                options=[
                    ("Xóa API 1" if vi else "Clear API 1", self._slot_menu_desc(1, slots[0])),
                    ("Xóa API 2" if vi else "Clear API 2", self._slot_menu_desc(2, slots[1])),
                    ("Quay lại" if vi else "Cancel", "Esc"),
                ],
                hint="↑ / ↓ + Enter · Esc để hủy" if vi else "Arrows + Enter · Esc to cancel",
                allow_escape=True,
            )
            if rm_pick in (0, 1):
                sn = rm_pick + 1
                clear_exchange_slot(self.cfg, sn)
                save_config(self.cfg, self.config_path)
                self._slot_snaps.pop(sn, None)
                self.engine.reload_exchange()
                self._notify_daemon_reload()
                self._set_notice("ok", f"{'Đã xóa khóa' if vi else 'Cleared'} API {sn}.")
            self.paint_dashboard(clear=True)
            return

        slot_num = pick + 1
        cur_slot = slots[slot_num - 1]
        cur_venue = str(cur_slot.get("venue") or VENUE_DEMO)
        v_idx = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /api · API {slot_num}{RESET}",
            header_right=f"{GRAY}{'Chọn môi trường sàn' if vi else 'Select Venue'}{RESET}",
            prompt_title=f"{'Chọn môi trường cho' if vi else 'Select environment for'} API {slot_num}",
            options=[
                ("Binance Futures Demo", "Tài khoản thử nghiệm — demo-fapi.binance.com" if vi else "Paper funds — demo-fapi.binance.com"),
                ("Binance Futures Live", "Tài khoản tiền thật — fapi.binance.com" if vi else "Real funds — fapi.binance.com"),
                ("Quay lại màn hình chính" if vi else "Back to dashboard", "Esc"),
            ],
            hint="↑ / ↓ hoặc 1–3 + Enter · Esc quay lại" if vi else "Arrows or 1–3 + Enter · Esc back",
            default_index=0 if cur_venue == VENUE_DEMO else 1,
            allow_escape=True,
        )
        if v_idx < 0 or v_idx == 2:
            self.paint_dashboard(clear=True)
            return
        venue = VENUE_DEMO if v_idx == 0 else VENUE_LIVE

        clear_screen()
        w = min(76, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}API {slot_num} · {venue_label(venue)}{RESET}",
                    f"{DIM}{'Khóa API chỉ lưu cục bộ trên máy bạn. Nhấn Esc bất kỳ lúc nào để quay lại.' if vi else 'Keys stay strictly on this machine. Press Esc anytime to return.'}{RESET}",
                ],
                title=f"{'Nhập khóa' if vi else 'Enter Credentials'} API {slot_num}",
                width=w,
                border_color=CYAN,
            )
        )
        print()

        note = read_prompt(
            "Ghi chú tài khoản (tùy chọn)" if vi else "Account label (optional)",
            default=str(cur_slot.get("note") or ""),
        )
        if note is None:
            self._set_notice("warn", "Đã quay lại màn hình chính." if vi else "Returned to dashboard.")
            self.paint_dashboard(clear=True)
            return

        api_key = read_prompt("API Key (dán Ctrl+V)" if vi else "API Key (Ctrl+V)")
        if api_key is None or not api_key.strip():
            self._set_notice("warn", "Đã hủy cài đặt API." if vi else "API setup canceled.")
            self.paint_dashboard(clear=True)
            return
        api_key = api_key.strip()

        # Prevent duplicate API key across API 1 & API 2
        other_slot = slots[1 if slot_num == 1 else 0]
        if slot_has_keys(other_slot) and str(other_slot.get("api_key") or "").strip() == api_key:
            self._set_notice(
                "err",
                f"{'Khóa API này đã gắn ở' if vi else 'This API key is already used in'} API {2 if slot_num == 1 else 1} — {'hãy dùng khóa tài khoản phụ khác.' if vi else 'use a distinct account key.'}",
            )
            self.paint_dashboard(clear=True)
            return

        api_secret = read_secret(
            "  API Secret (dán Ctrl+V · hiện ••• · Esc hủy): "
            if vi
            else "  API Secret (Ctrl+V · masked ••• · Esc cancel): "
        )
        if api_secret is None or not api_secret.strip():
            self._set_notice("warn", "Đã hủy cài đặt API." if vi else "API setup canceled.")
            self.paint_dashboard(clear=True)
            return
        api_secret = api_secret.strip()

        print(f"\n  {CYAN}{'… Đang xác thực khóa & tải số dư trực tiếp từ Binance…' if vi else '… Verifying key & loading balance directly from Binance…'}{RESET}")
        ok, detail, snap = verify_key_against_venues(api_key, api_secret, venue)
        if not ok:
            self._set_notice("err", f"API {slot_num} · {'Xác thực thất bại' if vi else 'Verification failed'}: {detail}")
            self.paint_dashboard(clear=True)
            return

        set_exchange_slot(
            self.cfg,
            slot_num,
            venue=venue,
            api_key=api_key,
            api_secret=api_secret,
            note=note[:60],
        )
        save_config(self.cfg, self.config_path)
        if snap is not None:
            self._slot_snaps[slot_num] = snap
        self.engine.reload_exchange()
        self._notify_daemon_reload()
        self._set_notice("ok", f"API {slot_num} · {'Đã lưu & kết nối thành công' if vi else 'Saved & verified'} ({detail}).")
        # Instant zero-blank-screen transition using the snapshot just returned by verify_key_against_venues!
        self.paint_dashboard(refresh_bg=False, clear=True)

    def cmd_source(self) -> None:
        vi = self.is_vi
        src = dict(self.cfg.get("source") or {})
        has_stream = bool(src.get("stream_enabled") and str(src.get("stream_url") or "").strip())
        has_wh = bool(src.get("webhook_enabled"))
        exit_on = bool(src.get("close_on_exit_signal"))

        stream_desc = (
            self._stream_status_summary()
            if has_stream
            else ("Chưa cài · máy cá nhân (URL + Key)" if vi else "Not set · desktop (URL + API Key)")
        )
        wh_desc = (
            self._webhook_status_summary()
            if has_wh
            else ("Đang tắt · TradingView / VPS" if vi else "Off · TradingView / VPS / local")
        )

        opts: list[tuple[str, str]] = [
            ("Signal API (SSE / WS)", stream_desc),
            ("Webhook cục bộ (POST)" if vi else "Local Webhook (POST)", wh_desc),
            (
                "Đóng vị thế theo tín hiệu thoát" if vi else "Auto-close on exit signal",
                ("Đang bật — bấm để tắt" if exit_on else "Đang tắt — bấm để bật")
                if vi
                else ("Currently ON — toggle off" if exit_on else "Currently OFF — toggle on"),
            ),
        ]
        has_any_src = has_stream or has_wh
        if has_any_src:
            opts.append(
                (
                    "Tắt nguồn nhận tín hiệu" if vi else "Disable signal source",
                    "Tắt Signal API hoặc Webhook" if vi else "Turn off Signal API or Webhook",
                )
            )
        opts.append(("Quay lại màn hình chính" if vi else "Back to dashboard", "Esc"))

        idx = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /source{RESET}",
            header_right=f"{GRAY}{'Nguồn tín hiệu JSON' if vi else 'JSON Signal Sources'}{RESET}",
            prompt_title="Quản lý nguồn nhận tín hiệu" if vi else "Manage JSON Signal Sources",
            options=opts,
            hint=f"↑ / ↓ hoặc bấm 1–{len(opts)} + Enter · Esc quay lại"
            if vi
            else f"Arrows or 1–{len(opts)} + Enter · Esc back",
            default_index=0,
            allow_escape=True,
        )
        if idx < 0 or idx == len(opts) - 1:
            self.paint_dashboard(clear=True)
            return

        if idx == 2:
            src["close_on_exit_signal"] = not exit_on
            self.cfg["source"] = src
            save_config(self.cfg, self.config_path)
            self._notify_daemon_reload()
            state_txt = (
                ("Đã BẬT tự đóng theo tín hiệu thoát." if not exit_on else "Đã TẮT tự đóng theo tín hiệu thoát.")
                if vi
                else ("Auto-close on exit signal enabled." if not exit_on else "Auto-close on exit signal disabled.")
            )
            self._set_notice("ok", state_txt)
            self.paint_dashboard(clear=True)
            return

        if has_any_src and idx == 3:
            off_opts: list[tuple[str, str]] = []
            off_keys: list[str] = []
            if has_stream:
                off_opts.append(("Tắt Signal API" if vi else "Disable Signal API", self._stream_status_summary()))
                off_keys.append("stream")
            if has_wh:
                off_opts.append(("Tắt Webhook cục bộ" if vi else "Disable Local Webhook", self._webhook_status_summary()))
                off_keys.append("webhook")
            if has_stream and has_wh:
                off_opts.append(("Tắt cả hai nguồn" if vi else "Disable both sources", ""))
                off_keys.append("all")
            off_opts.append(("Quay lại" if vi else "Cancel", "Esc"))

            off_pick = pick_option(
                header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /source{RESET}",
                header_right=f"{GRAY}{'Tắt nguồn nhận' if vi else 'Disable Source'}{RESET}",
                prompt_title="Chọn nguồn tín hiệu muốn tắt" if vi else "Select signal source to disable",
                options=off_opts,
                hint="↑ / ↓ + Enter · Esc hủy" if vi else "Arrows + Enter · Esc cancel",
                allow_escape=True,
            )
            if 0 <= off_pick < len(off_keys):
                choice = off_keys[off_pick]
                if choice in ("stream", "all"):
                    src["stream_enabled"] = False
                if choice in ("webhook", "all"):
                    src["webhook_enabled"] = False
                self.cfg["source"] = src
                save_config(self.cfg, self.config_path)
                self.start_listeners()
                if choice == "stream":
                    self._set_notice("ok", "Đã tắt kết nối Signal API." if vi else "Signal API disabled.")
                elif choice == "webhook":
                    self._set_notice("ok", "Đã tắt máy chủ Webhook cục bộ." if vi else "Local Webhook disabled.")
                else:
                    self._set_notice("ok", "Đã tắt toàn bộ nguồn nhận tín hiệu." if vi else "All signal sources disabled.")
            self.paint_dashboard(clear=True)
            return

        use_stream = idx == 0
        use_wh = idx == 1
        clear_screen()
        w = min(76, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}{('Kết nối Signal API (SSE / WebSocket)' if use_stream else 'Cài đặt Webhook cục bộ (HTTP POST)') if vi else ('Connect Signal API (SSE / WebSocket)' if use_stream else 'Configure Local HTTP Webhook')}{RESET}",
                    f"{DIM}{'Nhấn Enter giữ giá trị [ ] · Nhấn Esc bất kỳ lúc nào để quay lại.' if vi else 'Press Enter to keep [ ] · Press Esc anytime to return.'}{RESET}",
                ],
                title="Nguồn tín hiệu (/source)" if vi else "Signal Source (/source)",
                width=w,
                border_color=CYAN,
            )
        )
        print()

        if use_stream:
            s_url = read_prompt(
                "URL Signal API (https://... SSE hoặc wss://... WS)" if vi else "Signal API URL (https://... SSE or wss://... WS)",
                default=str(src.get("stream_url") or ""),
            )
            if s_url is None:
                self.paint_dashboard(clear=True)
                return
            s_url = s_url.strip()
            if not s_url:
                self._set_notice("warn", "Chưa nhập URL Signal API." if vi else "Signal API URL cannot be empty.")
                self.paint_dashboard(clear=True)
                return
            masked_tok = _mask_key(str(src.get("stream_api_key") or ""), empty_label="chưa cài" if vi else "not set")
            new_tok = read_secret(
                f"  Signal API Key (Enter giữ [{masked_tok}] · Esc hủy): "
                if vi
                else f"  Signal API Key (Enter keep [{masked_tok}] · Esc cancel): "
            )
            if new_tok is None:
                self.paint_dashboard(clear=True)
                return
            src["stream_enabled"] = True
            src["stream_url"] = s_url
            if new_tok:
                src["stream_api_key"] = new_tok

        if use_wh:
            wh_host = read_prompt(
                "Địa chỉ bind (127.0.0.1 nội bộ / 0.0.0.0 mở cổng)" if vi else "Bind host (127.0.0.1 local / 0.0.0.0 public)",
                default=str(src.get("webhook_host") or "127.0.0.1"),
            )
            if wh_host is None:
                self.paint_dashboard(clear=True)
                return
            wh_port = read_prompt(
                "Cổng lắng nghe (port)" if vi else "Bind port",
                default=str(src.get("webhook_port") or 8788),
            )
            if wh_port is None:
                self.paint_dashboard(clear=True)
                return
            masked_wh = _mask_key(str(src.get("webhook_secret") or ""), empty_label="không khóa" if vi else "none")
            wh_sec = read_secret(
                f"  Secret HMAC/Bearer (Enter giữ [{masked_wh}], '-' bỏ khóa · Esc hủy): "
                if vi
                else f"  Webhook HMAC/Bearer Secret (Enter keep [{masked_wh}], '-' clear · Esc cancel): "
            )
            if wh_sec is None:
                self.paint_dashboard(clear=True)
                return
            src["webhook_enabled"] = True
            src["webhook_host"] = wh_host.strip() or "127.0.0.1"
            try:
                src["webhook_port"] = int(wh_port)
            except ValueError:
                src["webhook_port"] = 8788
            if wh_sec == "-":
                src["webhook_secret"] = ""
            elif wh_sec:
                src["webhook_secret"] = wh_sec

        self.cfg["source"] = src
        save_config(self.cfg, self.config_path)
        self.start_listeners()
        self._set_notice(
            "ok",
            ("Đã lưu Signal API — đang kết nối…" if use_stream else "Đã mở máy chủ Webhook — đang chờ tín hiệu POST.")
            if vi
            else ("Signal API saved — connecting…" if use_stream else "Local Webhook started — waiting for POST signals."),
        )
        self.paint_dashboard(clear=True)

    def cmd_position(self) -> None:
        vi = self.is_vi
        sz = SizingConfig.from_dict(self.cfg.get("sizing"))
        lim = Limits.from_dict(self.cfg.get("limits"))
        clear_screen()
        w = min(76, term_width())
        print()
        print(
            render_box(
                [
                    f"{BOLD}{WHITE}{'Cấu hình Khối lượng & Quản trị rủi ro' if vi else 'Position Sizing & Risk Guards'}{RESET}",
                    f"{DIM}{'Nhấn Enter giữ giá trị [ ] · Nhấn Esc bất kỳ lúc nào để quay lại.' if vi else 'Press Enter to keep [ ] · Press Esc anytime to return.'}{RESET}",
                ],
                title="Vị thế (/position)" if vi else "Position (/position)",
                width=w,
                border_color=CYAN,
            )
        )
        print()

        cap_choice = read_prompt(
            "Nguồn vốn: 1) % Số dư khả dụng  2) Vốn cố định USDT"
            if vi
            else "Capital base: 1) Live Available %  2) Fixed USDT",
            default="1" if sz.capital_source == CAPITAL_AVAILABLE else "2",
        )
        if cap_choice is None:
            self.paint_dashboard(clear=True)
            return
        if cap_choice == "2":
            sz.capital_source = CAPITAL_FIXED
            v = read_prompt("Vốn cố định (USDT)" if vi else "Fixed capital (USDT)", default=f"{sz.equity:g}")
            if v is None:
                self.paint_dashboard(clear=True)
                return
            sz.equity = max(1.0, float(v))
        else:
            sz.capital_source = CAPITAL_AVAILABLE
            v = read_prompt("% Số dư khả dụng phân bổ (1-100)" if vi else "Percent of available USDT (1-100)", default=f"{sz.avail_pct:g}")
            if v is None:
                self.paint_dashboard(clear=True)
                return
            sz.avail_pct = max(1.0, min(100.0, float(v)))

        m_choice = read_prompt(
            "Rủi ro chạm SL: 1) % vốn  2) Số USDT cố định"
            if vi
            else "SL Risk mode: 1) % of capital  2) Fixed USDT",
            default="1" if sz.method == RISK_PCT else "2",
        )
        if m_choice is None:
            self.paint_dashboard(clear=True)
            return
        if m_choice == "2":
            sz.method = RISK_USD
            v = read_prompt("Mức lỗ tại SL (USDT)" if vi else "Loss at SL (USDT)", default=f"{sz.risk_usd:g}")
            if v is None:
                self.paint_dashboard(clear=True)
                return
            sz.risk_usd = max(0.1, float(v))
        else:
            sz.method = RISK_PCT
            v = read_prompt("Mức lỗ tại SL (%)" if vi else "Loss at SL (%)", default=f"{sz.risk_pct:g}")
            if v is None:
                self.paint_dashboard(clear=True)
                return
            sz.risk_pct = max(0.05, float(v))

        lev_choice = read_prompt(
            "Đòn bẩy: 1) Tối đa theo mã trên sàn  2) Cố định tùy chỉnh"
            if vi
            else "Leverage: 1) Exchange max per symbol  2) Custom fixed",
            default="1" if sz.leverage_mode == "max" else "2",
        )
        if lev_choice is None:
            self.paint_dashboard(clear=True)
            return
        if lev_choice == "2":
            sz.leverage_mode = "custom"
            v = read_prompt("Đòn bẩy cố định (1-125)" if vi else "Custom leverage (1-125)", default=f"{sz.leverage:g}")
            if v is None:
                self.paint_dashboard(clear=True)
                return
            sz.leverage = max(1.0, min(125.0, float(v)))
        else:
            sz.leverage_mode = "max"

        v_slip = read_prompt(
            "Giới hạn trượt giá vào lệnh % qua LIMIT IOC (0 = tắt)"
            if vi
            else "Max entry slippage % via LIMIT IOC (0 = off)",
            default=f"{sz.max_slippage_pct:g}",
        )
        if v_slip is None:
            self.paint_dashboard(clear=True)
            return
        sz.max_slippage_pct = max(0.0, min(20.0, float(v_slip)))

        v_maxp = read_prompt(
            "Số vị thế mở tối đa trên mỗi API (0 = không giới hạn)"
            if vi
            else "Max open positions per API slot (0 = unlimited)",
            default=str(lim.max_positions),
        )
        if v_maxp is None:
            self.paint_dashboard(clear=True)
            return
        lim.max_positions = max(0, int(v_maxp))

        v_loss = read_prompt(
            "Tự dừng khi lỗ phiên chạm USDT (0 = tắt)" if vi else "Session loss stop USDT (0 = off)",
            default=f"{lim.session_loss_usd:g}",
        )
        if v_loss is None:
            self.paint_dashboard(clear=True)
            return
        lim.session_loss_usd = max(0.0, float(v_loss))

        v_prof = read_prompt(
            "Tự dừng khi lời phiên chạm USDT (0 = tắt)" if vi else "Session profit stop USDT (0 = off)",
            default=f"{lim.session_profit_usd:g}",
        )
        if v_prof is None:
            self.paint_dashboard(clear=True)
            return
        lim.session_profit_usd = max(0.0, float(v_prof))

        self.cfg["sizing"] = sz.to_dict()
        self.cfg["limits"] = lim.to_dict()
        save_config(self.cfg, self.config_path)
        self._notify_daemon_reload()
        self._set_notice("ok", "Đã lưu cấu hình khối lượng & quản trị rủi ro." if vi else "Position sizing & protection saved.")
        self.paint_dashboard(clear=True)

    def cmd_arm(self) -> None:
        vi = self.is_vi
        if not self._any_slot_configured():
            self._set_notice("err", "Hãy gắn ít nhất 1 khóa API bằng /api trước khi bật đặt lệnh." if vi else "Configure at least one API key with /api before arming.")
            self.paint_dashboard(clear=True)
            return
        snaps = probe_all_slots_parallel(self.cfg, data_dir=self.data_dir, timeout=5.0)
        self._slot_snaps = snaps
        ok_slots = [n for n, s in snaps.items() if s.get("state") == "ok"]
        if not ok_slots:
            first_err = next((s.get("detail") for s in snaps.values() if s.get("detail")), "Rejected")
            self._set_notice("err", f"{'Kiểm tra API sàn thất bại' if vi else 'Exchange API check failed'}: {first_err}")
            self.paint_dashboard(clear=True)
            return
        self.engine.arm()
        self._notify_daemon_reload()
        label = " + ".join(f"API {n}" for n in sorted(ok_slots))
        self._set_notice("ok", f"{'Đã BẬT đặt lệnh tự động' if vi else 'Order execution ARMED'} ({label}).")
        self.paint_dashboard(clear=True)

    def cmd_bg(self, arg: str = "") -> str:
        """Manage background daemon mode & OS autostart. Returns 'exit' when detaching terminal."""
        vi = self.is_vi
        sub = arg.strip().lower()
        bg = get_daemon_state(self.data_dir)
        self._bg_cache = bg

        if sub in ("on", "start"):
            self.stop_listeners()
            ok, pid, _tag = start_background_daemon(self.config_path)
            if ok:
                self._exit_banner = self._format_bg_detach_banner(pid)
                return "exit"
            self.start_listeners()
            self._set_notice("err", "Không mở được tiến trình chạy nền." if vi else "Failed to launch background daemon.")
            self.paint_dashboard(clear=True)
            return ""

        if sub in ("off", "stop"):
            was, pid = stop_background_daemon(self.data_dir)
            self._bg_cache = None
            if was:
                self.start_listeners()
                self._set_notice("ok", f"{'Đã tắt chạy nền' if vi else 'Stopped background daemon'} (#{pid}) — {'chuyển về cửa sổ này.' if vi else 'running in this window.'}")
            else:
                self._set_notice("warn", "LuxBot hiện không chạy nền." if vi else "Background daemon is not running.")
            self.paint_dashboard(clear=True)
            return ""

        auto_on = is_autostart_enabled()
        auto_desc = (
            ("Đang BẬT — bấm để tắt" if auto_on else "Đang TẮT — bấm để tự chạy nền khi mở máy")
            if vi
            else ("Currently ON — click to disable" if auto_on else "Currently OFF — click to auto-start on login")
        )

        if bg is None:
            opts = [
                (
                    "Bật chạy nền & đóng cửa sổ này" if vi else "Start background mode & close this window",
                    "Tắt PowerShell / Terminal thì LuxBot vẫn chạy ngầm 24/7" if vi else "Safe to close terminal; LuxBot continues running 24/7",
                ),
                (
                    "Bật chạy nền (vẫn giữ bảng theo dõi này mở)" if vi else "Start background mode (keep dashboard open)",
                    "Chuyển sang tiến trình ngầm và xem trực tiếp nhật ký tại đây" if vi else "Spawn daemon and monitor live activity here",
                ),
                (
                    "Tự khởi động chạy nền khi mở máy" if vi else "Auto-start in background on OS login",
                    auto_desc,
                ),
                ("Quay lại màn hình chính" if vi else "Back to dashboard", "Esc"),
            ]
            idx = pick_option(
                header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /bg{RESET}",
                header_right=f"{YELLOW}{'Chưa bật chạy nền' if vi else 'Foreground Mode'}{RESET}",
                prompt_title="Chế độ chạy ngầm nền (Background Daemon)" if vi else "Background Daemon Mode",
                options=opts,
                hint="↑ / ↓ hoặc 1–4 + Enter · Esc quay lại" if vi else "Arrows or 1–4 + Enter · Esc back",
                default_index=0,
                allow_escape=True,
            )
            if idx < 0 or idx == 3:
                self.paint_dashboard(clear=True)
                return ""
            if idx in (0, 1):
                self.stop_listeners()
                ok, pid, err_tag = start_background_daemon(self.config_path)
                if not ok:
                    self.start_listeners()
                    self._set_notice("err", f"{'Không khởi động được chạy nền' if vi else 'Background launch failed'} ({err_tag}).")
                    self.paint_dashboard(clear=True)
                    return ""
                self._bg_cache = get_daemon_state(self.data_dir)
                if idx == 0:
                    self._exit_banner = self._format_bg_detach_banner(pid)
                    return "exit"
                self._set_notice(
                    "ok",
                    f"{'Đã chuyển sang chạy nền' if vi else 'Switched to background mode'} (PID #{pid}). {'Tắt cửa sổ bất kỳ lúc nào LuxBot vẫn chạy!' if vi else 'Safe to close window anytime!'}",
                )
                self.paint_dashboard(clear=True)
                return ""
            if idx == 2:
                ok_a, info_a = set_autostart(not auto_on, self.config_path)
                if ok_a:
                    msg_a = (
                        ("Đã BẬT tự chạy nền khi đăng nhập máy." if not auto_on else "Đã TẮT tự chạy nền khi mở máy.")
                        if vi
                        else ("Enabled background auto-start on login." if not auto_on else "Disabled background auto-start on login.")
                    )
                    self._set_notice("ok", msg_a)
                else:
                    self._set_notice("err", f"Autostart error: {info_a}")
                self.paint_dashboard(clear=True)
                return ""

        # Background daemon IS currently running
        pid_bg = int(bg.get("pid") or 0)
        up_bg = format_uptime(bg.get("started_at"), vi=vi)
        opts_on = [
            (
                "Đóng bảng điều khiển (giữ LuxBot chạy nền)" if vi else "Close dashboard (keep LuxBot running in background)",
                f"PID #{pid_bg} · {'đã chạy' if vi else 'uptime'} {up_bg}",
            ),
            (
                "Dừng hẳn LuxBot chạy nền & thoát" if vi else "Stop background LuxBot completely & exit",
                "Ngắt toàn bộ kết nối nhận tín hiệu và tắt tiến trình ngầm" if vi else "Disconnect all listeners and terminate daemon",
            ),
            (
                "Tắt chạy nền, chuyển về chạy trên cửa sổ này" if vi else "Switch back to foreground mode in this window",
                "Dừng tiến trình ngầm và gắn trực tiếp vào cửa sổ hiện tại" if vi else "Stop daemon and run listeners inside this terminal",
            ),
            (
                "Tự khởi động chạy nền khi mở máy" if vi else "Auto-start in background on OS login",
                auto_desc,
            ),
            ("Quay lại màn hình chính" if vi else "Back to dashboard", "Esc"),
        ]
        idx_on = pick_option(
            header_left=f"{BOLD}{BRIGHT_CYAN}◆ LuxBot{RESET} {GRAY}· /bg{RESET}",
            header_right=f"{GREEN}● {'Đang chạy nền' if vi else 'Background Active'} #{pid_bg} ({up_bg}){RESET}",
            prompt_title="Quản lý LuxBot đang chạy nền" if vi else "Manage Active Background Daemon",
            options=opts_on,
            hint="↑ / ↓ hoặc 1–5 + Enter · Esc quay lại" if vi else "Arrows or 1–5 + Enter · Esc back",
            default_index=0,
            allow_escape=True,
        )
        if idx_on < 0 or idx_on == 4:
            self.paint_dashboard(clear=True)
            return ""
        if idx_on == 0:
            self._exit_banner = self._format_bg_detach_banner(pid_bg)
            return "exit"
        if idx_on == 1:
            stop_background_daemon(self.data_dir)
            self._bg_cache = None
            self._exit_banner = [
                f"  {YELLOW}● {'Đã dừng hoàn toàn tiến trình LuxBot chạy nền' if vi else 'Stopped LuxBot background daemon'} (PID #{pid_bg}).{RESET}"
            ]
            return "exit"
        if idx_on == 2:
            stop_background_daemon(self.data_dir)
            self._bg_cache = None
            self.start_listeners()
            self._set_notice("ok", "Đã tắt chạy nền và chuyển về chạy tại cửa sổ này." if vi else "Switched back to foreground mode.")
            self.paint_dashboard(clear=True)
            return ""
        if idx_on == 3:
            ok_a, info_a = set_autostart(not auto_on, self.config_path)
            if ok_a:
                msg_a = (
                    ("Đã BẬT tự chạy nền khi đăng nhập máy." if not auto_on else "Đã TẮT tự chạy nền khi mở máy.")
                    if vi
                    else ("Enabled background auto-start on login." if not auto_on else "Disabled background auto-start on login.")
                )
                self._set_notice("ok", msg_a)
            else:
                self._set_notice("err", f"Autostart error: {info_a}")
            self.paint_dashboard(clear=True)
        return ""

    def _format_bg_detach_banner(self, pid: int) -> list[str]:
        vi = self.is_vi
        arm_on = bool(self.cfg.get("armed"))
        if vi:
            st_txt = f"{GREEN}● Đang bật đặt lệnh{RESET}" if arm_on else f"{YELLOW}○ Đang tắt đặt lệnh{RESET}"
            return [
                f"  {GREEN}✓ LuxBot đang chạy ngầm nền (PID #{pid}) · {st_txt}",
                f"  {DIM}• Bạn có thể đóng hẳn cửa sổ PowerShell / Terminal này.{RESET}",
                f"  {DIM}• Gõ {RESET}{CYAN}luxbot{RESET}{DIM} bất kỳ lúc nào để mở lại bảng theo dõi, {RESET}{CYAN}luxbot --status{RESET}{DIM} xem nhanh, hoặc {RESET}{CYAN}luxbot --stop{RESET}{DIM} để dừng hẳn.{RESET}",
            ]
        st_txt = f"{GREEN}● ARMED{RESET}" if arm_on else f"{YELLOW}○ DISARMED{RESET}"
        return [
            f"  {GREEN}✓ LuxBot is running in the background (PID #{pid}) · {st_txt}",
            f"  {DIM}• You may safely close this terminal window.{RESET}",
            f"  {DIM}• Run {RESET}{CYAN}luxbot{RESET}{DIM} anytime to re-open dashboard, {RESET}{CYAN}luxbot --status{RESET}{DIM} to inspect, or {RESET}{CYAN}luxbot --stop{RESET}{DIM} to stop.{RESET}",
        ]

    def _start_bg_follower(self) -> None:
        self._stop_follower.clear()

        def _loop() -> None:
            last_snap_key: tuple[Any, ...] | None = None
            while not self._stop_follower.wait(1.0):
                st = get_daemon_state(self.data_dir)
                self._bg_cache = st
                if st is None:
                    if last_snap_key is not None:
                        last_snap_key = None
                        self._repaint_overview_in_place()
                    continue
                if self.engine.reload_logs_from_disk(limit=80):
                    self._repaint_activity_in_place()
                snap_key = (
                    st.get("pid"),
                    st.get("armed"),
                    st.get("stream_connected"),
                    st.get("stream_status_kind"),
                    st.get("stream_last_error"),
                    st.get("webhook_running"),
                    st.get("webhook_received_count"),
                    st.get("webhook_last_auth_error"),
                )
                if snap_key != last_snap_key:
                    last_snap_key = snap_key
                    self.cfg["armed"] = bool(st.get("armed"))
                    self._repaint_overview_in_place()

        self._follower_thread = threading.Thread(target=_loop, name="luxbot-bg-follower", daemon=True)
        self._follower_thread.start()

    def _stop_bg_follower(self) -> None:
        self._stop_follower.set()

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
        was_bg = get_daemon_state(self.data_dir) is not None
        if was_bg:
            stop_background_daemon(self.data_dir)
            self._bg_cache = None
        print(f"  {DIM}{'Đang kiểm tra bản mới nhất trên GitHub…' if vi else 'Checking latest release on GitHub…'}{RESET}")
        ok, changed, msg = self_update(vi=vi)
        if was_bg:
            start_background_daemon(self.config_path)
            self._bg_cache = get_daemon_state(self.data_dir)
        if ok and changed:
            print(f"  {GREEN}✓ {msg}{RESET}")
            return True
        self._set_notice("ok" if ok else "err", msg)
        self.paint_dashboard(clear=True)
        return False

    def run_interactive(self) -> int:
        self._interactive = True
        respawn = False
        prompt_str = f"  {BRIGHT_CYAN}{BOLD}luxbot{RESET} {GRAY}❯{RESET} "
        with alt_screen():
            self.ensure_first_run_language()
            self.start_listeners()
            self._start_bg_follower()
            if self._bg_state() is not None:
                pid_init = int(self._bg_state()["pid"])  # type: ignore[index]
                self._set_notice(
                    "ok",
                    f"{'Đang kết nối tới LuxBot chạy nền' if self.is_vi else 'Attached to background LuxBot'} (PID #{pid_init}). {'Gõ /bg để quản lý chạy nền.' if self.is_vi else 'Type /bg to manage.'}",
                )
            self.paint_dashboard(refresh_bg=True, clear=True)
            while True:
                try:
                    self._in_prompt = True
                    line = read_line(
                        prompt_str,
                        slash_items=self._slash_items(),
                        render_box_fn=self._render_slash_palette,
                        on_palette_state=self._set_palette_state,
                        on_hide_redraw=lambda: self.paint_dashboard(refresh_bg=False, clear=True),
                    )
                except (KeyboardInterrupt, EOFError):
                    print()
                    break
                finally:
                    self._in_prompt = False

                if not line:
                    self.paint_dashboard(clear=True)
                    continue
                parts = line.split(None, 1)
                cmd = parts[0].lower()
                rest = parts[1] if len(parts) > 1 else ""

                if cmd in ("/quit", "/exit", "quit", "exit"):
                    cur_bg = get_daemon_state(self.data_dir)
                    if cur_bg is not None:
                        self._exit_banner = self._format_bg_detach_banner(int(cur_bg.get("pid") or 0))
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
                    self._notify_daemon_reload()
                    self._set_notice("warn", "Đã tạm dừng đặt lệnh (vẫn giữ lắng nghe tín hiệu)." if self.is_vi else "Order execution DISARMED.")
                    self.paint_dashboard(clear=True)
                elif cmd in ("/bg", "/background", "/daemon"):
                    if self.cmd_bg(rest) == "exit":
                        break
                elif cmd == "/test":
                    self.cmd_test(rest)
                elif cmd == "/status":
                    self.engine.reload_logs_from_disk(limit=80)
                    self.paint_dashboard(refresh_bg=True, clear=True)
                elif cmd == "/logs":
                    self.engine.reload_logs_from_disk(limit=80)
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
                    self.paint_dashboard(clear=True)

            self._stop_bg_follower()
            self.stop_listeners()

        if self._exit_banner:
            print()
            for ln in self._exit_banner:
                print(ln)
            print()
        if respawn:
            return subprocess.call(
                [sys.executable, "-m", "luxbot", "--config", str(self.config_path)]
            )
        return 0

    def _collect_daemon_snapshot(self, started_at: float) -> dict[str, Any]:
        st = self.stream
        wh = self.webhook
        src = self.cfg.get("source") if isinstance(self.cfg.get("source"), dict) else {}
        return {
            "pid": os.getpid(),
            "started_at": started_at,
            "heartbeat_at": time.time(),
            "version": __version__,
            "armed": self.engine.armed,
            "stream_connected": bool(st and st.connected),
            "stream_status_kind": str(st.status_kind if st else ""),
            "stream_transport": str(st.transport if st else ""),
            "stream_last_error": str(st.last_error if st else ""),
            "webhook_running": bool(wh and wh.running),
            "webhook_port": int(wh.port if wh else (src.get("webhook_port") or 8788)),
            "webhook_received_count": int(wh.received_count if wh else 0),
            "webhook_last_received_at": str(wh.last_received_at if wh else ""),
            "webhook_last_auth_error": bool(wh and wh.last_auth_error),
        }

    def _reload_daemon_config(self) -> None:
        new_cfg = load_config(self.config_path)
        old_src = json.dumps(self.cfg.get("source") or {}, sort_keys=True)
        new_src = json.dumps(new_cfg.get("source") or {}, sort_keys=True)
        old_ex = json.dumps(self.cfg.get("exchange") or {}, sort_keys=True)
        new_ex = json.dumps(new_cfg.get("exchange") or {}, sort_keys=True)
        was_armed = bool(self.cfg.get("armed"))
        now_armed = bool(new_cfg.get("armed"))

        self.cfg.clear()
        self.cfg.update(new_cfg)
        if old_ex != new_ex:
            self.engine.reload_exchange()
        if old_src != new_src:
            self.start_listeners()
        if now_armed and not was_armed:
            self.engine._capture_balance_anchors()
            slots_str = "+".join(f"API {n}" for n in sorted(self.engine.slot_exchanges))
            self.engine.log(f"[ARMED] Order execution ENABLED ({slots_str}).")
        elif was_armed and not now_armed:
            self.engine.log("[DISARMED] Order execution PAUSED (remote config sync).")

    def run_daemon_worker(self, *, force_arm: bool = False) -> int:
        """Detached background worker loop (`--daemon-worker`)."""
        self._is_daemon_worker = True
        self._interactive = False
        if not str(self.cfg.get("lang") or "").strip():
            self.cfg["lang"] = "en"
        stop_event = threading.Event()
        started_at = time.time()

        def _on_sig(signum: int, frame: Any) -> None:
            del signum, frame
            stop_event.set()

        try:
            signal.signal(signal.SIGINT, _on_sig)
            if hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, _on_sig)
        except Exception:
            pass

        if force_arm and self._any_slot_configured():
            self.engine.arm()
        self.start_listeners()
        last_mtime = self.config_path.stat().st_mtime_ns if self.config_path.is_file() else 0
        last_hb = 0.0
        write_daemon_state(self.data_dir, self._collect_daemon_snapshot(started_at))
        self.engine.log(f"[DAEMON] Background daemon active (PID #{os.getpid()}).")
        try:
            while not stop_event.wait(0.4):
                cmd_act = pop_daemon_command(self.data_dir)
                if cmd_act == "stop":
                    break
                cur_mtime = self.config_path.stat().st_mtime_ns if self.config_path.is_file() else 0
                if cmd_act in ("reload", "arm") or cur_mtime != last_mtime:
                    last_mtime = cur_mtime
                    self._reload_daemon_config()
                    if cmd_act == "arm" and not self.engine.armed and self._any_slot_configured():
                        self.engine.arm()
                        last_mtime = self.config_path.stat().st_mtime_ns if self.config_path.is_file() else 0
                    write_daemon_state(self.data_dir, self._collect_daemon_snapshot(started_at))
                    last_hb = time.time()
                elif (time.time() - last_hb) >= 1.6:
                    write_daemon_state(self.data_dir, self._collect_daemon_snapshot(started_at))
                    last_hb = time.time()
        finally:
            self.stop_listeners()
            clear_daemon_state(self.data_dir, expected_pid=os.getpid())
            self.engine.log(f"[DAEMON] Background daemon stopped (PID #{os.getpid()}).")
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
        "--bg",
        "--daemon",
        dest="bg",
        action="store_true",
        help="Start LuxBot detached in the background (safe to close terminal)",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Stop a running LuxBot background daemon",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show background daemon status, balances, and recent logs",
    )
    parser.add_argument(
        "--daemon-worker",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without interactive prompt in current foreground session (for systemd / Docker)",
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
    data_dir = cfg_path.parent
    cur_cfg = load_config(cfg_path)
    is_vi = str(cur_cfg.get("lang") or "").strip().lower() == "vi"

    if args.daemon_worker:
        app_w = LuxBotApp(cfg_path)
        return app_w.run_daemon_worker(force_arm=bool(args.arm))

    if args.stop:
        was_run, pid_s = stop_background_daemon(data_dir)
        if was_run:
            msg_s = f"Đã dừng tiến trình LuxBot chạy nền (PID #{pid_s})." if is_vi else f"Stopped LuxBot background daemon (PID #{pid_s})."
            print(f"  {GREEN}✓ {msg_s}{RESET}")
        else:
            msg_s = "LuxBot hiện không có tiến trình nào đang chạy nền." if is_vi else "No LuxBot background daemon is currently running."
            print(f"  {YELLOW}○ {msg_s}{RESET}")
        return 0

    if args.status:
        app_st = LuxBotApp(cfg_path)
        bg_st = get_daemon_state(data_dir)
        print()
        if bg_st is not None:
            pid_b = int(bg_st.get("pid") or 0)
            up_b = format_uptime(bg_st.get("started_at"), vi=is_vi)
            print(f"  {GREEN}● {'LuxBot đang CHẠY NỀN' if is_vi else 'LuxBot BACKGROUND DAEMON ACTIVE'}{RESET} · PID #{pid_b} · {'đã chạy' if is_vi else 'uptime'} {up_b}")
        else:
            print(f"  {YELLOW}○ {'Chạy nền: Đang tắt' if is_vi else 'Background daemon: Stopped'}{RESET}")
        print(app_st.render_dashboard_text(probe_live=True))
        return 0

    if args.update:
        was_bg_upd = get_daemon_state(data_dir) is not None
        if was_bg_upd:
            stop_background_daemon(data_dir)
        ok, _changed, msg = self_update(vi=is_vi)
        if was_bg_upd:
            ok_bg, pid_bg, _t = start_background_daemon(cfg_path)
            if ok_bg:
                extra = f" (Đã khởi động lại chạy nền PID #{pid_bg})" if is_vi else f" (Restarted background daemon PID #{pid_bg})"
                msg += extra
        color = GREEN if ok else RED
        mark = "✓" if ok else "×"
        print(f"  {color}{mark} {msg}{RESET}")
        return 0 if ok else 1

    if args.bg:
        ok_b, pid_b, tag_b = start_background_daemon(cfg_path, force_arm=bool(args.arm))
        if not ok_b:
            err_b = f"Không khởi động được chạy nền ({tag_b})." if is_vi else f"Failed to start background daemon ({tag_b})."
            print(f"  {RED}× {err_b}{RESET}")
            return 1
        app_tmp = LuxBotApp(cfg_path)
        print()
        if tag_b == "already_running":
            already_m = f"LuxBot đã đang chạy nền sẵn (PID #{pid_b})." if is_vi else f"LuxBot is already running in the background (PID #{pid_b})."
            print(f"  {BRIGHT_CYAN}● {already_m}{RESET}")
        for ln in app_tmp._format_bg_detach_banner(pid_b):
            print(ln)
        print()
        return 0

    app = LuxBotApp(cfg_path)
    if args.headless:
        return app.run_headless(force_arm=bool(args.arm))
    if args.arm:
        app.cmd_arm()
    return app.run_interactive()
