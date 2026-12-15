import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Optional
import uuid

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field

from app.config import (
    APP_NAME,
    APP_VERSION,
    BASE_DIR,
    COOKIE_NAME,
    COOKIE_SECURE,
    JWT_EXPIRE_HOURS,
    LOCKOUT_MINUTES,
    MAX_LOGIN_ATTEMPTS,
    PUBLIC_GATEWAY_URL,
    STORAGE_DB_NAME,
    STORAGE_ENGINE,
)
from app.ws_bridge import node_ws_registry
from app.database import (
    APP_TZ,
    db_session,
    get_all_settings,
    get_setting,
    init_db,
    now_dt,
    now_str,
    rows_to_dicts,
    set_setting,
)
from app.deps import get_client_ip, get_current_user, require_admin, resolve_gateway_caller
from app.monitor import check_apps_health, send_alert_webhook
from app.proxy import (
    call_gemini_fallback,
    generate_colab_notebook_json,
    generate_colab_worker_snippet,
    log_gateway_request,
    select_online_nodes,
    stream_colab_chat,
)
from app.security import (
    create_access_token,
    generate_api_key,
    generate_node_secret,
    hash_password,
    hash_token,
    rate_limiter,
    validate_password_strength,
    verify_password,
)

logger = logging.getLogger("ai_gateway")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

_APP_STARTED_AT = time.monotonic()
_VRAM_ALERT_COOLDOWN: dict[int, float] = {}
_NODE_LAST_ACTIVITY: dict[int, float] = {}
_NODE_ACTIVITY_DB_SYNC: dict[int, float] = {}
_NODE_WAKE_COOLDOWN: dict[int, float] = {}
_GROQ_LAST_RL: dict[str, Any] = {}

init_db()


def _record_node_activity(node_id: Optional[int]) -> None:
    if not node_id:
        return
    nid = int(node_id)
    now_m = time.monotonic()
    _NODE_LAST_ACTIVITY[nid] = now_m
    if now_m - _NODE_ACTIVITY_DB_SYNC.get(nid, 0.0) >= 30.0:
        _NODE_ACTIVITY_DB_SYNC[nid] = now_m
        try:
            set_setting(f"node_last_active_{nid}", now_str())
            set_setting(f"node_sleep_{nid}", "")
        except Exception:
            pass


def _is_node_busy_with_whisper(node_id: int) -> bool:
    for j in _ACTIVE_WHISPER_JOBS.values():
        if j.get("status") == "running" and int(j.get("node_id") or 0) == node_id:
            return True
    return False


async def _sleep_colab_node(node: dict[str, Any], reason: str = "idle_timeout") -> dict[str, Any]:
    nid = int(node["id"])
    ws_online = node_ws_registry.is_online(nid)
    with db_session() as conn:
        conn.execute("UPDATE colab_nodes SET status='OFFLINE' WHERE id=?", (nid,))
    set_setting(f"node_sleep_{nid}", json.dumps({"reason": reason, "at": now_str()}, ensure_ascii=False))
    set_setting(f"node_sleep_block_until_{nid}", str(int(time.time()) + 120))
    set_setting(f"node_wake_status_{nid}", "")
    set_setting(f"node_wake_detail_{nid}", "")
    stopped_remote = False
    if ws_online:
        try:
            if str(node.get("node_type") or "colab") != "local":
                await node_ws_registry.call(
                    nid,
                    "exec_cmd",
                    {"command": "nohup sh -c 'sleep 1; pkill -f \"ollama serve\" 2>/dev/null || true; pkill -9 -f \"colab_kernel_launcher\" 2>/dev/null || true; pkill -9 -f \"ipykernel_launcher\" 2>/dev/null || true' >/dev/null 2>&1 &"},
                    timeout=6.0,
                )
                stopped_remote = True
        except Exception as e:
            logger.warning("Colab sleep exec_cmd error for node %s: %s", nid, e)
        try:
            await node_ws_registry.disconnect(nid)
        except Exception as e:
            logger.warning("Colab disconnect error for node %s: %s", nid, e)
    await send_alert_webhook(
        title=f"Colab Auto-Sleep: {node['node_name']}",
        message=f"สั่งพัก/ปิดเครื่อง `{node['node_name']}` ({reason}) — {'ตัดการเชื่อมต่อและหยุด Colab แล้ว' if stopped_remote else 'เปลี่ยนสถานะเป็นพักเครื่องแล้ว'}",
        severity="info",
    )
    return {"ok": True, "node_id": nid, "status": "SLEEPING", "reason": reason, "stopped_remote": stopped_remote}


async def _trigger_colab_auto_wake(reason: str = "api_request", target_node_id: Optional[int] = None, force: bool = False) -> dict[str, Any]:
    auto_wake = get_setting("auto_wake_enabled", "true").lower() == "true"
    if not force and not auto_wake:
        return {"triggered": False, "reason": "auto_wake_disabled"}

    with db_session() as conn:
        if target_node_id:
            rows = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (target_node_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM colab_nodes WHERE COALESCE(node_type, 'colab') != 'local' AND status != 'MAINTENANCE' ORDER BY priority ASC, id ASC"
            ).fetchall()
    if not rows:
        return {"triggered": False, "reason": "no_colab_node"}

    target = None
    for r in rows:
        d = dict(r)
        if not node_ws_registry.is_online(int(d["id"])):
            target = d
            break
    if not target:
        return {"triggered": False, "reason": "already_online"}

    nid = int(target["id"])
    now_m = time.monotonic()
    if not force and (now_m - _NODE_WAKE_COOLDOWN.get(nid, 0.0)) < 120.0:
        return {"triggered": False, "reason": "cooldown", "node_name": target["node_name"]}
    _NODE_WAKE_COOLDOWN[nid] = now_m
    set_setting(f"node_last_wake_{nid}", now_str())

    colab_url = str(target.get("colab_notebook_url") or "").strip()
    wake_url = colab_url
    if wake_url and wake_url.startswith("http") and "ai_wake=" not in wake_url:
        wake_url = f"{wake_url}#ai_wake=1" if "#" not in wake_url else f"{wake_url}&ai_wake=1"
    webhook_url = get_setting("auto_wake_webhook_url", "").strip()
    via_local = get_setting("auto_wake_via_local_pc", "true").lower() == "true"
    dispatched: list[str] = []
    errors: list[str] = []

    if webhook_url:
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                await client.post(
                    webhook_url,
                    json={
                        "event": "wake_colab",
                        "node_id": nid,
                        "node_name": target["node_name"],
                        "colab_url": wake_url,
                        "google_account": target.get("google_account") or "",
                        "reason": reason,
                    },
                )
            dispatched.append("webhook")
        except Exception as e:
            logger.warning("Colab wake webhook error: %s", e)
            errors.append(f"webhook: {e}")

    if via_local and wake_url and wake_url.startswith("http"):
        with db_session() as conn:
            local_rows = conn.execute(
                "SELECT id, node_name FROM colab_nodes WHERE node_type='local' AND status='ONLINE' ORDER BY priority ASC"
            ).fetchall()
        if not local_rows:
            errors.append("local_pc: ไม่พบเครื่อง Local PC ที่ออนไลน์")
        for lr in local_rows:
            lid = int(lr["id"])
            if node_ws_registry.is_online(lid):
                try:
                    safe_url = wake_url.replace('"', "").replace("'", "")
                    cmd = f'powershell -NoProfile -Command "Start-Process \'{safe_url}\'"'
                    await node_ws_registry.call(lid, "exec_cmd", {"command": cmd}, timeout=8.0)
                    dispatched.append(f"local_pc:{lr['node_name']}")
                    break
                except Exception as e:
                    logger.warning("Colab wake via local_pc %s failed: %s", lr["node_name"], e)
                    errors.append(f"local_pc:{lr['node_name']}: {e}")
    elif via_local and not wake_url:
        errors.append("ยังไม่ได้ตั้งค่า Colab Notebook URL")

    wake_status = "waking" if dispatched else "failed"
    wake_detail = (
        f"ส่งคำสั่งเปิด Colab ผ่าน {', '.join(dispatched)}"
        if dispatched
        else ("; ".join(errors) or "ไม่มีช่องทางปลุก Colab (Local PC ออฟไลน์ และไม่ได้ตั้ง Webhook)")
    )
    set_setting(f"node_wake_status_{nid}", wake_status)
    set_setting(f"node_wake_detail_{nid}", wake_detail[:300])

    await send_alert_webhook(
        title=f"Colab Auto-Wake: {target['node_name']}",
        message=f"มีคำขอใช้งานจริง ({reason}) — {wake_detail}",
        severity="info" if dispatched else "warning",
    )
    return {
        "triggered": bool(dispatched),
        "node_id": nid,
        "node_name": target["node_name"],
        "dispatched": dispatched,
        "errors": errors,
        "wake_status": wake_status,
        "wake_detail": wake_detail,
        "colab_url": wake_url,
    }


async def _check_and_sleep_idle_colab_nodes() -> list[dict[str, Any]]:
    enabled = get_setting("auto_idle_shutdown_enabled", "true").lower() == "true"
    if not enabled:
        return []
    try:
        idle_limit_min = max(5, int(get_setting("auto_idle_shutdown_minutes", "20") or 20))
    except Exception:
        idle_limit_min = 20

    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM colab_nodes WHERE COALESCE(node_type, 'colab') != 'local' AND status='ONLINE'"
        ).fetchall()

    now_m = time.monotonic()
    slept: list[dict[str, Any]] = []
    for r in rows:
        node = dict(r)
        nid = int(node["id"])
        if not node_ws_registry.is_online(nid):
            continue
        if _is_node_busy_with_whisper(nid):
            continue
        last_act = _NODE_LAST_ACTIVITY.get(nid)
        if last_act is None:
            _NODE_LAST_ACTIVITY[nid] = now_m
            continue
        idle_sec = now_m - last_act
        if idle_sec >= idle_limit_min * 60:
            slept.append(await _sleep_colab_node(node, reason=f"idle_{int(idle_sec // 60)}m"))
    return slept


def _mark_stale_nodes_offline() -> list[dict[str, Any]]:
    cutoff = (now_dt() - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    went_offline: list[dict[str, Any]] = []
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, node_name, last_heartbeat_at
            FROM colab_nodes
            WHERE status='ONLINE' AND (last_heartbeat_at IS NULL OR last_heartbeat_at < ?)
            """,
            (cutoff,),
        ).fetchall()
        for r in rows:
            if node_ws_registry.is_online(int(r["id"])):
                continue
            went_offline.append(dict(r))
            conn.execute("UPDATE colab_nodes SET status='OFFLINE' WHERE id=?", (r["id"],))
    return went_offline


def _prune_old_records() -> None:
    try:
        days = max(1, int(get_setting("retention_days", "30") or "30"))
    except Exception:
        days = 30
    cutoff = (now_dt() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        conn.execute("DELETE FROM request_logs WHERE created_at < ?", (cutoff,))
        conn.execute("DELETE FROM node_metrics_history WHERE recorded_at < ?", (cutoff,))


async def _background_watchdog_loop() -> None:
    cycle = 0
    await asyncio.sleep(10)
    while True:
        try:
            dropped = await asyncio.to_thread(_mark_stale_nodes_offline)
            for node in dropped:
                await send_alert_webhook(
                    title=f"Colab Node OFFLINE: {node['node_name']}",
                    message=f"Node `{node['node_name']}` ไม่ส่ง Heartbeat เกิน 60 วินาที (ล่าสุด: {node.get('last_heartbeat_at') or '-'})",
                    severity="critical",
                )
            await _check_and_sleep_idle_colab_nodes()
            cycle += 1
            if cycle % 120 == 0:
                await asyncio.to_thread(_prune_old_records)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.debug("Watchdog loop error", exc_info=True)
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_background_watchdog_loop())
    logger.info("%s started (storage=%s db=%s)", APP_NAME, STORAGE_ENGINE, STORAGE_DB_NAME)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    request.state.request_id = req_id
    t0 = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled error req_id=%s %s %s", req_id, request.method, request.url.path)
        response = JSONResponse(
            status_code=500,
            content={"detail": "เกิดข้อผิดพลาดภายในระบบ กรุณาลองใหม่อีกครั้ง", "error_id": req_id},
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    response.headers["X-Request-ID"] = req_id
    response.headers["X-Process-Time-Ms"] = str(elapsed_ms)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"

    path = request.url.path
    if path.startswith("/api/") or path.startswith("/v1/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    elif path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
    elif path == "/":
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    req_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    errors = [
        {"loc": ".".join(str(x) for x in err.get("loc", [])), "msg": err.get("msg", "Invalid value")}
        for err in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": "ข้อมูลคำขอไม่ถูกต้อง", "errors": errors, "error_id": req_id},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    req_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    logger.exception("Unhandled exception req_id=%s %s %s", req_id, request.method, request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "เกิดข้อผิดพลาดภายในระบบ กรุณาลองใหม่อีกครั้ง", "error_id": req_id},
    )


# ==================== Pydantic Schemas ====================
class RegisterIn(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    email: str = Field(..., min_length=5, max_length=120)
    full_name: str = Field("", max_length=120)
    password: str = Field(..., min_length=8, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


class AdminUserUpdateIn(BaseModel):
    role: Optional[str] = Field(None, pattern="^(admin|user)$")
    is_active: Optional[bool] = None
    full_name: Optional[str] = None
    reset_password: Optional[str] = None


class NodeCreateIn(BaseModel):
    node_name: str = Field(..., min_length=2, max_length=80)
    node_type: str = Field("colab", pattern="^(colab|local)$")
    google_account: str = Field("", max_length=160)
    colab_notebook_url: str = Field("", max_length=500)
    runtime_tier: str = Field("Free T4", max_length=64)
    daily_token_limit: int = Field(500000, ge=0, le=1000000000)
    priority: int = Field(10, ge=1, le=100)
    supported_models: str = Field("qwen2.5-7b,llama-3.1-8b,typhoon-ocr", max_length=500)


class NodeUpdateIn(BaseModel):
    status: Optional[str] = Field(None, pattern="^(ONLINE|OFFLINE|MAINTENANCE)$")
    node_type: Optional[str] = Field(None, pattern="^(colab|local)$")
    google_account: Optional[str] = Field(None, max_length=160)
    colab_notebook_url: Optional[str] = Field(None, max_length=500)
    runtime_tier: Optional[str] = Field(None, max_length=64)
    daily_token_limit: Optional[int] = Field(None, ge=0, le=1000000000)
    priority: Optional[int] = Field(None, ge=1, le=100)
    supported_models: Optional[str] = Field(None, max_length=500)


class NodePowerIn(BaseModel):
    action: str = Field(..., pattern="^(start|stop|sleep|wake|keepalive|restart_ollama|restart_runtime)$")


class FleetPolicyIn(BaseModel):
    auto_failover_enabled: Optional[bool] = None
    auto_rotate_minutes: Optional[int] = Field(None, ge=10, le=360)
    lb_strategy: Optional[str] = Field(None, pattern="^(least_latency|round_robin)$")
    auto_idle_shutdown_enabled: Optional[bool] = None
    auto_idle_shutdown_minutes: Optional[int] = Field(None, ge=5, le=240)
    auto_wake_enabled: Optional[bool] = None
    auto_wake_via_local_pc: Optional[bool] = None
    auto_wake_webhook_url: Optional[str] = Field(None, max_length=400)


class NodeModelActionIn(BaseModel):
    model: str = Field(..., min_length=1, max_length=120)


class NodeExecIn(BaseModel):
    command: str = Field(..., min_length=1, max_length=1000)


class NodeFileListIn(BaseModel):
    path: str = Field("", max_length=500)


class NodeFileReadIn(BaseModel):
    path: str = Field(..., min_length=1, max_length=500)


class NodeHeartbeatIn(BaseModel):
    node_secret: Optional[str] = None
    tunnel_url: str = Field("", max_length=255)
    gpu_name: str = Field("", max_length=120)
    vram_used_mb: int = Field(0, ge=0)
    vram_total_mb: int = Field(0, ge=0)
    supported_models: str = Field("", max_length=500)
    uptime_seconds: int = Field(0, ge=0)
    node_type: Optional[str] = None
    google_account: Optional[str] = None
    os_user: Optional[str] = None
    hostname: Optional[str] = None


class ApiKeyCreateIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    scopes: str = Field("llm,ocr", pattern="^(llm,ocr|ocr,llm|llm|ocr)$")
    rpm_limit: int = Field(60, ge=1, le=10000)
    rpd_limit: int = Field(1000, ge=1, le=1000000)
    daily_token_limit: int = Field(200000, ge=0, le=1000000000)
    allowed_models: str = Field("*", max_length=500)
    target_preference: str = Field("auto", pattern="^(auto|local|colab)$")
    allowed_ips: str = Field("", max_length=500)
    allowed_origins: str = Field("*", max_length=500)
    expires_days: Optional[int] = Field(90, ge=1, le=3650)


class ApiKeyUpdateIn(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    scopes: Optional[str] = Field(None, pattern="^(llm,ocr|ocr,llm|llm|ocr)$")
    rpm_limit: Optional[int] = Field(None, ge=1, le=10000)
    rpd_limit: Optional[int] = Field(None, ge=1, le=1000000)
    daily_token_limit: Optional[int] = Field(None, ge=0, le=1000000000)
    allowed_models: Optional[str] = Field(None, max_length=500)
    target_preference: Optional[str] = Field(None, pattern="^(auto|local|colab)$")
    allowed_ips: Optional[str] = Field(None, max_length=500)
    allowed_origins: Optional[str] = Field(None, max_length=500)
    is_active: Optional[bool] = None


class SettingsUpdateIn(BaseModel):
    lb_strategy: Optional[str] = Field(None, pattern="^(least_latency|round_robin)$")
    alert_webhook_url: Optional[str] = None
    alert_webhook_type: Optional[str] = Field(None, pattern="^(discord|telegram|line|generic)$")
    fallback_enabled: Optional[bool] = None
    fallback_provider: Optional[str] = None
    fallback_api_key: Optional[str] = None
    retention_days: Optional[int] = Field(None, ge=1, le=365)
    groq_api_key: Optional[str] = None
    groq_enabled: Optional[Any] = None
    groq_llm_model: Optional[str] = None
    groq_whisper_model: Optional[str] = None
    llm_provider: Optional[str] = None
    whisper_provider: Optional[str] = None


class TestGroqIn(BaseModel):
    groq_api_key: Optional[str] = None
    groq_llm_model: Optional[str] = None


class TestWebhookIn(BaseModel):
    alert_webhook_url: Optional[str] = None
    alert_webhook_type: Optional[str] = None


# ==================== Health & App Monitor ====================
@app.get("/api/health")
@app.get("/health", include_in_schema=False)
def health_check():
    db_ok = False
    try:
        with db_session() as conn:
            conn.execute("SELECT 1").fetchone()
        db_ok = True
    except Exception:
        logger.exception("Health check failed on %s", STORAGE_ENGINE)

    payload = {
        "ok": db_ok,
        "status": "healthy" if db_ok else "unhealthy",
        "app": APP_NAME,
        "version": APP_VERSION,
        "uptime_seconds": int(time.monotonic() - _APP_STARTED_AT),
        "database": "ok" if db_ok else "error",
        "storage_engine": STORAGE_ENGINE,
        "storage_db": STORAGE_DB_NAME,
        "timestamp": now_str(),
    }
    if not db_ok:
        return JSONResponse(status_code=503, content=payload)
    return payload


def _parse_disk_info(disk_val: Any) -> tuple[float, float, float, str]:
    """Parse dict or `df -h /` string into (used_gb, total_gb, pct, raw_summary)."""
    if not disk_val:
        return 0.0, 0.0, 0.0, ""
    if isinstance(disk_val, dict):
        u = round(float(disk_val.get("used_gb") or 0), 1)
        t = round(float(disk_val.get("total_gb") or 0), 1)
        p = round(float(disk_val.get("percent") or (round((u / t) * 100, 1) if t > 0 else 0)), 1)
        return u, t, p, f"{u} / {t} GB ({p:.1f}%)"
    lines = [ln.strip() for ln in str(disk_val).splitlines() if ln.strip()]
    for ln in reversed(lines):
        # Unix df -h / line: /dev/root 113G 42G 71G 38% /
        parts = ln.split()
        if len(parts) >= 5 and parts[4].endswith("%"):
            try:
                pct = float(parts[4].rstrip("%"))
                def _to_gb(tok: str) -> float:
                    t = tok.upper()
                    if t.endswith("T"):
                        return round(float(t[:-1]) * 1024, 1)
                    if t.endswith("G"):
                        return round(float(t[:-1]), 1)
                    if t.endswith("M"):
                        return round(float(t[:-1]) / 1024, 2)
                    return round(float(re.sub(r"[^0-9.]", "", t) or 0), 1)
                total_gb = _to_gb(parts[1])
                used_gb = _to_gb(parts[2])
                return used_gb, total_gb, pct, f"{used_gb} / {total_gb} GB ({pct:.0f}%)"
            except Exception:
                pass
    return 0.0, 0.0, 0.0, lines[-1][:60] if lines else ""


@app.get("/api/monitor/apps")
async def monitor_apps(_: dict[str, Any] = Depends(get_current_user)):
    """Returns real-time status & hardware resources of the actual active AI compute server(s) (Colab GPU / Local Worker)."""
    _mark_stale_nodes_offline()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()

    servers: list[dict[str, Any]] = []
    primary: Optional[dict[str, Any]] = None

    for r in rows:
        n = _format_node_public(dict(r))
        nid = int(n["id"])
        live_info: dict[str, Any] = {}
        if n["ws_connected"]:
            try:
                live_info = await node_ws_registry.call(nid, "inspect_system", {}, timeout=4.5)
            except Exception:
                live_info = {}

        vram_used = int(live_info.get("vram_used_mb") if live_info.get("vram_used_mb") is not None else n["vram_used_mb"])
        vram_total = int(live_info.get("vram_total_mb") if live_info.get("vram_total_mb") is not None else n["vram_total_mb"])
        vram_pct = round((vram_used / vram_total) * 100.0, 1) if vram_total > 0 else 0.0

        ram_used = int(live_info.get("ram_used_mb") or 0)
        ram_total = int(live_info.get("ram_total_mb") or 0)
        ram_pct = round((ram_used / ram_total) * 100.0, 1) if ram_total > 0 else 0.0

        disk_used_gb, disk_total_gb, disk_pct, disk_summary = _parse_disk_info(live_info.get("disk_info"))

        entry = {
            "id": nid,
            "node_name": n["node_name"],
            "node_type": n["node_type"],
            "google_account": n["google_account"],
            "colab_notebook_url": n["colab_notebook_url"],
            "runtime_tier": n["runtime_tier"],
            "status": n["status"],
            "ws_connected": n["ws_connected"],
            "gpu_name": str(live_info.get("gpu_info") or n["gpu_name"] or "GPU").splitlines()[0][:80],
            "vram_used_mb": vram_used,
            "vram_total_mb": vram_total,
            "vram_percent": vram_pct,
            "cpu_cores": int(live_info.get("cpu_cores") or 0),
            "ram_used_mb": ram_used,
            "ram_total_mb": ram_total,
            "ram_percent": ram_pct,
            "disk_used_gb": disk_used_gb,
            "disk_total_gb": disk_total_gb,
            "disk_percent": disk_pct,
            "disk_summary": disk_summary,
            "hostname": str(live_info.get("hostname") or n["hostname"] or ""),
            "os_user": str(live_info.get("os_user") or n["os_user"] or ""),
            "os_info": str(live_info.get("os_info") or ""),
            "uptime_seconds": int(live_info.get("uptime_seconds") or n["uptime_seconds"] or 0),
            "latency_ms": n["latency_ms"],
            "supported_models": n["supported_models"],
            "ollama_ps": str(live_info.get("ollama_ps") or ""),
        }
        servers.append(entry)
        if primary is None and (entry["status"] == "ONLINE" or entry["ws_connected"]):
            primary = entry

    if primary is None and servers:
        primary = servers[0]

    return {
        "servers": servers,
        "primary": primary,
        "checked_at": now_str(),
    }


# ==================== Auth & Profile ====================
@app.post("/api/auth/register")
def register(payload: RegisterIn, request: Request):
    ip = get_client_ip(request)
    if not rate_limiter.check(f"reg:{ip}", limit=10, window_seconds=300):
        raise HTTPException(status_code=429, detail="สมัครสมาชิกถี่เกินไป กรุณารอสักครู่")

    uname = payload.username.strip().lower()
    if not re.match(r"^[a-z0-9_.-]{3,32}$", uname):
        raise HTTPException(status_code=400, detail="ชื่อผู้ใช้ต้องเป็นตัวอักษรภาษาอังกฤษ ตัวเลข หรือ _ . - (3-32 ตัว)")
    email = payload.email.strip().lower()
    if "@" not in email or "." not in email:
        raise HTTPException(status_code=400, detail="รูปแบบอีเมลไม่ถูกต้อง")
    pw_err = validate_password_strength(payload.password)
    if pw_err:
        raise HTTPException(status_code=400, detail=pw_err)

    with db_session() as conn:
        exists = conn.execute("SELECT id FROM users WHERE username=? OR email=?", (uname, email)).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="ชื่อผู้ใช้หรืออีเมลนี้ถูกใช้งานแล้ว")
        cur = conn.execute(
            """
            INSERT INTO users (username, email, full_name, password_hash, role, is_active, created_at)
            VALUES (?, ?, ?, ?, 'user', 1, ?)
            """,
            (uname, email, payload.full_name.strip(), hash_password(payload.password), now_str()),
        )
        uid = cur.lastrowid
    return {"ok": True, "id": uid, "message": "สมัครสมาชิกสำเร็จ สามารถเข้าสู่ระบบได้ทันที"}


@app.post("/api/auth/login")
def login(payload: LoginIn, request: Request, response: Response):
    ip = get_client_ip(request)
    if not rate_limiter.check(f"login:{ip}", limit=20, window_seconds=300):
        raise HTTPException(status_code=429, detail="พยายามเข้าสู่ระบบถี่เกินไป กรุณารอสักครู่")

    ident = payload.username.strip().lower()
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE lower(username)=? OR lower(email)=?",
            (ident, ident),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")

        user = dict(row)
        if user.get("locked_until"):
            locked_dt = datetime.strptime(user["locked_until"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=APP_TZ)
            if now_dt() < locked_dt:
                raise HTTPException(status_code=423, detail="บัญชีถูกล็อกชั่วคราวเนื่องจากใส่รหัสผ่านผิดหลายครั้ง")

        if not verify_password(payload.password, user["password_hash"]):
            attempts = int(user.get("failed_attempts") or 0) + 1
            locked_until = None
            if attempts >= MAX_LOGIN_ATTEMPTS:
                locked_until = (now_dt() + timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
                (attempts, locked_until, user["id"]),
            )
            raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")

        if not user.get("is_active"):
            raise HTTPException(status_code=403, detail="บัญชีนี้ถูกระงับการใช้งาน")

        conn.execute(
            "UPDATE users SET failed_attempts=0, locked_until=NULL, last_login=? WHERE id=?",
            (now_str(), user["id"]),
        )

    token = create_access_token(user["id"], user["username"], user["role"])
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=JWT_EXPIRE_HOURS * 3600,
        path="/",
    )
    return {
        "ok": True,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "email": user["email"],
            "full_name": user["full_name"],
            "role": user["role"],
            "is_active": bool(user["is_active"]),
        },
    }


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict[str, Any] = Depends(get_current_user)):
    return {"user": user}


@app.post("/api/auth/change-password")
def change_password(payload: ChangePasswordIn, user: dict[str, Any] = Depends(get_current_user)):
    pw_err = validate_password_strength(payload.new_password)
    if pw_err:
        raise HTTPException(status_code=400, detail=pw_err)
    with db_session() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
        if not row or not verify_password(payload.current_password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="รหัสผ่านเดิมไม่ถูกต้อง")
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(payload.new_password), user["id"]))
    return {"ok": True, "message": "เปลี่ยนรหัสผ่านเรียบร้อยแล้ว"}


# ==================== Monitor Dashboard & Logs ====================
def _format_node_public(r: dict[str, Any]) -> dict[str, Any]:
    v_used = int(r.get("vram_used_mb") or 0)
    v_total = int(r.get("vram_total_mb") or 0)
    v_pct = round((v_used / v_total) * 100.0, 1) if v_total > 0 else 0.0
    ntype = str(r.get("node_type") or "colab").lower()
    tier = str(r.get("runtime_tier") or ("Local PC" if ntype == "local" else "Free T4"))
    prio = int(r.get("priority") or 10)
    uptime_s = int(r.get("uptime_seconds") or 0)
    status_val = r.get("status") or "OFFLINE"
    ws_conn = node_ws_registry.is_online(int(r["id"]))

    # Colab session cutoff prediction (Free ~12h, Pro/Pro+ ~24h)
    max_session_min: Optional[int] = None
    remaining_min: Optional[int] = None
    session_pct = 0.0
    cutoff_risk = "safe"
    estimated_cutoff_at = ""
    if ntype == "colab":
        tier_l = tier.lower()
        max_session_min = 1440 if ("pro" in tier_l or "a100" in tier_l or "l4" in tier_l) else 720
        elapsed_min = max(0, uptime_s // 60)
        if status_val == "ONLINE" or ws_conn:
            remaining_min = max(0, max_session_min - elapsed_min)
            session_pct = round(min(100.0, (elapsed_min / max_session_min) * 100.0), 1)
            cutoff_dt = now_dt() + timedelta(minutes=remaining_min)
            estimated_cutoff_at = cutoff_dt.strftime("%H:%M (+07)")
            if remaining_min <= 45:
                cutoff_risk = "critical"
            elif remaining_min <= 120:
                cutoff_risk = "warning"
            else:
                cutoff_risk = "safe"
        else:
            cutoff_risk = "offline"

    nid = int(r["id"])
    sleep_raw = get_setting(f"node_sleep_{nid}", "") if status_val != "ONLINE" else ""
    sleep_info = {}
    if sleep_raw:
        try:
            sleep_info = json.loads(sleep_raw)
        except Exception:
            sleep_info = {"reason": "idle"}
    is_sleeping = bool(sleep_raw) and status_val == "OFFLINE"
    idle_limit_min = max(5, int(get_setting("auto_idle_shutdown_minutes", "20") or 20))
    last_act_m = _NODE_LAST_ACTIVITY.get(nid)
    idle_min = int((time.monotonic() - last_act_m) // 60) if (last_act_m is not None and status_val == "ONLINE") else 0

    return {
        "id": nid,
        "node_name": r["node_name"],
        "node_type": ntype,
        "role_tier": "PRIMARY" if prio <= 10 else "BACKUP",
        "google_account": str(r.get("google_account") or ""),
        "colab_notebook_url": str(r.get("colab_notebook_url") or ""),
        "runtime_tier": tier,
        "daily_token_limit": int(r.get("daily_token_limit") or 500000),
        "os_user": str(r.get("os_user") or ""),
        "hostname": str(r.get("hostname") or ""),
        "tunnel_url": r.get("tunnel_url") or "",
        "gpu_name": r.get("gpu_name") or "Awaiting Heartbeat",
        "vram_used_mb": v_used,
        "vram_total_mb": v_total,
        "vram_percent": v_pct,
        "supported_models": r.get("supported_models") or "",
        "status": status_val,
        "ws_connected": ws_conn,
        "priority": prio,
        "latency_ms": round(float(r.get("latency_ms") or 0), 1),
        "uptime_seconds": uptime_s,
        "max_session_minutes": max_session_min,
        "remaining_minutes": remaining_min,
        "session_percent": session_pct,
        "cutoff_risk": cutoff_risk,
        "estimated_cutoff_at": estimated_cutoff_at,
        "last_heartbeat_at": r.get("last_heartbeat_at"),
        "last_activity_at": get_setting(f"node_last_active_{nid}", "") or None,
        "last_wake_at": get_setting(f"node_last_wake_{nid}", "") or None,
        "wake_status": "" if ws_conn else (get_setting(f"node_wake_status_{nid}", "") or ""),
        "wake_detail": "" if ws_conn else (get_setting(f"node_wake_detail_{nid}", "") or ""),
        "is_sleeping": is_sleeping,
        "sleep_reason": sleep_info.get("reason") or "",
        "sleep_at": sleep_info.get("at") or "",
        "idle_minutes": idle_min,
        "idle_limit_minutes": idle_limit_min,
        "created_at": r.get("created_at"),
    }


@app.get("/api/dashboard/summary")
def dashboard_summary(
    range: str = Query("24h", pattern="^(1h|24h|7d)$"),
    user: dict[str, Any] = Depends(get_current_user),
):
    _mark_stale_nodes_offline()
    now = now_dt()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    if range == "1h":
        since = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        bucket_len = 16  # YYYY-MM-DD HH:MM
    elif range == "7d":
        since = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        bucket_len = 10  # YYYY-MM-DD
    else:
        since = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        bucket_len = 13  # YYYY-MM-DD HH

    with db_session() as conn:
        nodes_rows = conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()
        nodes = [_format_node_public(dict(r)) for r in nodes_rows]

        # Today KPIs
        if user["role"] == "admin":
            kpi_row = conn.execute(
                """
                SELECT COUNT(*) AS reqs,
                       SUM(CASE WHEN status_code >= 200 AND status_code < 400 THEN 1 ELSE 0 END) AS ok_reqs,
                       COALESCE(AVG(latency_ms), 0) AS avg_lat,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_tokens
                FROM request_logs
                WHERE created_at >= ?
                """,
                (today_start,),
            ).fetchone()
            range_logs = conn.execute(
                """
                SELECT rl.created_at, rl.status_code, rl.latency_ms, rl.model_name,
                       rl.prompt_tokens, rl.completion_tokens, k.name AS key_name
                FROM request_logs rl
                LEFT JOIN api_keys k ON k.id = rl.api_key_id
                WHERE rl.created_at >= ?
                ORDER BY rl.created_at ASC
                """,
                (since,),
            ).fetchall()
        else:
            kpi_row = conn.execute(
                """
                SELECT COUNT(*) AS reqs,
                       SUM(CASE WHEN status_code >= 200 AND status_code < 400 THEN 1 ELSE 0 END) AS ok_reqs,
                       COALESCE(AVG(latency_ms), 0) AS avg_lat,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_tokens
                FROM request_logs
                WHERE user_id=? AND created_at >= ?
                """,
                (user["id"], today_start),
            ).fetchone()
            range_logs = conn.execute(
                """
                SELECT rl.created_at, rl.status_code, rl.latency_ms, rl.model_name,
                       rl.prompt_tokens, rl.completion_tokens, k.name AS key_name
                FROM request_logs rl
                LEFT JOIN api_keys k ON k.id = rl.api_key_id
                WHERE rl.user_id=? AND rl.created_at >= ?
                ORDER BY rl.created_at ASC
                """,
                (user["id"], since),
            ).fetchall()

    kpi = dict(kpi_row) if kpi_row else {}
    reqs_today = int(kpi.get("reqs") or 0)
    ok_reqs = int(kpi.get("ok_reqs") or 0)
    success_rate = round((ok_reqs / reqs_today) * 100.0, 1) if reqs_today > 0 else 100.0
    active_nodes = sum(1 for n in nodes if n["status"] == "ONLINE")

    # Bucketed traffic series + usage by model & key
    buckets: dict[str, dict[str, Any]] = {}
    by_model: dict[str, int] = {}
    by_key: dict[str, int] = {}
    for lr in range_logs:
        d = dict(lr)
        ts = str(d.get("created_at") or "")
        bkey = ts[:bucket_len]
        if bkey not in buckets:
            buckets[bkey] = {"total": 0, "errors": 0, "lat_sum": 0.0}
        buckets[bkey]["total"] += 1
        sc = int(d.get("status_code") or 200)
        if sc >= 400:
            buckets[bkey]["errors"] += 1
        buckets[bkey]["lat_sum"] += float(d.get("latency_ms") or 0)

        mname = str(d.get("model_name") or "unknown")
        by_model[mname] = by_model.get(mname, 0) + 1
        kname = str(d.get("key_name") or "Playground")
        by_key[kname] = by_key.get(kname, 0) + 1

    traffic_series = []
    for bkey in sorted(buckets.keys()):
        b = buckets[bkey]
        label = bkey[-5:] if range == "1h" else (bkey[11:13] + ":00" if range == "24h" else bkey[5:])
        err_rate = round((b["errors"] / max(b["total"], 1)) * 100.0, 1)
        traffic_series.append(
            {
                "label": label,
                "bucket": bkey,
                "requests": b["total"],
                "errors": b["errors"],
                "error_rate": err_rate,
                "avg_latency_ms": round(b["lat_sum"] / max(b["total"], 1), 1),
            }
        )

    return {
        "range": range,
        "kpis": {
            "requests_today": reqs_today,
            "active_nodes": active_nodes,
            "total_nodes": len(nodes),
            "success_rate": success_rate,
            "avg_latency_ms": round(float(kpi.get("avg_lat") or 0), 1),
            "total_tokens": int(kpi.get("total_tokens") or 0),
        },
        "nodes": nodes,
        "traffic_series": traffic_series,
        "usage_by_model": [{"name": k, "count": v} for k, v in sorted(by_model.items(), key=lambda x: -x[1])[:8]],
        "usage_by_key": [{"name": k, "count": v} for k, v in sorted(by_key.items(), key=lambda x: -x[1])[:8]],
    }


@app.get("/api/dashboard/logs")
def dashboard_logs(
    limit: int = Query(50, ge=1, le=200),
    status_filter: str = Query("", alias="status"),
    endpoint: str = "",
    search: str = "",
    user: dict[str, Any] = Depends(get_current_user),
):
    where: list[str] = []
    params: list[Any] = []
    if user["role"] != "admin":
        where.append("rl.user_id = ?")
        params.append(user["id"])
    if status_filter == "ok":
        where.append("rl.status_code >= 200 AND rl.status_code < 400")
    elif status_filter == "error":
        where.append("rl.status_code >= 400")
    elif status_filter.isdigit():
        where.append("rl.status_code = ?")
        params.append(int(status_filter))
    if endpoint.strip():
        where.append("rl.endpoint LIKE ?")
        params.append(f"%{endpoint.strip()}%")
    if search.strip():
        q = f"%{search.strip()}%"
        where.append("(rl.model_name LIKE ? OR rl.request_preview LIKE ? OR rl.error_message LIKE ? OR k.name LIKE ?)")
        params.extend([q, q, q, q])

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    sql = f"""
        SELECT rl.id, rl.endpoint, rl.model_name, rl.status_code, rl.latency_ms,
               rl.prompt_tokens, rl.completion_tokens, rl.error_message, rl.client_ip, rl.created_at,
               k.name AS key_name, k.key_prefix, n.node_name
        FROM request_logs rl
        LEFT JOIN api_keys k ON k.id = rl.api_key_id
        LEFT JOIN colab_nodes n ON n.id = rl.node_id
        {where_sql}
        ORDER BY rl.id DESC
        LIMIT ?
    """
    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"logs": rows_to_dicts(rows)}


@app.get("/api/dashboard/logs/{log_id}")
def dashboard_log_detail(log_id: int, user: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT rl.*, k.name AS key_name, k.key_prefix, n.node_name, u.username
            FROM request_logs rl
            LEFT JOIN api_keys k ON k.id = rl.api_key_id
            LEFT JOIN colab_nodes n ON n.id = rl.node_id
            LEFT JOIN users u ON u.id = rl.user_id
            WHERE rl.id = ?
            """,
            (log_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Request Log ที่ระบุ")
    rec = dict(row)
    if user["role"] != "admin" and rec.get("user_id") != user["id"]:
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์ดู Log นี้")
    return {"log": rec}


# ==================== Colab Node Orchestrator ====================
@app.get("/api/nodes")
def list_nodes(_: dict[str, Any] = Depends(get_current_user)):
    _mark_stale_nodes_offline()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()
    return {"nodes": [_format_node_public(dict(r)) for r in rows]}


@app.get("/api/tokens/monitor")
def token_limit_monitor(user: dict[str, Any] = Depends(get_current_user)):
    _mark_stale_nodes_offline()
    now = now_dt()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    since_30d = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    since_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    with db_session() as conn:
        all_nodes = [dict(r) for r in conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()]
        node_type_map = {int(n["id"]): str(n.get("node_type") or "colab").lower() for n in all_nodes}

        # Per-node today & 30d usage
        node_today_rows = conn.execute(
            """
            SELECT node_id,
                   COUNT(*) AS reqs,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS toks
            FROM request_logs
            WHERE created_at >= ? AND node_id IS NOT NULL
            GROUP BY node_id
            """,
            (today_start,),
        ).fetchall()
        node_30d_rows = conn.execute(
            """
            SELECT node_id,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS toks
            FROM request_logs
            WHERE created_at >= ? AND node_id IS NOT NULL
            GROUP BY node_id
            """,
            (since_30d,),
        ).fetchall()

        # 24h hourly series split by local vs colab
        logs_24h = conn.execute(
            """
            SELECT node_id, (prompt_tokens + completion_tokens) AS toks, created_at
            FROM request_logs
            WHERE created_at >= ?
            ORDER BY created_at ASC
            """,
            (since_24h,),
        ).fetchall()

        # API keys usage today
        if user["role"] == "admin":
            key_rows = conn.execute("SELECT * FROM api_keys ORDER BY id DESC").fetchall()
        else:
            key_rows = conn.execute("SELECT * FROM api_keys WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
        key_usage_rows = conn.execute(
            """
            SELECT api_key_id,
                   COUNT(*) AS reqs,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS toks
            FROM request_logs
            WHERE created_at >= ? AND api_key_id IS NOT NULL
            GROUP BY api_key_id
            """,
            (today_start,),
        ).fetchall()

    n_today = {int(r["node_id"]): (int(r["toks"] or 0), int(r["reqs"] or 0)) for r in node_today_rows}
    n_30d = {int(r["node_id"]): int(r["toks"] or 0) for r in node_30d_rows}
    k_today = {int(r["api_key_id"]): (int(r["toks"] or 0), int(r["reqs"] or 0)) for r in key_usage_rows}

    def _build_group(gtype: str) -> dict[str, Any]:
        g_nodes = [n for n in all_nodes if str(n.get("node_type") or "colab").lower() == gtype]
        used_today = 0
        limit_today = 0
        used_30d = 0
        reqs_today = 0
        items = []
        for n in g_nodes:
            nid = int(n["id"])
            t_used, r_cnt = n_today.get(nid, (0, 0))
            t_30 = n_30d.get(nid, 0)
            lim = int(n.get("daily_token_limit") or 500000)
            used_today += t_used
            limit_today += lim
            used_30d += t_30
            reqs_today += r_cnt
            item: dict[str, Any] = {
                "id": nid,
                "node_name": n["node_name"],
                "status": n["status"],
                "ws_connected": node_ws_registry.is_online(nid),
                "used_today": t_used,
                "daily_token_limit": lim,
                "percent": round((t_used / lim) * 100.0, 1) if lim > 0 else 0.0,
            }
            if gtype == "colab":
                item["google_account"] = str(n.get("google_account") or "")
                item["runtime_tier"] = str(n.get("runtime_tier") or "Free T4")
            items.append(item)
        return {
            "used_today": used_today,
            "limit_today": limit_today,
            "percent": round((used_today / limit_today) * 100.0, 1) if limit_today > 0 else 0.0,
            "used_30d": used_30d,
            "requests_today": reqs_today,
            "nodes": items,
        }

    # Build 24h hourly buckets
    buckets: dict[str, dict[str, int]] = {}
    for h_offset in range(23, -1, -1):
        dt = now - timedelta(hours=h_offset)
        bkey = dt.strftime("%Y-%m-%d %H")
        buckets[bkey] = {"local_tokens": 0, "colab_tokens": 0}
    for lr in logs_24h:
        bkey = str(lr["created_at"] or "")[:13]
        if bkey not in buckets:
            continue
        toks = int(lr["toks"] or 0)
        nid = lr["node_id"]
        ntype = node_type_map.get(int(nid), "colab") if nid is not None else "colab"
        if ntype == "local":
            buckets[bkey]["local_tokens"] += toks
        else:
            buckets[bkey]["colab_tokens"] += toks

    hourly_series = [
        {"label": k[11:13] + ":00", "bucket": k, **v}
        for k, v in sorted(buckets.items())
    ]

    api_keys_out = []
    for kr in key_rows:
        kd = dict(kr)
        kid = int(kd["id"])
        toks, reqs = k_today.get(kid, (0, 0))
        api_keys_out.append(
            {
                "id": kid,
                "name": kd["name"],
                "key_prefix": kd["key_prefix"],
                "tokens_today": toks,
                "daily_token_limit": int(kd.get("daily_token_limit") or 200000),
                "requests_today": reqs,
                "rpd_limit": int(kd.get("rpd_limit") or 1000),
                "target_preference": str(kd.get("target_preference") or "auto"),
                "allowed_models": str(kd.get("allowed_models") or "*"),
                "is_active": bool(kd.get("is_active", 1)),
            }
        )

    return {
        "local": _build_group("local"),
        "colab": _build_group("colab"),
        "api_keys": api_keys_out,
        "hourly_series": hourly_series,
    }


@app.post("/api/nodes")
def create_node(payload: NodeCreateIn, request: Request, _: dict[str, Any] = Depends(require_admin)):
    raw_secret, secret_hash = generate_node_secret()
    name = payload.node_name.strip()
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM colab_nodes WHERE node_name=?", (name,)).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="ชื่อ Node นี้มีอยู่ในระบบแล้ว")
        cur = conn.execute(
            """
            INSERT INTO colab_nodes (
                node_name, node_secret_hash, node_type, google_account, colab_notebook_url,
                runtime_tier, daily_token_limit, supported_models, status, priority, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OFFLINE', ?, ?)
            """,
            (
                name,
                secret_hash,
                payload.node_type,
                payload.google_account.strip(),
                payload.colab_notebook_url.strip(),
                payload.runtime_tier.strip() or ("Local PC" if payload.node_type == "local" else "Free T4"),
                payload.daily_token_limit,
                payload.supported_models.strip(),
                payload.priority,
                now_str(),
            ),
        )
        nid = cur.lastrowid

    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "ai.nutthawut.dev"
    scheme = "https" if (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https") else "http"
    gw_url = f"{scheme}://{host}" if "nutthawut.dev" in host else PUBLIC_GATEWAY_URL
    snippet = generate_colab_worker_snippet(name, raw_secret, gateway_url=gw_url, google_account=payload.google_account.strip())
    return {"ok": True, "id": nid, "node_name": name, "node_secret": raw_secret, "colab_snippet": snippet}


@app.patch("/api/nodes/{node_id}")
def update_node(node_id: int, payload: NodeUpdateIn, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
        cur = dict(row)
        conn.execute(
            """
            UPDATE colab_nodes
            SET status=?, node_type=?, google_account=?, colab_notebook_url=?,
                runtime_tier=?, daily_token_limit=?, priority=?, supported_models=?
            WHERE id=?
            """,
            (
                payload.status if payload.status is not None else cur["status"],
                payload.node_type if payload.node_type is not None else (cur.get("node_type") or "colab"),
                payload.google_account.strip() if payload.google_account is not None else (cur.get("google_account") or ""),
                payload.colab_notebook_url.strip() if payload.colab_notebook_url is not None else (cur.get("colab_notebook_url") or ""),
                payload.runtime_tier.strip() if payload.runtime_tier is not None else (cur.get("runtime_tier") or "Free T4"),
                payload.daily_token_limit if payload.daily_token_limit is not None else int(cur.get("daily_token_limit") or 500000),
                payload.priority if payload.priority is not None else int(cur.get("priority") or 10),
                payload.supported_models.strip() if payload.supported_models is not None else (cur.get("supported_models") or ""),
                node_id,
            ),
        )
    return {"ok": True}


@app.delete("/api/nodes/{node_id}")
async def delete_node(node_id: int, _: dict[str, Any] = Depends(require_admin)):
    await node_ws_registry.disconnect(node_id)
    with db_session() as conn:
        conn.execute("DELETE FROM colab_nodes WHERE id=?", (node_id,))
    return {"ok": True}


@app.post("/api/nodes/{node_id}/ping")
async def ping_node(node_id: int, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
    node = dict(row)

    # Prefer live WebSocket bridge ping when connected
    if node_ws_registry.is_online(node_id):
        t0 = time.perf_counter()
        try:
            res = await node_ws_registry.call(node_id, "ping", {}, timeout=15.0)
            latency = round((time.perf_counter() - t0) * 1000.0, 1)
            models_csv = str((res or {}).get("supported_models") or node.get("supported_models") or "")
            with db_session() as conn:
                conn.execute(
                    "UPDATE colab_nodes SET latency_ms=?, supported_models=?, last_heartbeat_at=? WHERE id=?",
                    (latency, models_csv, now_str(), node_id),
                )
            return {"ok": True, "ws_online": True, "http_status": 200, "latency_ms": latency, "models": (res or {}).get("models", [])}
        except Exception as e:
            return {"ok": False, "ws_online": True, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1), "error": str(e)}

    tunnel_url = (node.get("tunnel_url") or "").strip().rstrip("/")
    if not tunnel_url or tunnel_url.startswith("ws://"):
        raise HTTPException(status_code=400, detail="Node นี้ยังไม่ได้เชื่อมต่อ (รอ Local Worker หรือ Colab ส่ง Heartbeat)")

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(f"{tunnel_url}/health")
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        ok = 200 <= resp.status_code < 400
        with db_session() as conn:
            conn.execute(
                "UPDATE colab_nodes SET latency_ms=?, status=? WHERE id=?",
                (latency, "ONLINE" if ok and node["status"] != "MAINTENANCE" else node["status"], node_id),
            )
        return {"ok": ok, "ws_online": False, "http_status": resp.status_code, "latency_ms": latency}
    except Exception as e:
        return {"ok": False, "ws_online": False, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1), "error": str(e)}


@app.post("/api/nodes/{node_id}/power")
async def node_power_control(node_id: int, payload: NodePowerIn, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
    node = dict(row)
    ws_online = node_ws_registry.is_online(node_id)

    if payload.action == "stop":
        with db_session() as conn:
            conn.execute("UPDATE colab_nodes SET status='MAINTENANCE' WHERE id=?", (node_id,))
        return {"ok": True, "action": "stop", "status": "MAINTENANCE", "message": f"หยุดรับงานบน {node['node_name']} แล้ว (ระบบจะสลับไปใช้ Backup อัตโนมัติ)"}

    if payload.action == "start":
        set_setting(f"node_sleep_{node_id}", "")
        set_setting(f"node_sleep_block_until_{node_id}", "")
        new_status = "ONLINE" if ws_online else "OFFLINE"
        with db_session() as conn:
            conn.execute("UPDATE colab_nodes SET status=? WHERE id=?", (new_status, node_id))
        warmed = False
        if ws_online:
            first_model = next((m.strip() for m in str(node.get("supported_models") or "").split(",") if m.strip()), "")
            if first_model:
                try:
                    await node_ws_registry.call(node_id, "warmup_model", {"model": first_model}, timeout=25.0)
                    warmed = True
                except Exception:
                    pass
        return {
            "ok": True,
            "action": "start",
            "status": new_status,
            "warmed": warmed,
            "message": f"เปิดรับงานบน {node['node_name']} แล้ว" if ws_online else f"ปลดโหมดหยุดชั่วคราวแล้ว (รอเปิด Worker บน {node['node_name']})",
        }

    if payload.action == "sleep":
        res = await _sleep_colab_node(node, reason="manual_sleep")
        return {
            **res,
            "action": "sleep",
            "message": f"พัก/ปิดเครื่อง {node['node_name']} แล้ว" + (" (หยุด Colab & ตัดการเชื่อมต่อแล้ว)" if res.get("stopped_remote") else " (รอปลุกอัตโนมัติเมื่อมีการใช้งาน)"),
        }

    if payload.action == "wake":
        set_setting(f"node_sleep_{node_id}", "")
        set_setting(f"node_sleep_block_until_{node_id}", "")
        res = await _trigger_colab_auto_wake(reason="manual_wake", target_node_id=node_id, force=True)
        return {
            "ok": bool(res.get("triggered")),
            "action": "wake",
            **res,
            "message": (
                f"ส่งคำสั่งปลุก {node['node_name']} แล้ว ({', '.join(res.get('dispatched') or [])}) — กำลังเปิด Colab พร้อม #ai_wake=1"
                if res.get("triggered")
                else f"ปลุก {node['node_name']} ไม่สำเร็จ: {res.get('wake_detail') or res.get('reason')}"
            ),
        }

    if payload.action == "restart_ollama":
        if not ws_online:
            raise HTTPException(status_code=400, detail="Node ออฟไลน์อยู่ ไม่สามารถรีสตาร์ท Ollama ได้")
        cmd = (
            "pkill -f 'ollama serve' 2>/dev/null || true; sleep 1; "
            "nohup ollama serve >/tmp/ollama.log 2>&1 & sleep 3; ollama list"
            if str(node.get("node_type") or "colab") != "local"
            else "ollama ps"
        )
        res = await node_ws_registry.call(node_id, "exec_cmd", {"command": cmd}, timeout=25.0)
        return {
            "ok": True,
            "action": "restart_ollama",
            "status": "ONLINE",
            "output": (res or {}).get("stdout", "")[:500],
            "message": f"รีสตาร์ท Ollama และล้าง VRAM บน {node['node_name']} เรียบร้อย",
        }

    if payload.action == "restart_runtime":
        # Immediately switch traffic away to standby/backup first (zero downtime failover!)
        with db_session() as conn:
            conn.execute("UPDATE colab_nodes SET status='OFFLINE' WHERE id=?", (node_id,))
        if ws_online:
            try:
                # Terminate Colab container runtime so Google Colab allocates a fresh VM on re-run
                kill_cmd = "nohup sh -c 'sleep 1; kill -9 1' >/dev/null 2>&1 &" if str(node.get("node_type") or "colab") != "local" else "echo local_restart_requested"
                await node_ws_registry.call(node_id, "exec_cmd", {"command": kill_cmd}, timeout=8.0)
            except Exception:
                pass
            await node_ws_registry.unregister(node_id)
        return {
            "ok": True,
            "action": "restart_runtime",
            "status": "OFFLINE",
            "colab_url": str(node.get("colab_notebook_url") or ""),
            "message": f"สั่งตัดและรีเซ็ตเครื่อง {node['node_name']} แล้ว ระบบสลับทราฟฟิกไปเครื่องสำรองให้อัตโนมัติ (กด 'เปิด Google Colab ↗' แล้ว Run all เพื่อรับเครื่องใหม่)",
        }

    # keepalive
    if not ws_online:
        raise HTTPException(status_code=400, detail="Node ออฟไลน์อยู่ ไม่สามารถส่ง Keep-Alive ได้")
    t0 = time.perf_counter()
    res = await node_ws_registry.call(node_id, "ping", {}, timeout=15.0)
    lat = round((time.perf_counter() - t0) * 1000.0, 1)
    with db_session() as conn:
        conn.execute("UPDATE colab_nodes SET last_heartbeat_at=?, latency_ms=? WHERE id=?", (now_str(), lat, node_id))
    return {"ok": True, "action": "keepalive", "latency_ms": lat, "models": (res or {}).get("supported_models", "")}


@app.post("/api/nodes/{node_id}/promote")
def promote_node_primary(node_id: int, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        target = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
        # Push current priority-1 nodes down to standby (priority 10) and promote target to priority 1
        conn.execute("UPDATE colab_nodes SET priority = 10 WHERE priority <= 5 AND id != ?", (node_id,))
        conn.execute("UPDATE colab_nodes SET priority = 1 WHERE id = ?", (node_id,))
    return {"ok": True, "message": f"สลับ {target['node_name']} เป็นเครื่องหลัก (PRIMARY #1) แล้ว"}


@app.get("/api/nodes/fleet-policy")
def get_fleet_policy(_: dict[str, Any] = Depends(get_current_user)):
    auto_failover = get_setting("auto_failover_enabled", "true").lower() == "true"
    auto_rotate_min = int(get_setting("auto_rotate_minutes", "60") or 60)
    lb_strategy = get_setting("lb_strategy", "least_latency")
    idle_enabled = get_setting("auto_idle_shutdown_enabled", "true").lower() == "true"
    idle_minutes = int(get_setting("auto_idle_shutdown_minutes", "20") or 20)
    wake_enabled = get_setting("auto_wake_enabled", "true").lower() == "true"
    wake_local = get_setting("auto_wake_via_local_pc", "true").lower() == "true"
    wake_webhook = get_setting("auto_wake_webhook_url", "")
    with db_session() as conn:
        rows = conn.execute("SELECT id, node_name, node_type, status, priority FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()
    chain = [
        {
            "id": r["id"],
            "node_name": r["node_name"],
            "node_type": r["node_type"],
            "status": "SLEEPING" if (r["status"] == "OFFLINE" and get_setting(f"node_sleep_{r['id']}", "")) else r["status"],
            "priority": r["priority"],
        }
        for r in rows
    ]
    return {
        "auto_failover_enabled": auto_failover,
        "auto_rotate_minutes": auto_rotate_min,
        "lb_strategy": lb_strategy,
        "auto_idle_shutdown_enabled": idle_enabled,
        "auto_idle_shutdown_minutes": idle_minutes,
        "auto_wake_enabled": wake_enabled,
        "auto_wake_via_local_pc": wake_local,
        "auto_wake_webhook_url": wake_webhook,
        "routing_chain": chain,
    }


@app.patch("/api/nodes/fleet-policy")
def update_fleet_policy(payload: FleetPolicyIn, _: dict[str, Any] = Depends(require_admin)):
    if payload.auto_failover_enabled is not None:
        set_setting("auto_failover_enabled", "true" if payload.auto_failover_enabled else "false")
    if payload.auto_rotate_minutes is not None:
        set_setting("auto_rotate_minutes", str(payload.auto_rotate_minutes))
    if payload.lb_strategy is not None:
        set_setting("lb_strategy", payload.lb_strategy)
    if payload.auto_idle_shutdown_enabled is not None:
        set_setting("auto_idle_shutdown_enabled", "true" if payload.auto_idle_shutdown_enabled else "false")
    if payload.auto_idle_shutdown_minutes is not None:
        set_setting("auto_idle_shutdown_minutes", str(payload.auto_idle_shutdown_minutes))
    if payload.auto_wake_enabled is not None:
        set_setting("auto_wake_enabled", "true" if payload.auto_wake_enabled else "false")
    if payload.auto_wake_via_local_pc is not None:
        set_setting("auto_wake_via_local_pc", "true" if payload.auto_wake_via_local_pc else "false")
    if payload.auto_wake_webhook_url is not None:
        set_setting("auto_wake_webhook_url", payload.auto_wake_webhook_url.strip())
    return {"ok": True}


@app.get("/api/nodes/{node_id}/models")
async def get_node_models(node_id: int, _: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
    node = dict(row)

    if node_ws_registry.is_online(node_id):
        try:
            res = await node_ws_registry.call(node_id, "list_models", {}, timeout=20.0)
            models = (res or {}).get("models", [])
            models_csv = str((res or {}).get("supported_models") or "")
            if models_csv:
                with db_session() as conn:
                    conn.execute("UPDATE colab_nodes SET supported_models=? WHERE id=?", (models_csv, node_id))
            return {"ok": True, "ws_online": True, "models": models}
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"ไม่สามารถดึงรายการโมเดลจาก Worker ได้: {e}")

    cached = [
        {"name": m.strip(), "size_gb": 0, "family": "", "parameter_size": "", "modified_at": ""}
        for m in str(node.get("supported_models") or "").split(",")
        if m.strip()
    ]
    return {"ok": True, "ws_online": False, "models": cached}


@app.post("/api/nodes/{node_id}/models/pull")
async def pull_node_model(node_id: int, payload: NodeModelActionIn, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        res = await node_ws_registry.call(node_id, "pull_model", {"model": payload.model.strip()}, timeout=600.0)
        models_csv = str((res or {}).get("supported_models") or "")
        if models_csv:
            with db_session() as conn:
                conn.execute("UPDATE colab_nodes SET supported_models=? WHERE id=?", (models_csv, node_id))
        return {
            "ok": True,
            "model": payload.model.strip(),
            "status": str((res or {}).get("status") or "success"),
            "models": (res or {}).get("models", []),
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ดาวน์โหลดโมเดลไม่สำเร็จ: {e}")


@app.delete("/api/nodes/{node_id}/models/{model_name:path}")
async def delete_node_model(node_id: int, model_name: str, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        res = await node_ws_registry.call(node_id, "delete_model", {"model": model_name.strip()}, timeout=30.0)
        models_csv = str((res or {}).get("supported_models") or "")
        with db_session() as conn:
            conn.execute("UPDATE colab_nodes SET supported_models=? WHERE id=?", (models_csv, node_id))
        return {"ok": True, "model": model_name.strip(), "models": (res or {}).get("models", [])}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ลบโมเดลไม่สำเร็จ: {e}")


@app.post("/api/nodes/{node_id}/models/warmup")
async def warmup_node_model(node_id: int, payload: NodeModelActionIn, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        res = await node_ws_registry.call(node_id, "warmup_model", {"model": payload.model.strip()}, timeout=120.0)
        return {"ok": True, "model": payload.model.strip(), "latency_ms": float((res or {}).get("latency_ms") or 0)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Warm-up โมเดลไม่สำเร็จ: {e}")


@app.get("/api/nodes/{node_id}/worker-script")
def download_local_worker_script(node_id: int, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT id, node_name FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
    script_path = BASE_DIR / "local-llm-worker.py"
    if not script_path.exists():
        raise HTTPException(status_code=404, detail="ไม่พบไฟล์ local-llm-worker.py บนเซิร์ฟเวอร์")
    content = script_path.read_text(encoding="utf-8")
    return PlainTextResponse(
        content=content,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="local-llm-worker.py"'},
    )


@app.get("/api/nodes/{node_id}/colab-notebook")
def download_colab_notebook(node_id: int, request: Request, _: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบ Node ที่ระบุ")
    node = dict(row)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(node["node_name"])).strip("-") or f"node-{node_id}"
    custom_nb = Path(__file__).resolve().parent.parent / "data" / f"{safe_name}.ipynb"
    if custom_nb.exists():
        return Response(
            content=custom_nb.read_text(encoding="utf-8"),
            media_type="application/x-ipynb+json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}.ipynb"'},
        )
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "ai.nutthawut.dev"
    scheme = "wss" if (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https") else "ws"
    ws_url = f"{scheme}://{host}/internal/nodes/ws" if "nutthawut.dev" in host else "wss://ai.nutthawut.dev/internal/nodes/ws"
    nb_json = generate_colab_notebook_json(
        node_name=node["node_name"],
        google_account=str(node.get("google_account") or ""),
        gateway_ws_url=ws_url,
    )
    return Response(
        content=nb_json,
        media_type="application/x-ipynb+json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="colab-{safe_name}.ipynb"'},
    )


@app.post("/api/nodes/{node_id}/files/list")
async def list_node_files(node_id: int, payload: NodeFileListIn, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        return await node_ws_registry.call(node_id, "list_files", {"path": payload.path}, timeout=20.0)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ไม่สามารถเปิดดูรายการไฟล์ได้: {e}")


@app.post("/api/nodes/{node_id}/files/read")
async def read_node_file(node_id: int, payload: NodeFileReadIn, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        return await node_ws_registry.call(node_id, "read_file", {"path": payload.path}, timeout=20.0)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ไม่สามารถอ่านไฟล์ได้: {e}")


@app.post("/api/nodes/{node_id}/inspect")
async def inspect_node_system(node_id: int, _: dict[str, Any] = Depends(require_admin)):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    try:
        res = await node_ws_registry.call(node_id, "inspect_system", {}, timeout=20.0)
        if isinstance(res, dict):
            with db_session() as conn:
                conn.execute(
                    "UPDATE colab_nodes SET os_user=?, hostname=? WHERE id=?",
                    (str(res.get("os_user") or "")[:100], str(res.get("hostname") or "")[:120], node_id),
                )
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ไม่สามารถตรวจสอบระบบเครื่องได้: {e}")


@app.post("/api/nodes/{node_id}/exec")
async def exec_node_command(
    node_id: int,
    payload: NodeExecIn,
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
):
    if not node_ws_registry.is_online(node_id):
        raise HTTPException(status_code=400, detail="Node นี้ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")
    ip = get_client_ip(request)
    try:
        res = await node_ws_registry.call(node_id, "exec_cmd", {"command": payload.command}, timeout=35.0)
        log_gateway_request(
            api_key_id=None,
            user_id=admin["id"],
            node_id=node_id,
            endpoint=f"/api/nodes/{node_id}/exec",
            model_name="remote-exec",
            status_code=200 if (res or {}).get("ok") else 400,
            latency_ms=float((res or {}).get("duration_ms") or 0),
            request_preview=payload.command[:500],
            response_preview=str((res or {}).get("stdout") or "")[:1000],
            error_message=str((res or {}).get("stderr") or "")[:500],
            client_ip=ip,
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ไม่สามารถรันคำสั่งได้: {e}")


@app.websocket("/internal/nodes/ws")
async def node_ws_endpoint(ws: WebSocket):
    secret = ws.query_params.get("secret", "").strip() or ws.headers.get("x-node-secret", "").strip()
    if not secret:
        await ws.close(code=4401, reason="Missing node secret")
        return

    shash = hash_token(secret)
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE node_secret_hash=?", (shash,)).fetchone()
    if not row:
        await ws.close(code=4403, reason="Invalid node secret")
        return

    node = dict(row)
    node_id = int(node["id"])
    # Reject rapid reconnects from a node that was just put to sleep/stopped
    try:
        block_until = int(float(get_setting(f"node_sleep_block_until_{node_id}", "0") or 0))
    except Exception:
        block_until = 0
    if block_until > time.time():
        await ws.close(code=4002, reason="Node is sleeping")
        return
    await ws.accept()
    await node_ws_registry.register(node_id, ws)
    _NODE_LAST_ACTIVITY[node_id] = time.monotonic()
    set_setting(f"node_sleep_{node_id}", "")
    set_setting(f"node_sleep_block_until_{node_id}", "")

    new_status = "MAINTENANCE" if node["status"] == "MAINTENANCE" else "ONLINE"
    with db_session() as conn:
        conn.execute(
            "UPDATE colab_nodes SET status=?, tunnel_url='ws://connected', last_heartbeat_at=? WHERE id=?",
            (new_status, now_str(), node_id),
        )

    async def _keepalive():
        while True:
            await asyncio.sleep(25)
            try:
                await ws.send_text(json.dumps({"type": "ping"}))
            except Exception:
                break

    ping_task = asyncio.create_task(_keepalive())
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "heartbeat":
                ts = now_str()
                v_used = int(msg.get("vram_used_mb") or 0)
                v_total = int(msg.get("vram_total_mb") or 0)
                v_pct = round((v_used / v_total) * 100.0, 1) if v_total > 0 else 0.0
                node_ws_registry.update_telemetry(
                    node_id,
                    {
                        "gpu_name": str(msg.get("gpu_name") or "")[:120],
                        "vram_used_mb": v_used,
                        "vram_total_mb": v_total,
                        "gpu_util_pct": int(float(msg["gpu_util_pct"])) if msg.get("gpu_util_pct") is not None else None,
                        "gpu_temp_c": int(float(msg["gpu_temp_c"])) if msg.get("gpu_temp_c") is not None else None,
                        "power_w": round(float(msg["power_w"]), 1) if msg.get("power_w") is not None else None,
                        "gpu_tier": str(msg.get("gpu_tier") or "")[:40] or None,
                        "active_stage": str(msg.get("active_stage") or "idle")[:60],
                        "worker_version": str(msg.get("worker_version") or "")[:60] or None,
                    },
                )
                with db_session() as conn:
                    cur_row = conn.execute("SELECT status, latency_ms, os_user, hostname, google_account FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
                    st = "MAINTENANCE" if (cur_row and cur_row["status"] == "MAINTENANCE") else "ONLINE"
                    lat = float(cur_row["latency_ms"] or 0) if cur_row else 0.0
                    os_u = str(msg.get("os_user") or (cur_row["os_user"] if cur_row else "") or "")[:100]
                    h_name = str(msg.get("hostname") or (cur_row["hostname"] if cur_row else "") or "")[:120]
                    g_acc = str(msg.get("google_account") or (cur_row["google_account"] if cur_row else "") or "")[:160]
                    conn.execute(
                        """
                        UPDATE colab_nodes
                        SET tunnel_url='ws://connected', gpu_name=?, vram_used_mb=?, vram_total_mb=?,
                            supported_models=?, uptime_seconds=?, os_user=?, hostname=?, google_account=?,
                            status=?, last_heartbeat_at=?
                        WHERE id=?
                        """,
                        (
                            str(msg.get("gpu_name") or "")[:120],
                            v_used,
                            v_total,
                            str(msg.get("supported_models") or "")[:500],
                            int(msg.get("uptime_seconds") or 0),
                            os_u,
                            h_name,
                            g_acc,
                            st,
                            ts,
                            node_id,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO node_metrics_history (node_id, vram_percent, avg_latency_ms, rpm, recorded_at) VALUES (?, ?, ?, 0, ?)",
                        (node_id, v_pct, lat, ts),
                    )
                if v_pct > 90.0:
                    last_alert = _VRAM_ALERT_COOLDOWN.get(node_id, 0.0)
                    if time.monotonic() - last_alert > 600:
                        _VRAM_ALERT_COOLDOWN[node_id] = time.monotonic()
                        asyncio.create_task(
                            send_alert_webhook(
                                title=f"High Memory/VRAM Warning: {node['node_name']}",
                                message=f"Worker `{msg.get('gpu_name')}` ใช้หน่วยความจำ {v_pct}% ({v_used}/{v_total} MB)",
                                severity="warning",
                            )
                        )
            elif mtype == "pong":
                with db_session() as conn:
                    conn.execute("UPDATE colab_nodes SET last_heartbeat_at=? WHERE id=?", (now_str(), node_id))
            elif mtype == "response":
                node_ws_registry.resolve_response(msg)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Node WebSocket error node_id=%s", node_id)
    finally:
        ping_task.cancel()
        node_ws_registry.unregister(node_id, ws)
        with db_session() as conn:
            cur_row = conn.execute("SELECT status FROM colab_nodes WHERE id=?", (node_id,)).fetchone()
            if cur_row and cur_row["status"] != "MAINTENANCE":
                conn.execute("UPDATE colab_nodes SET status='OFFLINE' WHERE id=?", (node_id,))


@app.post("/internal/nodes/heartbeat")
async def node_heartbeat(payload: NodeHeartbeatIn, request: Request):
    secret = request.headers.get("x-node-secret", "").strip() or (payload.node_secret or "").strip()
    if not secret:
        raise HTTPException(status_code=401, detail="Missing X-Node-Secret header")

    shash = hash_token(secret)
    ts = now_str()
    v_pct = round((payload.vram_used_mb / payload.vram_total_mb) * 100.0, 1) if payload.vram_total_mb > 0 else 0.0

    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_nodes WHERE node_secret_hash=?", (shash,)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Invalid node secret")
        node = dict(row)
        new_status = "MAINTENANCE" if node["status"] == "MAINTENANCE" else "ONLINE"
        conn.execute(
            """
            UPDATE colab_nodes
            SET tunnel_url=?, gpu_name=?, vram_used_mb=?, vram_total_mb=?,
                supported_models=?, uptime_seconds=?, os_user=?, hostname=?, google_account=?,
                status=?, last_heartbeat_at=?
            WHERE id=?
            """,
            (
                payload.tunnel_url.strip() or node.get("tunnel_url") or "",
                payload.gpu_name.strip() or node.get("gpu_name") or "",
                payload.vram_used_mb,
                payload.vram_total_mb,
                payload.supported_models.strip() or node.get("supported_models") or "",
                payload.uptime_seconds,
                (payload.os_user or "").strip() or node.get("os_user") or "",
                (payload.hostname or "").strip() or node.get("hostname") or "",
                (payload.google_account or "").strip() or node.get("google_account") or "",
                new_status,
                ts,
                node["id"],
            ),
        )
        conn.execute(
            """
            INSERT INTO node_metrics_history (node_id, vram_percent, avg_latency_ms, rpm, recorded_at)
            VALUES (?, ?, ?, 0, ?)
            """,
            (node["id"], v_pct, float(node.get("latency_ms") or 0), ts),
        )

    # Alert if VRAM > 90% (rate-limited to once per 10 mins per node)
    if v_pct > 90.0:
        last_alert = _VRAM_ALERT_COOLDOWN.get(node["id"], 0.0)
        if time.monotonic() - last_alert > 600:
            _VRAM_ALERT_COOLDOWN[node["id"]] = time.monotonic()
            asyncio.create_task(
                send_alert_webhook(
                    title=f"High GPU VRAM Warning: {node['node_name']}",
                    message=f"GPU `{payload.gpu_name}` ใช้ VRAM ไปแล้ว {v_pct}% ({payload.vram_used_mb}/{payload.vram_total_mb} MB)",
                    severity="warning",
                )
            )

    return {"ok": True, "node_id": node["id"], "status": new_status, "timestamp": ts}


# ==================== API Keys & Quotas ====================
@app.get("/api/keys")
def list_api_keys(user: dict[str, Any] = Depends(get_current_user)):
    base = """
        SELECT k.id, k.user_id, u.username, k.name, k.key_prefix, k.scopes,
               k.rpm_limit, k.rpd_limit, k.daily_token_limit, k.allowed_models,
               k.target_preference, k.allowed_ips, k.allowed_origins,
               k.is_active, k.expires_at, k.last_used_at, k.created_at
        FROM api_keys k
        JOIN users u ON u.id = k.user_id
    """
    with db_session() as conn:
        if user["role"] == "admin":
            rows = conn.execute(base + " ORDER BY k.id DESC").fetchall()
        else:
            rows = conn.execute(base + " WHERE k.user_id=? ORDER BY k.id DESC", (user["id"],)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["is_active"] = bool(d.get("is_active", 1))
        d["daily_token_limit"] = int(d.get("daily_token_limit") or 200000)
        d["allowed_models"] = str(d.get("allowed_models") or "*")
        d["target_preference"] = str(d.get("target_preference") or "auto")
        d["allowed_ips"] = str(d.get("allowed_ips") or "")
        d["allowed_origins"] = str(d.get("allowed_origins") or "*")
        out.append(d)
    return {"keys": out}


@app.post("/api/keys")
def create_api_key(payload: ApiKeyCreateIn, user: dict[str, Any] = Depends(get_current_user)):
    raw_key, prefix, key_hash = generate_api_key()
    expires_at = (
        (now_dt() + timedelta(days=payload.expires_days)).strftime("%Y-%m-%d %H:%M:%S")
        if payload.expires_days
        else None
    )
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO api_keys (
                user_id, name, key_prefix, key_hash, scopes, rpm_limit, rpd_limit,
                daily_token_limit, allowed_models, target_preference, allowed_ips, allowed_origins,
                is_active, expires_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                user["id"],
                payload.name.strip(),
                prefix,
                key_hash,
                payload.scopes,
                payload.rpm_limit,
                payload.rpd_limit,
                payload.daily_token_limit,
                payload.allowed_models.strip() or "*",
                payload.target_preference,
                payload.allowed_ips.strip(),
                payload.allowed_origins.strip() or "*",
                expires_at,
                now_str(),
            ),
        )
        kid = cur.lastrowid
    return {"ok": True, "id": kid, "api_key": raw_key, "key_prefix": prefix, "expires_at": expires_at}


@app.patch("/api/keys/{key_id}")
def update_api_key(key_id: int, payload: ApiKeyUpdateIn, user: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM api_keys WHERE id=?", (key_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบ API Key ที่ระบุ")
        rec = dict(row)
        if user["role"] != "admin" and rec["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์แก้ไข API Key นี้")
        conn.execute(
            """
            UPDATE api_keys
            SET name=?, scopes=?, rpm_limit=?, rpd_limit=?,
                daily_token_limit=?, allowed_models=?, target_preference=?, allowed_ips=?, allowed_origins=?,
                is_active=?
            WHERE id=?
            """,
            (
                payload.name.strip() if payload.name is not None else rec["name"],
                payload.scopes if payload.scopes is not None else rec["scopes"],
                payload.rpm_limit if payload.rpm_limit is not None else rec["rpm_limit"],
                payload.rpd_limit if payload.rpd_limit is not None else rec["rpd_limit"],
                payload.daily_token_limit if payload.daily_token_limit is not None else int(rec.get("daily_token_limit") or 200000),
                (payload.allowed_models.strip() or "*") if payload.allowed_models is not None else str(rec.get("allowed_models") or "*"),
                payload.target_preference if payload.target_preference is not None else str(rec.get("target_preference") or "auto"),
                payload.allowed_ips.strip() if payload.allowed_ips is not None else str(rec.get("allowed_ips") or ""),
                (payload.allowed_origins.strip() or "*") if payload.allowed_origins is not None else str(rec.get("allowed_origins") or "*"),
                1 if (payload.is_active if payload.is_active is not None else bool(rec["is_active"])) else 0,
                key_id,
            ),
        )
    return {"ok": True}


@app.delete("/api/keys/{key_id}")
def delete_api_key(key_id: int, user: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute("SELECT user_id FROM api_keys WHERE id=?", (key_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบ API Key ที่ระบุ")
        if user["role"] != "admin" and row["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์ลบ API Key นี้")
        conn.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
    return {"ok": True}


# ==================== OpenAI-Compatible Proxy & OCR (/v1/...) ====================
@app.options("/v1/{path:path}")
async def v1_cors_preflight(path: str, request: Request):
    origin = request.headers.get("origin") or "*"
    return Response(
        status_code=204,
        headers={
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, X-API-Key, Content-Type",
            "Access-Control-Max-Age": "600",
        },
    )


GROQ_API_BASE = "https://api.groq.com/openai/v1"
GROQ_THAI_WHISPER_PROMPT = (
    "บันทึกการประชุมภาษาไทย สวัสดีครับทุกท่าน วันนี้เป็นการประชุมหารือเรื่องโครงการ "
    "การดำเนินงาน พลังงาน เชื้อเพลิง งบประมาณ และสรุปผลการพิจารณา"
)


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "***"
    return f"{s[:6]}...{s[-4:]}"


def _is_truthy_setting(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def _get_groq_config() -> dict[str, Any]:
    s = get_all_settings()
    key = (s.get("groq_api_key") or "").strip()
    enabled = _is_truthy_setting(s.get("groq_enabled", "0"))
    llm_model = (s.get("groq_llm_model") or "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
    whisper_model = (s.get("groq_whisper_model") or "whisper-large-v3-turbo").strip() or "whisper-large-v3-turbo"
    llm_provider = (s.get("llm_provider") or "auto").strip().lower()
    if llm_provider not in ("auto", "groq", "gemini", "colab", "local"):
        llm_provider = "auto"
    whisper_provider = (s.get("whisper_provider") or "auto").strip().lower()
    if whisper_provider not in ("auto", "groq", "colab"):
        whisper_provider = "auto"
    return {
        "api_key": key,
        "enabled": enabled,
        "llm_model": llm_model,
        "whisper_model": whisper_model,
        "llm_provider": llm_provider,
        "whisper_provider": whisper_provider,
    }


def _clean_whisper_text(txt: str, prev_txt: str = "") -> str:
    s = re.sub(r"\s+", " ", (txt or "")).strip()
    if not s:
        return ""
    for _ in range(3):
        s2 = re.sub(r"(.{2,25}?)\1{2,}", r"\1", s)
        if s2 == s:
            break
        s = s2
    words = s.split(" ")
    dedup: list[str] = []
    for w in words:
        if not dedup or w != dedup[-1]:
            dedup.append(w)
    s = " ".join(dedup).strip()
    if not s:
        return ""
    compact = s.replace(" ", "")
    if len(compact) >= 18 and (len(set(compact)) / float(len(compact))) < 0.16:
        return ""
    if prev_txt and s == prev_txt:
        return ""
    return s


GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GROQ_MODEL_PREFIXES = ("llama-3.", "llama-4", "qwen/", "openai/gpt-oss", "groq/", "moonshotai/", "meta-llama/")


def _get_gemini_config() -> dict[str, Any]:
    s = get_all_settings()
    key = (s.get("gemini_api_key") or s.get("fallback_api_key") or "").strip()
    return {
        "api_key": key,
        "enabled": _is_truthy_setting(s.get("gemini_enabled", "1" if key else "0")),
        "llm_model": (s.get("gemini_llm_model") or "gemini-2.5-flash").strip() or "gemini-2.5-flash",
    }


VALID_ROUTING_PROVIDERS = ("groq", "gemini", "vast", "colab", "local")


def _get_routing_order() -> list[str]:
    raw = (get_setting("llm_provider_order", "") or "").strip().lower()
    if raw:
        items = [x.strip() for x in raw.split(",") if x.strip() in VALID_ROUTING_PROVIDERS]
        seen: list[str] = []
        for it in items:
            if it not in seen:
                seen.append(it)
        for it in VALID_ROUTING_PROVIDERS:
            if it not in seen:
                seen.append(it)
        return seen
    prov = (get_setting("llm_provider", "groq") or "groq").strip().lower()
    if prov == "gemini":
        return ["gemini", "groq", "colab", "local"]
    if prov == "colab":
        return ["colab", "local", "groq", "gemini"]
    if prov == "local":
        return ["local", "colab", "groq", "gemini"]
    return ["groq", "gemini", "colab", "local"]


def _get_routing_disabled() -> set[str]:
    raw = (get_setting("llm_provider_disabled", "") or "").strip().lower()
    return {x.strip() for x in raw.split(",") if x.strip() in VALID_ROUTING_PROVIDERS}


def _cloud_provider_order(groq_cfg: dict[str, Any], gem_cfg: dict[str, Any], model_name: str, has_online_nodes: bool) -> list[str]:
    """Ordered cloud providers to try for a chat request (empty list => use Colab/Local nodes directly)."""
    disabled = _get_routing_disabled()
    available = []
    if groq_cfg["enabled"] and groq_cfg["api_key"] and "groq" not in disabled:
        available.append("groq")
    if gem_cfg["enabled"] and gem_cfg["api_key"] and "gemini" not in disabled:
        available.append("gemini")
    if not available:
        return []
    ml = (model_name or "").strip().lower()
    order = _get_routing_order()
    if ml.startswith(("gemini", "google/", "gemma")):
        cloud_order = ["gemini", "groq"]
        return [p for p in cloud_order if p in available]
    if ml.startswith(_GROQ_MODEL_PREFIXES):
        cloud_order = ["groq", "gemini"]
        return [p for p in cloud_order if p in available]
    # Follow user's custom priority order; if an online compute node precedes all cloud providers, use compute first
    if has_online_nodes:
        for p in order:
            if p in disabled:
                continue
            if p in ("vast", "colab", "local"):
                return []
            if p in available:
                break
    return [p for p in order if p in available]


class RoutingOrderIn(BaseModel):
    order: list[str]
    disabled: list[str] = Field(default_factory=list)


@app.get("/api/routing/order")
def get_routing_order_api(user: dict[str, Any] = Depends(get_current_user)):
    order = _get_routing_order()
    disabled = _get_routing_disabled()
    groq_cfg = _get_groq_config()
    gem_cfg = _get_gemini_config()
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT id, node_name, node_type, status, gpu_name, supported_models FROM colab_nodes").fetchall()]
    vast_online = any(str(r.get("node_type") or "") == "vast" and r.get("status") == "ONLINE" for r in rows)
    colab_online = any(str(r.get("node_type") or "colab") == "colab" and r.get("status") == "ONLINE" for r in rows)
    local_online = any(str(r.get("node_type") or "colab") == "local" and r.get("status") == "ONLINE" for r in rows)
    meta = {
        "groq": {
            "id": "groq", "name": "Groq", "kind": "cloud",
            "model": groq_cfg["llm_model"],
            "ready": bool(groq_cfg["enabled"] and groq_cfg["api_key"]),
            "status": "พร้อมใช้" if (groq_cfg["enabled"] and groq_cfg["api_key"]) else "ปิด/ไม่มี Key",
        },
        "gemini": {
            "id": "gemini", "name": "Google AI", "kind": "cloud",
            "model": gem_cfg["llm_model"],
            "ready": bool(gem_cfg["enabled"] and gem_cfg["api_key"]),
            "status": "พร้อมใช้" if (gem_cfg["enabled"] and gem_cfg["api_key"]) else "ปิด/ไม่มี Key",
        },
        "vast": {
            "id": "vast", "name": "Vast.ai GPU", "kind": "compute",
            "model": "A100 SXM4",
            "ready": vast_online,
            "status": "ONLINE" if vast_online else "OFFLINE",
        },
        "colab": {
            "id": "colab", "name": "Colab GPU", "kind": "compute",
            "model": "qwen2.5:7b",
            "ready": colab_online,
            "status": "ONLINE" if colab_online else "OFFLINE",
        },
        "local": {
            "id": "local", "name": "Local PC", "kind": "compute",
            "model": "qwen2.5:1.5b",
            "ready": local_online,
            "status": "ONLINE" if local_online else "OFFLINE",
        },
    }
    providers = [{**meta[pid], "enabled": pid not in disabled} for pid in order if pid in meta]
    return {"ok": True, "order": order, "disabled": sorted(disabled), "providers": providers}


@app.post("/api/routing/order")
def save_routing_order_api(payload: RoutingOrderIn, admin: dict[str, Any] = Depends(require_admin)):
    cleaned: list[str] = []
    for p in payload.order:
        k = str(p or "").strip().lower()
        if k in VALID_ROUTING_PROVIDERS and k not in cleaned:
            cleaned.append(k)
    for k in VALID_ROUTING_PROVIDERS:
        if k not in cleaned:
            cleaned.append(k)
    disabled = sorted({str(p or "").strip().lower() for p in payload.disabled if str(p or "").strip().lower() in VALID_ROUTING_PROVIDERS})
    set_setting("llm_provider_order", ",".join(cleaned))
    set_setting("llm_provider_disabled", ",".join(disabled))
    # Keep legacy llm_provider aligned with the first enabled provider
    first_enabled = next((p for p in cleaned if p not in disabled), cleaned[0])
    set_setting("llm_provider", first_enabled)
    return {"ok": True, "order": cleaned, "disabled": disabled, "llm_provider": first_enabled}


async def _call_gemini_chat(body: dict[str, Any], gemini_key: str, default_model: str) -> tuple[int, dict[str, Any], str]:
    payload = dict(body)
    for k in ("options", "target_node_type", "repeat_penalty", "num_ctx"):
        payload.pop(k, None)
    payload["stream"] = False
    raw_model = str(payload.get("model") or default_model).strip()
    if raw_model.lower().startswith("google/"):
        raw_model = raw_model[7:]
    if not raw_model.lower().startswith(("gemini", "gemma")):
        raw_model = default_model
    payload["model"] = raw_model
    headers = {"Authorization": f"Bearer {gemini_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=12.0), follow_redirects=True) as client:
        resp = await client.post(f"{GEMINI_OPENAI_BASE}/chat/completions", headers=headers, json=payload)
    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text[:500]}}
    if isinstance(data, list) and data:
        data = data[0] if isinstance(data[0], dict) else {"error": {"message": str(data)[:500]}}
    return resp.status_code, data, raw_model


def _completion_to_sse(data: dict[str, Any], model_name: str) -> StreamingResponse:
    """Wrap a non-streaming OpenAI completion as a minimal SSE stream for clients that asked stream=true."""
    async def _gen():
        content_text = ""
        choices = data.get("choices") if isinstance(data, dict) else []
        if choices and isinstance(choices[0], dict):
            content_text = str((choices[0].get("message") or {}).get("content") or "")
        cid = data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:10]}"
        created = data.get("created") or int(time.time())
        mdl = data.get("model") or model_name
        first = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": mdl,
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": content_text}, "finish_reason": None}]}
        yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n".encode("utf-8")
        done = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": mdl,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"
    return StreamingResponse(_gen(), media_type="text/event-stream")


def _should_route_llm_to_groq(groq_cfg: dict[str, Any], model_name: str, has_online_nodes: bool) -> bool:
    if not (groq_cfg["enabled"] and groq_cfg["api_key"]):
        return False
    prov = groq_cfg["llm_provider"]
    if prov == "groq":
        return True
    ml = (model_name or "").strip().lower()
    if ml.startswith(("llama-3.", "qwen/", "openai/gpt-oss", "groq/")):
        return True
    if prov == "auto" and not has_online_nodes:
        return True
    return False


async def _call_groq_chat(
    body: dict[str, Any],
    groq_key: str,
    default_model: str,
    force_model_map: bool = False,
) -> tuple[int, dict[str, Any], str]:
    payload = dict(body)
    payload.pop("options", None)
    payload.pop("target_node_type", None)
    payload["stream"] = False
    raw_model = str(payload.get("model") or default_model).strip()
    if raw_model.lower().startswith("groq/"):
        raw_model = raw_model[5:].strip()
    if force_model_map and not raw_model.lower().startswith(("llama-3.", "qwen/", "openai/gpt-oss", "mixtral", "gemma")):
        raw_model = default_model
    elif raw_model.lower() in ("qwen2.5:7b", "qwen2.5-7b", "qwen2.5:1.5b", "qwen2.5:14b"):
        raw_model = default_model
    payload["model"] = raw_model or default_model

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=12.0), follow_redirects=True) as client:
        resp = await client.post(f"{GROQ_API_BASE}/chat/completions", headers=headers, json=payload)
    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text[:500]}}
    return resp.status_code, data, payload["model"]


@app.get("/v1/models")
async def v1_models(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    resolve_gateway_caller(request)
    nodes = select_online_nodes()
    models_set: list[str] = []
    for n in nodes:
        for m in str(n.get("supported_models") or "").split(","):
            ms = m.strip()
            if ms and ms not in models_set:
                models_set.append(ms)
    groq_cfg = _get_groq_config()
    if groq_cfg["enabled"] and groq_cfg["api_key"]:
        for gm in (groq_cfg["llm_model"], "openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3-32b"):
            if gm and gm not in models_set:
                models_set.append(gm)
    gem_cfg = _get_gemini_config()
    if gem_cfg["enabled"] and gem_cfg["api_key"]:
        for gm in (gem_cfg["llm_model"], "gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.5-flash-lite"):
            if gm and gm not in models_set:
                models_set.append(gm)
    if not models_set:
        models_set = ["qwen2.5-7b", "llama-3.1-8b", "typhoon-ocr"]
    now_ts = int(time.time())
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "created": now_ts, "owned_by": "colab-gateway"} for m in models_set],
    }


@app.post("/v1/chat/completions")
async def v1_chat_completions(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    caller = resolve_gateway_caller(request, required_scope="llm")
    ip = get_client_ip(request)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body")

    if isinstance(body, dict):
        opts = body.get("options")
        if not isinstance(opts, dict):
            opts = {}
            body["options"] = opts
        opts.setdefault("num_ctx", 8192)
        opts.setdefault("repeat_penalty", 1.15)

    model_name = str(body.get("model") or "qwen2.5-7b")
    is_stream = bool(body.get("stream", False))
    msgs = body.get("messages") or []
    req_preview = json.dumps(msgs[-2:] if isinstance(msgs, list) else msgs, ensure_ascii=False)[:1000]

    # Enforce allowed_models on API key
    allowed_models_raw = str(caller.get("allowed_models") or "*").strip()
    if allowed_models_raw and allowed_models_raw != "*":
        allowed_set = {m.strip().lower() for m in allowed_models_raw.split(",") if m.strip()}
        if allowed_set and model_name.strip().lower() not in allowed_set:
            raise HTTPException(status_code=403, detail=f"API key is not permitted to use model '{model_name}'")

    # Enforce target_preference (key preference takes precedence over body override)
    key_pref = str(caller.get("target_preference") or "auto").lower()
    req_pref = str(body.pop("target_node_type", "") or "auto").lower()
    target_type = key_pref if key_pref in ("local", "colab") else (req_pref if req_pref in ("local", "colab") else "auto")

    nodes = select_online_nodes(model_name=model_name, target_type=target_type)
    # Apply user's routing priority & disabled toggles to compute nodes as well
    routing_order = _get_routing_order()
    routing_disabled = _get_routing_disabled()
    nodes = [n for n in nodes if ("local" if str(n.get("node_type") or "colab") == "local" else "colab") not in routing_disabled]
    if target_type == "auto" and nodes:
        order_idx = {p: i for i, p in enumerate(routing_order)}
        nodes.sort(key=lambda n: (order_idx.get("local" if str(n.get("node_type") or "colab") == "local" else "colab", 99), int(n.get("priority") or 99)))
    # If caller requests Colab/auto and no Colab node is currently online, trigger auto-wake in background
    if target_type in ("auto", "colab") and "colab" not in routing_disabled and not any(str(n.get("node_type") or "colab") != "local" for n in nodes):
        asyncio.create_task(_trigger_colab_auto_wake(reason=f"chat:{model_name}"))
    groq_cfg = _get_groq_config()
    gem_cfg = _get_gemini_config()
    cors_hdr = {"Access-Control-Allow-Origin": request.headers.get("origin") or "*"}
    cloud_errors: list[str] = []
    for prov in _cloud_provider_order(groq_cfg, gem_cfg, model_name, has_online_nodes=bool(nodes)):
        t0 = time.perf_counter()
        try:
            if prov == "groq":
                sc, data, used_model = await _call_groq_chat(
                    body,
                    groq_key=groq_cfg["api_key"],
                    default_model=groq_cfg["llm_model"],
                    force_model_map=True,
                )
                # Groq limits are per-model (TPM): on 429/413 retry on sibling models before leaving Groq
                if sc in (413, 429):
                    for alt in ("llama-3.3-70b-versatile", "openai/gpt-oss-20b", "meta-llama/llama-4-scout-17b-16e-instruct"):
                        if alt == used_model:
                            continue
                        alt_body = dict(body)
                        alt_body["model"] = alt
                        sc2, data2, used2 = await _call_groq_chat(
                            alt_body, groq_key=groq_cfg["api_key"], default_model=alt, force_model_map=False,
                        )
                        if sc2 < 400:
                            sc, data, used_model = sc2, data2, used2
                            break
            else:
                sc, data, used_model = await _call_gemini_chat(body, gem_cfg["api_key"], gem_cfg["llm_model"])
        except Exception as cloud_exc:
            cloud_errors.append(f"{prov}: {cloud_exc}")
            log_gateway_request(
                api_key_id=caller["api_key_id"], user_id=caller["user_id"], node_id=None,
                endpoint="/v1/chat/completions", model_name=f"{prov}:{model_name}", status_code=502,
                latency_ms=(time.perf_counter() - t0) * 1000.0, request_preview=req_preview,
                error_message=str(cloud_exc)[:500], client_ip=ip,
            )
            continue
        lat = (time.perf_counter() - t0) * 1000.0
        usage = data.get("usage") if isinstance(data, dict) else {}
        log_gateway_request(
            api_key_id=caller["api_key_id"],
            user_id=caller["user_id"],
            node_id=None,
            endpoint="/v1/chat/completions",
            model_name=f"{prov}:{used_model}",
            status_code=sc,
            latency_ms=lat,
            prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
            completion_tokens=int((usage or {}).get("completion_tokens") or 0),
            request_preview=req_preview,
            response_preview=json.dumps(data, ensure_ascii=False)[:1000],
            error_message="" if sc < 400 else str((data or {}).get("error") or "")[:500],
            client_ip=ip,
        )
        if sc < 400:
            if is_stream:
                resp = _completion_to_sse(data, used_model)
                resp.headers.update(cors_hdr)
                return resp
            return JSONResponse(status_code=sc, content=data, headers=cors_hdr)
        cloud_errors.append(f"{prov}: HTTP {sc}")
        # Rate limit / overload / auth problems -> try next provider; client-side 400s are returned as-is
        if sc not in (401, 402, 403, 404, 408, 413, 429, 500, 502, 503, 504):
            return JSONResponse(status_code=sc, content=data, headers=cors_hdr)

    if cloud_errors and nodes:
        # Cloud providers failed: fall back to our own Colab GPU / Local nodes with a local model name
        if str(body.get("model") or "").lower().startswith(_GROQ_MODEL_PREFIXES + ("gemini", "google/", "gemma")):
            body["model"] = "qwen2.5:7b"
    elif cloud_errors and not nodes:
        return JSONResponse(
            status_code=502,
            content={"error": {"message": "All cloud providers failed: " + "; ".join(cloud_errors), "type": "bad_gateway"}},
            headers=cors_hdr,
        )

    if False:  # legacy single-provider Groq block retained below for reference (disabled)
        t0 = time.perf_counter()
        try:
            sc, data, used_model = await _call_groq_chat(
                body,
                groq_key=groq_cfg["api_key"],
                default_model=groq_cfg["llm_model"],
                force_model_map=(groq_cfg["llm_provider"] == "groq"),
            )
            lat = (time.perf_counter() - t0) * 1000.0
            usage = data.get("usage") if isinstance(data, dict) else {}
            log_gateway_request(
                api_key_id=caller["api_key_id"],
                user_id=caller["user_id"],
                node_id=None,
                endpoint="/v1/chat/completions",
                model_name=f"groq:{used_model}",
                status_code=sc,
                latency_ms=lat,
                prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
                completion_tokens=int((usage or {}).get("completion_tokens") or 0),
                request_preview=req_preview,
                response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                error_message="" if sc < 400 else str(data.get("error") or "")[:500],
                client_ip=ip,
            )
            if sc < 400:
                return JSONResponse(
                    status_code=sc,
                    content=data,
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
            # On Groq 429 (rate limit) or 5xx, automatically fall back to online Colab GPU / Local nodes!
            if sc in (429, 500, 502, 503, 504) and nodes:
                if str(body.get("model") or "").lower().startswith(("llama-3.", "qwen/", "openai/gpt-oss", "groq/")):
                    body["model"] = "qwen2.5:7b"
            else:
                return JSONResponse(
                    status_code=sc,
                    content=data,
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
        except Exception as groq_exc:
            if not nodes:
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=None,
                    endpoint="/v1/chat/completions",
                    model_name=f"groq:{model_name}",
                    status_code=502,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    request_preview=req_preview,
                    error_message=str(groq_exc)[:500],
                    client_ip=ip,
                )
                return JSONResponse(
                    status_code=502,
                    content={"error": {"message": f"Groq Cloud error: {groq_exc}", "type": "bad_gateway"}},
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
            if str(body.get("model") or "").lower().startswith(("llama-3.", "qwen/", "openai/gpt-oss", "groq/")):
                body["model"] = "qwen2.5:7b"

    if not nodes:
        settings = get_all_settings()
        if settings.get("fallback_enabled") == "true" and settings.get("fallback_api_key"):
            t0 = time.perf_counter()
            sc, data = await call_gemini_fallback(body, settings["fallback_api_key"])
            lat = (time.perf_counter() - t0) * 1000.0
            usage = data.get("usage") if isinstance(data, dict) else {}
            log_gateway_request(
                api_key_id=caller["api_key_id"],
                user_id=caller["user_id"],
                node_id=None,
                endpoint="/v1/chat/completions",
                model_name=f"fallback:{model_name}",
                status_code=sc,
                latency_ms=lat,
                prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
                completion_tokens=int((usage or {}).get("completion_tokens") or 0),
                request_preview=req_preview,
                response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                error_message="" if sc < 400 else str(data.get("error") or "")[:500],
                client_ip=ip,
            )
            return JSONResponse(status_code=sc, content=data, headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"})

        log_gateway_request(
            api_key_id=caller["api_key_id"],
            user_id=caller["user_id"],
            node_id=None,
            endpoint="/v1/chat/completions",
            model_name=model_name,
            status_code=503,
            latency_ms=0,
            request_preview=req_preview,
            error_message="No online Colab GPU nodes available",
            client_ip=ip,
        )
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "ขณะนี้ยังไม่มี Colab GPU Node ออนไลน์ กรุณารันสคริปต์ Colab Worker หรือเปิดใช้ External Fallback ในหน้า Settings",
                    "type": "service_unavailable",
                    "code": "no_online_nodes",
                }
            },
            headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
        )

    if is_stream:
        node = nodes[0]
        _record_node_activity(node["id"])
        if node_ws_registry.is_online(int(node["id"])):
            t0 = time.perf_counter()
            try:
                data = await node_ws_registry.call(int(node["id"]), "chat_completions", body, timeout=120.0)
                lat = (time.perf_counter() - t0) * 1000.0
                usage = data.get("usage") if isinstance(data, dict) else {}
                with db_session() as conn:
                    conn.execute("UPDATE colab_nodes SET latency_ms=? WHERE id=?", (round(lat, 1), node["id"]))
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/chat/completions",
                    model_name=str((data or {}).get("model") or model_name),
                    status_code=200,
                    latency_ms=lat,
                    prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
                    completion_tokens=int((usage or {}).get("completion_tokens") or 0),
                    request_preview=req_preview,
                    response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                    client_ip=ip,
                )

                async def _ws_sse_gen():
                    content_text = ""
                    choices = data.get("choices") if isinstance(data, dict) else []
                    if choices and isinstance(choices[0], dict):
                        content_text = str((choices[0].get("message") or {}).get("content") or "")
                    chunk = {
                        "id": data.get("id", f"chatcmpl-{uuid.uuid4().hex[:10]}"),
                        "object": "chat.completion.chunk",
                        "created": data.get("created", int(time.time())),
                        "model": data.get("model", model_name),
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content_text}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                    done_chunk = {
                        "id": chunk["id"],
                        "object": "chat.completion.chunk",
                        "created": chunk["created"],
                        "model": chunk["model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                    yield f"data: {json.dumps(done_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"

                return StreamingResponse(
                    _ws_sse_gen(),
                    media_type="text/event-stream",
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
            except Exception as e:
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/chat/completions",
                    model_name=model_name,
                    status_code=502,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    request_preview=req_preview,
                    error_message=str(e),
                    client_ip=ip,
                )
                return JSONResponse(status_code=502, content={"error": {"message": str(e)}}, headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"})

        return StreamingResponse(
            stream_colab_chat(
                node["tunnel_url"],
                body,
                api_key_id=caller["api_key_id"],
                user_id=caller["user_id"],
                node_id=node["id"],
                model_name=model_name,
                req_preview=req_preview,
                client_ip=ip,
            ),
            media_type="text/event-stream",
            headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
        )

    last_err = "Upstream Colab node error"
    for node in nodes:
        t0 = time.perf_counter()
        try:
            if node_ws_registry.is_online(int(node["id"])):
                _record_node_activity(node["id"])
                data = await node_ws_registry.call(int(node["id"]), "chat_completions", body, timeout=120.0)
                lat = (time.perf_counter() - t0) * 1000.0
                usage = data.get("usage") if isinstance(data, dict) else {}
                with db_session() as conn:
                    conn.execute("UPDATE colab_nodes SET latency_ms=? WHERE id=?", (round(lat, 1), node["id"]))
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/chat/completions",
                    model_name=str((data or {}).get("model") or model_name),
                    status_code=200,
                    latency_ms=lat,
                    prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
                    completion_tokens=int((usage or {}).get("completion_tokens") or 0),
                    request_preview=req_preview,
                    response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                    client_ip=ip,
                )
                return JSONResponse(
                    status_code=200,
                    content=data,
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )

            async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=8.0)) as client:
                upstream = await client.post(node["tunnel_url"].rstrip("/") + "/v1/chat/completions", json=body)
            lat = (time.perf_counter() - t0) * 1000.0
            try:
                data = upstream.json()
            except Exception:
                data = {"error": {"message": upstream.text[:500]}}

            if upstream.status_code < 500:
                usage = data.get("usage") if isinstance(data, dict) else {}
                with db_session() as conn:
                    conn.execute("UPDATE colab_nodes SET latency_ms=? WHERE id=?", (round(lat, 1), node["id"]))
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/chat/completions",
                    model_name=model_name,
                    status_code=upstream.status_code,
                    latency_ms=lat,
                    prompt_tokens=int((usage or {}).get("prompt_tokens") or 0),
                    completion_tokens=int((usage or {}).get("completion_tokens") or 0),
                    request_preview=req_preview,
                    response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                    error_message="" if upstream.status_code < 400 else str(data)[:500],
                    client_ip=ip,
                )
                return JSONResponse(
                    status_code=upstream.status_code,
                    content=data,
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
            last_err = f"Node {node['node_name']} returned HTTP {upstream.status_code}"
        except Exception as e:
            last_err = f"Node {node['node_name']}: {e}"
            continue

    log_gateway_request(
        api_key_id=caller["api_key_id"],
        user_id=caller["user_id"],
        node_id=nodes[0]["id"],
        endpoint="/v1/chat/completions",
        model_name=model_name,
        status_code=502,
        latency_ms=0,
        request_preview=req_preview,
        error_message=last_err,
        client_ip=ip,
    )
    return JSONResponse(
        status_code=502,
        content={"error": {"message": last_err, "type": "bad_gateway"}},
        headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
    )


@app.post("/v1/ocr/extract")
async def v1_ocr_extract(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    caller = resolve_gateway_caller(request, required_scope="ocr")
    ip = get_client_ip(request)
    ctype = request.headers.get("content-type", "").lower()

    file_bytes: Optional[bytes] = None
    filename = "document.png"
    json_payload: Optional[dict[str, Any]] = None
    req_preview = ""

    if "multipart/form-data" in ctype:
        form = await request.form()
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            raise HTTPException(status_code=400, detail="กรุณาแนบไฟล์ในฟิลด์ 'file'")
        file_bytes = await up.read(10 * 1024 * 1024 + 1)
        if len(file_bytes) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="ไฟล์มีขนาดเกิน 10 MB")
        filename = getattr(up, "filename", "document.png") or "document.png"
        req_preview = f"multipart file={filename} ({len(file_bytes)} bytes)"
    else:
        try:
            json_payload = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบ JSON ไม่ถูกต้อง")
        req_preview = f"json_ocr keys={list(json_payload.keys()) if isinstance(json_payload, dict) else []}"

    nodes = select_online_nodes(require_ocr=True)
    if not nodes:
        log_gateway_request(
            api_key_id=caller["api_key_id"],
            user_id=caller["user_id"],
            node_id=None,
            endpoint="/v1/ocr/extract",
            model_name="ocr",
            status_code=503,
            latency_ms=0,
            request_preview=req_preview,
            error_message="No online OCR Colab nodes available",
            client_ip=ip,
        )
        return JSONResponse(
            status_code=503,
            content={"error": {"message": "ขณะนี้ยังไม่มี Colab OCR Node ออนไลน์ กรุณาเชื่อมต่อ Colab Worker ก่อนใช้งาน"}},
            headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
        )

    last_err = "OCR upstream failed"
    for node in nodes:
        t0 = time.perf_counter()
        try:
            if node_ws_registry.is_online(int(node["id"])):
                img_b64 = base64.b64encode(file_bytes).decode("ascii") if file_bytes is not None else str((json_payload or {}).get("image_base64") or "")
                data = await node_ws_registry.call(int(node["id"]), "ocr_extract", {"filename": filename, "image_base64": img_b64}, timeout=120.0)
                lat = (time.perf_counter() - t0) * 1000.0
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/ocr/extract",
                    model_name="ocr",
                    status_code=200,
                    latency_ms=lat,
                    request_preview=req_preview,
                    response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                    client_ip=ip,
                )
                return JSONResponse(status_code=200, content=data, headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"})

            async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=8.0)) as client:
                url = node["tunnel_url"].rstrip("/") + "/v1/ocr/extract"
                if file_bytes is not None:
                    upstream = await client.post(url, files={"file": (filename, file_bytes)})
                else:
                    upstream = await client.post(url, json=json_payload)
            lat = (time.perf_counter() - t0) * 1000.0
            try:
                data = upstream.json()
            except Exception:
                data = {"text": upstream.text[:2000]}

            if upstream.status_code < 500:
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=node["id"],
                    endpoint="/v1/ocr/extract",
                    model_name="ocr",
                    status_code=upstream.status_code,
                    latency_ms=lat,
                    request_preview=req_preview,
                    response_preview=json.dumps(data, ensure_ascii=False)[:1000],
                    client_ip=ip,
                )
                return JSONResponse(
                    status_code=upstream.status_code,
                    content=data,
                    headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"},
                )
            last_err = f"Node {node['node_name']} returned HTTP {upstream.status_code}"
        except Exception as e:
            last_err = f"Node {node['node_name']}: {e}"
            continue

    log_gateway_request(
        api_key_id=caller["api_key_id"],
        user_id=caller["user_id"],
        node_id=nodes[0]["id"],
        endpoint="/v1/ocr/extract",
        model_name="ocr",
        status_code=502,
        latency_ms=0,
        request_preview=req_preview,
        error_message=last_err,
        client_ip=ip,
    )
    return JSONResponse(status_code=502, content={"error": {"message": last_err}})


# ==================== GPU Whisper Audio Transcriptions via Colab (/v1/audio/transcriptions) ====================
_AUDIO_STAGE_DIR = Path("/tmp/ai_gw_audio_stage")
_AUDIO_STAGE_TOKENS: dict[str, Path] = {}
_WHISPER_ACTIVE_NODES: dict[str, int] = {}
_WHISPER_FUTURES: dict[str, asyncio.Future] = {}
_WHISPER_JOB_TOKENS: dict[str, str] = {}
_WHISPER_TOKEN_TO_JOB: dict[str, str] = {}
_WHISPER_LIVE_JOBS: dict[str, dict[str, Any]] = {}

_COLAB_WHISPER_RUNNER_PY = r'''
import json, os, re, subprocess, sys, tempfile, time, traceback, urllib.request

THAI_CORPORATE_PROMPT = (
    "บันทึกการประชุมภาษาไทย สวัสดีครับทุกท่าน วันนี้เป็นการประชุมหารือเรื่องโครงการ "
    "การดำเนินงาน พลังงาน เชื้อเพลิง งบประมาณ และสรุปผลการพิจารณา"
)

def _clean_segment_text(txt, prev_txt=""):
    s = re.sub(r"\s+", " ", (txt or "")).strip()
    if not s:
        return ""
    # Collapse any substring of 2-25 chars repeated 3+ times consecutively
    for _ in range(3):
        s2 = re.sub(r"(.{2,25}?)\1{2,}", r"\1", s)
        if s2 == s:
            break
        s = s2
    # Collapse consecutive duplicate words/tokens
    words = s.split(" ")
    dedup = []
    for w in words:
        if not dedup or w != dedup[-1]:
            dedup.append(w)
    s = " ".join(dedup).strip()
    if not s:
        return ""
    # Drop garbage loops with abnormally low unique character ratio
    compact = s.replace(" ", "")
    if len(compact) >= 18 and (len(set(compact)) / float(len(compact))) < 0.16:
        return ""
    if prev_txt and s == prev_txt:
        return ""
    return s

def post_json(url, payload, timeout=15):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()

def report_progress(url, payload):
    if not url:
        return
    try:
        post_json(url, payload, timeout=8)
    except Exception:
        pass

def ensure_faster_whisper():
    try:
        import faster_whisper
        return
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "faster-whisper"], check=True)

def main():
    stage_url = sys.argv[1]
    ext = sys.argv[2] or ".mp3"
    lang = (sys.argv[3] or "auto").strip().lower()
    callback_url = sys.argv[4]
    progress_url = sys.argv[5] if len(sys.argv) > 5 else ""
    lang_arg = None if (not lang or lang == "auto") else lang[:8]

    in_path = ""
    wav_path = ""
    try:
        report_progress(progress_url, {"phase": "เตรียม faster-whisper & ดาวน์โหลดไฟล์เสียง...", "progress_pct": 5})
        ensure_faster_whisper()
        import ctranslate2, wave, numpy as np
        from faster_whisper import WhisperModel
        try:
            from faster_whisper import BatchedInferencePipeline
        except Exception:
            BatchedInferencePipeline = None

        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as f_in:
            in_path = f_in.name
        urllib.request.urlretrieve(stage_url, in_path)

        report_progress(progress_url, {"phase": "กำลังกรองเสียงและแปลงเป็น 16kHz WAV (ffmpeg)...", "progress_pct": 12})
        with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as f_wav:
            wav_path = f_wav.name

        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-i", in_path, "-vn",
                "-af", "highpass=f=80,lowpass=f=7600,loudnorm=I=-16:TP=-1.5:LRA=11",
                "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", wav_path,
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600, check=False
        )
        if proc.returncode != 0 or not os.path.isfile(wav_path):
            raise RuntimeError("ffmpeg failed: " + proc.stderr.decode("utf-8", errors="replace")[-300:])

        has_cuda = False
        try:
            has_cuda = ctranslate2.get_cuda_device_count() > 0
        except Exception:
            has_cuda = False

        report_progress(progress_url, {"phase": "กำลังโหลดโมเดล faster-whisper-large-v3-turbo ลง GPU...", "progress_pct": 18})
        model = None
        device = "cpu"
        model_name = "small"
        if has_cuda:
            for candidate in ("large-v3-turbo", "medium", "small"):
                for ctype in ("float16", "int8_float16", "int8"):
                    try:
                        model = WhisperModel(candidate, device="cuda", compute_type=ctype)
                        device = f"cuda/{ctype}"
                        model_name = candidate
                        break
                    except Exception:
                        model = None
                if model is not None:
                    break
        if model is None:
            model = WhisperModel("small", device="cpu", compute_type="int8")
            device = "cpu/int8"
            model_name = "small"

        with wave.open(wav_path, "rb") as wf:
            nframes = wf.getnframes()
            sr = wf.getframerate() or 16000
            pcm = wf.readframes(nframes)
        audio_np = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        total_dur = max(1.0, float(nframes) / float(sr))

        vad_params = {"min_silence_duration_ms": 600, "speech_pad_ms": 300, "threshold": 0.45}
        common_kwargs = {
            "language": lang_arg,
            "beam_size": 5,
            "best_of": 5,
            "condition_on_previous_text": False,
            "repetition_penalty": 1.2,
            "no_repeat_ngram_size": 3,
            "compression_ratio_threshold": 2.0,
            "no_speech_threshold": 0.6,
            "log_prob_threshold": -1.0,
            "vad_filter": True,
            "vad_parameters": vad_params,
        }
        if lang_arg in ("th", None):
            common_kwargs["initial_prompt"] = THAI_CORPORATE_PROMPT

        use_batched = False
        engine_mode = "standard"
        if has_cuda and BatchedInferencePipeline is not None:
            try:
                pipeline = BatchedInferencePipeline(model=model)
                batched_kwargs = dict(common_kwargs)
                batched_kwargs["batch_size"] = 8
                segs_iter, info = pipeline.transcribe(audio_np, **batched_kwargs)
                use_batched = True
                engine_mode = "batched-8"
            except TypeError:
                segs_iter, info = model.transcribe(audio_np, **common_kwargs)
                use_batched = False
                engine_mode = "standard"
        else:
            segs_iter, info = model.transcribe(audio_np, **common_kwargs)

        report_progress(progress_url, {
            "phase": f"กำลังถอดเสียงด้วย GPU ({device} · {model_name} · {engine_mode})...",
            "progress_pct": 22,
            "duration_sec": round(total_dur, 1),
            "device": device,
            "model": f"faster-whisper-{model_name}",
        })

        info_dur = float(getattr(info, "duration", 0.0) or total_dur or 1.0)
        segments = []
        lines = []
        prev_clean = ""
        last_report = time.monotonic()
        for s in segs_iter:
            txt = _clean_segment_text(s.text or "", prev_clean)
            if not txt:
                continue
            prev_clean = txt
            total = max(0, int(s.start))
            m, sec = divmod(total, 60)
            ts = f"[{m:02d}:{sec:02d}]"
            segments.append({"start": round(float(s.start), 2), "end": round(float(s.end), 2), "timestamp": ts, "text": txt})
            lines.append(f"{ts} {txt}")

            now_m = time.monotonic()
            if now_m - last_report >= 3.5:
                last_report = now_m
                pct = min(98, max(22, int(22 + (float(s.end) / max(1.0, info_dur)) * 76)))
                report_progress(progress_url, {
                    "phase": f"กำลังถอดเสียงบน GPU ({device} · {model_name})",
                    "progress_pct": pct,
                    "processed_sec": round(float(s.end), 1),
                    "duration_sec": round(info_dur, 1),
                    "segments_count": len(segments),
                    "latest_text": txt[:140],
                    "device": device,
                    "model": f"faster-whisper-{model_name}",
                })

        out = {
            "ok": True,
            "transcript": "\n".join(lines).strip(),
            "segments": segments,
            "language": str(getattr(info, "language", "") or lang_arg or "unknown"),
            "duration_sec": round(info_dur, 2),
            "device": device,
            "model": f"faster-whisper-{model_name}",
            "batched": use_batched,
        }
        post_json(callback_url, out, timeout=45)
    except Exception as exc:
        try:
            post_json(callback_url, {"ok": False, "error": f"{exc}\n{traceback.format_exc()[-400:]}"}, timeout=20)
        except Exception:
            pass
    finally:
        for p in (in_path, wav_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        try:
            if os.path.isfile(sys.argv[0]) and "/tmp/whisper_job_" in sys.argv[0]:
                os.remove(sys.argv[0])
        except OSError:
            pass

if __name__ == "__main__":
    main()
'''


@app.get("/api/internal/whisper-runner.py")
def get_internal_whisper_runner():
    return Response(content=_COLAB_WHISPER_RUNNER_PY, media_type="text/plain; charset=utf-8")


@app.get("/api/internal/audio-stage/{token}")
def get_internal_audio_stage(token: str):
    p = _AUDIO_STAGE_TOKENS.get(token)
    if not p or not p.is_file():
        raise HTTPException(status_code=404, detail="Staged audio not found or expired")
    return FileResponse(str(p), media_type="application/octet-stream")


@app.post("/api/internal/whisper-progress/{token}")
async def post_internal_whisper_progress(token: str, request: Request):
    jid = _WHISPER_TOKEN_TO_JOB.get(token)
    if not jid or jid not in _WHISPER_LIVE_JOBS:
        return {"ok": False}
    try:
        payload = await request.json()
    except Exception:
        return {"ok": False}
    rec = _WHISPER_LIVE_JOBS[jid]
    for k in ("phase", "progress_pct", "processed_sec", "duration_sec", "segments_count", "latest_text", "device", "model"):
        if k in payload and payload[k] is not None:
            rec[k] = payload[k]
    rec["updated_at"] = now_str()
    return {"ok": True}


@app.post("/api/internal/whisper-callback/{token}")
async def post_internal_whisper_callback(token: str, request: Request):
    fut = _WHISPER_FUTURES.get(token)
    if not fut:
        return {"ok": False, "detail": "No active whisper job for token"}
    try:
        payload = await request.json()
    except Exception:
        payload = {"ok": False, "error": "Invalid JSON callback from worker"}
    if not fut.done():
        fut.set_result(payload)
    return {"ok": True}


@app.get("/api/whisper/jobs")
def api_list_whisper_jobs(request: Request, job_id: str = ""):
    # Allow either logged-in admin OR Bearer API key (for Sarup AI live progress sync)
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        resolve_gateway_caller(request, required_scope="llm")
    else:
        require_admin(get_current_user(request))

    jobs_list = sorted(_WHISPER_LIVE_JOBS.values(), key=lambda x: x.get("started_ts", 0), reverse=True)
    if job_id:
        safe_jid = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)[:64]
        jobs_list = [j for j in jobs_list if j.get("job_id") == safe_jid]
    out_jobs = []
    now_t = time.time()
    for j in jobs_list[:20]:
        item = dict(j)
        if item.get("status") == "running":
            item["elapsed_sec"] = round(max(0.0, now_t - float(item.get("started_ts") or now_t)), 1)
        out_jobs.append(item)
    active_count = sum(1 for j in out_jobs if j.get("status") == "running")
    return {"ok": True, "jobs": out_jobs, "active_count": active_count}


@app.post("/api/whisper/jobs/{job_id}/kill")
async def api_admin_kill_whisper_job(job_id: str, _: dict[str, Any] = Depends(require_admin)):
    safe_jid = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)[:64]
    nid = _WHISPER_ACTIVE_NODES.pop(safe_jid, None)
    tok = _WHISPER_JOB_TOKENS.pop(safe_jid, None)
    if tok:
        fut = _WHISPER_FUTURES.pop(tok, None)
        if fut and not fut.done():
            fut.set_result({"ok": False, "cancelled": True, "error": "Killed from AI Gateway Monitor"})
    if safe_jid in _WHISPER_LIVE_JOBS:
        _WHISPER_LIVE_JOBS[safe_jid]["status"] = "cancelled"
        _WHISPER_LIVE_JOBS[safe_jid]["phase"] = "ถูกสั่ง Kill จาก Monitor"
        _WHISPER_LIVE_JOBS[safe_jid]["updated_at"] = now_str()
    killed = False
    if nid and node_ws_registry.is_online(nid):
        try:
            await node_ws_registry.call(nid, "exec_cmd", {"command": f"pkill -f 'whisper_job_{safe_jid}' || true"}, timeout=10.0)
            killed = True
        except Exception:
            pass
    return {"ok": True, "job_id": safe_jid, "killed_on_worker": killed}


@app.post("/api/nodes/create-whisper-preset")
def api_create_dedicated_whisper_node(admin: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM colab_nodes WHERE LOWER(node_name) = 'colab-t4-whisper' LIMIT 1"
        ).fetchone()
        if existing:
            return {"ok": True, "created": False, "node": dict(existing)}
        secret = "ndsec_" + uuid.uuid4().hex + uuid.uuid4().hex[:12]
        cur = conn.execute(
            """
            INSERT INTO colab_nodes
                (node_name, tunnel_url, node_secret, worker_type, priority, max_daily_tokens,
                 supported_models, gpu_name, status, is_enabled, notes, created_at, updated_at)
            VALUES (?, '', ?, 'colab', 2, 1000000, 'faster-whisper-small,whisper-gpu', 'Tesla T4 (Dedicated Whisper)', 'offline', 1,
                    'Dedicated Google Colab T4 GPU worker for Whisper Audio Transcription', ?, ?)
            """,
            ("colab-t4-whisper", secret, now_str(), now_str()),
        )
        new_id = cur.lastrowid
        node = conn.execute("SELECT * FROM colab_nodes WHERE id = ?", (new_id,)).fetchone()
    return {"ok": True, "created": True, "node": dict(node)}


@app.post("/v1/audio/transcriptions/{job_id}/cancel")
async def v1_cancel_audio_transcription(job_id: str, request: Request):
    resolve_gateway_caller(request, required_scope="llm")
    safe_jid = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)[:64]
    nid = _WHISPER_ACTIVE_NODES.pop(safe_jid, None)
    tok = _WHISPER_JOB_TOKENS.pop(safe_jid, None)
    if tok:
        fut = _WHISPER_FUTURES.pop(tok, None)
        if fut and not fut.done():
            fut.set_result({"ok": False, "cancelled": True, "error": "Cancelled by user (Kill Process)"})
    if safe_jid in _WHISPER_LIVE_JOBS:
        _WHISPER_LIVE_JOBS[safe_jid]["status"] = "cancelled"
        _WHISPER_LIVE_JOBS[safe_jid]["phase"] = "ยกเลิกโดยผู้ใช้ (Kill Process)"
        _WHISPER_LIVE_JOBS[safe_jid]["updated_at"] = now_str()
    killed = False
    if nid and node_ws_registry.is_online(nid):
        try:
            await node_ws_registry.call(
                nid,
                "exec_cmd",
                {"command": f"pkill -f 'whisper_job_{safe_jid}' || true"},
                timeout=10.0,
            )
            killed = True
        except Exception:
            pass
    return {"ok": True, "job_id": safe_jid, "killed_on_worker": killed}


async def _transcribe_via_groq(
    staged_path: Path,
    ext: str,
    language: str,
    safe_jid: str,
    groq_key: str,
    groq_whisper_model: str,
    filename: str,
    size_bytes: int,
) -> dict[str, Any]:
    chunk_dir = Path(tempfile.gettempdir()) / f"groq_chunks_{safe_jid}_{uuid.uuid4().hex[:6]}"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    chunk_pattern = str(chunk_dir / f"groq_chunk_{safe_jid}_%03d.mp3")
    t0 = time.perf_counter()

    _WHISPER_LIVE_JOBS[safe_jid] = {
        "job_id": safe_jid,
        "filename": filename,
        "size_bytes": size_bytes,
        "language": language,
        "worker_name": "Groq Cloud LPU",
        "gpu_name": "Groq LPU",
        "status": "running",
        "phase": "กำลังแปลงและแบ่งไฟล์เสียงเป็น 10 นาที MP3 (ffmpeg)...",
        "progress_pct": 8,
        "processed_sec": 0.0,
        "duration_sec": 0.0,
        "segments_count": 0,
        "latest_text": "",
        "device": "groq-lpu",
        "model": groq_whisper_model,
        "started_ts": time.time(),
        "elapsed_sec": 0.0,
        "started_at": now_str(),
        "updated_at": now_str(),
    }

    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(staged_path),
            "-vn",
            "-af",
            "highpass=f=80,lowpass=f=7600,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-b:a",
            "64k",
            "-f",
            "segment",
            "-segment_time",
            "600",
            chunk_pattern,
        ]
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=600,
            check=False,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or b"").decode("utf-8", errors="replace")[-300:]
            raise RuntimeError(f"ffmpeg split failed: {err_tail.strip()}")

        chunk_files = sorted(chunk_dir.glob(f"groq_chunk_{safe_jid}_*.mp3"))
        if not chunk_files:
            raise RuntimeError("ไม่พบไฟล์เสียงหลังแปลงด้วย ffmpeg")

        total_chunks = len(chunk_files)
        sem = asyncio.Semaphore(3)
        completed_chunks = 0
        lang_arg = None if (not language or language == "auto") else language[:8]
        headers = {"Authorization": f"Bearer {groq_key}"}

        async def _send_chunk(idx: int, cpath: Path) -> tuple[int, dict[str, Any]]:
            nonlocal completed_chunks
            async with sem:
                form_data: dict[str, Any] = {
                    "model": groq_whisper_model,
                    "response_format": "verbose_json",
                    "temperature": "0",
                }
                if lang_arg:
                    form_data["language"] = lang_arg
                if lang_arg in ("th", None):
                    form_data["prompt"] = GROQ_THAI_WHISPER_PROMPT

                chunk_bytes = await asyncio.to_thread(cpath.read_bytes)
                files = {"file": (cpath.name, chunk_bytes, "audio/mpeg")}
                async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
                    resp = await client.post(
                        f"{GROQ_API_BASE}/audio/transcriptions",
                        headers=headers,
                        data=form_data,
                        files=files,
                    )
                if resp.status_code >= 400:
                    raise RuntimeError(f"Groq Whisper HTTP {resp.status_code}: {resp.text[:300]}")
                body = resp.json()
                completed_chunks += 1
                if safe_jid in _WHISPER_LIVE_JOBS:
                    pct = min(96, max(15, int(15 + (completed_chunks / float(total_chunks)) * 80)))
                    segs_now = body.get("segments") or []
                    latest = ""
                    if segs_now and isinstance(segs_now[-1], dict):
                        latest = str(segs_now[-1].get("text") or "").strip()[:140]
                    elif body.get("text"):
                        latest = str(body.get("text"))[:140]
                    _WHISPER_LIVE_JOBS[safe_jid].update({
                        "phase": f"Groq Whisper Chunk {completed_chunks}/{total_chunks}",
                        "progress_pct": pct,
                        "processed_sec": round(completed_chunks * 600.0, 1),
                        "segments_count": _WHISPER_LIVE_JOBS[safe_jid].get("segments_count", 0) + len(segs_now),
                        "latest_text": latest,
                        "elapsed_sec": round(time.time() - _WHISPER_LIVE_JOBS[safe_jid]["started_ts"], 1),
                        "updated_at": now_str(),
                    })
                return idx, body

        results = await asyncio.gather(*(_send_chunk(i, p) for i, p in enumerate(chunk_files)))
        results.sort(key=lambda x: x[0])

        all_segments: list[dict[str, Any]] = []
        all_lines: list[str] = []
        prev_clean = ""
        total_dur = 0.0
        detected_lang = lang_arg or "th"

        for idx, body in results:
            offset = idx * 600.0
            c_dur = float(body.get("duration") or 0.0)
            total_dur = max(total_dur, offset + c_dur)
            if body.get("language"):
                detected_lang = str(body["language"])
            segs = body.get("segments") or []
            if segs:
                for seg in segs:
                    raw_t = str(seg.get("text") or "").strip()
                    txt = _clean_whisper_text(raw_t, prev_clean)
                    if not txt:
                        continue
                    prev_clean = txt
                    st = round(offset + float(seg.get("start") or 0.0), 2)
                    en = round(offset + float(seg.get("end") or 0.0), 2)
                    mins, secs = divmod(max(0, int(st)), 60)
                    ts = f"[{mins:02d}:{secs:02d}]"
                    all_segments.append({"start": st, "end": en, "timestamp": ts, "text": txt})
                    all_lines.append(f"{ts} {txt}")
            else:
                txt = _clean_whisper_text(str(body.get("text") or ""), prev_clean)
                if txt:
                    prev_clean = txt
                    mins, secs = divmod(max(0, int(offset)), 60)
                    ts = f"[{mins:02d}:{secs:02d}]"
                    all_segments.append({"start": offset, "end": round(offset + c_dur, 2), "timestamp": ts, "text": txt})
                    all_lines.append(f"{ts} {txt}")

        if safe_jid in _WHISPER_LIVE_JOBS:
            _WHISPER_LIVE_JOBS[safe_jid].update({
                "status": "completed",
                "phase": "ถอดเสียงเสร็จสมบูรณ์ (Groq Cloud LPU)",
                "progress_pct": 100,
                "duration_sec": round(total_dur, 2),
                "processed_sec": round(total_dur, 2),
                "segments_count": len(all_segments),
                "elapsed_sec": round(time.perf_counter() - t0, 1),
                "updated_at": now_str(),
            })

        return {
            "ok": True,
            "transcript": "\n".join(all_lines).strip(),
            "segments": all_segments,
            "language": detected_lang,
            "duration_sec": round(total_dur, 2),
            "worker_name": "Groq Cloud LPU",
            "device": "groq-lpu",
            "model": groq_whisper_model,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    finally:
        for f in chunk_dir.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            chunk_dir.rmdir()
        except OSError:
            pass


@app.post("/v1/audio/transcriptions")
async def v1_audio_transcriptions(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    caller = resolve_gateway_caller(request, required_scope="llm")
    ip = get_client_ip(request)

    form = await request.form()
    up = form.get("file")
    if up is None or not hasattr(up, "read"):
        raise HTTPException(status_code=400, detail="กรุณาแนบไฟล์เสียงในฟิลด์ 'file'")

    filename = getattr(up, "filename", "audio.mp3") or "audio.mp3"
    ext = re.sub(r"[^a-zA-Z0-9.]", "", Path(filename).suffix.lower())[:12] or ".mp3"
    language = re.sub(r"[^a-zA-Z0-9_-]", "", str(form.get("language") or "auto").strip().lower())[:10] or "auto"
    raw_jid = str(form.get("job_id") or uuid.uuid4().hex[:12])
    safe_jid = re.sub(r"[^a-zA-Z0-9_-]", "", raw_jid)[:64]

    _AUDIO_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    staged_path = _AUDIO_STAGE_DIR / f"{token}{ext}"

    total = 0
    max_bytes = 150 * 1024 * 1024
    groq_cfg = _get_groq_config()
    try:
        with open(staged_path, "wb") as f_out:
            while True:
                chunk = await up.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(status_code=413, detail="ขนาดไฟล์เสียงเกิน 150 MB")
                f_out.write(chunk)
        if total <= 0:
            raise HTTPException(status_code=400, detail="ไฟล์เสียงว่างเปล่า")

        # 1) Try Groq Cloud Whisper first when enabled & whisper_provider in ("auto", "groq")
        if groq_cfg["enabled"] and groq_cfg["api_key"] and groq_cfg["whisper_provider"] in ("auto", "groq"):
            try:
                groq_res = await _transcribe_via_groq(
                    staged_path=staged_path,
                    ext=ext,
                    language=language,
                    safe_jid=safe_jid,
                    groq_key=groq_cfg["api_key"],
                    groq_whisper_model=groq_cfg["whisper_model"],
                    filename=filename,
                    size_bytes=total,
                )
                log_gateway_request(
                    api_key_id=caller["api_key_id"],
                    user_id=caller["user_id"],
                    node_id=None,
                    endpoint="/v1/audio/transcriptions",
                    model_name=f"groq:{groq_cfg['whisper_model']}",
                    status_code=200,
                    latency_ms=float(groq_res.get("latency_ms") or 0.0),
                    request_preview=f"audio:{filename} ({total} bytes) lang={language}",
                    response_preview=str(groq_res.get("transcript") or "")[:600],
                    client_ip=ip,
                )
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return JSONResponse(status_code=200, content=groq_res, headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"})
            except Exception as groq_exc:
                if groq_cfg["whisper_provider"] == "groq":
                    try:
                        staged_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return JSONResponse(status_code=502, content={"error": {"message": f"Groq Whisper error: {groq_exc}"}})
                # Otherwise whisper_provider == "auto" -> seamlessly fall back to Colab GPU!
    except HTTPException:
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    # 2) Smart routing to Colab GPU: Dedicated Whisper GPU node -> Any Colab GPU node -> Other WS node
    nodes = select_online_nodes(require_ocr=False)
    ws_nodes = [n for n in nodes if node_ws_registry.is_online(int(n["id"]))]
    def _whisper_node_rank(n: dict[str, Any]) -> tuple[int, int]:
        name_l = (n.get("node_name") or "").lower()
        mods_l = (n.get("supported_models") or "").lower()
        gpu_l = (n.get("gpu_name") or "").lower()
        if "whisper" in name_l or "audio" in name_l or "whisper" in mods_l:
            tier = 0
        elif "colab" in name_l or "t4" in gpu_l or "gpu" in gpu_l:
            tier = 1
        else:
            tier = 2
        return (tier, int(n.get("priority") or 99))
    ws_nodes.sort(key=_whisper_node_rank)
    if ws_nodes:
        _record_node_activity(ws_nodes[0]["id"])
    if not ws_nodes:
        asyncio.create_task(_trigger_colab_auto_wake(reason="whisper_audio"))
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        return JSONResponse(status_code=503, content={"error": {"message": "ไม่มี Colab GPU Worker ออนไลน์สำหรับถอดเสียง Whisper"}})

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    try:

        node = ws_nodes[0]
        nid = int(node["id"])
        worker_name = node.get("node_name") or f"node-{nid}"

        _AUDIO_STAGE_TOKENS[token] = staged_path
        _WHISPER_FUTURES[token] = fut
        _WHISPER_JOB_TOKENS[safe_jid] = token
        _WHISPER_TOKEN_TO_JOB[token] = safe_jid
        _WHISPER_ACTIVE_NODES[safe_jid] = nid
        _WHISPER_LIVE_JOBS[safe_jid] = {
            "job_id": safe_jid,
            "filename": filename,
            "size_bytes": total,
            "language": language,
            "worker_name": worker_name,
            "gpu_name": node.get("gpu_name") or "",
            "status": "running",
            "phase": f"กำลังส่งงานไปยัง {worker_name}...",
            "progress_pct": 2,
            "processed_sec": 0.0,
            "duration_sec": 0.0,
            "segments_count": 0,
            "latest_text": "",
            "device": "cuda",
            "model": "faster-whisper-small",
            "started_ts": time.time(),
            "elapsed_sec": 0.0,
            "started_at": now_str(),
            "updated_at": now_str(),
        }
        # Trim old live jobs history to 30 entries
        if len(_WHISPER_LIVE_JOBS) > 30:
            oldest = sorted(_WHISPER_LIVE_JOBS.items(), key=lambda kv: kv[1].get("started_ts", 0))[:-30]
            for k_old, _ in oldest:
                _WHISPER_LIVE_JOBS.pop(k_old, None)

        stage_url = f"https://ai.nutthawut.dev/api/internal/audio-stage/{token}"
        runner_url = "https://ai.nutthawut.dev/api/internal/whisper-runner.py"
        callback_url = f"https://ai.nutthawut.dev/api/internal/whisper-callback/{token}"
        progress_url = f"https://ai.nutthawut.dev/api/internal/whisper-progress/{token}"
        t0 = time.perf_counter()

        # Launch asynchronously on Colab via nohup with CUDA 12 libcublas/cudnn paths exported!
        launch_cmd = (
            "CUDA_LIBS=$(python3 -c \"import glob; print(':'.join(sorted(set(glob.glob('/usr/local/lib/python*/dist-packages/nvidia/*/lib') + ['/usr/local/lib/ollama/cuda_v12']))))\"); "
            f"curl -sS '{runner_url}' -o /tmp/whisper_job_{safe_jid}.py && "
            f"LD_LIBRARY_PATH=\"$CUDA_LIBS:$LD_LIBRARY_PATH\" nohup python3 /tmp/whisper_job_{safe_jid}.py '{stage_url}' '{ext}' '{language}' '{callback_url}' '{progress_url}' "
            f">/tmp/whisper_job_{safe_jid}.log 2>&1 </dev/null & echo LAUNCHED"
        )
        launch_res = await node_ws_registry.call(nid, "exec_cmd", {"command": launch_cmd}, timeout=25.0)
        if "LAUNCHED" not in str((launch_res or {}).get("stdout") or ""):
            raise RuntimeError(f"Failed to launch Colab Whisper job: {(launch_res or {}).get('stderr') or launch_res}")

        try:
            parsed = await asyncio.wait_for(fut, timeout=1500.0)
        except asyncio.TimeoutError:
            raise RuntimeError("Colab GPU Whisper timed out after 25 minutes")

        lat = round((time.perf_counter() - t0) * 1000.0, 1)
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            if safe_jid in _WHISPER_LIVE_JOBS and _WHISPER_LIVE_JOBS[safe_jid]["status"] == "running":
                _WHISPER_LIVE_JOBS[safe_jid]["status"] = "failed"
                _WHISPER_LIVE_JOBS[safe_jid]["phase"] = str((parsed or {}).get("error") or "Error")[:200]
                _WHISPER_LIVE_JOBS[safe_jid]["elapsed_sec"] = round(lat / 1000.0, 1)
            raise RuntimeError(str((parsed or {}).get("error") or "Colab Whisper returned error"))

        parsed["worker_name"] = worker_name
        parsed["gpu_name"] = node.get("gpu_name") or ""
        parsed["latency_ms"] = lat

        if safe_jid in _WHISPER_LIVE_JOBS:
            _WHISPER_LIVE_JOBS[safe_jid].update({
                "status": "completed",
                "phase": f"ถอดเสียงสำเร็จ ({parsed.get('device')})",
                "progress_pct": 100,
                "duration_sec": parsed.get("duration_sec") or 0,
                "processed_sec": parsed.get("duration_sec") or 0,
                "segments_count": len(parsed.get("segments") or []),
                "device": parsed.get("device") or "cuda",
                "model": parsed.get("model") or "faster-whisper-small",
                "elapsed_sec": round(lat / 1000.0, 1),
                "updated_at": now_str(),
            })

        log_gateway_request(
            api_key_id=caller["api_key_id"],
            user_id=caller["user_id"],
            node_id=nid,
            endpoint="/v1/audio/transcriptions",
            model_name=parsed.get("model") or "whisper",
            status_code=200,
            latency_ms=lat,
            request_preview=f"audio={filename} ({total} bytes) lang={language}",
            response_preview=f"dur={parsed.get('duration_sec')}s device={parsed.get('device')} batched={parsed.get('batched')} len={len(parsed.get('transcript') or '')}",
            client_ip=ip,
        )
        return JSONResponse(status_code=200, content=parsed, headers={"Access-Control-Allow-Origin": request.headers.get("origin") or "*"})
    except HTTPException:
        raise
    except Exception as exc:
        if safe_jid in _WHISPER_LIVE_JOBS and _WHISPER_LIVE_JOBS[safe_jid]["status"] == "running":
            _WHISPER_LIVE_JOBS[safe_jid]["status"] = "failed"
            _WHISPER_LIVE_JOBS[safe_jid]["phase"] = str(exc)[:200]
        return JSONResponse(status_code=502, content={"error": {"message": f"Colab Whisper failed: {exc}"}})
    finally:
        _WHISPER_ACTIVE_NODES.pop(safe_jid, None)
        _WHISPER_JOB_TOKENS.pop(safe_jid, None)
        _WHISPER_TOKEN_TO_JOB.pop(token, None)
        _WHISPER_FUTURES.pop(token, None)
        _AUDIO_STAGE_TOKENS.pop(token, None)
        if staged_path.exists():
            try:
                staged_path.unlink()
            except OSError:
                pass


# ==================== Admin: Users, Settings & Alert Webhooks ====================
@app.get("/api/admin/users")
def admin_list_users(_: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, username, email, full_name, role, is_active, failed_attempts, last_login, created_at FROM users ORDER BY id DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["is_active"] = bool(d.get("is_active", 1))
        out.append(d)
    return {"users": out}


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(user_id: int, payload: AdminUserUpdateIn, admin: dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบผู้ใช้ที่ระบุ")
        updates: list[str] = []
        params: list[Any] = []
        if payload.role is not None:
            if user_id == admin["id"] and payload.role != "admin":
                raise HTTPException(status_code=400, detail="ไม่สามารถลดสิทธิ์บัญชี Admin ของตัวเองได้")
            updates.append("role=?")
            params.append(payload.role)
        if payload.is_active is not None:
            if user_id == admin["id"] and not payload.is_active:
                raise HTTPException(status_code=400, detail="ไม่สามารถระงับบัญชีตัวเองได้")
            updates.append("is_active=?")
            params.append(1 if payload.is_active else 0)
            if payload.is_active:
                updates.append("failed_attempts=0, locked_until=NULL")
        if payload.full_name is not None:
            updates.append("full_name=?")
            params.append(payload.full_name.strip())
        if payload.reset_password:
            pw_err = validate_password_strength(payload.reset_password)
            if pw_err:
                raise HTTPException(status_code=400, detail=pw_err)
            updates.append("password_hash=?")
            params.append(hash_password(payload.reset_password))
        if updates:
            params.append(user_id)
            conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=?", params)
    return {"ok": True}


@app.get("/api/admin/settings")
def admin_get_settings(_: dict[str, Any] = Depends(require_admin)):
    s = get_all_settings()
    g = _get_groq_config()
    return {
        "lb_strategy": s.get("lb_strategy", "least_latency"),
        "alert_webhook_url": s.get("alert_webhook_url", ""),
        "alert_webhook_type": s.get("alert_webhook_type", "discord"),
        "fallback_enabled": s.get("fallback_enabled", "false") == "true",
        "fallback_provider": s.get("fallback_provider", "gemini"),
        "has_fallback_api_key": bool(s.get("fallback_api_key")),
        "retention_days": int(s.get("retention_days", "30") or "30"),
        "groq_enabled": g["enabled"],
        "has_groq_api_key": bool(g["api_key"]),
        "groq_api_key_masked": _mask_secret(g["api_key"]),
        "groq_llm_model": g["llm_model"],
        "groq_whisper_model": g["whisper_model"],
        "llm_provider": g["llm_provider"],
        "whisper_provider": g["whisper_provider"],
    }


@app.patch("/api/admin/settings")
def admin_update_settings(payload: SettingsUpdateIn, _: dict[str, Any] = Depends(require_admin)):
    if payload.lb_strategy is not None:
        set_setting("lb_strategy", payload.lb_strategy)
    if payload.alert_webhook_url is not None:
        set_setting("alert_webhook_url", payload.alert_webhook_url.strip())
    if payload.alert_webhook_type is not None:
        set_setting("alert_webhook_type", payload.alert_webhook_type)
    if payload.fallback_enabled is not None:
        set_setting("fallback_enabled", "true" if payload.fallback_enabled else "false")
    if payload.fallback_provider is not None:
        set_setting("fallback_provider", payload.fallback_provider.strip())
    if payload.fallback_api_key is not None and payload.fallback_api_key.strip():
        set_setting("fallback_api_key", payload.fallback_api_key.strip())
    if payload.retention_days is not None:
        set_setting("retention_days", str(payload.retention_days))
    if payload.groq_api_key is not None and payload.groq_api_key.strip():
        set_setting("groq_api_key", payload.groq_api_key.strip())
    if payload.groq_enabled is not None:
        set_setting("groq_enabled", "1" if _is_truthy_setting(payload.groq_enabled) else "0")
    if payload.groq_llm_model is not None and payload.groq_llm_model.strip():
        set_setting("groq_llm_model", payload.groq_llm_model.strip())
    if payload.groq_whisper_model is not None and payload.groq_whisper_model.strip():
        set_setting("groq_whisper_model", payload.groq_whisper_model.strip())
    if payload.llm_provider is not None:
        lp = payload.llm_provider.strip().lower()
        if lp in ("auto", "groq", "gemini", "colab", "local"):
            set_setting("llm_provider", lp)
    if payload.whisper_provider is not None:
        wp = payload.whisper_provider.strip().lower()
        if wp in ("auto", "groq", "colab"):
            set_setting("whisper_provider", wp)
    return {"ok": True}


@app.post("/api/admin/test-groq")
async def admin_test_groq(
    payload: Optional[TestGroqIn] = Body(default=None),
    _: dict[str, Any] = Depends(require_admin),
):
    g = _get_groq_config()
    api_key = ((payload.groq_api_key if payload else None) or "").strip() or g["api_key"]
    llm_model = ((payload.groq_llm_model if payload else None) or "").strip() or g["llm_model"]
    if not api_key:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ระบุ Groq API Key (gsk_...)")

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            m_resp = await client.get(f"{GROQ_API_BASE}/models", headers=headers)
            if m_resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Groq /models HTTP {m_resp.status_code}: {m_resp.text[:250]}")
            m_data = (m_resp.json() or {}).get("data") or []
            all_models = [str(m.get("id")) for m in m_data if isinstance(m, dict) and m.get("id")]
            whisper_models = [m for m in all_models if "whisper" in m.lower()]
            llm_models = [m for m in all_models if "whisper" not in m.lower() and "guard" not in m.lower()]

            c_resp = await client.post(
                f"{GROQ_API_BASE}/chat/completions",
                headers=headers,
                json={
                    "model": llm_model,
                    "messages": [{"role": "user", "content": "ตอบสั้นๆ เป็นภาษาไทยว่า: เชื่อมต่อ Groq สำเร็จ"}],
                    "max_tokens": 40,
                    "temperature": 0.1,
                },
            )
            if c_resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Groq Chat HTTP {c_resp.status_code}: {c_resp.text[:250]}")
            c_body = c_resp.json() or {}
            reply = str((((c_body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")).strip()
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        _GROQ_LAST_RL.clear()
        _GROQ_LAST_RL.update({
            "limit_requests": c_resp.headers.get("x-ratelimit-limit-requests"),
            "remaining_requests": c_resp.headers.get("x-ratelimit-remaining-requests"),
            "limit_tokens": c_resp.headers.get("x-ratelimit-limit-tokens"),
            "remaining_tokens": c_resp.headers.get("x-ratelimit-remaining-tokens"),
            "reset_tokens": c_resp.headers.get("x-ratelimit-reset-tokens"),
            "tested_at": now_str(),
            "latency_ms": latency_ms,
        })
        return {
            "ok": True,
            "models_count": len(all_models),
            "whisper_models": whisper_models,
            "llm_models": llm_models[:20],
            "model_tested": llm_model,
            "latency_ms": latency_ms,
            "reply": reply,
            "rate_limits": dict(_GROQ_LAST_RL),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"เชื่อมต่อ Groq ไม่สำเร็จ: {exc}")


class GroqConfigIn(BaseModel):
    groq_enabled: Optional[bool] = None
    groq_api_key: Optional[str] = Field(None, max_length=300)
    groq_llm_model: Optional[str] = Field(None, max_length=120)
    groq_whisper_model: Optional[str] = Field(None, max_length=120)
    llm_provider: Optional[str] = Field(None, pattern="^(auto|groq|gemini|colab|local)$")
    whisper_provider: Optional[str] = Field(None, pattern="^(auto|groq|colab)$")


def _provider_usage_today(prefix: str) -> dict[str, Any]:
    today_start = now_dt().replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    out = {"requests_today": 0, "errors_today": 0, "tokens_today": 0, "avg_latency_ms": 0.0}
    try:
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) AS errs,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS toks,
                       COALESCE(AVG(CASE WHEN status_code < 400 THEN latency_ms END), 0) AS lat
                FROM request_logs
                WHERE created_at >= ? AND (LOWER(model_name) LIKE ? OR LOWER(model_name) LIKE ?)
                """,
                (today_start, f"{prefix}:%", f"{prefix}/%"),
            ).fetchone()
            if row:
                out = {
                    "requests_today": int(row["cnt"] or 0),
                    "errors_today": int(row["errs"] or 0),
                    "tokens_today": int(row["toks"] or 0),
                    "avg_latency_ms": round(float(row["lat"] or 0.0), 1),
                }
    except Exception:
        pass
    return out


@app.get("/api/groq/status")
def get_groq_status(_: dict[str, Any] = Depends(get_current_user)):
    g = _get_groq_config()
    return {
        "enabled": g["enabled"],
        "has_api_key": bool(g["api_key"]),
        "api_key_masked": _mask_secret(g["api_key"]),
        "llm_model": g["llm_model"],
        "whisper_model": g["whisper_model"],
        "llm_provider": g["llm_provider"],
        "whisper_provider": g["whisper_provider"],
        **_provider_usage_today("groq"),
        "rate_limits": dict(_GROQ_LAST_RL),
    }


class GeminiConfigIn(BaseModel):
    gemini_enabled: Optional[bool] = None
    gemini_api_key: Optional[str] = Field(None, max_length=300)
    gemini_llm_model: Optional[str] = Field(None, max_length=120)


class GeminiTestIn(BaseModel):
    gemini_api_key: Optional[str] = Field(None, max_length=300)
    gemini_llm_model: Optional[str] = Field(None, max_length=120)


@app.get("/api/gemini/status")
def get_gemini_status(_: dict[str, Any] = Depends(get_current_user)):
    gm = _get_gemini_config()
    return {
        "enabled": gm["enabled"],
        "has_api_key": bool(gm["api_key"]),
        "api_key_masked": _mask_secret(gm["api_key"]),
        "llm_model": gm["llm_model"],
        **_provider_usage_today("gemini"),
        "last_test": json.loads(get_setting("gemini_last_test", "{}") or "{}"),
    }


@app.post("/api/gemini/config")
def save_gemini_config(payload: GeminiConfigIn, user: dict[str, Any] = Depends(require_admin)):
    if payload.gemini_api_key is not None and payload.gemini_api_key.strip():
        set_setting("gemini_api_key", payload.gemini_api_key.strip())
    if payload.gemini_enabled is not None:
        set_setting("gemini_enabled", "1" if payload.gemini_enabled else "0")
    if payload.gemini_llm_model is not None and payload.gemini_llm_model.strip():
        set_setting("gemini_llm_model", payload.gemini_llm_model.strip())
    return {"ok": True, **get_gemini_status(user)}


@app.post("/api/gemini/test")
async def test_gemini(payload: Optional[GeminiTestIn] = Body(default=None), _: dict[str, Any] = Depends(require_admin)):
    gm = _get_gemini_config()
    api_key = ((payload.gemini_api_key if payload else None) or "").strip() or gm["api_key"]
    model = ((payload.gemini_llm_model if payload else None) or "").strip() or gm["llm_model"]
    if not api_key:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ระบุ Google AI API Key (AIza...)")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            m_resp = await client.get(f"{GEMINI_OPENAI_BASE}/models", headers=headers)
            if m_resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Google AI /models HTTP {m_resp.status_code}: {m_resp.text[:250]}")
            ids = [str(m.get("id") or "").replace("models/", "") for m in ((m_resp.json() or {}).get("data") or []) if isinstance(m, dict)]
            chat_models = sorted({i for i in ids if i.startswith("gemini") and not any(x in i for x in ("embedding", "tts", "image", "live", "audio"))})
            c_resp = await client.post(
                f"{GEMINI_OPENAI_BASE}/chat/completions",
                headers=headers,
                json={"model": model, "messages": [{"role": "user", "content": "ตอบสั้นๆ เป็นภาษาไทยว่า: เชื่อมต่อ Google AI สำเร็จ"}], "max_tokens": 60},
            )
            if c_resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Google AI Chat HTTP {c_resp.status_code}: {c_resp.text[:250]}")
            body = c_resp.json() or {}
            if isinstance(body, list) and body:
                body = body[0]
            reply = str((((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")).strip()
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = {"ok": True, "models_count": len(chat_models), "llm_models": chat_models[:30], "model_tested": model,
                  "latency_ms": latency_ms, "reply": reply, "tested_at": now_str()}
        set_setting("gemini_last_test", json.dumps({k: result[k] for k in ("ok", "model_tested", "latency_ms", "tested_at", "models_count")}, ensure_ascii=False))
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"เชื่อมต่อ Google AI ไม่สำเร็จ: {exc}")


@app.get("/api/groq/status-legacy", include_in_schema=False)
def _get_groq_status_legacy(_: dict[str, Any] = Depends(get_current_user)):
    g = _get_groq_config()
    today_start = now_dt().replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    req_today = 0
    tok_today = 0
    avg_lat = 0.0
    try:
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS toks,
                       COALESCE(AVG(latency_ms), 0) AS lat
                FROM request_logs
                WHERE created_at >= ? AND LOWER(model_name) LIKE 'groq/%'
                """,
                (today_start,),
            ).fetchone()
            if row:
                req_today = int(row["cnt"] or 0)
                tok_today = int(row["toks"] or 0)
                avg_lat = round(float(row["lat"] or 0.0), 1)
    except Exception:
        pass
    return {
        "enabled": g["enabled"],
        "has_api_key": bool(g["api_key"]),
        "api_key_masked": _mask_secret(g["api_key"]),
        "llm_model": g["llm_model"],
        "whisper_model": g["whisper_model"],
        "llm_provider": g["llm_provider"],
        "whisper_provider": g["whisper_provider"],
        "requests_today": req_today,
        "tokens_today": tok_today,
        "avg_latency_ms": avg_lat,
        "rate_limits": dict(_GROQ_LAST_RL),
    }


@app.post("/api/groq/config")
def save_groq_config(payload: GroqConfigIn, _: dict[str, Any] = Depends(require_admin)):
    if payload.groq_enabled is not None:
        set_setting("groq_enabled", "1" if payload.groq_enabled else "0")
    if payload.groq_api_key is not None and payload.groq_api_key.strip():
        set_setting("groq_api_key", payload.groq_api_key.strip())
    if payload.groq_llm_model is not None and payload.groq_llm_model.strip():
        set_setting("groq_llm_model", payload.groq_llm_model.strip())
    if payload.groq_whisper_model is not None and payload.groq_whisper_model.strip():
        set_setting("groq_whisper_model", payload.groq_whisper_model.strip())
    if payload.llm_provider is not None:
        set_setting("llm_provider", payload.llm_provider.strip().lower())
    if payload.whisper_provider is not None:
        set_setting("whisper_provider", payload.whisper_provider.strip().lower())
    return {"ok": True, **get_groq_status()}


@app.post("/api/groq/test")
async def test_groq_from_fleet(
    payload: Optional[TestGroqIn] = Body(default=None),
    user: dict[str, Any] = Depends(require_admin),
):
    return await admin_test_groq(payload, user)


@app.post("/api/admin/test-webhook")
async def admin_test_webhook(payload: TestWebhookIn, _: dict[str, Any] = Depends(require_admin)):
    res = await send_alert_webhook(
        title="Test Alert — AI API Gateway",
        message="การเชื่อมต่อ Alert Webhook ทำงานปกติ! ระบบพร้อมแจ้งเตือนเมื่อ Colab Node หลุดหรือ VRAM เกิน 90%",
        severity="ok",
        override_url=payload.alert_webhook_url or "",
        override_type=payload.alert_webhook_type or "",
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail") or f"Webhook returned HTTP {res.get('status_code')}")
    return res


class ChatImageIn(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000)
    model: str = Field(default="gemini-2.5-flash-image", max_length=80)


@app.post("/api/chat/image")
async def generate_chat_image(payload: ChatImageIn, request: Request, user: dict[str, Any] = Depends(get_current_user)):
    gem_cfg = _get_gemini_config()
    if not gem_cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Google AI (Gemini) API Key")
    prompt = payload.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="กรุณาระบุคำอธิบายรูปภาพ")
    allowed_models = (
        "gemini-2.5-flash-image",
        "gemini-3.1-flash-image",
        "gemini-3-pro-image",
        "gemini-3.1-flash-lite-image",
    )
    model = payload.model.strip() if payload.model.strip() in allowed_models else "gemini-2.5-flash-image"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gem_cfg['api_key']}"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
    }
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=12.0)) as client:
            resp = await client.post(url, json=body)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"เชื่อมต่อ Google AI Image ไม่ได้: {exc}")
    lat = round((time.perf_counter() - t0) * 1000.0, 1)
    try:
        data = resp.json()
    except Exception:
        data = {}
    if resp.status_code >= 400:
        err_msg = ((data.get("error") or {}).get("message") if isinstance(data, dict) else "") or resp.text[:300]
        log_gateway_request(
            api_key_id=None, user_id=user["id"], node_id=None,
            endpoint="/api/chat/image", model_name=f"gemini:{model}", status_code=resp.status_code,
            latency_ms=lat, request_preview=prompt[:500], error_message=err_msg[:500],
            client_ip=get_client_ip(request),
        )
        raise HTTPException(status_code=resp.status_code, detail=f"สร้างรูปไม่สำเร็จ (HTTP {resp.status_code}): {err_msg}")
    parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    img_url = ""
    text_out = ""
    for p in parts:
        if "inlineData" in p and p["inlineData"].get("data"):
            mime = p["inlineData"].get("mimeType") or "image/png"
            img_url = f"data:{mime};base64,{p['inlineData']['data']}"
        elif "text" in p and p.get("text"):
            text_out += str(p["text"])
    if not img_url:
        raise HTTPException(status_code=502, detail="Google AI ไม่ได้ส่งรูปภาพกลับมา ลองปรับคำอธิบายอีกครั้ง")
    log_gateway_request(
        api_key_id=None, user_id=user["id"], node_id=None,
        endpoint="/api/chat/image", model_name=f"gemini:{model}", status_code=200,
        latency_ms=lat, request_preview=prompt[:500], response_preview=(text_out or "[image generated]")[:500],
        client_ip=get_client_ip(request),
    )
    return {"ok": True, "model": model, "text": text_out.strip(), "image_url": img_url, "latency_ms": lat}


VIDEO_DIR = Path(__file__).resolve().parent.parent / "data" / "generated_videos"
VIDEO_DIR.mkdir(parents=True, exist_ok=True)


class ChatVideoIn(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000)
    aspect_ratio: str = Field(default="16:9", pattern="^(16:9|9:16|1:1)$")
    num_frames: int = Field(default=33, ge=17, le=81)
    num_steps: int = Field(default=24, ge=12, le=40)
    enhance_prompt: bool = True
    target_backend: Optional[str] = Field(default=None, pattern="^(auto|vast|colab|split)$")
    negative_prompt: str = Field(default="", max_length=500)


@app.get("/api/media/videos")
def list_generated_videos(user: dict[str, Any] = Depends(get_current_user)):
    items: list[dict[str, Any]] = []
    if not VIDEO_DIR.exists():
        return {"ok": True, "videos": []}
    prompt_map: dict[str, str] = {}
    with db_session() as conn:
        for r in conn.execute(
            "SELECT request_preview, response_preview FROM request_logs WHERE endpoint='/api/chat/video' AND status_code=200 ORDER BY id DESC LIMIT 100"
        ).fetchall():
            resp = str(r["response_preview"] or "")
            m = re.search(r"/api/media/videos/([A-Za-z0-9_.-]+\.mp4)", resp)
            if m and m.group(1) not in prompt_map:
                prompt_map[m.group(1)] = str(r["request_preview"] or "").strip()
    files = sorted(VIDEO_DIR.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files[:60]:
        st = f.stat()
        items.append({
            "filename": f.name,
            "video_url": f"/api/media/videos/{f.name}",
            "prompt": prompt_map.get(f.name, ""),
            "size_kb": round(st.st_size / 1024, 1),
            "created_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return {"ok": True, "videos": items}


@app.api_route("/api/media/videos/{filename}", methods=["GET", "HEAD"], include_in_schema=False)
def serve_generated_video(filename: str):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "", filename)
    if not safe.endswith((".mp4", ".png")):
        raise HTTPException(status_code=404, detail="Not found")
    fpath = (VIDEO_DIR / safe).resolve()
    if not fpath.exists() or fpath.parent != VIDEO_DIR.resolve():
        raise HTTPException(status_code=404, detail="Video not found")
    mt = "image/png" if safe.endswith(".png") else "video/mp4"
    return FileResponse(str(fpath), media_type=mt, headers={"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"})


@app.delete("/api/media/videos/{filename}")
def delete_generated_video(filename: str, user: dict[str, Any] = Depends(get_current_user)):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "", filename)
    if not safe.endswith(".mp4"):
        raise HTTPException(status_code=404, detail="Not found")
    fpath = (VIDEO_DIR / safe).resolve()
    if not fpath.exists() or fpath.parent != VIDEO_DIR.resolve():
        raise HTTPException(status_code=404, detail="ไม่พบไฟล์วีดีโอ")
    fpath.unlink()
    return {"ok": True, "deleted": safe}


async def _enhance_video_ad_prompt(raw_prompt: str) -> str:
    """Turn a short Thai/English ad idea into a rich cinematic English prompt for Wan2.1."""
    sys_msg = (
        "You are an expert commercial video director. Rewrite the user's ad idea into ONE concise, vivid "
        "English text-to-video prompt (max 90 words) describing subject, motion, camera movement, lighting, "
        "mood, and cinematic commercial quality. Output ONLY the prompt text with no quotes or explanation."
    )
    groq_cfg = _get_groq_config()
    if groq_cfg["enabled"] and groq_cfg["api_key"]:
        try:
            sc, data, _ = await _call_groq_chat(
                {"model": groq_cfg["llm_model"], "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": raw_prompt}], "temperature": 0.6, "max_tokens": 200},
                groq_key=groq_cfg["api_key"],
                default_model=groq_cfg["llm_model"],
                force_model_map=True,
            )
            if sc < 400:
                txt = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass
    gem_cfg = _get_gemini_config()
    if gem_cfg["enabled"] and gem_cfg["api_key"]:
        try:
            sc, data, _ = await _call_gemini_chat(
                {"model": gem_cfg["llm_model"], "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": raw_prompt}], "temperature": 0.6},
                gem_cfg["api_key"], gem_cfg["llm_model"],
            )
            if sc < 400:
                txt = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass
    return raw_prompt


@app.post("/api/chat/video")
async def generate_chat_video(payload: ChatVideoIn, request: Request, user: dict[str, Any] = Depends(get_current_user)):
    target_node = _find_online_drama_node(prefer_backend=payload.target_backend)
    if not target_node:
        pref = (payload.target_backend or get_setting("video_compute_backend", "auto") or "auto").strip().lower()
        raise HTTPException(
            status_code=503,
            detail=f"ไม่พบเครื่องสร้างวีดีโอที่ออนไลน์สำหรับโหมด '{pref}' — เปิดเครื่อง Vast.ai A100 SXM4 ได้ที่ #vast หรือเปิด colab-video-ads ได้ที่ #nodes",
        )

    nid = int(target_node["id"])
    raw_prompt = payload.prompt.strip()
    final_prompt = await _enhance_video_ad_prompt(raw_prompt) if payload.enhance_prompt else raw_prompt
    t0 = time.perf_counter()
    try:
        res = await node_ws_registry.call(
            nid,
            "generate_video",
            {
                "prompt": final_prompt,
                "aspect_ratio": payload.aspect_ratio,
                "num_frames": payload.num_frames,
                "num_steps": payload.num_steps,
                "negative_prompt": payload.negative_prompt,
            },
            timeout=360.0,
        )
    except Exception as exc:
        log_gateway_request(
            api_key_id=None, user_id=user["id"], node_id=nid,
            endpoint="/api/chat/video", model_name="wan2.1-t2v-1.3b", status_code=502,
            latency_ms=(time.perf_counter() - t0) * 1000.0, request_preview=raw_prompt[:500],
            error_message=str(exc)[:500], client_ip=get_client_ip(request),
        )
        raise HTTPException(status_code=502, detail=f"สร้างวีดีโอไม่สำเร็จ: {exc}")

    b64 = str((res or {}).get("video_base64") or "")
    if not b64:
        raise HTTPException(status_code=502, detail="เครื่อง Colab ไม่ได้ส่งไฟล์วีดีโอกลับมา")
    fname = f"ad_{int(time.time())}_{uuid.uuid4().hex[:8]}.mp4"
    out_path = VIDEO_DIR / fname
    out_path.write_bytes(base64.b64decode(b64))
    video_url = f"/api/media/videos/{fname}"
    lat = round((time.perf_counter() - t0) * 1000.0, 1)
    log_gateway_request(
        api_key_id=None, user_id=user["id"], node_id=nid,
        endpoint="/api/chat/video", model_name=str((res or {}).get("model") or "wan2.1-t2v-1.3b"),
        status_code=200, latency_ms=lat, request_preview=raw_prompt[:500],
        response_preview=f"{video_url} ({(res or {}).get('duration_s')}s)",
        client_ip=get_client_ip(request),
    )
    return {
        "ok": True,
        "node_name": target_node["node_name"],
        "model": str((res or {}).get("model") or "wan2.1-t2v-1.3b"),
        "video_url": video_url,
        "enhanced_prompt": final_prompt,
        "aspect_ratio": payload.aspect_ratio,
        "duration_s": (res or {}).get("duration_s"),
        "width": (res or {}).get("width"),
        "height": (res or {}).get("height"),
        "latency_ms": lat,
    }


# ==================== Vast.ai GPU Cloud & Drama 4K Pipeline ====================
from . import vast_client as _vast

DRAMA_JOBS_KEY = "drama_pipeline_jobs_json"


def _get_vast_config() -> dict[str, Any]:
    s = get_all_settings()
    key = (s.get("vast_api_key") or "").strip()
    return {
        "api_key": key,
        "key_masked": f"{key[:6]}...{key[-4:]}" if len(key) > 12 else ("***" if key else ""),
        "default_gpu": (s.get("vast_default_gpu") or "A100 SXM4").strip() or "A100 SXM4",
        "min_vram_gb": int(s.get("vast_min_vram_gb") or 40),
        "max_price": float(s.get("vast_max_price") or 1.5),
        "disk_gb": int(s.get("vast_disk_gb") or 80),
        "auto_stop_minutes": int(s.get("vast_auto_stop_minutes") or 30),
    }


def _load_drama_jobs() -> list[dict[str, Any]]:
    raw = get_setting(DRAMA_JOBS_KEY, "")
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _save_drama_jobs(jobs: list[dict[str, Any]]) -> None:
    set_setting(DRAMA_JOBS_KEY, json.dumps(jobs[:30], ensure_ascii=False))


class VastConfigIn(BaseModel):
    vast_api_key: Optional[str] = Field(default=None, max_length=200)
    vast_default_gpu: Optional[str] = Field(default=None, max_length=80)
    vast_min_vram_gb: Optional[int] = Field(default=None, ge=16, le=320)
    vast_max_price: Optional[float] = Field(default=None, ge=0.05, le=20.0)
    vast_disk_gb: Optional[int] = Field(default=None, ge=30, le=1000)
    vast_auto_stop_minutes: Optional[int] = Field(default=None, ge=5, le=720)


class VastLaunchIn(BaseModel):
    offer_id: int
    label: str = Field(default="vast-a100-drama", max_length=60)
    disk_gb: int = Field(default=80, ge=30, le=500)


class VastActionIn(BaseModel):
    action: str = Field(..., pattern="^(start|stop|destroy)$")


class DramaPipelineIn(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000)
    aspect_ratio: str = Field(default="9:16", pattern="^(9:16|16:9|1:1)$")
    num_frames: int = Field(default=49, ge=17, le=81)
    num_steps: int = Field(default=28, ge=12, le=40)
    enhance_prompt: bool = True
    target_backend: Optional[str] = Field(default=None, pattern="^(auto|vast|colab|split)$")
    stage_keyframe: bool = True
    stage_video: bool = True
    stage_lipsync: bool = False
    stage_upscale_4k: bool = True
    audio_base64: str = Field(default="", max_length=15_000_000)


@app.get("/api/vast/worker-script")
def get_vast_worker_script():
    script_path = Path(__file__).resolve().parent.parent / "data" / "vast_drama_worker.py"
    if not script_path.exists():
        raise HTTPException(status_code=404, detail="Worker script not found")
    return Response(content=script_path.read_text(encoding="utf-8"), media_type="text/x-python; charset=utf-8")


_FX_CACHE: dict[str, Any] = {"rate": 34.0, "ts": 0.0}


async def _get_usd_thb_rate() -> float:
    now_m = time.monotonic()
    if _FX_CACHE["ts"] and (now_m - _FX_CACHE["ts"]) < 3600.0:
        return float(_FX_CACHE["rate"])
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get("https://open.er-api.com/v6/latest/USD")
            if r.status_code == 200:
                rate = float(((r.json() or {}).get("rates") or {}).get("THB") or 0)
                if 20.0 < rate < 60.0:
                    _FX_CACHE["rate"] = round(rate, 2)
                    _FX_CACHE["ts"] = now_m
    except Exception:
        pass
    return float(_FX_CACHE["rate"])


@app.get("/api/vast/status")
async def get_vast_status(user: dict[str, Any] = Depends(get_current_user)):
    cfg = _get_vast_config()
    fx = await _get_usd_thb_rate()
    if not cfg["api_key"]:
        return {
            "ok": True, "configured": False, "usd_thb_rate": fx,
            "config": {k: v for k, v in cfg.items() if k != "api_key"},
            "account": None, "instances": [], "offers": [],
        }
    account = None
    instances: list[dict[str, Any]] = []
    offers: list[dict[str, Any]] = []
    err = ""
    try:
        account, instances, offers = await asyncio.gather(
            _vast.get_user_info(cfg["api_key"]),
            _vast.list_instances(cfg["api_key"]),
            _vast.search_offers(
                cfg["api_key"], gpu_name=cfg["default_gpu"],
                min_vram_gb=cfg["min_vram_gb"], max_price=cfg["max_price"], limit=6,
            ),
        )
    except Exception as e:
        err = str(e)
    return {
        "ok": True,
        "configured": True,
        "usd_thb_rate": fx,
        "error": err,
        "config": {k: v for k, v in cfg.items() if k != "api_key"},
        "account": account,
        "instances": instances,
        "offers": offers,
    }


VAST_HISTORY_KEY = "vast_monitor_history_json"


def _load_vast_history() -> list[dict[str, Any]]:
    raw = get_setting(VAST_HISTORY_KEY, "")
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _record_vast_snapshot(
    credit_usd: float,
    total_dph_usd: float,
    running_count: int,
    cheapest_dph_usd: float,
    cpu_pct: float = 0.0,
    ram_pct: float = 0.0,
    gpu_util: float = 0.0,
) -> list[dict[str, Any]]:
    hist = _load_vast_history()
    now_ts = int(time.time())
    if hist and (now_ts - int(hist[-1].get("ts") or 0)) < 10:
        return hist
    hist.append({
        "ts": now_ts,
        "label": now_dt().strftime("%H:%M:%S"),
        "credit_usd": round(credit_usd, 4),
        "total_dph_usd": round(total_dph_usd, 4),
        "running_count": running_count,
        "cheapest_dph_usd": round(cheapest_dph_usd, 4),
        "cpu_pct": round(float(cpu_pct or 0.0), 1),
        "ram_pct": round(float(ram_pct or 0.0), 1),
        "gpu_util": round(float(gpu_util or 0.0), 1),
    })
    hist = hist[-120:]
    set_setting(VAST_HISTORY_KEY, json.dumps(hist))
    return hist


@app.get("/api/vast/monitor")
async def get_vast_monitor(_: dict[str, Any] = Depends(get_current_user)):
    cfg = _get_vast_config()
    fx = await _get_usd_thb_rate()
    if not cfg["api_key"]:
        return {
            "ok": True, "configured": False, "usd_thb_rate": fx,
            "summary": None, "instances": [], "alerts": [], "history": _load_vast_history(),
        }
    err = ""
    account = None
    instances: list[dict[str, Any]] = []
    offers: list[dict[str, Any]] = []
    try:
        account, instances, offers = await asyncio.gather(
            _vast.get_user_info(cfg["api_key"]),
            _vast.list_instances(cfg["api_key"]),
            _vast.search_offers(
                cfg["api_key"], gpu_name=cfg["default_gpu"],
                min_vram_gb=cfg["min_vram_gb"], max_price=cfg["max_price"], limit=6,
            ),
        )
    except Exception as e:
        err = str(e)

    # Match Vast instances with gateway WS nodes
    with db_session() as conn:
        vast_nodes = [dict(r) for r in conn.execute("SELECT id, node_name, status, gpu_name, vram_used_mb, vram_total_mb, last_heartbeat_at FROM colab_nodes WHERE node_type='vast'").fetchall()]
    node_by_name = {str(n["node_name"]): n for n in vast_nodes}
    workers_online = 0
    for inst in instances:
        matched = node_by_name.get(str(inst.get("label") or ""))
        ws_on = bool(matched and node_ws_registry.is_online(int(matched["id"])))
        if ws_on:
            workers_online += 1
        inst["worker_online"] = ws_on
        inst["worker_node_name"] = matched["node_name"] if matched else ""
        inst["dph_thb"] = round(float(inst.get("dph_total") or 0) * fx, 2)
        inst["vram_used_mb"] = int((matched or {}).get("vram_used_mb") or 0)
        inst["vram_total_mb"] = int((matched or {}).get("vram_total_mb") or (float(inst.get("vram_gb") or 0) * 1024))
        # Primary source for container CPU & RAM: Vast.ai API (avoids reading shared-host /proc/meminfo & 128 host cores)
        mem_u = inst.get("mem_usage_gb")
        mem_l = inst.get("mem_limit_gb") or inst.get("ram_gb")
        inst["live_ram_used_gb"] = round(float(mem_u), 2) if mem_u is not None else None
        inst["live_ram_total_gb"] = round(float(mem_l), 1) if mem_l else None
        inst["live_ram_pct"] = round((float(mem_u) / float(mem_l)) * 100.0, 1) if (mem_u is not None and mem_l and float(mem_l) > 0) else None
        inst["live_cpu_pct"] = inst.get("cpu_util")
        inst["live_cpu_cores"] = inst.get("cpu_cores_effective")
        # Pull real-time GPU / VRAM / Temp (and fallback container cgroup RAM if Vast API omitted it) directly from worker
        if ws_on and matched:
            try:
                cmd = (
                    "python3 -c \"import json,subprocess,shutil;"
                    "d={};"
                    "g=subprocess.check_output(['nvidia-smi','--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu','--format=csv,noheader,nounits'],text=True,timeout=2).strip().splitlines()[0].split(',');"
                    "d.update({'gpu_util':float(g[0]),'vram_used_mb':int(float(g[1])),'vram_total_mb':int(float(g[2])),'gpu_temp':int(float(g[3]))});"
                    "du=shutil.disk_usage('/');d['disk_used_gb']=round(du.used/1073741824,1);"
                    "print(json.dumps(d))\""
                )
                r_live = await node_ws_registry.call(int(matched["id"]), "exec_cmd", {"command": cmd}, timeout=6.0)
                if r_live and r_live.get("stdout"):
                    d = json.loads(str(r_live["stdout"]).strip().splitlines()[-1])
                    inst["gpu_util"] = d.get("gpu_util", inst.get("gpu_util"))
                    inst["gpu_temp"] = d.get("gpu_temp", inst.get("gpu_temp"))
                    inst["vram_used_mb"] = d.get("vram_used_mb", inst["vram_used_mb"])
                    inst["vram_total_mb"] = d.get("vram_total_mb", inst["vram_total_mb"])
                    if d.get("disk_used_gb") is not None:
                        inst["disk_usage_gb"] = d["disk_used_gb"]
            except Exception as e:
                logger.warning("Vast live telemetry fetch failed for node %s: %s", matched["id"], e)

    running = [i for i in instances if i.get("status") == "running"]
    total_dph_usd = round(sum(float(i.get("dph_total") or 0) for i in running), 4)
    total_dph_thb = round(total_dph_usd * fx, 2)
    credit_usd = float((account or {}).get("credit") or 0.0)
    credit_thb = round(credit_usd * fx, 2)
    cheapest_usd = float(offers[0]["dph_total"]) if offers else 0.0
    est_hours = round(credit_usd / total_dph_usd, 1) if total_dph_usd > 0 else (round(credit_usd / cheapest_usd, 1) if cheapest_usd > 0 else 0.0)

    alerts: list[dict[str, str]] = []
    if account is not None and credit_usd < 2.0:
        alerts.append({"level": "danger", "msg": f"เครดิต Vast.ai เหลือน้อยมาก (${credit_usd:.2f} / ฿{credit_thb:.2f}) — กรุณาเติมเครดิตก่อนเครื่องหยุด"})
    elif account is not None and credit_usd < 5.0:
        alerts.append({"level": "warning", "msg": f"เครดิต Vast.ai ต่ำกว่า $5 (${credit_usd:.2f} / ฿{credit_thb:.2f})"})
    for i in running:
        if not i.get("worker_online"):
            alerts.append({"level": "warning", "msg": f"Instance #{i['id']} ({i['label']}) กำลังรันและคิดค่าเช่า ฿{i['dph_thb']}/ชม. แต่ worker ยังไม่เชื่อมต่อ"})

    primary_run = running[0] if running else {}
    p_cpu = float(primary_run.get("live_cpu_pct") or primary_run.get("cpu_util") or 0.0)
    p_ram = float(primary_run.get("live_ram_pct") or 0.0)
    p_gpu = float(primary_run.get("gpu_util") or 0.0)
    history = (
        _record_vast_snapshot(credit_usd, total_dph_usd, len(running), cheapest_usd, p_cpu, p_ram, p_gpu)
        if account is not None
        else _load_vast_history()
    )
    return {
        "ok": True,
        "configured": True,
        "error": err,
        "usd_thb_rate": fx,
        "summary": {
            "credit_usd": round(credit_usd, 4),
            "credit_thb": credit_thb,
            "email": (account or {}).get("email") or "",
            "running_count": len(running),
            "total_instances": len(instances),
            "workers_online": workers_online,
            "total_dph_usd": total_dph_usd,
            "total_dph_thb": total_dph_thb,
            "daily_burn_thb": round(total_dph_thb * 24, 2),
            "monthly_burn_thb": round(total_dph_thb * 24 * 30, 0),
            "cheapest_dph_usd": cheapest_usd,
            "cheapest_dph_thb": round(cheapest_usd * fx, 2),
            "est_hours_remaining": est_hours,
        },
        "instances": instances,
        "alerts": alerts,
        "history": history,
    }


@app.get("/api/vast/offers")
async def get_vast_offers(
    gpu: str = "A100 SXM4",
    min_vram: int = 40,
    max_price: float = 2.0,
    limit: int = 10,
    _: dict[str, Any] = Depends(get_current_user),
):
    cfg = _get_vast_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Vast.ai API Key")
    try:
        offers = await _vast.search_offers(
            cfg["api_key"], gpu_name=gpu, min_vram_gb=min_vram, max_price=max_price, limit=limit
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"ค้นหาเครื่อง Vast.ai ไม่สำเร็จ: {e}")
    return {"ok": True, "gpu": gpu, "offers": offers}


@app.post("/api/vast/config")
def save_vast_config(payload: VastConfigIn, _: dict[str, Any] = Depends(require_admin)):
    if payload.vast_api_key is not None and payload.vast_api_key.strip():
        set_setting("vast_api_key", payload.vast_api_key.strip())
    if payload.vast_default_gpu is not None:
        set_setting("vast_default_gpu", payload.vast_default_gpu.strip() or "A100 SXM4")
    if payload.vast_min_vram_gb is not None:
        set_setting("vast_min_vram_gb", str(payload.vast_min_vram_gb))
    if payload.vast_max_price is not None:
        set_setting("vast_max_price", str(payload.vast_max_price))
    if payload.vast_disk_gb is not None:
        set_setting("vast_disk_gb", str(payload.vast_disk_gb))
    if payload.vast_auto_stop_minutes is not None:
        set_setting("vast_auto_stop_minutes", str(payload.vast_auto_stop_minutes))
    cfg = _get_vast_config()
    return {"ok": True, "config": {k: v for k, v in cfg.items() if k != "api_key"}}


@app.post("/api/vast/instances/launch")
async def launch_vast_instance(payload: VastLaunchIn, _: dict[str, Any] = Depends(require_admin)):
    import secrets as _secrets
    cfg = _get_vast_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Vast.ai API Key")
    raw_secret = "ndsec_" + _secrets.token_urlsafe(32)
    shash = hash_token(raw_secret)
    node_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", payload.label.strip()).strip("-") or f"vast-{payload.offer_id}"
    with db_session() as conn:
        existing = conn.execute("SELECT id FROM colab_nodes WHERE node_name=?", (node_name,)).fetchone()
        if existing:
            node_name = f"{node_name}-{int(time.time()) % 1000}"
        cur = conn.execute(
            """
            INSERT INTO colab_nodes (
                node_name, node_secret_hash, tunnel_url, gpu_name, vram_used_mb, vram_total_mb,
                supported_models, status, priority, latency_ms, uptime_seconds, created_at,
                node_type, runtime_tier, daily_token_limit
            ) VALUES (?, ?, '', 'Vast.ai A100 SXM4 (Booting)', 0, 0,
                      'drama-4k-pipeline,wan2.1-t2v-1.3b,sdxl-turbo,upscale-4k', 'OFFLINE', 15, 0, 0, ?,
                      'vast', 'Vast.ai A100 SXM4', 5000000)
            """,
            (node_name, shash, now_str()),
        )
        nid = cur.lastrowid
    onstart = (
        "export HF_HUB_DISABLE_XET=1 HF_HUB_ENABLE_HF_TRANSFER=1; "
        "unset HF_XET_HIGH_PERFORMANCE; "
        "pip -q install websockets || true; "
        "curl -fsSL --max-time 30 https://ai.nutthawut.dev/api/vast/worker-script -o /root/vast_drama_worker.py; "
        "nohup python3 /root/vast_drama_worker.py >/root/worker.log 2>&1 & "
        "(apt-get -qq update -y && apt-get -qq install -y ffmpeg curl >/dev/null 2>&1; "
        "python3 -c \"import importlib.metadata as m; pkgs=('torch','torchvision','torchaudio'); open('/tmp/torch_pin.txt','w').write('\\n'.join(f'{p}=={m.version(p)}' for p in pkgs if any(d.metadata.get('Name','').lower()==p for d in m.distributions())))\" || true; "
        "pip -q install -c /tmp/torch_pin.txt --upgrade-strategy only-if-needed 'diffusers>=0.32.2' 'transformers>=4.49.0' accelerate sentencepiece ftfy scipy 'imageio[ffmpeg]' protobuf spandrel opencv-python-headless bitsandbytes 'huggingface_hub[hf_transfer]' || true) >/root/deps.log 2>&1 &"
    )
    try:
        res = await _vast.create_instance(
            api_key=cfg["api_key"],
            offer_id=payload.offer_id,
            label=node_name,
            disk_gb=payload.disk_gb,
            onstart_cmd=onstart,
            env={
                "NODE_SECRET": raw_secret,
                "GATEWAY_WS_URL": "wss://ai.nutthawut.dev/internal/nodes/ws",
                "NODE_TYPE": "vast",
                "HF_HUB_DISABLE_XET": "1",
                "HF_HUB_ENABLE_HF_TRANSFER": "1",
            },
        )
    except Exception as e:
        with db_session() as conn:
            conn.execute("DELETE FROM colab_nodes WHERE id=?", (nid,))
        raise HTTPException(status_code=502, detail=f"เช่าเครื่อง Vast.ai ไม่สำเร็จ: {e}")
    return {"ok": True, "node_id": nid, "node_name": node_name, "vast": res}


@app.post("/api/vast/instances/{instance_id}/action")
async def vast_instance_action(instance_id: int, payload: VastActionIn, _: dict[str, Any] = Depends(require_admin)):
    cfg = _get_vast_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Vast.ai API Key")
    try:
        res = await _vast.instance_action(cfg["api_key"], instance_id, payload.action)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"สั่งงานเครื่อง {instance_id} ไม่สำเร็จ: {e}")
    return {"ok": True, "action": payload.action, "instance_id": instance_id, "vast": res}


@app.get("/api/drama/jobs")
def get_drama_jobs(_: dict[str, Any] = Depends(get_current_user)):
    return {"ok": True, "jobs": _load_drama_jobs()}


@app.post("/api/drama/pipeline")
async def run_drama_pipeline(payload: DramaPipelineIn, request: Request, user: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()]
    # Prefer online Vast.ai A100 node first, then online video Colab node
    vast_online = [r for r in rows if str(r.get("node_type") or "") == "vast" and node_ws_registry.is_online(int(r["id"]))]
    colab_vid_online = [
        r for r in rows
        if str(r.get("node_type") or "") != "local"
        and ("video" in str(r.get("node_name") or "").lower() or "wan" in str(r.get("supported_models") or "").lower())
        and node_ws_registry.is_online(int(r["id"]))
    ]
    target = (vast_online or colab_vid_online or [None])[0]
    if not target:
        raise HTTPException(
            status_code=503,
            detail="ยังไม่มีเครื่อง Vast.ai A100 SXM4 หรือ colab-video-ads ที่ออนไลน์อยู่ — เปิดเครื่องได้ที่เมนู Vast.ai & Drama 4K",
        )
    nid = int(target["id"])
    raw_prompt = payload.prompt.strip()
    final_prompt = await _enhance_video_ad_prompt(raw_prompt) if payload.enhance_prompt else raw_prompt
    job_id = f"drama_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    job_rec = {
        "id": job_id,
        "node_name": target["node_name"],
        "prompt": raw_prompt,
        "enhanced_prompt": final_prompt,
        "aspect_ratio": payload.aspect_ratio,
        "status": "running",
        "stages_done": [],
        "timings_s": {},
        "video_url": "",
        "keyframe_url": "",
        "created_at": now_str(),
    }
    jobs = _load_drama_jobs()
    jobs.insert(0, job_rec)
    _save_drama_jobs(jobs)

    t0 = time.perf_counter()
    action = "drama_full_pipeline" if str(target.get("node_type") or "") == "vast" else "generate_video"
    try:
        res = await node_ws_registry.call(
            nid,
            action,
            {
                "prompt": final_prompt,
                "aspect_ratio": payload.aspect_ratio,
                "num_frames": payload.num_frames,
                "num_steps": payload.num_steps,
                "audio_base64": payload.audio_base64,
                "stages": {
                    "keyframe": payload.stage_keyframe,
                    "video": payload.stage_video,
                    "lipsync": payload.stage_lipsync,
                    "upscale_4k": payload.stage_upscale_4k,
                },
            },
            timeout=480.0,
        )
    except Exception as exc:
        job_rec["status"] = "failed"
        job_rec["error"] = str(exc)[:300]
        _save_drama_jobs(jobs)
        raise HTTPException(status_code=502, detail=f"รัน Drama Pipeline ไม่สำเร็จ: {exc}")

    vid_b64 = str((res or {}).get("video_base64") or "")
    kf_b64 = str((res or {}).get("keyframe_base64") or "")
    if vid_b64:
        vname = f"{job_id}.mp4"
        (VIDEO_DIR / vname).write_bytes(base64.b64decode(vid_b64))
        job_rec["video_url"] = f"/api/media/videos/{vname}"
    if kf_b64:
        kname = f"{job_id}_kf.png"
        (VIDEO_DIR / kname).write_bytes(base64.b64decode(kf_b64))
        job_rec["keyframe_url"] = f"/api/media/videos/{kname}"
    job_rec["status"] = "done"
    job_rec["stages_done"] = (res or {}).get("stages_done") or ["video"]
    job_rec["timings_s"] = (res or {}).get("timings_s") or {}
    job_rec["latency_s"] = round(time.perf_counter() - t0, 1)
    job_rec["resolution"] = f"{(res or {}).get('width') or ''}x{(res or {}).get('height') or ''}".strip("x")
    _save_drama_jobs(jobs)
    return {"ok": True, "job": job_rec}


def _pick_best_offers(offers: list[dict[str, Any]], min_reliability: float = 90.0) -> dict[str, Any]:
    eligible = [o for o in offers if float(o.get("reliability") or 0) >= min_reliability] or list(offers)
    eligible.sort(key=lambda o: float(o.get("dph_total") or 999))
    cheapest = eligible[0] if eligible else None
    high_rel = [o for o in eligible if float(o.get("reliability") or 0) >= 98.0]
    best_value = sorted(high_rel, key=lambda o: float(o.get("dph_total") or 999))[0] if high_rel else cheapest
    return {"cheapest": cheapest, "best_value": best_value, "count": len(offers)}


class VastLaunchCheapestIn(BaseModel):
    mode: str = Field(default="cheapest", pattern="^(cheapest|best_value)$")
    min_reliability: float = Field(default=92.0, ge=0.0, le=99.9)
    gpu: Optional[str] = Field(default=None, max_length=80)
    disk_gb: Optional[int] = Field(default=None, ge=30, le=500)
    dry_run: bool = False


@app.get("/api/vast/cheapest")
async def get_vast_cheapest(
    gpu: Optional[str] = None,
    min_reliability: float = 92.0,
    _: dict[str, Any] = Depends(get_current_user),
):
    cfg = _get_vast_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Vast.ai API Key")
    target_gpu = (gpu or cfg["default_gpu"]).strip() or "A100 SXM4"
    offers = await _vast.search_offers(
        cfg["api_key"], gpu_name=target_gpu, min_vram_gb=cfg["min_vram_gb"],
        max_price=cfg["max_price"], limit=20,
    )
    picked = _pick_best_offers(offers, min_reliability=min_reliability)
    return {"ok": True, "gpu": target_gpu, **picked}


@app.post("/api/vast/instances/launch-cheapest")
async def launch_vast_cheapest(payload: VastLaunchCheapestIn, _: dict[str, Any] = Depends(require_admin)):
    cfg = _get_vast_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Vast.ai API Key")
    target_gpu = (payload.gpu or cfg["default_gpu"]).strip() or "A100 SXM4"
    offers = await _vast.search_offers(
        cfg["api_key"], gpu_name=target_gpu, min_vram_gb=cfg["min_vram_gb"],
        max_price=cfg["max_price"], limit=25,
    )
    picked = _pick_best_offers(offers, min_reliability=payload.min_reliability)
    chosen = picked.get(payload.mode) or picked.get("cheapest")
    if not chosen:
        raise HTTPException(status_code=404, detail=f"ไม่พบเครื่อง {target_gpu} ที่ตรงเงื่อนไขในตอนนี้")
    if payload.dry_run:
        return {"ok": True, "dry_run": True, "mode": payload.mode, "offer": chosen, "best_value": picked.get("best_value")}
    launch_in = VastLaunchIn(
        offer_id=int(chosen["id"]),
        label=f"vast-{target_gpu.lower().replace(' ', '-')}-drama",
        disk_gb=int(payload.disk_gb or cfg["disk_gb"]),
    )
    res = await launch_vast_instance(launch_in, _)
    return {**res, "mode": payload.mode, "offer": chosen}


def _find_online_drama_node(prefer_backend: Optional[str] = None) -> Optional[dict[str, Any]]:
    pref = (prefer_backend or get_setting("video_compute_backend", "auto") or "auto").strip().lower()
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()]
    vast_online = [r for r in rows if str(r.get("node_type") or "") == "vast" and node_ws_registry.is_online(int(r["id"]))]
    colab_vid_online = [
        r for r in rows
        if str(r.get("node_type") or "colab") == "colab"
        and ("video" in str(r.get("node_name") or "").lower() or "wan" in str(r.get("supported_models") or "").lower())
        and node_ws_registry.is_online(int(r["id"]))
    ]
    if pref == "vast":
        return vast_online[0] if vast_online else None
    if pref == "colab":
        return colab_vid_online[0] if colab_vid_online else None
    # "split" and "auto": prefer Vast primary, fallback to Colab helper
    return (vast_online or colab_vid_online or [None])[0]


class ComputeBackendIn(BaseModel):
    video_compute_backend: Optional[str] = Field(default=None, pattern="^(auto|vast|colab|split)$")
    vast_auto_stop_enabled: Optional[bool] = None
    vast_auto_stop_minutes: Optional[int] = Field(default=None, ge=5, le=720)


@app.get("/api/compute/backend")
def get_compute_backend_api(_: dict[str, Any] = Depends(get_current_user)):
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT id, node_name, node_type, status, gpu_name, supported_models FROM colab_nodes").fetchall()]
    vast_nodes = [r for r in rows if str(r.get("node_type") or "") == "vast"]
    colab_vid_nodes = [r for r in rows if str(r.get("node_type") or "colab") == "colab" and ("video" in str(r.get("node_name") or "").lower() or "wan" in str(r.get("supported_models") or "").lower())]
    return {
        "ok": True,
        "video_compute_backend": (get_setting("video_compute_backend", "auto") or "auto").strip().lower(),
        "vast_auto_stop_enabled": _is_truthy_setting(get_setting("vast_auto_stop_enabled", "1")),
        "vast_auto_stop_minutes": int(get_setting("vast_auto_stop_minutes", "30") or 30),
        "vast_online": any(node_ws_registry.is_online(int(r["id"])) for r in vast_nodes),
        "colab_video_online": any(node_ws_registry.is_online(int(r["id"])) for r in colab_vid_nodes),
        "vast_nodes_count": len(vast_nodes),
        "colab_video_nodes_count": len(colab_vid_nodes),
    }


@app.post("/api/compute/backend")
def save_compute_backend_api(payload: ComputeBackendIn, _: dict[str, Any] = Depends(require_admin)):
    if payload.video_compute_backend is not None:
        set_setting("video_compute_backend", payload.video_compute_backend)
    if payload.vast_auto_stop_enabled is not None:
        set_setting("vast_auto_stop_enabled", "1" if payload.vast_auto_stop_enabled else "0")
    if payload.vast_auto_stop_minutes is not None:
        set_setting("vast_auto_stop_minutes", str(payload.vast_auto_stop_minutes))
    return get_compute_backend_api(_)


async def _execute_drama_job(job_rec: dict[str, Any], target: dict[str, Any], payload: DramaPipelineIn, user_id: Optional[int], client_ip: str, base_url: str) -> dict[str, Any]:
    nid = int(target["id"])
    t0 = time.perf_counter()
    action = "drama_full_pipeline" if str(target.get("node_type") or "") == "vast" else "generate_video"
    try:
        res = await node_ws_registry.call(
            nid,
            action,
            {
                "prompt": job_rec["enhanced_prompt"],
                "aspect_ratio": payload.aspect_ratio,
                "num_frames": payload.num_frames,
                "num_steps": payload.num_steps,
                "audio_base64": payload.audio_base64,
                "stages": {
                    "keyframe": payload.stage_keyframe,
                    "video": payload.stage_video,
                    "lipsync": payload.stage_lipsync,
                    "upscale_4k": payload.stage_upscale_4k,
                },
            },
            timeout=480.0,
        )
    except Exception as exc:
        jobs = _load_drama_jobs()
        for j in jobs:
            if j.get("id") == job_rec["id"]:
                j["status"] = "failed"
                j["error"] = str(exc)[:300]
                job_rec = j
                break
        _save_drama_jobs(jobs)
        log_gateway_request(
            api_key_id=None, user_id=user_id, node_id=nid, endpoint="/v1/drama/pipeline",
            model_name="drama-4k-pipeline", status_code=502, latency_ms=(time.perf_counter() - t0) * 1000.0,
            request_preview=job_rec["prompt"][:500], error_message=str(exc)[:500], client_ip=client_ip,
        )
        return job_rec

    vid_b64 = str((res or {}).get("video_base64") or "")
    kf_b64 = str((res or {}).get("keyframe_base64") or "")
    v_url = ""
    kf_url = ""
    if vid_b64:
        vname = f"{job_rec['id']}.mp4"
        (VIDEO_DIR / vname).write_bytes(base64.b64decode(vid_b64))
        v_url = f"/api/media/videos/{vname}"
    if kf_b64:
        kname = f"{job_rec['id']}_kf.png"
        (VIDEO_DIR / kname).write_bytes(base64.b64decode(kf_b64))
        kf_url = f"/api/media/videos/{kname}"

    jobs = _load_drama_jobs()
    for j in jobs:
        if j.get("id") == job_rec["id"]:
            j["status"] = "done"
            j["video_url"] = v_url
            j["video_url_full"] = f"{base_url}{v_url}" if v_url else ""
            j["keyframe_url"] = kf_url
            j["keyframe_url_full"] = f"{base_url}{kf_url}" if kf_url else ""
            j["stages_done"] = (res or {}).get("stages_done") or ["video"]
            j["timings_s"] = (res or {}).get("timings_s") or {}
            j["latency_s"] = round(time.perf_counter() - t0, 1)
            j["resolution"] = f"{(res or {}).get('width') or ''}x{(res or {}).get('height') or ''}".strip("x")
            job_rec = j
            break
    _save_drama_jobs(jobs)
    log_gateway_request(
        api_key_id=None, user_id=user_id, node_id=nid, endpoint="/v1/drama/pipeline",
        model_name="drama-4k-pipeline", status_code=200, latency_ms=(time.perf_counter() - t0) * 1000.0,
        request_preview=job_rec["prompt"][:500], response_preview=v_url, client_ip=client_ip,
    )
    return job_rec


@app.get("/v1/vast/status")
async def v1_vast_status(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    resolve_gateway_caller(request)
    cfg = _get_vast_config()
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM colab_nodes ORDER BY priority ASC, id ASC").fetchall()]
    vast_online_list = [r for r in rows if str(r.get("node_type") or "") == "vast" and node_ws_registry.is_online(int(r["id"]))]
    colab_online_list = [
        r for r in rows
        if str(r.get("node_type") or "colab") == "colab"
        and ("video" in str(r.get("node_name") or "").lower() or any(k in str(r.get("supported_models") or "").lower() for k in ("wan", "ltx", "video")))
        and node_ws_registry.is_online(int(r["id"]))
    ]
    vast_node = vast_online_list[0] if vast_online_list else None
    colab_node = colab_online_list[0] if colab_online_list else None
    online_node = vast_node or colab_node
    cluster_nodes = []
    for r in (vast_online_list + colab_online_list):
        nid = int(r["id"])
        tel = node_ws_registry.get_telemetry(nid)
        cluster_nodes.append({
            "id": nid,
            "node_name": r.get("node_name"),
            "node_type": r.get("node_type") or "colab",
            "gpu_name": tel.get("gpu_name") or r.get("gpu_name") or "",
            "vram_used_mb": int(tel.get("vram_used_mb") if tel.get("vram_used_mb") is not None else (r.get("vram_used_mb") or 0)),
            "vram_total_mb": int(tel.get("vram_total_mb") if tel.get("vram_total_mb") is not None else (r.get("vram_total_mb") or 0)),
            "gpu_util_pct": tel.get("gpu_util_pct"),
            "gpu_temp_c": tel.get("gpu_temp_c"),
            "power_w": tel.get("power_w"),
            "gpu_tier": tel.get("gpu_tier") or "",
            "active_stage": tel.get("active_stage") or "idle",
            "worker_version": tel.get("worker_version") or "",
            "online": True,
        })
    primary_tel = node_ws_registry.get_telemetry(int(online_node["id"])) if online_node else {}
    cheapest = None
    balance_usd = None
    instances: list[dict[str, Any]] = []
    fx = await _get_usd_thb_rate()
    if cfg["api_key"]:
        u_res, i_res, o_res = await asyncio.gather(
            _vast.get_user_info(cfg["api_key"]),
            _vast.list_instances(cfg["api_key"]),
            _vast.search_offers(
                cfg["api_key"], gpu_name=cfg["default_gpu"],
                min_vram_gb=cfg["min_vram_gb"], max_price=cfg["max_price"], limit=10,
            ),
            return_exceptions=True,
        )
        if isinstance(u_res, dict):
            balance_usd = round(float(u_res.get("credit") or u_res.get("balance") or 0.0), 4)
        if isinstance(i_res, list):
            instances = i_res
        if isinstance(o_res, list):
            cheapest = _pick_best_offers(o_res).get("cheapest")
    return {
        "ok": True,
        "configured": bool(cfg["api_key"]),
        "vast_online": bool(vast_node),
        "vast_node": vast_node["node_name"] if vast_node else None,
        "vast_gpu": (primary_tel.get("gpu_name") or vast_node.get("gpu_name")) if vast_node else None,
        "colab_online": bool(colab_node),
        "colab_node": colab_node["node_name"] if colab_node else None,
        "colab_gpu": colab_node.get("gpu_name") if colab_node else None,
        "cluster_nodes": cluster_nodes,
        "usd_thb_rate": fx,
        "balance_usd": balance_usd,
        "target_gpu": cfg["default_gpu"],
        "cheapest_offer": cheapest,
        "instances": instances,
        # Live GPU telemetry for active node (Drama Studio HUD)
        "vram_used_mb": int(primary_tel.get("vram_used_mb") if primary_tel.get("vram_used_mb") is not None else ((online_node or {}).get("vram_used_mb") or 0)),
        "vram_total_mb": int(primary_tel.get("vram_total_mb") if primary_tel.get("vram_total_mb") is not None else ((online_node or {}).get("vram_total_mb") or 0)),
        "gpu_util_pct": primary_tel.get("gpu_util_pct"),
        "gpu_temp_c": primary_tel.get("gpu_temp_c"),
        "power_w": primary_tel.get("power_w"),
        "active_stage": primary_tel.get("active_stage") or ("idle" if online_node else "offline"),
        "worker_version": primary_tel.get("worker_version") or "",
        # Legacy compatibility fields
        "drama_gpu_online": bool(online_node),
        "active_node": online_node["node_name"] if online_node else None,
        "gpu_name": (primary_tel.get("gpu_name") or online_node.get("gpu_name")) if online_node else None,
    }


@app.post("/v1/vast/launch-cheapest")
async def v1_vast_launch_cheapest(request: Request):
    caller = resolve_gateway_caller(request)
    raw = await request.body()
    body = json.loads(raw) if raw else {}
    gpu = str((body or {}).get("gpu_name") or (body or {}).get("gpu") or "").strip() or None
    mode = str((body or {}).get("mode") or "cheapest").strip()
    if mode not in ("cheapest", "best_value"):
        mode = "cheapest"
    payload = VastLaunchCheapestIn(
        gpu=gpu,
        mode=mode,
        min_reliability=float((body or {}).get("min_reliability") or 92.0),
        disk_gb=(int(body["disk_gb"]) if (body or {}).get("disk_gb") else None),
        dry_run=bool((body or {}).get("dry_run", False)),
    )
    return await launch_vast_cheapest(payload, {"id": caller.get("user_id") or 1, "role": "admin"})


@app.post("/v1/vast/instances/{instance_id}/action")
async def v1_vast_instance_action(instance_id: int, request: Request):
    caller = resolve_gateway_caller(request)
    raw = await request.body()
    body = json.loads(raw) if raw else {}
    act = str((body or {}).get("action") or "").strip().lower()
    if act not in ("start", "stop", "destroy"):
        raise HTTPException(status_code=400, detail="action must be start, stop, or destroy")
    return await vast_instance_action(instance_id, VastActionIn(action=act), {"id": caller.get("user_id") or 1, "role": "admin"})


@app.get("/v1/drama/jobs")
def v1_drama_jobs(request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    resolve_gateway_caller(request)
    return {"ok": True, "jobs": _load_drama_jobs()}


@app.get("/v1/drama/jobs/{job_id}")
def v1_drama_job_detail(job_id: str, request: Request, response: Response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("origin") or "*"
    resolve_gateway_caller(request)
    job = next((j for j in _load_drama_jobs() if j.get("id") == job_id), None)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job": job}


@app.post("/v1/drama/pipeline")
async def v1_drama_pipeline(payload: DramaPipelineIn, request: Request):
    cors = {"Access-Control-Allow-Origin": request.headers.get("origin") or "*"}
    caller = resolve_gateway_caller(request)
    target = _find_online_drama_node(prefer_backend=payload.target_backend)
    if not target:
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": "No online Vast.ai A100 SXM4 or colab-video-ads node available. Launch one at https://ai.nutthawut.dev/#vast"},
            headers=cors,
        )
    raw_prompt = payload.prompt.strip()
    final_prompt = await _enhance_video_ad_prompt(raw_prompt) if payload.enhance_prompt else raw_prompt
    job_id = f"drama_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    base_url = "https://ai.nutthawut.dev"
    job_rec = {
        "id": job_id,
        "node_name": target["node_name"],
        "prompt": raw_prompt,
        "enhanced_prompt": final_prompt,
        "aspect_ratio": payload.aspect_ratio,
        "status": "queued",
        "stages_done": [],
        "timings_s": {},
        "video_url": "",
        "keyframe_url": "",
        "created_at": now_str(),
    }
    jobs = _load_drama_jobs()
    jobs.insert(0, job_rec)
    _save_drama_jobs(jobs)

    body_async = str(request.query_params.get("async") or "true").lower() in ("1", "true", "yes")
    if body_async:
        job_rec["status"] = "running"
        _save_drama_jobs(jobs)
        asyncio.create_task(_execute_drama_job(job_rec, target, payload, caller.get("user_id"), get_client_ip(request), base_url))
        return JSONResponse(
            status_code=202,
            content={"ok": True, "job_id": job_id, "status": "running", "poll_url": f"{base_url}/v1/drama/jobs/{job_id}", "node_name": target["node_name"]},
            headers=cors,
        )
    done_job = await _execute_drama_job(job_rec, target, payload, caller.get("user_id"), get_client_ip(request), base_url)
    sc = 200 if done_job.get("status") == "done" else 502
    return JSONResponse(status_code=sc, content={"ok": sc == 200, "job": done_job}, headers=cors)




# ==================== Restored & Upgraded /v1/ Drama Studio Endpoints ====================
_V1_VIDEO_JOBS_FILE = BASE_DIR / "data" / "v1_video_jobs.json"


def _load_v1_video_jobs() -> dict[str, dict[str, Any]]:
    try:
        if _V1_VIDEO_JOBS_FILE.exists():
            data = json.loads(_V1_VIDEO_JOBS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_v1_video_jobs() -> None:
    try:
        items = sorted(_V1_VIDEO_JOBS.items(), key=lambda kv: kv[1].get("created_at") or 0, reverse=True)[:200]
        trimmed = dict(items)
        tmp = _V1_VIDEO_JOBS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(trimmed, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_V1_VIDEO_JOBS_FILE)
    except Exception:
        pass


_V1_VIDEO_JOBS: dict[str, dict[str, Any]] = _load_v1_video_jobs()


def _find_video_nodes(prefer_backend: Optional[str] = None) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Return (all_gpu_video_nodes, preferred_online_node) respecting target_backend (vast|colab|split|auto)."""
    pref = (prefer_backend or "").strip().lower()
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM colab_nodes WHERE COALESCE(node_type,'colab')!='local' ORDER BY priority ASC, id ASC"
        ).fetchall()]
    colab_nodes = [
        r for r in rows
        if str(r.get("node_type") or "colab") == "colab"
        and (
            "video" in str(r.get("node_name") or "").lower()
            or any(k in str(r.get("supported_models") or "").lower() for k in ("wan", "ltx", "video"))
        )
    ]
    vast_nodes = [r for r in rows if str(r.get("node_type") or "") == "vast"]
    colab_online = [r for r in colab_nodes if node_ws_registry.is_online(int(r["id"]))]
    vast_online = [r for r in vast_nodes if node_ws_registry.is_online(int(r["id"]))]

    if pref == "vast":
        return (vast_nodes + colab_nodes), (vast_online[0] if vast_online else None)
    if pref == "colab":
        return (colab_nodes + vast_nodes), (colab_online[0] if colab_online else None)
    if pref == "split":
        return (vast_nodes + colab_nodes), ((vast_online or colab_online or [None])[0])
    return (colab_nodes + vast_nodes), ((vast_online or colab_online or [None])[0])


def _ordered_online_gpu_nodes(target_backend: str = "auto") -> list[dict[str, Any]]:
    """Return online GPU nodes ordered by preference for failover."""
    pref = (target_backend or "auto").strip().lower()
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM colab_nodes WHERE COALESCE(node_type,'colab')!='local' ORDER BY priority ASC, id ASC"
        ).fetchall()]
    vast_on = [r for r in rows if str(r.get("node_type") or "") == "vast" and node_ws_registry.is_online(int(r["id"]))]
    colab_on = [
        r for r in rows
        if str(r.get("node_type") or "colab") == "colab"
        and ("video" in str(r.get("node_name") or "").lower() or any(k in str(r.get("supported_models") or "").lower() for k in ("wan", "ltx", "video")))
        and node_ws_registry.is_online(int(r["id"]))
    ]
    if pref == "vast":
        return vast_on + colab_on
    if pref == "colab":
        return colab_on + vast_on
    return vast_on + colab_on


def _pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 24000, channels: int = 1) -> bytes:
    import io as _io
    import wave as _wave
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


async def _call_elevenlabs_tts(text: str, model_id: str, voice_id: str, api_key: str) -> tuple[bytes, str]:
    vid = (voice_id or "").strip()
    if not vid or len(vid) < 12 or " " in vid:
        vid = "21m00Tcm4TlvDq8ikWAM"
    mid = "eleven_flash_v2_5" if "flash" in (model_id or "").lower() else "eleven_multilingual_v2"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{vid}"
    headers = {"xi-api-key": api_key.strip(), "Accept": "audio/mpeg", "Content-Type": "application/json"}
    body = {"text": text[:2500], "model_id": mid, "voice_settings": {"stability": 0.45, "similarity_boost": 0.78}}
    async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=12.0)) as client:
        r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400 or not r.content:
            raise RuntimeError(f"ElevenLabs HTTP {r.status_code}: {r.text[:200]}")
        return r.content, mid


_GEMINI_TTS_VOICES: dict[str, str] = {
    v.lower(): v for v in (
        # Official Gemini 2.5 prebuilt TTS voices (female + male)
        "Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede", "Autonoe",
        "Callirrhoe", "Charon", "Despina", "Enceladus", "Erinome", "Fenrir", "Gacrux",
        "Iapetus", "Kore", "Laomedeia", "Leda", "Orus", "Puck", "Pulcherrima",
        "Rasalgethi", "Sadachbia", "Sadaltager", "Schedar", "Sulafat", "Umbriel",
        "Vindemiatrix", "Zephyr", "Zubenelgenubi",
    )
}


def _resolve_gemini_tts_voice(voice_name: str, gender: str = "") -> str:
    raw = (voice_name or "").strip()
    low = raw.lower()
    if low in _GEMINI_TTS_VOICES:
        return _GEMINI_TTS_VOICES[low]
    # Check if voice_name contains a known Gemini voice token (e.g. "gemini-charon")
    for k, canonical in _GEMINI_TTS_VOICES.items():
        if k in low and len(k) >= 4:
            return canonical
    g = (gender or "").strip().lower()
    # Explicit female hints first so "female" does not match substring "male"
    if g in ("female", "f", "woman", "girl") or any(
        tok in low for tok in ("female", "premwadee", "achara", "woman", "girl", "soprano", "alto", "lady", "rachel", "bella", "aria")
    ):
        return "Aoede" if "warm" in low or "achara" in low else "Kore"
    if g in ("male", "m", "man", "boy") or any(
        tok in low for tok in ("niwat", "male", "man", "boy", "guy", "baritone", "deep", "bass", "father", "dad", "king", "boss", "adam", "antoni")
    ):
        return "Fenrir" if any(k in low for k in ("deep", "boss", "antagonist", "villain", "father", "king")) else "Charon"
    return "Kore"


async def _call_gemini_tts(
    text: str,
    model_id: str,
    voice_name: str,
    style_hint: str,
    api_key: str,
    gender: str = "",
) -> tuple[bytes, str, str]:
    primary = "gemini-2.5-pro-preview-tts" if "pro" in (model_id or "").lower() else "gemini-2.5-flash-preview-tts"
    secondary = "gemini-2.5-flash-preview-tts" if primary == "gemini-2.5-pro-preview-tts" else "gemini-2.5-pro-preview-tts"
    vname = _resolve_gemini_tts_voice(voice_name, gender=gender)
    hint = (style_hint or "").strip()
    directive = (
        f"Read the following dialogue aloud verbatim ({hint}). Output audio only, do not reply or add any words:"
        if hint
        else "Read the following dialogue aloud verbatim with natural emotional acting. Output audio only, do not reply or add any words:"
    )
    prompt_txt = f"{directive}\n{text[:1850]}"
    body = {
        "contents": [{"parts": [{"text": prompt_txt}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": vname}}},
        },
    }
    last_err = ""
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=12.0)) as client:
        for mid in (primary, secondary):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{mid}:generateContent?key={api_key.strip()}"
            r = await client.post(url, json=body)
            if r.status_code >= 400:
                last_err = f"{mid} HTTP {r.status_code}: {r.text[:220]}"
                continue
            data = r.json()
            parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            for p in parts:
                inline = p.get("inlineData") or {}
                b64 = inline.get("data") or ""
                if b64:
                    raw = base64.b64decode(b64)
                    mime = str(inline.get("mimeType") or "").lower()
                    if "wav" in mime or raw[:4] == b"RIFF":
                        return raw, mid, vname
                    sr = 24000
                    m_sr = re.search(r"rate=(\d+)", mime)
                    if m_sr:
                        sr = int(m_sr.group(1))
                    return _pcm16_to_wav(raw, sample_rate=sr, channels=1), mid, vname
            last_err = f"{mid} returned no audio data"
    raise RuntimeError(f"Gemini TTS failed: {last_err}")


async def _call_gemini_storyboard_image(prompt: str, aspect_ratio: str, model_id: str, api_key: str, ref_b64: str = "") -> tuple[str, str]:
    mid = model_id if model_id in ("gemini-2.5-flash-image", "gemini-3.1-flash-image", "gemini-3-pro-image") else "gemini-2.5-flash-image"
    ar_hint = " Vertical 9:16 portrait frame." if aspect_ratio == "9:16" else (" Vertical 3:4 portrait frame." if aspect_ratio == "3:4" else (" Widescreen 16:9 frame." if aspect_ratio == "16:9" else ""))
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mid}:generateContent?key={api_key.strip()}"
    req_parts: list[dict[str, Any]] = []
    clean_ref = (ref_b64 or "").strip()
    if "," in clean_ref and clean_ref.startswith("data:"):
        clean_ref = clean_ref.split(",", 1)[1]
    if clean_ref:
        req_parts.append({"inlineData": {"mimeType": "image/jpeg", "data": clean_ref}})
    req_parts.append({"text": (prompt + ar_hint)[:1800]})
    body = {
        "contents": [{"parts": req_parts}],
        "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=12.0)) as client:
        r = await client.post(url, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"Gemini Image HTTP {r.status_code}: {r.text[:250]}")
        data = r.json()
    parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    for p in parts:
        inline = p.get("inlineData") or {}
        if inline.get("data"):
            return str(inline["data"]), f"gemini:{mid}"
    raise RuntimeError("Gemini Image returned no image data")


@app.post("/v1/audio/speech")
async def v1_audio_speech(request: Request):
    """Multi-engine TTS: ElevenLabs (v2/Flash v2.5), Gemini 2.5 Pro/Flash TTS, Vast Qwen3-TTS, Colab F5-TTS/MMS-TTS."""
    import os as _os
    caller = resolve_gateway_caller(request, required_scope=None)
    body = await request.json()
    text = str((body or {}).get("input") or (body or {}).get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="input is required")
    voice = str((body or {}).get("voice") or "").strip()
    provider = str((body or {}).get("provider") or "").strip().lower()
    model_req = str((body or {}).get("model") or "").strip().lower()
    target_backend = str((body or {}).get("target_backend") or "auto").strip().lower()
    language = str((body or {}).get("language") or ("en" if voice.lower().startswith("en") else "th"))
    style_hint = str((body or {}).get("style_hint") or "")[:160]
    try:
        speed = float((body or {}).get("speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0

    t0 = time.perf_counter()
    errors: list[str] = []

    want_eleven = (
        provider in ("elevenlabs", "elevenlabs_v2", "elevenlabs_flash")
        or model_req.startswith("eleven_")
        or model_req.startswith("elevenlabs")
    )
    if want_eleven:
        el_key = (
            request.headers.get("x-elevenlabs-key")
            or get_setting("elevenlabs_api_key", "")
            or _os.environ.get("ELEVENLABS_API_KEY", "")
        ).strip()
        if el_key:
            try:
                audio_bytes, used_m = await _call_elevenlabs_tts(text, model_req or provider, voice, el_key)
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                log_gateway_request(
                    api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
                    endpoint="/v1/audio/speech", model_name=used_m, status_code=200,
                    latency_ms=lat, request_preview=text[:300], response_preview=f"{len(audio_bytes)}B mp3",
                    client_ip=get_client_ip(request),
                )
                return Response(
                    content=audio_bytes, media_type="audio/mpeg",
                    headers={"X-TTS-Model": used_m, "X-TTS-Node": "elevenlabs-cloud"},
                )
            except Exception as exc:
                errors.append(f"elevenlabs: {str(exc)[:180]}")
        else:
            errors.append("elevenlabs: api key not configured (falling back)")

    gender = str((body or {}).get("gender") or "").strip().lower()
    has_ref_audio = bool(str((body or {}).get("reference_audio_base64") or "").strip())
    gem_cfg = _get_gemini_config()
    want_gemini = (
        provider in ("gemini", "gemini_pro", "google")
        or "gemini" in model_req
        or (want_eleven and not has_ref_audio)
    )
    if want_gemini and gem_cfg["api_key"]:
        gem_model_req = model_req or provider
        if want_eleven and "gemini" not in gem_model_req:
            gem_model_req = "gemini-2.5-pro-preview-tts"
        try:
            wav_bytes, used_m, used_v = await _call_gemini_tts(
                text, gem_model_req, voice, style_hint, gem_cfg["api_key"], gender=gender,
            )
            lat = round((time.perf_counter() - t0) * 1000.0, 1)
            log_gateway_request(
                api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
                endpoint="/v1/audio/speech", model_name=used_m, status_code=200,
                latency_ms=lat, request_preview=text[:300], response_preview=f"{len(wav_bytes)}B wav ({used_v})",
                client_ip=get_client_ip(request),
            )
            return Response(
                content=wav_bytes, media_type="audio/wav",
                headers={"X-TTS-Model": used_m, "X-TTS-Voice": used_v, "X-TTS-Node": "gemini-cloud"},
            )
        except Exception as exc:
            errors.append(f"gemini-tts: {str(exc)[:180]}")

    pref = "vast" if (target_backend == "vast" or "qwen" in model_req or provider == "qwen3_vast") else "colab"
    for node in _ordered_online_gpu_nodes(pref):
        try:
            res = await node_ws_registry.call(
                int(node["id"]), "synthesize_speech",
                {
                    "text": text[:1500],
                    "language": language,
                    "speed": speed,
                    "model": model_req or provider,
                    "emotion": str((body or {}).get("emotion") or "neutral")[:32],
                    "ref_text": str((body or {}).get("ref_text") or "")[:400],
                    "reference_audio_base64": str((body or {}).get("reference_audio_base64") or ""),
                }, timeout=300.0,
            )
            b64 = str((res or {}).get("audio_base64") or "")
            if b64:
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                used_m = str((res or {}).get("model") or "f5-tts-thai")
                log_gateway_request(
                    api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=int(node["id"]),
                    endpoint="/v1/audio/speech", model_name=used_m, status_code=200,
                    latency_ms=lat, request_preview=text[:300], response_preview=f"{(res or {}).get('duration_s')}s wav",
                    client_ip=get_client_ip(request),
                )
                return Response(
                    content=base64.b64decode(b64), media_type="audio/wav",
                    headers={
                        "X-TTS-Model": used_m,
                        "X-TTS-Duration": str((res or {}).get("duration_s") or ""),
                        "X-TTS-Node": str(node["node_name"]),
                    },
                )
        except Exception as exc:
            errors.append(f"{node.get('node_name')}: {str(exc)[:160]}")

    if not want_gemini and gem_cfg["api_key"]:
        try:
            wav_bytes, used_m, used_v = await _call_gemini_tts(
                text, "gemini-2.5-pro-preview-tts", voice, style_hint, gem_cfg["api_key"], gender=gender,
            )
            lat = round((time.perf_counter() - t0) * 1000.0, 1)
            log_gateway_request(
                api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
                endpoint="/v1/audio/speech", model_name=used_m, status_code=200,
                latency_ms=lat, request_preview=text[:300], response_preview=f"{len(wav_bytes)}B wav ({used_v} fallback)",
                client_ip=get_client_ip(request),
            )
            return Response(
                content=wav_bytes, media_type="audio/wav",
                headers={"X-TTS-Model": used_m, "X-TTS-Voice": used_v, "X-TTS-Node": "gemini-cloud-fallback"},
            )
        except Exception as exc:
            errors.append(f"gemini-fallback: {str(exc)[:160]}")

    lat = round((time.perf_counter() - t0) * 1000.0, 1)
    detail = "; ".join(errors) or "No TTS backend online"
    log_gateway_request(
        api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
        endpoint="/v1/audio/speech", model_name=model_req or "tts", status_code=503,
        latency_ms=lat, request_preview=text[:300], error_message=detail[:500],
        client_ip=get_client_ip(request),
    )
    raise HTTPException(status_code=503, detail=f"TTS unavailable: {detail[:350]}")


@app.get("/v1/videos/status")
async def v1_videos_status(request: Request):
    resolve_gateway_caller(request, required_scope=None)
    colab_nodes, colab_online = _find_video_nodes(prefer_backend="colab")
    _, vast_online = _find_video_nodes(prefer_backend="vast")
    node = colab_online or (colab_nodes[0] if colab_nodes else None)
    nid = int(node["id"]) if node else None
    is_on = colab_online is not None
    gpu_info = str((node.get("gpu_name") or node.get("gpu_info") or "") if node else "")
    vram_used = int((node.get("vram_used_mb") if node and node.get("vram_used_mb") is not None else (node.get("ram_used_mb") if node else 0)) or 0)
    vram_total = int((node.get("vram_total_mb") if node and node.get("vram_total_mb") is not None else (node.get("ram_total_mb") if node else 0)) or 0)
    gpu_upper = gpu_info.upper()
    if vram_total >= 36000 or "A100" in gpu_upper:
        gpu_tier = "A100"
    elif vram_total >= 18000 or "L4" in gpu_upper:
        gpu_tier = "L4"
    elif "T4" in gpu_upper:
        gpu_tier = "T4"
    elif vram_total > 0 or (gpu_info and "CPU" not in gpu_upper):
        gpu_tier = "GPU"
    else:
        gpu_tier = "CPU"
    node_tel = node_ws_registry.get_telemetry(nid) if (nid and is_on) else {}
    vast_tel = node_ws_registry.get_telemetry(int(vast_online["id"])) if vast_online else {}
    worker_version = str(node_tel.get("worker_version") or (node.get("worker_version") if node else "") or "4.3.0-lakorn-cinema")
    return {
        "online": is_on,
        "node_id": nid,
        "node_name": node["node_name"] if node else None,
        "status": ("ONLINE" if is_on else str(node.get("status") or "OFFLINE")) if node else "MISSING",
        "gpu_info": gpu_info,
        "gpu_tier": gpu_tier,
        "worker_version": worker_version,
        "vram_used_mb": int(node_tel.get("vram_used_mb") if node_tel.get("vram_used_mb") is not None else vram_used),
        "vram_total_mb": int(node_tel.get("vram_total_mb") if node_tel.get("vram_total_mb") is not None else vram_total),
        "gpu_util_pct": node_tel.get("gpu_util_pct"),
        "gpu_temp_c": node_tel.get("gpu_temp_c"),
        "active_stage": node_tel.get("active_stage") or ("idle" if is_on else "offline"),
        "latency_ms": float((node.get("latency_ms") if node and node.get("latency_ms") is not None else (node.get("last_latency_ms") if node else 0)) or 0),
        "uptime_seconds": int(node.get("uptime_seconds") or 0) if node else 0,
        "colab_notebook_url": str(node.get("colab_notebook_url") or "") if node else "",
        "wake_status": "" if is_on else (get_setting(f"node_wake_status_{nid}", "") if nid else ""),
        "wake_detail": "" if is_on else (get_setting(f"node_wake_detail_{nid}", "") if nid else ""),
        "vast_online": vast_online is not None,
        "vast_node": vast_online["node_name"] if vast_online else None,
        "vast_gpu": (vast_tel.get("gpu_name") or (vast_online.get("gpu_name") or "")) if vast_online else "",
        "vast_vram_used_mb": int(vast_tel.get("vram_used_mb") if vast_tel.get("vram_used_mb") is not None else ((vast_online or {}).get("vram_used_mb") or 0)),
        "vast_vram_total_mb": int(vast_tel.get("vram_total_mb") if vast_tel.get("vram_total_mb") is not None else ((vast_online or {}).get("vram_total_mb") or 0)),
        "vast_gpu_util_pct": vast_tel.get("gpu_util_pct"),
        "vast_gpu_temp_c": vast_tel.get("gpu_temp_c"),
        "vast_active_stage": vast_tel.get("active_stage") or ("idle" if vast_online else "offline"),
        "vast_worker_version": vast_tel.get("worker_version") or "",
        "models": ["ltx-2.5-22b", "wan2.2-i2v-14b", "wan2.1-i2v-14b-720p", "wan2.1-i2v-14b-480p", "wan2.1-t2v-1.3b", "ltx-video-i2v", "f5-tts-thai", "mms-tts"],
        "queued_jobs": sum(1 for j in _V1_VIDEO_JOBS.values() if j.get("status") in {"queued", "running"}),
        "cancelled_jobs": sum(1 for j in _V1_VIDEO_JOBS.values() if j.get("status") == "cancelled"),
        "recent_cancelled": [
            {"id": j.get("id"), "cancelled_at": j.get("cancelled_at")}
            for j in sorted(_V1_VIDEO_JOBS.values(), key=lambda x: x.get("cancelled_at") or 0, reverse=True)
            if j.get("status") == "cancelled"
        ][:10],
    }


@app.post("/v1/videos/node/start")
async def v1_videos_node_start(request: Request):
    resolve_gateway_caller(request, required_scope=None)
    video_nodes, online_node = _find_video_nodes(prefer_backend="colab")
    node = online_node or (video_nodes[0] if video_nodes else None)
    if not node:
        raise HTTPException(status_code=404, detail="ไม่พบเครื่อง Colab Video Node")
    nid = int(node["id"])
    set_setting(f"node_sleep_{nid}", "")
    set_setting(f"node_sleep_block_until_{nid}", "")
    with db_session() as conn:
        conn.execute("UPDATE colab_nodes SET status=? WHERE id=?", ("ONLINE" if online_node else "OFFLINE", nid))
    if online_node:
        return {"ok": True, "action": "start", "online": True, "node_name": node["node_name"], "message": f"{node['node_name']} ออนไลน์พร้อมใช้งานอยู่แล้ว"}
    res = await _trigger_colab_auto_wake(reason="drama_studio", target_node_id=nid, force=True)
    return {
        **res,
        "ok": True,
        "action": "start",
        "online": False,
        "node_name": node["node_name"],
        "message": (
            f"ส่งคำสั่งปลุก {node['node_name']} แล้ว กำลังเปิด Colab อัตโนมัติ"
            if res.get("triggered")
            else f"ปลดโหมดพักแล้ว กรุณาเปิด Colab ด้วยตัวเอง ({res.get('wake_detail') or res.get('reason') or 'auto-wake unavailable'})"
        ),
    }


@app.post("/v1/videos/node/stop")
async def v1_videos_node_stop(request: Request):
    resolve_gateway_caller(request, required_scope=None)
    video_nodes, online_node = _find_video_nodes(prefer_backend="colab")
    node = online_node or (video_nodes[0] if video_nodes else None)
    if not node:
        raise HTTPException(status_code=404, detail="ไม่พบเครื่อง Colab Video Node")
    res = await _sleep_colab_node(node, reason="drama_studio")
    return {
        **res,
        "ok": True,
        "action": "stop",
        "online": False,
        "node_name": node["node_name"],
        "message": f"สั่งพัก/ปิดเครื่อง {node['node_name']} แล้ว" + (" (หยุด Colab & ตัดการเชื่อมต่อแล้ว)" if res.get("stopped_remote") else ""),
    }


@app.post("/v1/videos/node/free-gpu")
async def v1_videos_node_free_gpu(request: Request):
    resolve_gateway_caller(request, required_scope=None)
    _, online_node = _find_video_nodes(prefer_backend="colab")
    if not online_node:
        _, online_node = _find_video_nodes(prefer_backend="vast")
    if not online_node:
        raise HTTPException(status_code=503, detail="GPU video node is offline")
    nid = int(online_node["id"])
    try:
        res = await node_ws_registry.call(nid, "free_gpu", {}, timeout=20.0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"free_gpu failed: {str(exc)[:300]}")
    return {
        "ok": bool((res or {}).get("ok", True)),
        "node_id": nid,
        "node_name": online_node["node_name"],
        "gpu_name": str((res or {}).get("gpu_name") or online_node.get("gpu_name") or ""),
        "vram_used_mb": int((res or {}).get("vram_used_mb") or 0),
        "vram_total_mb": int((res or {}).get("vram_total_mb") or 0),
    }


@app.post("/v1/images/storyboard")
async def v1_images_storyboard(request: Request):
    """Storyboard / Character Portrait Gen: supports Vast FLUX, Colab SDXL-Turbo, and AI Gateway Gemini Image."""
    caller = resolve_gateway_caller(request, required_scope=None)
    body = await request.json()
    prompt = str((body or {}).get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    aspect_ratio = str((body or {}).get("aspect_ratio") or "9:16").strip()
    seed = (body or {}).get("seed")
    target_backend = str((body or {}).get("target_backend") or "auto").strip().lower()
    image_target = str((body or {}).get("image_target") or (body or {}).get("model") or "").strip().lower()
    gem_cfg = _get_gemini_config()
    t0 = time.perf_counter()
    errors: list[str] = []

    want_gemini = image_target in ("gateway_imagen", "imagen", "gemini") or "gemini" in image_target or target_backend == "gemini"
    ref_b64 = str((body or {}).get("reference_image_base64") or "").strip()
    if want_gemini and gem_cfg["api_key"]:
        try:
            img_b64, model_name = await _call_gemini_storyboard_image(prompt, aspect_ratio, image_target, gem_cfg["api_key"], ref_b64=ref_b64)
            lat = round((time.perf_counter() - t0) * 1000.0, 1)
            log_gateway_request(
                api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
                endpoint="/v1/images/storyboard", model_name=model_name, status_code=200,
                latency_ms=lat, request_preview=prompt[:300], response_preview="storyboard gemini png",
                client_ip=get_client_ip(request),
            )
            return {"ok": True, "image_base64": img_b64, "model": model_name, "backend": "gemini", "latency_ms": lat}
        except Exception as exc:
            errors.append(f"gemini-image: {str(exc)[:180]}")

    pref = "colab" if (target_backend == "colab" or image_target == "colab_gpu") else (
        "vast" if (target_backend == "vast" or image_target.startswith("vast_")) else target_backend
    )
    for node in _ordered_online_gpu_nodes(pref):
        nid = int(node["id"])
        try:
            res = await node_ws_registry.call(
                nid,
                "generate_storyboard_image",
                {
                    "prompt": prompt[:1000],
                    "aspect_ratio": aspect_ratio,
                    "seed": seed,
                    "image_target": image_target,
                    "reference_image_base64": ref_b64,
                },
                timeout=180.0,
            )
            img_b64 = str((res or {}).get("image_base64") or "")
            if img_b64:
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                model_name = str((res or {}).get("model") or "stabilityai/sdxl-turbo")
                log_gateway_request(
                    api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=nid,
                    endpoint="/v1/images/storyboard", model_name=model_name, status_code=200,
                    latency_ms=lat, request_preview=prompt[:300], response_preview="storyboard png",
                    client_ip=get_client_ip(request),
                )
                return {"ok": True, "image_base64": img_b64, "model": model_name, "node_name": node["node_name"], "latency_ms": lat}
        except Exception as exc:
            errors.append(f"{node.get('node_name')}: {str(exc)[:160]}")

    if not want_gemini and gem_cfg["api_key"]:
        try:
            img_b64, model_name = await _call_gemini_storyboard_image(prompt, aspect_ratio, "gemini-2.5-flash-image", gem_cfg["api_key"], ref_b64=ref_b64)
            lat = round((time.perf_counter() - t0) * 1000.0, 1)
            log_gateway_request(
                api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
                endpoint="/v1/images/storyboard", model_name=model_name, status_code=200,
                latency_ms=lat, request_preview=prompt[:300], response_preview="storyboard gemini fallback",
                client_ip=get_client_ip(request),
            )
            return {"ok": True, "image_base64": img_b64, "model": model_name, "backend": "gemini-fallback", "latency_ms": lat}
        except Exception as exc:
            errors.append(f"gemini-fallback: {str(exc)[:160]}")

    lat = round((time.perf_counter() - t0) * 1000.0, 1)
    detail = "; ".join(errors) or "No image backend online"
    log_gateway_request(
        api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
        endpoint="/v1/images/storyboard", model_name=image_target or "sdxl-turbo", status_code=503,
        latency_ms=lat, request_preview=prompt[:300], error_message=detail[:500],
        client_ip=get_client_ip(request),
    )
    raise HTTPException(status_code=503, detail=f"Storyboard image failed: {detail[:350]}")


@app.post("/v1/videos/lip-sync")
async def v1_videos_lip_sync(request: Request):
    caller = resolve_gateway_caller(request, required_scope=None)
    body = await request.json()
    video_b64 = str((body or {}).get("video_base64") or "").strip()
    audio_b64 = str((body or {}).get("audio_base64") or "").strip()
    if not video_b64 or not audio_b64:
        raise HTTPException(status_code=400, detail="video_base64 and audio_base64 are required")
    target_backend = str((body or {}).get("target_backend") or "auto").strip().lower()
    engine = str((body or {}).get("engine") or "latentsync").strip().lower()
    nodes = list(_ordered_online_gpu_nodes(target_backend))
    if target_backend != "auto":
        seen_ids = {int(n["id"]) for n in nodes}
        for fb_node in _ordered_online_gpu_nodes("auto"):
            if int(fb_node["id"]) not in seen_ids:
                nodes.append(fb_node)
                seen_ids.add(int(fb_node["id"]))
    if not nodes:
        raise HTTPException(status_code=503, detail="No GPU node online for lip-sync")
    t0 = time.perf_counter()
    last_err = ""
    for node in nodes:
        nid = int(node["id"])
        try:
            res = await node_ws_registry.call(
                nid,
                "lip_sync_video",
                {"video_base64": video_b64, "audio_base64": audio_b64, "engine": engine},
                timeout=300.0,
            )
            out_b64 = str((res or {}).get("video_base64") or "")
            applied = bool((res or {}).get("applied", False))
            real_engine = str((res or {}).get("engine") or engine)
            if out_b64 and applied:
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                log_gateway_request(
                    api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=nid,
                    endpoint="/v1/videos/lip-sync", model_name=real_engine, status_code=200,
                    latency_ms=lat, request_preview="lip-sync", response_preview=f"applied={applied}",
                    client_ip=get_client_ip(request),
                )
                out = {
                    "ok": True,
                    "video_base64": out_b64,
                    "applied": True,
                    "engine": real_engine,
                    "node_name": node["node_name"],
                }
                if (res or {}).get("note"):
                    out["note"] = str(res["note"])
                return out
            last_err = f"{node.get('node_name')}: {str((res or {}).get('note') or 'applied=False')[:180]}"
        except Exception as exc:
            last_err = f"{node.get('node_name')}: {str(exc)[:180]}"
    return {"ok": True, "video_base64": video_b64, "applied": False, "engine": engine, "note": last_err or "lip-sync unavailable"}


def _local_ffmpeg_upscale(video_b64: str, target_res: str = "1080p") -> dict[str, Any]:
    res_key = str(target_res or "1080p").strip().lower()
    with tempfile.TemporaryDirectory(prefix="gw_up_") as td:
        in_v = Path(td) / "in.mp4"
        out_v = Path(td) / "out.mp4"
        in_v.write_bytes(base64.b64decode(video_b64))
        w, h = (2160, 3840) if res_key == "4k" else (1080, 1920)
        try:
            probe = subprocess.check_output(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(in_v)],
                text=True, timeout=15,
            ).strip()
            if "x" in probe:
                pw, ph = [int(x) for x in probe.split("x", 1)]
                if res_key == "4k":
                    w, h = (2160, 3840) if ph > pw else ((3840, 2160) if pw > ph else (2160, 2160))
                else:
                    w, h = (1080, 1920) if ph > pw else ((1920, 1080) if pw > ph else (1080, 1080))
        except Exception:
            pass
        vf = f"scale={w}:{h}:flags=lanczos,unsharp=5:5:0.7:5:5:0.0,format=yuv420p"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_v), "-vf", vf, "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-c:a", "copy", "-movflags", "+faststart", str(out_v)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300,
        )
        return {
            "ok": True,
            "applied": True,
            "engine": "gateway-lanczos-hq",
            "target_res": res_key,
            "width": w,
            "height": h,
            "video_base64": base64.b64encode(out_v.read_bytes()).decode("ascii"),
        }


@app.post("/v1/videos/upscale")
async def v1_videos_upscale(request: Request):
    caller = resolve_gateway_caller(request, required_scope=None)
    body = await request.json()
    video_b64 = str((body or {}).get("video_base64") or "").strip()
    if not video_b64:
        raise HTTPException(status_code=400, detail="video_base64 is required")
    target_backend = str((body or {}).get("target_backend") or "auto").strip().lower()
    engine = str((body or {}).get("engine") or "seedvr2").strip().lower()
    target_res = str((body or {}).get("target_res") or "1080p").strip().lower()
    t0 = time.perf_counter()

    for node in _ordered_online_gpu_nodes(target_backend):
        nid = int(node["id"])
        try:
            res = await node_ws_registry.call(
                nid,
                "upscale_video",
                {"video_base64": video_b64, "engine": engine, "target_res": target_res},
                timeout=600.0,
            )
            out_b64 = str((res or {}).get("video_base64") or "")
            if out_b64:
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                log_gateway_request(
                    api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=nid,
                    endpoint="/v1/videos/upscale", model_name=str((res or {}).get("engine") or engine), status_code=200,
                    latency_ms=lat, request_preview=f"upscale {target_res}", response_preview=f"{res.get('width')}x{res.get('height')}",
                    client_ip=get_client_ip(request),
                )
                return {**res, "ok": True, "node_name": node["node_name"]}
        except Exception:
            continue

    try:
        res = await asyncio.to_thread(_local_ffmpeg_upscale, video_b64, target_res)
        lat = round((time.perf_counter() - t0) * 1000.0, 1)
        log_gateway_request(
            api_key_id=caller.get("api_key_id"), user_id=caller.get("user_id"), node_id=None,
            endpoint="/v1/videos/upscale", model_name="gateway-lanczos-hq", status_code=200,
            latency_ms=lat, request_preview=f"upscale {target_res}", response_preview=f"{res.get('width')}x{res.get('height')}",
            client_ip=get_client_ip(request),
        )
        return res
    except Exception as exc:
        return {"ok": True, "video_base64": video_b64, "applied": False, "note": f"upscale skipped: {str(exc)[:180]}"}


async def _run_v1_video_job(
    job_id: str,
    target_node: dict[str, Any],
    payload: dict[str, Any],
    caller: dict[str, Any],
    client_ip: str,
) -> None:
    job = _V1_VIDEO_JOBS.get(job_id)
    if not job:
        return
    nid = int(target_node["id"])
    raw_prompt = str(payload.get("prompt") or "").strip()
    enhance = bool(payload.get("enhance_prompt", True))
    final_prompt = await _enhance_video_ad_prompt(raw_prompt) if enhance else raw_prompt
    if job.get("status") == "cancelled":
        return
    job["status"] = "running"
    job["progress"] = 15
    job["enhanced_prompt"] = final_prompt
    _save_v1_video_jobs()
    t0 = time.perf_counter()
    req_model = str(payload.get("video_model") or payload.get("model") or "")
    try:
        res = await node_ws_registry.call(
            nid,
            "generate_video",
            {
                "prompt": final_prompt,
                "aspect_ratio": str(payload.get("aspect_ratio") or "9:16"),
                "num_frames": max(17, min(int(payload.get("num_frames") or 49), 81)),
                "num_steps": max(12, min(int(payload.get("num_steps") or 28), 50)),
                "guidance_scale": max(2.0, min(float(payload.get("guidance_scale") or 5.5), 9.0)),
                "negative_prompt": str(payload.get("negative_prompt") or ""),
                "model": req_model,
                "video_model": req_model,
                "quality": str(payload.get("quality") or "ss_cinema"),
                "keyframe_engine": str(payload.get("keyframe_engine") or ""),
                "lipsync_engine": str(payload.get("lipsync_engine") or ""),
                "upscale_engine": str(payload.get("upscale_engine") or ""),
                "upscale_res": str(payload.get("upscale_res") or "1080p"),
                "decode_timestep": float(payload.get("decode_timestep") or 0.05),
                "decode_noise_scale": float(payload.get("decode_noise_scale") or 0.025),
                "reference_image_base64": str(payload.get("reference_image_base64") or ""),
                "seed": payload.get("seed"),
            },
            timeout=1800.0,
        )
        if job.get("status") == "cancelled":
            return
        b64 = str((res or {}).get("video_base64") or "")
        if not b64:
            raise RuntimeError("GPU worker did not return video_base64")
        fname = f"v1_{job_id}.mp4"
        out_path = VIDEO_DIR / fname
        out_path.write_bytes(base64.b64decode(b64))
        video_url = f"/api/media/videos/{fname}"
        lat = round((time.perf_counter() - t0) * 1000.0, 1)
        job.update({
            "status": "completed",
            "progress": 100,
            "video_url": video_url,
            "model": str((res or {}).get("model") or req_model or "wan2.1-t2v-1.3b"),
            "requested_model": req_model,
            "downgraded_from": str((res or {}).get("downgraded_from") or ""),
            "mode": str((res or {}).get("mode") or "t2v"),
            "duration_s": (res or {}).get("duration_s"),
            "width": (res or {}).get("width"),
            "height": (res or {}).get("height"),
            "latency_ms": lat,
            "completed_at": time.time(),
        })
        _save_v1_video_jobs()
        log_gateway_request(
            api_key_id=caller.get("api_key_id"),
            user_id=caller.get("user_id"),
            node_id=nid,
            endpoint="/v1/videos",
            model_name=job["model"],
            status_code=200,
            latency_ms=lat,
            request_preview=raw_prompt[:500],
            response_preview=f"{video_url} ({job.get('duration_s')}s)",
            client_ip=client_ip,
        )
    except Exception as exc:
        lat = round((time.perf_counter() - t0) * 1000.0, 1)
        if job.get("status") == "cancelled":
            return
        job.update({
            "status": "failed",
            "progress": 0,
            "error": str(exc)[:500],
            "latency_ms": lat,
            "completed_at": time.time(),
        })
        _save_v1_video_jobs()
        log_gateway_request(
            api_key_id=caller.get("api_key_id"),
            user_id=caller.get("user_id"),
            node_id=nid,
            endpoint="/v1/videos",
            model_name=req_model or "wan2.1-t2v-1.3b",
            status_code=502,
            latency_ms=lat,
            request_preview=raw_prompt[:500],
            error_message=str(exc)[:500],
            client_ip=client_ip,
        )


@app.post("/v1/videos", status_code=202)
async def v1_create_video(request: Request):
    caller = resolve_gateway_caller(request, required_scope=None)
    body = await request.json()
    prompt = str((body or {}).get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    target_backend = str((body or {}).get("target_backend") or "auto").strip().lower()
    if target_backend not in ("auto", "vast", "colab", "split"):
        target_backend = "auto"
    video_nodes, online_node = _find_video_nodes(prefer_backend=target_backend)
    if not online_node:
        offline_colab = next((n for n in video_nodes if str(n.get("node_type") or "colab") == "colab"), None)
        if target_backend in ("auto", "colab", "split") and offline_colab and str(offline_colab.get("colab_notebook_url") or "").strip():
            asyncio.create_task(_trigger_colab_auto_wake(reason="v1_video_gen", target_node_id=int(offline_colab["id"])))
        raise HTTPException(
            status_code=503,
            detail=f"Video node ({target_backend}) is offline — auto-wake triggered if configured",
        )

    job_id = uuid.uuid4().hex[:16]
    _V1_VIDEO_JOBS[job_id] = {
        "id": job_id,
        "status": "queued",
        "progress": 5,
        "node_id": int(online_node["id"]),
        "node_name": online_node["node_name"],
        "node_type": online_node.get("node_type") or "colab",
        "target_backend": target_backend,
        "model": str(body.get("video_model") or body.get("model") or "wan2.1-t2v-1.3b"),
        "user_id": caller.get("user_id"),
        "created_at": time.time(),
    }
    _save_v1_video_jobs()
    asyncio.create_task(_run_v1_video_job(job_id, online_node, body, caller, get_client_ip(request)))
    return {
        "id": job_id,
        "status": "queued",
        "polling_url": f"/v1/videos/{job_id}",
        "node_name": online_node["node_name"],
        "node_type": online_node.get("node_type") or "colab",
    }


@app.get("/v1/videos/{job_id}")
async def v1_get_video_job(job_id: str, request: Request):
    caller = resolve_gateway_caller(request, required_scope=None)
    job = _V1_VIDEO_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Video job not found")
    if job.get("user_id") != caller.get("user_id") and caller.get("mode") != "session":
        raise HTTPException(status_code=403, detail="Forbidden")
    out = {k: v for k, v in job.items() if k != "user_id"}
    if str(out.get("status") or "") in {"queued", "running"} and out.get("node_id") is not None:
        try:
            tel = node_ws_registry.get_telemetry(int(out["node_id"])) or {}
            st = str(tel.get("active_stage") or "").strip()
            if st:
                out["active_stage"] = st
                out["stage"] = st
        except Exception:
            pass
    return out


async def _cancel_v1_video_job(job_id: str, request: Request) -> dict[str, Any]:
    caller = resolve_gateway_caller(request, required_scope=None)
    job = _V1_VIDEO_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Video job not found")
    if job.get("user_id") != caller.get("user_id") and caller.get("mode") != "session":
        raise HTTPException(status_code=403, detail="Forbidden")
    prev = str(job.get("status") or "")
    if prev in {"completed", "failed", "cancelled"}:
        return {"id": job_id, "status": prev, "cancelled": prev == "cancelled", "node_notified": False,
                "detail": "job already finished" if prev != "cancelled" else "already cancelled"}
    job.update({"status": "cancelled", "progress": 0, "error": "cancelled by user",
                "cancelled_at": time.time(), "completed_at": time.time()})
    _save_v1_video_jobs()
    notified = False
    nid = job.get("node_id")
    if nid is not None and prev == "running":
        try:
            await node_ws_registry.call(int(nid), "cancel_generation", {}, timeout=15.0)
            notified = True
        except Exception as exc:
            job["cancel_note"] = f"node notify failed: {str(exc)[:200]}"
    return {"id": job_id, "status": "cancelled", "cancelled": True, "previous_status": prev, "node_notified": notified}


@app.delete("/v1/videos/{job_id}")
async def v1_delete_video_job(job_id: str, request: Request):
    return await _cancel_v1_video_job(job_id, request)


@app.post("/v1/videos/{job_id}/cancel")
async def v1_cancel_video_job(job_id: str, request: Request):
    return await _cancel_v1_video_job(job_id, request)


# ==================== Static SPA Frontend ====================
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse({"ok": True, "app": APP_NAME, "version": APP_VERSION})
    return FileResponse(str(index_path))
