"""
db.py — SQLite schema, WAL mode, migrations, and seed data for spotbook.

Subclasses BaseDb from mcp_common, adding spotbook-specific tables,
migrations, and helpers.

Schema versions:
  1 — initial schema (Phase 1)
  2 — adds travel_time_cache (now result_cache in BaseDb), api_usage_daily,
      cap_warnings_sent
  3 — adds handle, aliases_json, google_name, archived to spots

Note: api_usage_daily, cap_warnings_sent, tokens, oauth_clients, auth_codes,
auth_failures tables are now provided by BaseDb (mcp_common). The v2 migration
still creates them locally for existing DBs that predate mcp_common; new DBs
get them from COMMON_SCHEMA_SQL automatically.

The travel_time_cache table has been superseded by BaseDb's result_cache table.
Spotbook still writes to travel_time_cache for backward compatibility with
existing cache entries, and the google.py client references it directly.
"""

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

from mcp_common.db import (
    BaseDb,
    slugify,
    generate_handle,
    resolve_entity,
    EntityNotFoundError,
    EntityAmbiguousError,
    CapExceededError,
    pacific_month,
    pacific_date_str,
    pacific_next_month_reset,
    utc_date_str,
    COMMON_SCHEMA_SQL,
)

log = logging.getLogger(__name__)

# Re-export for callers that import from spotbook.db
__all__ = [
    "Db",
    "slugify",
    "generate_handle",
    "resolve_spot",
    "SpotNotFoundError",
    "SpotAmbiguousError",
    "pacific_month",
    "pacific_date_str",
    "pacific_next_month_reset",
    "utc_date_str",
]

# Aliases with spotbook-specific names for backward compat
SpotNotFoundError = EntityNotFoundError
SpotAmbiguousError = EntityAmbiguousError


def resolve_spot(ref: str, conn: sqlite3.Connection) -> dict:
    """
    Resolve a spot reference to a spot row dict.
    Wraps resolve_entity with spotbook-specific join to include area fields.
    """
    return resolve_entity(
        ref, conn,
        table="spots",
        extra_join="JOIN areas a ON t.area_id = a.id",
        extra_cols=", a.name AS area_name, a.timezone AS area_timezone, "
                   "a.center_lat, a.center_lng",
        id_col="id",
        place_id_col="place_id",
        handle_col="handle",
        aliases_col="aliases_json",
        name_col="name",
    )


# ---------------------------------------------------------------------------
# Spotbook-specific schema DDL
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 3

_SPOTBOOK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS areas (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    timezone    TEXT NOT NULL,
    center_lat  REAL NOT NULL,
    center_lng  REAL NOT NULL,
    radius_km   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS spots (
    id                  TEXT PRIMARY KEY,
    place_id            TEXT UNIQUE,
    area_id             TEXT NOT NULL REFERENCES areas(id),
    name                TEXT NOT NULL,
    handle              TEXT UNIQUE,
    aliases_json        TEXT NOT NULL DEFAULT '[]',
    google_name         TEXT,
    archived            INTEGER NOT NULL DEFAULT 0,
    category            TEXT NOT NULL,
    address             TEXT,
    lat                 REAL,
    lng                 REAL,
    timezone            TEXT,
    price_level         INTEGER,
    rating              REAL,
    user_rating_count   INTEGER,
    regular_hours_json  TEXT,
    current_hours_json  TEXT,
    hours_fetched_at    TEXT,
    occasions_json      TEXT DEFAULT '[]',
    tags_json           TEXT DEFAULT '[]',
    notes               TEXT,
    saved_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
    id          TEXT PRIMARY KEY,
    spot_id     TEXT NOT NULL REFERENCES spots(id),
    visited_at  TEXT NOT NULL,
    rating      INTEGER,
    notes       TEXT,
    occasion    TEXT,
    with_whom   TEXT
);

-- Travel time cache (kept for backward compat; BaseDb also has result_cache)
CREATE TABLE IF NOT EXISTS travel_time_cache (
    cache_key   TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    cached_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spots_area      ON spots(area_id);
CREATE INDEX IF NOT EXISTS idx_spots_place     ON spots(place_id);
CREATE INDEX IF NOT EXISTS idx_visits_spot     ON visits(spot_id);
CREATE INDEX IF NOT EXISTS idx_cache_expires   ON travel_time_cache(expires_at);
"""

# DDL for only Phase 2 tables (migration path for pre-mcp_common DBs)
_SCHEMA_V2_TABLES = """
CREATE TABLE IF NOT EXISTS api_usage_daily (
    date    TEXT NOT NULL,
    sku     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, sku)
);

CREATE TABLE IF NOT EXISTS travel_time_cache (
    cache_key   TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    cached_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cap_warnings_sent (
    month   TEXT NOT NULL,
    sku     TEXT NOT NULL,
    PRIMARY KEY (month, sku)
);

CREATE INDEX IF NOT EXISTS idx_cache_expires ON travel_time_cache(expires_at);
"""

# ---------------------------------------------------------------------------
# Seed data
# ---------------------------------------------------------------------------

SEED_AREAS = [
    {
        "id": "area-manassas-va",
        "name": "Manassas VA",
        "timezone": "America/New_York",
        "center_lat": 38.7509,
        "center_lng": -77.4753,
        "radius_km": 25.0,
    },
    {
        "id": "area-redmond-wa",
        "name": "Redmond WA",
        "timezone": "America/Los_Angeles",
        "center_lat": 47.6740,
        "center_lng": -122.1215,
        "radius_km": 25.0,
    },
]


# ---------------------------------------------------------------------------
# Db class
# ---------------------------------------------------------------------------

class Db(BaseDb):
    """Spotbook SQLite database. Subclasses BaseDb from mcp_common."""

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = _SPOTBOOK_SCHEMA_SQL

    def _seed(self, c: sqlite3.Connection) -> None:
        for area in SEED_AREAS:
            c.execute(
                """
                INSERT OR IGNORE INTO areas
                    (id, name, timezone, center_lat, center_lng, radius_km)
                VALUES
                    (:id, :name, :timezone, :center_lat, :center_lng, :radius_km)
                """,
                area,
            )
        log.info("Seeded %d areas", len(SEED_AREAS))

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            log.info("Applying migration v1 → v2: travel_time_cache, api_usage_daily, cap_warnings_sent")
            c.executescript(_SCHEMA_V2_TABLES)
        if from_version < 3:
            log.info("Applying migration v2 → v3: handle, aliases_json, google_name, archived on spots")
            self._migrate_v3(c)

    def _migrate_v3(self, c: sqlite3.Connection) -> None:
        """
        Migration v2 → v3: add handle, aliases_json, google_name, archived to spots.
        Idempotent: checks whether each column exists before adding it.
        Takes a pre-migration backup before making any changes.
        """
        # Set MCP_SERVICE_NAME so backup_before_migration uses the right prefix
        os.environ.setdefault("MCP_SERVICE_NAME", "spotbook")
        self.backup_before_migration()

        existing_cols = {
            row[1]
            for row in c.execute("PRAGMA table_info(spots)").fetchall()
        }

        if "handle" not in existing_cols:
            c.execute("ALTER TABLE spots ADD COLUMN handle TEXT")
        if "aliases_json" not in existing_cols:
            c.execute("ALTER TABLE spots ADD COLUMN aliases_json TEXT NOT NULL DEFAULT '[]'")
        if "google_name" not in existing_cols:
            c.execute("ALTER TABLE spots ADD COLUMN google_name TEXT")
        if "archived" not in existing_cols:
            c.execute("ALTER TABLE spots ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

        c.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_spots_handle   ON spots(handle);
            CREATE INDEX IF NOT EXISTS idx_spots_archived ON spots(archived);
        """)

        rows = c.execute("SELECT id, name, handle FROM spots").fetchall()
        existing_handles: set[str] = {r[2] for r in rows if r[2]}

        for row in rows:
            spot_id, name, existing_handle = row[0], row[1], row[2]
            if existing_handle:
                continue
            handle = generate_handle(name, existing_handles)
            existing_handles.add(handle)
            c.execute(
                "UPDATE spots SET handle = ?, google_name = ? WHERE id = ?",
                (handle, name, spot_id),
            )

        log.info("v3 migration complete — handles generated for %d spots", len(rows))

    # -----------------------------------------------------------------------
    # Travel time cache (kept for google.py compatibility)
    # -----------------------------------------------------------------------

    def get_travel_time_cache(self, cache_key: str) -> dict | None:
        """Return cached travel time result if present and not expired."""
        import json
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn() as c:
            row = c.execute(
                "SELECT result_json FROM travel_time_cache "
                "WHERE cache_key = ? AND expires_at > ?",
                (cache_key, now_iso),
            ).fetchone()
        if row:
            return json.loads(row[0])
        return None

    def set_travel_time_cache(self, cache_key: str, result: dict) -> None:
        """Store a travel time result with a 24h TTL."""
        import json
        from datetime import timedelta
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(hours=24)).isoformat()
        with self.conn() as c:
            c.execute(
                """
                INSERT OR REPLACE INTO travel_time_cache
                    (cache_key, result_json, cached_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (cache_key, json.dumps(result), now.isoformat(), expires),
            )

    def prune_expired_cache(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn() as c:
            c.execute(
                "DELETE FROM travel_time_cache WHERE expires_at <= ?", (now_iso,)
            )
