"""
db.py — BaseDb class and shared database helpers for MCP services.

Each service subclasses BaseDb and implements:
  - SCHEMA_SQL: str  — full CREATE TABLE ... DDL for the service's tables
  - SCHEMA_VERSION: int
  - _seed(conn)      — optional seed data
  - _migrate(conn, from_version) — schema migrations

BaseDb provides:
  - WAL mode + foreign keys setup
  - Schema version tracking and migration orchestration
  - Atomic API cap enforcement (check_and_increment_usage)
  - Travel time / generic result cache
  - Auth helpers (tokens, codes, auth failures)
  - slugify / generate_handle / resolve_entity

Usage:
    from mcp_common.db import BaseDb, slugify, generate_handle

    class Db(BaseDb):
        SCHEMA_VERSION = 1
        SCHEMA_SQL = \"\"\"
            CREATE TABLE IF NOT EXISTS my_table (...);
        \"\"\"
        def _seed(self, conn): ...
        def _migrate(self, conn, from_version): ...
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Common schema tables — included in every service's DB
# ---------------------------------------------------------------------------

COMMON_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

-- Google/external API monthly usage counter (per SKU per Pacific-time month).
CREATE TABLE IF NOT EXISTS api_usage (
    month   TEXT NOT NULL,
    sku     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, sku)
);

-- Daily burst counter (per SKU per UTC date).
CREATE TABLE IF NOT EXISTS api_usage_daily (
    date    TEXT NOT NULL,
    sku     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, sku)
);

-- Generic result cache (24h TTL). Used by travel_time and similar.
CREATE TABLE IF NOT EXISTS result_cache (
    cache_key   TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    cached_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

-- OAuth clients (DCR)
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id               TEXT PRIMARY KEY,
    client_secret_hash      TEXT,
    redirect_uris_json      TEXT NOT NULL,
    client_name             TEXT,
    registered_at           TEXT NOT NULL
);

-- OAuth authorization codes
-- user_id column added in multi-user support; NULL means pre-existing single-user row.
CREATE TABLE IF NOT EXISTS auth_codes (
    code                TEXT PRIMARY KEY,
    client_id           TEXT NOT NULL,
    redirect_uri        TEXT NOT NULL,
    code_challenge      TEXT NOT NULL,
    scope               TEXT,
    expires_at          TEXT NOT NULL,
    used                INTEGER NOT NULL DEFAULT 0,
    user_id             INTEGER
);

-- MCP access + refresh tokens
-- user_id column added in multi-user support; NULL means pre-existing single-user row.
CREATE TABLE IF NOT EXISTS tokens (
    token_hash          TEXT PRIMARY KEY,
    token_type          TEXT NOT NULL,
    client_id           TEXT NOT NULL,
    scope               TEXT,
    expires_at          TEXT NOT NULL,
    refresh_token_hash  TEXT,
    access_token_hash   TEXT,
    revoked             INTEGER NOT NULL DEFAULT 0,
    user_id             INTEGER
);

-- Rate limiting: failed auth attempts per IP
CREATE TABLE IF NOT EXISTS auth_failures (
    ip              TEXT NOT NULL,
    failed_at       TEXT NOT NULL,
    endpoint        TEXT NOT NULL
);

-- Cap warning tracking: one Discord notice per SKU per month
CREATE TABLE IF NOT EXISTS cap_warnings_sent (
    month   TEXT NOT NULL,
    sku     TEXT NOT NULL,
    PRIMARY KEY (month, sku)
);

-- GitHub login cache: maps numeric user ID to their current login (fetched via OAuth
-- or via the get-user-by-ID endpoint when >24h stale). Never used as an identity key
-- — only for display (commit messages, Discord alerts, tool output).
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    github_login    TEXT NOT NULL,
    fetched_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_result_cache_expires ON result_cache(expires_at);
CREATE INDEX IF NOT EXISTS idx_tokens_expires       ON tokens(expires_at);
CREATE INDEX IF NOT EXISTS idx_codes_expires        ON auth_codes(expires_at);
CREATE INDEX IF NOT EXISTS idx_failures_ip          ON auth_failures(ip, failed_at);
"""


# ---------------------------------------------------------------------------
# Schema for auth.db (superset of COMMON_SCHEMA_SQL — auth.db has all common
# tables plus it IS the home for OAuth, tokens, and the users cache for all
# services when using the multi-user registry pattern).
# ---------------------------------------------------------------------------

AUTH_DB_SCHEMA_SQL = COMMON_SCHEMA_SQL


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def pacific_month() -> str:
    """Return current month as YYYY-MM in America/Los_Angeles (Google billing tz)."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m")


def pacific_date_str() -> str:
    """Return current date as YYYY-MM-DD in America/Los_Angeles."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def pacific_next_month_reset() -> str:
    """Return ISO date string of the first day of next month in Pacific time."""
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    if now.month == 12:
        reset = now.replace(year=now.year + 1, month=1, day=1,
                            hour=0, minute=0, second=0, microsecond=0)
    else:
        reset = now.replace(month=now.month + 1, day=1,
                            hour=0, minute=0, second=0, microsecond=0)
    return reset.strftime("%Y-%m-%d")


def utc_date_str() -> str:
    """Return current date as YYYY-MM-DD UTC (used for daily burst counter)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Handle helpers
# ---------------------------------------------------------------------------

def slugify(name: str) -> str:
    """
    Convert a display name to a lowercase handle slug.
    Rules: lowercase, only a-z 0-9 and hyphens, collapse runs, strip
    leading/trailing hyphens, truncate to 40 chars.
    """
    s = name.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    s = s[:40].rstrip("-")
    return s or "item"


def generate_handle(name: str, existing_handles: set[str]) -> str:
    """
    Generate a unique handle from name. Appends -2, -3, ... on collision.
    existing_handles: set of all handles already in use (including archived).
    """
    base = slugify(name)
    candidate = base
    suffix = 2
    while candidate in existing_handles:
        suffix_str = f"-{suffix}"
        truncated = base[: 40 - len(suffix_str)]
        candidate = truncated + suffix_str
        suffix += 1
    return candidate


# ---------------------------------------------------------------------------
# Generic entity resolver
# ---------------------------------------------------------------------------

class EntityNotFoundError(ValueError):
    """Raised when resolve_entity finds no match."""
    pass


class EntityAmbiguousError(ValueError):
    """Raised when resolve_entity finds multiple matches."""
    def __init__(self, ref: str, candidates: list[dict]) -> None:
        self.ref = ref
        self.candidates = candidates
        lines = [
            f"  {c.get('handle', c.get('id', '?'))} — {c.get('name', '?')}"
            for c in candidates
        ]
        super().__init__(
            f"'{ref}' matches multiple items. Be more specific:\n" + "\n".join(lines)
        )


def resolve_entity(
    ref: str,
    conn: sqlite3.Connection,
    table: str,
    *,
    extra_join: str = "",
    extra_cols: str = "",
    id_col: str = "id",
    place_id_col: str | None = "place_id",
    handle_col: str = "handle",
    aliases_col: str = "aliases_json",
    name_col: str = "name",
) -> dict:
    """
    Generic resolver for any entity table with handle/alias/name columns.

    Match order:
      1. Exact id
      2. Exact place_id (if place_id_col is not None)
      3. Exact handle (case-insensitive)
      4. Exact alias (case-insensitive, in aliases_json)
      5. Exact name (case-insensitive)
      6. Unambiguous prefix or substring of name or handle

    Raises EntityAmbiguousError or EntityNotFoundError.
    """
    base_sql = f"SELECT t.* {extra_cols} FROM {table} t {extra_join}"
    ref_lower = ref.lower().strip()

    # 1. Exact id
    row = conn.execute(base_sql + f" WHERE t.{id_col} = ?", (ref,)).fetchone()
    if row:
        return dict(row)

    # 2. Exact place_id
    if place_id_col:
        row = conn.execute(
            base_sql + f" WHERE t.{place_id_col} = ?", (ref,)
        ).fetchone()
        if row:
            return dict(row)

    # 3. Exact handle (case-insensitive)
    row = conn.execute(
        base_sql + f" WHERE lower(t.{handle_col}) = ?", (ref_lower,)
    ).fetchone()
    if row:
        return dict(row)

    # 4. Exact alias (case-insensitive)
    all_rows = conn.execute(base_sql).fetchall()
    for r in all_rows:
        aliases = json.loads(r[aliases_col] or "[]")
        if any(a.lower() == ref_lower for a in aliases):
            return dict(r)

    # 5. Exact name (case-insensitive)
    row = conn.execute(
        base_sql + f" WHERE lower(t.{name_col}) = ?", (ref_lower,)
    ).fetchone()
    if row:
        return dict(row)

    # 6. Unambiguous prefix or substring
    matches = []
    for r in all_rows:
        name_lower = (r[name_col] or "").lower()
        handle_lower = (r[handle_col] or "").lower()
        if ref_lower in name_lower or ref_lower in handle_lower:
            matches.append(dict(r))

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        candidates = [
            {"handle": m.get(handle_col), "name": m.get(name_col, "?")}
            for m in matches
        ]
        raise EntityAmbiguousError(ref, candidates)

    # Build suggestions
    suggestions = []
    words = ref_lower.split()
    for r in all_rows:
        name_lower = (r[name_col] or "").lower()
        handle_lower = (r[handle_col] or "").lower()
        if any(w in name_lower or w in handle_lower for w in words if len(w) >= 3):
            suggestions.append(
                f"{r[handle_col]} — {r[name_col]}"
            )
    if suggestions:
        raise EntityNotFoundError(
            f"No item found for '{ref}'. Did you mean:\n" +
            "\n".join(f"  {s}" for s in suggestions[:5])
        )
    raise EntityNotFoundError(
        f"No item found for '{ref}'."
    )


# ---------------------------------------------------------------------------
# CapExceededError — imported by services that need API cap enforcement
# ---------------------------------------------------------------------------

class CapExceededError(Exception):
    """Raised when an API usage cap is exceeded."""
    def __init__(
        self,
        sku: str,
        cap: int,
        current: int,
        reset_date: str,
        limit_type: str = "monthly",
    ) -> None:
        self.sku = sku
        self.cap = cap
        self.current = current
        self.reset_date = reset_date
        self.limit_type = limit_type
        super().__init__(
            f"{limit_type.capitalize()} cap exceeded for SKU '{sku}': "
            f"{current}/{cap} used. Resets: {reset_date}."
        )


# ---------------------------------------------------------------------------
# BaseDb
# ---------------------------------------------------------------------------

class BaseDb:
    """
    Abstract base for all MCP service databases.

    Subclasses must define:
        SCHEMA_VERSION: int
        SCHEMA_SQL: str   — service-specific DDL (CREATE TABLE IF NOT EXISTS ...)

    Subclasses may override:
        _seed(conn)
        _migrate(conn, from_version)
    """

    SCHEMA_VERSION: int = 0
    SCHEMA_SQL: str = ""

    def __init__(self, path: str) -> None:
        self._path = path
        self._ensure_dir()
        self._init_schema()

    def _ensure_dir(self) -> None:
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def conn(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager returning a WAL-mode connection with foreign keys."""
        c = sqlite3.connect(self._path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA journal_mode = WAL")
            c.execute("PRAGMA foreign_keys = ON")
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def _init_schema(self) -> None:
        with self.conn() as c:
            row = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
            ).fetchone()
            already_initialized = row is not None

            # Apply common tables first, then service-specific tables
            c.executescript(COMMON_SCHEMA_SQL)
            if self.SCHEMA_SQL:
                c.executescript(self.SCHEMA_SQL)

            if not already_initialized:
                log.info("Initializing new database at %s", self._path)
                c.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (self.SCHEMA_VERSION,),
                )
                self._seed(c)
            else:
                version_row = c.execute(
                    "SELECT version FROM schema_version"
                ).fetchone()
                current = version_row[0] if version_row else 0
                if current < self.SCHEMA_VERSION:
                    log.info(
                        "Migrating database from version %d to %d",
                        current, self.SCHEMA_VERSION,
                    )
                    self._migrate(c, current)
                    c.execute(
                        "UPDATE schema_version SET version = ?",
                        (self.SCHEMA_VERSION,),
                    )

    def _seed(self, c: sqlite3.Connection) -> None:
        """Override to insert seed data on first init."""
        pass

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        """Override to apply schema migrations."""
        pass

    def backup_before_migration(self) -> bool:
        """Take a backup before running a migration. Returns True on success."""
        import os
        from .backup import run_backup
        service_name = os.environ.get("MCP_SERVICE_NAME", "mcp")
        backup_dir = os.environ.get(
            f"{service_name.upper()}_BACKUP_DIR",
            os.environ.get("MCP_BACKUP_DIR", "/data/backups"),
        )
        try:
            ok = run_backup(self._path, backup_dir, service_name=service_name)
            if ok:
                log.info("Pre-migration backup completed")
            else:
                log.warning("Pre-migration backup failed — proceeding anyway")
            return ok
        except Exception as e:
            log.warning("Pre-migration backup error: %s — proceeding anyway", e)
            return False

    # -----------------------------------------------------------------------
    # Atomic API cap enforcement
    # -----------------------------------------------------------------------

    def check_and_increment_usage(
        self,
        sku: str,
        amount: int,
        monthly_cap: int,
        daily_cap: int,
    ) -> tuple[int, int]:
        """
        Atomically check and increment both monthly and daily usage counters.
        Raises CapExceededError if either cap would be exceeded.
        Returns (new_monthly_total, new_daily_total) on success.

        Monthly key: Pacific time YYYY-MM (matches Google billing cycle).
        Daily key: UTC date YYYY-MM-DD (burst limiting).
        """
        month = pacific_month()
        date = utc_date_str()
        reset_date = pacific_next_month_reset()

        with self.conn() as c:
            # Monthly
            c.execute(
                """
                INSERT INTO api_usage (month, sku, count)
                VALUES (?, ?, ?)
                ON CONFLICT (month, sku) DO UPDATE SET count = count + excluded.count
                """,
                (month, sku, amount),
            )
            new_monthly = c.execute(
                "SELECT count FROM api_usage WHERE month = ? AND sku = ?",
                (month, sku),
            ).fetchone()[0]

            if new_monthly > monthly_cap:
                c.execute(
                    "UPDATE api_usage SET count = count - ? WHERE month = ? AND sku = ?",
                    (amount, month, sku),
                )
                raise CapExceededError(
                    sku=sku, cap=monthly_cap,
                    current=new_monthly - amount,
                    reset_date=reset_date, limit_type="monthly",
                )

            # Daily
            c.execute(
                """
                INSERT INTO api_usage_daily (date, sku, count)
                VALUES (?, ?, ?)
                ON CONFLICT (date, sku) DO UPDATE SET count = count + excluded.count
                """,
                (date, sku, amount),
            )
            new_daily = c.execute(
                "SELECT count FROM api_usage_daily WHERE date = ? AND sku = ?",
                (date, sku),
            ).fetchone()[0]

            if new_daily > daily_cap:
                c.execute(
                    "UPDATE api_usage SET count = count - ? WHERE month = ? AND sku = ?",
                    (amount, month, sku),
                )
                c.execute(
                    "UPDATE api_usage_daily SET count = count - ? WHERE date = ? AND sku = ?",
                    (amount, date, sku),
                )
                raise CapExceededError(
                    sku=sku, cap=daily_cap,
                    current=new_daily - amount,
                    reset_date="tomorrow UTC", limit_type="daily",
                )

        return new_monthly, new_daily

    def get_api_usage(self, month: str, sku: str) -> int:
        with self.conn() as c:
            row = c.execute(
                "SELECT count FROM api_usage WHERE month = ? AND sku = ?",
                (month, sku),
            ).fetchone()
            return row[0] if row else 0

    def get_daily_usage(self, date: str, sku: str) -> int:
        with self.conn() as c:
            row = c.execute(
                "SELECT count FROM api_usage_daily WHERE date = ? AND sku = ?",
                (date, sku),
            ).fetchone()
            return row[0] if row else 0

    def increment_api_usage(self, month: str, sku: str, amount: int = 1) -> int:
        """Non-atomic increment. Only for maintenance paths. Do not use from API clients."""
        with self.conn() as c:
            c.execute(
                """
                INSERT INTO api_usage (month, sku, count)
                VALUES (?, ?, ?)
                ON CONFLICT (month, sku) DO UPDATE SET count = count + excluded.count
                """,
                (month, sku, amount),
            )
            row = c.execute(
                "SELECT count FROM api_usage WHERE month = ? AND sku = ?",
                (month, sku),
            ).fetchone()
            return row[0] if row else amount

    # -----------------------------------------------------------------------
    # Cap warning tracking
    # -----------------------------------------------------------------------

    def has_warned_cap(self, month: str, sku: str) -> bool:
        with self.conn() as c:
            row = c.execute(
                "SELECT 1 FROM cap_warnings_sent WHERE month = ? AND sku = ?",
                (month, sku),
            ).fetchone()
            return row is not None

    def record_cap_warning(self, month: str, sku: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO cap_warnings_sent (month, sku) VALUES (?, ?)",
                (month, sku),
            )

    # -----------------------------------------------------------------------
    # Generic result cache
    # -----------------------------------------------------------------------

    def get_cache(self, cache_key: str) -> dict | None:
        """Return cached result if present and not expired, else None."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn() as c:
            row = c.execute(
                "SELECT result_json FROM result_cache "
                "WHERE cache_key = ? AND expires_at > ?",
                (cache_key, now_iso),
            ).fetchone()
        if row:
            return json.loads(row[0])
        return None

    def set_cache(self, cache_key: str, result: dict, ttl_hours: int = 24) -> None:
        """Store a result with a TTL."""
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(hours=ttl_hours)).isoformat()
        with self.conn() as c:
            c.execute(
                """
                INSERT OR REPLACE INTO result_cache
                    (cache_key, result_json, cached_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (cache_key, json.dumps(result), now.isoformat(), expires),
            )

    def prune_expired_cache(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn() as c:
            c.execute(
                "DELETE FROM result_cache WHERE expires_at <= ?", (now_iso,)
            )

    # -----------------------------------------------------------------------
    # Auth helpers
    # -----------------------------------------------------------------------

    def record_auth_failure(self, ip: str, endpoint: str, now_iso: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT INTO auth_failures (ip, failed_at, endpoint) VALUES (?, ?, ?)",
                (ip, now_iso, endpoint),
            )

    def count_auth_failures(self, ip: str, since_iso: str) -> int:
        with self.conn() as c:
            row = c.execute(
                "SELECT COUNT(*) FROM auth_failures WHERE ip = ? AND failed_at >= ?",
                (ip, since_iso),
            ).fetchone()
            return row[0] if row else 0

    def prune_auth_failures(self, before_iso: str) -> None:
        with self.conn() as c:
            c.execute(
                "DELETE FROM auth_failures WHERE failed_at < ?", (before_iso,)
            )

    def prune_expired_tokens(self, now_iso: str) -> None:
        with self.conn() as c:
            c.execute(
                "DELETE FROM tokens WHERE expires_at < ? AND token_type = 'access'",
                (now_iso,),
            )
            c.execute(
                "DELETE FROM auth_codes WHERE expires_at < ?", (now_iso,)
            )

    # -----------------------------------------------------------------------
    # Schema migration helpers for multi-user auth columns
    # -----------------------------------------------------------------------

    def migrate_add_user_id_columns(self) -> None:
        """
        Idempotent migration: add user_id column to tokens and auth_codes if missing,
        add users table if missing.  Called at startup by services that have upgraded
        to multi-user mcp-common but whose on-disk DB was created before the column
        existed.
        """
        with self.conn() as c:
            # tokens.user_id
            token_cols = {r[1] for r in c.execute("PRAGMA table_info(tokens)").fetchall()}
            if "user_id" not in token_cols:
                c.execute("ALTER TABLE tokens ADD COLUMN user_id INTEGER")
                log.info("Added user_id column to tokens")

            # auth_codes.user_id
            code_cols = {r[1] for r in c.execute("PRAGMA table_info(auth_codes)").fetchall()}
            if "user_id" not in code_cols:
                c.execute("ALTER TABLE auth_codes ADD COLUMN user_id INTEGER")
                log.info("Added user_id column to auth_codes")

            # users table
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if "users" not in tables:
                c.executescript("""
                    CREATE TABLE IF NOT EXISTS users (
                        user_id         INTEGER PRIMARY KEY,
                        github_login    TEXT NOT NULL,
                        fetched_at      TEXT NOT NULL
                    );
                """)
                log.info("Created users table")

            # tokens index on user_id
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id)"
            )

    def backfill_user_id(self, user_id: int) -> int:
        """
        Backfill user_id = <user_id> onto all tokens and auth_codes that have
        user_id IS NULL.  Used once during migration of a single-user service.
        Returns the number of rows updated.
        """
        with self.conn() as c:
            c.execute(
                "UPDATE tokens SET user_id = ? WHERE user_id IS NULL", (user_id,)
            )
            token_count = c.execute(
                "SELECT changes()"
            ).fetchone()[0]
            c.execute(
                "UPDATE auth_codes SET user_id = ? WHERE user_id IS NULL", (user_id,)
            )
            code_count = c.execute(
                "SELECT changes()"
            ).fetchone()[0]
        log.info(
            "Backfilled user_id=%d onto %d token rows and %d auth_code rows",
            user_id, token_count, code_count,
        )
        return token_count + code_count


# ---------------------------------------------------------------------------
# Permission scope constants (schema manifest)
# ---------------------------------------------------------------------------

PRIVATE = "PRIVATE"
SHARED_OPEN = "SHARED_OPEN"
SHARED_APPEND_ONLY = "SHARED_APPEND_ONLY"


# ---------------------------------------------------------------------------
# DbRegistry — multi-user database registry
# ---------------------------------------------------------------------------

class DbRegistry:
    """
    Central registry for per-user and shared database instances.

    Usage:
        registry = DbRegistry(
            data_root="/data",
            service_name="liftbook",
            db_class=liftbook.db.Db,
        )
        db = registry.private_db(user_id=29680216)
        shared = registry.shared_db()
        auth = registry.auth_db()

    Instances are cached and reused across requests.  Thread-safe.

    Paths:
        private DB:  /data/users/<user_id>/<service>.db
        shared DB:   /data/shared/<service>.db
        auth DB:     /data/auth.db
    """

    def __init__(
        self,
        data_root: str,
        service_name: str,
        db_class: type,
        shared_db_class: type | None = None,
        auth_db_class: type | None = None,
    ) -> None:
        self._data_root = Path(data_root)
        self._service_name = service_name
        self._db_class = db_class
        self._shared_db_class = shared_db_class
        self._auth_db_class = auth_db_class
        self._lock = threading.Lock()
        self._private: dict[int, Any] = {}
        self._shared: Any = None
        self._auth: Any = None

    def private_db(self, user_id: int) -> Any:
        """
        Return (cached) database instance for a specific user's private data.
        Creates the directory and runs migrations on first access.
        """
        with self._lock:
            if user_id not in self._private:
                path = self._data_root / "users" / str(user_id) / f"{self._service_name}.db"
                path.parent.mkdir(parents=True, exist_ok=True)
                self._private[user_id] = self._db_class(str(path))
            return self._private[user_id]

    def shared_db(self) -> Any:
        """
        Return (cached) database instance for shared data.
        Only meaningful for services with SHARED_OPEN or SHARED_APPEND_ONLY tables.
        Raises RuntimeError if no shared_db_class was provided.
        """
        if self._shared_db_class is None:
            raise RuntimeError(
                f"Service {self._service_name!r} has no shared database class configured."
            )
        with self._lock:
            if self._shared is None:
                path = self._data_root / "shared" / f"{self._service_name}.db"
                path.parent.mkdir(parents=True, exist_ok=True)
                self._shared = self._shared_db_class(str(path))
            return self._shared

    def auth_db(self) -> Any:
        """
        Return (cached) database instance for auth.db.
        auth.db holds oauth_clients, tokens, auth_codes, auth_failures, users,
        and global API usage counters.
        Raises RuntimeError if no auth_db_class was provided.
        """
        if self._auth_db_class is None:
            raise RuntimeError(
                f"Service {self._service_name!r} has no auth_db_class configured."
            )
        with self._lock:
            if self._auth is None:
                path = self._data_root / "auth.db"
                self._auth = self._auth_db_class(str(path))
            return self._auth

    def all_db_paths(self) -> list[str]:
        """
        Return paths of all currently-open databases (for backup scheduler).
        Includes auth.db, shared db, and all open user dbs.
        """
        paths = []
        with self._lock:
            if self._auth is not None:
                paths.append(self._auth._path)
            if self._shared is not None:
                paths.append(self._shared._path)
            for db in self._private.values():
                paths.append(db._path)
        return paths

    def scan_user_db_paths(self) -> list[str]:
        """
        Scan /data/users/ for all existing user DB files for this service.
        Used by the backup scheduler to cover users who haven't had a request yet.
        """
        users_root = self._data_root / "users"
        if not users_root.exists():
            return []
        paths = []
        for user_dir in users_root.iterdir():
            if user_dir.is_dir():
                db_file = user_dir / f"{self._service_name}.db"
                if db_file.exists():
                    paths.append(str(db_file))
        return paths



