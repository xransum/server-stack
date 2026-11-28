"""
db.py — SQLite schema and migrations for liftbook.

Subclasses BaseDb from mcp_common.

Schema versions:
  1 — initial: exercises, sessions, session_exercises, sets,
                cardio_entries, bodyweight_entries, split_config
  2 — rename weight_kg → weight_lbs in sets and bodyweight_entries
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

# Re-export with liftbook-specific names
ExerciseNotFoundError = EntityNotFoundError
ExerciseAmbiguousError = EntityAmbiguousError

__all__ = [
    "Db",
    "slugify",
    "generate_handle",
    "resolve_exercise",
    "ExerciseNotFoundError",
    "ExerciseAmbiguousError",
]

SCHEMA_VERSION = 2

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
    ("Rear Delt Fly",           "rear-delt-fly",          "shoulders", "dumbbell"),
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
        # Default split: Push / Pull / Legs
        import json
        c.execute(
            "INSERT OR IGNORE INTO split_config (key, value) VALUES ('split', ?)",
            (json.dumps(["Push", "Pull", "Legs"]),),
        )
        log.info("Seeded %d exercises and default PPL split", len(seen_handles))

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            log.info("Applying migration v1 → v2: rename weight_kg to weight_lbs")
            # SQLite doesn't support RENAME COLUMN before 3.25 — use ADD + copy + drop workaround
            # Check if weight_lbs already exists (idempotent)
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
