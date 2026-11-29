"""
tools.py — Tool implementations for cookbook MCP.

All tool functions accept a Db instance as the first argument.
They return plain dicts (JSON-serialisable).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Optional

from .db import Db, generate_handle, resolve_recipe, RecipeNotFoundError
from .git_sync import sync_recipe, delete_recipe_from_repo

log = logging.getLogger(__name__)


def tool_list_supported_sites() -> dict:
    """
    Return the list of sites natively supported by the recipe scraper.
    ingest_from_url() also attempts a generic scrape on unsupported sites,
    but results are best on sites in this list.
    """
    try:
        from recipe_scrapers import SCRAPERS
        sites = sorted(SCRAPERS.keys())
        return {"sites": sites, "count": len(sites)}
    except ImportError:
        return {"error": "recipe-scrapers not installed", "sites": [], "count": 0}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_recipe(row: dict) -> dict:
    return {
        "id":             row["id"],
        "handle":         row["handle"],
        "title":          row["title"],
        "description":    row["description"],
        "source_url":     row["source_url"],
        "source":         row["source"],
        "servings":       row["servings"],
        "prep_time_min":  row["prep_time_min"],
        "cook_time_min":  row["cook_time_min"],
        "ingredients":    json.loads(row["ingredients_json"] or "[]"),
        "directions":     json.loads(row["directions_json"] or "[]"),
        "tags":           json.loads(row["tags_json"] or "[]"),
        "favorite":       bool(row["favorite"]),
        "archived":       bool(row["archived"]),
        "created_at":     row["created_at"],
        "updated_at":     row["updated_at"],
    }


# ---------------------------------------------------------------------------
# ingest_from_url
# ---------------------------------------------------------------------------

def tool_ingest_from_url(db: Db, url: str, tags: Optional[list[str]] = None) -> dict:
    """
    Fetch a recipe from a URL using recipe-scrapers, save to DB, sync to repo.
    Supports 500+ recipe sites. Falls back to basic HTML scrape on unknown sites.
    """
    try:
        from recipe_scrapers import scrape_me
    except ImportError:
        return {"error": "recipe-scrapers not installed"}

    try:
        scraper = scrape_me(url)
    except Exception as exc:
        return {"error": f"Failed to fetch/parse URL: {exc}"}

    # Extract fields — recipe-scrapers raises on missing fields, so guard each one.
    def _safe(attr, default=None):
        try:
            fn = getattr(scraper, attr)
            return fn() if callable(fn) else fn
        except Exception:
            return default

    title        = _safe("title") or "Untitled Recipe"
    ingredients  = _safe("ingredients", [])
    instructions = _safe("instructions_list", [])
    if not instructions:
        raw = _safe("instructions", "")
        instructions = [s.strip() for s in raw.split("\n") if s.strip()] if raw else []

    yields       = _safe("yields")
    prep_min     = _safe("prep_time")
    cook_min     = _safe("cook_time")
    description  = _safe("description")
    host         = _safe("host")
    recipe_tags  = _safe("tags", [])

    all_tags = list(set((tags or []) + (recipe_tags or [])))

    return tool_add_recipe(
        db,
        title=title,
        source_url=url,
        source=host,
        description=description,
        servings=str(yields) if yields else None,
        prep_time_min=int(prep_min) if prep_min else None,
        cook_time_min=int(cook_min) if cook_min else None,
        ingredients=ingredients,
        directions=instructions,
        tags=all_tags,
    )


# ---------------------------------------------------------------------------
# add_recipe
# ---------------------------------------------------------------------------

def tool_add_recipe(
    db: Db,
    title: str,
    ingredients: list[str],
    directions: list[str],
    source_url: Optional[str] = None,
    source: Optional[str] = None,
    description: Optional[str] = None,
    servings: Optional[str] = None,
    prep_time_min: Optional[int] = None,
    cook_time_min: Optional[int] = None,
    tags: Optional[list[str]] = None,
    handle: Optional[str] = None,
    favorite: bool = False,
) -> dict:
    now = _now()
    rid = str(uuid.uuid4())

    with db.conn() as conn:
        existing_handles = {
            r[0] for r in conn.execute("SELECT handle FROM recipes").fetchall()
        }
        final_handle = handle or generate_handle(title, existing_handles)

        conn.execute(
            """
            INSERT INTO recipes
              (id, handle, title, aliases_json, description, source_url, source, servings,
               prep_time_min, cook_time_min, ingredients_json, directions_json,
               tags_json, favorite, archived, created_at, updated_at)
            VALUES (?,?,?,'[]',?,?,?,?,?,?,?,?,?,?,0,?,?)
            """,
            (
                rid,
                final_handle,
                title,
                description,
                source_url,
                source,
                servings,
                prep_time_min,
                cook_time_min,
                json.dumps(ingredients or []),
                json.dumps(directions or []),
                json.dumps(tags or []),
                1 if favorite else 0,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM recipes WHERE id=?", (rid,)
        ).fetchone()
        recipe = _row_to_recipe(dict(row))

    sync_err = sync_recipe({**recipe,
                             "ingredients_json": json.dumps(recipe["ingredients"]),
                             "directions_json":  json.dumps(recipe["directions"]),
                             "tags_json":        json.dumps(recipe["tags"])})
    result = {"recipe": recipe}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# get_recipe
# ---------------------------------------------------------------------------

def tool_get_recipe(db: Db, ref: str) -> dict:
    with db.conn() as conn:
        row = resolve_recipe(ref, conn)
    return {"recipe": _row_to_recipe(row)}


# ---------------------------------------------------------------------------
# update_recipe
# ---------------------------------------------------------------------------

def tool_update_recipe(
    db: Db,
    ref: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    source_url: Optional[str] = None,
    source: Optional[str] = None,
    servings: Optional[str] = None,
    prep_time_min: Optional[int] = None,
    cook_time_min: Optional[int] = None,
    ingredients: Optional[list[str]] = None,
    directions: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    favorite: Optional[bool] = None,
    archived: Optional[bool] = None,
) -> dict:
    now = _now()
    with db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]

        fields: list[tuple] = []
        if title is not None:
            fields.append(("title", title))
        if description is not None:
            fields.append(("description", description))
        if source_url is not None:
            fields.append(("source_url", source_url))
        if source is not None:
            fields.append(("source", source))
        if servings is not None:
            fields.append(("servings", servings))
        if prep_time_min is not None:
            fields.append(("prep_time_min", prep_time_min))
        if cook_time_min is not None:
            fields.append(("cook_time_min", cook_time_min))
        if ingredients is not None:
            fields.append(("ingredients_json", json.dumps(ingredients)))
        if directions is not None:
            fields.append(("directions_json", json.dumps(directions)))
        if tags is not None:
            fields.append(("tags_json", json.dumps(tags)))
        if favorite is not None:
            fields.append(("favorite", 1 if favorite else 0))
        if archived is not None:
            fields.append(("archived", 1 if archived else 0))

        if not fields:
            return {"recipe": _row_to_recipe(row), "updated": False}

        set_clause = ", ".join(f"{col}=?" for col, _ in fields) + ", updated_at=?"
        values = [v for _, v in fields] + [now, rid]
        conn.execute(f"UPDATE recipes SET {set_clause} WHERE id=?", values)

        updated_row = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(updated_row))

    sync_err = sync_recipe({**recipe,
                             "ingredients_json": json.dumps(recipe["ingredients"]),
                             "directions_json":  json.dumps(recipe["directions"]),
                             "tags_json":        json.dumps(recipe["tags"])})
    result = {"recipe": recipe, "updated": True}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# delete_recipe
# ---------------------------------------------------------------------------

def tool_delete_recipe(db: Db, ref: str, hard: bool = False) -> dict:
    with db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]
        handle = row["handle"]

        if hard:
            conn.execute("DELETE FROM cook_log WHERE recipe_id=?", (rid,))
            conn.execute("DELETE FROM recipes WHERE id=?", (rid,))
            sync_err = delete_recipe_from_repo(handle)
            result = {"deleted": True, "hard": True, "handle": handle}
        else:
            conn.execute(
                "UPDATE recipes SET archived=1, updated_at=? WHERE id=?",
                (_now(), rid),
            )
            updated = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
            recipe = _row_to_recipe(dict(updated))
            sync_err = sync_recipe({**recipe,
                                     "ingredients_json": json.dumps(recipe["ingredients"]),
                                     "directions_json":  json.dumps(recipe["directions"]),
                                     "tags_json":        json.dumps(recipe["tags"])})
            result = {"deleted": False, "archived": True, "recipe": recipe}

    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# list_recipes
# ---------------------------------------------------------------------------

def tool_list_recipes(
    db: Db,
    favorite_only: bool = False,
    tags: Optional[list[str]] = None,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    with db.conn() as conn:
        clauses = []

        if not include_archived:
            clauses.append("archived=0")
        if favorite_only:
            clauses.append("favorite=1")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM recipes {where} ORDER BY favorite DESC, updated_at DESC LIMIT ?",
            [limit],
        ).fetchall()

        recipes = [_row_to_recipe(dict(r)) for r in rows]

        # Filter by tags client-side (simpler than JSON SQL)
        if tags:
            tag_set = {t.lower() for t in tags}
            recipes = [
                r for r in recipes
                if tag_set.intersection({t.lower() for t in r["tags"]})
            ]

    # Return summaries only — call get_recipe() for full ingredients/directions
    summaries = [
        {
            "id":            r["id"],
            "handle":        r["handle"],
            "title":         r["title"],
            "source":        r["source"],
            "source_url":    r["source_url"],
            "servings":      r["servings"],
            "prep_time_min": r["prep_time_min"],
            "cook_time_min": r["cook_time_min"],
            "tags":          r["tags"],
            "favorite":      r["favorite"],
            "archived":      r["archived"],
            "updated_at":    r["updated_at"],
        }
        for r in recipes
    ]
    return {"recipes": summaries, "count": len(summaries)}


# ---------------------------------------------------------------------------
# search_recipes
# ---------------------------------------------------------------------------

def tool_search_recipes(db: Db, query: str, limit: int = 20) -> dict:
    with db.conn() as conn:
        rows = conn.execute(
            """
            SELECT r.* FROM recipes r
            JOIN recipes_fts f ON r.rowid = f.rowid
            WHERE recipes_fts MATCH ? AND r.archived=0
            ORDER BY bm25(recipes_fts)
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
        recipes = [
            {
                "id":            dict(r)["id"],
                "handle":        dict(r)["handle"],
                "title":         dict(r)["title"],
                "source":        dict(r)["source"],
                "tags":          json.loads(dict(r)["tags_json"] or "[]"),
                "favorite":      bool(dict(r)["favorite"]),
                "prep_time_min": dict(r)["prep_time_min"],
                "cook_time_min": dict(r)["cook_time_min"],
            }
            for r in rows
        ]
    return {"recipes": recipes, "count": len(recipes), "query": query}


# ---------------------------------------------------------------------------
# set_favorite
# ---------------------------------------------------------------------------

def tool_set_favorite(db: Db, ref: str, favorite: bool) -> dict:
    return tool_update_recipe(db, ref, favorite=favorite)


# ---------------------------------------------------------------------------
# log_cook
# ---------------------------------------------------------------------------

def tool_log_cook(
    db: Db,
    ref: str,
    cooked_at: Optional[str] = None,
    rating: Optional[int] = None,
    notes: Optional[str] = None,
) -> dict:
    if rating is not None and rating not in range(1, 6):
        return {"error": "rating must be 1-5"}

    now = _now()
    date = cooked_at or now[:10]

    with db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]
        lid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO cook_log (id, recipe_id, cooked_at, rating, notes, created_at) VALUES (?,?,?,?,?,?)",
            (lid, rid, date, rating, notes, now),
        )
        log_row = conn.execute("SELECT * FROM cook_log WHERE id=?", (lid,)).fetchone()

    return {
        "cook_log_id": lid,
        "recipe_id":   rid,
        "recipe_handle": row["handle"],
        "cooked_at":   date,
        "rating":      rating,
        "notes":       notes,
    }


# ---------------------------------------------------------------------------
# list_cook_log
# ---------------------------------------------------------------------------

def tool_list_cook_log(
    db: Db,
    ref: Optional[str] = None,
    limit: int = 30,
) -> dict:
    with db.conn() as conn:
        if ref:
            row = resolve_recipe(ref, conn)
            rid = row["id"]
            rows = conn.execute(
                """
                SELECT l.*, r.handle as recipe_handle, r.title as recipe_title
                FROM cook_log l JOIN recipes r ON l.recipe_id=r.id
                WHERE l.recipe_id=? ORDER BY l.cooked_at DESC LIMIT ?
                """,
                (rid, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT l.*, r.handle as recipe_handle, r.title as recipe_title
                FROM cook_log l JOIN recipes r ON l.recipe_id=r.id
                ORDER BY l.cooked_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()

    entries = [
        {
            "id":             r["id"],
            "recipe_id":      r["recipe_id"],
            "recipe_handle":  r["recipe_handle"],
            "recipe_title":   r["recipe_title"],
            "cooked_at":      r["cooked_at"],
            "rating":         r["rating"],
            "notes":          r["notes"],
        }
        for r in rows
    ]
    return {"cook_log": entries, "count": len(entries)}
