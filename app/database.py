import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pymysql
from pymysql.cursors import DictCursor

from app.config import (
    DEFAULT_ADMIN_EMAIL,
    DEFAULT_ADMIN_PASS,
    DEFAULT_ADMIN_USER,
    MYSQL_DB,
    MYSQL_HOST,
    MYSQL_PASSWORD,
    MYSQL_PORT,
    MYSQL_USER,
    SQLITE_DB_PATH,
    STORAGE_ENGINE,
)
from app.security import hash_password

APP_TZ = timezone(timedelta(hours=7))


def now_dt() -> datetime:
    return datetime.now(APP_TZ)


def now_str() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")


def translate_qmarks_to_mysql(sql: str, has_params: bool = False) -> str:
    """Convert SQLite `?` placeholders outside quotes/comments to PyMySQL `%s`."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            out.append("%%" if (has_params and ch == "%") else ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                out.append("*/")
                in_block_comment = False
                i += 2
            else:
                out.append("%%" if (has_params and ch == "%") else ch)
                i += 1
            continue

        if in_single:
            if ch == "\\" and nxt:
                out.append(ch)
                out.append("%%" if (has_params and nxt == "%") else nxt)
                i += 2
            elif ch == "'" and nxt == "'":
                out.append("''")
                i += 2
            else:
                if ch == "'":
                    in_single = False
                out.append("%%" if (has_params and ch == "%") else ch)
                i += 1
            continue

        if in_double:
            if ch == "\\" and nxt:
                out.append(ch)
                out.append("%%" if (has_params and nxt == "%") else nxt)
                i += 2
            elif ch == '"' and nxt == '"':
                out.append('""')
                i += 2
            else:
                if ch == '"':
                    in_double = False
                out.append("%%" if (has_params and ch == "%") else ch)
                i += 1
            continue

        if in_backtick:
            if ch == "`" and nxt == "`":
                out.append("``")
                i += 2
            else:
                if ch == "`":
                    in_backtick = False
                out.append("%%" if (has_params and ch == "%") else ch)
                i += 1
            continue

        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            out.append(ch)
            i += 1
        elif ch == "`":
            in_backtick = True
            out.append(ch)
            i += 1
        elif ch == "-" and nxt == "-" and (i + 2 >= n or sql[i + 2] in (" ", "\t", "\r", "\n")):
            in_line_comment = True
            out.append("--")
            i += 2
        elif ch == "/" and nxt == "*":
            in_block_comment = True
            out.append("/*")
            i += 2
        elif ch == "?":
            out.append("%s")
            i += 1
        elif ch == "%" and has_params:
            out.append("%%")
            i += 1
        else:
            out.append(ch)
            i += 1

    return "".join(out)


class _MySQLCursorWrapper:
    def __init__(self, cur: Any) -> None:
        self._cur = cur

    @property
    def lastrowid(self) -> Any:
        return self._cur.lastrowid

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def fetchone(self) -> Optional[dict[str, Any]]:
        row = self._cur.fetchone()
        self._cur.close()
        return row

    def fetchall(self) -> list[dict[str, Any]]:
        rows = list(self._cur.fetchall())
        self._cur.close()
        return rows


class _MySQLConnWrapper:
    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Any = None) -> _MySQLCursorWrapper:
        has_params = params is not None and len(params) > 0
        translated = translate_qmarks_to_mysql(sql, has_params=has_params)
        cur = self._conn.cursor()
        if has_params:
            cur.execute(translated, tuple(params))
        else:
            cur.execute(translated)
        return _MySQLCursorWrapper(cur)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def get_conn():
    if STORAGE_ENGINE == "mysql":
        raw = pymysql.connect(
            host=MYSQL_HOST,
            port=MYSQL_PORT,
            user=MYSQL_USER,
            password=MYSQL_PASSWORD,
            database=MYSQL_DB,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=30,
            write_timeout=30,
            cursorclass=DictCursor,
            autocommit=False,
        )
        return _MySQLConnWrapper(raw)
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


DEFAULT_SETTINGS: dict[str, str] = {
    "lb_strategy": "least_latency",
    "alert_webhook_url": "",
    "alert_webhook_type": "discord",
    "fallback_enabled": "false",
    "fallback_provider": "gemini",
    "fallback_api_key": "",
    "retention_days": "30",
}


MYSQL_DDL_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(64) NOT NULL UNIQUE,
        email VARCHAR(160) NOT NULL UNIQUE,
        full_name VARCHAR(160) NOT NULL DEFAULT '',
        password_hash VARCHAR(255) NOT NULL,
        role VARCHAR(20) NOT NULL DEFAULT 'user',
        is_active TINYINT(1) NOT NULL DEFAULT 1,
        failed_attempts INT NOT NULL DEFAULT 0,
        locked_until VARCHAR(32) NULL,
        last_login VARCHAR(32) NULL,
        created_at VARCHAR(32) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS api_keys (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        name VARCHAR(120) NOT NULL,
        key_prefix VARCHAR(32) NOT NULL,
        key_hash VARCHAR(128) NOT NULL UNIQUE,
        scopes VARCHAR(32) NOT NULL DEFAULT 'llm,ocr',
        rpm_limit INT NOT NULL DEFAULT 60,
        rpd_limit INT NOT NULL DEFAULT 1000,
        is_active TINYINT(1) NOT NULL DEFAULT 1,
        expires_at VARCHAR(32) NULL,
        last_used_at VARCHAR(32) NULL,
        created_at VARCHAR(32) NOT NULL,
        INDEX idx_ak_user (user_id),
        CONSTRAINT fk_ak_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS colab_nodes (
        id INT AUTO_INCREMENT PRIMARY KEY,
        node_name VARCHAR(120) NOT NULL UNIQUE,
        node_secret_hash VARCHAR(128) NOT NULL,
        tunnel_url VARCHAR(255) NOT NULL DEFAULT '',
        gpu_name VARCHAR(120) NOT NULL DEFAULT '',
        vram_used_mb INT NOT NULL DEFAULT 0,
        vram_total_mb INT NOT NULL DEFAULT 0,
        supported_models TEXT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'OFFLINE',
        priority INT NOT NULL DEFAULT 10,
        latency_ms DOUBLE NOT NULL DEFAULT 0,
        uptime_seconds BIGINT NOT NULL DEFAULT 0,
        last_heartbeat_at VARCHAR(32) NULL,
        created_at VARCHAR(32) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS request_logs (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        api_key_id INT NULL,
        user_id INT NULL,
        node_id INT NULL,
        endpoint VARCHAR(120) NOT NULL,
        model_name VARCHAR(120) NOT NULL DEFAULT '',
        status_code INT NOT NULL DEFAULT 200,
        latency_ms DOUBLE NOT NULL DEFAULT 0,
        prompt_tokens INT NOT NULL DEFAULT 0,
        completion_tokens INT NOT NULL DEFAULT 0,
        request_preview TEXT NULL,
        response_preview TEXT NULL,
        error_message TEXT NULL,
        client_ip VARCHAR(64) NOT NULL DEFAULT '',
        created_at VARCHAR(32) NOT NULL,
        INDEX idx_rl_created (created_at),
        INDEX idx_rl_key (api_key_id, created_at),
        INDEX idx_rl_node (node_id, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS node_metrics_history (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        node_id INT NOT NULL,
        vram_percent DOUBLE NOT NULL DEFAULT 0,
        avg_latency_ms DOUBLE NOT NULL DEFAULT 0,
        rpm INT NOT NULL DEFAULT 0,
        recorded_at VARCHAR(32) NOT NULL,
        INDEX idx_nmh_node_time (node_id, recorded_at),
        CONSTRAINT fk_nmh_node FOREIGN KEY (node_id) REFERENCES colab_nodes(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS system_settings (
        setting_key VARCHAR(120) PRIMARY KEY,
        setting_value TEXT NULL,
        updated_at VARCHAR(32) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]


def _migrate_v3_columns(conn: Any) -> None:
    """Idempotently add v3 columns to colab_nodes and api_keys on both MySQL and SQLite."""
    migrations = {
        "colab_nodes": [
            ("node_type", "VARCHAR(16) NOT NULL DEFAULT 'colab'", "TEXT NOT NULL DEFAULT 'colab'"),
            ("google_account", "VARCHAR(160) NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
            ("colab_notebook_url", "TEXT NULL", "TEXT NOT NULL DEFAULT ''"),
            ("runtime_tier", "VARCHAR(64) NOT NULL DEFAULT 'Free T4'", "TEXT NOT NULL DEFAULT 'Free T4'"),
            ("daily_token_limit", "BIGINT NOT NULL DEFAULT 500000", "INTEGER NOT NULL DEFAULT 500000"),
            ("os_user", "VARCHAR(100) NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
            ("hostname", "VARCHAR(120) NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ],
        "api_keys": [
            ("daily_token_limit", "BIGINT NOT NULL DEFAULT 200000", "INTEGER NOT NULL DEFAULT 200000"),
            ("allowed_models", "VARCHAR(500) NOT NULL DEFAULT '*'", "TEXT NOT NULL DEFAULT '*'"),
            ("target_preference", "VARCHAR(16) NOT NULL DEFAULT 'auto'", "TEXT NOT NULL DEFAULT 'auto'"),
            ("allowed_ips", "VARCHAR(500) NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
            ("allowed_origins", "VARCHAR(500) NOT NULL DEFAULT '*'", "TEXT NOT NULL DEFAULT '*'"),
        ],
    }
    for tbl, cols in migrations.items():
        if STORAGE_ENGINE == "mysql":
            existing = {r["Field"] for r in conn.execute(f"SHOW COLUMNS FROM `{tbl}`").fetchall()}
            for col_name, mysql_def, _ in cols:
                if col_name not in existing:
                    conn.execute(f"ALTER TABLE `{tbl}` ADD COLUMN `{col_name}` {mysql_def}")
        else:
            existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            for col_name, _, sqlite_def in cols:
                if col_name not in existing:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {sqlite_def}")


def init_db() -> None:
    with db_session() as conn:
        if STORAGE_ENGINE == "mysql":
            for ddl in MYSQL_DDL_STATEMENTS:
                conn.execute(ddl)
            _migrate_v3_columns(conn)
            ts = now_str()
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT IGNORE INTO system_settings (setting_key, setting_value, updated_at) VALUES (?, ?, ?)",
                    (k, v, ts),
                )
        else:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin','user')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until TEXT,
                    last_login TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    scopes TEXT NOT NULL DEFAULT 'llm,ocr',
                    rpm_limit INTEGER NOT NULL DEFAULT 60,
                    rpd_limit INTEGER NOT NULL DEFAULT 1000,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    expires_at TEXT,
                    last_used_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS colab_nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_name TEXT UNIQUE NOT NULL,
                    node_secret_hash TEXT NOT NULL,
                    tunnel_url TEXT NOT NULL DEFAULT '',
                    gpu_name TEXT NOT NULL DEFAULT '',
                    vram_used_mb INTEGER NOT NULL DEFAULT 0,
                    vram_total_mb INTEGER NOT NULL DEFAULT 0,
                    supported_models TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'OFFLINE' CHECK(status IN ('ONLINE','OFFLINE','MAINTENANCE')),
                    priority INTEGER NOT NULL DEFAULT 10,
                    latency_ms REAL NOT NULL DEFAULT 0,
                    uptime_seconds INTEGER NOT NULL DEFAULT 0,
                    last_heartbeat_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS request_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    api_key_id INTEGER,
                    user_id INTEGER,
                    node_id INTEGER,
                    endpoint TEXT NOT NULL,
                    model_name TEXT NOT NULL DEFAULT '',
                    status_code INTEGER NOT NULL DEFAULT 200,
                    latency_ms REAL NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    request_preview TEXT NOT NULL DEFAULT '',
                    response_preview TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rl_created ON request_logs (created_at);

                CREATE TABLE IF NOT EXISTS node_metrics_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id INTEGER NOT NULL,
                    vram_percent REAL NOT NULL DEFAULT 0,
                    avg_latency_ms REAL NOT NULL DEFAULT 0,
                    rpm INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY(node_id) REFERENCES colab_nodes(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS system_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )
            _migrate_v3_columns(conn)
            ts = now_str()
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO system_settings (setting_key, setting_value, updated_at) VALUES (?, ?, ?)",
                    (k, v, ts),
                )

        # Seed default admin if no admin exists
        admin_row = conn.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not admin_row:
            conn.execute(
                """
                INSERT INTO users (username, email, full_name, password_hash, role, is_active, created_at)
                VALUES (?, ?, ?, ?, 'admin', 1, ?)
                """,
                (
                    DEFAULT_ADMIN_USER,
                    DEFAULT_ADMIN_EMAIL,
                    "Gateway Administrator",
                    hash_password(DEFAULT_ADMIN_PASS),
                    now_str(),
                ),
            )


def get_setting(key: str, default: str = "") -> str:
    with db_session() as conn:
        row = conn.execute("SELECT setting_value FROM system_settings WHERE setting_key=?", (key,)).fetchone()
        if not row or row["setting_value"] is None:
            return default
        return str(row["setting_value"])


def get_all_settings() -> dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    with db_session() as conn:
        rows = conn.execute("SELECT setting_key, setting_value FROM system_settings").fetchall()
    for r in rows:
        out[str(r["setting_key"])] = str(r["setting_value"] or "")
    return out


def set_setting(key: str, value: str) -> None:
    ts = now_str()
    with db_session() as conn:
        if STORAGE_ENGINE == "mysql":
            conn.execute(
                """
                INSERT INTO system_settings (setting_key, setting_value, updated_at)
                VALUES (?, ?, ?)
                ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value), updated_at=VALUES(updated_at)
                """,
                (key, value, ts),
            )
        else:
            conn.execute(
                """
                INSERT INTO system_settings (setting_key, setting_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value, updated_at=excluded.updated_at
                """,
                (key, value, ts),
            )


def rows_to_dicts(rows: list[Any]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]
