# Security Policy

## Local Self-Custody Model

LuxBot is a **100% local execution client**:

- **API keys never leave your machine** except in direct `HMAC-SHA256` signed HTTPS requests to official Binance endpoints (`https://fapi.binance.com` for Live or `https://demo-fapi.binance.com` for Demo).
- **Zero telemetry, zero cloud relay, zero remote control**: LuxBot has no user accounts, no cloud backend, and no auto-update binary downloader.
- **Strict file permissions**: Local configuration (`~/.luxbot/config.json`) is written atomically and locked to the current OS user (`chmod 0600` on Linux/macOS, inherited-stripped current-user NTFS ACL via `icacls` on Windows).
- **Least-privilege API keys**: Only **Enable Reading** and **Enable Futures** permissions are required. **Never** enable withdrawal permissions on an execution key, and always restrict your API key to your machine's static IP where possible.

## Execution & Webhook Hardening

1. **Live vs. Demo Key Cross-Verification**: Before saving an exchange API key, LuxBot probes the selected venue and cross-checks the opposite venue so a Live key cannot be accidentally attached to Demo mode (or vice versa).
2. **Webhook Signature Verification**: When `webhook_secret` is configured, incoming `POST /webhook` requests must pass constant-time `HMAC-SHA256` signature verification (`sha256=<hex>`) or `Authorization: Bearer <secret>` validation before JSON parsing. By default, the webhook server binds strictly to loopback (`127.0.0.1`).
3. **SL-First Order Invariant**: After an entry fills, LuxBot places the exchange-native `STOP_MARKET` (`closePosition=true`) order **before** placing `TAKE_PROFIT_MARKET`. If Stop-Loss placement fails after retries (and is not an immediate `-2021` trigger), LuxBot immediately flattens the unprotected position via reduce-only Market order and disarms execution.
4. **Entry Slippage Guard (`LIMIT IOC`)**: When `max_slippage_pct > 0`, entries are submitted as `LIMIT` with `timeInForce=IOC` capped at the maximum allowed deviation from the signal's reference entry price.
5. **Circuit Breaker**: Three consecutive exchange entry rejections automatically disarm execution to prevent API rate-limit bans.

## Reporting a Vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/LuxBot-CEX/LuxBot/security/advisories) rather than opening a public issue with exploit details.
