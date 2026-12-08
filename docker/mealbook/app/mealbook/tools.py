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
) -> dict:
    """
    Add a food to the guide. calories and protein_g are required.
    amount_g or amount_ml defines the reference serving size.
    carbs_g/fat_g/sodium_mg are optional — fill in later when you have the label.
    barcode: raw barcode digits (normalized to GTIN-14 automatically).
    source: personal | label | usda | off (default: personal).
    notes: label source, preparation state (raw/cooked), assumptions.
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
                notes, archived, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
            (fid, final_handle, name, json.dumps(aliases or []),
             food_group, amount_g, amount_ml,
             calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
             norm_barcode, brand, final_source, external_id, fetched_at, serving_label,
             notes, now),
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
    archived: bool | None = None,
) -> dict:
    """
    Update a food entry. Provide only the fields to change.
    Use this to add carbs/fat/sodium_mg when you get the label, or correct a macro.
    barcode: raw barcode digits (normalized to GTIN-14 automatically).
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
                       ("serving_label", serving_label), ("notes", notes)]:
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
    d = target_date or _today()
    with db.conn() as c:
        row = c.execute(
            "SELECT * FROM daily_targets WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
            (d,),
        ).fetchone()
    if not row:
        return {
            "targets": None,
            "summary": "No nutrition targets set. Use set_targets(...) to configure your daily goals.",
        }
    return dict(row)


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
) -> dict:
    """
    Log a meal entry. Each food item is a separate log entry.

    For tracked items: provide food (handle/name/UUID) and amount_g or amount_ml.
      Macros are computed automatically from the food guide.
    For estimated items: provide food=None, estimated calories/protein_g,
      source='estimated', and a note explaining the assumption.
      Example: 'Musashi hibachi, chicken+shrimp+veggies, ~900 cal / 55g protein'
    For untracked items: provide food=None, source='untracked', notes='what you ate'.
      Macros logged as 0 — day shows as incomplete rather than missing.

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
    with db.conn() as c:
        c.execute(
            """INSERT INTO meal_log
               (id, date, meal_label, food_id, amount_g, amount_ml,
                calories, protein_g, carbs_g, fat_g, sodium_mg,
                source, notes, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, date, meal_label, food_id,
             amount_g, amount_ml,
             computed_cal, computed_prot, computed_carbs, computed_fat, computed_sodium,
             source, notes, now),
        )

    food_name = food_row["name"] if food_id else "untracked entry"
    return {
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
    return {"meal_id": meal_id, "updated_fields": list(updates.keys()),
            "summary": "Meal entry updated."}


def tool_delete_meal(db: Any, meal_id: str) -> dict:
    """Permanently delete a meal log entry."""
    with db.conn() as c:
        row = c.execute("SELECT meal_label, date FROM meal_log WHERE id = ?", (meal_id,)).fetchone()
        if not row:
            raise ValueError(f"Meal entry '{meal_id}' not found.")
        c.execute("DELETE FROM meal_log WHERE id = ?", (meal_id,))
    return {"meal_id": meal_id,
            "summary": f"Deleted {row['meal_label']} entry from {row['date']}."}


def tool_daily_summary(db: Any, summary_date: str | None = None) -> dict:
    """
    Daily macro summary: totals vs targets, per-meal breakdown,
    flags estimated/untracked entries, shows remaining macros.
    summary_date: YYYY-MM-DD (default today).
    """
    d = summary_date or _today()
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
    end = end_date or _today()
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
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    today = _today()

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
    return {
        "export_date": _today(),
        "custom_foods": foods,
        "meal_templates": templates,
        "daily_targets": targets,
        "meal_log": log_entries,
        "summary": (
            f"Exported {len(foods)} foods, {len(templates)} templates, "
            f"{len(log_entries)} log entries."
        ),
    }
