from __future__ import annotations

"""Vendor-neutral JSON signal normalizer, outbound SSE/WebSocket stream client,
and local HTTP Webhook receiver for LuxBot.
"""

import base64
import hashlib
import hmac
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

MAX_WEBHOOK_BODY_BYTES = 64 * 1024

_ENTRY_EVENTS = frozenset(
    {"action.triggered", "entry", "order", "open", "signal", "trigger", ""}
)
_EXIT_EVENTS = frozenset(
    {"tpsl.hit", "exit", "close", "flatten", "position.close"}
)
_HEARTBEAT_EVENTS = frozenset(
    {"ready", "ping", "pong", "test", "webhook.test", "connected", "heartbeat", "keepalive"}
)


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _pos_num(v: Any) -> float | None:
    x = _num(v)
    return x if (x is not None and x > 0) else None


@dataclass
class NormalizedSignal:
    kind: str  # "entry" | "exit" | "heartbeat" | "invalid"
    signal_id: str = ""
    symbol: str = ""
    side: str = ""  # "long" | "short"
    action: str = ""  # e.g. "H1", "H2", "ENTRY", "TP", "SL", "CLOSE"
    entry_price: float | None = None
    tp_price: float | None = None
    tp_pct: float | None = None
    sl_price: float | None = None
    sl_pct: float | None = None
    exit_price: float | None = None
    outcome: str = ""
    timestamp: str = ""
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_signal_payload(payload: Any) -> NormalizedSignal:
    """Parse any vendor-neutral JSON signal into a canonical NormalizedSignal."""
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = json.loads(payload.decode("utf-8"))
        except Exception:
            return NormalizedSignal(kind="invalid", error="invalid UTF-8 JSON bytes")
    elif isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return NormalizedSignal(kind="invalid", error="invalid JSON string")

    if not isinstance(payload, dict):
        return NormalizedSignal(kind="invalid", error="JSON root must be an object")

    # Unwrap nested `data` or `signal` envelope if top-level lacks `symbol`
    body = payload
    for key in ("data", "signal", "payload"):
        inner = payload.get(key)
        if isinstance(inner, dict) and ("symbol" in inner or "ticker" in inner):
            body = {**payload, **inner}
            break

    ev_raw = str(
        body.get("event") or body.get("type") or body.get("kind") or ""
    ).strip().lower()

    if ev_raw in _HEARTBEAT_EVENTS:
        return NormalizedSignal(
            kind="heartbeat",
            signal_id=str(body.get("signal_id") or body.get("id") or "heartbeat"),
            action=ev_raw.upper(),
            timestamp=str(body.get("timestamp") or body.get("ts") or ""),
            raw=payload,
        )

    sym_raw = str(
        body.get("symbol") or body.get("ticker") or body.get("pair") or ""
    ).strip().upper()
    symbol = sym_raw.replace("/", "").replace("-", "").replace(":USDT", "")
    if symbol.endswith(".P"):
        symbol = symbol[:-2]

    side_raw = str(
        body.get("side") or body.get("direction") or body.get("position_side") or ""
    ).strip().lower()
    if side_raw in ("long", "buy", "bull"):
        side = "long"
    elif side_raw in ("short", "sell", "bear"):
        side = "short"
    else:
        side = ""

    ts = str(body.get("timestamp") or body.get("ts") or "")
    sig_id = str(
        body.get("signal_id") or body.get("id") or body.get("event_id") or ""
    ).strip()

    if ev_raw in _EXIT_EVENTS or str(body.get("action") or "").strip().lower() in (
        "close",
        "exit",
        "flatten",
    ):
        if not symbol:
            return NormalizedSignal(kind="invalid", error="exit signal missing symbol", raw=payload)
        outcome = str(
            body.get("outcome") or body.get("reason") or body.get("leg") or "CLOSE"
        ).strip().upper()
        exit_px = _pos_num(body.get("exit_price") or body.get("close_price") or body.get("price"))
        if not sig_id:
            digest = hashlib.sha256(
                f"exit:{symbol}:{side}:{outcome}:{exit_px}:{ts}".encode("utf-8")
            ).hexdigest()[:16]
            sig_id = f"exit_{digest}"
        return NormalizedSignal(
            kind="exit",
            signal_id=sig_id,
            symbol=symbol,
            side=side,
            action=outcome,
            entry_price=_pos_num(body.get("entry_price")),
            exit_price=exit_px,
            outcome=outcome,
            timestamp=ts,
            raw=payload,
        )

    if ev_raw not in _ENTRY_EVENTS:
        return NormalizedSignal(
            kind="invalid",
            error=f"unsupported event type: {ev_raw}",
            raw=payload,
        )

    if not symbol:
        return NormalizedSignal(kind="invalid", error="entry signal missing symbol", raw=payload)
    if side not in ("long", "short"):
        return NormalizedSignal(
            kind="invalid",
            error="entry signal side must be LONG/BUY or SHORT/SELL",
            raw=payload,
        )

    entry_px = _pos_num(
        body.get("entry_price") or body.get("price") or body.get("ref_price")
    )
    tp_px = None if body.get("use_tp") is False else _pos_num(body.get("tp_price") or body.get("take_profit") or body.get("tp"))
    sl_px = None if body.get("use_sl") is False else _pos_num(body.get("sl_price") or body.get("stop_loss") or body.get("sl"))
    tp_pct = None if body.get("use_tp") is False else _pos_num(body.get("tp_pct") or body.get("take_profit_pct"))
    sl_pct = None if body.get("use_sl") is False else _pos_num(body.get("sl_pct") or body.get("stop_loss_pct"))

    # Fill in missing TP/SL absolute prices or percentages when entry_price is present
    if entry_px is not None and entry_px > 0:
        if tp_px is None and tp_pct is not None:
            tp_px = (
                entry_px * (1.0 + tp_pct / 100.0)
                if side == "long"
                else entry_px * (1.0 - tp_pct / 100.0)
            )
        elif tp_px is not None and tp_pct is None:
            tp_pct = abs(tp_px - entry_px) / entry_px * 100.0

        if sl_px is None and sl_pct is not None:
            sl_px = (
                entry_px * (1.0 - sl_pct / 100.0)
                if side == "long"
                else entry_px * (1.0 + sl_pct / 100.0)
            )
        elif sl_px is not None and sl_pct is None:
            sl_pct = abs(entry_px - sl_px) / entry_px * 100.0

        # Validate directional sanity of SL & TP around entry_price
        if sl_px is not None:
            if side == "long" and sl_px >= entry_px:
                return NormalizedSignal(
                    kind="invalid",
                    error=f"LONG sl_price ({sl_px}) must be below entry_price ({entry_px})",
                    raw=payload,
                )
            if side == "short" and sl_px <= entry_px:
                return NormalizedSignal(
                    kind="invalid",
                    error=f"SHORT sl_price ({sl_px}) must be above entry_price ({entry_px})",
                    raw=payload,
                )
        if tp_px is not None:
            if side == "long" and tp_px <= entry_px:
                return NormalizedSignal(
                    kind="invalid",
                    error=f"LONG tp_price ({tp_px}) must be above entry_price ({entry_px})",
                    raw=payload,
                )
            if side == "short" and tp_px >= entry_px:
                return NormalizedSignal(
                    kind="invalid",
                    error=f"SHORT tp_price ({tp_px}) must be below entry_price ({entry_px})",
                    raw=payload,
                )

    action = str(body.get("action") or body.get("leg") or body.get("trigger") or "ENTRY").strip().upper()
    if not sig_id:
        digest = hashlib.sha256(
            f"entry:{symbol}:{side}:{action}:{entry_px}:{tp_px}:{sl_px}:{ts}".encode("utf-8")
        ).hexdigest()[:16]
        sig_id = f"sig_{digest}"

    return NormalizedSignal(
        kind="entry",
        signal_id=sig_id,
        symbol=symbol,
        side=side,
        action=action,
        entry_price=entry_px,
        tp_price=tp_px,
        tp_pct=round(tp_pct, 6) if tp_pct is not None else None,
        sl_price=sl_px,
        sl_pct=round(sl_pct, 6) if sl_pct is not None else None,
        timestamp=ts,
        raw=payload,
    )


def verify_webhook_auth(
    *,
    secret: str,
    raw_body: bytes,
    headers: dict[str, str],
) -> tuple[bool, str]:
    """Constant-time verification of HMAC-SHA256 signature or Bearer token."""
    sec = (secret or "").strip()
    if not sec:
        return True, "no_secret_required"

    lower_headers = {str(k).lower(): str(v).strip() for k, v in headers.items()}

    # 1. Check standard HMAC-SHA256 signature headers (`sha256=<hex>` or `<hex>`)
    expected_hex = hmac.new(
        sec.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()

    candidate_sigs: list[str] = []
    for k, v in lower_headers.items():
        if k in (
            "x-webhook-signature",
            "x-signature",
            "x-signature-256",
            "x-hub-signature-256",
        ) or (k.startswith("x-") and k.endswith("-signature")):
            if v:
                candidate_sigs.append(v)

    for cand in candidate_sigs:
        cleaned = cand[7:].strip() if cand.lower().startswith("sha256=") else cand
        if hmac.compare_digest(cleaned.lower(), expected_hex.lower()):
            return True, "hmac_sha256"

    if candidate_sigs:
        return False, "invalid HMAC-SHA256 signature"

    # 2. Fallback: Authorization: Bearer <secret> or X-Webhook-Secret / X-API-Key
    auth = lower_headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if hmac.compare_digest(tok, sec):
            return True, "bearer"
        return False, "invalid Bearer token"

    for hname in ("x-webhook-secret", "x-api-key"):
        tok = lower_headers.get(hname, "")
        if tok:
            if hmac.compare_digest(tok, sec):
                return True, hname
            return False, f"invalid {hname}"

    return False, "missing signature or Bearer authorization header"


class LocalWebhookServer:
    """Built-in local HTTP server accepting JSON POST webhooks on `/webhook`."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8788,
        secret: str = "",
        on_signal: Callable[[NormalizedSignal, str], dict[str, Any]],
        on_log: Callable[[str], None] | None = None,
        on_state_change: Callable[[], None] | None = None,
    ) -> None:
        self.host = (host or "127.0.0.1").strip()
        self.port = 8788 if port is None else int(port)
        self.secret = (secret or "").strip()
        self.on_signal = on_signal
        self.on_log = on_log
        self.on_state_change = on_state_change
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.running = False
        self.last_error = ""
        self.received_count = 0
        self.rejected_count = 0
        self.last_received_at = ""
        self.last_auth_error = ""

    def _notify_state(self) -> None:
        cb = self.on_state_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def start(self) -> bool:
        if self.running:
            return True
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _write_json(self, code: int, data: dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/health", "/status", "/"):
                    self._write_json(
                        200,
                        {
                            "ok": True,
                            "service": "luxbot-webhook",
                            "status": "listening",
                            "received_count": outer.received_count,
                        },
                    )
                    return
                self._write_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path not in ("/webhook", "/signal", "/signals", "/"):
                    self._write_json(404, {"ok": False, "error": "not_found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_WEBHOOK_BODY_BYTES:
                    self._write_json(
                        413 if length > MAX_WEBHOOK_BODY_BYTES else 400,
                        {"ok": False, "error": "invalid_content_length"},
                    )
                    return
                raw = self.rfile.read(length)
                hdrs = {k: v for k, v in self.headers.items()}
                ok_auth, auth_note = verify_webhook_auth(
                    secret=outer.secret, raw_body=raw, headers=hdrs
                )
                if not ok_auth:
                    outer.rejected_count += 1
                    outer.last_auth_error = auth_note
                    if outer.on_log:
                        outer.on_log(f"[WEBHOOK] Rejected unauthorized request ({auth_note})")
                    outer._notify_state()
                    self._write_json(401, {"ok": False, "error": auth_note})
                    return

                sig = normalize_signal_payload(raw)
                if sig.kind == "invalid":
                    self._write_json(400, {"ok": False, "error": sig.error})
                    return

                outer.received_count += 1
                outer.last_received_at = time.strftime("%H:%M")
                outer.last_auth_error = ""
                outer._notify_state()

                if sig.kind == "heartbeat":
                    if outer.on_log:
                        outer.on_log(f"[WEBHOOK] Heartbeat/Test received ({sig.action})")
                    self._write_json(200, {"ok": True, "kind": "heartbeat"})
                    return
                res = outer.on_signal(sig, "webhook")
                self._write_json(200, {"ok": True, "signal_id": sig.signal_id, "result": res})

        try:
            httpd = ThreadingHTTPServer((self.host, self.port), Handler)
            httpd.daemon_threads = True
            self.port = int(httpd.server_address[1])
            self._httpd = httpd
            self.running = True
            self.last_error = ""
            self._thread = threading.Thread(
                target=httpd.serve_forever, name="luxbot-webhook", daemon=True
            )
            self._thread.start()
            self._notify_state()
            return True
        except Exception as exc:
            self.running = False
            self.last_error = str(exc)
            if self.on_log:
                self.on_log(f"[WEBHOOK] Failed to bind {self.host}:{self.port}: {exc}")
            self._notify_state()
            return False

    def stop(self) -> None:
        self.running = False
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        self._notify_state()


def parse_sse_lines(lines: list[str] | Any) -> list[dict[str, str]]:
    """Parse SSE frames (`event:` + `data:` blocks terminated by a blank line)."""
    frames: list[dict[str, str]] = []
    ev_name = ""
    data_parts: list[str] = []
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            if data_parts:
                frames.append({"event": ev_name, "data": "\n".join(data_parts)})
            ev_name = ""
            data_parts = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field_name, val = line.split(":", 1)
            if val.startswith(" "):
                val = val[1:]
        else:
            field_name, val = line, ""
        if field_name == "event":
            ev_name = val.strip()
        elif field_name == "data":
            data_parts.append(val)
    if data_parts:
        frames.append({"event": ev_name, "data": "\n".join(data_parts)})
    return frames


class _StreamAuthError(Exception):
    def __init__(self, code: int, detail: str = "") -> None:
        self.code = int(code)
        super().__init__(detail or f"HTTP {self.code}")


def _short_stream_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, socket.timeout):
            return "Timeout"
        if isinstance(reason, ConnectionRefusedError):
            return "Refused"
        txt = str(reason or exc)
    elif isinstance(exc, (TimeoutError, socket.timeout)):
        return "Timeout"
    elif isinstance(exc, ConnectionRefusedError):
        return "Refused"
    else:
        txt = str(exc)
    txt = " ".join(txt.split()).strip()
    return txt[:28] + ("…" if len(txt) > 28 else "")


class SignalStreamClient:
    """Outbound SSE (`http://`, `https://`) and WebSocket (`ws://`, `wss://`) consumer."""

    def __init__(
        self,
        *,
        url: str,
        api_key: str = "",
        on_signal: Callable[[NormalizedSignal, str], dict[str, Any]],
        on_log: Callable[[str], None] | None = None,
        on_state_change: Callable[[], None] | None = None,
    ) -> None:
        self.url = (url or "").strip()
        self.api_key = (api_key or "").strip()
        self.on_signal = on_signal
        self.on_log = on_log
        self.on_state_change = on_state_change
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_sock: Any = None
        self.connected = False
        self.status_kind = "stopped"  # disabled | stopped | connecting | connected | auth_error | error
        self.transport = ""  # "SSE" | "WS"
        self.last_error = ""
        self.state = "stopped"
        self.received_count = 0
        self.last_received_at = ""

    def _notify_state(self) -> None:
        cb = self.on_state_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def _set_state(
        self,
        *,
        status_kind: str,
        state: str,
        connected: bool,
        last_error: str = "",
        transport: str | None = None,
    ) -> None:
        self.status_kind = status_kind
        self.state = state
        self.connected = connected
        self.last_error = last_error
        if transport is not None:
            self.transport = transport
        self._notify_state()

    def start(self) -> None:
        if not self.url:
            self._set_state(status_kind="disabled", state="disabled", connected=False)
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._set_state(status_kind="connecting", state="connecting", connected=False)
        self._thread = threading.Thread(
            target=self._run_loop, name="luxbot-stream", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.connected = False
        if self.status_kind != "auth_error":
            self.status_kind = "stopped"
            self.state = "stopped"
        sock = self._active_sock
        self._active_sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        self._notify_state()

    def _log(self, msg: str) -> None:
        if self.on_log:
            self.on_log(msg)

    def _dispatch_text(self, text: str, transport: str, event_hint: str = "") -> None:
        raw_txt = (text or "").strip()
        if not raw_txt:
            return
        try:
            obj = json.loads(raw_txt)
        except Exception:
            return
        if isinstance(obj, dict) and event_hint and "event" not in obj and "type" not in obj:
            obj["event"] = event_hint
        if isinstance(obj, dict) and str(obj.get("event") or obj.get("type") or "").lower() == "revoked":
            self._log("[SIGNAL-API] API key was rotated/revoked by upstream — stopping connection.")
            self._stop.set()
            self._set_state(
                status_kind="auth_error",
                state="revoked",
                connected=False,
                last_error="Revoked",
            )
            return
        sig = normalize_signal_payload(obj)
        if sig.kind in ("entry", "exit", "heartbeat"):
            self.received_count += 1
            self.last_received_at = time.strftime("%H:%M")
        if sig.kind in ("entry", "exit"):
            self.on_signal(sig, transport)

    def _run_loop(self) -> None:
        backoff = 1.5
        is_ws = self.url.lower().startswith(("ws://", "wss://"))
        while not self._stop.is_set():
            if self.status_kind not in ("error", "auth_error"):
                self._set_state(status_kind="connecting", state="connecting", connected=False)
            try:
                if is_ws:
                    self._consume_websocket()
                else:
                    self._consume_sse()
                if self._stop.is_set():
                    break
                backoff = 1.5
                self._set_state(
                    status_kind="error",
                    state="reconnecting (EOF)",
                    connected=False,
                    last_error="EOF",
                )
                self._log(f"[SIGNAL-API] Connection closed by server — reconnecting in {backoff:.1f}s")
                self._stop.wait(backoff)
            except _StreamAuthError as exc:
                if self._stop.is_set():
                    break
                short = f"HTTP {exc.code}"
                self._set_state(
                    status_kind="auth_error",
                    state=f"auth failed ({short})",
                    connected=False,
                    last_error=short,
                )
                self._log(f"[SIGNAL-API] Authentication failed ({short}) — retrying in {backoff:.1f}s")
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2.0)
            except urllib.error.HTTPError as exc:
                if self._stop.is_set():
                    break
                short = f"HTTP {exc.code}"
                kind = "auth_error" if exc.code in (401, 403) else "error"
                self._set_state(
                    status_kind=kind,
                    state=f"reconnecting ({short})",
                    connected=False,
                    last_error=short,
                )
                self._log(f"[SIGNAL-API] Disconnected ({short}) — retrying in {backoff:.1f}s")
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 1.8)
            except Exception as exc:
                if self._stop.is_set():
                    break
                short = _short_stream_error(exc)
                self._set_state(
                    status_kind="error",
                    state=f"reconnecting ({short})",
                    connected=False,
                    last_error=short,
                )
                self._log(f"[SIGNAL-API] Disconnected: {exc} — retrying in {backoff:.1f}s")
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 1.8)
        if self.status_kind != "auth_error":
            self._set_state(status_kind="stopped", state="stopped", connected=False)

    def _consume_sse(self) -> None:
        req = urllib.request.Request(self.url, method="GET")
        req.add_header("Accept", "text/event-stream")
        req.add_header("Cache-Control", "no-cache")
        req.add_header("User-Agent", "LuxBot/1.0")
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
            req.add_header("X-API-Key", self.api_key)

        with urllib.request.urlopen(req, timeout=45) as resp:
            self._active_sock = resp
            self._set_state(
                status_kind="connected",
                state="connected (SSE)",
                connected=True,
                last_error="",
                transport="SSE",
            )
            self._log(f"[SIGNAL-API] Connected (SSE): {self.url}")
            ev_name = ""
            data_parts: list[str] = []
            while not self._stop.is_set():
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_parts:
                        self._dispatch_text("\n".join(data_parts), "sse", ev_name)
                    ev_name = ""
                    data_parts = []
                    continue
                if line.startswith(":"):
                    continue
                if ":" in line:
                    k, v = line.split(":", 1)
                    if v.startswith(" "):
                        v = v[1:]
                else:
                    k, v = line, ""
                if k == "event":
                    ev_name = v.strip()
                elif k == "data":
                    data_parts.append(v)

    def _consume_websocket(self) -> None:
        """Zero-dependency RFC-6455 WebSocket client supporting ws:// and wss://."""
        parsed = urllib.parse.urlsplit(self.url)
        use_tls = parsed.scheme.lower() == "wss"
        host = parsed.hostname or ""
        if not host:
            raise ValueError("invalid WebSocket hostname")
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=20)
        raw_sock.settimeout(45)
        if use_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        self._active_sock = sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            "User-Agent: LuxBot/1.0",
        ]
        if self.api_key:
            lines.append(f"Authorization: Bearer {self.api_key}")
            lines.append(f"X-API-Key: {self.api_key}")
        handshake = "\r\n".join(lines) + "\r\n\r\n"
        sock.sendall(handshake.encode("utf-8"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed prematurely")
            buf += chunk
            if len(buf) > 32768:
                raise ConnectionError("WebSocket handshake header too large")

        head, rest = buf.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if " 401 " in status_line:
            raise _StreamAuthError(401, status_line)
        if " 403 " in status_line:
            raise _StreamAuthError(403, status_line)
        if " 101 " not in status_line:
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")

        self._set_state(
            status_kind="connected",
            state="connected (WS)",
            connected=True,
            last_error="",
            transport="WS",
        )
        self._log(f"[SIGNAL-API] Connected (WS): {self.url}")

        reader = _SocketReader(sock, rest)
        fragments: list[bytes] = []
        while not self._stop.is_set():
            b1, b2 = reader.read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", reader.read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", reader.read_exact(8))
            if length > 2 * 1024 * 1024:
                raise ConnectionError("WebSocket frame exceeds 2MB cap")
            mask_key = reader.read_exact(4) if masked else b""
            payload = reader.read_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                break
            if opcode == 0x9:  # Ping -> send masked Pong
                self._ws_send_frame(sock, 0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    full = b"".join(fragments)
                    fragments.clear()
                    self._dispatch_text(full.decode("utf-8", errors="replace"), "ws")

    @staticmethod
    def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + mask + masked_payload)


class _SocketReader:
    def __init__(self, sock: socket.socket, initial: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(initial)

    def read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out
