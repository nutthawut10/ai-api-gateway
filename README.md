# AI API Gateway & App Monitor (SRS v1.1)

Production-grade **OpenAI-compatible AI API Gateway**, **Google Colab GPU Node Orchestrator**, and **Server & App Monitor** built with **FastAPI**, **MariaDB/MySQL** (with transparent SQLite fallback), and an **iOS Liquid Glass** dashboard.

## Features

- **OpenAI-Compatible AI Proxy (`/v1/chat/completions`, `/v1/models`) & OCR (`/v1/ocr/extract`)**: Supports streaming SSE, non-streaming JSON, load balancing (`least_latency` / `round_robin`), automatic node failover, and optional Gemini fallback.
- **Colab GPU Node Orchestrator**: One-Click Colab Worker snippet with Cloudflare Quick Tunnel (`cloudflared`), live GPU/VRAM telemetry heartbeats (`/internal/nodes/heartbeat`), Maintenance Mode toggle, live Test Ping, and automatic `OFFLINE` watchdog (>60s silence).
- **API Key & Quota Management**: `sk-gw-...` SHA-256 hashed keys with granular scopes (`llm`, `ocr`), sliding-window RPM & RPD rate limiting, expiration, and instant revocation.
- **Built-in Server & App Monitor (`/api/monitor/apps`)**: Live health & latency probes for `nutthawut.dev`, `ai.nutthawut.dev`, `db.nutthawut.dev`, and MariaDB 3306, plus host CPU, RAM, Disk, and Uptime telemetry.
- **Alert Webhooks**: Discord, Telegram, and LINE alerts on Colab node disconnect or GPU VRAM > 90%.

## Quick Start (Local)

```bash
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8002 --workers 1
```

## Production Environment Variables

```env
AIGW_STORAGE=mysql
AIGW_MYSQL_HOST=127.0.0.1
AIGW_MYSQL_PORT=3306
AIGW_MYSQL_USER=aigw_app
AIGW_MYSQL_PASSWORD=your_strong_password
AIGW_MYSQL_DB=ai_gateway_db
AIGW_PUBLIC_URL=https://ai.nutthawut.dev
AIGW_COOKIE_SECURE=true
```
