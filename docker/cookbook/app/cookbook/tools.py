"""
tools.py — Tool implementations for cookbook MCP.

Multi-user layout:
  shared_db  — SharedDb instance for recipes (SHARED_OPEN)
  private_db — Db instance for cook_log + favorites (per-user PRIVATE)

All tool functions return plain dicts (JSON-serialisable).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Optional

from .db import SharedDb, Db, generate_handle, resolve_recipe, RecipeNotFoundError
from .git_sync import sync_recipe, delete_recipe_from_repo

log = logging.getLogger(__name__)


def tool_list_supported_sites() -> dict:
    """Return the list of sites natively supported by the recipe scraper."""
    try:
        from recipe_scrapers import SCRAPERS
        sites = sorted(SCRAPERS.keys())
        return {"sites": sites, "count": len(sites)}
    except ImportError:
        return {"error": "recipe-scrapers not installed", "sites": [], "count": 0}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_recipe(row: dict, is_favorite: bool = False, cook_count: int = 0) -> dict:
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
        "archived":       bool(row["archived"]),
        "created_by":     row.get("created_by"),
        "updated_by":     row.get("updated_by"),
        "created_at":     row["created_at"],
        "updated_at":     row["updated_at"],
        "is_favorite":    is_favorite,
        "cook_count":     cook_count,
    }


def _get_favorite_set(private_db: Db) -> set:
    """Return the set of recipe_ids favorited in the private DB."""
    with private_db.conn() as conn:
        rows = conn.execute("SELECT recipe_id FROM favorites").fetchall()
    return {r["recipe_id"] for r in rows}


def _is_favorite(private_db: Db, recipe_id: str) -> bool:
    with private_db.conn() as conn:
        row = conn.execute(
            "SELECT recipe_id FROM favorites WHERE recipe_id=?", (recipe_id,)
        ).fetchone()
    return row is not None


def _cook_count(private_db: Db, recipe_id: str) -> int:
    with private_db.conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM cook_log WHERE recipe_id=?", (recipe_id,)
        ).fetchone()
    return row["cnt"] if row else 0


def _save_revision(
    conn: sqlite3.Connection,
    recipe_row: dict,
    changed_by: int,
    action: str,
) -> None:
    """Append a snapshot of the recipe to recipe_revisions."""
    rev_id = str(uuid.uuid4())
    snapshot = dict(recipe_row)
    conn.execute(
        """
        INSERT INTO recipe_revisions (id, recipe_id, snapshot_json, changed_by, changed_at, action)
        VALUES (?,?,?,?,?,?)
        """,
        (rev_id, recipe_row["id"], json.dumps(snapshot), changed_by, _now(), action),
    )


# ---------------------------------------------------------------------------
# ingest_from_url
# ---------------------------------------------------------------------------

def tool_ingest_from_url(
    shared_db: SharedDb,
    url: str,
    tags: Optional[list[str]] = None,
    user_id: int = 0,
    auth_provider=None,
) -> dict:
    """Fetch a recipe from a URL, save to shared DB, sync to repo."""
    try:
        from recipe_scrapers import scrape_me
    except ImportError:
        return {"error": "recipe-scrapers not installed"}

    try:
        scraper = scrape_me(url)
    except Exception as exc:
        return {"error": f"Failed to fetch/parse URL: {exc}"}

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
        shared_db,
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
        user_id=user_id,
        auth_provider=auth_provider,
    )


# ---------------------------------------------------------------------------
# add_recipe
# ---------------------------------------------------------------------------

def tool_add_recipe(
    shared_db: SharedDb,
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
    user_id: int = 0,
    auth_provider=None,
) -> dict:
    now = _now()
    rid = str(uuid.uuid4())

    with shared_db.conn() as conn:
        existing_handles = {
            r[0] for r in conn.execute("SELECT handle FROM recipes").fetchall()
        }
        final_handle = handle or generate_handle(title, existing_handles)

        conn.execute(
            """
            INSERT INTO recipes
              (id, handle, title, aliases_json, description, source_url, source, servings,
               prep_time_min, cook_time_min, ingredients_json, directions_json,
               tags_json, archived, created_by, updated_by, created_at, updated_at)
            VALUES (?,?,?,'[]',?,?,?,?,?,?,?,?,?,0,?,?,?,?)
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
                user_id or None,
                user_id or None,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(row))

    login = auth_provider.display_name(user_id) if auth_provider and user_id else "unknown"
    sync_err = sync_recipe(
        {**recipe,
         "ingredients_json": json.dumps(recipe["ingredients"]),
         "directions_json":  json.dumps(recipe["directions"]),
         "tags_json":        json.dumps(recipe["tags"])},
        login=login,
    )
    result = {"recipe": recipe}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# get_recipe
# ---------------------------------------------------------------------------

def tool_get_recipe(
    shared_db: SharedDb,
    ref: str,
    private_db: Optional[Db] = None,
    user_id: int = 0,
) -> dict:
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)

    fav = _is_favorite(private_db, row["id"]) if private_db else False
    cnt = _cook_count(private_db, row["id"]) if private_db else 0
    return {"recipe": _row_to_recipe(row, is_favorite=fav, cook_count=cnt)}


# ---------------------------------------------------------------------------
# update_recipe
# ---------------------------------------------------------------------------

def tool_update_recipe(
    shared_db: SharedDb,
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
    archived: Optional[bool] = None,
    user_id: int = 0,
    auth_provider=None,
    updated_at: Optional[str] = None,
) -> dict:
    now = _now()
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]

        # Optimistic concurrency check
        if updated_at is not None and row["updated_at"] != updated_at:
            return {
                "error": "conflict",
                "message": "Recipe was updated since you last read it. Fetch current version and retry.",
                "current_updated_at": row["updated_at"],
            }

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
        if archived is not None:
            fields.append(("archived", 1 if archived else 0))

        if not fields:
            return {"recipe": _row_to_recipe(row), "updated": False}

        # Save revision before updating
        _save_revision(conn, dict(row), changed_by=user_id, action="update")

        fields.append(("updated_by", user_id or None))
        set_clause = ", ".join(f"{col}=?" for col, _ in fields) + ", updated_at=?"
        values = [v for _, v in fields] + [now, rid]
        conn.execute(f"UPDATE recipes SET {set_clause} WHERE id=?", values)

        updated_row = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(updated_row))

    login = auth_provider.display_name(user_id) if auth_provider and user_id else "unknown"
    sync_err = sync_recipe(
        {**recipe,
         "ingredients_json": json.dumps(recipe["ingredients"]),
         "directions_json":  json.dumps(recipe["directions"]),
         "tags_json":        json.dumps(recipe["tags"])},
        login=login,
    )
    result = {"recipe": recipe, "updated": True}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# delete_recipe (soft archive only)
# ---------------------------------------------------------------------------

def tool_delete_recipe(
    shared_db: SharedDb,
    ref: str,
    user_id: int = 0,
    auth_provider=None,
) -> dict:
    now = _now()
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]
        handle = row["handle"]

        # Save revision before archiving
        _save_revision(conn, dict(row), changed_by=user_id, action="archive")

        conn.execute(
            "UPDATE recipes SET archived=1, updated_by=?, updated_at=? WHERE id=?",
            (user_id or None, now, rid),
        )
        updated = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(updated))

    login = auth_provider.display_name(user_id) if auth_provider and user_id else "unknown"
    sync_err = delete_recipe_from_repo(handle, login=login)
    result = {"deleted": False, "archived": True, "recipe": recipe}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# restore_recipe
# ---------------------------------------------------------------------------

def tool_restore_recipe(
    shared_db: SharedDb,
    ref: str,
    user_id: int = 0,
    auth_provider=None,
) -> dict:
    now = _now()
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]

        _save_revision(conn, dict(row), changed_by=user_id, action="restore")

        conn.execute(
            "UPDATE recipes SET archived=0, updated_by=?, updated_at=? WHERE id=?",
            (user_id or None, now, rid),
        )
        updated = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(updated))

    login = auth_provider.display_name(user_id) if auth_provider and user_id else "unknown"
    sync_err = sync_recipe(
        {**recipe,
         "ingredients_json": json.dumps(recipe["ingredients"]),
         "directions_json":  json.dumps(recipe["directions"]),
         "tags_json":        json.dumps(recipe["tags"])},
        login=login,
    )
    result = {"recipe": recipe, "restored": True}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# list_recipe_revisions
# ---------------------------------------------------------------------------

def tool_list_recipe_revisions(
    shared_db: SharedDb,
    ref: str,
    auth_provider=None,
) -> dict:
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]
        rows = conn.execute(
            """
            SELECT id, recipe_id, changed_by, changed_at, action
            FROM recipe_revisions
            WHERE recipe_id=?
            ORDER BY changed_at ASC
            """,
            (rid,),
        ).fetchall()

    revisions = []
    for r in rows:
        d = dict(r)
        changed_by = d["changed_by"]
        display = auth_provider.display_name(changed_by) if auth_provider else f"user-{changed_by}"
        revisions.append({
            "id":           d["id"],
            "recipe_id":    d["recipe_id"],
            "changed_by":   changed_by,
            "display_name": display,
            "changed_at":   d["changed_at"],
            "action":       d["action"],
        })
    return {"revisions": revisions, "count": len(revisions)}


# ---------------------------------------------------------------------------
# restore_recipe_revision
# ---------------------------------------------------------------------------

def tool_restore_recipe_revision(
    shared_db: SharedDb,
    ref: str,
    revision_id: str,
    user_id: int = 0,
    auth_provider=None,
) -> dict:
    now = _now()
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]

        rev_row = conn.execute(
            "SELECT * FROM recipe_revisions WHERE id=? AND recipe_id=?",
            (revision_id, rid),
        ).fetchone()
        if not rev_row:
            return {"error": f"Revision {revision_id!r} not found for this recipe"}

        snapshot = json.loads(rev_row["snapshot_json"])

        # Save current state as a revision before overwriting
        _save_revision(conn, dict(row), changed_by=user_id, action="restore")

        # Restore fields from snapshot (exclude id/handle/created_at/created_by)
        restore_fields = [
            "title", "aliases_json", "description", "source_url", "source",
            "servings", "prep_time_min", "cook_time_min",
            "ingredients_json", "directions_json", "tags_json", "archived",
        ]
        updates = {f: snapshot[f] for f in restore_fields if f in snapshot}
        updates["updated_by"] = user_id or None
        updates["updated_at"] = now

        set_clause = ", ".join(f"{col}=?" for col in updates)
        values = list(updates.values()) + [rid]
        conn.execute(f"UPDATE recipes SET {set_clause} WHERE id=?", values)

        updated_row = conn.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()
        recipe = _row_to_recipe(dict(updated_row))

    login = auth_provider.display_name(user_id) if auth_provider and user_id else "unknown"
    sync_err = sync_recipe(
        {**recipe,
         "ingredients_json": json.dumps(recipe["ingredients"]),
         "directions_json":  json.dumps(recipe["directions"]),
         "tags_json":        json.dumps(recipe["tags"])},
        login=login,
    )
    result = {"recipe": recipe, "restored_revision": revision_id}
    if sync_err:
        result["sync_warning"] = sync_err
    return result


# ---------------------------------------------------------------------------
# list_recipes
# ---------------------------------------------------------------------------

def tool_list_recipes(
    shared_db: SharedDb,
    private_db: Optional[Db] = None,
    user_id: int = 0,
    favorite_only: bool = False,
    tags: Optional[list[str]] = None,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    fav_set = _get_favorite_set(private_db) if private_db else set()

    with shared_db.conn() as conn:
        clauses = []
        if not include_archived:
            clauses.append("archived=0")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM recipes {where} ORDER BY updated_at DESC LIMIT ?",
            [limit],
        ).fetchall()

        recipes = [
            _row_to_recipe(dict(r), is_favorite=(dict(r)["id"] in fav_set))
            for r in rows
        ]

    if favorite_only:
        recipes = [r for r in recipes if r["is_favorite"]]

    if tags:
        tag_set = {t.lower() for t in tags}
        recipes = [
            r for r in recipes
            if tag_set.intersection({t.lower() for t in r["tags"]})
        ]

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
            "is_favorite":   r["is_favorite"],
            "archived":      r["archived"],
            "updated_at":    r["updated_at"],
        }
        for r in recipes
    ]
    return {"recipes": summaries, "count": len(summaries)}


# ---------------------------------------------------------------------------
# search_recipes
# ---------------------------------------------------------------------------

def tool_search_recipes(
    shared_db: SharedDb,
    query: str,
    private_db: Optional[Db] = None,
    user_id: int = 0,
    limit: int = 20,
) -> dict:
    fav_set = _get_favorite_set(private_db) if private_db else set()

    with shared_db.conn() as conn:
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
                "is_favorite":   dict(r)["id"] in fav_set,
                "prep_time_min": dict(r)["prep_time_min"],
                "cook_time_min": dict(r)["cook_time_min"],
            }
            for r in rows
        ]
    return {"recipes": recipes, "count": len(recipes), "query": query}


# ---------------------------------------------------------------------------
# set_favorite
# ---------------------------------------------------------------------------

def tool_set_favorite(
    shared_db: SharedDb,
    private_db: Db,
    ref: str,
    favorite: bool,
    user_id: int = 0,
) -> dict:
    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]

    with private_db.conn() as conn:
        if favorite:
            conn.execute(
                "INSERT OR IGNORE INTO favorites (recipe_id, created_at) VALUES (?,?)",
                (rid, _now()),
            )
        else:
            conn.execute("DELETE FROM favorites WHERE recipe_id=?", (rid,))

    return {
        "recipe_id": rid,
        "handle":    row["handle"],
        "favorite":  favorite,
    }


# ---------------------------------------------------------------------------
# log_cook
# ---------------------------------------------------------------------------

def tool_log_cook(
    shared_db: SharedDb,
    private_db: Db,
    ref: str,
    cooked_at: Optional[str] = None,
    rating: Optional[int] = None,
    notes: Optional[str] = None,
    user_id: int = 0,
) -> dict:
    if rating is not None and rating not in range(1, 6):
        return {"error": "rating must be 1-5"}

    now = _now()
    date = cooked_at or now[:10]

    with shared_db.conn() as conn:
        row = resolve_recipe(ref, conn)
        rid = row["id"]
        recipe_title = row["title"]

    lid = str(uuid.uuid4())
    with private_db.conn() as conn:
        conn.execute(
            """
            INSERT INTO cook_log (id, recipe_id, recipe_title, cooked_at, rating, notes, created_at)
            VALUES (?,?,?,?,?,?,?)
            """,
            (lid, rid, recipe_title, date, rating, notes, now),
        )

    return {
        "cook_log_id":   lid,
        "recipe_id":     rid,
        "recipe_handle": row["handle"],
        "recipe_title":  recipe_title,
        "cooked_at":     date,
        "rating":        rating,
        "notes":         notes,
    }


# ---------------------------------------------------------------------------
# list_cook_log
# ---------------------------------------------------------------------------

def tool_list_cook_log(
    private_db: Db,
    ref: Optional[str] = None,
    limit: int = 30,
    shared_db: Optional[SharedDb] = None,
) -> dict:
    with private_db.conn() as conn:
        if ref and shared_db:
            # Resolve ref via shared DB, then filter cook_log by recipe_id
            with shared_db.conn() as sconn:
                row = resolve_recipe(ref, sconn)
                rid = row["id"]
            rows = conn.execute(
                """
                SELECT * FROM cook_log WHERE recipe_id=?
                ORDER BY cooked_at DESC LIMIT ?
                """,
                (rid, limit),
            ).fetchall()
        elif ref:
            # ref is a recipe_id directly
            rows = conn.execute(
                "SELECT * FROM cook_log WHERE recipe_id=? ORDER BY cooked_at DESC LIMIT ?",
                (ref, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cook_log ORDER BY cooked_at DESC LIMIT ?",
                (limit,),
            ).fetchall()

    entries = [
        {
            "id":           r["id"],
            "recipe_id":    r["recipe_id"],
            "recipe_title": r["recipe_title"],
            "cooked_at":    r["cooked_at"],
            "rating":       r["rating"],
            "notes":        r["notes"],
        }
        for r in rows
    ]
    return {"cook_log": entries, "count": len(entries)}
