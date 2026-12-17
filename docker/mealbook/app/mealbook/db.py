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
    COMMON_SCHEMA_SQL,
)

log = logging.getLogger(__name__)

FoodNotFoundError = EntityNotFoundError
FoodAmbiguousError = EntityAmbiguousError
TemplateNotFoundError = EntityNotFoundError
TemplateAmbiguousError = EntityAmbiguousError

__all__ = [
    "Db",
    "AuthDb",
    "SharedDb",
    "slugify",
    "generate_handle",
    "resolve_food",
    "resolve_template",
    "FoodNotFoundError",
    "FoodAmbiguousError",
]

SCHEMA_VERSION = 4

_MEALBOOK_SCHEMA_SQL = """
-- Custom food database: personal staples with known macros.
-- calories and protein_g are the primary tracked fields.
-- carbs_g, fat_g, fiber_g, sugar_g, sodium_mg are nullable — fill in later when labels are available.
CREATE TABLE IF NOT EXISTS custom_foods (
    id            TEXT PRIMARY KEY,
    handle        TEXT UNIQUE NOT NULL,
    name          TEXT NOT NULL,
    aliases_json  TEXT NOT NULL DEFAULT '[]',
    food_group    TEXT,           -- Protein | Carbs | Veggies | Extras
    amount_g      REAL,           -- reference serving size in grams (nullable if ml-only)
    amount_ml     REAL,           -- reference serving size in ml (nullable if g-only)
    calories      REAL NOT NULL,
    protein_g     REAL NOT NULL,
    carbs_g       REAL,           -- nullable, fill in later
    fat_g         REAL,           -- nullable, fill in later
    fiber_g       REAL,           -- nullable
    sugar_g       REAL,           -- nullable
    sodium_mg     REAL,           -- nullable; important for water retention / weight fluctuations
    barcode       TEXT,           -- GTIN-14 normalized (14 digits, zero-padded)
    brand         TEXT,           -- brand name from label or lookup
    source        TEXT NOT NULL DEFAULT 'personal',  -- personal | label | usda | off
    external_id   TEXT,           -- USDA fdc_id or OFF barcode string
    fetched_at    TEXT,           -- ISO timestamp of last external fetch
    serving_label TEXT,           -- human label e.g. "1 cup (240 g)"
    notes         TEXT,           -- label source, assumptions, preparation notes
    opened_days   INTEGER,        -- days good after opening/cooking (shelf life guidance)
    archived      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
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
-- shared_food_id / shared_revision_id: reference to shared catalog entry (nullable).
-- snap_* columns: point-in-time macro snapshot at log time (immutable after creation).
CREATE TABLE IF NOT EXISTS meal_log (
    id                  TEXT PRIMARY KEY,
    date                TEXT NOT NULL,          -- YYYY-MM-DD
    meal_label          TEXT NOT NULL,          -- breakfast | lunch | dinner | snack | other
    food_id             TEXT,                   -- nullable — references custom_foods(id)
    amount_g            REAL,
    amount_ml           REAL,
    calories            REAL,
    protein_g           REAL,
    carbs_g             REAL,
    fat_g               REAL,
    sodium_mg           REAL,                   -- nullable; scaled from food guide if available
    source              TEXT NOT NULL DEFAULT 'tracked',  -- tracked | estimated | untracked
    notes               TEXT,                   -- required for estimated/untracked
    created_at          TEXT NOT NULL,
    shared_food_id      TEXT,                   -- FK → shared_foods(id) in shared/mealbook.db
    shared_revision_id  TEXT,                   -- FK → shared_food_revisions(id)
    snap_name           TEXT,                   -- snapshot: food name at log time
    snap_calories       REAL,                   -- snapshot: scaled calories
    snap_protein_g      REAL,                   -- snapshot: scaled protein_g
    snap_carbs_g        REAL,                   -- snapshot: scaled carbs_g
    snap_fat_g          REAL,                   -- snapshot: scaled fat_g
    snap_sodium_mg      REAL                    -- snapshot: sodium_mg (from revision)
);

CREATE INDEX IF NOT EXISTS idx_foods_handle    ON custom_foods(handle);
CREATE INDEX IF NOT EXISTS idx_foods_archived  ON custom_foods(archived);
CREATE INDEX IF NOT EXISTS idx_foods_group     ON custom_foods(food_group);
-- idx_foods_barcode is created in _migrate_v2 (after the barcode column is added)
CREATE INDEX IF NOT EXISTS idx_templates_handle ON meal_templates(handle);
CREATE INDEX IF NOT EXISTS idx_targets_date    ON daily_targets(effective_date);
CREATE INDEX IF NOT EXISTS idx_log_date        ON meal_log(date);
CREATE INDEX IF NOT EXISTS idx_log_food        ON meal_log(food_id);

-- Inventory tables (v3)
CREATE TABLE IF NOT EXISTS inventory_items (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    food_id         TEXT,
    name            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'sealed',
    grams_on_hand   REAL,
    initial_grams   REAL,
    acquired_date   TEXT,
    opened_date     TEXT,
    made_on         TEXT,
    use_by          TEXT,
    use_by_source   TEXT,
    recipe_ref      TEXT,
    notes           TEXT,
    discard_reason  TEXT,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_movements (
    id          TEXT PRIMARY KEY,
    item_id     TEXT NOT NULL,
    delta_g     REAL NOT NULL,
    reason      TEXT NOT NULL,
    meal_id     TEXT,
    prev_status TEXT,
    new_status  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inventory_status  ON inventory_items(status);
CREATE INDEX IF NOT EXISTS idx_inventory_use_by  ON inventory_items(use_by);
CREATE INDEX IF NOT EXISTS idx_inventory_food    ON inventory_items(food_id);
CREATE INDEX IF NOT EXISTS idx_movements_item    ON inventory_movements(item_id);
CREATE INDEX IF NOT EXISTS idx_movements_meal    ON inventory_movements(meal_id);
"""


class Db(BaseDb):
    """Mealbook SQLite database."""

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = _MEALBOOK_SCHEMA_SQL

    def _seed(self, c: sqlite3.Connection) -> None:
        """Seed from MEALBOOK_SEED_FILE if set.

        If the seed file has a "user" field that is NOT 29680216 / "xransum",
        the seed is skipped entirely for this user DB.
        New users start with no foods, no targets, no templates.
        """
        self._seed_from_file(c)
        log.info("Mealbook database initialized")

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            self._migrate_v2(c)
        if from_version < 3:
            self._migrate_v3(c)
        if from_version < 4:
            self._migrate_v4(c)

    def _migrate_v2(self, c: sqlite3.Connection) -> None:
        """
        v2: add barcode/brand/source/external_id/fetched_at/serving_label/sodium_mg
        to custom_foods; add sodium_mg to meal_log.
        Uses ALTER TABLE ADD COLUMN (safe for SQLite — always adds nullable columns).
        """
        log.info("Mealbook schema migration: v1 -> v2")

        foods_existing = {row[1] for row in c.execute("PRAGMA table_info(custom_foods)").fetchall()}
        log_existing   = {row[1] for row in c.execute("PRAGMA table_info(meal_log)").fetchall()}

        foods_new = [
            ("sodium_mg",     "REAL"),
            ("barcode",       "TEXT"),
            ("brand",         "TEXT"),
            ("source",        "TEXT NOT NULL DEFAULT 'personal'"),
            ("external_id",   "TEXT"),
            ("fetched_at",    "TEXT"),
            ("serving_label", "TEXT"),
        ]
        for col, typedef in foods_new:
            if col not in foods_existing:
                c.execute(f"ALTER TABLE custom_foods ADD COLUMN {col} {typedef}")
                log.info("  custom_foods: added column %s", col)

        if "sodium_mg" not in log_existing:
            c.execute("ALTER TABLE meal_log ADD COLUMN sodium_mg REAL")
            log.info("  meal_log: added column sodium_mg")

        # Ensure barcode index exists
        c.execute("CREATE INDEX IF NOT EXISTS idx_foods_barcode ON custom_foods(barcode)")
        log.info("Mealbook schema migration v2 complete")

    def _migrate_v3(self, c: sqlite3.Connection) -> None:
        """
        v3: add opened_days to custom_foods; add inventory_items,
        inventory_movements, user_settings tables.
        All changes are additive and idempotent.
        """
        log.info("Mealbook schema migration: v2 -> v3")

        cols = {r[1] for r in c.execute("PRAGMA table_info(custom_foods)").fetchall()}
        if "opened_days" not in cols:
            c.execute("ALTER TABLE custom_foods ADD COLUMN opened_days INTEGER")
            log.info("  custom_foods: added column opened_days")

        c.executescript("""
            CREATE TABLE IF NOT EXISTS inventory_items (
                id              TEXT PRIMARY KEY,
                handle          TEXT UNIQUE NOT NULL,
                food_id         TEXT,
                name            TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'sealed',
                grams_on_hand   REAL,
                initial_grams   REAL,
                acquired_date   TEXT,
                opened_date     TEXT,
                made_on         TEXT,
                use_by          TEXT,
                use_by_source   TEXT,
                recipe_ref      TEXT,
                notes           TEXT,
                discard_reason  TEXT,
                archived        INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS inventory_movements (
                id          TEXT PRIMARY KEY,
                item_id     TEXT NOT NULL,
                delta_g     REAL NOT NULL,
                reason      TEXT NOT NULL,
                meal_id     TEXT,
                prev_status TEXT,
                new_status  TEXT,
                created_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                key     TEXT PRIMARY KEY,
                value   TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_inventory_status  ON inventory_items(status);
            CREATE INDEX IF NOT EXISTS idx_inventory_use_by  ON inventory_items(use_by);
            CREATE INDEX IF NOT EXISTS idx_inventory_food    ON inventory_items(food_id);
            CREATE INDEX IF NOT EXISTS idx_movements_item    ON inventory_movements(item_id);
            CREATE INDEX IF NOT EXISTS idx_movements_meal    ON inventory_movements(meal_id);
        """)
        log.info("Mealbook schema migration v3 complete")

    def _migrate_v4(self, c: sqlite3.Connection) -> None:
        """
        v4: add shared food catalog reference + snapshot columns to meal_log.

        These columns allow meal_log entries to reference a shared food
        (BRANDED or GENERIC) and store a point-in-time macro snapshot so that
        revision updates do not alter historical logs.

        All changes are additive (ALTER TABLE ADD COLUMN) and idempotent.
        """
        log.info("Mealbook schema migration: v3 -> v4")

        log_existing = {r[1] for r in c.execute("PRAGMA table_info(meal_log)").fetchall()}

        log_new_cols = [
            ("shared_food_id",     "TEXT"),    # FK to shared_foods(id) in shared/mealbook.db
            ("shared_revision_id", "TEXT"),    # FK to shared_food_revisions(id) in shared/mealbook.db
            ("snap_name",          "TEXT"),    # snapshot: name at log time
            ("snap_calories",      "REAL"),    # snapshot: calories per amount logged
            ("snap_protein_g",     "REAL"),    # snapshot: protein_g per amount logged
            ("snap_carbs_g",       "REAL"),    # snapshot: carbs_g per amount logged
            ("snap_fat_g",         "REAL"),    # snapshot: fat_g per amount logged
            ("snap_sodium_mg",     "REAL"),    # snapshot: sodium_mg per amount logged
        ]
        for col, typedef in log_new_cols:
            if col not in log_existing:
                c.execute(f"ALTER TABLE meal_log ADD COLUMN {col} {typedef}")
                log.info("  meal_log: added column %s", col)

        c.execute("CREATE INDEX IF NOT EXISTS idx_log_shared_food ON meal_log(shared_food_id)")
        log.info("Mealbook schema migration v4 complete")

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

        # Multi-user guard: skip seed for any user other than the owner.
        # The seed contains personal data belonging to user 29680216 / xransum.
        _SEED_OWNER_ID = 29680216
        _SEED_OWNER_LOGIN = "xransum"
        seed_user = data.get("user")
        if seed_user is not None:
            try:
                seed_user_id = int(seed_user)
            except (TypeError, ValueError):
                seed_user_id = None
            if seed_user_id != _SEED_OWNER_ID and str(seed_user) != _SEED_OWNER_LOGIN:
                log.info("MEALBOOK_SEED_FILE: 'user' field is %r — skipping seed for this user DB", seed_user)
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


# ---------------------------------------------------------------------------
# Shared food catalog schema (shared/mealbook.db)
# ---------------------------------------------------------------------------

_SHARED_CATALOG_SCHEMA_SQL = """
-- Food identity: one row per unique product (BRANDED) or staple (GENERIC).
-- A food's identity is defined by its barcode (GTIN-14) when present, or by
-- brand + name + package_size for branded products without a barcode.
-- kind: BRANDED | GENERIC
-- hidden: admin-only soft-delete; hidden rows are excluded from lookups.
CREATE TABLE IF NOT EXISTS shared_foods (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,          -- BRANDED | GENERIC
    barcode         TEXT,                   -- GTIN-14 normalized (NULL for GENERIC + barcode-less)
    brand           TEXT,
    name            TEXT NOT NULL,
    package_size    TEXT,                   -- e.g. "20 oz", "1 kg"
    hidden          INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

-- Append-only revisions. Never update or delete a revision.
-- A new submission creates a new revision; the newest is current.
-- source: label | usda | off | manual
-- hidden: admin-only; hidden revisions are skipped in lookup (older one wins).
-- submitted_by: numeric GitHub user ID of the submitter (NULL for USDA/OFF imports).
CREATE TABLE IF NOT EXISTS shared_food_revisions (
    id              TEXT PRIMARY KEY,
    food_id         TEXT NOT NULL,          -- FK → shared_foods(id)
    revision_num    INTEGER NOT NULL,       -- 1-based, monotonic per food_id
    serving_g       REAL,                   -- reference serving in grams (nullable if ml-only)
    serving_ml      REAL,                   -- reference serving in ml (nullable if g-only)
    serving_label   TEXT,                   -- human label e.g. "1 cup (240 g)"
    calories_per_serving  REAL NOT NULL,
    protein_g_per_serving REAL NOT NULL,
    carbs_g_per_serving   REAL,
    fat_g_per_serving     REAL,
    fiber_g_per_serving   REAL,
    sugar_g_per_serving   REAL,
    sodium_mg_per_serving REAL,
    calories_per_100g     REAL,             -- derived or supplied; used for scaling
    protein_g_per_100g    REAL,
    carbs_g_per_100g      REAL,
    fat_g_per_100g        REAL,
    source          TEXT NOT NULL,          -- label | usda | off | manual
    source_ref      TEXT,                   -- fdc_id, OFF barcode, "nutrition label photo"
    label_text      TEXT,                   -- transcription of label text for verification
    submitted_by    INTEGER,                -- numeric GitHub ID (NULL for USDA/OFF)
    hidden          INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

-- FTS5 for text search across brand, name, package_size.
-- Kept in sync via triggers on shared_foods.
CREATE VIRTUAL TABLE IF NOT EXISTS shared_food_fts USING fts5(
    food_id UNINDEXED,
    brand,
    name,
    package_size,
    content='shared_foods',
    content_rowid='rowid'
);

-- Triggers to keep FTS in sync.
CREATE TRIGGER IF NOT EXISTS shared_foods_ai AFTER INSERT ON shared_foods BEGIN
    INSERT INTO shared_food_fts(rowid, food_id, brand, name, package_size)
    VALUES (new.rowid, new.id, new.brand, new.name, new.package_size);
END;

CREATE TRIGGER IF NOT EXISTS shared_foods_au AFTER UPDATE ON shared_foods BEGIN
    INSERT INTO shared_food_fts(shared_food_fts, rowid, food_id, brand, name, package_size)
    VALUES ('delete', old.rowid, old.id, old.brand, old.name, old.package_size);
    INSERT INTO shared_food_fts(rowid, food_id, brand, name, package_size)
    VALUES (new.rowid, new.id, new.brand, new.name, new.package_size);
END;

CREATE TRIGGER IF NOT EXISTS shared_foods_ad AFTER DELETE ON shared_foods BEGIN
    INSERT INTO shared_food_fts(shared_food_fts, rowid, food_id, brand, name, package_size)
    VALUES ('delete', old.rowid, old.id, old.brand, old.name, old.package_size);
END;

-- Synonym / alias map for staple generic foods.
-- alias_text -> canonical food_id in shared_foods.
-- Populated by _seed_food_aliases(); users cannot edit this.
CREATE TABLE IF NOT EXISTS food_aliases (
    alias_text  TEXT PRIMARY KEY,           -- normalized lower-case alias
    food_id     TEXT NOT NULL               -- FK → shared_foods(id)
);

CREATE INDEX IF NOT EXISTS idx_shared_foods_barcode  ON shared_foods(barcode);
CREATE INDEX IF NOT EXISTS idx_shared_foods_kind     ON shared_foods(kind);
CREATE INDEX IF NOT EXISTS idx_revisions_food        ON shared_food_revisions(food_id);
CREATE INDEX IF NOT EXISTS idx_revisions_created     ON shared_food_revisions(created_at);
CREATE INDEX IF NOT EXISTS idx_revisions_source      ON shared_food_revisions(source);
"""


# Staple aliases: maps normalized query strings to canonical food names.
# These are pre-loaded but NOT linked to food_id until GENERIC entries are imported.
# resolve_food_alias() in tools.py uses this to boost GENERIC results.
_STAPLE_ALIASES: list[tuple[str, str]] = [
    ("egg",         "egg, whole, raw, fresh"),
    ("eggs",        "egg, whole, raw, fresh"),
    ("large egg",   "egg, whole, raw, fresh"),
    ("large eggs",  "egg, whole, raw, fresh"),
    ("chicken breast", "chicken, broilers or fryers, breast, meat only, raw"),
    ("chicken",     "chicken, broilers or fryers, breast, meat only, raw"),
    ("rice",        "rice, white, long-grain, regular, raw, unenriched"),
    ("white rice",  "rice, white, long-grain, regular, raw, unenriched"),
    ("brown rice",  "rice, brown, long-grain, raw"),
    ("oats",        "cereals, oats, regular and quick, unenriched, dry"),
    ("oatmeal",     "cereals, oats, regular and quick, unenriched, dry"),
    ("banana",      "bananas, raw"),
    ("apple",       "apples, raw, with skin"),
    ("milk",        "milk, whole, 3.25% milkfat, with added vitamin d"),
    ("whole milk",  "milk, whole, 3.25% milkfat, with added vitamin d"),
    ("2% milk",     "milk, reduced fat, fluid, 2% milkfat, with added vitamin d"),
    ("sweet potato",    "sweet potato, raw, unprepared"),
    ("sweet potatoes",  "sweet potato, raw, unprepared"),
    ("potato",      "potatoes, flesh and skin, raw"),
    ("potatoes",    "potatoes, flesh and skin, raw"),
    ("salmon",      "fish, salmon, atlantic, wild, raw"),
    ("tuna",        "fish, tuna, light, canned in water, drained solids"),
    ("greek yogurt",    "yogurt, greek, plain, nonfat"),
    ("cottage cheese",  "cheese, cottage, lowfat, 2% milkfat"),
    ("ground beef", "beef, ground, 93% lean meat / 7% fat, raw"),
    ("beef",        "beef, ground, 93% lean meat / 7% fat, raw"),
    ("broccoli",    "broccoli, raw"),
    ("spinach",     "spinach, raw"),
    ("almonds",     "nuts, almonds"),
    ("peanut butter",   "peanut butter, smooth style, without salt"),
    ("olive oil",   "oil, olive, salad or cooking"),
    ("bread",       "bread, whole-wheat, commercially prepared"),
    ("whole wheat bread", "bread, whole-wheat, commercially prepared"),
    ("pasta",       "pasta, dry, unenriched"),
    ("cheddar",     "cheese, cheddar"),
    ("cheddar cheese",  "cheese, cheddar"),
    ("butter",      "butter, without salt"),
    ("orange juice","orange juice, raw"),
    ("black beans", "beans, black, mature seeds, raw"),
    ("lentils",     "lentils, raw"),
]


def _seed_food_aliases(c: sqlite3.Connection) -> None:
    """Pre-populate food_aliases with canonical staple names (no food_id yet).

    food_id is left as '' and is populated by the USDA importer when it loads
    the matching GENERIC food. Rows with empty food_id are ignored by find_food.
    """
    for alias, canonical_name in _STAPLE_ALIASES:
        c.execute(
            "INSERT OR IGNORE INTO food_aliases (alias_text, food_id) VALUES (?, ?)",
            (alias.lower(), ""),
        )


class AuthDb(BaseDb):
    """
    Auth database for mealbook — holds oauth/tokens/users/api_usage counters.

    Uses only COMMON_SCHEMA_SQL tables (no service-specific schema).
    This is the shared /data/auth.db used by McpAuthProvider and global
    API cap enforcement (USDA, OFF counters).
    """

    SCHEMA_VERSION = 1
    SCHEMA_SQL = ""  # Uses only COMMON_SCHEMA_SQL tables

    def _seed(self, c: sqlite3.Connection) -> None:
        pass  # No seed data for auth.db

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass  # COMMON_SCHEMA_SQL handles schema; no service migrations needed


class SharedDb(BaseDb):
    """
    Shared food catalog database — /data/shared/mealbook.db.

    Tables:
      shared_foods         — one row per food identity (BRANDED or GENERIC).
      shared_food_revisions — append-only revisions; newest revision wins.
      shared_food_fts      — FTS5 virtual table for text search.
      food_aliases         — synonym map for staple foods ("eggs" → egg entry).

    Rules (enforced by tools, not FK constraints):
      BRANDED entries: anyone allowed can submit a revision; nobody can delete.
      GENERIC entries: read-only; only the USDA importer adds revisions.
      No personal data stored here: no usage counts, no last-used, no log refs.
    """

    SCHEMA_VERSION = 2
    SCHEMA_SQL = _SHARED_CATALOG_SCHEMA_SQL

    def _seed(self, c: sqlite3.Connection) -> None:
        _seed_food_aliases(c)

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            self._migrate_v2(c)

    def _migrate_v2(self, c: sqlite3.Connection) -> None:
        """v1 had no tables. v2 adds the full food catalog schema."""
        log.info("SharedDb migration: v1 -> v2")
        c.executescript(_SHARED_CATALOG_SCHEMA_SQL)
        _seed_food_aliases(c)
        log.info("SharedDb migration v2 complete")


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
