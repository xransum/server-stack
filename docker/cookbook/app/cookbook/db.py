"""
db.py — SQLite schema and migrations for cookbook.

Subclasses BaseDb from mcp_common.

Schema versions:
  1 — initial: recipes, cook_log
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
)

log = logging.getLogger(__name__)

RecipeNotFoundError = EntityNotFoundError
RecipeAmbiguousError = EntityAmbiguousError

__all__ = [
    "Db",
    "slugify",
    "generate_handle",
    "resolve_recipe",
    "RecipeNotFoundError",
    "RecipeAmbiguousError",
]

SCHEMA_VERSION = 1

_COOKBOOK_SCHEMA_SQL = """
-- Personal recipe storage.
-- ingredients_json: list of raw ingredient strings, e.g. ["1 cup flour", "2 eggs"]
-- directions_json:  list of step strings
-- tags_json:        list of tag strings, e.g. ["chicken", "quick", "dinner"]
CREATE TABLE IF NOT EXISTS recipes (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    aliases_json    TEXT NOT NULL DEFAULT '[]',  -- for resolve_entity compatibility
    description     TEXT,
    source_url      TEXT,
    source          TEXT,              -- site name / cookbook name
    servings        TEXT,              -- free text, e.g. "4" or "4-6"
    prep_time_min   INTEGER,
    cook_time_min   INTEGER,
    ingredients_json TEXT NOT NULL DEFAULT '[]',
    directions_json  TEXT NOT NULL DEFAULT '[]',
    tags_json        TEXT NOT NULL DEFAULT '[]',
    favorite        INTEGER NOT NULL DEFAULT 0,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recipes_favorite ON recipes(favorite);
CREATE INDEX IF NOT EXISTS idx_recipes_archived  ON recipes(archived);

-- Full-text search over title, ingredients, tags (populated by trigger).
CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts USING fts5(
    title,
    ingredients_text,
    tags_text,
    content='recipes',
    content_rowid='rowid'
);

-- Keep FTS in sync.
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

-- Cook log: record when a recipe was cooked, with an optional rating and notes.
CREATE TABLE IF NOT EXISTS cook_log (
    id          TEXT PRIMARY KEY,
    recipe_id   TEXT NOT NULL REFERENCES recipes(id),
    cooked_at   TEXT NOT NULL,   -- ISO date YYYY-MM-DD
    rating      INTEGER,         -- 1-5, nullable
    notes       TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cook_log_recipe ON cook_log(recipe_id);
CREATE INDEX IF NOT EXISTS idx_cook_log_date   ON cook_log(cooked_at);
"""


class Db(BaseDb):
    """Cookbook SQLite database."""

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = _COOKBOOK_SCHEMA_SQL

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        # No migrations yet — schema v1 is the first release.
        pass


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
