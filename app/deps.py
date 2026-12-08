from datetime import datetime
from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, status

from app.config import COOKIE_NAME
from app.database import APP_TZ, db_session, now_dt, now_str
from app.security import decode_access_token, hash_token, rate_limiter


def get_client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _load_user_from_token(token: str) -> Optional[dict[str, Any]]:
    payload = decode_access_token(token)
    if not payload or "sub" not in payload:
        return None
    with db_session() as conn:
        row = conn.execute(
            "SELECT id, username, email, full_name, role, is_active, last_login, created_at FROM users WHERE id=?",
            (int(payload["sub"]),),
        ).fetchone()
    if not row:
        return None
    user = dict(row)
    user["is_active"] = bool(user.get("is_active", 1))
    return user


def get_current_user(request: Request) -> dict[str, Any]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and not auth[7:].strip().startswith("sk-gw-"):
            token = auth[7:].strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="กรุณาเข้าสู่ระบบ")

    user = _load_user_from_token(token)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="เซสชันหมดอายุ กรุณาเข้าสู่ระบบใหม่")
    if not user["is_active"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="บัญชีนี้ถูกระงับการใช้งาน")
    return user


def require_admin(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="เฉพาะผู้ดูแลระบบ (Admin) เท่านั้น")
    return user


def resolve_gateway_caller(request: Request, required_scope: Optional[str] = None) -> dict[str, Any]:
    """
    Authenticate /v1/* requests via either:
      1. `Authorization: Bearer sk-gw-...` (or `X-API-Key: sk-gw-...`) with scope & RPM/RPD quota enforcement
      2. Logged-in dashboard session cookie (for built-in AI Playground)
    """
    raw_key = ""
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        cand = auth[7:].strip()
        if cand.startswith("sk-gw-"):
            raw_key = cand
    if not raw_key:
        xkey = request.headers.get("x-api-key", "").strip()
        if xkey.startswith("sk-gw-"):
            raw_key = xkey

    if raw_key:
        key_hash = hash_token(raw_key)
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT k.*, u.username AS owner_username, u.is_active AS owner_active
                FROM api_keys k
                JOIN users u ON u.id = k.user_id
                WHERE k.key_hash = ?
                """,
                (key_hash,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Invalid API key")
            rec = dict(row)
            if not rec.get("is_active") or not rec.get("owner_active"):
                raise HTTPException(status_code=403, detail="API key is revoked or owner account is disabled")
            if rec.get("expires_at"):
                exp = datetime.strptime(rec["expires_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=APP_TZ)
                if now_dt() > exp:
                    raise HTTPException(status_code=403, detail="API key has expired")

            scopes = {s.strip().lower() for s in str(rec.get("scopes") or "").split(",") if s.strip()}
            if required_scope and required_scope.lower() not in scopes:
                raise HTTPException(status_code=403, detail=f"API key does not include '{required_scope}' scope")

            allowed_ips = [x.strip() for x in str(rec.get("allowed_ips") or "").split(",") if x.strip()]
            client_ip = get_client_ip(request)
            if allowed_ips and client_ip not in allowed_ips:
                raise HTTPException(status_code=403, detail=f"IP {client_ip} is not allowed for this API key")

            rpm_limit = int(rec.get("rpm_limit") or 60)
            rpd_limit = int(rec.get("rpd_limit") or 1000)
            if not rate_limiter.check(f"key_rpm:{rec['id']}", limit=rpm_limit, window_seconds=60):
                raise HTTPException(status_code=429, detail=f"Rate limit exceeded ({rpm_limit} requests/min)")
            if not rate_limiter.check(f"key_rpd:{rec['id']}", limit=rpd_limit, window_seconds=86400):
                raise HTTPException(status_code=429, detail=f"Daily quota exceeded ({rpd_limit} requests/day)")

            daily_token_limit = int(rec.get("daily_token_limit") or 0)
            if daily_token_limit > 0:
                today_start = now_dt().replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
                tok_row = conn.execute(
                    "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used FROM request_logs WHERE api_key_id=? AND created_at >= ?",
                    (rec["id"], today_start),
                ).fetchone()
                used_today = int((tok_row or {}).get("used") or 0) if isinstance(tok_row, dict) else int(tok_row["used"] or 0)
                if used_today >= daily_token_limit:
                    raise HTTPException(
                        status_code=429,
                        detail=f"Daily token limit exceeded ({used_today:,} / {daily_token_limit:,} tokens)",
                    )

            conn.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (now_str(), rec["id"]))

        return {
            "mode": "api_key",
            "api_key_id": rec["id"],
            "user_id": rec["user_id"],
            "scopes": scopes,
            "allowed_models": str(rec.get("allowed_models") or "*"),
            "target_preference": str(rec.get("target_preference") or "auto"),
            "allowed_origins": str(rec.get("allowed_origins") or "*"),
            "api_key": rec,
        }

    # Fallback: session cookie for built-in Playground
    token = request.cookies.get(COOKIE_NAME)
    if token:
        user = _load_user_from_token(token)
        if user and user["is_active"]:
            return {
                "mode": "session",
                "api_key_id": None,
                "user_id": user["id"],
                "scopes": {"llm", "ocr"},
                "allowed_models": "*",
                "target_preference": "auto",
                "allowed_origins": "*",
                "user": user,
            }

    raise HTTPException(
        status_code=401,
        detail="Missing or invalid Bearer API key (expected Authorization: Bearer sk-gw-...)",
    )
