"""
db.py — SQLite schema and migrations for mealbook.

Subclasses BaseDb from mcp_common.

Schema versions:
  1 — initial: custom_foods, meal_templates, daily_targets, meal_log

Seed data pattern (same as liftbook):
  Personal food guide, meal templates, and targets are loaded from
  MEALBOOK_SEED_FILE (/data/mealbook-seed.json inside the container).
  That file is gitignored and lives on the container volume only.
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

FoodNotFoundError = EntityNotFoundError
FoodAmbiguousError = EntityAmbiguousError
TemplateNotFoundError = EntityNotFoundError
TemplateAmbiguousError = EntityAmbiguousError

__all__ = [
    "Db",
    "slugify",
    "generate_handle",
    "resolve_food",
    "resolve_template",
    "FoodNotFoundError",
    "FoodAmbiguousError",
]

SCHEMA_VERSION = 1

_MEALBOOK_SCHEMA_SQL = """
-- Custom food database: personal staples with known macros.
-- calories and protein_g are the primary tracked fields.
-- carbs_g, fat_g, fiber_g, sugar_g are nullable — fill in later when labels are available.
CREATE TABLE IF NOT EXISTS custom_foods (
    id          TEXT PRIMARY KEY,
    handle      TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    food_group  TEXT,           -- Protein | Carbs | Veggies | Extras
    amount_g    REAL,           -- reference serving size in grams (nullable if ml-only)
    amount_ml   REAL,           -- reference serving size in ml (nullable if g-only)
    calories    REAL NOT NULL,
    protein_g   REAL NOT NULL,
    carbs_g     REAL,           -- nullable, fill in later
    fat_g       REAL,           -- nullable, fill in later
    fiber_g     REAL,           -- nullable
    sugar_g     REAL,           -- nullable
    notes       TEXT,           -- label source, assumptions, preparation notes
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- Saved meal templates: named combinations of foods for quick reference.
-- Templates are reference-only — logging always records individual food items.
CREATE TABLE IF NOT EXISTS meal_templates (
    id          TEXT PRIMARY KEY,
    handle      TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    description TEXT,
    items_json  TEXT NOT NULL DEFAULT '[]',  -- [{food_handle, grams}]
    calories_est REAL,
    protein_g_est REAL,
    notes       TEXT,
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- Daily macro targets — can change over time, keyed by effective_date.
CREATE TABLE IF NOT EXISTS daily_targets (
    id              TEXT PRIMARY KEY,
    effective_date  TEXT NOT NULL UNIQUE,  -- YYYY-MM-DD
    calories_low    REAL NOT NULL,
    calories_high   REAL NOT NULL,
    protein_g       REAL NOT NULL,
    carbs_g         REAL,   -- nullable
    fat_g           REAL,   -- nullable
    notes           TEXT,
    created_at      TEXT NOT NULL
);

-- Meal log: one row per food item logged.
-- food_id is nullable for untracked/estimated entries.
-- source: tracked | estimated | untracked
CREATE TABLE IF NOT EXISTS meal_log (
    id          TEXT PRIMARY KEY,
    date        TEXT NOT NULL,          -- YYYY-MM-DD
    meal_label  TEXT NOT NULL,          -- breakfast | lunch | dinner | snack | other
    food_id     TEXT,                   -- nullable — references custom_foods(id)
    amount_g    REAL,
    amount_ml   REAL,
    calories    REAL,
    protein_g   REAL,
    carbs_g     REAL,
    fat_g       REAL,
    source      TEXT NOT NULL DEFAULT 'tracked',  -- tracked | estimated | untracked
    notes       TEXT,                   -- required for estimated/untracked
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_foods_handle    ON custom_foods(handle);
CREATE INDEX IF NOT EXISTS idx_foods_archived  ON custom_foods(archived);
CREATE INDEX IF NOT EXISTS idx_foods_group     ON custom_foods(food_group);
CREATE INDEX IF NOT EXISTS idx_templates_handle ON meal_templates(handle);
CREATE INDEX IF NOT EXISTS idx_targets_date    ON daily_targets(effective_date);
CREATE INDEX IF NOT EXISTS idx_log_date        ON meal_log(date);
CREATE INDEX IF NOT EXISTS idx_log_food        ON meal_log(food_id);
"""


class Db(BaseDb):
    """Mealbook SQLite database."""

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = _MEALBOOK_SCHEMA_SQL

    def _seed(self, c: sqlite3.Connection) -> None:
        """Seed from MEALBOOK_SEED_FILE if set."""
        self._seed_from_file(c)
        log.info("Mealbook database initialized")

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass  # no migrations yet

    def _seed_from_file(self, c: sqlite3.Connection) -> None:
        """
        Load seed data from MEALBOOK_SEED_FILE.

        The seed file contains personal food guide, meal templates, and targets.
        It must NEVER be committed to git. Lives at /data/mealbook-seed.json
        inside the container volume.

        Seed file format:
        {
          "daily_targets": {
            "calories_low": 1700, "calories_high": 1800, "protein_g": 150
          },
          "foods": [
            {
              "handle": "chicken-breast-raw",
              "name": "Chicken breast",
              "food_group": "Protein",
              "amount_g": 200,
              "calories": 240,
              "protein_g": 46,
              "notes": "raw"
            }
          ],
          "meal_templates": [
            {
              "handle": "dinner-plate",
              "name": "Dinner plate",
              "items": [
                {"food_handle": "chicken-breast-raw", "grams": 200},
                {"food_handle": "sweet-potato-raw", "grams": 260}
              ],
              "calories_est": 531,
              "protein_g_est": 56
            }
          ],
          "meal_log": [
            {
              "date": "2026-11-24",
              "meal_label": "breakfast",
              "food_handle": "whole-eggs-large",
              "amount_g": 150,
              "calories": 215,
              "protein_g": 19,
              "source": "tracked",
              "notes": "3 eggs, estimated 150g"
            }
          ]
        }
        """
        import json, uuid, os
        from datetime import datetime, timezone

        seed_path = os.environ.get("MEALBOOK_SEED_FILE", "")
        if not seed_path or not os.path.exists(seed_path):
            log.info("No MEALBOOK_SEED_FILE set or file not found — starting with empty food guide")
            return

        try:
            with open(seed_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            log.warning("Could not read MEALBOOK_SEED_FILE: %s — skipping", e)
            return

        now = datetime.now(timezone.utc).isoformat()

        # Seed daily targets
        t = data.get("daily_targets", {})
        if t:
            tid = str(uuid.uuid4())
            c.execute(
                """INSERT OR IGNORE INTO daily_targets
                   (id, effective_date, calories_low, calories_high, protein_g,
                    carbs_g, fat_g, notes, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (tid, "2026-01-01", t.get("calories_low", 1700),
                 t.get("calories_high", 1800), t.get("protein_g", 150),
                 t.get("carbs_g"), t.get("fat_g"),
                 t.get("notes", "Initial targets from seed file"), now),
            )

        # Seed foods — build handle → id map for template references
        food_handle_to_id: dict[str, str] = {}
        for food in data.get("foods", []):
            fid = str(uuid.uuid4())
            handle = food.get("handle") or generate_handle(
                food["name"], {r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()}
            )
            c.execute(
                """INSERT OR IGNORE INTO custom_foods
                   (id, handle, name, aliases_json, food_group, amount_g, amount_ml,
                    calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g,
                    notes, archived, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                (fid, handle, food["name"],
                 json.dumps(food.get("aliases", [])),
                 food.get("food_group"), food.get("amount_g"), food.get("amount_ml"),
                 food["calories"], food["protein_g"],
                 food.get("carbs_g"), food.get("fat_g"),
                 food.get("fiber_g"), food.get("sugar_g"),
                 food.get("notes"), now),
            )
            food_handle_to_id[handle] = fid

        # Seed meal templates
        for tmpl in data.get("meal_templates", []):
            tid = str(uuid.uuid4())
            handle = tmpl.get("handle") or generate_handle(
                tmpl["name"], {r[0] for r in c.execute("SELECT handle FROM meal_templates").fetchall()}
            )
            c.execute(
                """INSERT OR IGNORE INTO meal_templates
                   (id, handle, name, description, items_json, calories_est,
                    protein_g_est, notes, archived, created_at)
                   VALUES (?,?,?,?,?,?,?,?,0,?)""",
                (tid, handle, tmpl["name"],
                 tmpl.get("description"),
                 json.dumps(tmpl.get("items", [])),
                 tmpl.get("calories_est"), tmpl.get("protein_g_est"),
                 tmpl.get("notes"), now),
            )

        # Seed meal log
        for entry in data.get("meal_log", []):
            eid = str(uuid.uuid4())
            food_id = food_handle_to_id.get(entry.get("food_handle", ""))
            c.execute(
                """INSERT OR IGNORE INTO meal_log
                   (id, date, meal_label, food_id, amount_g, amount_ml,
                    calories, protein_g, carbs_g, fat_g,
                    source, notes, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (eid, entry["date"], entry["meal_label"],
                 food_id,
                 entry.get("amount_g"), entry.get("amount_ml"),
                 entry.get("calories"), entry.get("protein_g"),
                 entry.get("carbs_g"), entry.get("fat_g"),
                 entry.get("source", "tracked"),
                 entry.get("notes"), now),
            )

        f_count = len(data.get("foods", []))
        t_count = len(data.get("meal_templates", []))
        l_count = len(data.get("meal_log", []))
        log.info("Seeded %d food(s), %d template(s), %d log entry/entries from seed file",
                 f_count, t_count, l_count)


def resolve_food(ref: str, conn: sqlite3.Connection) -> dict:
    """Resolve a food reference to a row dict."""
    return resolve_entity(
        ref, conn,
        table="custom_foods",
        place_id_col=None,
        handle_col="handle",
        aliases_col="aliases_json",
        name_col="name",
    )


def resolve_template(ref: str, conn: sqlite3.Connection) -> dict:
    """Resolve a meal template reference to a row dict."""
    return resolve_entity(
        ref, conn,
        table="meal_templates",
        place_id_col=None,
        handle_col="handle",
        aliases_col="name",
        name_col="name",
    )
