# LuxBot

**Open-source local CEX Futures execution client for generic JSON webhooks and signal streams (Binance Futures USDT-M Live & Demo).**

> **Zero external dependencies · 100% local API-key self-custody · SL-First execution invariant · `LIMIT IOC` entry slippage guard**

[English](#english) · [Tiếng Việt](#tiếng-việt)

---

## English

### Overview

**LuxBot** is a lightweight, vendor-neutral Python CLI/daemon that runs on your own machine (Windows, macOS, Linux, or personal VPS), consumes real-time JSON trading signals from **any** upstream alert engine, custom strategy script, or webhook relay, and executes risk-sized positions directly on **Binance Futures USDT-M (Live & Demo)**.

- **100% Local Self-Custody**: Your Binance API Key & Secret live exclusively in `~/.luxbot/config.json` (locked via `chmod 0600` on Linux/macOS and current-user NTFS ACL on Windows). Zero cloud accounts, zero remote relays, zero telemetry.
- **Dual Signal Transports**:
  1. **Outbound Stream Client**: Connects to any **SSE (`text/event-stream`)** or **WebSocket (`ws://` / `wss://`)** endpoint with `Authorization: Bearer <token>` / `X-API-Key: <token>` and automatic exponential-backoff reconnect.
  2. **Built-in Local HTTP Webhook Server**: Listens on `http://127.0.0.1:8788/webhook` with constant-time `HMAC-SHA256` (`sha256=<hex>`) or `Authorization: Bearer <secret>` verification.
- **Hardened Execution Safety**:
  - **Live vs. Demo Key Cross-Check**: Probes `https://fapi.binance.com` and `https://demo-fapi.binance.com` before saving so a Live key can never be accidentally attached to Demo mode (or vice versa).
  - **Risk-Based Contract Sizing**: Sizes contracts from your target Stop-Loss loss (`%` of capital or fixed `USDT`) using either Live Available USDT (`%`) or Fixed Equity (`USDT`), respecting exchange `LOT_SIZE`, `PRICE_FILTER`, `MIN_NOTIONAL`, and symbol max leverage brackets.
  - **Entry Slippage Guard (`LIMIT IOC`)**: Optional `max_slippage_pct` submits entries as `LIMIT` `IOC` capped at your maximum tolerable price deviation.
  - **SL-First Order Invariant**: Places exchange-native `STOP_MARKET` (`closePosition=true` via `/fapi/v1/algoOrder`) **before** `TAKE_PROFIT_MARKET`. Handles `-2021` (`Order would immediately trigger`) with an instant reduce-only Market cut, and immediately flattens + disarms if Stop-Loss placement fails.
  - **Circuit Breaker & Session Stops**: Automatically disarms after 3 consecutive exchange entry rejections or when session profit/loss thresholds are hit.

### Quick Start

Requires **Python 3.10+** (uses only the Python standard library — no third-party packages needed).

```bash
git clone https://github.com/LuxBot-CEX/LuxBot.git
cd LuxBot
pip install -e .
luxbot
```

Or run directly without installing:

```bash
python -m luxbot
```

### Interactive `/` Commands

Type `/` inside the terminal prompt to reveal the interactive command palette:

| Command | Description |
| :--- | :--- |
| `/api` | Select **Binance Futures Live** or **Binance Futures Demo**, verify & save API Key/Secret locally |
| `/source` | Configure outbound SSE / WebSocket stream URL + token and/or local HTTP Webhook port + secret |
| `/position` | Configure capital base, SL risk (`%` or `USDT`), leverage (`Max` or `Custom`), `LIMIT IOC` slippage `%`, max positions, and session stops |
| `/arm` | Arm live/demo order execution |
| `/disarm` | Pause order execution immediately while keeping signal listeners running |
| `/test` | Dry-run a JSON signal against current sizing and symbol filters without sending an order |
| `/status` | Refresh exchange balances, open positions, and listener states |
| `/logs` | View recent execution log lines |
| `/quit` | Stop listeners and exit |

For headless VPS / `systemd` operation:

```bash
luxbot --headless --config ~/.luxbot/config.json --arm
```

### Supported Generic JSON Payloads

#### 1. Entry Signal (`action.triggered` / `entry` / `order`)

Supply either explicit `tp_price` / `sl_price` or percentage `tp_pct` / `sl_pct` (or both):

```json
{
  "event": "action.triggered",
  "signal_id": "sig_20261226_001",
  "symbol": "BTCUSDT",
  "side": "LONG",
  "action": "H1",
  "entry_price": 95000.0,
  "tp_price": 96900.0,
  "tp_pct": 2.0,
  "sl_price": 94050.0,
  "sl_pct": 1.0,
  "timestamp": "2026-12-26T02:00:00Z"
}
```

#### 2. Exit Signal (`tpsl.hit` / `close` / `exit`)

Observed in logs by default, or executes a reduce-only Market flatten when `close_on_exit_signal` is enabled in `/source`:

```json
{
  "event": "tpsl.hit",
  "signal_id": "exit_20261226_001",
  "symbol": "BTCUSDT",
  "side": "LONG",
  "outcome": "TP",
  "exit_price": 96900.0
}
```

#### Testing Local Webhook with `curl`

```bash
BODY='{"event":"entry","symbol":"BTCUSDT","side":"LONG","entry_price":95000,"tp_pct":2.0,"sl_pct":1.0}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "YOUR_WEBHOOK_SECRET" -hex | awk '{print $2}')

curl -X POST http://127.0.0.1:8788/webhook \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Signature: sha256=$SIG" \
  -d "$BODY"
```

---

## Tiếng Việt

### Giới thiệu

**LuxBot** là trình thực thi lệnh Futures mã nguồn mở chạy **100% cục bộ** trên máy cá nhân hoặc VPS của bạn (Windows, macOS, Linux). LuxBot độc lập hoàn toàn với mọi nền tảng phát tín hiệu: nhận gói JSON tiêu chuẩn qua **luồng SSE / WebSocket** hoặc **Local HTTP Webhook** và tự động tính khối lượng, kiểm soát trượt giá, đặt lệnh kèm bảo vệ **SL-First** trực tiếp lên **Binance Futures USDT-M (Sàn thật & Demo)**.

- **Tự quản khóa API 100% trên máy cục bộ**: Khóa API Binance chỉ lưu tại `~/.luxbot/config.json` (khóa quyền đọc `0600` trên Linux/macOS và NTFS ACL trên Windows). Không tài khoản đám mây, không máy chủ trung gian, không thu thập dữ liệu.
- **Cơ chế an toàn thực chiến**:
  - **Đối chiếu chéo khóa Live ↔ Demo**: Ngăn gắn nhầm khóa tiền thật vào chế độ Demo và ngược lại.
  - **Tính khối lượng theo rủi ro chạm SL**: Tính số hợp đồng dựa trên mức chấp nhận lỗ tại SL (`% vốn` hoặc `USDT cố định`) từ Số dư khả dụng thực tế (`%`) hoặc Vốn cố định, tự làm tròn chuẩn `LOT_SIZE`, `PRICE_FILTER`, `MIN_NOTIONAL`.
  - **Chống trượt giá đầu vào (`LIMIT IOC`)**: Tự hủy lệnh nếu giá khớp lệch vượt quá `max_slippage_pct` so với giá tín hiệu.
  - **Nguyên tắc SL-First**: Luôn đặt `STOP_MARKET` (`closePosition=true`) **trước** `TAKE_PROFIT_MARKET`. Nếu giá sàn đã xuyên qua mức SL ngay tích tắc vào lệnh (`-2021`), tự cắt Market `reduce-only` tức thì; nếu đặt SL thất bại sau các lượt thử lại, lập tức đóng khẩn cấp vị thế và tự ngắt chế độ đặt lệnh (`/disarm`).
  - **Cầu chì bảo vệ**: Tự ngắt đặt lệnh nếu sàn từ chối 3 lệnh liên tiếp hoặc chạm ngưỡng dừng lời/lỗ phiên.

### Cài đặt & Khởi chạy

Yêu cầu **Python 3.10 trở lên** (không cần cài thêm bất kỳ thư viện ngoài nào):

```bash
git clone https://github.com/LuxBot-CEX/LuxBot.git
cd LuxBot
python -m luxbot
```

Gõ phím `/` ngay tại dấu nhắc `luxbot>` để mở bảng lệnh cấu hình nhanh (`/api`, `/source`, `/position`, `/arm`, `/disarm`, `/test`, `/status`, `/logs`, `/quit`).

---

## License

Released under the [MIT License](LICENSE). Trading cryptocurrency derivatives carries substantial risk of loss; always test thoroughly on **Binance Futures Demo** before arming real funds.
