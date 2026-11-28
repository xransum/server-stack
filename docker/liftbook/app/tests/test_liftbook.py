"""
test_liftbook.py — Tests for liftbook tools and schema.
No network calls. All tests use a real SQLite in-memory/tmp DB.
"""

import json
import pytest
from datetime import date, timedelta

from liftbook.db import Db, resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
from liftbook.tools import (
    tool_add_exercise,
    tool_bodyweight_trend,
    tool_delete_session,
    tool_exercise_history,
    tool_export,
    tool_get_exercise,
    tool_get_session,
    tool_import_data,
    tool_last_session,
    tool_list_exercises,
    tool_list_sessions,
    tool_log_bodyweight,
    tool_log_cardio,
    tool_log_sets,
    tool_next_split_day,
    tool_prs,
    tool_set_split,
    tool_suggest_weights,
    tool_update_exercise,
    tool_weekly_volume_by_muscle,
)


@pytest.fixture
def db(tmp_path):
    return Db(str(tmp_path / "liftbook.db"))


# ---------------------------------------------------------------------------
# Schema and seed
# ---------------------------------------------------------------------------

def test_db_creates_tables(db):
    with db.conn() as c:
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    assert "exercises" in tables
    assert "sessions" in tables
    assert "sets" in tables
    assert "bodyweight_entries" in tables
    assert "split_config" in tables


def test_seed_exercises_populated(db):
    with db.conn() as c:
        count = c.execute("SELECT COUNT(*) FROM exercises").fetchone()[0]
    assert count > 10


def test_seed_default_split(db):
    with db.conn() as c:
        row = c.execute("SELECT value FROM split_config WHERE key='split'").fetchone()
    split = json.loads(row["value"])
    assert split == ["Push", "Pull", "Legs"]


# ---------------------------------------------------------------------------
# Exercise resolver
# ---------------------------------------------------------------------------

def test_resolve_by_handle(db):
    with db.conn() as c:
        ex = resolve_exercise("barbell-bench-press", c)
    assert ex["handle"] == "barbell-bench-press"


def test_resolve_by_name(db):
    with db.conn() as c:
        ex = resolve_exercise("Barbell Bench Press", c)
    assert ex["handle"] == "barbell-bench-press"


def test_resolve_not_found(db):
    with db.conn() as c:
        with pytest.raises(ExerciseNotFoundError):
            resolve_exercise("zzz-nonexistent", c)


def test_resolve_ambiguous(db):
    # 'bench' matches multiple exercises
    with db.conn() as c:
        with pytest.raises((ExerciseAmbiguousError, ExerciseNotFoundError)):
            resolve_exercise("bench", c)


# ---------------------------------------------------------------------------
# Exercise CRUD
# ---------------------------------------------------------------------------

def test_list_exercises_default(db):
    result = tool_list_exercises(db)
    assert result["count"] > 0
    assert all("handle" in e for e in result["exercises"])


def test_list_exercises_query(db):
    result = tool_list_exercises(db, query="bench")
    assert result["count"] > 0
    assert all("bench" in e["name"].lower() or "bench" in e["handle"] for e in result["exercises"])


def test_list_exercises_muscle_group(db):
    result = tool_list_exercises(db, muscle_group="chest")
    assert all(e["muscle_group"] == "chest" for e in result["exercises"])


def test_get_exercise(db):
    result = tool_get_exercise(db, "barbell-bench-press")
    assert result["handle"] == "barbell-bench-press"
    assert result["muscle_group"] == "chest"


def test_add_exercise(db):
    result = tool_add_exercise(db, "Hack Squat", muscle_group="legs", equipment="machine")
    assert result["handle"] == "hack-squat"
    # Verify it appears in list
    listing = tool_list_exercises(db, query="hack")
    assert listing["count"] == 1


def test_update_exercise_rename_keeps_alias(db):
    result = tool_update_exercise(db, "barbell-bench-press", handle="bb-bench")
    assert result["handle"] == "bb-bench"
    # Old handle should be in aliases
    with db.conn() as c:
        row = c.execute("SELECT aliases_json FROM exercises WHERE handle = 'bb-bench'").fetchone()
    aliases = json.loads(row["aliases_json"])
    assert "barbell-bench-press" in aliases


def test_update_exercise_add_alias(db):
    tool_update_exercise(db, "barbell-bench-press", aliases=["Flat Bench", "Bench"])
    result = tool_get_exercise(db, "barbell-bench-press")
    assert "Flat Bench" in result["aliases"]


def test_update_exercise_archive(db):
    tool_update_exercise(db, "push-up", archived=True)
    listing = tool_list_exercises(db, query="push-up")
    assert listing["count"] == 0
    listing_all = tool_list_exercises(db, query="push-up", include_archived=True)
    assert listing_all["count"] == 1


# ---------------------------------------------------------------------------
# log_sets and session creation
# ---------------------------------------------------------------------------

def test_log_sets_creates_session(db):
    result = tool_log_sets(
        db,
        date="2026-11-28",
        exercise="barbell-bench-press",
        sets=[{"reps": 10, "weight_lbs": 135}, {"reps": 8, "weight_lbs": 145}],
        day_label="Push",
    )
    assert result["sets_logged"] == 2
    assert result["day_label"] == "Push"
    assert result["session_id"] is not None


def test_log_sets_reuses_session_same_date(db):
    r1 = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                       sets=[{"reps": 10, "weight_lbs": 135}], day_label="Push")
    r2 = tool_log_sets(db, date="2026-11-28", exercise="incline-dumbbell-press",
                       sets=[{"reps": 10, "weight_lbs": 30}])
    assert r1["session_id"] == r2["session_id"]


def test_log_sets_idempotent_via_session_id(db):
    sid = "test-session-uuid-1234"
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}], session_id=sid)
    # Second call with same session_id adds another exercise entry — not a duplicate session
    tool_log_sets(db, date="2026-11-28", exercise="incline-dumbbell-press",
                  sets=[{"reps": 10, "weight_lbs": 30}], session_id=sid)
    with db.conn() as c:
        sess_count = c.execute(
            "SELECT COUNT(*) FROM sessions WHERE id = ?", (sid,)
        ).fetchone()[0]
    assert sess_count == 1


def test_log_sets_with_note(db):
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}],
                  exercise_note="Stack maxed, need to load plates next time")
    result = tool_get_session(db, tool_last_session(db)["id"])
    assert result["exercises"][0]["note"] is not None


def test_log_sets_resolve_by_name(db):
    result = tool_log_sets(db, date="2026-11-28", exercise="Barbell Bench Press",
                           sets=[{"reps": 10, "weight_lbs": 135}])
    assert result["exercise_handle"] == "barbell-bench-press"


# ---------------------------------------------------------------------------
# Session tools
# ---------------------------------------------------------------------------

def test_last_session(db):
    tool_log_sets(db, date="2026-11-27", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}], day_label="Legs")
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}], day_label="Push")
    result = tool_last_session(db)
    assert result["date"] == "2026-11-28"


def test_last_session_filtered_by_day(db):
    tool_log_sets(db, date="2026-11-27", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}], day_label="Legs")
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}], day_label="Push")
    result = tool_last_session(db, day_label="Legs")
    assert result["date"] == "2026-11-27"


def test_list_sessions(db):
    tool_log_sets(db, date="2026-11-27", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}])
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}])
    result = tool_list_sessions(db)
    assert result["count"] == 2
    assert result["sessions"][0]["date"] == "2026-11-28"  # newest first


def test_get_session_full_detail(db):
    r = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                      sets=[{"reps": 10, "weight_lbs": 135}, {"reps": 8, "weight_lbs": 145}])
    detail = tool_get_session(db, r["session_id"])
    assert len(detail["exercises"]) == 1
    assert len(detail["exercises"][0]["sets"]) == 2


def test_delete_session(db):
    r = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                      sets=[{"reps": 10, "weight_lbs": 135}])
    tool_delete_session(db, r["session_id"])
    with db.conn() as c:
        sess = c.execute("SELECT id FROM sessions WHERE id = ?", (r["session_id"],)).fetchone()
    assert sess is None


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------

def test_next_split_day_no_sessions(db):
    result = tool_next_split_day(db)
    assert result["next_day"] == "Push"


def test_next_split_day_after_push(db):
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}], day_label="Push")
    result = tool_next_split_day(db)
    assert result["next_day"] == "Pull"


def test_next_split_day_wraps(db):
    tool_log_sets(db, date="2026-11-28", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}], day_label="Legs")
    result = tool_next_split_day(db)
    assert result["next_day"] == "Push"


def test_set_split(db):
    result = tool_set_split(db, ["Upper", "Lower"])
    assert result["split"] == ["Upper", "Lower"]
    result2 = tool_next_split_day(db)
    assert result2["split"] == ["Upper", "Lower"]


# ---------------------------------------------------------------------------
# History and PRs
# ---------------------------------------------------------------------------

def test_exercise_history(db):
    tool_log_sets(db, date="2026-11-26", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}])
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 145}])
    result = tool_exercise_history(db, "barbell-bench-press")
    assert result["count"] == 2
    assert result["history"][0]["date"] == "2026-11-28"  # newest first


def test_prs(db):
    tool_log_sets(db, date="2026-11-26", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}])
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 5, "weight_lbs": 175}])
    result = tool_prs(db, exercise="barbell-bench-press")
    assert result["prs"][0]["best_weight_lbs"] == 175.0


# ---------------------------------------------------------------------------
# Bodyweight
# ---------------------------------------------------------------------------

def test_log_bodyweight(db):
    result = tool_log_bodyweight(db, date="2026-11-28", weight_lbs=185.5)
    assert result["weight_lbs"] == 185.5
    assert not result["updated"]


def test_log_bodyweight_idempotent(db):
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=185.5)
    result = tool_log_bodyweight(db, date="2026-11-28", weight_lbs=185.2)
    assert result["updated"]
    assert result["weight_lbs"] == 185.2


def test_bodyweight_trend(db):
    base = date(2026, 11, 1)
    for i in range(14):
        d = (base + timedelta(days=i)).isoformat()
        tool_log_bodyweight(db, date=d, weight_lbs=1186.0 - i * 0.2)
    result = tool_bodyweight_trend(db, days=30)
    assert result["days_tracked"] == 14
    assert result["total_delta_lbs"] < 0  # losing weight


# ---------------------------------------------------------------------------
# suggest_weights
# ---------------------------------------------------------------------------

def test_suggest_weights_no_history(db):
    result = tool_suggest_weights(db, "barbell-bench-press")
    assert result["suggestion"] is None or result["suggested_weight_lbs"] is None


def test_suggest_weights_holds_last(db):
    tool_log_sets(db, date="2026-11-26", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}])
    result = tool_suggest_weights(db, "barbell-bench-press")
    assert result["suggested_weight_lbs"] == 155.0


def test_suggest_weights_drop_alert(db):
    tool_log_sets(db, date="2026-11-24", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 175}])
    tool_log_sets(db, date="2026-11-26", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 165}])
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}])
    result = tool_suggest_weights(db, "barbell-bench-press")
    assert result["alert"] is not None


# ---------------------------------------------------------------------------
# Weekly volume
# ---------------------------------------------------------------------------

def test_weekly_volume_by_muscle(db):
    today = date.today().isoformat()
    tool_log_sets(db, date=today, exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}] * 4)
    result = tool_weekly_volume_by_muscle(db, weeks=1)
    assert result["weeks"][0]["volume"].get("chest", 0) == 4


# ---------------------------------------------------------------------------
# Cardio
# ---------------------------------------------------------------------------

def test_log_cardio(db):
    result = tool_log_cardio(db, date="2026-11-28", activity="treadmill",
                             duration_minutes=30)
    assert result["duration_minutes"] == 30
    detail = tool_get_session(db, result["session_id"])
    assert len(detail["cardio"]) == 1


# ---------------------------------------------------------------------------
# Export / import
# ---------------------------------------------------------------------------

def test_export_import_roundtrip(db, tmp_path):
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}])
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=185.0)

    exported = tool_export(db)
    assert exported["sessions"]
    assert exported["bodyweight_entries"]

    # Import into a fresh DB
    db2 = Db(str(tmp_path / "liftbook2.db"))
    result = tool_import_data(db2, exported)
    assert result["imported"]["sessions"] > 0

    sessions2 = tool_list_sessions(db2)
    assert sessions2["count"] >= 1
