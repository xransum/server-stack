"""
Tests for cookbook MCP tools.
"""

import json
import os
import tempfile
import pytest

# Disable git sync during tests
os.environ.setdefault("COOKBOOK_GITHUB_TOKEN", "")
os.environ.setdefault("COOKBOOK_RECIPES_REPO", "")

from cookbook.db import Db, resolve_recipe, RecipeNotFoundError
from cookbook.tools import (
    tool_add_recipe,
    tool_get_recipe,
    tool_update_recipe,
    tool_delete_recipe,
    tool_list_recipes,
    tool_search_recipes,
    tool_set_favorite,
    tool_log_cook,
    tool_list_cook_log,
)


@pytest.fixture
def db():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    db = Db(path)
    yield db
    os.unlink(path)


def _add(db, title="Chicken Tikka Masala", **kwargs):
    return tool_add_recipe(
        db,
        title=title,
        ingredients=["1 lb chicken", "1 cup yogurt", "2 tbsp garam masala"],
        directions=["Marinate chicken.", "Cook in sauce.", "Serve over rice."],
        **kwargs,
    )


# ---------------------------------------------------------------------------
# add_recipe
# ---------------------------------------------------------------------------

class TestAddRecipe:
    def test_basic(self, db):
        r = _add(db)
        assert r["recipe"]["title"] == "Chicken Tikka Masala"
        assert r["recipe"]["handle"] == "chicken-tikka-masala"
        assert len(r["recipe"]["ingredients"]) == 3
        assert len(r["recipe"]["directions"]) == 3
        assert r["recipe"]["favorite"] is False
        assert r["recipe"]["archived"] is False

    def test_custom_handle(self, db):
        r = _add(db, handle="ctm")
        assert r["recipe"]["handle"] == "ctm"

    def test_with_all_fields(self, db):
        r = tool_add_recipe(
            db,
            title="Pasta Carbonara",
            ingredients=["200g spaghetti", "2 eggs", "100g pancetta"],
            directions=["Cook pasta.", "Mix eggs.", "Combine."],
            source_url="https://example.com/carbonara",
            source="example.com",
            description="Classic Roman pasta",
            servings="2",
            prep_time_min=10,
            cook_time_min=20,
            tags=["pasta", "italian", "quick"],
            favorite=True,
        )
        recipe = r["recipe"]
        assert recipe["source_url"] == "https://example.com/carbonara"
        assert recipe["servings"] == "2"
        assert recipe["prep_time_min"] == 10
        assert recipe["cook_time_min"] == 20
        assert "pasta" in recipe["tags"]
        assert recipe["favorite"] is True

    def test_duplicate_handle_generates_unique(self, db):
        r1 = _add(db, title="Chicken Tikka Masala")
        r2 = _add(db, title="Chicken Tikka Masala")
        assert r1["recipe"]["handle"] != r2["recipe"]["handle"]

    def test_no_sync_error_when_token_missing(self, db):
        r = _add(db)
        assert "sync_warning" not in r


# ---------------------------------------------------------------------------
# get_recipe
# ---------------------------------------------------------------------------

class TestGetRecipe:
    def test_by_handle(self, db):
        _add(db)
        r = tool_get_recipe(db, "chicken-tikka-masala")
        assert r["recipe"]["title"] == "Chicken Tikka Masala"

    def test_by_id(self, db):
        added = _add(db)
        rid = added["recipe"]["id"]
        r = tool_get_recipe(db, rid)
        assert r["recipe"]["id"] == rid

    def test_by_title_substring(self, db):
        _add(db)
        r = tool_get_recipe(db, "Tikka")
        assert r["recipe"]["title"] == "Chicken Tikka Masala"

    def test_not_found(self, db):
        with pytest.raises(RecipeNotFoundError):
            tool_get_recipe(db, "nonexistent-recipe")


# ---------------------------------------------------------------------------
# update_recipe
# ---------------------------------------------------------------------------

class TestUpdateRecipe:
    def test_update_title(self, db):
        _add(db)
        r = tool_update_recipe(db, "chicken-tikka-masala", title="CTM")
        assert r["recipe"]["title"] == "CTM"
        assert r["updated"] is True

    def test_update_tags(self, db):
        _add(db)
        r = tool_update_recipe(db, "chicken-tikka-masala", tags=["indian", "chicken"])
        assert set(r["recipe"]["tags"]) == {"indian", "chicken"}

    def test_update_ingredients(self, db):
        _add(db)
        new_ing = ["2 lb chicken", "1 cup cream", "3 tbsp masala"]
        r = tool_update_recipe(db, "chicken-tikka-masala", ingredients=new_ing)
        assert r["recipe"]["ingredients"] == new_ing

    def test_no_fields_no_update(self, db):
        _add(db)
        r = tool_update_recipe(db, "chicken-tikka-masala")
        assert r["updated"] is False

    def test_archive(self, db):
        _add(db)
        r = tool_update_recipe(db, "chicken-tikka-masala", archived=True)
        assert r["recipe"]["archived"] is True


# ---------------------------------------------------------------------------
# delete_recipe
# ---------------------------------------------------------------------------

class TestDeleteRecipe:
    def test_soft_delete(self, db):
        _add(db)
        r = tool_delete_recipe(db, "chicken-tikka-masala")
        assert r["archived"] is True
        # Still retrievable
        g = tool_get_recipe(db, "chicken-tikka-masala")
        assert g["recipe"]["archived"] is True

    def test_hard_delete(self, db):
        _add(db)
        r = tool_delete_recipe(db, "chicken-tikka-masala", hard=True)
        assert r["deleted"] is True
        with pytest.raises(RecipeNotFoundError):
            tool_get_recipe(db, "chicken-tikka-masala")


# ---------------------------------------------------------------------------
# list_recipes
# ---------------------------------------------------------------------------

class TestListRecipes:
    def test_list_all(self, db):
        _add(db, title="Recipe A")
        _add(db, title="Recipe B")
        r = tool_list_recipes(db)
        assert r["count"] == 2

    def test_excludes_archived(self, db):
        _add(db, title="Recipe A")
        _add(db, title="Recipe B")
        tool_delete_recipe(db, "recipe-a")
        r = tool_list_recipes(db)
        assert r["count"] == 1

    def test_include_archived(self, db):
        _add(db, title="Recipe A")
        tool_delete_recipe(db, "recipe-a")
        r = tool_list_recipes(db, include_archived=True)
        assert r["count"] == 1

    def test_favorite_only(self, db):
        _add(db, title="Fav", favorite=True)
        _add(db, title="Not Fav")
        r = tool_list_recipes(db, favorite_only=True)
        assert r["count"] == 1
        assert r["recipes"][0]["title"] == "Fav"

    def test_filter_by_tags(self, db):
        _add(db, title="Indian", tags=["indian", "chicken"])
        _add(db, title="Italian", tags=["italian", "pasta"])
        r = tool_list_recipes(db, tags=["indian"])
        assert r["count"] == 1
        assert r["recipes"][0]["title"] == "Indian"


# ---------------------------------------------------------------------------
# search_recipes
# ---------------------------------------------------------------------------

class TestSearchRecipes:
    def test_search_by_title(self, db):
        _add(db, title="Chicken Tikka Masala")
        _add(db, title="Beef Stew")
        r = tool_search_recipes(db, "tikka")
        assert r["count"] == 1
        assert r["recipes"][0]["title"] == "Chicken Tikka Masala"

    def test_search_by_ingredient(self, db):
        tool_add_recipe(
            db,
            title="Garlic Bread",
            ingredients=["4 cloves garlic", "1 baguette", "butter"],
            directions=["Mix.", "Bake."],
        )
        _add(db, title="Something Else")
        r = tool_search_recipes(db, "garlic")
        assert any(rec["title"] == "Garlic Bread" for rec in r["recipes"])

    def test_search_no_results(self, db):
        _add(db)
        r = tool_search_recipes(db, "zzznomatch")
        assert r["count"] == 0

    def test_excludes_archived(self, db):
        _add(db, title="Chicken Tikka Masala")
        tool_delete_recipe(db, "chicken-tikka-masala")
        r = tool_search_recipes(db, "tikka")
        assert r["count"] == 0


# ---------------------------------------------------------------------------
# set_favorite
# ---------------------------------------------------------------------------

class TestSetFavorite:
    def test_set_true(self, db):
        _add(db)
        r = tool_set_favorite(db, "chicken-tikka-masala", True)
        assert r["recipe"]["favorite"] is True

    def test_set_false(self, db):
        _add(db, favorite=True)
        r = tool_set_favorite(db, "chicken-tikka-masala", False)
        assert r["recipe"]["favorite"] is False


# ---------------------------------------------------------------------------
# cook log
# ---------------------------------------------------------------------------

class TestCookLog:
    def test_log_cook_basic(self, db):
        _add(db)
        r = tool_log_cook(db, "chicken-tikka-masala", cooked_at="2026-11-28", rating=5, notes="Perfect.")
        assert r["rating"] == 5
        assert r["cooked_at"] == "2026-11-28"

    def test_log_cook_invalid_rating(self, db):
        _add(db)
        r = tool_log_cook(db, "chicken-tikka-masala", rating=6)
        assert "error" in r

    def test_list_cook_log_all(self, db):
        _add(db, title="Recipe A")
        _add(db, title="Recipe B")
        tool_log_cook(db, "recipe-a", cooked_at="2026-11-01")
        tool_log_cook(db, "recipe-b", cooked_at="2026-11-02")
        r = tool_list_cook_log(db)
        assert r["count"] == 2

    def test_list_cook_log_filtered(self, db):
        _add(db, title="Recipe A")
        _add(db, title="Recipe B")
        tool_log_cook(db, "recipe-a", cooked_at="2026-11-01")
        tool_log_cook(db, "recipe-b", cooked_at="2026-11-02")
        r = tool_list_cook_log(db, ref="recipe-a")
        assert r["count"] == 1
        assert r["cook_log"][0]["recipe_handle"] == "recipe-a"

    def test_log_cook_defaults_today(self, db):
        from datetime import date
        _add(db)
        r = tool_log_cook(db, "chicken-tikka-masala")
        assert r["cooked_at"] == date.today().isoformat()
