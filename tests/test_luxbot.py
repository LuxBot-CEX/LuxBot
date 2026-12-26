from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from luxbot.engine import ExecutionEngine
from luxbot.exchange import MockExchange
from luxbot.paths import load_config, save_config
from luxbot.signals import (
    LocalWebhookServer,
    normalize_signal_payload,
    parse_sse_lines,
    verify_webhook_auth,
)
from luxbot.symbol_filters import SymbolFilters


class LuxBotStandaloneTests(unittest.TestCase):
    def _make_engine(self, tmp: str, *, max_slippage_pct: float = 0.3) -> tuple[ExecutionEngine, MockExchange]:
        root = Path(tmp)
        cfg_path = root / "config.json"
        cfg = load_config(cfg_path)
        cfg["armed"] = True
        cfg["exchange"]["adapter"] = "mock"
        cfg["sizing"]["capital_source"] = "available"
        cfg["sizing"]["avail_pct"] = 50.0
        cfg["sizing"]["method"] = "risk_pct"
        cfg["sizing"]["risk_pct"] = 1.0
        cfg["sizing"]["leverage_mode"] = "custom"
        cfg["sizing"]["leverage"] = 10.0
        cfg["sizing"]["max_slippage_pct"] = max_slippage_pct
        cfg["source"]["close_on_exit_signal"] = True
        save_config(cfg, cfg_path)

        mock_ex = MockExchange(root, mock_available=2_000.0)
        mock_ex._filters_by_symbol["BTCUSDT"] = SymbolFilters(
            symbol="BTCUSDT",
            step_size=0.001,
            min_qty=0.001,
            max_qty=100.0,
            tick_size=0.1,
            min_notional=5.0,
        )
        eng = ExecutionEngine(
            cfg, data_dir=root, config_path=cfg_path, exchange=mock_ex
        )
        return eng, mock_ex

    def test_signal_normalization_entry_and_exit(self) -> None:
        entry = normalize_signal_payload(
            {
                "event": "action.triggered",
                "signal_id": "sig_1",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "action": "H1",
                "entry_price": 100000.0,
                "tp_pct": 2.0,
                "sl_pct": 1.0,
            }
        )
        self.assertEqual(entry.kind, "entry")
        self.assertEqual(entry.symbol, "BTCUSDT")
        self.assertEqual(entry.side, "long")
        self.assertAlmostEqual(entry.tp_price or 0.0, 102000.0)
        self.assertAlmostEqual(entry.sl_price or 0.0, 99000.0)

        bad_dir = normalize_signal_payload(
            {
                "event": "entry",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "entry_price": 100.0,
                "sl_price": 105.0,
            }
        )
        self.assertEqual(bad_dir.kind, "invalid")

        exit_sig = normalize_signal_payload(
            {
                "event": "tpsl.hit",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "outcome": "TP",
                "exit_price": 102000.0,
            }
        )
        self.assertEqual(exit_sig.kind, "exit")
        self.assertEqual(exit_sig.outcome, "TP")

    def test_sse_frame_parser_and_hmac_verification(self) -> None:
        frames = parse_sse_lines(
            [
                ": heartbeat\n",
                "event: action.triggered\n",
                'data: {"symbol":"ETHUSDT","side":"SHORT"}\n',
                "\n",
            ]
        )
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["event"], "action.triggered")

        body = b'{"event":"entry","symbol":"BTCUSDT","side":"LONG"}'
        secret = "s3cr3t_key"
        sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        ok, mode = verify_webhook_auth(
            secret=secret,
            raw_body=body,
            headers={"X-Custom-Signature": f"sha256={sig}"},
        )
        self.assertTrue(ok)
        self.assertEqual(mode, "hmac_sha256")

        bad, _ = verify_webhook_auth(
            secret=secret,
            raw_body=body,
            headers={"X-Custom-Signature": "sha256=deadbeef"},
        )
        self.assertFalse(bad)

    def test_sl_first_execution_and_slippage_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng, mock_ex = self._make_engine(tmp, max_slippage_pct=0.2)
            mock_ex._mock_quotes["BTCUSDT"] = (99990.0, 100050.0)  # +0.05% ask -> passes 0.2% cap

            sig = normalize_signal_payload(
                {
                    "event": "action.triggered",
                    "signal_id": "s_ok_1",
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "entry_price": 100000.0,
                    "tp_price": 102000.0,
                    "sl_price": 99000.0,
                }
            )
            res = eng.handle_signal(sig, "webhook")
            self.assertTrue(res["ok"])
            # Capital = 50% of 2000 = 1000 USDT; 1% SL risk = 10 USDT; 1% SL distance ($1000) -> 0.01 BTC
            self.assertAlmostEqual(res["qty"], 0.01)
            self.assertTrue(res["sl_order_id"])
            self.assertTrue(res["tp_order_id"])

            # Duplicate signal_id must be skipped
            dup = eng.handle_signal(sig, "sse")
            self.assertTrue(dup.get("skipped"))

            # External exit signal closes position
            ex_sig = normalize_signal_payload(
                {"event": "tpsl.hit", "signal_id": "s_exit_1", "symbol": "BTCUSDT", "side": "LONG", "outcome": "TP"}
            )
            ex_res = eng.handle_signal(ex_sig, "webhook")
            self.assertTrue(ex_res.get("closed"))

            # Excessive slippage (> 0.2%) must be skipped before order placement
            mock_ex._mock_quotes["BTCUSDT"] = (100400.0, 100500.0)  # +0.5% > 0.2%
            sig_slip = normalize_signal_payload(
                {
                    "event": "entry",
                    "signal_id": "s_slip_2",
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "entry_price": 100000.0,
                    "tp_price": 102000.0,
                    "sl_price": 99000.0,
                }
            )
            slip_res = eng.handle_signal(sig_slip, "webhook")
            self.assertFalse(slip_res["ok"])
            self.assertEqual(slip_res.get("reason"), "slippage_exceeded")

    def test_immediate_2021_cut_and_sl_failure_emergency_disarm(self) -> None:
        # 1) -2021 immediate cut keeps bot ARMED
        with tempfile.TemporaryDirectory() as tmp:
            eng, mock_ex = self._make_engine(tmp, max_slippage_pct=0.0)
            mock_ex.fail_sl_code = -2021
            sig = normalize_signal_payload(
                {
                    "event": "entry",
                    "signal_id": "s_2021",
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "entry_price": 100000.0,
                    "tp_pct": 2.0,
                    "sl_pct": 1.0,
                }
            )
            res = eng.handle_signal(sig, "stream")
            self.assertTrue(res["ok"])
            self.assertTrue(res.get("immediate_sl_cut"))
            self.assertTrue(eng.armed)

        # 2) Non-2021 SL failure flattens emergency market and DISARMS bot
        with tempfile.TemporaryDirectory() as tmp:
            eng, mock_ex = self._make_engine(tmp, max_slippage_pct=0.0)
            eng._SL_RETRY_DELAYS = (0.01, 0.01)  # type: ignore[assignment]
            mock_ex.fail_sl_always = True
            sig = normalize_signal_payload(
                {
                    "event": "entry",
                    "signal_id": "s_sl_fail",
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "entry_price": 100000.0,
                    "tp_pct": 2.0,
                    "sl_pct": 1.0,
                }
            )
            res = eng.handle_signal(sig, "stream")
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("emergency_closed"))
            self.assertFalse(eng.armed)

    def test_three_reject_circuit_breaker_and_live_webhook_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng, mock_ex = self._make_engine(tmp, max_slippage_pct=0.0)
            mock_ex.fail_entry = True
            for i in range(3):
                self.assertTrue(eng.armed)
                sig = normalize_signal_payload(
                    {
                        "event": "entry",
                        "signal_id": f"rej_{i}",
                        "symbol": "BTCUSDT",
                        "side": "LONG",
                        "entry_price": 100000.0,
                        "sl_pct": 1.0,
                    }
                )
                eng.handle_signal(sig, "webhook")
            self.assertFalse(eng.armed)

        # End-to-end HTTP POST webhook server test with HMAC-SHA256
        with tempfile.TemporaryDirectory() as tmp:
            eng, _ = self._make_engine(tmp, max_slippage_pct=0.0)
            wh = LocalWebhookServer(
                host="127.0.0.1",
                port=0,
                secret="topsecret",
                on_signal=eng.handle_signal,
            )
            self.assertTrue(wh.start())
            try:
                payload = json.dumps(
                    {
                        "event": "action.triggered",
                        "signal_id": "wh_live_1",
                        "symbol": "BTCUSDT",
                        "side": "SHORT",
                        "entry_price": 100000.0,
                        "tp_pct": 2.0,
                        "sl_pct": 1.0,
                    }
                ).encode("utf-8")
                mac = hmac.new(b"topsecret", payload, hashlib.sha256).hexdigest()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{wh.port}/webhook",
                    data=payload,
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-Webhook-Signature": f"sha256={mac}",
                    },
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertTrue(out["result"]["ok"])
            finally:
                wh.stop()


    def test_dashboard_alignment_and_first_run_defaults(self) -> None:
        from luxbot.cli import LuxBotApp
        from luxbot.ui import strip_ansi, visible_len

        with tempfile.TemporaryDirectory() as tmp:
            cfg_p = Path(tmp) / "config.json"
            app = LuxBotApp(cfg_p)
            self.assertEqual(app.cfg.get("lang"), "")
            self.assertFalse(app.cfg["source"]["webhook_enabled"])

            for lang in ("vi", "en"):
                app.cfg["lang"] = lang
                for w_test in (118, 84):
                    txt = app.render_dashboard_text(probe_live=False, width=w_test, height=28)
                    box_lines = [strip_ansi(ln) for ln in txt.splitlines() if strip_ansi(ln).startswith(("╭", "│", "╰"))]
                    self.assertTrue(len(box_lines) >= 10)
                    for ln in box_lines:
                        self.assertEqual(visible_len(ln), w_test, f"Box width mismatch ({lang}, w={w_test}): {ln!r}")
                if lang == "vi":
                    txt_vi = app.render_dashboard_text(probe_live=False, width=118, height=28)
                    self.assertNotIn("(not set)", txt_vi)
                    self.assertNotIn("Exit-Close", txt_vi)


    def test_slash_palette_live_filter(self) -> None:
        from luxbot.cli import SLASH_COMMANDS_VI
        from luxbot.keys import filter_slash_items, format_secret_mask

        self.assertEqual(len(filter_slash_items(SLASH_COMMANDS_VI, "/")), len(SLASH_COMMANDS_VI))
        self.assertEqual([c for c, _ in filter_slash_items(SLASH_COMMANDS_VI, "/p")], ["/position"])
        self.assertEqual([c for c, _ in filter_slash_items(SLASH_COMMANDS_VI, "/a")], ["/api", "/arm"])
        self.assertEqual([c for c, _ in filter_slash_items(SLASH_COMMANDS_VI, "/so")], ["/source"])
        self.assertEqual(filter_slash_items(SLASH_COMMANDS_VI, "/lang vi"), [])
        self.assertEqual(format_secret_mask(0), "")
        self.assertEqual(format_secret_mask(5), "•••••  (5)")
        self.assertTrue(format_secret_mask(64).endswith("…  (64)"))

    def test_dual_api_slot_routing_and_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_p = root / "config.json"
            cfg = load_config(cfg_p)
            cfg["armed"] = True
            cfg["limits"]["max_positions"] = 2
            cfg["sizing"]["capital_source"] = "fixed"
            cfg["sizing"]["equity"] = 1_000.0
            cfg["sizing"]["method"] = "risk_pct"
            cfg["sizing"]["risk_pct"] = 1.0
            cfg["sizing"]["max_slippage_pct"] = 0.0
            cfg["source"]["close_on_exit_signal"] = True
            save_config(cfg, cfg_p)

            ex1 = MockExchange(root, name="slot1", mock_available=2_000.0)
            ex2 = MockExchange(root, name="slot2", mock_available=2_000.0)
            eng = ExecutionEngine(
                cfg,
                data_dir=root,
                config_path=cfg_p,
                slot_exchanges={1: ex1, 2: ex2},
            )

            # First & second entries -> BOTH must fill API 1 first (strict primary priority)
            r1 = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_1", "symbol": "BTCUSDT", "side": "LONG", "entry_price": 100000.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["slot"], 1)

            # Duplicate BTCUSDT must NOT open on API 2 while open on API 1
            r_dup = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_dup", "symbol": "BTCUSDT", "side": "LONG", "entry_price": 100000.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertFalse(r_dup["ok"])
            self.assertEqual(r_dup.get("reason"), "symbol_already_open")

            r1b = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_1b", "symbol": "BNBUSDT", "side": "LONG", "entry_price": 600.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertTrue(r1b["ok"])
            self.assertEqual(r1b["slot"], 1)

            # Third entry while API 1 is full (2/2) -> overflows cleanly to API 2
            r2 = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_2", "symbol": "ETHUSDT", "side": "SHORT", "entry_price": 3000.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["slot"], 2)

            r2b = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_2b", "symbol": "ADAUSDT", "side": "LONG", "entry_price": 1.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertTrue(r2b["ok"])
            self.assertEqual(r2b["slot"], 2)

            # Fifth entry while both API 1 (2/2) and API 2 (2/2) are full -> skipped cleanly
            r3 = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "entry", "signal_id": "dual_3", "symbol": "SOLUSDT", "side": "LONG", "entry_price": 200.0, "tp_pct": 2.0, "sl_pct": 1.0}
                )
            )
            self.assertFalse(r3["ok"])
            self.assertEqual(r3.get("reason"), "max_positions_reached")

            # Exit signal for ETHUSDT closes on API 2 while BTCUSDT stays open on API 1
            ex_res = eng.handle_signal(
                normalize_signal_payload(
                    {"event": "tpsl.hit", "signal_id": "dual_exit_2", "symbol": "ETHUSDT", "side": "SHORT", "outcome": "TP"}
                )
            )
            self.assertTrue(ex_res.get("closed"))
            self.assertEqual(ex_res.get("slot"), 2)
            self.assertIn("BTCUSDT", eng._positions)
            self.assertNotIn("ETHUSDT", eng._positions)

    def test_signal_source_four_states_and_realtime_callback(self) -> None:
        from luxbot.cli import LuxBotApp
        from luxbot.signals import SignalStreamClient
        from luxbot.ui import strip_ansi, visible_len

        with tempfile.TemporaryDirectory() as tmp:
            cfg_p = Path(tmp) / "config.json"
            app = LuxBotApp(cfg_p)
            app.cfg["lang"] = "vi"

            # 1) Both off -> gray "Chưa cài" / "Đang tắt"
            txt0 = strip_ansi(app.render_dashboard_text(probe_live=False, width=118, height=28))
            self.assertIn("○  Signal API: Chưa cài", txt0)
            self.assertIn("○  Webhook   : Đang tắt", txt0)

            # 2) Webhook listening with 0 packets -> yellow waiting (NOT green ●)
            state_hits: list[int] = []
            app.cfg["source"]["webhook_enabled"] = True
            wh = LocalWebhookServer(
                host="127.0.0.1",
                port=0,
                secret="sec123",
                on_signal=app.engine.handle_signal,
                on_state_change=lambda: state_hits.append(1),
            )
            self.assertTrue(wh.start())
            app.webhook = wh
            try:
                txt_wait = strip_ansi(app.render_dashboard_text(probe_live=False, width=118, height=28))
                self.assertIn(f"◐  Webhook   : Chờ POST :{wh.port} (0 gói)", txt_wait)
                self.assertNotIn("●  Webhook", txt_wait)

                # Bad secret -> red "Sai Secret"
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{wh.port}/webhook",
                    data=b'{"event":"ping"}',
                    method="POST",
                    headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx_err.exception.code, 401)
                ctx_err.exception.close()
                txt_bad = strip_ansi(app.render_dashboard_text(probe_live=False, width=118, height=28))
                self.assertIn(f"×  Webhook   : Sai Secret (:{wh.port})", txt_bad)

                # Valid heartbeat POST -> turns green ● with packet count + timestamp & fires callback
                ok_req = urllib.request.Request(
                    f"http://127.0.0.1:{wh.port}/webhook",
                    data=b'{"event":"ping"}',
                    method="POST",
                    headers={"Content-Type": "application/json", "Authorization": "Bearer sec123"},
                )
                with urllib.request.urlopen(ok_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(wh.received_count, 1)
                self.assertTrue(len(state_hits) >= 2)
                txt_ok = strip_ansi(app.render_dashboard_text(probe_live=False, width=118, height=28))
                self.assertIn(f"●  Webhook   : :{wh.port} · 1 gói", txt_ok)
            finally:
                wh.stop()

            # 3) Signal API only (Webhook off -> Webhook row hidden for a cleaner overview)
            app.cfg["source"]["webhook_enabled"] = False
            app.webhook = None
            app.cfg["source"]["stream_enabled"] = True
            app.cfg["source"]["stream_url"] = "https://example.invalid/stream"
            st = SignalStreamClient(url="https://example.invalid/stream", on_signal=app.engine.handle_signal)
            app.stream = st

            st.status_kind, st.connected = "connecting", False
            txt_conn = strip_ansi(app.render_dashboard_text(width=118, height=28))
            self.assertIn("…  Signal API: Đang kết nối…", txt_conn)
            self.assertNotIn("Webhook   :", txt_conn)

            st.status_kind, st.connected, st.transport = "connected", True, "SSE"
            self.assertIn("●  Signal API: Đã kết nối (SSE)", strip_ansi(app.render_dashboard_text(width=118, height=28)))

            st.status_kind, st.connected, st.last_error = "auth_error", False, "HTTP 401"
            self.assertIn("×  Signal API: Sai khóa (HTTP 401)", strip_ansi(app.render_dashboard_text(width=118, height=28)))

            st.status_kind, st.connected, st.last_error = "error", False, "Timeout"
            for lang in ("vi", "en"):
                app.cfg["lang"] = lang
                for w_test in (118, 84):
                    rendered = app.render_dashboard_text(probe_live=False, width=w_test, height=28)
                    for ln in [strip_ansi(x) for x in rendered.splitlines() if strip_ansi(x).startswith(("╭", "│", "╰"))]:
                        self.assertEqual(visible_len(ln), w_test, f"Width mismatch ({lang}, w={w_test}): {ln!r}")

    def test_background_daemon_lifecycle_and_live_attach(self) -> None:
        import socket
        import tempfile
        import time
        import urllib.request
        from pathlib import Path

        from luxbot.cli import LuxBotApp
        from luxbot.daemon import (
            get_daemon_state,
            is_pid_alive,
            read_persistent_logs,
            start_background_daemon,
            stop_background_daemon,
        )
        from luxbot.paths import default_config, save_config
        from luxbot.ui import strip_ansi, visible_len

        # Pick an ephemeral free loopback port for the daemon's webhook listener
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = default_config()
            cfg["lang"] = "vi"
            cfg["source"]["webhook_enabled"] = True
            cfg["source"]["webhook_host"] = "127.0.0.1"
            cfg["source"]["webhook_port"] = free_port
            cfg["source"]["webhook_secret"] = "bgsec123"
            save_config(cfg, cfg_path)

            ok, pid, tag = start_background_daemon(cfg_path, wait_sec=5.0)
            self.assertTrue(ok, f"Daemon failed to start: {tag}")
            self.assertGreater(pid, 0)
            try:
                self.assertTrue(is_pid_alive(pid))
                st = get_daemon_state(cfg_path.parent)
                self.assertIsNotNone(st)
                assert st is not None
                self.assertEqual(int(st["pid"]), pid)
                self.assertTrue(st.get("webhook_running"))

                # Foreground TUI attaching to the same config must NOT open a conflicting duplicate listener
                app = LuxBotApp(cfg_path)
                app.start_listeners()
                self.assertIsNone(app.webhook)
                self.assertIsNone(app.stream)

                # Send a real signed POST to the detached background daemon's webhook port
                req = urllib.request.Request(
                    f"http://127.0.0.1:{free_port}/webhook",
                    data=b'{"event":"ping"}',
                    method="POST",
                    headers={"Content-Type": "application/json", "Authorization": "Bearer bgsec123"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # Wait briefly for daemon heartbeat snapshot & verify dashboard box alignment
                time.sleep(1.8)
                for lang in ("vi", "en"):
                    app.cfg["lang"] = lang
                    for w_test in (118, 84):
                        rendered = app.render_dashboard_text(probe_live=False, width=w_test, height=28)
                        plain = strip_ansi(rendered)
                        self.assertIn(f"#{pid}", plain)
                        for ln in [strip_ansi(x) for x in rendered.splitlines() if strip_ansi(x).startswith(("╭", "│", "╰"))]:
                            self.assertEqual(visible_len(ln), w_test, f"BG width mismatch ({lang}, w={w_test}): {ln!r}")

                logs = read_persistent_logs(cfg_path.parent, limit=20)
                self.assertTrue(any("[DAEMON]" in ln for ln in logs), f"Missing daemon log: {logs}")
            finally:
                was_run, stopped_pid = stop_background_daemon(cfg_path.parent, timeout_sec=4.0)

            self.assertTrue(was_run)
            self.assertEqual(stopped_pid, pid)
            self.assertFalse(is_pid_alive(pid))
            self.assertIsNone(get_daemon_state(cfg_path.parent))


if __name__ == "__main__":
    unittest.main()
