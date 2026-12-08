"""
test_mealbook.py — Tests for mealbook tools and schema.
No network calls. All tests use a real SQLite tmp DB.
"""

import json
import pytest
from datetime import date, timedelta

from mealbook.db import Db, resolve_food, resolve_template, FoodNotFoundError, FoodAmbiguousError
from mealbook.tools import (
    tool_add_food,
    tool_add_template,
    tool_daily_summary,
    tool_delete_food,
    tool_delete_meal,
    tool_delete_template,
    tool_export,
    tool_export_foods,
    tool_get_food,
    tool_get_meal,
    tool_get_targets,
    tool_get_template,
    tool_import_foods,
    tool_list_foods,
    tool_list_meals,
    tool_list_targets,
    tool_list_templates,
    tool_log_meal,
    tool_log_range_summary,
    tool_macro_trend,
    tool_search_foods,
    tool_set_targets,
    tool_update_food,
    tool_update_meal,
    tool_update_template,
)


@pytest.fixture
def db(tmp_path):
    return Db(str(tmp_path / "mealbook.db"))


@pytest.fixture
def db_with_food(db):
    tool_add_food(db, "Chicken breast", 240, 46,
                  food_group="Protein", amount_g=200, notes="raw",
                  handle="chicken-breast-raw")
    tool_add_food(db, "White rice", 160, 3,
                  food_group="Carbs", amount_g=45, notes="dry",
                  handle="white-rice-dry")
    tool_add_food(db, "Oikos Triple Zero", 100, 18,
                  food_group="Protein", amount_g=170, notes="plain",
                  handle="oikos-triple-zero-plain")
    return db


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def test_db_creates_tables(db):
    with db.conn() as c:
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    assert "custom_foods" in tables
    assert "meal_templates" in tables
    assert "daily_targets" in tables
    assert "meal_log" in tables


# ---------------------------------------------------------------------------
# Food CRUD
# ---------------------------------------------------------------------------

def test_add_food(db):
    r = tool_add_food(db, "Chicken breast", 240, 46,
                      food_group="Protein", amount_g=200, notes="raw")
    assert r["handle"] == "chicken-breast"
    assert r["calories"] == 240


def test_add_food_custom_handle(db):
    r = tool_add_food(db, "Chicken breast", 240, 46, handle="chicken-breast-raw")
    assert r["handle"] == "chicken-breast-raw"


def test_list_foods(db_with_food):
    r = tool_list_foods(db_with_food)
    assert r["count"] == 3


def test_list_foods_query(db_with_food):
    r = tool_list_foods(db_with_food, query="chicken")
    assert r["count"] == 1
    assert r["foods"][0]["handle"] == "chicken-breast-raw"


def test_list_foods_group(db_with_food):
    r = tool_list_foods(db_with_food, food_group="Protein")
    assert r["count"] == 2


def test_search_foods(db_with_food):
    r = tool_search_foods(db_with_food, "oikos")
    assert r["count"] == 1


def test_get_food(db_with_food):
    r = tool_get_food(db_with_food, "chicken-breast-raw")
    assert r["protein_g"] == 46
    assert r["amount_g"] == 200


def test_get_food_by_name(db_with_food):
    r = tool_get_food(db_with_food, "White rice")
    assert r["handle"] == "white-rice-dry"


def test_update_food_macros(db_with_food):
    tool_update_food(db_with_food, "white-rice-dry", carbs_g=35.0)
    r = tool_get_food(db_with_food, "white-rice-dry")
    assert r["carbs_g"] == 35.0


def test_update_food_rename_keeps_alias(db_with_food):
    tool_update_food(db_with_food, "oikos-triple-zero-plain", handle="oikos-plain")
    r = tool_get_food(db_with_food, "oikos-plain")
    assert "oikos-triple-zero-plain" in r["aliases"]


def test_delete_food_soft(db_with_food):
    tool_delete_food(db_with_food, "white-rice-dry")
    r = tool_list_foods(db_with_food)
    handles = [f["handle"] for f in r["foods"]]
    assert "white-rice-dry" not in handles


def test_delete_food_hard(db_with_food):
    tool_delete_food(db_with_food, "white-rice-dry", hard=True)
    with pytest.raises(ValueError):
        tool_get_food(db_with_food, "white-rice-dry")


def test_import_foods(db):
    foods = [
        {"name": "Kirkland tuna", "calories": 190, "protein_g": 42,
         "food_group": "Protein", "amount_g": 153, "handle": "kirkland-tuna",
         "notes": "whole can drained"},
        {"name": "Sweet potato", "calories": 170, "protein_g": 3,
         "food_group": "Carbs", "amount_g": 200, "handle": "sweet-potato-raw",
         "notes": "raw"},
    ]
    r = tool_import_foods(db, foods)
    assert r["added"] == 2
    assert r["skipped"] == 0
    # Idempotent
    r2 = tool_import_foods(db, foods)
    assert r2["added"] == 0
    assert r2["skipped"] == 2


def test_export_foods(db_with_food):
    r = tool_export_foods(db_with_food)
    assert r["count"] == 3


# ---------------------------------------------------------------------------
# Meal templates
# ---------------------------------------------------------------------------

def test_add_template(db_with_food):
    r = tool_add_template(
        db_with_food, "Dinner plate",
        items=[
            {"food_handle": "chicken-breast-raw", "grams": 200},
            {"food_handle": "white-rice-dry", "grams": 45},
        ]
    )
    assert r["handle"] == "dinner-plate"
    assert r["calories_est"] > 0


def test_list_templates(db_with_food):
    tool_add_template(db_with_food, "Dinner plate",
                      items=[{"food_handle": "chicken-breast-raw", "grams": 200}])
    r = tool_list_templates(db_with_food)
    assert r["count"] == 1


def test_get_template(db_with_food):
    tool_add_template(db_with_food, "Dinner plate",
                      items=[{"food_handle": "chicken-breast-raw", "grams": 200}])
    r = tool_get_template(db_with_food, "dinner-plate")
    assert r["name"] == "Dinner plate"
    assert len(r["items"]) == 1


def test_update_template(db_with_food):
    tool_add_template(db_with_food, "Dinner plate",
                      items=[{"food_handle": "chicken-breast-raw", "grams": 200}])
    tool_update_template(db_with_food, "dinner-plate", description="My go-to dinner")
    r = tool_get_template(db_with_food, "dinner-plate")
    assert r["description"] == "My go-to dinner"


def test_delete_template_soft(db_with_food):
    tool_add_template(db_with_food, "Dinner plate",
                      items=[{"food_handle": "chicken-breast-raw", "grams": 200}])
    tool_delete_template(db_with_food, "dinner-plate")
    r = tool_list_templates(db_with_food)
    assert r["count"] == 0
    r_all = tool_list_templates(db_with_food, include_archived=True)
    assert r_all["count"] == 1


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

def test_set_and_get_targets(db):
    tool_set_targets(db, 1700, 1800, 150, effective_date="2026-01-01")
    r = tool_get_targets(db, "2026-11-28")
    assert r["calories_low"] == 1700
    assert r["protein_g"] == 150


def test_list_targets(db):
    tool_set_targets(db, 1700, 1800, 150, effective_date="2026-01-01")
    tool_set_targets(db, 1600, 1700, 160, effective_date="2026-11-01")
    r = tool_list_targets(db)
    assert r["count"] == 2


def test_get_targets_no_targets(db):
    r = tool_get_targets(db)
    assert r["targets"] is None


# ---------------------------------------------------------------------------
# Meal log
# ---------------------------------------------------------------------------

def test_log_meal_tracked(db_with_food):
    r = tool_log_meal(db_with_food, date="2026-11-28", meal_label="breakfast",
                      food="chicken-breast-raw", amount_g=200)
    assert r["calories"] == 240
    assert r["protein_g"] == 46
    assert r["source"] == "tracked"


def test_log_meal_scaled(db_with_food):
    # 100g instead of 200g reference — should halve macros
    r = tool_log_meal(db_with_food, date="2026-11-28", meal_label="lunch",
                      food="chicken-breast-raw", amount_g=100)
    assert r["calories"] == 120.0
    assert r["protein_g"] == 23.0


def test_log_meal_estimated(db_with_food):
    r = tool_log_meal(db_with_food, date="2026-11-28", meal_label="dinner",
                      calories=900, protein_g=55,
                      source="estimated",
                      notes="Musashi hibachi, chicken+shrimp+veggies, best estimate")
    assert r["source"] == "estimated"
    assert r["calories"] == 900


def test_log_meal_untracked(db_with_food):
    r = tool_log_meal(db_with_food, date="2026-11-28", meal_label="snack",
                      source="untracked",
                      notes="Pretzels and chips, all over the place")
    assert r["source"] == "untracked"


def test_log_meal_estimated_requires_notes(db_with_food):
    with pytest.raises(ValueError, match="notes"):
        tool_log_meal(db_with_food, date="2026-11-28", meal_label="dinner",
                      calories=500, protein_g=30, source="estimated")


def test_log_meal_invalid_label(db_with_food):
    with pytest.raises(ValueError):
        tool_log_meal(db_with_food, date="2026-11-28", meal_label="brunch",
                      food="chicken-breast-raw", amount_g=200)


def test_list_meals_by_date(db_with_food):
    tool_log_meal(db_with_food, "2026-11-27", "breakfast", food="chicken-breast-raw", amount_g=200)
    tool_log_meal(db_with_food, "2026-11-28", "lunch", food="oikos-triple-zero-plain", amount_g=170)
    r = tool_list_meals(db_with_food, date="2026-11-28")
    assert r["count"] == 1


def test_get_meal(db_with_food):
    r = tool_log_meal(db_with_food, "2026-11-28", "breakfast",
                      food="chicken-breast-raw", amount_g=200)
    meal = tool_get_meal(db_with_food, r["entry_id"])
    assert meal["food_name"] == "Chicken breast"


def test_update_meal(db_with_food):
    r = tool_log_meal(db_with_food, "2026-11-28", "breakfast",
                      food="chicken-breast-raw", amount_g=200)
    tool_update_meal(db_with_food, r["entry_id"], amount_g=150)
    meal = tool_get_meal(db_with_food, r["entry_id"])
    assert meal["amount_g"] == 150
    assert meal["calories"] == 180.0  # 240 * 150/200


def test_delete_meal(db_with_food):
    r = tool_log_meal(db_with_food, "2026-11-28", "breakfast",
                      food="chicken-breast-raw", amount_g=200)
    tool_delete_meal(db_with_food, r["entry_id"])
    with pytest.raises(ValueError):
        tool_get_meal(db_with_food, r["entry_id"])


# ---------------------------------------------------------------------------
# Daily summary
# ---------------------------------------------------------------------------

def test_daily_summary_empty(db_with_food):
    tool_set_targets(db_with_food, 1700, 1800, 150, effective_date="2026-01-01")
    r = tool_daily_summary(db_with_food, "2026-11-28")
    assert r["totals"]["calories"] == 0
    assert r["totals"]["protein_g"] == 0
    assert r["remaining"]["protein_g"] == 150


def test_daily_summary_with_meals(db_with_food):
    tool_set_targets(db_with_food, 1700, 1800, 150, effective_date="2026-01-01")
    tool_log_meal(db_with_food, "2026-11-28", "breakfast",
                  food="chicken-breast-raw", amount_g=200)
    tool_log_meal(db_with_food, "2026-11-28", "lunch",
                  food="oikos-triple-zero-plain", amount_g=170)
    r = tool_daily_summary(db_with_food, "2026-11-28")
    assert r["totals"]["calories"] == 340.0  # 240 + 100
    assert r["totals"]["protein_g"] == 64.0  # 46 + 18


def test_daily_summary_flags_untracked(db_with_food):
    tool_log_meal(db_with_food, "2026-11-28", "dinner",
                  source="untracked", notes="ate junk")
    r = tool_daily_summary(db_with_food, "2026-11-28")
    assert any("untracked" in f.lower() for f in r["flags"])


def test_daily_summary_flags_estimated(db_with_food):
    tool_log_meal(db_with_food, "2026-11-28", "dinner",
                  calories=900, protein_g=55,
                  source="estimated", notes="hibachi")
    r = tool_daily_summary(db_with_food, "2026-11-28")
    assert any("estimated" in f.lower() for f in r["flags"])


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

def test_log_range_summary(db_with_food):
    tool_log_meal(db_with_food, "2026-11-26", "dinner",
                  food="chicken-breast-raw", amount_g=200)
    tool_log_meal(db_with_food, "2026-11-27", "dinner",
                  food="chicken-breast-raw", amount_g=200)
    r = tool_log_range_summary(db_with_food, "2026-11-26", "2026-11-27")
    assert r["days_logged"] == 2
    assert r["averages"]["calories"] == 240.0


def test_macro_trend(db_with_food):
    today = date.today().isoformat()
    tool_log_meal(db_with_food, today, "breakfast",
                  food="chicken-breast-raw", amount_g=200)
    r = tool_macro_trend(db_with_food, days=7)
    assert r["days_logged"] >= 1


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def test_export(db_with_food):
    tool_set_targets(db_with_food, 1700, 1800, 150, effective_date="2026-01-01")
    tool_log_meal(db_with_food, "2026-11-28", "breakfast",
                  food="chicken-breast-raw", amount_g=200)
    r = tool_export(db_with_food)
    assert len(r["custom_foods"]) == 3
    assert len(r["meal_log"]) == 1


# ---------------------------------------------------------------------------
# Multi-user isolation
# ---------------------------------------------------------------------------

def test_private_isolation(tmp_path):
    """Two user DBs: food added in user A's DB is invisible in user B's DB."""
    db_a = Db(str(tmp_path / "user_a_mealbook.db"))
    db_b = Db(str(tmp_path / "user_b_mealbook.db"))

    tool_add_food(db_a, "Oatmeal", 150, 5, food_group="Carbs", amount_g=40,
                  handle="oatmeal")

    r_a = tool_list_foods(db_a, query="oatmeal")
    assert r_a["count"] == 1

    r_b = tool_list_foods(db_b, query="oatmeal")
    assert r_b["count"] == 0, "User B should not see User A's foods"


def test_first_run_no_targets(tmp_path):
    """New DB → tool_get_targets returns a first-run message, not hardcoded targets."""
    db = Db(str(tmp_path / "new_mealbook.db"))
    r = tool_get_targets(db)
    assert r["targets"] is None
    assert "set_targets" in r["summary"].lower() or "no nutrition targets" in r["summary"].lower()


def test_api_counters_in_auth_db(tmp_path):
    """check_and_increment_usage on auth_db writes counter to auth_db, not user DB."""
    from mealbook.db import AuthDb

    auth_db = AuthDb(str(tmp_path / "auth.db"))
    user_db = Db(str(tmp_path / "user_mealbook.db"))

    # Increment a counter in auth_db
    auth_db.check_and_increment_usage(
        sku="usda_lookup",
        amount=1,
        monthly_cap=1000,
        daily_cap=100,
    )

    # Counter appears in auth_db
    with auth_db.conn() as c:
        row = c.execute(
            "SELECT SUM(count) FROM api_usage WHERE sku='usda_lookup'"
        ).fetchone()
    assert row[0] is not None and row[0] >= 1

    # Counter does NOT appear in user DB
    with user_db.conn() as c:
        row_user = c.execute(
            "SELECT SUM(count) FROM api_usage WHERE sku='usda_lookup'"
        ).fetchone()
    assert row_user[0] is None or row_user[0] == 0
