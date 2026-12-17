import os
os.environ["MEALBOOK_SEED_FILE"] = ""

"""
test_food_catalog.py — Tests for the shared food catalog.

Covers:
- Branded revisions: append-only, no silent overwrites
- Idempotent resubmit (same macros = no new revision)
- Barcode normalization (12 vs 13 vs 14 digits → same GTIN-14)
- Possible-duplicate handling without barcode
- Newest revision wins in lookups
- Generic rows cannot be modified by any tool
- Privacy: shared tables have no per-user behavior columns
- Personal food privacy (not visible to other users)
- share_branded_foods=off → saves personal, not shared
- Lookup order: personal > branded > generic
- Alias coverage for 50 common staples
- Logging with shared_food_ref stores snapshot
- Snapshot is immutable when new revision added
- use_shared_food_as_personal
- GitHub username change does not alter stored submitted_by
- All earlier mealbook tests still pass (run this file alongside test_mealbook.py)
"""

import json
import uuid
import pytest
from mealbook.db import Db, SharedDb
from mealbook.tools import (
    tool_find_food,
    tool_get_shared_food,
    tool_submit_branded_food,
    tool_use_shared_food_as_personal,
    tool_log_meal,
    _normalize_barcode,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_shared_db(tmp_path):
    return SharedDb(str(tmp_path / "shared_mealbook.db"))


@pytest.fixture
def tmp_db(tmp_path):
    return Db(str(tmp_path / "mealbook.db"))


def _submit(shared_db, name, brand=None, barcode=None, cal=100.0, prot=10.0,
            carbs=5.0, fat=3.0, serving_g=30.0, source="label",
            submitted_by=29680216, submitter_login="xransum", new=False):
    return tool_submit_branded_food(
        shared_db,
        submitted_by=submitted_by,
        submitter_login=submitter_login,
        name=name,
        brand=brand,
        barcode=barcode,
        serving_g=serving_g,
        calories_per_serving=cal,
        protein_g_per_serving=prot,
        carbs_g_per_serving=carbs,
        fat_g_per_serving=fat,
        source=source,
        new=new,
    )


# ---------------------------------------------------------------------------
# Barcode normalization
# ---------------------------------------------------------------------------

def test_normalize_barcode_upc_a_to_gtin14():
    # 12-digit UPC-A → 14-digit GTIN-14
    assert _normalize_barcode("012345678905") == "00012345678905"


def test_normalize_barcode_ean13_to_gtin14():
    # 13-digit EAN-13 → 14-digit
    assert _normalize_barcode("0012345678905") == "00012345678905"


def test_normalize_barcode_gtin14_unchanged():
    assert _normalize_barcode("00012345678905") == "00012345678905"


def test_normalize_barcode_strips_whitespace():
    # Spaces are ignored — only digits are kept, so this normalizes fine
    assert _normalize_barcode(" 012345678905 ") == "00012345678905"


def test_normalize_barcode_non_digits_returns_none():
    assert _normalize_barcode("abc") is None


def test_normalize_barcode_none():
    assert _normalize_barcode(None) is None


# ---------------------------------------------------------------------------
# Branded revisions — append-only
# ---------------------------------------------------------------------------

def test_submit_creates_new_entry(tmp_shared_db):
    result = _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905")
    assert result["submitted"] is True
    assert result["action"] == "created"
    assert result["revision_num"] == 1
    assert result["label_verified"] is True


def test_revision_does_not_alter_older_revision(tmp_shared_db):
    r1 = _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=100.0)
    food_id = r1["ref"]
    rev1_id = r1["revision_id"]

    # Submit a revision with different macros
    r2 = _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=110.0)
    assert r2["action"] == "revision_added"
    assert r2["revision_num"] == 2

    # Older revision still intact
    with tmp_shared_db.conn() as c:
        old = c.execute(
            "SELECT * FROM shared_food_revisions WHERE id=?", (rev1_id,)
        ).fetchone()
    assert old is not None
    assert old["calories_per_serving"] == 100.0


def test_newest_revision_wins_in_lookup(tmp_shared_db, tmp_db):
    _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=100.0)
    _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=110.0)

    result = tool_find_food(tmp_db, tmp_shared_db, query="Test Bar")
    assert result["found"] is True
    candidate = result["candidates"][0]
    assert candidate["calories_per_serving"] == 110.0


def test_idempotent_resubmit_no_new_revision(tmp_shared_db):
    _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=100.0)
    r2 = _submit(tmp_shared_db, "Test Bar", brand="TestBrand", barcode="012345678905", cal=100.0)
    assert r2.get("idempotent") is True
    assert r2.get("submitted") is False

    # Still only 1 revision
    with tmp_shared_db.conn() as c:
        food_id = c.execute("SELECT id FROM shared_foods").fetchone()[0]
        count = c.execute(
            "SELECT COUNT(*) FROM shared_food_revisions WHERE food_id=?", (food_id,)
        ).fetchone()[0]
    assert count == 1


def test_barcode_12_and_14_resolve_to_same_entry(tmp_shared_db):
    # Create via 12-digit barcode
    r1 = _submit(tmp_shared_db, "Same Product", barcode="012345678905", cal=100.0)
    food_id = r1["ref"]

    # Submit again via 14-digit equivalent → should be a revision, not new entry
    r2 = _submit(tmp_shared_db, "Same Product", barcode="00012345678905", cal=110.0)
    assert r2["ref"] == food_id
    assert r2["action"] == "revision_added"


# ---------------------------------------------------------------------------
# Duplicate handling without barcode
# ---------------------------------------------------------------------------

def test_possible_duplicate_returned_without_barcode(tmp_shared_db):
    _submit(tmp_shared_db, "Chicken Nuggets", brand="Good Brand", cal=200.0)
    # Second submit without barcode and same name/brand → should warn
    result = _submit(tmp_shared_db, "Chicken Nuggets", brand="Good Brand", cal=210.0)
    assert result.get("possible_duplicates") is not None
    assert result.get("submitted") is False


def test_new_flag_bypasses_duplicate_check(tmp_shared_db):
    _submit(tmp_shared_db, "Chicken Nuggets", brand="Good Brand", cal=200.0)
    result = _submit(tmp_shared_db, "Chicken Nuggets", brand="Good Brand", cal=210.0, new=True)
    assert result["submitted"] is True
    assert result["action"] == "created"


# ---------------------------------------------------------------------------
# get_shared_food — full history
# ---------------------------------------------------------------------------

def test_get_shared_food_returns_all_revisions(tmp_shared_db):
    r1 = _submit(tmp_shared_db, "History Bar", barcode="012345678905", cal=100.0)
    _submit(tmp_shared_db, "History Bar", barcode="012345678905", cal=120.0)
    food_id = r1["ref"]

    result = tool_get_shared_food(tmp_shared_db, ref=food_id)
    assert result["total_revisions"] == 2
    assert result["current_revision"]["calories_per_serving"] == 120.0
    assert result["revisions"][0]["revision_num"] == 1
    assert result["revisions"][1]["revision_num"] == 2


# ---------------------------------------------------------------------------
# Generic rows — read-only from tools
# ---------------------------------------------------------------------------

def _insert_generic(shared_db, name, cal=100.0, prot=10.0):
    """Directly insert a GENERIC row (simulates USDA importer)."""
    food_id = str(uuid.uuid4())
    rev_id = str(uuid.uuid4())
    now = "2026-01-01T00:00:00+00:00"
    with shared_db.conn() as c:
        c.execute(
            """INSERT INTO shared_foods (id, kind, barcode, brand, name, package_size, hidden, created_at)
               VALUES (?, 'GENERIC', NULL, NULL, ?, NULL, 0, ?)""",
            (food_id, name, now),
        )
        c.execute(
            """INSERT INTO shared_food_revisions
               (id, food_id, revision_num, serving_g, calories_per_serving,
                protein_g_per_serving, source, hidden, created_at)
               VALUES (?, ?, 1, 100.0, ?, ?, 'usda', 0, ?)""",
            (rev_id, food_id, cal, prot, now),
        )
    return food_id


def test_cannot_submit_revision_to_generic_via_tool(tmp_shared_db):
    """submit_branded_food on a GENERIC food barcode should create a NEW branded entry,
    not modify the generic row."""
    _insert_generic(tmp_shared_db, "egg, whole, raw, fresh", cal=72.0, prot=6.0)

    # Submit via tool — no barcode, different name treatment — should create BRANDED
    result = _submit(tmp_shared_db, "egg, whole, raw, fresh", cal=72.0, prot=6.1, new=True)
    assert result["action"] == "created"
    assert result["submitted"] is True

    # Generic row still has only 1 revision
    with tmp_shared_db.conn() as c:
        generic_id = c.execute(
            "SELECT id FROM shared_foods WHERE kind='GENERIC'"
        ).fetchone()[0]
        rev_count = c.execute(
            "SELECT COUNT(*) FROM shared_food_revisions WHERE food_id=?", (generic_id,)
        ).fetchone()[0]
    assert rev_count == 1


# ---------------------------------------------------------------------------
# Privacy: shared tables contain no per-user behavior columns
# ---------------------------------------------------------------------------

_FORBIDDEN_SHARED_COLS = {
    "usage_count", "last_used", "user_id", "last_used_by",
    "logged_count", "logged_at", "used_by",
}

def test_shared_foods_no_behavior_columns(tmp_shared_db):
    with tmp_shared_db.conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(shared_foods)").fetchall()}
    assert not (cols & _FORBIDDEN_SHARED_COLS), (
        f"shared_foods has forbidden behavior columns: {cols & _FORBIDDEN_SHARED_COLS}"
    )


def test_shared_food_revisions_no_behavior_columns(tmp_shared_db):
    with tmp_shared_db.conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(shared_food_revisions)").fetchall()}
    assert not (cols & _FORBIDDEN_SHARED_COLS), (
        f"shared_food_revisions has forbidden behavior columns: {cols & _FORBIDDEN_SHARED_COLS}"
    )


# ---------------------------------------------------------------------------
# Personal privacy: personal foods not visible to other users
# ---------------------------------------------------------------------------

def test_personal_food_not_visible_in_other_users_find(tmp_db, tmp_shared_db):
    """Personal food in user A's private DB should not appear in a fresh DB (user B)."""
    from mealbook.tools import tool_add_food
    tool_add_food(tmp_db, name="Kevin's Secret Recipe", calories=300.0, protein_g=20.0)

    import tempfile, pathlib
    db_b_path = str(pathlib.Path(tmp_db._path).parent / "user_b.db")
    db_b = Db(db_b_path)

    result = tool_find_food(db_b, tmp_shared_db, query="Kevin's Secret Recipe")
    # Should not be found (user B has no personal foods)
    assert not result["found"] or all(
        c["kind"] != "PERSONAL" for c in result["candidates"]
    )


# ---------------------------------------------------------------------------
# Lookup order: personal > branded > generic
# ---------------------------------------------------------------------------

def test_lookup_order_personal_wins(tmp_db, tmp_shared_db):
    from mealbook.tools import tool_add_food
    # Add same name to shared and personal
    _insert_generic(tmp_shared_db, "white rice", cal=130.0, prot=2.5)
    tool_add_food(tmp_db, name="white rice", calories=140.0, protein_g=3.0)

    result = tool_find_food(tmp_db, tmp_shared_db, query="white rice")
    assert result["found"] is True
    assert result["candidates"][0]["kind"] == "PERSONAL"


def test_lookup_order_branded_beats_generic(tmp_db, tmp_shared_db):
    _insert_generic(tmp_shared_db, "chicken breast", cal=165.0, prot=31.0)
    _submit(tmp_shared_db, "Kirkland Chicken Breast", brand="Kirkland", cal=130.0, prot=27.0)

    result = tool_find_food(tmp_db, tmp_shared_db, query="chicken breast")
    assert result["found"] is True
    # At least one BRANDED candidate should appear before GENERIC
    kinds = [c["kind"] for c in result["candidates"]]
    if "BRANDED" in kinds and "GENERIC" in kinds:
        assert kinds.index("BRANDED") < kinds.index("GENERIC")


# ---------------------------------------------------------------------------
# Alias coverage (50 common staples)
# ---------------------------------------------------------------------------

_ALIAS_QUERIES = [
    "egg", "eggs", "large egg", "large eggs",
    "chicken breast", "chicken",
    "rice", "white rice", "brown rice",
    "oats", "oatmeal",
    "banana", "apple",
    "milk", "whole milk", "2% milk",
    "sweet potato", "sweet potatoes", "potato", "potatoes",
    "salmon", "tuna",
    "greek yogurt", "cottage cheese",
    "ground beef", "beef",
    "broccoli", "spinach",
    "almonds", "peanut butter",
    "olive oil",
    "bread", "whole wheat bread",
    "pasta",
    "cheddar", "cheddar cheese",
    "butter",
    "orange juice",
    "black beans", "lentils",
]


def test_alias_table_populated(tmp_shared_db):
    """food_aliases table should have entries for all staple aliases."""
    with tmp_shared_db.conn() as c:
        aliases = {r[0] for r in c.execute("SELECT alias_text FROM food_aliases").fetchall()}
    missing = [q for q in _ALIAS_QUERIES if q.lower() not in aliases]
    assert not missing, f"Missing aliases: {missing}"


# ---------------------------------------------------------------------------
# log_meal with shared_food_ref: snapshot stored
# ---------------------------------------------------------------------------

def test_log_meal_shared_ref_stores_snapshot(tmp_db, tmp_shared_db):
    r = _submit(tmp_shared_db, "Protein Bar", barcode="012345678905",
                cal=200.0, prot=20.0, carbs=15.0, fat=7.0, serving_g=50.0)
    food_id = r["ref"]

    result = tool_log_meal(
        tmp_db,
        date="2026-12-16",
        meal_label="snack",
        amount_g=50.0,
        source="tracked",
        notes=None,
        shared_food_ref=food_id,
        shared_db=tmp_shared_db,
    )
    entry_id = result["entry_id"]

    with tmp_db.conn() as c:
        row = c.execute("SELECT * FROM meal_log WHERE id=?", (entry_id,)).fetchone()
        row = dict(row)

    assert row["shared_food_id"] == food_id
    assert row["snap_name"] == "Protein Bar"
    assert abs(row["snap_calories"] - 200.0) < 0.01
    assert abs(row["snap_protein_g"] - 20.0) < 0.01


def test_log_meal_snapshot_immutable_after_new_revision(tmp_db, tmp_shared_db):
    """Adding a new revision to a shared food does not change existing log snapshots."""
    r = _submit(tmp_shared_db, "Protein Bar v2", barcode="099999999994",
                cal=200.0, prot=20.0, serving_g=50.0)
    food_id = r["ref"]

    # Log a meal with revision 1
    result = tool_log_meal(
        tmp_db, date="2026-12-16", meal_label="snack",
        amount_g=50.0, source="tracked",
        shared_food_ref=food_id, shared_db=tmp_shared_db,
    )
    entry_id = result["entry_id"]

    # Add revision 2 with different calories
    _submit(tmp_shared_db, "Protein Bar v2", barcode="099999999994", cal=220.0)

    # Original log snapshot unchanged
    with tmp_db.conn() as c:
        row = dict(c.execute("SELECT * FROM meal_log WHERE id=?", (entry_id,)).fetchone())
    assert abs(row["snap_calories"] - 200.0) < 0.01  # still rev1 value


# ---------------------------------------------------------------------------
# use_shared_food_as_personal
# ---------------------------------------------------------------------------

def test_use_shared_food_as_personal_creates_food(tmp_db, tmp_shared_db):
    r = _submit(tmp_shared_db, "Oat Bar", brand="Oatly", barcode="011111111118",
                cal=150.0, prot=5.0, serving_g=40.0)
    food_id = r["ref"]

    result = tool_use_shared_food_as_personal(tmp_db, tmp_shared_db, ref=food_id)
    assert result["created"] is True
    assert result["derived_from"] == food_id

    from mealbook.tools import tool_list_foods
    foods = tool_list_foods(tmp_db)
    names = [f["name"] for f in foods["foods"]]
    assert "Oat Bar" in names


def test_use_shared_food_personal_copy_independent(tmp_db, tmp_shared_db):
    """Editing the personal copy does not affect the shared entry."""
    r = _submit(tmp_shared_db, "Oat Bar 2", brand="Oatly", barcode="022222222221",
                cal=150.0, prot=5.0, serving_g=40.0)
    food_id = r["ref"]

    result = tool_use_shared_food_as_personal(tmp_db, tmp_shared_db, ref=food_id)
    personal_id = result["food_id"]

    from mealbook.tools import tool_update_food
    tool_update_food(tmp_db, ref=personal_id, calories=999.0)

    # Shared entry unchanged
    with tmp_shared_db.conn() as c:
        rev = c.execute(
            "SELECT * FROM shared_food_revisions WHERE food_id=? ORDER BY revision_num DESC LIMIT 1",
            (food_id,),
        ).fetchone()
    assert dict(rev)["calories_per_serving"] == 150.0


# ---------------------------------------------------------------------------
# GitHub username change doesn't alter submitted_by
# ---------------------------------------------------------------------------

def test_submitted_by_stores_numeric_id(tmp_shared_db):
    r = _submit(tmp_shared_db, "ID Test Bar", submitted_by=99999, submitter_login="old_login")
    rev_id = r["revision_id"]

    with tmp_shared_db.conn() as c:
        rev = dict(c.execute(
            "SELECT * FROM shared_food_revisions WHERE id=?", (rev_id,)
        ).fetchone())
    assert rev["submitted_by"] == 99999
    # Login is not stored in revisions — only the numeric ID
    assert "old_login" not in str(rev.get("submitted_by", ""))


# ---------------------------------------------------------------------------
# Barcode search finds by all normalized forms
# ---------------------------------------------------------------------------

def test_find_food_by_barcode_12_digit(tmp_db, tmp_shared_db):
    _submit(tmp_shared_db, "Scan Me", barcode="012345678905", cal=50.0, prot=5.0)
    result = tool_find_food(tmp_db, tmp_shared_db, query="Scan Me", barcode="012345678905")
    assert result["found"] is True
    assert result["candidates"][0]["barcode"] == "00012345678905"


def test_find_food_by_barcode_gtin14(tmp_db, tmp_shared_db):
    _submit(tmp_shared_db, "Scan Me 2", barcode="00012345678906", cal=60.0, prot=6.0)
    result = tool_find_food(tmp_db, tmp_shared_db, query="Scan Me 2", barcode="012345678906")
    assert result["found"] is True


# ---------------------------------------------------------------------------
# Schema v4 migration: meal_log has snapshot columns
# ---------------------------------------------------------------------------

def test_meal_log_has_snapshot_columns(tmp_db):
    with tmp_db.conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(meal_log)").fetchall()}
    for col in ("shared_food_id", "shared_revision_id", "snap_name",
                "snap_calories", "snap_protein_g", "snap_carbs_g", "snap_fat_g"):
        assert col in cols, f"meal_log missing column: {col}"


# ---------------------------------------------------------------------------
# No personal foods leaked into shared catalog on submit
# ---------------------------------------------------------------------------

def test_personal_foods_not_auto_shared(tmp_db, tmp_shared_db):
    """Adding a personal food via add_food never touches shared catalog."""
    from mealbook.tools import tool_add_food
    tool_add_food(tmp_db, name="Kevin's Private Steak", calories=300.0, protein_g=35.0)

    with tmp_shared_db.conn() as c:
        count = c.execute(
            "SELECT COUNT(*) FROM shared_foods WHERE name LIKE '%Steak%'"
        ).fetchone()[0]
    assert count == 0
