"""
db.py — SQLite schema and migrations for liftbook.

Subclasses BaseDb from mcp_common.

Schema versions:
  1 — initial: exercises, sessions, session_exercises, sets,
                cardio_entries, bodyweight_entries, split_config
  2 — rename weight_kg → weight_lbs in sets and bodyweight_entries
  3 — add coaching_notes and goals tables; fix split_config and
      rear-delt-fly equipment on existing DBs
  4 — recreate bodyweight_entries without weight_kg NOT NULL constraint
      (v1 DBs had weight_kg NOT NULL which blocked all new inserts)

Multi-user:
  Db — per-user private database (exercises, sessions, bodyweight, etc.)
  AuthDb — shared auth.db (tokens, oauth_clients, users cache, etc.)
           Uses only COMMON_SCHEMA_SQL tables (no service-specific schema).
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

# Re-export with liftbook-specific names
ExerciseNotFoundError = EntityNotFoundError
ExerciseAmbiguousError = EntityAmbiguousError

__all__ = [
    "Db",
    "AuthDb",
    "slugify",
    "generate_handle",
    "resolve_exercise",
    "ExerciseNotFoundError",
    "ExerciseAmbiguousError",
]

SCHEMA_VERSION = 4

_LIFTBOOK_SCHEMA_SQL = """
-- Canonical exercise list. Agents should use handle or name, never UUID.
CREATE TABLE IF NOT EXISTS exercises (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    name            TEXT NOT NULL,
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    muscle_group    TEXT,          -- e.g. chest, back, legs, shoulders, arms, core
    equipment       TEXT,          -- e.g. barbell, dumbbell, cable, machine, bodyweight
    notes           TEXT,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

-- One row per training day.
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    date        TEXT NOT NULL,     -- YYYY-MM-DD local date
    day_label   TEXT,              -- e.g. Push, Pull, Legs, Upper, Lower
    notes       TEXT,
    created_at  TEXT NOT NULL
);

-- Exercises within a session (ordered).
CREATE TABLE IF NOT EXISTS session_exercises (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    exercise_id TEXT NOT NULL REFERENCES exercises(id),
    raw_name    TEXT,              -- original name as logged (pre-canonicalization)
    note        TEXT,              -- per-exercise note (stack maxed, form cues, etc.)
    sort_order  INTEGER NOT NULL DEFAULT 0
);

-- Individual sets within a session_exercise.
CREATE TABLE IF NOT EXISTS sets (
    id                  TEXT PRIMARY KEY,
    session_exercise_id TEXT NOT NULL REFERENCES session_exercises(id) ON DELETE CASCADE,
    reps                INTEGER,
    weight_lbs           REAL,
    skipped             INTEGER NOT NULL DEFAULT 0,
    sort_order          INTEGER NOT NULL DEFAULT 0
);

-- Optional cardio log entries per session.
CREATE TABLE IF NOT EXISTS cardio_entries (
    id               TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    activity         TEXT NOT NULL,  -- e.g. treadmill, elliptical, bike
    duration_minutes INTEGER,
    notes            TEXT
);

-- Daily bodyweight entries.
CREATE TABLE IF NOT EXISTS bodyweight_entries (
    id          TEXT PRIMARY KEY,
    date        TEXT NOT NULL UNIQUE,  -- YYYY-MM-DD
    weight_lbs   REAL NOT NULL,
    notes       TEXT,
    created_at  TEXT NOT NULL
);

-- Split rotation config: ordered list of day labels.
-- One row, stored as JSON array in value column.
CREATE TABLE IF NOT EXISTS split_config (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_date     ON sessions(date);
CREATE INDEX IF NOT EXISTS idx_se_session        ON session_exercises(session_id);
CREATE INDEX IF NOT EXISTS idx_se_exercise       ON session_exercises(exercise_id);
CREATE INDEX IF NOT EXISTS idx_sets_se           ON sets(session_exercise_id);
CREATE INDEX IF NOT EXISTS idx_cardio_session    ON cardio_entries(session_id);
CREATE INDEX IF NOT EXISTS idx_bw_date           ON bodyweight_entries(date);
CREATE INDEX IF NOT EXISTS idx_exercises_handle  ON exercises(handle);
CREATE INDEX IF NOT EXISTS idx_exercises_archived ON exercises(archived);

-- Coaching notes: Claude writes these to persist observations, preferences,
-- equipment notes, injury flags, and anything worth remembering across sessions.
CREATE TABLE IF NOT EXISTS coaching_notes (
    id          TEXT PRIMARY KEY,
    handle      TEXT UNIQUE NOT NULL,
    category    TEXT NOT NULL,  -- goal | injury | equipment | preference | observation | flag
    title       TEXT NOT NULL,
    content     TEXT NOT NULL,
    tags_json   TEXT NOT NULL DEFAULT '[]',
    active      INTEGER NOT NULL DEFAULT 1,  -- 0 = archived
    expires_at  TEXT,  -- optional ISO date for time-bound notes (e.g. injuries)
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Goals: primary (target weight) and process (habits to track).
CREATE TABLE IF NOT EXISTS goals (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    type            TEXT NOT NULL DEFAULT 'process',  -- primary | process
    title           TEXT NOT NULL,
    description     TEXT NOT NULL,
    target_value    REAL,   -- e.g. 182.5 (lbs)
    target_unit     TEXT,   -- e.g. "lbs", "sessions/week"
    target_date     TEXT,   -- optional ISO date
    status          TEXT NOT NULL DEFAULT 'active',  -- active | achieved | abandoned
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coaching_notes_category ON coaching_notes(category);
CREATE INDEX IF NOT EXISTS idx_coaching_notes_active   ON coaching_notes(active);
CREATE INDEX IF NOT EXISTS idx_goals_type              ON goals(type);
CREATE INDEX IF NOT EXISTS idx_goals_status            ON goals(status);
"""

# ---------------------------------------------------------------------------
# Default seed data — canonical exercise list seeded from common gym equipment.
# Names are intentionally generic; agents add aliases for personal naming.
# ---------------------------------------------------------------------------

_SEED_EXERCISES = [
    # Chest
    ("Barbell Bench Press",     "barbell-bench-press",    "chest",     "barbell"),
    ("Incline Barbell Press",   "incline-barbell-press",  "chest",     "barbell"),
    ("Dumbbell Bench Press",    "dumbbell-bench-press",   "chest",     "dumbbell"),
    ("Incline Dumbbell Press",  "incline-dumbbell-press", "chest",     "dumbbell"),
    ("Cable Fly",               "cable-fly",              "chest",     "cable"),
    ("Dumbbell Fly",            "dumbbell-fly",           "chest",     "dumbbell"),
    ("Chest Dip",               "chest-dip",              "chest",     "bodyweight"),
    ("Push-Up",                 "push-up",                "chest",     "bodyweight"),
    # Back
    ("Barbell Row",             "barbell-row",            "back",      "barbell"),
    ("Dumbbell Row",            "dumbbell-row",           "back",      "dumbbell"),
    ("Lat Pulldown",            "lat-pulldown",           "back",      "cable"),
    ("Seated Cable Row",        "seated-cable-row",       "back",      "cable"),
    ("Pull-Up",                 "pull-up",                "back",      "bodyweight"),
    ("Chin-Up",                 "chin-up",                "back",      "bodyweight"),
    ("Deadlift",                "deadlift",               "back",      "barbell"),
    ("Romanian Deadlift",       "romanian-deadlift",      "back",      "barbell"),
    ("Face Pull",               "face-pull",              "back",      "cable"),
    # Legs
    ("Barbell Squat",           "barbell-squat",          "legs",      "barbell"),
    ("Leg Press",               "leg-press",              "legs",      "machine"),
    ("Leg Extension",           "leg-extension",          "legs",      "machine"),
    ("Leg Curl",                "leg-curl",               "legs",      "machine"),
    ("Romanian Deadlift",       "romanian-deadlift",      "legs",      "barbell"),
    ("Walking Lunge",           "walking-lunge",          "legs",      "dumbbell"),
    ("Calf Raise",              "calf-raise",             "legs",      "machine"),
    ("Hip Thrust",              "hip-thrust",             "legs",      "barbell"),
    # Shoulders
    ("Overhead Press",          "overhead-press",         "shoulders", "barbell"),
    ("Dumbbell Shoulder Press", "dumbbell-shoulder-press","shoulders", "dumbbell"),
    ("Lateral Raise",           "lateral-raise",          "shoulders", "dumbbell"),
    ("Front Raise",             "front-raise",            "shoulders", "dumbbell"),
    ("Cable Lateral Raise",     "cable-lateral-raise",    "shoulders", "cable"),
    ("Rear Delt Fly",           "rear-delt-fly",          "shoulders", "machine"),
    # Arms
    ("Barbell Curl",            "barbell-curl",           "arms",      "barbell"),
    ("Dumbbell Curl",           "dumbbell-curl",          "arms",      "dumbbell"),
    ("Hammer Curl",             "hammer-curl",            "arms",      "dumbbell"),
    ("Cable Curl",              "cable-curl",             "arms",      "cable"),
    ("Tricep Pushdown",         "tricep-pushdown",        "arms",      "cable"),
    ("Skull Crusher",           "skull-crusher",          "arms",      "barbell"),
    ("Overhead Tricep Extension","overhead-tricep-extension","arms",   "dumbbell"),
    ("Dip",                     "dip",                    "arms",      "bodyweight"),
    # Core
    ("Plank",                   "plank",                  "core",      "bodyweight"),
    ("Crunch",                  "crunch",                 "core",      "bodyweight"),
    ("Ab Wheel Rollout",        "ab-wheel-rollout",       "core",      "bodyweight"),
    ("Cable Crunch",            "cable-crunch",           "core",      "cable"),
    ("Hanging Leg Raise",       "hanging-leg-raise",      "core",      "bodyweight"),
]


class Db(BaseDb):
    """Liftbook SQLite database."""

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = _LIFTBOOK_SCHEMA_SQL

    def _seed(self, c: sqlite3.Connection) -> None:
        import uuid
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        seen_handles: set[str] = set()
        for name, handle, muscle_group, equipment in _SEED_EXERCISES:
            # Skip duplicates (Romanian Deadlift appears twice)
            if handle in seen_handles:
                continue
            seen_handles.add(handle)
            c.execute(
                """
                INSERT OR IGNORE INTO exercises
                    (id, handle, name, aliases_json, muscle_group, equipment, notes, archived, created_at)
                VALUES (?, ?, ?, '[]', ?, ?, NULL, 0, ?)
                """,
                (str(uuid.uuid4()), handle, name, muscle_group, equipment, now),
            )

        # Determine whether this DB is for Kevin (user 29680216).
        # We check the LIFTBOOK_SEED_FILE "user" field to decide which split to seed.
        import json, os
        seed_path = os.environ.get("LIFTBOOK_SEED_FILE", "")
        is_kevin = False
        if seed_path and os.path.exists(seed_path):
            try:
                with open(seed_path, "r", encoding="utf-8") as f:
                    seed_data = json.load(f)
                seed_user = seed_data.get("user")
                if seed_user is None or seed_user == 29680216 or seed_user == "xransum":
                    is_kevin = True
            except Exception:
                pass

        if is_kevin:
            # Kevin's known 4-day split
            c.execute(
                "INSERT OR IGNORE INTO split_config (key, value) VALUES ('split', ?)",
                (json.dumps(["Back/Bi", "Chest/Tri", "Legs", "Abs/Shoulders"]),),
            )
            log.info("Seeded %d exercises and Kevin's 4-day split", len(seen_handles))
        else:
            # New user: seed exercises only, no split — user will configure via set_split
            log.info("Seeded %d exercises (no default split for new user)", len(seen_handles))

        # Seed goals and coaching notes from optional seed file (not in repo)
        self._seed_coaching(c)

    def _seed_coaching(self, c: sqlite3.Connection) -> None:
        """
        Seed goals and coaching notes from an optional JSON seed file.

        The seed file path is set via LIFTBOOK_SEED_FILE env var.
        If the file does not exist, seeding is skipped — this is intentional.
        The seed file contains personal data and must NEVER be committed to git.

        The seed file may include an optional "user" field (GitHub numeric ID or
        label such as "xransum").  If "user" is present and is not 29680216 /
        "xransum" / absent, the coaching data is NOT loaded for the current DB.
        This prevents Kevin's personal data from being seeded into a new user's DB.

        Seed file format:
        {
          "user": 29680216,                 // optional — omit or set to your ID
          "goals": [ { ... } ],
          "coaching_notes": [ { ... } ]
        }
        """
        import json, uuid, os
        from datetime import datetime, timezone

        seed_path = os.environ.get("LIFTBOOK_SEED_FILE", "")
        if not seed_path or not os.path.exists(seed_path):
            log.info("No LIFTBOOK_SEED_FILE set or file not found — skipping coaching seed")
            return

        try:
            with open(seed_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            log.warning("Could not read LIFTBOOK_SEED_FILE: %s — skipping", e)
            return

        # Check "user" field — only load for Kevin's user (29680216 / "xransum").
        # A new user's database must NEVER receive Kevin's personal data.
        seed_user = data.get("user")
        if seed_user is not None and seed_user != 29680216 and seed_user != "xransum":
            log.info(
                "LIFTBOOK_SEED_FILE user=%r is not the Kevin user — skipping coaching seed",
                seed_user,
            )
            return

        now = datetime.now(timezone.utc).isoformat()

        for g in data.get("goals", []):
            gid = str(uuid.uuid4())
            c.execute(
                """INSERT OR IGNORE INTO goals
                   (id, handle, type, title, description, target_value, target_unit,
                    target_date, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,'active',?,?)""",
                (gid, g["handle"], g.get("type", "process"), g["title"],
                 g["description"], g.get("target_value"), g.get("target_unit"),
                 g.get("target_date"), now, now),
            )

        for n in data.get("coaching_notes", []):
            nid = str(uuid.uuid4())
            c.execute(
                """INSERT OR IGNORE INTO coaching_notes
                   (id, handle, category, title, content, tags_json, active, expires_at,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,1,?,?,?)""",
                (nid, n["handle"], n["category"], n["title"], n["content"],
                 json.dumps(n.get("tags", [])), n.get("expires_at"), now, now),
            )

        g_count = len(data.get("goals", []))
        n_count = len(data.get("coaching_notes", []))
        log.info("Seeded %d goal(s) and %d coaching note(s) from seed file", g_count, n_count)

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            log.info("Applying migration v1 → v2: rename weight_kg to weight_lbs")
            sets_cols = {r[1] for r in c.execute("PRAGMA table_info(sets)").fetchall()}
            bw_cols = {r[1] for r in c.execute("PRAGMA table_info(bodyweight_entries)").fetchall()}
            if "weight_lbs" not in sets_cols and "weight_kg" in sets_cols:
                c.execute("ALTER TABLE sets ADD COLUMN weight_lbs REAL")
                c.execute("UPDATE sets SET weight_lbs = weight_kg")
                log.info("Migrated sets.weight_kg -> weight_lbs")
            if "weight_lbs" not in bw_cols and "weight_kg" in bw_cols:
                c.execute("ALTER TABLE bodyweight_entries ADD COLUMN weight_lbs REAL NOT NULL DEFAULT 0")
                c.execute("UPDATE bodyweight_entries SET weight_lbs = weight_kg")
                log.info("Migrated bodyweight_entries.weight_kg -> weight_lbs")

        if from_version < 3:
            log.info("Applying migration v2 → v3: coaching_notes, goals, split fix, equipment fix")
            self._migrate_v3(c)

        if from_version < 4:
            log.info("Applying migration v3 → v4: drop weight_kg NOT NULL from bodyweight_entries")
            self._migrate_v4(c)

    def _migrate_v3(self, c: sqlite3.Connection) -> None:
        """
        Migration v2 → v3: fix split config, fix equipment, seed goals and coaching notes.
        """
        import json
        # Fix split config to real 4-day split
        real_split = json.dumps(["Back/Bi", "Chest/Tri", "Legs", "Abs/Shoulders"])
        c.execute("INSERT OR REPLACE INTO split_config (key, value) VALUES ('split', ?)", (real_split,))
        # Fix Rear Delt Fly equipment: dumbbell → machine
        c.execute(
            "UPDATE exercises SET equipment = 'machine' "
            "WHERE handle = 'rear-delt-fly' AND equipment = 'dumbbell'"
        )
        # Seed goals and coaching notes
        self._seed_coaching(c)
        log.info("v3 migration complete")

    def _migrate_v4(self, c: sqlite3.Connection) -> None:
        """
        Migration v3 → v4: recreate bodyweight_entries without weight_kg NOT NULL.

        v1 schema had weight_kg REAL NOT NULL. The v2 migration added weight_lbs
        as a new column but could not remove the NOT NULL constraint on weight_kg
        (SQLite limitation). Every INSERT now fails because weight_kg has no default.
        Fix: recreate the table keeping only the columns we actually use.
        """
        # Check if weight_kg column still exists with NOT NULL
        cols = {r[1]: r[3] for r in c.execute("PRAGMA table_info(bodyweight_entries)").fetchall()}
        if "weight_kg" not in cols or cols["weight_kg"] == 0:
            log.info("v4: weight_kg constraint already clean, skipping recreate")
            return

        log.info("v4: recreating bodyweight_entries to drop weight_kg NOT NULL")
        c.executescript("""
            CREATE TABLE IF NOT EXISTS bodyweight_entries_v4 (
                id          TEXT PRIMARY KEY,
                date        TEXT NOT NULL UNIQUE,
                weight_lbs  REAL NOT NULL,
                notes       TEXT,
                created_at  TEXT NOT NULL
            );
            INSERT OR IGNORE INTO bodyweight_entries_v4 (id, date, weight_lbs, notes, created_at)
                SELECT id, date, COALESCE(weight_lbs, weight_kg, 0), notes, created_at
                FROM bodyweight_entries;
            DROP TABLE bodyweight_entries;
            ALTER TABLE bodyweight_entries_v4 RENAME TO bodyweight_entries;
            CREATE INDEX IF NOT EXISTS idx_bw_date ON bodyweight_entries(date);
        """)
        log.info("v4: bodyweight_entries recreated successfully")


class AuthDb(BaseDb):
    """
    Auth database for liftbook.

    Holds only the COMMON_SCHEMA_SQL tables (tokens, oauth_clients, auth_codes,
    auth_failures, users, api_usage, result_cache, cap_warnings_sent).
    No service-specific tables — SCHEMA_SQL is empty.

    This is the shared auth.db at /data/auth.db, used by McpAuthProvider.
    """

    SCHEMA_VERSION = 1
    SCHEMA_SQL = ""

    def _seed(self, c: sqlite3.Connection) -> None:
        pass  # No seed data for auth.db

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass  # No migrations for auth.db schema (COMMON_SCHEMA_SQL handles it)


def resolve_exercise(ref: str, conn: sqlite3.Connection) -> dict:
    """Resolve an exercise reference to a row dict."""
    return resolve_entity(
        ref, conn,
        table="exercises",
        place_id_col=None,
        handle_col="handle",
        aliases_col="aliases_json",
        name_col="name",
    )
