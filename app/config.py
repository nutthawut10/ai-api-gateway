import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AIGW_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

ENV_FILE = DATA_DIR / ".secrets.env"


def _load_or_create_secrets() -> dict[str, str]:
    secrets_map: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                secrets_map[k.strip()] = v.strip()

    changed = False
    if "JWT_SECRET" not in secrets_map:
        secrets_map["JWT_SECRET"] = secrets.token_urlsafe(48)
        changed = True

    if changed:
        content = "\n".join(f"{k}={v}" for k, v in secrets_map.items()) + "\n"
        ENV_FILE.write_text(content, encoding="utf-8")
        try:
            os.chmod(ENV_FILE, 0o600)
        except OSError:
            pass
    return secrets_map


_SECRETS = _load_or_create_secrets()

APP_NAME = "AI API Gateway & Monitor"
APP_VERSION = "1.1.0"
PUBLIC_GATEWAY_URL = os.environ.get("AIGW_PUBLIC_URL", "https://ai.nutthawut.dev").rstrip("/")

JWT_SECRET = os.environ.get("AIGW_JWT_SECRET", _SECRETS["JWT_SECRET"])
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.environ.get("AIGW_JWT_EXPIRE_HOURS", "24"))
COOKIE_NAME = "aigw_session"
COOKIE_SECURE = os.environ.get("AIGW_COOKIE_SECURE", "true").lower() == "true"

MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15

DEFAULT_ADMIN_USER = os.environ.get("AIGW_ADMIN_USER", "nutthawut10")
DEFAULT_ADMIN_EMAIL = os.environ.get("AIGW_ADMIN_EMAIL", "admin@nutthawut.dev")
DEFAULT_ADMIN_PASS = os.environ.get("AIGW_ADMIN_PASS", "B2sy2bb3*q")

# Storage configuration (MariaDB/MySQL primary, SQLite fallback)
SQLITE_DB_PATH = str(DATA_DIR / "ai_gateway.sqlite3")
MYSQL_HOST = os.environ.get("AIGW_MYSQL_HOST", "127.0.0.1").strip()
MYSQL_PORT = int(os.environ.get("AIGW_MYSQL_PORT", "3306"))
MYSQL_USER = os.environ.get("AIGW_MYSQL_USER", "").strip()
MYSQL_PASSWORD = os.environ.get("AIGW_MYSQL_PASSWORD", "")
MYSQL_DB = os.environ.get("AIGW_MYSQL_DB", "ai_gateway_db").strip()

_raw_storage = os.environ.get("AIGW_STORAGE", "").strip().lower()
if _raw_storage in ("mysql", "sqlite"):
    STORAGE_ENGINE = _raw_storage
else:
    STORAGE_ENGINE = "mysql" if MYSQL_USER else "sqlite"

STORAGE_DB_NAME = MYSQL_DB if STORAGE_ENGINE == "mysql" else Path(SQLITE_DB_PATH).name
