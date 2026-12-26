# LuxBot

[![CI](https://github.com/LuxBot-CEX/LuxBot/actions/workflows/ci.yml/badge.svg)](https://github.com/LuxBot-CEX/LuxBot/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-emerald.svg)](LICENSE)

**Open-source local CEX Futures execution client for generic JSON webhooks and signal streams (Binance Futures USDT-M Live & Demo).**

> **Zero external dependencies · 1-command install · 100% local API-key self-custody · SL-First execution invariant · `LIMIT IOC` entry slippage guard**

[English](#english) · [Tiếng Việt](#tiếng-việt)

---

## English

### 1-Command Quick Install

Requires **Python 3.10+** (pure Python standard library — no `git` or external packages required).

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.ps1 | iex
```

**macOS & Linux:**

```bash
curl -fsSL https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.sh | sh
```

Then start LuxBot anywhere by typing:

```bash
luxbot
```

*(Alternative via `pip` or source clone: `pip install https://github.com/LuxBot-CEX/LuxBot/archive/refs/heads/main.zip` or `git clone https://github.com/LuxBot-CEX/LuxBot.git && cd LuxBot && python -m luxbot`)*

### Overview

**LuxBot** is a lightweight, vendor-neutral Python CLI/daemon that runs on your own machine (Windows, macOS, Linux, or personal VPS), consumes real-time JSON trading signals from **any** upstream alert engine, custom strategy script, or webhook relay, and executes risk-sized positions directly on **Binance Futures USDT-M (Live & Demo)**.

- **100% Local Self-Custody**: Your Binance API Key & Secret live exclusively in `~/.luxbot/config.json` (locked via `chmod 0600` on Linux/macOS and current-user NTFS ACL on Windows). Zero cloud accounts, zero remote relays, zero telemetry.
- **Dual Signal Transports**:
  1. **Signal API Client (Recommended for Desktop)**: Connects out to any real-time **SSE (`text/event-stream`)** or **WebSocket (`ws://` / `wss://`)** Signal API with `Authorization: Bearer <key>` / `X-API-Key: <key>` and automatic reconnect — works immediately behind home NAT without opening ports or renting a VPS.
  2. **Built-in Local HTTP Webhook Server (TradingView / VPS / Local Scripts)**: Listens on `http://127.0.0.1:8788/webhook` with constant-time `HMAC-SHA256` (`sha256=<hex>`) or `Authorization: Bearer <secret>` verification.
- **Dual Exchange API Slots (`API 1` + `API 2`)**: Configure up to two Binance Futures accounts; `API 1` fills up to `max_positions` first, and new symbols automatically spill over to `API 2` without duplicating open symbols.
- **Hardened Execution Safety**:
  - **Live vs. Demo Key Cross-Check**: Probes `https://fapi.binance.com` and `https://demo-fapi.binance.com` before saving so a Live key can never be accidentally attached to Demo mode (or vice versa).
  - **Risk-Based Contract Sizing**: Sizes contracts from your target Stop-Loss loss (`%` of capital or fixed `USDT`) using either Live Available USDT (`%`) or Fixed Equity (`USDT`), respecting exchange `LOT_SIZE`, `PRICE_FILTER`, `MIN_NOTIONAL`, and symbol max leverage brackets.
  - **Entry Slippage Guard (`LIMIT IOC`)**: Optional `max_slippage_pct` submits entries as `LIMIT` `IOC` capped at your maximum tolerable price deviation.
  - **SL-First Order Invariant**: Places exchange-native `STOP_MARKET` (`closePosition=true` via `/fapi/v1/algoOrder`) **before** `TAKE_PROFIT_MARKET`. Handles `-2021` (`Order would immediately trigger`) with an instant reduce-only Market cut, and immediately flattens + disarms if Stop-Loss placement fails.
  - **Circuit Breaker & Session Stops**: Automatically disarms after 3 consecutive exchange entry rejections or when session profit/loss thresholds are hit.

### Interactive `/` Commands

Type `/` inside the terminal prompt to reveal the interactive command palette:

| Command | Description |
| :--- | :--- |
| `/api` | Configure **API 1 & API 2** (Binance Futures Live or Demo), verify & save API Key/Secret locally |
| `/source` | Connect a **Signal API** (SSE / WebSocket URL + API Key) or enable the local HTTP Webhook |
| `/position` | Configure capital base, SL risk (`%` or `USDT`), leverage (`Max` or `Custom`), `LIMIT IOC` slippage `%`, max positions, and session stops |
| `/arm` | Arm live/demo order execution |
| `/disarm` | Pause order execution immediately while keeping signal listeners running |
| `/bg` | Switch to **24/7 Background Daemon Mode** (safe to close terminal) & toggle OS login auto-start |
| `/test` | Dry-run a JSON signal against current sizing and symbol filters without sending an order |
| `/status` | Refresh exchange balances, open positions, and listener states |
| `/logs` | View recent execution log lines |
| `/lang` | Switch interface language (`English` / `Tiếng Việt`) |
| `/update` | Update LuxBot in-place from GitHub (`luxbot --update`) |
| `/quit` | Exit dashboard (keeps background daemon running if active) |

### Background Daemon Mode (Windows, macOS & Linux)

Run LuxBot invisibly in the background so you can close PowerShell / Terminal without interrupting execution:

```bash
# Start detached background daemon (or type /bg inside the interactive UI)
luxbot --bg

# Re-open live interactive control dashboard attached to the running daemon anytime
luxbot

# Check background daemon PID, uptime, balances & recent logs
luxbot --status

# Stop the background daemon cleanly
luxbot --stop
```

For foreground headless VPS / `systemd` / Docker operation:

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

### Cài đặt nhanh bằng 1 lệnh

Yêu cầu máy có sẵn **Python 3.10 trở lên** (không cần `git`, không cần cài thư viện ngoài).

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.ps1 | iex
```

**macOS & Linux:**

```bash
curl -fsSL https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.sh | sh
```

Cài xong chỉ cần gõ:

```bash
luxbot
```

*(Gõ `/lang` bên trong LuxBot để chuyển toàn bộ giao diện sang Tiếng Việt, gõ `/bg` hoặc `luxbot --bg` để bật **chạy ngầm nền 24/7** tắt cửa sổ PowerShell vẫn chạy, `luxbot --stop` để dừng chạy nền, hoặc gõ `/update` / `luxbot --update` khi cần cập nhật bản mới.)*

### Giới thiệu & Cơ chế an toàn

**LuxBot** là trình thực thi lệnh Futures mã nguồn mở chạy **100% cục bộ** trên máy cá nhân hoặc VPS của bạn (Windows, macOS, Linux). LuxBot độc lập hoàn toàn với mọi nền tảng phát tín hiệu: nhận gói JSON tiêu chuẩn qua **Signal API (SSE / WebSocket — khuyên dùng cho máy cá nhân)** hoặc **Local HTTP Webhook (TradingView / VPS / script nội bộ)**, hỗ trợ **2 khe API sàn (`API 1` + `API 2` tràn lệnh)** và tự động tính khối lượng, kiểm soát trượt giá, đặt lệnh kèm bảo vệ **SL-First** trực tiếp lên **Binance Futures USDT-M (Sàn thật & Demo)**.

- **Tự quản khóa API 100% trên máy cục bộ**: Khóa API Binance chỉ lưu tại `~/.luxbot/config.json` (khóa quyền đọc `0600` trên Linux/macOS và NTFS ACL trên Windows). Không tài khoản đám mây, không máy chủ trung gian, không thu thập dữ liệu.
- **Đối chiếu chéo khóa Live ↔ Demo**: Ngăn gắn nhầm khóa tiền thật vào chế độ Demo và ngược lại.
- **Tính khối lượng theo rủi ro chạm SL**: Tính số hợp đồng dựa trên mức chấp nhận lỗ tại SL (`% vốn` hoặc `USDT cố định`) từ Số dư khả dụng thực tế (`%`) hoặc Vốn cố định, tự làm tròn chuẩn `LOT_SIZE`, `PRICE_FILTER`, `MIN_NOTIONAL`.
- **Chống trượt giá đầu vào (`LIMIT IOC`)**: Tự hủy lệnh nếu giá khớp lệch vượt quá `max_slippage_pct` so với giá tín hiệu.
- **Nguyên tắc SL-First**: Luôn đặt `STOP_MARKET` (`closePosition=true`) **trước** `TAKE_PROFIT_MARKET`. Nếu giá sàn đã xuyên qua mức SL ngay tích tắc vào lệnh (`-2021`), tự cắt Market `reduce-only` tức thì; nếu đặt SL thất bại sau các lượt thử lại, lập tức đóng khẩn cấp vị thế và tự ngắt chế độ đặt lệnh (`/disarm`).
- **Cầu chì bảo vệ**: Tự ngắt đặt lệnh nếu sàn từ chối 3 lệnh liên tiếp hoặc chạm ngưỡng dừng lời/lỗ phiên.

---

## License

Released under the [MIT License](LICENSE). Trading cryptocurrency derivatives carries substantial risk of loss; always test thoroughly on **Binance Futures Demo** before arming real funds.
