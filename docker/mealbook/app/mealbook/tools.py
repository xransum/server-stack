"""
tools.py — All MCP tool implementations for mealbook.

Food and nutrition tracking. Daily macro targets are configured per user via set_targets().
All amounts in grams. Calories and protein are the primary tracked fields.
Carbs/fat are nullable and can be filled in later.

source field on meal_log entries:
  tracked   — real food with known macros from the food guide
  estimated — Claude picked best-match macros; note records the assumption
  untracked — ate something, macros unknown; logged as a note with 0 macros
              so the day shows as incomplete rather than missing
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, date, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

VALID_MEAL_LABELS = {"breakfast", "lunch", "dinner", "snack", "other"}
VALID_SOURCES = {"tracked", "estimated", "untracked"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return date.today().isoformat()


def _food_summary(row: dict) -> dict:
    return {
        "id":           row["id"],
        "handle":       row["handle"],
        "name":         row["name"],
        "food_group":   row.get("food_group"),
        "amount_g":     row.get("amount_g"),
        "amount_ml":    row.get("amount_ml"),
        "calories":     row.get("calories"),
        "protein_g":    row.get("protein_g"),
        "carbs_g":      row.get("carbs_g"),
        "fat_g":        row.get("fat_g"),
        "fiber_g":      row.get("fiber_g"),
        "sugar_g":      row.get("sugar_g"),
        "sodium_mg":    row.get("sodium_mg"),
        "barcode":      row.get("barcode"),
        "brand":        row.get("brand"),
        "source":       row.get("source", "personal"),
        "serving_label": row.get("serving_label"),
        "notes":        row.get("notes"),
        "aliases":      json.loads(row.get("aliases_json") or "[]"),
        "archived":     bool(row.get("archived", 0)),
    }


def _compute_scaled(food: dict, amount_g: float | None, amount_ml: float | None) -> dict[str, float | None]:
    """Scale macros from reference serving to actual amount."""
    ref_g = food.get("amount_g")
    ref_ml = food.get("amount_ml")

    # Determine scale factor
    if amount_g is not None and ref_g:
        scale = amount_g / ref_g
    elif amount_ml is not None and ref_ml:
        scale = amount_ml / ref_ml
    else:
        scale = 1.0  # use reference serving as-is

    def scaled(val):
        return round(val * scale, 1) if val is not None else None

    return {
        "calories":  scaled(food.get("calories")),
        "protein_g": scaled(food.get("protein_g")),
        "carbs_g":   scaled(food.get("carbs_g")),
        "fat_g":     scaled(food.get("fat_g")),
        "sodium_mg": scaled(food.get("sodium_mg")),
    }


# ---------------------------------------------------------------------------
# Food CRUD
# ---------------------------------------------------------------------------

def tool_list_foods(
    db: Any,
    query: str | None = None,
    food_group: str | None = None,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    """
    List foods in the guide. Returns short summaries.
    query: text search over name, handle, aliases.
    food_group: Protein | Carbs | Veggies | Extras
    Always call this before asking about a food — it may already be in the guide.
    """
    limit = min(max(1, limit), 200)
    with db.conn() as c:
        where, params = [], []
        if not include_archived:
            where.append("archived = 0")
        if food_group:
            where.append("food_group = ?"); params.append(food_group)
        if query:
            q = f"%{query.lower()}%"
            where.append("(lower(name) LIKE ? OR lower(handle) LIKE ? OR lower(aliases_json) LIKE ?)")
            params.extend([q, q, q])
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = c.execute(
            f"SELECT * FROM custom_foods {where_sql} ORDER BY food_group, name LIMIT ?",
            params + [limit],
        ).fetchall()
    return {
        "foods": [_food_summary(dict(r)) for r in rows],
        "count": len(rows),
        "summary": f"{len(rows)} food(s) found.",
    }


def tool_search_foods(db: Any, query: str) -> dict:
    """
    Search foods by name, handle, or alias. Call this before asking
    about a food — check the guide first.
    Returns all matching foods with macros per reference serving.
    """
    return tool_list_foods(db, query=query, limit=20)


def tool_get_food(db: Any, ref: str) -> dict:
    """
    Get full detail for a food by handle, name, or UUID.
    Prefer handles: get_food('chicken-breast-raw').
    """
    from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
    try:
        with db.conn() as c:
            food = resolve_food(ref, c)
    except FoodNotFoundError as e:
        raise ValueError(str(e)) from e
    except FoodAmbiguousError as e:
        raise ValueError(str(e)) from e
    return {**_food_summary(food), "summary": f"{food['name']} — {food.get('calories')} cal / {food.get('protein_g')}g protein per {food.get('amount_g') or food.get('amount_ml')}{'g' if food.get('amount_g') else 'ml'}."}


def tool_add_food(
    db: Any,
    name: str,
    calories: float,
    protein_g: float,
    food_group: str | None = None,
    amount_g: float | None = None,
    amount_ml: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    fiber_g: float | None = None,
    sugar_g: float | None = None,
    sodium_mg: float | None = None,
    barcode: str | None = None,
    brand: str | None = None,
    source: str | None = None,
    serving_label: str | None = None,
    external_id: str | None = None,
    fetched_at: str | None = None,
    notes: str | None = None,
    handle: str | None = None,
    aliases: list[str] | None = None,
    opened_days: int | None = None,
) -> dict:
    """
    Add a food to the guide. calories and protein_g are required.
    amount_g or amount_ml defines the reference serving size.
    carbs_g/fat_g/sodium_mg are optional — fill in later when you have the label.
    barcode: raw barcode digits (normalized to GTIN-14 automatically).
    source: personal | label | usda | off (default: personal).
    notes: label source, preparation state (raw/cooked), assumptions.
    opened_days: days a food stays good after opening or cooking (shelf life guidance,
    not a food-safety guarantee). Used by inventory to auto-calculate use_by.
    """
    from mcp_common.db import generate_handle
    from .usda_importer import normalize_barcode
    with db.conn() as c:
        existing = {r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()}
    final_handle = handle or generate_handle(name, existing)
    norm_barcode = normalize_barcode(barcode) if barcode else None
    final_source = source or "personal"

    fid = str(uuid.uuid4())
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """INSERT INTO custom_foods
               (id, handle, name, aliases_json, food_group, amount_g, amount_ml,
                calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
                barcode, brand, source, external_id, fetched_at, serving_label,
                notes, opened_days, archived, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
            (fid, final_handle, name, json.dumps(aliases or []),
             food_group, amount_g, amount_ml,
             calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
             norm_barcode, brand, final_source, external_id, fetched_at, serving_label,
             notes, opened_days, now),
        )
    return {
        "id": fid, "handle": final_handle, "name": name,
        "calories": calories, "protein_g": protein_g,
        "summary": f"Added '{name}' as '{final_handle}'.",
    }


def tool_update_food(
    db: Any,
    ref: str,
    name: str | None = None,
    handle: str | None = None,
    aliases: list[str] | None = None,
    food_group: str | None = None,
    amount_g: float | None = None,
    amount_ml: float | None = None,
    calories: float | None = None,
    protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    fiber_g: float | None = None,
    sugar_g: float | None = None,
    sodium_mg: float | None = None,
    barcode: str | None = None,
    brand: str | None = None,
    source: str | None = None,
    serving_label: str | None = None,
    notes: str | None = None,
    opened_days: int | None = None,
    archived: bool | None = None,
) -> dict:
    """
    Update a food entry. Provide only the fields to change.
    Use this to add carbs/fat/sodium_mg when you get the label, or correct a macro.
    barcode: raw barcode digits (normalized to GTIN-14 automatically).
    opened_days: days a food stays good after opening or cooking (shelf life guidance).
    Set this when the user tells you a shelf life for a food. Used by inventory
    to auto-calculate use_by when open_item() is called.
    ref: handle, name, or UUID. Prefer handles.
    """
    from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
    from mcp_common.db import slugify
    try:
        with db.conn() as c:
            food = resolve_food(ref, c)
    except FoodNotFoundError as e:
        raise ValueError(str(e)) from e
    except FoodAmbiguousError as e:
        raise ValueError(str(e)) from e

    updates: dict = {}
    if name is not None:
        updates["name"] = name
    if handle is not None:
        new_h = slugify(handle)
        if new_h != food["handle"]:
            with db.conn() as c:
                clash = c.execute("SELECT id FROM custom_foods WHERE handle = ? AND id != ?",
                                  (new_h, food["id"])).fetchone()
            if clash:
                raise ValueError(f"Handle '{new_h}' is already in use.")
            updates["handle"] = new_h
            # Keep old handle as alias
            existing_aliases = json.loads(food.get("aliases_json") or "[]")
            if food["handle"] not in existing_aliases:
                existing_aliases.append(food["handle"])
            updates["aliases_json"] = json.dumps(existing_aliases)
    if aliases is not None:
        base = json.loads(updates.get("aliases_json", food.get("aliases_json") or "[]"))
        updates["aliases_json"] = json.dumps(list(dict.fromkeys(base + aliases)))
    if barcode is not None:
        from .usda_importer import normalize_barcode
        updates["barcode"] = normalize_barcode(barcode)
    for field, val in [("food_group", food_group), ("amount_g", amount_g),
                       ("amount_ml", amount_ml), ("calories", calories),
                       ("protein_g", protein_g), ("carbs_g", carbs_g),
                       ("fat_g", fat_g), ("fiber_g", fiber_g),
                       ("sugar_g", sugar_g), ("sodium_mg", sodium_mg),
                       ("brand", brand), ("source", source),
                       ("serving_label", serving_label), ("notes", notes),
                       ("opened_days", opened_days)]:
        if val is not None:
            updates[field] = val
    if archived is not None:
        updates["archived"] = 1 if archived else 0
    if not updates:
        raise ValueError("No fields to update.")

    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE custom_foods SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [food["id"]])
    return {
        "id": food["id"],
        "handle": updates.get("handle", food["handle"]),
        "updated_fields": list(updates.keys()),
        "summary": f"Updated '{food['name']}'.",
    }


def tool_delete_food(db: Any, ref: str, hard: bool = False) -> dict:
    """
    Delete a food. Soft delete (default) archives it.
    Hard delete (hard=True) permanently removes it; only safe if not in meal log.
    ref: handle, name, or UUID. Prefer handles.
    """
    from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
    try:
        with db.conn() as c:
            food = resolve_food(ref, c)
    except FoodNotFoundError as e:
        raise ValueError(str(e)) from e
    except FoodAmbiguousError as e:
        raise ValueError(str(e)) from e

    if hard:
        with db.conn() as c:
            c.execute("DELETE FROM custom_foods WHERE id = ?", (food["id"],))
        return {"id": food["id"], "hard": True, "summary": f"Permanently deleted '{food['name']}'."}
    else:
        with db.conn() as c:
            c.execute("UPDATE custom_foods SET archived = 1 WHERE id = ?", (food["id"],))
        return {"id": food["id"], "archived": True,
                "summary": f"Archived '{food['name']}'. Restore with update_food(ref, archived=False)."}


def tool_import_foods(db: Any, foods: list[dict]) -> dict:
    """
    Bulk import foods. Each food dict: {name, calories, protein_g, food_group?,
    amount_g?, amount_ml?, carbs_g?, fat_g?, notes?, handle?, aliases?}.
    Idempotent — skips foods whose handle already exists.
    """
    added = 0
    skipped = 0
    with db.conn() as c:
        existing = {r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()}

    for food in foods:
        from mcp_common.db import generate_handle
        handle = food.get("handle") or generate_handle(food["name"], existing)
        if handle in existing:
            skipped += 1
            continue
        try:
            tool_add_food(
                db, food["name"], food["calories"], food["protein_g"],
                food_group=food.get("food_group"),
                amount_g=food.get("amount_g"),
                amount_ml=food.get("amount_ml"),
                carbs_g=food.get("carbs_g"),
                fat_g=food.get("fat_g"),
                notes=food.get("notes"),
                handle=handle,
                aliases=food.get("aliases", []),
            )
            existing.add(handle)
            added += 1
        except Exception as e:
            log.warning("Failed to import food '%s': %s", food.get("name"), e)
            skipped += 1

    return {"added": added, "skipped": skipped,
            "summary": f"Imported {added} food(s), skipped {skipped}."}


def tool_export_foods(db: Any) -> dict:
    """Export all foods in the guide as a JSON list."""
    with db.conn() as c:
        rows = c.execute("SELECT * FROM custom_foods ORDER BY food_group, name").fetchall()
    foods = [_food_summary(dict(r)) for r in rows]
    return {"foods": foods, "count": len(foods), "summary": f"Exported {len(foods)} food(s)."}


# ---------------------------------------------------------------------------
# Meal template CRUD
# ---------------------------------------------------------------------------

def tool_list_templates(db: Any, include_archived: bool = False) -> dict:
    """List meal templates. Use these as quick-reference for common meals."""
    with db.conn() as c:
        where = "" if include_archived else "WHERE archived = 0"
        rows = c.execute(
            f"SELECT * FROM meal_templates {where} ORDER BY name"
        ).fetchall()
    templates = []
    for r in rows:
        t = dict(r)
        t["items"] = json.loads(t.get("items_json") or "[]")
        templates.append(t)
    return {"templates": templates, "count": len(templates),
            "summary": f"{len(templates)} template(s)."}


def tool_get_template(db: Any, ref: str) -> dict:
    """Get a meal template by handle, name, or UUID."""
    from .db import resolve_template, TemplateNotFoundError, TemplateAmbiguousError
    try:
        with db.conn() as c:
            tmpl = resolve_template(ref, c)
    except TemplateNotFoundError as e:
        raise ValueError(str(e)) from e
    except TemplateAmbiguousError as e:
        raise ValueError(str(e)) from e
    result = dict(tmpl)
    result["items"] = json.loads(result.get("items_json") or "[]")
    return result


def tool_add_template(
    db: Any,
    name: str,
    items: list[dict],
    description: str | None = None,
    notes: str | None = None,
    handle: str | None = None,
) -> dict:
    """
    Add a meal template.
    items: list of {food_handle, grams} — reference amounts only.
    Templates are never auto-expanded when logging. Use as quick reference.
    """
    from mcp_common.db import generate_handle
    with db.conn() as c:
        existing = {r[0] for r in c.execute("SELECT handle FROM meal_templates").fetchall()}
    final_handle = handle or generate_handle(name, existing)

    # Compute estimated macros from items
    cal_est = 0.0
    prot_est = 0.0
    with db.conn() as c:
        for item in items:
            fh = item.get("food_handle", "")
            grams = item.get("grams", 0)
            food_row = c.execute(
                "SELECT calories, protein_g, amount_g FROM custom_foods WHERE handle = ?", (fh,)
            ).fetchone()
            if food_row and food_row["amount_g"]:
                scale = grams / food_row["amount_g"]
                cal_est += (food_row["calories"] or 0) * scale
                prot_est += (food_row["protein_g"] or 0) * scale

    tid = str(uuid.uuid4())
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """INSERT INTO meal_templates
               (id, handle, name, description, items_json, calories_est,
                protein_g_est, notes, archived, created_at)
               VALUES (?,?,?,?,?,?,?,?,0,?)""",
            (tid, final_handle, name, description,
             json.dumps(items), round(cal_est, 1) or None,
             round(prot_est, 1) or None, notes, now),
        )
    return {
        "id": tid, "handle": final_handle, "name": name,
        "calories_est": round(cal_est, 1), "protein_g_est": round(prot_est, 1),
        "summary": f"Added template '{name}' (~{round(cal_est)} cal / {round(prot_est)}g protein).",
    }


def tool_update_template(
    db: Any,
    ref: str,
    name: str | None = None,
    description: str | None = None,
    items: list[dict] | None = None,
    notes: str | None = None,
    archived: bool | None = None,
) -> dict:
    """Update a meal template. ref: handle, name, or UUID."""
    from .db import resolve_template, TemplateNotFoundError, TemplateAmbiguousError
    try:
        with db.conn() as c:
            tmpl = resolve_template(ref, c)
    except TemplateNotFoundError as e:
        raise ValueError(str(e)) from e
    except TemplateAmbiguousError as e:
        raise ValueError(str(e)) from e

    updates: dict = {}
    if name is not None:
        updates["name"] = name
    if description is not None:
        updates["description"] = description
    if items is not None:
        updates["items_json"] = json.dumps(items)
    if notes is not None:
        updates["notes"] = notes
    if archived is not None:
        updates["archived"] = 1 if archived else 0
    if not updates:
        raise ValueError("No fields to update.")

    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE meal_templates SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [tmpl["id"]])
    return {"id": tmpl["id"], "handle": tmpl["handle"],
            "updated_fields": list(updates.keys()),
            "summary": f"Updated template '{tmpl['name']}'."}


def tool_delete_template(db: Any, ref: str, hard: bool = False) -> dict:
    """Delete a meal template. Soft delete by default."""
    from .db import resolve_template, TemplateNotFoundError, TemplateAmbiguousError
    try:
        with db.conn() as c:
            tmpl = resolve_template(ref, c)
    except TemplateNotFoundError as e:
        raise ValueError(str(e)) from e
    except TemplateAmbiguousError as e:
        raise ValueError(str(e)) from e

    if hard:
        with db.conn() as c:
            c.execute("DELETE FROM meal_templates WHERE id = ?", (tmpl["id"],))
        return {"id": tmpl["id"], "summary": f"Permanently deleted template '{tmpl['name']}'."}
    else:
        with db.conn() as c:
            c.execute("UPDATE meal_templates SET archived = 1 WHERE id = ?", (tmpl["id"],))
        return {"id": tmpl["id"], "archived": True,
                "summary": f"Archived template '{tmpl['name']}'."}


# ---------------------------------------------------------------------------
# Daily targets
# ---------------------------------------------------------------------------

def tool_set_targets(
    db: Any,
    calories_low: float,
    calories_high: float,
    protein_g: float,
    effective_date: str | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    notes: str | None = None,
) -> dict:
    """
    Set daily macro targets. effective_date defaults to today.
    New targets take effect from effective_date forward.
    calories_low / calories_high: daily calorie range.
    protein_g: daily protein target in grams.
    """
    eff_date = effective_date or _today()
    tid = str(uuid.uuid4())
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """INSERT OR REPLACE INTO daily_targets
               (id, effective_date, calories_low, calories_high, protein_g,
                carbs_g, fat_g, notes, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (tid, eff_date, calories_low, calories_high, protein_g,
             carbs_g, fat_g, notes, now),
        )
    return {
        "effective_date": eff_date,
        "calories_low": calories_low, "calories_high": calories_high,
        "protein_g": protein_g,
        "summary": f"Targets set from {eff_date}: {calories_low}-{calories_high} cal, {protein_g}g protein.",
    }


def tool_get_targets(db: Any, target_date: str | None = None) -> dict:
    """
    Get targets effective on a date (default today).
    Returns the most recent targets whose effective_date <= target_date.
    Returns a first-run message if no targets have been set yet.
    """
    d = target_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with db.conn() as c:
        row = c.execute(
            "SELECT * FROM daily_targets WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
            (d,),
        ).fetchone()
    if not row:
        return {
            "targets": None,
            "date": d,
            "date_basis": "UTC",
            "summary": "No nutrition targets set. Use set_targets(...) to configure your daily goals.",
        }
    result = dict(row)
    result["date_basis"] = "UTC"
    return result


def tool_list_targets(db: Any) -> dict:
    """List all target configurations, newest first."""
    with db.conn() as c:
        rows = c.execute("SELECT * FROM daily_targets ORDER BY effective_date DESC").fetchall()
    return {"targets": [dict(r) for r in rows], "count": len(rows),
            "summary": f"{len(rows)} target configuration(s)."}


# ---------------------------------------------------------------------------
# Meal log
# ---------------------------------------------------------------------------

def tool_log_meal(
    db: Any,
    date: str,
    meal_label: str,
    food: str | None = None,
    amount_g: float | None = None,
    amount_ml: float | None = None,
    calories: float | None = None,
    protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    sodium_mg: float | None = None,
    source: str = "tracked",
    notes: str | None = None,
    inventory_item: str | None = None,
    from_inventory: bool = True,
    shared_food_ref: str | None = None,
    shared_db: Any = None,
) -> dict:
    """
    Log a meal entry. Each food item is a separate log entry.

    For tracked items: provide food (handle/name/UUID) and amount_g or amount_ml.
      Macros are computed automatically from the food guide.
    For shared catalog items: provide shared_food_ref (UUID from find_food() or
      get_shared_food()) and amount_g. Macros are scaled from the current revision
      and snapshotted at log time — future revisions do not change this log entry.
    For estimated items: provide food=None, estimated calories/protein_g,
      source='estimated', and a note explaining the assumption.
      Example: 'Musashi hibachi, chicken+shrimp+veggies, ~900 cal / 55g protein'
    For untracked items: provide food=None, source='untracked', notes='what you ate'.
      Macros logged as 0 — day shows as incomplete rather than missing.

    inventory_item: explicit inventory item ref to deduct from.
    from_inventory: set False if eating out or food not from stock (default True).
      When True and source='tracked', automatically decrements from the best matching
      inventory item (opened before sealed, earliest use_by, oldest). If no items
      exist for this food, logs normally with no inventory change.

    shared_food_ref: UUID of a shared catalog entry (from find_food()). When provided,
      macros are scaled from the shared entry's current revision and stored as a
      snapshot. The personal food (food=) and shared_food_ref are mutually exclusive
      unless you want to link both.

    date: YYYY-MM-DD
    meal_label: breakfast | lunch | dinner | snack | other
    """
    meal_label = meal_label.lower()
    if meal_label not in VALID_MEAL_LABELS:
        raise ValueError(f"Invalid meal_label '{meal_label}'. Valid: {sorted(VALID_MEAL_LABELS)}")
    source = source.lower()
    if source not in VALID_SOURCES:
        raise ValueError(f"Invalid source '{source}'. Valid: {sorted(VALID_SOURCES)}")
    if source in ("estimated", "untracked") and not notes:
        raise ValueError(f"source='{source}' requires notes explaining what was eaten / how macros were estimated.")

    food_id = None
    computed_cal = calories
    computed_prot = protein_g
    computed_carbs = carbs_g
    computed_fat = fat_g
    computed_sodium = sodium_mg
    food_row = None

    # Shared food catalog reference — resolve macros from current revision
    shared_food_id_snap: str | None = None
    shared_revision_id_snap: str | None = None
    snap_name: str | None = None
    snap_calories: float | None = None
    snap_protein_g: float | None = None
    snap_carbs_g: float | None = None
    snap_fat_g: float | None = None
    snap_sodium_mg: float | None = None

    if shared_food_ref and shared_db is not None:
        with shared_db.conn() as sc:
            sf = sc.execute(
                "SELECT * FROM shared_foods WHERE id=? AND hidden=0",
                (shared_food_ref,),
            ).fetchone()
            if not sf:
                raise ValueError(f"Shared food '{shared_food_ref}' not found.")
            sf = dict(sf)
            rev = _current_revision(shared_food_ref, sc)
            if not rev:
                raise ValueError(f"Shared food '{shared_food_ref}' has no visible revisions.")

        scaled = _scale_macros_shared(rev, amount_g, amount_ml)
        shared_food_id_snap = sf["id"]
        shared_revision_id_snap = rev["id"]
        snap_name = sf["name"]
        snap_calories = scaled["calories"]
        snap_protein_g = scaled["protein_g"]
        snap_carbs_g = scaled.get("carbs_g")
        snap_fat_g = scaled.get("fat_g")
        snap_sodium_mg = rev.get("sodium_mg_per_serving")  # not scaled — stored as-is for now

        # Use snapshots as computed macros if not already set by personal food
        if computed_cal is None:
            computed_cal = snap_calories
        if computed_prot is None:
            computed_prot = snap_protein_g
        if computed_carbs is None:
            computed_carbs = snap_carbs_g
        if computed_fat is None:
            computed_fat = snap_fat_g

    if food:
        from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
        try:
            with db.conn() as c:
                food_row = resolve_food(food, c)
        except FoodNotFoundError as e:
            raise ValueError(str(e)) from e
        except FoodAmbiguousError as e:
            raise ValueError(str(e)) from e

        food_id = food_row["id"]
        # Compute macros from food guide if not explicitly provided
        if calories is None or protein_g is None:
            scaled = _compute_scaled(food_row, amount_g, amount_ml)
            computed_cal = calories if calories is not None else scaled["calories"]
            computed_prot = protein_g if protein_g is not None else scaled["protein_g"]
            if carbs_g is None:
                computed_carbs = scaled["carbs_g"]
            if fat_g is None:
                computed_fat = scaled["fat_g"]
            if sodium_mg is None:
                computed_sodium = scaled.get("sodium_mg")

    eid = str(uuid.uuid4())
    now = _now_iso()

    # Inventory integration
    inventory_change = None
    inv_item_to_update = None

    if food_id and source == "tracked" and from_inventory and amount_g is not None:
        with db.conn() as c:
            if inventory_item:
                # Explicit item requested
                try:
                    inv_item_to_update = _resolve_inventory_item(inventory_item, c)
                    # Verify food matches if food_id is set
                    if (inv_item_to_update.get("food_id") and
                            inv_item_to_update["food_id"] != food_id):
                        raise ValueError(
                            f"Inventory item '{inventory_item}' is linked to a different food."
                        )
                except Exception:
                    raise
            else:
                # Auto-pick: opened before sealed, earliest use_by, oldest
                row = c.execute(
                    """SELECT * FROM inventory_items
                       WHERE food_id=? AND status IN ('opened','sealed')
                       AND grams_on_hand > 0 AND archived=0
                       ORDER BY
                         CASE status WHEN 'opened' THEN 0 ELSE 1 END,
                         use_by ASC NULLS LAST,
                         created_at ASC
                       LIMIT 1""",
                    (food_id,),
                ).fetchone()
                if row:
                    inv_item_to_update = dict(row)

    if inv_item_to_update:
        old_grams = inv_item_to_update.get("grams_on_hand") or 0.0
        deduct = amount_g
        new_grams = max(0.0, old_grams - deduct)
        new_status = inv_item_to_update["status"]
        shortfall = None
        if deduct > old_grams:
            shortfall = f"Only {old_grams}g was on hand; logged {deduct}g but inventory set to 0."
            new_status = "done"
        elif new_grams == 0:
            new_status = "done"

        with db.conn() as c:
            # Atomic: meal insert + inventory decrement + movement — all in one connection
            c.execute(
                """INSERT INTO meal_log
                   (id, date, meal_label, food_id, amount_g, amount_ml,
                    calories, protein_g, carbs_g, fat_g, sodium_mg,
                    source, notes, created_at,
                    shared_food_id, shared_revision_id,
                    snap_name, snap_calories, snap_protein_g, snap_carbs_g,
                    snap_fat_g, snap_sodium_mg)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (eid, date, meal_label, food_id,
                 amount_g, amount_ml,
                 computed_cal, computed_prot, computed_carbs, computed_fat, computed_sodium,
                 source, notes, now,
                 shared_food_id_snap, shared_revision_id_snap,
                 snap_name, snap_calories, snap_protein_g, snap_carbs_g,
                 snap_fat_g, snap_sodium_mg),
            )
            c.execute(
                """UPDATE inventory_items
                   SET grams_on_hand=?, status=?, updated_at=? WHERE id=?""",
                (new_grams, new_status, now, inv_item_to_update["id"]),
            )
            mid = str(uuid.uuid4())
            c.execute(
                """INSERT INTO inventory_movements
                   (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (mid, inv_item_to_update["id"], -deduct, "meal",
                 eid, inv_item_to_update["status"], new_status, now),
            )

        inventory_change = {
            "item_handle": inv_item_to_update["handle"],
            "item_name": inv_item_to_update["name"],
            "grams_before": old_grams,
            "grams_after": new_grams,
            "status_after": new_status,
        }
        if shortfall:
            inventory_change["shortfall_warning"] = shortfall
    else:
        with db.conn() as c:
            c.execute(
                """INSERT INTO meal_log
                   (id, date, meal_label, food_id, amount_g, amount_ml,
                    calories, protein_g, carbs_g, fat_g, sodium_mg,
                    source, notes, created_at,
                    shared_food_id, shared_revision_id,
                    snap_name, snap_calories, snap_protein_g, snap_carbs_g,
                    snap_fat_g, snap_sodium_mg)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (eid, date, meal_label, food_id,
                 amount_g, amount_ml,
                 computed_cal, computed_prot, computed_carbs, computed_fat, computed_sodium,
                 source, notes, now,
                 shared_food_id_snap, shared_revision_id_snap,
                 snap_name, snap_calories, snap_protein_g, snap_carbs_g,
                 snap_fat_g, snap_sodium_mg),
            )

    food_name = snap_name if snap_name else (food_row["name"] if food_id else "untracked entry")
    result = {
        "entry_id":  eid,
        "date":      date,
        "meal_label": meal_label,
        "food":      food_name,
        "calories":  computed_cal,
        "protein_g": computed_prot,
        "sodium_mg": computed_sodium,
        "source":    source,
        "summary": (
            f"Logged {food_name} ({meal_label}) — "
            f"{computed_cal or '?'} cal / {computed_prot or '?'}g protein"
            + (f" / {round(computed_sodium)}mg sodium" if computed_sodium else "")
            + "."
            + (f" [{source}]" if source != "tracked" else "")
        ),
    }
    if inventory_change:
        result["inventory_change"] = inventory_change
    return result


def tool_list_meals(
    db: Any,
    date: str | None = None,
    limit: int = 30,
) -> dict:
    """
    List meal log entries, newest first.
    date: YYYY-MM-DD to filter to a single day.
    """
    limit = min(max(1, limit), 200)
    with db.conn() as c:
        if date:
            rows = c.execute(
                """SELECT ml.*, cf.name AS food_name, cf.handle AS food_handle
                   FROM meal_log ml
                   LEFT JOIN custom_foods cf ON ml.food_id = cf.id
                   WHERE ml.date = ?
                   ORDER BY ml.created_at""",
                (date,),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT ml.*, cf.name AS food_name, cf.handle AS food_handle
                   FROM meal_log ml
                   LEFT JOIN custom_foods cf ON ml.food_id = cf.id
                   ORDER BY ml.date DESC, ml.created_at DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
    return {
        "entries": [dict(r) for r in rows],
        "count": len(rows),
        "summary": f"{len(rows)} entry/entries.",
    }


def tool_get_meal(db: Any, meal_id: str) -> dict:
    """Get a single meal log entry by id."""
    with db.conn() as c:
        row = c.execute(
            """SELECT ml.*, cf.name AS food_name, cf.handle AS food_handle
               FROM meal_log ml
               LEFT JOIN custom_foods cf ON ml.food_id = cf.id
               WHERE ml.id = ?""",
            (meal_id,),
        ).fetchone()
    if not row:
        raise ValueError(f"Meal entry '{meal_id}' not found.")
    return dict(row)


def tool_update_meal(
    db: Any,
    meal_id: str,
    amount_g: float | None = None,
    amount_ml: float | None = None,
    calories: float | None = None,
    protein_g: float | None = None,
    notes: str | None = None,
    source: str | None = None,
) -> dict:
    """
    Correct a meal log entry. Recalculates macros if amount changes.
    If amount_g changes and the meal has an inventory movement, adjusts the
    linked inventory item by the difference.
    meal_id: from list_meals() or get_meal().
    """
    with db.conn() as c:
        row = c.execute("SELECT * FROM meal_log WHERE id = ?", (meal_id,)).fetchone()
    if not row:
        raise ValueError(f"Meal entry '{meal_id}' not found.")
    entry = dict(row)

    updates: dict = {}
    if amount_g is not None:
        updates["amount_g"] = amount_g
    if amount_ml is not None:
        updates["amount_ml"] = amount_ml
    if calories is not None:
        updates["calories"] = calories
    if protein_g is not None:
        updates["protein_g"] = protein_g
    if notes is not None:
        updates["notes"] = notes
    if source is not None:
        if source not in VALID_SOURCES:
            raise ValueError(f"Invalid source '{source}'.")
        updates["source"] = source

    # Recompute macros if amount changed and food is in guide
    if entry.get("food_id") and (amount_g is not None or amount_ml is not None):
        with db.conn() as c:
            food_row = c.execute("SELECT * FROM custom_foods WHERE id = ?",
                                 (entry["food_id"],)).fetchone()
        if food_row:
            new_g = amount_g if amount_g is not None else entry.get("amount_g")
            new_ml = amount_ml if amount_ml is not None else entry.get("amount_ml")
            scaled = _compute_scaled(dict(food_row), new_g, new_ml)
            if calories is None and scaled["calories"]:
                updates["calories"] = scaled["calories"]
            if protein_g is None and scaled["protein_g"]:
                updates["protein_g"] = scaled["protein_g"]

    if not updates:
        raise ValueError("No fields to update.")
    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE meal_log SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [meal_id])

    # Apply inventory adjustment if amount_g changed
    inventory_note = None
    if amount_g is not None and entry.get("food_id"):
        old_amount = entry.get("amount_g") or 0.0
        new_amount = amount_g
        delta = new_amount - old_amount  # positive = ate more, negative = ate less

        with db.conn() as c:
            mv = c.execute(
                "SELECT * FROM inventory_movements WHERE meal_id=? AND reason='meal' LIMIT 1",
                (meal_id,),
            ).fetchone()

        if mv:
            mv = dict(mv)
            with db.conn() as c:
                inv_item = c.execute(
                    "SELECT * FROM inventory_items WHERE id=?", (mv["item_id"],)
                ).fetchone()
            if inv_item:
                inv_item = dict(inv_item)
                if not inv_item.get("archived"):
                    old_grams = inv_item.get("grams_on_hand") or 0.0
                    new_grams = max(0.0, old_grams - delta)  # delta>0 means deduct more
                    new_status = inv_item["status"]
                    if new_grams == 0 and new_status != "done":
                        new_status = "done"
                    elif new_grams > 0 and new_status == "done":
                        new_status = "opened"
                    now = _now_iso()
                    with db.conn() as c:
                        c.execute(
                            "UPDATE inventory_items SET grams_on_hand=?, status=?, updated_at=? WHERE id=?",
                            (new_grams, new_status, now, inv_item["id"]),
                        )
                        adj_id = str(uuid.uuid4())
                        c.execute(
                            """INSERT INTO inventory_movements
                               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (adj_id, inv_item["id"], -delta, "meal", meal_id,
                             inv_item["status"], new_status, now),
                        )
                    inventory_note = (
                        f"Inventory '{inv_item['handle']}' adjusted: "
                        f"{old_grams}g → {new_grams}g."
                    )
                else:
                    inventory_note = (
                        "Inventory item was archived — skipped inventory reversal."
                    )
            else:
                inventory_note = "Linked inventory item no longer exists — skipped."

    result = {"meal_id": meal_id, "updated_fields": list(updates.keys()),
              "summary": "Meal entry updated."}
    if inventory_note:
        result["inventory_note"] = inventory_note
    return result


def tool_delete_meal(db: Any, meal_id: str) -> dict:
    """
    Permanently delete a meal log entry.
    Reverses any inventory movements associated with this meal.
    """
    with db.conn() as c:
        row = c.execute("SELECT meal_label, date FROM meal_log WHERE id = ?", (meal_id,)).fetchone()
        if not row:
            raise ValueError(f"Meal entry '{meal_id}' not found.")
        # Find inventory movements for this meal
        mvs = c.execute(
            "SELECT * FROM inventory_movements WHERE meal_id=? AND reason='meal'",
            (meal_id,),
        ).fetchall()
        c.execute("DELETE FROM meal_log WHERE id = ?", (meal_id,))

    reversal_notes = []
    now = _now_iso()
    for mv in mvs:
        mv = dict(mv)
        with db.conn() as c:
            inv_item = c.execute(
                "SELECT * FROM inventory_items WHERE id=?", (mv["item_id"],)
            ).fetchone()
        if not inv_item:
            reversal_notes.append(f"Item {mv['item_id'][:8]} no longer exists — skipped.")
            continue
        inv_item = dict(inv_item)
        if inv_item.get("archived"):
            reversal_notes.append(
                f"Item '{inv_item['handle']}' is archived — skipped reversal."
            )
            continue
        # Restore grams
        restore_g = abs(mv["delta_g"])
        old_grams = inv_item.get("grams_on_hand") or 0.0
        new_grams = old_grams + restore_g
        new_status = inv_item["status"]
        # If item was done by this movement, reopen it
        if mv.get("new_status") == "done" and new_grams > 0:
            new_status = "opened"
        with db.conn() as c:
            c.execute(
                "UPDATE inventory_items SET grams_on_hand=?, status=?, updated_at=? WHERE id=?",
                (new_grams, new_status, now, inv_item["id"]),
            )
            rev_id = str(uuid.uuid4())
            c.execute(
                """INSERT INTO inventory_movements
                   (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (rev_id, inv_item["id"], restore_g, "meal_reversal",
                 meal_id, inv_item["status"], new_status, now),
            )
        reversal_notes.append(
            f"Restored {restore_g}g to '{inv_item['handle']}' ({old_grams}g → {new_grams}g)."
        )

    result = {
        "meal_id": meal_id,
        "summary": f"Deleted {row['meal_label']} entry from {row['date']}.",
    }
    if reversal_notes:
        result["inventory_reversals"] = reversal_notes
    return result


def tool_daily_summary(db: Any, summary_date: str | None = None) -> dict:
    """
    Daily macro summary: totals vs targets, per-meal breakdown,
    flags estimated/untracked entries, shows remaining macros.
    summary_date: YYYY-MM-DD (default today).
    """
    d = summary_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with db.conn() as c:
        entries = c.execute(
            """SELECT ml.*, cf.name AS food_name
               FROM meal_log ml
               LEFT JOIN custom_foods cf ON ml.food_id = cf.id
               WHERE ml.date = ?
               ORDER BY ml.created_at""",
            (d,),
        ).fetchall()
        targets_row = c.execute(
            "SELECT * FROM daily_targets WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
            (d,),
        ).fetchone()

    entries = [dict(e) for e in entries]
    targets = dict(targets_row) if targets_row else None

    total_cal = sum((e.get("calories") or 0) for e in entries)
    total_prot = sum((e.get("protein_g") or 0) for e in entries)
    total_sodium = sum((e.get("sodium_mg") or 0) for e in entries)
    sodium_known = any(e.get("sodium_mg") is not None for e in entries)
    has_estimated = any(e.get("source") == "estimated" for e in entries)
    has_untracked = any(e.get("source") == "untracked" for e in entries)

    flags = []
    if has_estimated:
        flags.append("Some entries are estimated — macros are approximate.")
    if has_untracked:
        flags.append("Some entries are untracked — day totals are incomplete.")

    # Group by meal label
    by_meal: dict[str, list] = {}
    for e in entries:
        by_meal.setdefault(e["meal_label"], []).append({
            "food": e.get("food_name") or "untracked",
            "amount_g": e.get("amount_g"),
            "calories": e.get("calories"),
            "protein_g": e.get("protein_g"),
            "source": e.get("source"),
            "notes": e.get("notes"),
        })

    remaining = None
    if targets:
        remaining = {
            "calories_low": round(targets["calories_low"] - total_cal, 1),
            "calories_high": round(targets["calories_high"] - total_cal, 1),
            "protein_g": round(targets["protein_g"] - total_prot, 1),
        }
        if remaining["protein_g"] <= 0:
            flags.append(f"Protein target hit ({round(total_prot)}g / {targets['protein_g']}g).")
        if remaining["calories_low"] <= 0:
            flags.append(f"Calorie target reached ({round(total_cal)} cal).")
    else:
        flags.append("No nutrition targets set. Use set_targets(...) to configure your daily goals.")

    sodium_flag = None
    if sodium_known and total_sodium > 2300:
        sodium_flag = f"High sodium day: {round(total_sodium)}mg (>2300mg). This can cause 1-3 lb water retention on the scale tomorrow."
        flags.append(sodium_flag)

    return {
        "date": d,
        "date_basis": "UTC",
        "totals": {
            "calories":  round(total_cal, 1),
            "protein_g": round(total_prot, 1),
            "sodium_mg": round(total_sodium, 1) if sodium_known else None,
        },
        "targets": targets,
        "remaining": remaining,
        "meals": by_meal,
        "entry_count": len(entries),
        "flags": flags,
        "summary": (
            f"{d}: {round(total_cal)} cal / {round(total_prot)}g protein logged."
            + (f" {remaining['protein_g']}g protein remaining." if remaining and remaining["protein_g"] > 0 else "")
            + (f" {len(flags)} flag(s)." if flags else "")
        ),
    }


def tool_log_range_summary(
    db: Any,
    start_date: str,
    end_date: str | None = None,
) -> dict:
    """
    Multi-day macro summary from start_date to end_date (default today).
    Shows daily totals, averages, and days with untracked entries.
    """
    end = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with db.conn() as c:
        rows = c.execute(
            """SELECT date,
               SUM(calories) AS total_cal,
               SUM(protein_g) AS total_prot,
               MAX(CASE WHEN source='untracked' THEN 1 ELSE 0 END) AS has_untracked,
               MAX(CASE WHEN source='estimated' THEN 1 ELSE 0 END) AS has_estimated
               FROM meal_log
               WHERE date >= ? AND date <= ?
               GROUP BY date ORDER BY date""",
            (start_date, end),
        ).fetchall()
        targets_row = c.execute(
            "SELECT * FROM daily_targets WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
            (end,),
        ).fetchone()

    days = [dict(r) for r in rows]
    targets = dict(targets_row) if targets_row else None

    if days:
        avg_cal = round(sum(d["total_cal"] or 0 for d in days) / len(days), 1)
        avg_prot = round(sum(d["total_prot"] or 0 for d in days) / len(days), 1)
    else:
        avg_cal = avg_prot = 0

    return {
        "start_date": start_date,
        "end_date": end,
        "date_basis": "UTC",
        "days_logged": len(days),
        "daily_data": days,
        "averages": {"calories": avg_cal, "protein_g": avg_prot},
        "targets": targets,
        "summary": (
            f"{len(days)} day(s) logged from {start_date} to {end}. "
            f"Avg: {avg_cal} cal / {avg_prot}g protein/day."
        ),
    }


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

def tool_macro_trend(db: Any, days: int = 14) -> dict:
    """
    Rolling macro averages vs targets for the last N days.
    Flags days with untracked entries so you know when averages are unreliable.
    days: lookback window (default 14, max 90).
    """
    days = min(max(3, days), 90)
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with db.conn() as c:
        rows = c.execute(
            """SELECT date,
               SUM(calories) AS total_cal,
               SUM(protein_g) AS total_prot,
               MAX(CASE WHEN source='untracked' THEN 1 ELSE 0 END) AS has_untracked
               FROM meal_log WHERE date >= ? AND date <= ?
               GROUP BY date ORDER BY date""",
            (cutoff, today),
        ).fetchall()
        targets_row = c.execute(
            "SELECT * FROM daily_targets WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
            (today,),
        ).fetchone()

    data = [dict(r) for r in rows]
    targets = dict(targets_row) if targets_row else None

    reliable = [d for d in data if not d["has_untracked"]]
    avg_cal = round(sum(d["total_cal"] or 0 for d in reliable) / len(reliable), 1) if reliable else None
    avg_prot = round(sum(d["total_prot"] or 0 for d in reliable) / len(reliable), 1) if reliable else None

    flags = []
    untracked_days = sum(1 for d in data if d["has_untracked"])
    if untracked_days:
        flags.append(f"{untracked_days} day(s) with untracked entries — excluded from averages.")
    if targets and avg_prot and avg_prot < targets["protein_g"] * 0.9:
        flags.append(f"Average protein ({avg_prot}g) is >10% below target ({targets['protein_g']}g).")

    return {
        "days": days,
        "date_basis": "UTC",
        "days_logged": len(data),
        "daily_data": data,
        "averages_reliable_days_only": {
            "calories": avg_cal, "protein_g": avg_prot,
            "days_included": len(reliable),
        },
        "targets": targets,
        "flags": flags,
        "summary": (
            f"{len(data)} day(s) over {days}-day window. "
            f"Avg (reliable days): {avg_cal} cal / {avg_prot}g protein."
        ),
    }


# ---------------------------------------------------------------------------
# Barcode / external lookup tools
# ---------------------------------------------------------------------------

def tool_lookup_barcode(
    db: Any,
    code: str,
    usda_db_path: str,
    usda_api_key: str = "",
    auth_db: Any = None,
) -> dict:
    """
    Look up a food by barcode (UPC-A, EAN-13, or GTIN-14).
    Claude: read the barcode digits from the photo; pass the digits here.
    Returns candidates ranked: personal foods first, then USDA, then OFF.
    Shows per-serving and per-100g macros including sodium.
    Does NOT save anything — call save_food_from_lookup() with confirm=True to save.
    If a candidate is already in personal foods, already_saved=true is set.
    If nothing is found, read the nutrition label from a photo and use add_food().
    """
    from .lookup import lookup_barcode
    from .usda_importer import normalize_barcode

    gtin = normalize_barcode(code)
    if not gtin:
        return {"error": f"Invalid barcode '{code}' — expected 8-18 digit string."}

    candidates = lookup_barcode(code, db, usda_db_path, usda_api_key)
    if not candidates:
        return {
            "found": False,
            "barcode": gtin,
            "candidates": [],
            "hint": "No results found. Take a photo of the nutrition label and use add_food() to save it manually.",
        }
    return {"found": True, "barcode": gtin, "candidates": candidates, "count": len(candidates)}


def tool_search_foods_external(
    db: Any,
    query: str,
    usda_db_path: str,
    usda_api_key: str = "",
    brand: str | None = None,
    limit: int = 10,
    auth_db: Any = None,
) -> dict:
    """
    Search the USDA local database (and optionally USDA API) by food name and brand.
    Use this when you don't have a barcode — e.g. 'Greek yogurt' or 'Chobani plain'.
    Does NOT search personal foods (use search_foods() for that).
    Does NOT save anything — call save_food_from_lookup() with confirm=True to save.
    limit: max results (default 10, max 25).
    """
    from .lookup import search_external

    limit = min(max(1, limit), 25)
    candidates = search_external(query, db, usda_db_path, usda_api_key,
                                 brand=brand, limit=limit)
    return {
        "query": query,
        "brand": brand,
        "candidates": candidates,
        "count": len(candidates),
    }


def tool_save_food_from_lookup(
    db: Any,
    candidate: dict,
    confirm: bool = False,
    handle: str | None = None,
    food_group: str | None = None,
) -> dict:
    """
    Save a candidate from lookup_barcode() or search_foods_external() to the food guide.
    REQUIRED: confirm=True — never call without showing the candidate to the user first.
    Idempotent on barcode: if a food with the same GTIN-14 already exists, updates it
    rather than inserting a duplicate.
    candidate: a dict from lookup_barcode() or search_foods_external() candidates list.
    food_group: Protein | Carbs | Veggies | Extras (optional, fill in if known).
    """
    if not confirm:
        raise ValueError(
            "confirm=True is required. Show the candidate to the user and get explicit "
            "approval before saving. Never call save_food_from_lookup with confirm=False."
        )

    barcode = candidate.get("barcode")
    name = candidate.get("name") or "Unknown Food"
    brand = candidate.get("brand")
    source = candidate.get("source", "usda")
    serving_label = candidate.get("serving_label")
    serving_g = candidate.get("serving_size_g")
    external_id = candidate.get("external_id")
    fetched_at = candidate.get("fetched_at") or _now_iso()

    # Use per_serving macros as the reference serving (amount_g = serving_size_g)
    per_serving = candidate.get("per_serving") or {}
    per_100g    = candidate.get("per_100g") or {}

    # Prefer per_serving if serving_g available, else fall back to per_100g with 100g ref
    if per_serving and serving_g:
        calories  = per_serving.get("calories")
        protein_g = per_serving.get("protein_g")
        carbs_g   = per_serving.get("carbs_g")
        fat_g     = per_serving.get("fat_g")
        fiber_g   = per_serving.get("fiber_g")
        sugar_g   = per_serving.get("sugar_g")
        sodium_mg = per_serving.get("sodium_mg")
        ref_g     = serving_g
    else:
        calories  = per_100g.get("calories")
        protein_g = per_100g.get("protein_g")
        carbs_g   = per_100g.get("carbs_g")
        fat_g     = per_100g.get("fat_g")
        fiber_g   = per_100g.get("fiber_g")
        sugar_g   = per_100g.get("sugar_g")
        sodium_mg = per_100g.get("sodium_mg")
        ref_g     = 100.0

    if calories is None or protein_g is None:
        raise ValueError("Candidate is missing calories or protein_g — cannot save.")

    from .usda_importer import normalize_barcode

    gtin = normalize_barcode(barcode) if barcode else None

    # Idempotency: check for existing food with same barcode
    if gtin:
        with db.conn() as c:
            existing = c.execute(
                "SELECT id, handle, name FROM custom_foods WHERE barcode=? AND archived=0",
                (gtin,),
            ).fetchone()
        if existing:
            # Update the existing food with fresh data
            updates = {
                "brand": brand, "source": source, "serving_label": serving_label,
                "external_id": external_id, "fetched_at": fetched_at,
                "sodium_mg": sodium_mg, "carbs_g": carbs_g, "fat_g": fat_g,
                "fiber_g": fiber_g, "sugar_g": sugar_g,
            }
            sets_sql = ", ".join(f"{k}=?" for k in updates)
            with db.conn() as c:
                c.execute(
                    f"UPDATE custom_foods SET {sets_sql} WHERE id=?",
                    list(updates.values()) + [dict(existing)["id"]],
                )
            return {
                "action":  "updated",
                "id":      dict(existing)["id"],
                "handle":  dict(existing)["handle"],
                "name":    dict(existing)["name"],
                "barcode": gtin,
                "summary": f"Updated existing food '{dict(existing)['name']}' with fresh lookup data.",
            }

    # New food
    full_name = f"{brand} {name}".strip() if brand and brand.lower() not in name.lower() else name
    result = tool_add_food(
        db,
        name=full_name,
        calories=calories,
        protein_g=protein_g,
        food_group=food_group,
        amount_g=ref_g,
        carbs_g=carbs_g,
        fat_g=fat_g,
        fiber_g=fiber_g,
        sugar_g=sugar_g,
        sodium_mg=sodium_mg,
        barcode=barcode,
        brand=brand,
        source=source,
        serving_label=serving_label,
        external_id=external_id,
        fetched_at=fetched_at,
        handle=handle,
    )
    result["action"] = "created"
    return result


def tool_usda_status(db: Any, usda_db_path: str) -> dict:
    """
    Status of the local USDA Branded Foods database.
    Shows release name, row count, last check, last import, OFF cache size.
    Call this to verify the USDA database is built before using lookup_barcode().
    """
    from .usda_importer import get_usda_status
    return get_usda_status(usda_db_path)


def tool_export(db: Any) -> dict:
    """
    Full JSON export of all mealbook personal data.
    Use before migrations or as backup.
    """
    with db.conn() as c:
        foods = [dict(r) for r in c.execute("SELECT * FROM custom_foods").fetchall()]
        templates = [dict(r) for r in c.execute("SELECT * FROM meal_templates").fetchall()]
        targets = [dict(r) for r in c.execute("SELECT * FROM daily_targets").fetchall()]
        log_entries = [dict(r) for r in c.execute("SELECT * FROM meal_log").fetchall()]
        inv_items = [dict(r) for r in c.execute("SELECT * FROM inventory_items").fetchall()]
        inv_movements = [dict(r) for r in c.execute("SELECT * FROM inventory_movements").fetchall()]
        settings = [dict(r) for r in c.execute("SELECT * FROM user_settings").fetchall()]
    return {
        "export_date": _today(),
        "custom_foods": foods,
        "meal_templates": templates,
        "daily_targets": targets,
        "meal_log": log_entries,
        "inventory_items": inv_items,
        "inventory_movements": inv_movements,
        "user_settings": settings,
        "summary": (
            f"Exported {len(foods)} foods, {len(templates)} templates, "
            f"{len(log_entries)} log entries, {len(inv_items)} inventory items."
        ),
    }


# ---------------------------------------------------------------------------
# Timezone / user settings helpers
# ---------------------------------------------------------------------------

def _user_today(db: Any) -> str:
    """
    Return today's date in UTC (YYYY-MM-DD).

    All dates are stored and computed in UTC. Tool responses include
    'date_basis': 'UTC' so the agent can convert for display if needed.
    The user's local timezone is stored in user_settings for reference
    but does not affect internal date calculations.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _user_tz_note(db: Any) -> str | None:
    """
    Return a display note about date basis.
    Always UTC — kept for backward compatibility with callers.
    """
    return None


def tool_set_timezone(db: Any, timezone: str) -> dict:
    """
    Set your local timezone (IANA name, e.g. 'America/New_York').
    Store your local timezone (IANA name, e.g. 'America/New_York') for display purposes.
    All dates are stored and computed in UTC internally. This timezone is returned in
    tool responses as 'user_timezone' so the agent can convert UTC dates for display
    (e.g. showing 'today' in your local time). It does not affect date calculations.
    """
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(timezone)
    except Exception:
        raise ValueError(
            f"Unknown timezone '{timezone}'. Use IANA format e.g. 'America/New_York'."
        )
    with db.conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO user_settings (key, value) VALUES ('timezone', ?)",
            (timezone,),
        )
    return {"timezone": timezone, "summary": f"Timezone set to {timezone}."}


def tool_get_settings(db: Any) -> dict:
    """Get all user settings. All dates in tool responses are UTC; set timezone for display conversion."""
    with db.conn() as c:
        rows = c.execute("SELECT key, value FROM user_settings").fetchall()
    settings = {r[0]: r[1] for r in rows}
    settings["date_basis"] = "UTC"
    return {"settings": settings}


# ---------------------------------------------------------------------------
# Inventory state machine helpers
# ---------------------------------------------------------------------------

_VALID_STATUSES = {"to_make", "sealed", "opened", "done", "discarded"}

_ALLOWED_TRANSITIONS = {
    "to_make":   {"sealed", "opened"},
    "sealed":    {"opened", "done", "discarded"},
    "opened":    {"done", "discarded"},
    "done":      {"opened", "sealed"},
    "discarded": {"opened", "sealed"},
}


def _check_transition(current: str, new: str) -> None:
    if new not in _ALLOWED_TRANSITIONS.get(current, set()):
        raise ValueError(
            f"Invalid status transition: {current} → {new}. "
            f"Allowed from {current}: {sorted(_ALLOWED_TRANSITIONS[current])}"
        )


def _resolve_inventory_item(ref: str, conn) -> dict:
    from mcp_common.db import EntityNotFoundError, EntityAmbiguousError
    ref_lower = ref.lower().strip()
    # 1. exact id
    row = conn.execute(
        "SELECT * FROM inventory_items WHERE id = ?", (ref,)
    ).fetchone()
    if row:
        return dict(row)
    # 2. exact handle
    row = conn.execute(
        "SELECT * FROM inventory_items WHERE lower(handle) = ?", (ref_lower,)
    ).fetchone()
    if row:
        return dict(row)
    # 3. exact name
    row = conn.execute(
        "SELECT * FROM inventory_items WHERE lower(name) = ?", (ref_lower,)
    ).fetchone()
    if row:
        return dict(row)
    # 4. prefix/substring
    rows = conn.execute(
        "SELECT * FROM inventory_items WHERE lower(name) LIKE ? OR lower(handle) LIKE ?",
        (f"%{ref_lower}%", f"%{ref_lower}%"),
    ).fetchall()
    rows = [dict(r) for r in rows]
    if len(rows) == 1:
        return rows[0]
    if len(rows) > 1:
        raise EntityAmbiguousError(
            ref, [{"handle": r["handle"], "name": r["name"]} for r in rows]
        )
    raise EntityNotFoundError(f"No inventory item found for '{ref}'.")


# ---------------------------------------------------------------------------
# Inventory CRUD tools
# ---------------------------------------------------------------------------

def tool_add_inventory_item(
    db: Any,
    food_or_name: str,
    grams: float | None = None,
    status: str = "sealed",
    use_by: str | None = None,
    acquired_date: str | None = None,
    notes: str | None = None,
    handle: str | None = None,
    recipe_ref: str | None = None,
) -> dict:
    """
    Add an item to inventory.
    food_or_name: food handle/name from your food guide, or a free-text name.
    grams: grams on hand (required for sealed/opened; omit for to_make).
    status: sealed (default) | opened | to_make.
    use_by: YYYY-MM-DD label date.
    acquired_date: YYYY-MM-DD (default today in your timezone).
    Convert package sizes to grams before calling (e.g. 20 oz = 567 g).
    Fresh produce should use status=opened with opened_days set on the food.
    Frozen/packaged goods: use status=sealed with the label use_by date.
    Shelf-life values are guidance, not food-safety guarantees.
    """
    if status not in _VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'. Valid: {sorted(_VALID_STATUSES)}")
    if status in ("sealed", "opened") and grams is None:
        raise ValueError(f"grams is required for status='{status}'.")

    today = _user_today(db)
    acq = acquired_date or today

    # Resolve food reference
    food_id = None
    resolved_name = food_or_name
    with db.conn() as c:
        from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
        try:
            food_row = resolve_food(food_or_name, c)
            food_id = food_row["id"]
            resolved_name = food_row["name"]
        except (FoodNotFoundError, FoodAmbiguousError):
            pass  # free-text name, food_id stays None

    # Auto-calculate use_by from opened_days if status=opened and no use_by given
    computed_use_by = use_by
    use_by_source = None
    if use_by:
        use_by_source = "label"
    if status == "opened" and food_id:
        with db.conn() as c:
            food_meta = c.execute(
                "SELECT opened_days FROM custom_foods WHERE id=?", (food_id,)
            ).fetchone()
        if food_meta and food_meta[0]:
            shelf_use_by = (
                date.fromisoformat(acq) + timedelta(days=food_meta[0])
            ).isoformat()
            if computed_use_by:
                if shelf_use_by < computed_use_by:
                    computed_use_by = shelf_use_by
                    use_by_source = "shelf_life"
                else:
                    use_by_source = "label"
            else:
                computed_use_by = shelf_use_by
                use_by_source = "shelf_life"

    # Generate handle
    from mcp_common.db import generate_handle
    with db.conn() as c:
        existing_handles = {r[0] for r in c.execute(
            "SELECT handle FROM inventory_items"
        ).fetchall()}
    final_handle = handle or generate_handle(resolved_name, existing_handles)

    iid = str(uuid.uuid4())
    now = _now_iso()
    opened_date = today if status == "opened" else None

    with db.conn() as c:
        c.execute(
            """INSERT INTO inventory_items
               (id, handle, food_id, name, status, grams_on_hand, initial_grams,
                acquired_date, opened_date, made_on, use_by, use_by_source,
                recipe_ref, notes, discard_reason, archived, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (iid, final_handle, food_id, resolved_name, status,
             grams, grams, acq, opened_date, None,
             computed_use_by, use_by_source, recipe_ref, notes, None, now, now),
        )
        # Write initial restock movement
        if grams is not None:
            mid = str(uuid.uuid4())
            c.execute(
                """INSERT INTO inventory_movements
                   (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (mid, iid, grams, "restock", None, None, status, now),
            )

    return {
        "id": iid, "handle": final_handle, "name": resolved_name,
        "status": status, "grams_on_hand": grams,
        "use_by": computed_use_by, "use_by_source": use_by_source,
        "summary": f"Added '{resolved_name}' ({final_handle}): {grams}g {status}."
                   + (f" Use by {computed_use_by}." if computed_use_by else ""),
    }


def tool_list_inventory(
    db: Any,
    status: str | None = None,
    food: str | None = None,
    expiring_within_days: int | None = None,
    include_done: bool = False,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    """
    List inventory items. readOnlyHint.
    status: filter by status (to_make|sealed|opened|done|discarded).
    expiring_within_days: show items expiring within N days.
    Default: active items only (excludes done/discarded/archived).
    Call use_first() when asked what to eat or what is about to expire.
    """
    limit = min(max(1, limit), 200)
    today = _user_today(db)

    where, params = [], []
    if not include_archived:
        where.append("archived = 0")
    if status:
        if status not in _VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Valid: {sorted(_VALID_STATUSES)}")
        where.append("status = ?")
        params.append(status)
    elif not include_done:
        where.append("status NOT IN ('done', 'discarded')")
    if food:
        from .db import resolve_food, FoodNotFoundError, FoodAmbiguousError
        try:
            with db.conn() as c:
                food_row = resolve_food(food, c)
            where.append("food_id = ?")
            params.append(food_row["id"])
        except (FoodNotFoundError, FoodAmbiguousError):
            pass
    if expiring_within_days is not None:
        cutoff = (date.fromisoformat(today) + timedelta(days=expiring_within_days)).isoformat()
        where.append("use_by IS NOT NULL AND use_by <= ?")
        params.append(cutoff)

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with db.conn() as c:
        rows = c.execute(
            f"SELECT * FROM inventory_items {where_sql} ORDER BY use_by ASC NULLS LAST, created_at ASC LIMIT ?",
            params + [limit],
        ).fetchall()

    items = [dict(r) for r in rows]
    return {
        "items": items,
        "count": len(items),
        "summary": f"{len(items)} inventory item(s).",
    }


def tool_get_inventory_item(db: Any, ref: str) -> dict:
    """Get full detail for an inventory item including movement history. readOnlyHint."""
    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)
        movements = c.execute(
            "SELECT * FROM inventory_movements WHERE item_id=? ORDER BY created_at",
            (item["id"],),
        ).fetchall()
    return {
        **item,
        "movements": [dict(m) for m in movements],
    }


def tool_update_inventory_item(
    db: Any,
    ref: str,
    name: str | None = None,
    grams_on_hand: float | None = None,
    use_by: str | None = None,
    notes: str | None = None,
    recipe_ref: str | None = None,
    archived: bool | None = None,
) -> dict:
    """
    Update editable fields of an inventory item.
    For status changes use open_item(), mark_done(), or discard_item().
    ref: handle, name, or UUID. Prefer handles.
    """
    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    updates: dict = {}
    if name is not None:
        updates["name"] = name
    if grams_on_hand is not None:
        updates["grams_on_hand"] = grams_on_hand
    if use_by is not None:
        updates["use_by"] = use_by
        updates["use_by_source"] = "manual"
    if notes is not None:
        updates["notes"] = notes
    if recipe_ref is not None:
        updates["recipe_ref"] = recipe_ref
    if archived is not None:
        updates["archived"] = 1 if archived else 0
    if not updates:
        raise ValueError("No fields to update.")

    updates["updated_at"] = _now_iso()
    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(
            f"UPDATE inventory_items SET {sets_sql} WHERE id = ?",
            list(updates.values()) + [item["id"]],
        )
    return {
        "id": item["id"], "handle": item["handle"],
        "updated_fields": list(updates.keys()),
        "summary": f"Updated inventory item '{item['name']}'.",
    }


def tool_delete_inventory_item(db: Any, ref: str) -> dict:
    """
    Soft delete (archive) an inventory item.
    Restore with update_inventory_item(ref, archived=False).
    ref: handle, name, or UUID. Prefer handles.
    """
    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            "UPDATE inventory_items SET archived=1, updated_at=? WHERE id=?",
            (now, item["id"]),
        )
    return {
        "id": item["id"], "handle": item["handle"], "archived": True,
        "summary": f"Archived inventory item '{item['name']}'.",
    }


# ---------------------------------------------------------------------------
# State transition tools
# ---------------------------------------------------------------------------

def tool_open_item(db: Any, ref: str, opened_date: str | None = None) -> dict:
    """
    Mark an item as opened. Sets opened_date (default today in your timezone).
    Recalculates use_by = min(label_use_by, opened_date + food.opened_days).
    If the food has no opened_days, keeps the existing use_by.
    Valid from: sealed, to_make.
    Shelf-life values are guidance, not food-safety guarantees.
    """
    today = _user_today(db)
    opened = opened_date or today

    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    _check_transition(item["status"], "opened")

    new_use_by = item.get("use_by")
    use_by_source = item.get("use_by_source")
    shelf_life_note = None

    if item.get("food_id"):
        with db.conn() as c:
            food_meta = c.execute(
                "SELECT opened_days FROM custom_foods WHERE id=?", (item["food_id"],)
            ).fetchone()
        if food_meta and food_meta[0]:
            shelf_use_by = (
                date.fromisoformat(opened) + timedelta(days=food_meta[0])
            ).isoformat()
            if new_use_by:
                if shelf_use_by < new_use_by:
                    new_use_by = shelf_use_by
                    use_by_source = "shelf_life"
                else:
                    use_by_source = "label"
            else:
                new_use_by = shelf_use_by
                use_by_source = "shelf_life"
        else:
            shelf_life_note = "No opened_days set for this food — keeping existing use_by."

    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """UPDATE inventory_items SET status='opened', opened_date=?,
               use_by=?, use_by_source=?, updated_at=? WHERE id=?""",
            (opened, new_use_by, use_by_source, now, item["id"]),
        )
        mid = str(uuid.uuid4())
        c.execute(
            """INSERT INTO inventory_movements
               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (mid, item["id"], 0.0, "adjust", None, item["status"], "opened", now),
        )

    result = {
        "id": item["id"], "handle": item["handle"], "name": item["name"],
        "status": "opened", "opened_date": opened,
        "use_by": new_use_by, "use_by_source": use_by_source,
        "summary": f"Opened '{item['name']}'."
                   + (f" Use by {new_use_by}." if new_use_by else ""),
    }
    if shelf_life_note:
        result["note"] = shelf_life_note
    return result


def tool_discard_item(db: Any, ref: str, reason: str) -> dict:
    """
    Mark an item as discarded with a reason.
    Writes a movement (delta_g = -grams_on_hand) for waste tracking.
    Ask the user before discarding — this affects waste tracking in inventory_summary.
    Valid from: sealed, opened.
    """
    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    _check_transition(item["status"], "discarded")

    grams = item.get("grams_on_hand") or 0.0
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """UPDATE inventory_items SET status='discarded', grams_on_hand=0,
               discard_reason=?, updated_at=? WHERE id=?""",
            (reason, now, item["id"]),
        )
        mid = str(uuid.uuid4())
        c.execute(
            """INSERT INTO inventory_movements
               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (mid, item["id"], -grams, "discard", None, item["status"], "discarded", now),
        )
    return {
        "id": item["id"], "handle": item["handle"], "name": item["name"],
        "status": "discarded", "grams_discarded": grams, "reason": reason,
        "summary": f"Discarded '{item['name']}' ({grams}g): {reason}.",
    }


def tool_mark_done(db: Any, ref: str) -> dict:
    """
    Mark an item as done (fully used). Sets grams_on_hand to 0.
    Use when a small remainder is negligible and not worth tracking.
    Valid from: sealed, opened.
    """
    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    _check_transition(item["status"], "done")

    grams = item.get("grams_on_hand") or 0.0
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """UPDATE inventory_items SET status='done', grams_on_hand=0,
               updated_at=? WHERE id=?""",
            (now, item["id"]),
        )
        if grams > 0:
            mid = str(uuid.uuid4())
            c.execute(
                """INSERT INTO inventory_movements
                   (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (mid, item["id"], -grams, "adjust", None, item["status"], "done", now),
            )
    return {
        "id": item["id"], "handle": item["handle"], "name": item["name"],
        "status": "done",
        "summary": f"Marked '{item['name']}' as done.",
    }


# ---------------------------------------------------------------------------
# use_first
# ---------------------------------------------------------------------------

def tool_use_first(
    db: Any,
    limit: int = 10,
    include_planned: bool = False,
    include_done: bool = False,
) -> dict:
    """
    Return items to use first, sorted by urgency.
    Order: overdue (past use_by) → soonest use_by → no use_by (opened before sealed, oldest first).
    Each row: name, handle, grams_on_hand, status, use_by, days_left, flag.
    flag: overdue | today | soon (≤7 days) | ok | no_date.
    Call this when asked what to eat, what is about to expire, or what needs to be used up.
    Shelf-life values are guidance, not food-safety guarantees.
    """
    today = _user_today(db)
    today_dt = date.fromisoformat(today)
    limit = min(max(1, limit), 100)

    statuses = ["sealed", "opened"]
    if include_planned:
        statuses.append("to_make")
    if include_done:
        statuses.append("done")

    placeholders = ",".join("?" * len(statuses))
    with db.conn() as c:
        rows = c.execute(
            f"""SELECT * FROM inventory_items
                WHERE status IN ({placeholders})
                AND (grams_on_hand > 0 OR grams_on_hand IS NULL)
                AND archived = 0
                ORDER BY
                  CASE WHEN use_by IS NULL THEN 1 ELSE 0 END,
                  use_by ASC,
                  CASE WHEN status='opened' THEN 0 ELSE 1 END,
                  created_at ASC""",
            statuses,
        ).fetchall()

    items = []
    for r in rows:
        item = dict(r)
        if item.get("use_by"):
            delta = (date.fromisoformat(item["use_by"]) - today_dt).days
            item["days_left"] = delta
            if delta < 0:
                item["flag"] = "overdue"
            elif delta == 0:
                item["flag"] = "today"
            elif delta <= 7:
                item["flag"] = "soon"
            else:
                item["flag"] = "ok"
        else:
            item["days_left"] = None
            item["flag"] = "no_date"
        items.append(item)

    tz_note = _user_tz_note(db)
    result = {"items": items[:limit], "today": today, "date_basis": "UTC"}
    if tz_note:
        result["tz_note"] = tz_note
    return result


# ---------------------------------------------------------------------------
# Adjust, make_batch, complete_to_make
# ---------------------------------------------------------------------------

def tool_adjust_inventory(
    db: Any,
    ref: str,
    delta_g: float | None = None,
    set_g: float | None = None,
    reason: str = "correction",
) -> dict:
    """
    Manual adjustment. Provide either delta_g (signed change) or set_g (new absolute value).
    reason: correction | restock | adjust. Writes a movement row.
    """
    if delta_g is None and set_g is None:
        raise ValueError("Provide either delta_g or set_g.")
    if delta_g is not None and set_g is not None:
        raise ValueError("Provide only one of delta_g or set_g, not both.")

    valid_reasons = {"correction", "restock", "adjust"}
    if reason not in valid_reasons:
        raise ValueError(f"Invalid reason '{reason}'. Valid: {sorted(valid_reasons)}")

    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    old_grams = item.get("grams_on_hand") or 0.0
    if set_g is not None:
        new_grams = set_g
        actual_delta = new_grams - old_grams
    else:
        actual_delta = delta_g
        new_grams = max(0.0, old_grams + delta_g)

    now = _now_iso()
    with db.conn() as c:
        c.execute(
            "UPDATE inventory_items SET grams_on_hand=?, updated_at=? WHERE id=?",
            (new_grams, now, item["id"]),
        )
        mid = str(uuid.uuid4())
        c.execute(
            """INSERT INTO inventory_movements
               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (mid, item["id"], actual_delta, reason, None, item["status"], item["status"], now),
        )
    return {
        "id": item["id"], "handle": item["handle"], "name": item["name"],
        "grams_before": old_grams, "grams_after": new_grams,
        "delta_g": actual_delta, "reason": reason,
        "summary": f"Adjusted '{item['name']}': {old_grams}g → {new_grams}g ({reason}).",
    }


def tool_make_batch(
    db: Any,
    name: str,
    total_grams: float,
    total_calories: float,
    total_protein_g: float,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    sodium_mg: float | None = None,
    made_on: str | None = None,
    recipe_ref: str | None = None,
    food_group: str | None = None,
) -> dict:
    """
    Create a batch-cooked food and stock it in one transaction.
    Computes per-100g macros from totals. Use when meal-prepping a large batch.
    total_grams: total weight of the cooked batch.
    total_calories/total_protein_g: total for the entire batch.
    made_on: YYYY-MM-DD (default today). use_by = made_on + food.opened_days if set.
    recipe_ref: optional cookbook recipe handle (Claude orchestrates separately).
    Shelf-life values are guidance, not food-safety guarantees.
    """
    today = _user_today(db)
    batch_date = made_on or today
    factor = total_grams / 100.0

    per_100g_cal = round(total_calories / factor, 1)
    per_100g_prot = round(total_protein_g / factor, 1)
    per_100g_carbs = round(carbs_g / factor, 1) if carbs_g is not None else None
    per_100g_fat = round(fat_g / factor, 1) if fat_g is not None else None
    per_100g_sodium = round(sodium_mg / factor, 1) if sodium_mg is not None else None

    now = _now_iso()
    fid = str(uuid.uuid4())
    iid = str(uuid.uuid4())
    mid = str(uuid.uuid4())

    from mcp_common.db import generate_handle
    with db.conn() as c:
        food_handles = {r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()}
        inv_handles = {r[0] for r in c.execute("SELECT handle FROM inventory_items").fetchall()}

    food_handle = generate_handle(name, food_handles)
    inv_handle = generate_handle(name, inv_handles)

    # Compute use_by from opened_days after food is created
    # (food created in same transaction — no opened_days yet unless we receive it)
    computed_use_by = None
    use_by_source = None

    with db.conn() as c:
        # Create the food
        c.execute(
            """INSERT INTO custom_foods
               (id, handle, name, aliases_json, food_group, amount_g, amount_ml,
                calories, protein_g, carbs_g, fat_g, sodium_mg,
                source, notes, archived, created_at)
               VALUES (?,?,?,?,?,100,NULL,?,?,?,?,?,'personal',?,0,?)""",
            (fid, food_handle, name, "[]", food_group,
             per_100g_cal, per_100g_prot, per_100g_carbs, per_100g_fat, per_100g_sodium,
             f"Batch cooked {batch_date}. Macros computed from total batch.", now),
        )
        # Create inventory item
        c.execute(
            """INSERT INTO inventory_items
               (id, handle, food_id, name, status, grams_on_hand, initial_grams,
                acquired_date, opened_date, made_on, use_by, use_by_source,
                recipe_ref, notes, discard_reason, archived, created_at, updated_at)
               VALUES (?,?,?,?,'opened',?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (iid, inv_handle, fid, name,
             total_grams, total_grams, batch_date, batch_date, batch_date,
             computed_use_by, use_by_source, recipe_ref,
             f"Batch cooked {batch_date}.", None, now, now),
        )
        # Movement
        c.execute(
            """INSERT INTO inventory_movements
               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (mid, iid, total_grams, "restock", None, None, "opened", now),
        )

    return {
        "food_id": fid, "food_handle": food_handle,
        "item_id": iid, "item_handle": inv_handle,
        "name": name, "total_grams": total_grams,
        "per_100g": {
            "calories": per_100g_cal, "protein_g": per_100g_prot,
            "carbs_g": per_100g_carbs, "fat_g": per_100g_fat,
        },
        "summary": (
            f"Created '{name}' food ({per_100g_cal} cal/{per_100g_prot}g prot per 100g) "
            f"and stocked {total_grams}g."
        ),
    }


def tool_complete_to_make(
    db: Any,
    ref: str,
    grams_made: float,
    made_on: str | None = None,
    total_calories: float | None = None,
    total_protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
) -> dict:
    """
    Complete a to_make item — stock it with actual grams.
    If the item has a food_id, uses that food's macros (no need for total macros).
    If no food_id: requires total_calories + total_protein_g to create a food.
    made_on: YYYY-MM-DD (default today).
    """
    today = _user_today(db)
    batch_date = made_on or today

    with db.conn() as c:
        item = _resolve_inventory_item(ref, c)

    if item["status"] != "to_make":
        raise ValueError(
            f"complete_to_make only applies to to_make items. '{item['name']}' is '{item['status']}'."
        )

    food_id = item.get("food_id")
    if not food_id:
        # Need macros to create a food
        if total_calories is None or total_protein_g is None:
            raise ValueError(
                "No food linked. Provide total_calories and total_protein_g to create a food."
            )
        from mcp_common.db import generate_handle
        fid = str(uuid.uuid4())
        factor = grams_made / 100.0
        with db.conn() as c:
            food_handles = {
                r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()
            }
        food_handle = generate_handle(item["name"], food_handles)
        now = _now_iso()
        with db.conn() as c:
            c.execute(
                """INSERT INTO custom_foods
                   (id, handle, name, aliases_json, amount_g,
                    calories, protein_g, carbs_g, fat_g,
                    source, notes, archived, created_at)
                   VALUES (?,?,?,?,100,?,?,?,?,'personal',?,0,?)""",
                (fid, food_handle, item["name"], "[]",
                 round(total_calories / factor, 1),
                 round(total_protein_g / factor, 1),
                 round(carbs_g / factor, 1) if carbs_g else None,
                 round(fat_g / factor, 1) if fat_g else None,
                 f"Created from complete_to_make {batch_date}.", now),
            )
        food_id = fid

    # Compute use_by from opened_days if set
    computed_use_by = None
    use_by_source = None
    with db.conn() as c:
        food_meta = c.execute(
            "SELECT opened_days FROM custom_foods WHERE id=?", (food_id,)
        ).fetchone()
    if food_meta and food_meta[0]:
        computed_use_by = (
            date.fromisoformat(batch_date) + timedelta(days=food_meta[0])
        ).isoformat()
        use_by_source = "shelf_life"

    now = _now_iso()
    mid = str(uuid.uuid4())
    with db.conn() as c:
        c.execute(
            """UPDATE inventory_items
               SET food_id=?, status='opened', grams_on_hand=?, initial_grams=?,
                   made_on=?, opened_date=?, use_by=?, use_by_source=?, updated_at=?
               WHERE id=?""",
            (food_id, grams_made, grams_made, batch_date, batch_date,
             computed_use_by, use_by_source, now, item["id"]),
        )
        c.execute(
            """INSERT INTO inventory_movements
               (id, item_id, delta_g, reason, meal_id, prev_status, new_status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (mid, item["id"], grams_made, "restock", None, "to_make", "opened", now),
        )

    return {
        "id": item["id"], "handle": item["handle"], "name": item["name"],
        "status": "opened", "grams_on_hand": grams_made,
        "food_id": food_id, "made_on": batch_date,
        "use_by": computed_use_by,
        "summary": f"Stocked '{item['name']}' with {grams_made}g.",
    }


def tool_inventory_summary(db: Any) -> dict:
    """
    Summary: counts by status, grams on hand per food group, overdue/expiring items,
    waste (discarded grams) over last 30 days. readOnlyHint.
    """
    today = _user_today(db)
    today_dt = date.fromisoformat(today)
    cutoff_30 = (today_dt - timedelta(days=30)).isoformat()
    soon_cutoff = (today_dt + timedelta(days=3)).isoformat()

    with db.conn() as c:
        status_rows = c.execute(
            """SELECT status, COUNT(*) as cnt, SUM(grams_on_hand) as total_g
               FROM inventory_items WHERE archived=0
               GROUP BY status""",
        ).fetchall()
        overdue = c.execute(
            """SELECT COUNT(*) FROM inventory_items
               WHERE archived=0 AND use_by < ? AND status IN ('sealed','opened')""",
            (today,),
        ).fetchone()[0]
        expiring_soon = c.execute(
            """SELECT COUNT(*) FROM inventory_items
               WHERE archived=0 AND use_by >= ? AND use_by <= ?
               AND status IN ('sealed','opened')""",
            (today, soon_cutoff),
        ).fetchone()[0]
        waste_30d = c.execute(
            """SELECT SUM(ABS(delta_g)) FROM inventory_movements
               WHERE reason='discard' AND created_at >= ?""",
            (cutoff_30,),
        ).fetchone()[0]
        total_items = c.execute(
            "SELECT COUNT(*) FROM inventory_items WHERE archived=0"
        ).fetchone()[0]

    by_status = {r[0]: {"count": r[1], "total_g": r[2]} for r in status_rows}

    return {
        "today": today,
        "date_basis": "UTC",
        "total_active": total_items,
        "by_status": by_status,
        "overdue_count": overdue,
        "expiring_in_3_days": expiring_soon,
        "waste_last_30d_g": waste_30d or 0.0,
        "summary": (
            f"{total_items} active inventory items. "
            f"{overdue} overdue. {expiring_soon} expiring in 3 days. "
            f"{waste_30d or 0:.0f}g discarded in last 30 days."
        ),
    }


# ---------------------------------------------------------------------------
# Shared food catalog helpers
# ---------------------------------------------------------------------------

def _normalize_barcode(raw: str | None) -> str | None:
    """Normalize barcode to GTIN-14 (14-digit, zero-padded). Returns None if invalid."""
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    # Strip leading zeros down to 12 (UPC-A), then pad to 14
    if len(digits) <= 14:
        return digits.zfill(14)
    return None  # too long — not a standard GTIN


def _current_revision(food_id: str, c: sqlite3.Connection) -> dict | None:
    """Return the most recent non-hidden revision for a food_id, or None."""
    row = c.execute(
        """SELECT * FROM shared_food_revisions
           WHERE food_id=? AND hidden=0
           ORDER BY revision_num DESC LIMIT 1""",
        (food_id,),
    ).fetchone()
    return dict(row) if row else None


def _revision_to_dict(rev: dict) -> dict:
    return {
        "revision_id":            rev["id"],
        "revision_num":           rev["revision_num"],
        "serving_g":              rev["serving_g"],
        "serving_ml":             rev["serving_ml"],
        "serving_label":          rev["serving_label"],
        "calories_per_serving":   rev["calories_per_serving"],
        "protein_g_per_serving":  rev["protein_g_per_serving"],
        "carbs_g_per_serving":    rev["carbs_g_per_serving"],
        "fat_g_per_serving":      rev["fat_g_per_serving"],
        "fiber_g_per_serving":    rev["fiber_g_per_serving"],
        "sugar_g_per_serving":    rev["sugar_g_per_serving"],
        "sodium_mg_per_serving":  rev["sodium_mg_per_serving"],
        "calories_per_100g":      rev["calories_per_100g"],
        "protein_g_per_100g":     rev["protein_g_per_100g"],
        "carbs_g_per_100g":       rev["carbs_g_per_100g"],
        "fat_g_per_100g":         rev["fat_g_per_100g"],
        "source":                 rev["source"],
        "source_ref":             rev["source_ref"],
        "label_text":             rev["label_text"],
        "submitted_by":           rev["submitted_by"],
        "label_verified":         rev["source"] == "label",
        "created_at":             rev["created_at"],
    }


def _food_to_candidate(food: dict, rev: dict, rank_boost: int = 0) -> dict:
    return {
        "kind":           food["kind"],
        "ref":            food["id"],
        "brand":          food["brand"],
        "name":           food["name"],
        "package_size":   food["package_size"],
        "barcode":        food["barcode"],
        "serving_g":      rev["serving_g"],
        "serving_ml":     rev["serving_ml"],
        "serving_label":  rev["serving_label"],
        "calories_per_serving":  rev["calories_per_serving"],
        "protein_g_per_serving": rev["protein_g_per_serving"],
        "carbs_g_per_100g":      rev["carbs_g_per_100g"],
        "protein_g_per_100g":    rev["protein_g_per_100g"],
        "calories_per_100g":     rev["calories_per_100g"],
        "source":         rev["source"],
        "label_verified": rev["source"] == "label",
        "submitted_by":   rev["submitted_by"],
        "revision_id":    rev["id"],
        "revision_num":   rev["revision_num"],
        "_rank":          rank_boost,
    }


def _scale_macros_shared(rev: dict, amount_g: float | None, amount_ml: float | None) -> dict:
    """Scale shared food revision macros to a given amount."""
    # Prefer per-100g if available; otherwise derive from per-serving
    if amount_g and rev.get("calories_per_100g") is not None:
        scale = amount_g / 100.0
        return {
            "calories":  (rev["calories_per_100g"] or 0) * scale,
            "protein_g": (rev["protein_g_per_100g"] or 0) * scale,
            "carbs_g":   (rev["carbs_g_per_100g"] or 0) * scale if rev.get("carbs_g_per_100g") is not None else None,
            "fat_g":     (rev["fat_g_per_100g"] or 0) * scale if rev.get("fat_g_per_100g") is not None else None,
        }
    if amount_g and rev.get("serving_g") and rev["serving_g"] > 0:
        scale = amount_g / rev["serving_g"]
    elif amount_ml and rev.get("serving_ml") and rev["serving_ml"] > 0:
        scale = amount_ml / rev["serving_ml"]
    else:
        scale = 1.0
    return {
        "calories":  (rev["calories_per_serving"] or 0) * scale,
        "protein_g": (rev["protein_g_per_serving"] or 0) * scale,
        "carbs_g":   (rev["carbs_g_per_serving"] or 0) * scale if rev.get("carbs_g_per_serving") is not None else None,
        "fat_g":     (rev["fat_g_per_serving"] or 0) * scale if rev.get("fat_g_per_serving") is not None else None,
    }


# ---------------------------------------------------------------------------
# find_food
# ---------------------------------------------------------------------------

def tool_find_food(
    db: Any,
    shared_db: Any,
    query: str,
    barcode: str | None = None,
    limit: int = 10,
) -> dict:
    """
    Search for a food by name or barcode. Returns a ranked candidate list.

    Lookup order:
      1. Personal foods (this user's private food guide, ranked by recency)
      2. Shared branded catalog (barcode-first, then FTS5 text search)
      3. Shared generic baseline (USDA staples)
      (Local USDA branded copy is searched as part of shared catalog; it is loaded
       by the USDA importer into shared_foods as GENERIC rows.)

    Returns up to `limit` candidates (max 10). Never saves anything.
    Does NOT auto-select a match — always show candidates and ask the user to
    confirm before logging a meal.

    Candidates include: kind, brand, name, serving, macros per 100g and per
    serving, evidence source, whether label-verified, and the submitter ID.

    If nothing is found, ask the user to read the nutrition label from a photo
    and call submit_branded_food(), or add a personal food with add_food().
    """
    limit = min(max(1, limit), 10)
    candidates: list[dict] = []

    barcode_norm = _normalize_barcode(barcode)
    query_lower = query.lower().strip()

    import re

    # --- 1. Personal foods ---
    with db.conn() as c:
        if barcode_norm:
            rows = c.execute(
                "SELECT * FROM custom_foods WHERE barcode=? AND archived=0 LIMIT ?",
                (barcode_norm, limit),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM custom_foods
                   WHERE archived=0 AND (
                     LOWER(name) LIKE ? OR LOWER(handle) LIKE ?
                     OR LOWER(brand) LIKE ?
                   )
                   ORDER BY created_at DESC LIMIT ?""",
                (f"%{query_lower}%", f"%{query_lower}%", f"%{query_lower}%", limit),
            ).fetchall()
        for row in rows:
            f = dict(row)
            candidates.append({
                "kind":           "PERSONAL",
                "ref":            f["id"],
                "brand":          f.get("brand"),
                "name":           f["name"],
                "package_size":   None,
                "barcode":        f.get("barcode"),
                "serving_g":      f.get("amount_g"),
                "serving_ml":     f.get("amount_ml"),
                "serving_label":  f.get("serving_label"),
                "calories_per_serving":  f["calories"],
                "protein_g_per_serving": f["protein_g"],
                "carbs_g_per_100g":      None,
                "protein_g_per_100g":    None,
                "calories_per_100g":     None,
                "source":         f.get("source", "personal"),
                "label_verified": f.get("source") == "label",
                "submitted_by":   None,
                "revision_id":    None,
                "revision_num":   None,
                "_rank":          10,  # personal always wins
            })

    # --- 2+3. Shared catalog ---
    with shared_db.conn() as c:
        # Check alias table first
        alias_food_id = None
        alias_row = c.execute(
            "SELECT food_id FROM food_aliases WHERE alias_text=? AND food_id != ''",
            (query_lower,),
        ).fetchone()
        if alias_row:
            alias_food_id = alias_row[0]

        shared_found: dict[str, dict] = {}  # food_id -> food row

        # Barcode lookup (highest confidence)
        if barcode_norm:
            rows = c.execute(
                "SELECT * FROM shared_foods WHERE barcode=? AND hidden=0",
                (barcode_norm,),
            ).fetchall()
            for row in rows:
                f = dict(row)
                rev = _current_revision(f["id"], c)
                if rev:
                    candidate = _food_to_candidate(f, rev, rank_boost=8)
                    if candidate["kind"] == "BRANDED":
                        candidate["_rank"] = 9
                    candidates.append(candidate)
                    shared_found[f["id"]] = f

        # Alias boost
        if alias_food_id and alias_food_id not in shared_found:
            row = c.execute(
                "SELECT * FROM shared_foods WHERE id=? AND hidden=0",
                (alias_food_id,),
            ).fetchone()
            if row:
                f = dict(row)
                rev = _current_revision(f["id"], c)
                if rev:
                    candidate = _food_to_candidate(f, rev, rank_boost=7)
                    candidates.append(candidate)
                    shared_found[f["id"]] = f

        # FTS5 text search
        if len(candidates) < limit:
            try:
                fts_rows = c.execute(
                    """SELECT sf.* FROM shared_foods sf
                       JOIN shared_food_fts fts ON fts.food_id = sf.id
                       WHERE shared_food_fts MATCH ? AND sf.hidden=0
                       ORDER BY rank LIMIT ?""",
                    (query, limit * 2),
                ).fetchall()
            except Exception:
                fts_rows = []

            for row in fts_rows:
                f = dict(row)
                if f["id"] in shared_found:
                    continue
                rev = _current_revision(f["id"], c)
                if not rev:
                    continue
                boost = 5 if f["kind"] == "BRANDED" else 4
                candidates.append(_food_to_candidate(f, rev, rank_boost=boost))
                shared_found[f["id"]] = f

        # Fallback: LIKE search if FTS finds nothing
        if not shared_found:
            fallback = c.execute(
                """SELECT * FROM shared_foods
                   WHERE hidden=0 AND (
                     LOWER(name) LIKE ? OR LOWER(brand) LIKE ?
                   )
                   LIMIT ?""",
                (f"%{query_lower}%", f"%{query_lower}%", limit),
            ).fetchall()
            for row in fallback:
                f = dict(row)
                if f["id"] in shared_found:
                    continue
                rev = _current_revision(f["id"], c)
                if not rev:
                    continue
                boost = 5 if f["kind"] == "BRANDED" else 4
                candidates.append(_food_to_candidate(f, rev, rank_boost=boost))
                shared_found[f["id"]] = f

    # Sort: personal first, then by rank desc, then by label_verified
    candidates.sort(key=lambda x: (-x["_rank"], -int(x["label_verified"] or 0)))
    # Remove internal rank key
    for c_ in candidates:
        c_.pop("_rank", None)

    candidates = candidates[:limit]

    if not candidates:
        return {
            "found": False,
            "candidates": [],
            "message": (
                "No matching food found. Options:\n"
                "1. If you have the nutrition label, read it from a photo and call "
                "submit_branded_food() to add it to the shared catalog.\n"
                "2. For a homemade or estimated item, call add_food() to add a personal food.\n"
                "3. Try a different search term."
            ),
        }

    return {
        "found": True,
        "candidates": candidates,
        "count": len(candidates),
        "message": (
            f"Found {len(candidates)} candidate(s). Show to user and ask which to use "
            "before logging. Prefer label-verified entries and the newest revision. "
            "If the nutrition label in the photo differs from the entry, "
            "submit a revision via submit_branded_food() instead of picking the old one."
        ),
    }


# ---------------------------------------------------------------------------
# get_shared_food
# ---------------------------------------------------------------------------

def tool_get_shared_food(
    shared_db: Any,
    ref: str,
) -> dict:
    """
    Get full details and revision history for a shared food entry.

    ref: shared_foods.id (UUID)

    Returns the current (newest non-hidden) revision, all revisions, and
    food identity fields. Use this to inspect evidence or verify a submission.
    """
    with shared_db.conn() as c:
        food = c.execute(
            "SELECT * FROM shared_foods WHERE id=? AND hidden=0",
            (ref,),
        ).fetchone()
        if not food:
            raise ValueError(f"Shared food '{ref}' not found.")
        food = dict(food)

        all_revisions = c.execute(
            """SELECT * FROM shared_food_revisions
               WHERE food_id=? ORDER BY revision_num ASC""",
            (ref,),
        ).fetchall()

    revisions = [_revision_to_dict(dict(r)) for r in all_revisions]
    current = next((r for r in reversed(revisions) if not all_revisions[revisions.index(r)].keys()), None)
    # Simpler: get current from non-hidden revisions
    visible = [r for r, raw in zip(revisions, all_revisions) if not dict(raw)["hidden"]]
    current_rev = visible[-1] if visible else None

    return {
        "id":           food["id"],
        "kind":         food["kind"],
        "brand":        food["brand"],
        "name":         food["name"],
        "barcode":      food["barcode"],
        "package_size": food["package_size"],
        "created_at":   food["created_at"],
        "current_revision": current_rev,
        "revisions":    revisions,
        "total_revisions": len(revisions),
    }


# ---------------------------------------------------------------------------
# submit_branded_food
# ---------------------------------------------------------------------------

def tool_submit_branded_food(
    shared_db: Any,
    submitted_by: int,
    submitter_login: str | None,
    name: str,
    brand: str | None = None,
    package_size: str | None = None,
    barcode: str | None = None,
    serving_g: float | None = None,
    serving_ml: float | None = None,
    serving_label: str | None = None,
    calories_per_serving: float = 0.0,
    protein_g_per_serving: float = 0.0,
    carbs_g_per_serving: float | None = None,
    fat_g_per_serving: float | None = None,
    fiber_g_per_serving: float | None = None,
    sugar_g_per_serving: float | None = None,
    sodium_mg_per_serving: float | None = None,
    calories_per_100g: float | None = None,
    protein_g_per_100g: float | None = None,
    carbs_g_per_100g: float | None = None,
    fat_g_per_100g: float | None = None,
    source: str = "label",
    source_ref: str | None = None,
    label_text: str | None = None,
    new: bool = False,
) -> dict:
    """
    Submit a branded food to the shared catalog, or add a revision if it exists.

    Call find_food() first. If a match exists and the macros differ from the
    label you are reading, submit a revision (omit new=True). If no match
    exists, this creates a new entry. If the macros match the existing entry
    exactly, the existing entry is returned as-is (idempotent, no new revision).

    Submitting to the shared catalog shows your GitHub username next to the
    entry. All allowed users can see who submitted it. Turn off automatic
    sharing with set_settings(share_branded_foods=False) — the food will stay
    personal instead.

    Rules:
    - NEVER submit homemade foods, estimated entries, or personal overrides.
    - NEVER invent macro values — only submit what a label or database states.
    - Only label-read macros (source='label') set label_verified=True.
    - source: label | manual (use 'off' or 'usda' only for importer calls)

    source: label (from a photo or physical label) | manual (typed from recall)
    source_ref: short description e.g. "nutrition label photo, 2026-12-16"
    label_text: transcription of the label for verification, e.g.
                "Serving 28g, Calories 130, Total Fat 5g, Protein 3g, ..."
    new: set True to force a new entry when possible-duplicate warning is shown.

    serving_g / serving_ml: reference serving size (at least one required).
    """
    if source not in ("label", "manual"):
        raise ValueError("source must be 'label' or 'manual' for user submissions.")
    if not serving_g and not serving_ml:
        raise ValueError("At least one of serving_g or serving_ml is required.")

    barcode_norm = _normalize_barcode(barcode)
    now = _now_iso()

    with shared_db.conn() as c:
        existing_food = None

        # 1. Barcode match
        if barcode_norm:
            row = c.execute(
                "SELECT * FROM shared_foods WHERE barcode=? AND hidden=0",
                (barcode_norm,),
            ).fetchone()
            if row:
                existing_food = dict(row)

        # 2. If no barcode match, try normalized brand+name+size
        if not existing_food and not new:
            name_norm = name.strip().lower()
            brand_norm = (brand or "").strip().lower()
            pkg_norm = (package_size or "").strip().lower()
            candidates = c.execute(
                """SELECT * FROM shared_foods
                   WHERE kind='BRANDED' AND hidden=0
                   AND LOWER(name)=? AND LOWER(COALESCE(brand,''))=?""",
                (name_norm, brand_norm),
            ).fetchall()
            if candidates:
                # Possible duplicates — require new=True to proceed
                dupes = []
                for row in candidates:
                    f = dict(row)
                    rev = _current_revision(f["id"], c)
                    if rev:
                        dupes.append({
                            "ref": f["id"],
                            "brand": f["brand"],
                            "name": f["name"],
                            "package_size": f["package_size"],
                            "calories_per_serving": rev["calories_per_serving"],
                            "source": rev["source"],
                            "revision_num": rev["revision_num"],
                        })
                if dupes:
                    return {
                        "submitted": False,
                        "possible_duplicates": dupes,
                        "message": (
                            "Possible duplicate entries found. If none match your food, "
                            "call again with new=True to force a new entry."
                        ),
                    }

        if existing_food and not new:
            # Check idempotency: if macros identical to current revision, return as-is
            rev = _current_revision(existing_food["id"], c)
            if rev and _revisions_equal(rev, {
                "calories_per_serving": calories_per_serving,
                "protein_g_per_serving": protein_g_per_serving,
                "carbs_g_per_serving": carbs_g_per_serving,
                "fat_g_per_serving": fat_g_per_serving,
                "source": source,
            }):
                return {
                    "submitted": False,
                    "idempotent": True,
                    "ref": existing_food["id"],
                    "revision_id": rev["id"],
                    "revision_num": rev["revision_num"],
                    "message": "Entry already exists with identical macros. No new revision needed.",
                }

            # Add a revision to the existing food
            food_id = existing_food["id"]
            next_rev_num = c.execute(
                "SELECT COALESCE(MAX(revision_num),0)+1 FROM shared_food_revisions WHERE food_id=?",
                (food_id,),
            ).fetchone()[0]
            rev_id = str(uuid.uuid4())
            _insert_revision(c, rev_id, food_id, next_rev_num, serving_g, serving_ml, serving_label,
                             calories_per_serving, protein_g_per_serving, carbs_g_per_serving,
                             fat_g_per_serving, fiber_g_per_serving, sugar_g_per_serving,
                             sodium_mg_per_serving, calories_per_100g, protein_g_per_100g,
                             carbs_g_per_100g, fat_g_per_100g, source, source_ref,
                             label_text, submitted_by, now)
            by_label = submitter_login or str(submitted_by)
            return {
                "submitted": True,
                "action": "revision_added",
                "ref": food_id,
                "revision_id": rev_id,
                "revision_num": next_rev_num,
                "message": (
                    f"Revision {next_rev_num} added to '{existing_food['name']}' by {by_label}."
                ),
            }

        # Create new entry
        food_id = str(uuid.uuid4())
        c.execute(
            """INSERT INTO shared_foods (id, kind, barcode, brand, name, package_size, hidden, created_at)
               VALUES (?, 'BRANDED', ?, ?, ?, ?, 0, ?)""",
            (food_id, barcode_norm, brand, name, package_size, now),
        )
        rev_id = str(uuid.uuid4())
        _insert_revision(c, rev_id, food_id, 1, serving_g, serving_ml, serving_label,
                         calories_per_serving, protein_g_per_serving, carbs_g_per_serving,
                         fat_g_per_serving, fiber_g_per_serving, sugar_g_per_serving,
                         sodium_mg_per_serving, calories_per_100g, protein_g_per_100g,
                         carbs_g_per_100g, fat_g_per_100g, source, source_ref,
                         label_text, submitted_by, now)
        by_label = submitter_login or str(submitted_by)
        return {
            "submitted": True,
            "action": "created",
            "ref": food_id,
            "revision_id": rev_id,
            "revision_num": 1,
            "label_verified": source == "label",
            "message": f"'{name}' added to shared catalog by {by_label}.",
        }


def _insert_revision(
    c: Any, rev_id: str, food_id: str, revision_num: int,
    serving_g: float | None, serving_ml: float | None, serving_label: str | None,
    cal_srv: float, prot_srv: float, carbs_srv: float | None, fat_srv: float | None,
    fiber_srv: float | None, sugar_srv: float | None, sodium_srv: float | None,
    cal_100: float | None, prot_100: float | None, carbs_100: float | None,
    fat_100: float | None, source: str, source_ref: str | None, label_text: str | None,
    submitted_by: int | None, now: str,
) -> None:
    c.execute(
        """INSERT INTO shared_food_revisions
           (id, food_id, revision_num, serving_g, serving_ml, serving_label,
            calories_per_serving, protein_g_per_serving, carbs_g_per_serving,
            fat_g_per_serving, fiber_g_per_serving, sugar_g_per_serving,
            sodium_mg_per_serving, calories_per_100g, protein_g_per_100g,
            carbs_g_per_100g, fat_g_per_100g, source, source_ref, label_text,
            submitted_by, hidden, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
        (rev_id, food_id, revision_num, serving_g, serving_ml, serving_label,
         cal_srv, prot_srv, carbs_srv, fat_srv, fiber_srv, sugar_srv, sodium_srv,
         cal_100, prot_100, carbs_100, fat_100, source, source_ref, label_text,
         submitted_by, now),
    )


def _revisions_equal(existing_rev: dict, new_values: dict) -> bool:
    """Check if new submission matches existing revision (idempotent guard)."""
    def _approx(a: float | None, b: float | None) -> bool:
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        return abs(a - b) < 0.01

    return (
        _approx(existing_rev.get("calories_per_serving"), new_values.get("calories_per_serving"))
        and _approx(existing_rev.get("protein_g_per_serving"), new_values.get("protein_g_per_serving"))
        and _approx(existing_rev.get("carbs_g_per_serving"), new_values.get("carbs_g_per_serving"))
        and _approx(existing_rev.get("fat_g_per_serving"), new_values.get("fat_g_per_serving"))
    )


# ---------------------------------------------------------------------------
# use_shared_food_as_personal
# ---------------------------------------------------------------------------

def tool_use_shared_food_as_personal(
    db: Any,
    shared_db: Any,
    ref: str,
    handle: str | None = None,
) -> dict:
    """
    Copy a shared food entry into your personal food guide as an editable variant.

    Use this when:
    - You want to adjust macros for how you typically prepare something.
    - You want to reference it quickly without the shared catalog ref.
    - You want to override a generic/branded entry just for yourself.

    The personal copy has derived_from set to the shared food ID so you can see
    its origin. Changes to your personal copy never affect the shared entry.
    The shared entry is never shared or exposed to other users via your logs.

    ref: shared_foods.id (UUID from find_food() or get_shared_food())
    handle: optional custom handle; auto-generated if omitted
    """
    from .db import generate_handle, FoodNotFoundError

    with shared_db.conn() as sc:
        food = sc.execute(
            "SELECT * FROM shared_foods WHERE id=? AND hidden=0",
            (ref,),
        ).fetchone()
        if not food:
            raise ValueError(f"Shared food '{ref}' not found.")
        food = dict(food)
        rev = _current_revision(ref, sc)
        if not rev:
            raise ValueError(f"Shared food '{ref}' has no visible revisions.")

    now = _now_iso()
    with db.conn() as c:
        existing_handles = {r[0] for r in c.execute("SELECT handle FROM custom_foods").fetchall()}
        food_name = food["name"]
        if food["brand"]:
            food_name = f"{food['brand']} {food_name}"
        new_handle = handle or generate_handle(food_name, existing_handles)

        # Check handle uniqueness
        if new_handle in existing_handles:
            raise ValueError(f"Handle '{new_handle}' already exists in your food guide.")

        food_id = str(uuid.uuid4())
        c.execute(
            """INSERT INTO custom_foods
               (id, handle, name, aliases_json, food_group, amount_g, amount_ml,
                calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
                barcode, brand, source, external_id, serving_label, notes,
                archived, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'label',?,?,?,0,?)""",
            (
                food_id, new_handle,
                food["name"],
                "[]",  # aliases
                None,  # food_group
                rev["serving_g"],
                rev["serving_ml"],
                rev["calories_per_serving"],
                rev["protein_g_per_serving"],
                rev["carbs_g_per_serving"],
                rev["fat_g_per_serving"],
                rev["fiber_g_per_serving"],
                rev["sugar_g_per_serving"],
                rev["sodium_mg_per_serving"],
                food["barcode"],
                food["brand"],
                ref,  # external_id = shared food ID (derived_from)
                rev["serving_label"],
                f"Derived from shared catalog entry {ref} (rev {rev['revision_num']})",
                now,
            ),
        )

    return {
        "created": True,
        "food_id":  food_id,
        "handle":   new_handle,
        "name":     food["name"],
        "derived_from": ref,
        "message": (
            f"'{food['name']}' copied to your personal food guide as '{new_handle}'. "
            "Edit it freely — changes do not affect the shared catalog."
        ),
    }
