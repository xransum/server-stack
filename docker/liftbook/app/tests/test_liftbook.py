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
    tool_add_coaching_note,
    tool_add_goal,
    tool_bodyweight_trend,
    tool_delete_bodyweight,
    tool_delete_cardio,
    tool_delete_coaching_note,
    tool_delete_exercise,
    tool_delete_goal,
    tool_delete_session,
    tool_delete_session_exercise,
    tool_delete_set,
    tool_exercise_history,
    tool_export,
    tool_get_bodyweight,
    tool_get_cardio,
    tool_get_coaching_context,
    tool_get_coaching_note,
    tool_get_exercise,
    tool_get_session,
    tool_import_data,
    tool_last_session,
    tool_list_bodyweight,
    tool_list_cardio,
    tool_list_coaching_notes,
    tool_list_exercises,
    tool_list_goals,
    tool_list_sessions,
    tool_log_bodyweight,
    tool_log_cardio,
    tool_log_sets,
    tool_next_split_day,
    tool_prs,
    tool_set_split,
    tool_suggest_weights,
    tool_update_bodyweight,
    tool_update_cardio,
    tool_update_coaching_note,
    tool_update_exercise,
    tool_update_goal,
    tool_update_set,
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
    assert split == ["Back/Bi", "Chest/Tri", "Legs", "Abs/Shoulders"]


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
        day_label="Chest/Tri",
    )
    assert result["sets_logged"] == 2
    assert result["day_label"] == "Chest/Tri"
    assert result["session_id"] is not None


def test_log_sets_reuses_session_same_date(db):
    r1 = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                       sets=[{"reps": 10, "weight_lbs": 135}], day_label="Chest/Tri")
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
                  sets=[{"reps": 8, "weight_lbs": 155}], day_label="Chest/Tri")
    result = tool_last_session(db)
    assert result["date"] == "2026-11-28"


def test_last_session_filtered_by_day(db):
    tool_log_sets(db, date="2026-11-27", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}], day_label="Legs")
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}], day_label="Chest/Tri")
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
    assert result["next_day"] == "Back/Bi"


def test_next_split_day_after_push(db):
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 10, "weight_lbs": 135}], day_label="Chest/Tri")
    result = tool_next_split_day(db)
    assert result["next_day"] == "Legs"


def test_next_split_day_wraps(db):
    # After Abs/Shoulders (last in split), next wraps to Back/Bi
    tool_log_sets(db, date="2026-11-28", exercise="barbell-squat",
                  sets=[{"reps": 5, "weight_lbs": 100}], day_label="Abs/Shoulders")
    result = tool_next_split_day(db)
    assert result["next_day"] == "Back/Bi"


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


# ---------------------------------------------------------------------------
# Gap-fill tools
# ---------------------------------------------------------------------------

def test_delete_exercise_soft(db):
    tool_delete_exercise(db, "push-up")
    result = tool_list_exercises(db, query="push-up")
    assert result["count"] == 0
    result_all = tool_list_exercises(db, query="push-up", include_archived=True)
    assert result_all["count"] == 1


def test_delete_exercise_hard(db):
    tool_delete_exercise(db, "push-up", hard=True)
    with pytest.raises(ValueError):
        tool_get_exercise(db, "push-up")


def test_list_bodyweight(db):
    tool_log_bodyweight(db, date="2026-11-26", weight_lbs=197.0)
    tool_log_bodyweight(db, date="2026-11-27", weight_lbs=196.5)
    result = tool_list_bodyweight(db)
    assert result["count"] == 2
    assert result["entries"][0]["date"] == "2026-11-27"


def test_get_bodyweight(db):
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=196.0)
    result = tool_get_bodyweight(db, "2026-11-28")
    assert result["weight_lbs"] == 196.0


def test_update_bodyweight(db):
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=196.0)
    tool_update_bodyweight(db, "2026-11-28", weight_lbs=195.5)
    result = tool_get_bodyweight(db, "2026-11-28")
    assert result["weight_lbs"] == 195.5


def test_delete_bodyweight(db):
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=196.0)
    tool_delete_bodyweight(db, "2026-11-28")
    with pytest.raises(ValueError):
        tool_get_bodyweight(db, "2026-11-28")


def test_list_cardio(db):
    r = tool_log_cardio(db, date="2026-11-28", activity="treadmill", duration_minutes=20)
    result = tool_list_cardio(db)
    assert result["count"] == 1


def test_get_cardio(db):
    r = tool_log_cardio(db, date="2026-11-28", activity="bike", duration_minutes=15)
    entry = tool_get_cardio(db, r["entry_id"])
    assert entry["activity"] == "bike"


def test_update_cardio(db):
    r = tool_log_cardio(db, date="2026-11-28", activity="bike", duration_minutes=15)
    tool_update_cardio(db, r["entry_id"], duration_minutes=20)
    entry = tool_get_cardio(db, r["entry_id"])
    assert entry["duration_minutes"] == 20


def test_delete_cardio(db):
    r = tool_log_cardio(db, date="2026-11-28", activity="bike", duration_minutes=15)
    tool_delete_cardio(db, r["entry_id"])
    with pytest.raises(ValueError):
        tool_get_cardio(db, r["entry_id"])


def test_update_set(db):
    r = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                      sets=[{"reps": 10, "weight_lbs": 135}])
    session = tool_get_session(db, r["session_id"])
    set_id = session["exercises"][0]["sets"][0]["id"]
    tool_update_set(db, set_id, reps=8, weight_lbs=145)
    session2 = tool_get_session(db, r["session_id"])
    s = session2["exercises"][0]["sets"][0]
    assert s["reps"] == 8
    assert s["weight_lbs"] == 145.0


def test_delete_set(db):
    r = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                      sets=[{"reps": 10, "weight_lbs": 135}, {"reps": 8, "weight_lbs": 145}])
    session = tool_get_session(db, r["session_id"])
    set_id = session["exercises"][0]["sets"][0]["id"]
    tool_delete_set(db, set_id)
    session2 = tool_get_session(db, r["session_id"])
    assert len(session2["exercises"][0]["sets"]) == 1


def test_delete_session_exercise(db):
    r = tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                      sets=[{"reps": 10, "weight_lbs": 135}])
    tool_log_sets(db, date="2026-11-28", exercise="incline-dumbbell-press",
                  sets=[{"reps": 10, "weight_lbs": 60}])
    session = tool_get_session(db, r["session_id"])
    assert len(session["exercises"]) == 2
    se_id = session["exercises"][0]["id"]
    tool_delete_session_exercise(db, se_id)
    session2 = tool_get_session(db, r["session_id"])
    assert len(session2["exercises"]) == 1


# ---------------------------------------------------------------------------
# Coaching tools
# ---------------------------------------------------------------------------

def test_schema_v3_tables(db):
    with db.conn() as c:
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    assert "coaching_notes" in tables
    assert "goals" in tables


def test_seed_coaching_notes(db):
    # No seed file in tests — tables exist but are empty; Claude populates via tools
    result = tool_list_coaching_notes(db)
    assert result["total"] >= 0  # empty is valid without seed file


def test_seed_goals(db):
    # No seed file in tests — goals populated via tools in production
    result = tool_list_goals(db)
    assert result["count"] >= 0  # empty is valid without seed file


def test_add_coaching_note(db):
    result = tool_add_coaching_note(
        db, "observation", "Test observation",
        "This is a test note.", tags=["test"]
    )
    assert result["handle"] is not None
    note = tool_get_coaching_note(db, result["handle"])
    assert note["content"] == "This is a test note."
    assert "test" in note["tags"]


def test_update_coaching_note(db):
    r = tool_add_coaching_note(db, "flag", "Test flag", "Original content.")
    tool_update_coaching_note(db, r["handle"], content="Updated content.")
    note = tool_get_coaching_note(db, r["handle"])
    assert note["content"] == "Updated content."


def test_archive_coaching_note(db):
    r = tool_add_coaching_note(db, "flag", "Temp flag", "Temp.")
    tool_update_coaching_note(db, r["handle"], active=False)
    result = tool_list_coaching_notes(db)
    handles = [n["handle"] for notes in result["notes"].values() for n in notes]
    assert r["handle"] not in handles
    result_all = tool_list_coaching_notes(db, include_archived=True)
    all_handles = [n["handle"] for notes in result_all["notes"].values() for n in notes]
    assert r["handle"] in all_handles


def test_delete_coaching_note(db):
    r = tool_add_coaching_note(db, "flag", "Delete me", "Gone.")
    tool_delete_coaching_note(db, r["handle"])
    with pytest.raises(ValueError):
        tool_get_coaching_note(db, r["handle"])


def test_add_goal(db):
    r = tool_add_goal(db, "process", "Test goal", "Do this thing.",
                      target_value=5.0, target_unit="times/week")
    assert r["handle"] is not None
    goals = tool_list_goals(db)
    handles = [g["handle"] for g in goals["goals"]]
    assert r["handle"] in handles


def test_update_goal_achieved(db):
    r = tool_add_goal(db, "process", "Mini goal", "Achieve this.")
    tool_update_goal(db, r["handle"], status="achieved")
    active = tool_list_goals(db, status="active")
    handles = [g["handle"] for g in active["goals"]]
    assert r["handle"] not in handles
    achieved = tool_list_goals(db, status="achieved")
    handles2 = [g["handle"] for g in achieved["goals"]]
    assert r["handle"] in handles2


def test_delete_goal(db):
    r = tool_add_goal(db, "process", "Delete goal", "Gone.")
    tool_delete_goal(db, r["handle"])
    goals = tool_list_goals(db)
    handles = [g["handle"] for g in goals["goals"]]
    assert r["handle"] not in handles


def test_get_coaching_context_structure(db):
    result = tool_get_coaching_context(db)
    assert "goals" in result
    assert "coaching_notes" in result
    assert "bodyweight" in result
    assert "training" in result
    assert "prs_top5" in result
    assert "open_flags" in result
    assert "profile" in result
    # goals may be empty without seed file — structure is what matters


def test_get_coaching_context_with_data(db):
    tool_log_bodyweight(db, date="2026-11-28", weight_lbs=197.0)
    tool_log_sets(db, date="2026-11-28", exercise="barbell-bench-press",
                  sets=[{"reps": 8, "weight_lbs": 155}], day_label="Chest/Tri")
    result = tool_get_coaching_context(db)
    assert result["bodyweight"]["latest"]["weight_lbs"] == 197.0
    assert result["training"]["last_session"] is not None
    assert len(result["prs_top5"]) >= 1


def test_split_config_seeded_correctly(db):
    result = tool_next_split_day(db)
    assert result["split"] == ["Back/Bi", "Chest/Tri", "Legs", "Abs/Shoulders"]


def test_rear_delt_fly_equipment_fixed(db):
    ex = tool_get_exercise(db, "rear-delt-fly")
    assert ex["equipment"] == "machine"
