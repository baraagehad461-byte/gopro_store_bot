# Hosting, Environment & Deployment Guide

## 1. Environment Variables

Configure these environment variables on your hosting platform (never commit them to Git):

| Variable | Required | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `BOT_TOKEN` | Yes (prod) | existing fallback | Telegram Bot API token |
| `ADMIN_ID` | Yes (prod) | existing fallback | Primary owner Telegram ID |
| `GOPRO_ENCRYPTION_KEY` | **Strongly Recommended** | ephemeral warning | Master key for encrypting external supplier secrets in `gopro_extensions.sqlite3` |
| `GOPRO_API_KEY_PEPPER` | Recommended | empty | Extra server-side pepper mixed into API key hashes |
| `GOPRO_REQUIRE_HTTPS` | Recommended (`1` in prod) | `0` | Enforce HTTPS (`X-Forwarded-Proto: https`) on `/api/v1/*` |
| `GOPRO_ALLOW_LOCAL_HTTP` | `0` in prod | `0` | Allow `http://127.0.0.1` / `localhost` ONLY for local automated tests |
| `GOPRO_TIMEZONE` | Optional | `Africa/Cairo` | Reporting timezone for bot analytics |
| `GOPRO_EXTENSIONS_DB_PATH` | Optional | `./gopro_extensions.sqlite3` | Path to new extension SQLite database |
| `PORT` | Optional | `5000` | Port bound by `keep_alive.py` Flask server |

## 2. Persistent Volume Requirements

Mount persistent disk storage for:
- Protected existing files (`store_data.json`, `admins.json`, `resellers.json`, `coupons.json`, `user_roles.json`, `shop_bot.sqlite3`)
- New extension database (`gopro_extensions.sqlite3` and its `-wal` / `-shm` sidecars)

## 3. Reverse Proxy & HTTPS

- Expose `keep_alive.py` behind a TLS reverse proxy (Nginx / Caddy / Cloud Platform TLS) forwarding `X-Forwarded-Proto: https`.
- Set `GOPRO_REQUIRE_HTTPS=1` in production so `/api/v1/*` refuses unencrypted HTTP traffic.

## 4. Dependencies

Install dependencies from `requirements.txt`:
```bash
pip install -r requirements.txt
```
