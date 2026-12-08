"""
db.py — SQLite schema and migrations for cookbook.

Subclasses BaseDb from mcp_common.

Multi-user layout:
  SharedDb  — /data/shared/cookbook.db  (recipes, SHARED_OPEN)
  Db        — /data/users/<user_id>/cookbook.db  (cook_log, favorites, PRIVATE)
  AuthDb    — /data/auth.db  (oauth/token tables, shared with other services)

Schema versions:
  SharedDb v1 — recipes, recipe_revisions, FTS
  Db v1       — cook_log, favorites (private overlay)
  AuthDb v1   — COMMON_SCHEMA_SQL only
"""

from __future__ import annotations

import logging
import sqlite3

from mcp_common.db import (
    BaseDb,
    slugify,
    generate_handle,
    resolve_entity,
    EntityNotFoundError,
    EntityAmbiguousError,
    COMMON_SCHEMA_SQL,
)

log = logging.getLogger(__name__)

RecipeNotFoundError = EntityNotFoundError
RecipeAmbiguousError = EntityAmbiguousError

__all__ = [
    "SharedDb",
    "Db",
    "AuthDb",
    "slugify",
    "generate_handle",
    "resolve_recipe",
    "RecipeNotFoundError",
    "RecipeAmbiguousError",
]

# ---------------------------------------------------------------------------
# SharedDb — /data/shared/cookbook.db  (recipes, SHARED_OPEN)
# ---------------------------------------------------------------------------

_SHARED_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS recipes (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    description     TEXT,
    source_url      TEXT,
    source          TEXT,
    servings        TEXT,
    prep_time_min   INTEGER,
    cook_time_min   INTEGER,
    ingredients_json TEXT NOT NULL DEFAULT '[]',
    directions_json  TEXT NOT NULL DEFAULT '[]',
    tags_json        TEXT NOT NULL DEFAULT '[]',
    archived        INTEGER NOT NULL DEFAULT 0,
    created_by      INTEGER,
    updated_by      INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- append-only snapshot on every update/archive/restore
CREATE TABLE IF NOT EXISTS recipe_revisions (
    id          TEXT PRIMARY KEY,
    recipe_id   TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    changed_by  INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    action      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recipes_archived    ON recipes(archived);
CREATE INDEX IF NOT EXISTS idx_revisions_recipe    ON recipe_revisions(recipe_id);

CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts USING fts5(
    title, ingredients_text, tags_text,
    content='recipes', content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS recipes_ai AFTER INSERT ON recipes BEGIN
    INSERT INTO recipes_fts(rowid, title, ingredients_text, tags_text)
    VALUES (new.rowid, new.title, new.ingredients_json, new.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS recipes_ad AFTER DELETE ON recipes BEGIN
    INSERT INTO recipes_fts(recipes_fts, rowid, title, ingredients_text, tags_text)
    VALUES ('delete', old.rowid, old.title, old.ingredients_json, old.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS recipes_au AFTER UPDATE ON recipes BEGIN
    INSERT INTO recipes_fts(recipes_fts, rowid, title, ingredients_text, tags_text)
    VALUES ('delete', old.rowid, old.title, old.ingredients_json, old.tags_json);
    INSERT INTO recipes_fts(rowid, title, ingredients_text, tags_text)
    VALUES (new.rowid, new.title, new.ingredients_json, new.tags_json);
END;
"""


class SharedDb(BaseDb):
    """Shared cookbook database — recipes visible to all allowed users."""

    SCHEMA_VERSION = 1
    SCHEMA_SQL = _SHARED_SCHEMA_SQL

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass  # v1 is first release


# ---------------------------------------------------------------------------
# Db — /data/users/<user_id>/cookbook.db  (private overlay)
# ---------------------------------------------------------------------------

_PRIVATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cook_log (
    id          TEXT PRIMARY KEY,
    recipe_id   TEXT NOT NULL,
    recipe_title TEXT,
    cooked_at   TEXT NOT NULL,
    rating      INTEGER,
    notes       TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS favorites (
    recipe_id   TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cook_log_recipe ON cook_log(recipe_id);
CREATE INDEX IF NOT EXISTS idx_cook_log_date   ON cook_log(cooked_at);
"""


class Db(BaseDb):
    """Per-user private overlay — cook_log and favorites."""

    SCHEMA_VERSION = 1
    SCHEMA_SQL = _PRIVATE_SCHEMA_SQL

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass  # v1 is first release


# ---------------------------------------------------------------------------
# AuthDb — /data/auth.db  (shared auth tables)
# ---------------------------------------------------------------------------


class AuthDb(BaseDb):
    """
    Auth database for cookbook.

    Holds only COMMON_SCHEMA_SQL tables (tokens, oauth_clients, auth_codes,
    auth_failures, users, api_usage, result_cache, cap_warnings_sent).
    No service-specific tables.

    Shared with other services on the same /data volume (liftbook, mealbook).
    """

    SCHEMA_VERSION = 1
    SCHEMA_SQL = ""

    def _seed(self, c: sqlite3.Connection) -> None:
        pass

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass


# ---------------------------------------------------------------------------
# resolve_recipe — works on SharedDb connections
# ---------------------------------------------------------------------------

def resolve_recipe(ref: str, conn: sqlite3.Connection) -> dict:
    """Resolve a recipe reference (handle, title substring, or UUID) to a row dict."""
    return resolve_entity(
        ref=ref,
        conn=conn,
        table="recipes",
        handle_col="handle",
        name_col="title",
        place_id_col=None,
    )
