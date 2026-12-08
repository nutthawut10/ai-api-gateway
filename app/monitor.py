import asyncio
import os
import shutil
import socket
import time
from typing import Any

import httpx

from app.config import APP_NAME, MYSQL_HOST, MYSQL_PORT
from app.database import get_all_settings, now_str


def collect_host_metrics() -> dict[str, Any]:
    """Read Linux host CPU load, RAM, Disk, and Uptime cleanly without extra pip deps."""
    cpu_count = os.cpu_count() or 1
    load_1m, load_5m, load_15m = 0.0, 0.0, 0.0
    cpu_percent = 0.0
    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as f:
            parts = f.read().split()
            load_1m = round(float(parts[0]), 2)
            load_5m = round(float(parts[1]), 2)
            load_15m = round(float(parts[2]), 2)
            cpu_percent = round(min(100.0, (load_1m / max(cpu_count, 1)) * 100.0), 1)
    except Exception:
        pass

    ram_total_mb = 0.0
    ram_used_mb = 0.0
    ram_percent = 0.0
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    num = v.strip().split()[0]
                    if num.isdigit():
                        meminfo[k.strip()] = int(num)  # kB
        total_kb = meminfo.get("MemTotal", 0)
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        if total_kb > 0:
            ram_total_mb = round(total_kb / 1024.0, 1)
            ram_used_mb = round(used_kb / 1024.0, 1)
            ram_percent = round((used_kb / total_kb) * 100.0, 1)
    except Exception:
        pass

    disk_total_gb = 0.0
    disk_used_gb = 0.0
    disk_percent = 0.0
    try:
        du = shutil.disk_usage("/")
        disk_total_gb = round(du.total / (1024 ** 3), 2)
        disk_used_gb = round(du.used / (1024 ** 3), 2)
        disk_percent = round((du.used / max(du.total, 1)) * 100.0, 1)
    except Exception:
        pass

    uptime_seconds = 0
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            uptime_seconds = int(float(f.read().split()[0]))
    except Exception:
        pass

    return {
        "hostname": socket.gethostname(),
        "cpu_cores": cpu_count,
        "load_1m": load_1m,
        "load_5m": load_5m,
        "load_15m": load_15m,
        "cpu_percent": cpu_percent,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "ram_percent": ram_percent,
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "disk_percent": disk_percent,
        "uptime_seconds": uptime_seconds,
    }


async def _check_http_service(client: httpx.AsyncClient, name: str, url: str, category: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        resp = await client.get(url, timeout=5.0, follow_redirects=True)
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        is_up = 200 <= resp.status_code < 400
        return {
            "name": name,
            "url": url,
            "category": category,
            "status": "UP" if is_up else "DEGRADED",
            "http_status": resp.status_code,
            "latency_ms": latency,
        }
    except Exception as e:
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "name": name,
            "url": url,
            "category": category,
            "status": "DOWN",
            "http_status": 0,
            "latency_ms": latency,
            "error": str(e)[:160],
        }


def _check_tcp_port(host: str, port: int, name: str, category: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=3.0):
            latency = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "name": name,
            "url": f"{host}:{port}",
            "category": category,
            "status": "UP",
            "http_status": 200,
            "latency_ms": latency,
        }
    except Exception as e:
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "name": name,
            "url": f"{host}:{port}",
            "category": category,
            "status": "DOWN",
            "http_status": 0,
            "latency_ms": latency,
            "error": str(e)[:160],
        }


async def check_apps_health() -> dict[str, Any]:
    """Check live health & latency of production services + host server metrics."""
    targets = [
        ("nutthawut.dev", "https://nutthawut.dev/api/health", "web"),
        ("ai.nutthawut.dev", "https://ai.nutthawut.dev/api/health", "gateway"),
        ("db.nutthawut.dev", "https://db.nutthawut.dev/api/health", "database-studio"),
    ]
    async with httpx.AsyncClient(verify=True) as client:
        http_results = await asyncio.gather(
            *[_check_http_service(client, name, url, cat) for name, url, cat in targets]
        )
    mariadb_res = await asyncio.to_thread(_check_tcp_port, MYSQL_HOST, MYSQL_PORT, "MariaDB 3306", "database")
    host_metrics = await asyncio.to_thread(collect_host_metrics)
    apps = list(http_results) + [mariadb_res]
    return {
        "apps": apps,
        "host": host_metrics,
        "checked_at": now_str(),
    }


async def send_alert_webhook(
    title: str,
    message: str,
    severity: str = "warning",
    override_url: str = "",
    override_type: str = "",
) -> dict[str, Any]:
    settings = get_all_settings()
    url = (override_url or settings.get("alert_webhook_url") or "").strip()
    wtype = (override_type or settings.get("alert_webhook_type") or "discord").strip().lower()
    if not url:
        return {"ok": False, "detail": "ยังไม่ได้ตั้งค่า Alert Webhook URL"}

    color_map = {"critical": 0xFF453A, "warning": 0xFF9F0A, "info": 0x0A84FF, "ok": 0x30D158}
    text = f"[{APP_NAME}] {title}\n{message}\nTime: {now_str()} (+07)"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if wtype == "discord":
                payload = {
                    "embeds": [
                        {
                            "title": title,
                            "description": message,
                            "color": color_map.get(severity, 0x0A84FF),
                            "footer": {"text": f"{APP_NAME} • {now_str()} (+07)"},
                        }
                    ]
                }
                resp = await client.post(url, json=payload)
            elif wtype == "telegram":
                resp = await client.post(url, json={"text": text})
            elif wtype == "line":
                resp = await client.post(url, json={"text": text, "message": text})
            else:
                resp = await client.post(url, json={"title": title, "message": message, "severity": severity, "timestamp": now_str()})
        return {"ok": 200 <= resp.status_code < 300, "status_code": resp.status_code}
    except Exception as e:
        return {"ok": False, "detail": str(e)}
