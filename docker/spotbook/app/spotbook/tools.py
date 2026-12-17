"""
tools.py — All MCP tool definitions for spotbook.

Tools are registered on the MCPServer instance created in server.py.
This module only contains the tool logic; the server wires them up.

Occasion-neutral throughout: no date/romantic assumptions in names,
descriptions, or parameter docs.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

VALID_CATEGORIES = {
    "restaurant", "bar", "coffee", "activity", "outdoors", "venue", "other"
}

HOURS_REFRESH_DAYS = 7
MAX_HOURS_REFRESH_PER_LIST = 5  # cap per list_spots call to avoid burning caps


# ---------------------------------------------------------------------------
# Haversine distance
# ---------------------------------------------------------------------------

def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return great-circle distance in km between two lat/lng points."""
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Hours refresh helper
# ---------------------------------------------------------------------------

def _should_refresh_hours(hours_fetched_at: str | None) -> bool:
    if not hours_fetched_at:
        return True
    try:
        fetched = datetime.fromisoformat(hours_fetched_at)
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - fetched).days
        return age_days >= HOURS_REFRESH_DAYS
    except ValueError:
        return True


def _maybe_refresh_hours(spot: dict, google_client: Any, db: Any) -> dict:
    """
    Refresh hours for a spot if they are older than HOURS_REFRESH_DAYS.
    Returns the (possibly updated) spot dict.
    If the spot has no place_id (manual spot), returns unchanged.
    If the Google cap is exceeded, logs a warning and returns unchanged.
    """
    if not spot.get("place_id"):
        return spot
    if not _should_refresh_hours(spot.get("hours_fetched_at")):
        return spot

    from .google import CapExceededError, parse_hours_refresh
    try:
        raw = google_client.place_details_hours_only(spot["place_id"])
        updates = parse_hours_refresh(raw, spot)
        with db.conn() as c:
            c.execute(
                """
                UPDATE spots SET
                    regular_hours_json = :regular_hours_json,
                    current_hours_json = :current_hours_json,
                    hours_fetched_at   = :hours_fetched_at
                WHERE id = :id
                """,
                {**updates, "id": spot["id"]},
            )
        return {**spot, **updates}
    except CapExceededError as e:
        log.warning("Hours refresh skipped: %s", e)
        return spot
    except Exception as e:
        log.warning("Hours refresh failed for %s: %s", spot.get("place_id"), e)
        return spot


# ---------------------------------------------------------------------------
# open_status helper
# ---------------------------------------------------------------------------

def _open_status(spot: dict, at: datetime | None = None) -> dict[str, Any]:
    """
    Return open_status dict for a spot.
    If the spot is manual (no place_id), always returns unknown.
    Interprets naive datetimes in the spot's timezone (area tz as fallback).
    """
    if not spot.get("place_id"):
        return {
            "open_status": "unknown",
            "regular_hours_only": False,
            "reason": "Manual spot — no hours data available.",
        }

    from .hours import check_hours

    # Resolve naive datetime to spot/area timezone
    query_dt = at or datetime.now(timezone.utc)
    if query_dt.tzinfo is None:
        tz_name = spot.get("timezone") or spot.get("area_timezone") or "UTC"
        try:
            from zoneinfo import ZoneInfo
            query_dt = query_dt.replace(tzinfo=ZoneInfo(tz_name))
        except Exception:
            query_dt = query_dt.replace(tzinfo=timezone.utc)

    return check_hours(
        query_dt=query_dt,
        area_timezone=spot.get("area_timezone") or "UTC",
        spot_timezone=spot.get("timezone"),
        regular_hours_json=spot.get("regular_hours_json"),
        current_hours_json=spot.get("current_hours_json"),
        hours_fetched_at=spot.get("hours_fetched_at"),
    )


# ---------------------------------------------------------------------------
# Spot summary helper (short row for list results)
# ---------------------------------------------------------------------------

def _spot_summary(spot: dict) -> dict:
    """Return a short summary dict for list results."""
    return {
        "id": spot["id"],
        "handle": spot.get("handle"),
        "name": spot["name"],
        "google_name": spot.get("google_name"),
        "area_id": spot["area_id"],
        "area_name": spot.get("area_name"),
        "category": spot["category"],
        "address": spot.get("address"),
        "lat": spot.get("lat"),
        "lng": spot.get("lng"),
        "rating": spot.get("rating"),
        "price_level": spot.get("price_level"),
        "occasions": json.loads(spot.get("occasions_json") or "[]"),
        "tags": json.loads(spot.get("tags_json") or "[]"),
        "archived": bool(spot.get("archived", 0)),
        "saved_at": spot.get("saved_at"),
    }


# ---------------------------------------------------------------------------
# Resolve helpers (use resolve_spot where possible, fall back for lat/lng)
# ---------------------------------------------------------------------------

# A waypoint is either {"latlng": (lat, lng)} or {"place_id": "ChIJ..."}
# This avoids a Places API call for unsaved place_ids passed to travel_time.
_PLACE_ID_RE = __import__("re").compile(r"^[A-Za-z0-9_\-]{10,}$")


def _looks_like_place_id(ref: str) -> bool:
    """
    Heuristic: a Google place_id starts with 'ChIJ' or looks like a base64-ish
    string with no spaces, commas, or hyphens-with-digits.
    UUIDs are caught by resolve_spot first. lat,lng contains a comma.
    Handles/names contain hyphens and lowercase words.
    """
    if "," in ref or " " in ref:
        return False
    return ref.startswith("ChIJ") or ref.startswith("GhIJ")


def _resolve_to_waypoint(ref: str, db: Any) -> dict | None:
    """
    Resolve a spot reference to a Routes API waypoint dict.
    Returns one of:
      {"latlng": (lat, lng), "label": str}  — for lat/lng and saved spots
      {"place_id": str, "label": str}       — for unsaved Google place_ids
      None                                  — if resolution fails entirely

    Resolution order:
      1. Raw 'lat,lng' string
      2. Saved spot (handle, name, UUID, saved place_id) → lat/lng
      3. Google place_id pattern → pass through as placeId waypoint (no API call)
    """
    # 1. Raw lat,lng
    if "," in ref:
        parts = ref.split(",", 1)
        try:
            lat = float(parts[0].strip())
            lng = float(parts[1].strip())
            return {"latlng": (lat, lng), "label": ref}
        except ValueError:
            pass

    # 2. Saved spot
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
        lat, lng = spot.get("lat"), spot.get("lng")
        if lat is not None and lng is not None:
            label = spot.get("handle") or spot.get("name") or ref
            return {"latlng": (lat, lng), "label": label}
    except (SpotNotFoundError, SpotAmbiguousError):
        pass

    # 3. Unsaved Google place_id — pass through directly, no Places API call needed.
    #    The Routes API accepts placeId waypoints natively.
    if _looks_like_place_id(ref):
        log.debug("Treating '%s' as unsaved Google place_id waypoint", ref)
        return {"place_id": ref, "label": ref}

    log.warning("Could not resolve ref to any waypoint: %s", ref)
    return None


def _resolve_to_latlng(ref: str, db: Any) -> tuple[float | None, float | None]:
    """
    Legacy helper — returns (lat, lng) or (None, None).
    Used by _resolve_near and other callers that don't need place_id waypoints.
    """
    wp = _resolve_to_waypoint(ref, db)
    if wp and "latlng" in wp:
        return wp["latlng"]
    return None, None



def _dest_label(ref: str, db: Any) -> str:
    """Return a human-readable label for a spot reference."""
    if "," in ref:
        return ref  # raw lat,lng — use as-is
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
        return spot.get("handle") or spot["name"]
    except (SpotNotFoundError, SpotAmbiguousError):
        return ref


def _resolve_near(
    near: str,
    spots: list[dict],
    db: Any,
) -> tuple[float | None, float | None]:
    """
    Resolve 'near' to (lat, lng). Tries lat,lng format first, then
    resolve_spot (handles, names, UUIDs), then scans already-fetched spots.
    """
    if "," in near:
        parts = near.split(",", 1)
        try:
            return float(parts[0].strip()), float(parts[1].strip())
        except ValueError:
            pass

    # Try already-fetched spots list (fast path)
    for s in spots:
        if s.get("id") == near or s.get("handle") == near:
            return s.get("lat"), s.get("lng")

    return _resolve_to_latlng(near, db)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def tool_list_areas(db: Any) -> dict:
    """List all configured areas."""
    with db.conn() as c:
        rows = c.execute("SELECT * FROM areas ORDER BY name").fetchall()
    areas = [dict(r) for r in rows]
    return {
        "areas": areas,
        "count": len(areas),
        "summary": f"{len(areas)} area(s) configured.",
    }


def tool_add_area(
    db: Any,
    name: str,
    timezone: str,
    center_lat: float,
    center_lng: float,
    radius_km: float,
) -> dict:
    """Add a new area."""
    area_id = f"area-{uuid.uuid4().hex[:12]}"
    with db.conn() as c:
        try:
            c.execute(
                """
                INSERT INTO areas (id, name, timezone, center_lat, center_lng, radius_km)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (area_id, name, timezone, center_lat, center_lng, radius_km),
            )
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise ValueError(f"An area named '{name}' already exists.") from e
            raise
    return {
        "id": area_id,
        "name": name,
        "timezone": timezone,
        "center_lat": center_lat,
        "center_lng": center_lng,
        "radius_km": radius_km,
        "summary": f"Area '{name}' added.",
    }


def tool_update_area(db: Any, area_id: str, **kwargs: Any) -> dict:
    """Update an existing area's fields."""
    allowed = {"name", "timezone", "center_lat", "center_lng", "radius_km"}
    updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if not updates:
        raise ValueError("No valid fields to update.")

    sets = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [area_id]

    with db.conn() as c:
        row = c.execute("SELECT id FROM areas WHERE id = ?", (area_id,)).fetchone()
        if not row:
            raise ValueError(f"Area '{area_id}' not found.")
        c.execute(f"UPDATE areas SET {sets} WHERE id = ?", values)

    return {"id": area_id, **updates, "summary": "Area updated."}


def tool_save_spot(
    db: Any,
    google_client: Any,
    area_id: str,
    place_id: str | None = None,
    name: str | None = None,
    address: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    category: str = "other",
    occasions: list[str] | None = None,
    tags: list[str] | None = None,
    notes: str | None = None,
    handle: str | None = None,
    aliases: list[str] | None = None,
) -> dict:
    """
    Save a spot. If place_id is provided, fetch details from Google.
    If place_id is None, name is required (manual spot).
    Optional handle overrides the auto-generated slug.
    Duplicate place_id returns the existing spot without a Google call —
    use refresh_spot() if you want updated data from Google.
    Prefer save_spot by name after discover(); use the place_id from discover results.
    """
    if category not in VALID_CATEGORIES:
        raise ValueError(
            f"Invalid category '{category}'. Valid: {sorted(VALID_CATEGORIES)}"
        )

    with db.conn() as c:
        area = c.execute("SELECT * FROM areas WHERE id = ?", (area_id,)).fetchone()
    if not area:
        raise ValueError(f"Area '{area_id}' not found.")

    # --- Duplicate check BEFORE any Google call ---
    if place_id:
        with db.conn() as c:
            existing = c.execute(
                "SELECT id, name, handle FROM spots WHERE place_id = ?", (place_id,)
            ).fetchone()
            if existing:
                return {
                    "id": existing["id"],
                    "handle": existing["handle"],
                    "name": existing["name"],
                    "already_saved": True,
                    "summary": (
                        f"'{existing['name']}' is already saved "
                        f"(handle: {existing['handle']}, id: {existing['id']}). "
                        f"Use refresh_spot('{existing['handle']}') to update data from Google."
                    ),
                }

    # --- Validate / generate handle ---
    from .db import slugify, generate_handle, SpotAmbiguousError
    if handle:
        proposed = slugify(handle)
        if not proposed or proposed == "spot":
            raise ValueError(f"Invalid handle '{handle}'. Use lowercase letters, numbers, hyphens.")
    else:
        proposed = None  # generate after we have the name

    spot_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()

    if place_id:
        from .google import CapExceededError, parse_place_details
        try:
            raw = google_client.place_details_full(place_id)
        except CapExceededError as e:
            raise ValueError(str(e)) from e

        parsed = parse_place_details(raw)
        display_name = parsed.get("name") or name or place_id

        spot = {
            "id": spot_id,
            "place_id": place_id,
            "area_id": area_id,
            "name": display_name,
            "google_name": display_name,
            "category": category,
            "address": parsed.get("address"),
            "lat": parsed.get("lat"),
            "lng": parsed.get("lng"),
            "timezone": parsed.get("timezone"),
            "price_level": parsed.get("price_level"),
            "rating": parsed.get("rating"),
            "user_rating_count": parsed.get("user_rating_count"),
            "regular_hours_json": parsed.get("regular_hours_json"),
            "current_hours_json": parsed.get("current_hours_json"),
            "hours_fetched_at": parsed.get("hours_fetched_at"),
            "occasions_json": json.dumps(occasions or []),
            "tags_json": json.dumps(tags or []),
            "notes": notes,
            "saved_at": now_iso,
            "archived": 0,
            "aliases_json": json.dumps(aliases or []),
        }
    else:
        if not name:
            raise ValueError("'name' is required for manual spots (no place_id).")
        spot = {
            "id": spot_id,
            "place_id": None,
            "area_id": area_id,
            "name": name,
            "google_name": None,
            "category": category,
            "address": address,
            "lat": lat,
            "lng": lng,
            "timezone": None,
            "price_level": None,
            "rating": None,
            "user_rating_count": None,
            "regular_hours_json": None,
            "current_hours_json": None,
            "hours_fetched_at": None,
            "occasions_json": json.dumps(occasions or []),
            "tags_json": json.dumps(tags or []),
            "notes": notes,
            "saved_at": now_iso,
            "archived": 0,
            "aliases_json": json.dumps(aliases or []),
        }

    # Generate handle if not provided
    with db.conn() as c:
        existing_handles = {
            r[0] for r in c.execute("SELECT handle FROM spots WHERE handle IS NOT NULL").fetchall()
        }
    spot["handle"] = proposed or generate_handle(spot["name"], existing_handles)

    with db.conn() as c:
        c.execute(
            """
            INSERT INTO spots (
                id, place_id, area_id, name, handle, aliases_json, google_name,
                archived, category, address, lat, lng, timezone, price_level,
                rating, user_rating_count, regular_hours_json, current_hours_json,
                hours_fetched_at, occasions_json, tags_json, notes, saved_at
            ) VALUES (
                :id, :place_id, :area_id, :name, :handle, :aliases_json, :google_name,
                :archived, :category, :address, :lat, :lng, :timezone, :price_level,
                :rating, :user_rating_count, :regular_hours_json, :current_hours_json,
                :hours_fetched_at, :occasions_json, :tags_json, :notes, :saved_at
            )
            """,
            spot,
        )

    return {
        "id": spot_id,
        "handle": spot["handle"],
        "name": spot["name"],
        "area": dict(area)["name"],
        "category": category,
        "already_saved": False,
        "summary": f"Saved '{spot['name']}' as '{spot['handle']}' in {dict(area)['name']}.",
    }


def tool_get_spot(db: Any, google_client: Any, ref: str) -> dict:
    """
    Get full detail for a saved spot by handle, name, UUID, or place_id.
    Includes hours summary, visit count, and last visit.
    Prefer handles over UUIDs: 'river-house' instead of a long UUID.
    """
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
            visit_count = c.execute(
                "SELECT COUNT(*) FROM visits WHERE spot_id = ?", (spot["id"],)
            ).fetchone()[0]
            last_visit_row = c.execute(
                "SELECT visited_at, rating, occasion FROM visits WHERE spot_id = ? "
                "ORDER BY visited_at DESC LIMIT 1",
                (spot["id"],),
            ).fetchone()
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    # Refresh hours if stale
    spot = _maybe_refresh_hours(spot, google_client, db)
    status = _open_status(spot)

    aliases = json.loads(spot.get("aliases_json") or "[]")
    last_visit = None
    if last_visit_row:
        last_visit = {
            "visited_at": last_visit_row["visited_at"],
            "rating": last_visit_row["rating"],
            "occasion": last_visit_row["occasion"],
        }

    return {
        "id": spot["id"],
        "handle": spot.get("handle"),
        "name": spot["name"],
        "google_name": spot.get("google_name"),
        "aliases": aliases,
        "area_id": spot["area_id"],
        "area_name": spot.get("area_name"),
        "category": spot["category"],
        "address": spot.get("address"),
        "lat": spot.get("lat"),
        "lng": spot.get("lng"),
        "timezone": spot.get("timezone"),
        "place_id": spot.get("place_id"),
        "rating": spot.get("rating"),
        "user_rating_count": spot.get("user_rating_count"),
        "price_level": spot.get("price_level"),
        "occasions": json.loads(spot.get("occasions_json") or "[]"),
        "tags": json.loads(spot.get("tags_json") or "[]"),
        "notes": spot.get("notes"),
        "saved_at": spot.get("saved_at"),
        "archived": bool(spot.get("archived", 0)),
        "hours_fetched_at": spot.get("hours_fetched_at"),
        "open_status": status["open_status"],
        "open_status_reason": status["reason"],
        "visit_count": visit_count,
        "last_visit": last_visit,
        "summary": f"{spot['name']} ({spot.get('handle')}) — {status['open_status']}. {visit_count} visit(s).",
    }


def tool_update_spot(
    db: Any,
    ref: str,
    name: str | None = None,
    handle: str | None = None,
    aliases: list[str] | None = None,
    category: str | None = None,
    notes: str | None = None,
    occasions: list[str] | None = None,
    tags: list[str] | None = None,
    price_level: int | None = None,
    archived: bool | None = None,
) -> dict:
    """
    Update a saved spot's editable fields. No Google calls.
    Renaming the handle keeps the old handle as an alias automatically.
    Use archived=False to restore a soft-deleted spot.
    Prefer handles over UUIDs when specifying ref.
    """
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError, slugify, generate_handle
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    if category is not None and category not in VALID_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'. Valid: {sorted(VALID_CATEGORIES)}")

    updates: dict[str, Any] = {}

    if name is not None:
        updates["name"] = name

    if handle is not None:
        new_handle = slugify(handle)
        if not new_handle or new_handle == "spot":
            raise ValueError(f"Invalid handle '{handle}'.")
        old_handle = spot.get("handle")
        if new_handle != old_handle:
            # Check uniqueness
            with db.conn() as c:
                clash = c.execute(
                    "SELECT id FROM spots WHERE handle = ? AND id != ?",
                    (new_handle, spot["id"]),
                ).fetchone()
            if clash:
                raise ValueError(f"Handle '{new_handle}' is already in use.")
            updates["handle"] = new_handle
            # Keep old handle as alias
            existing_aliases = json.loads(spot.get("aliases_json") or "[]")
            if old_handle and old_handle not in existing_aliases:
                existing_aliases.append(old_handle)
            updates["aliases_json"] = json.dumps(existing_aliases)

    if aliases is not None:
        # Merge with existing, deduplicate
        existing = json.loads(spot.get("aliases_json") or "[]")
        # If handle was also updated, aliases_json already set above — merge
        base = json.loads(updates.get("aliases_json", spot.get("aliases_json") or "[]"))
        merged = list(dict.fromkeys(base + aliases))
        updates["aliases_json"] = json.dumps(merged)

    if category is not None:
        updates["category"] = category
    if notes is not None:
        updates["notes"] = notes
    if occasions is not None:
        updates["occasions_json"] = json.dumps(occasions)
    if tags is not None:
        updates["tags_json"] = json.dumps(tags)
    if price_level is not None:
        updates["price_level"] = price_level
    if archived is not None:
        updates["archived"] = 1 if archived else 0

    if not updates:
        raise ValueError("No valid fields to update.")

    sets = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [spot["id"]]
    with db.conn() as c:
        c.execute(f"UPDATE spots SET {sets} WHERE id = ?", values)

    return {
        "id": spot["id"],
        "handle": updates.get("handle", spot.get("handle")),
        "name": updates.get("name", spot["name"]),
        "updated_fields": list(updates.keys()),
        "summary": f"Updated '{updates.get('name', spot['name'])}' ({updates.get('handle', spot.get('handle'))}).",
    }


def tool_refresh_spot(db: Any, google_client: Any, ref: str) -> dict:
    """
    Re-fetch a spot's data from Google: hours, rating, price, address, google_name.
    The editable display name is never overwritten — only google_name is updated.
    Counts against Places Enterprise cap. Use sparingly.
    Prefer handles: refresh_spot('river-house') not refresh_spot('<uuid>').
    """
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    from .google import CapExceededError, parse_place_details, parse_hours_refresh
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    if not spot.get("place_id"):
        raise ValueError(f"'{ref}' is a manual spot (no place_id) — cannot refresh from Google.")

    try:
        raw = google_client.place_details_full(spot["place_id"])
    except CapExceededError as e:
        raise ValueError(str(e)) from e

    parsed = parse_place_details(raw)
    now_iso = datetime.now(timezone.utc).isoformat()

    with db.conn() as c:
        c.execute(
            """
            UPDATE spots SET
                google_name        = ?,
                address            = ?,
                lat                = ?,
                lng                = ?,
                timezone           = ?,
                price_level        = ?,
                rating             = ?,
                user_rating_count  = ?,
                regular_hours_json = ?,
                current_hours_json = ?,
                hours_fetched_at   = ?
            WHERE id = ?
            """,
            (
                parsed.get("name"),
                parsed.get("address"),
                parsed.get("lat"),
                parsed.get("lng"),
                parsed.get("timezone"),
                parsed.get("price_level"),
                parsed.get("rating"),
                parsed.get("user_rating_count"),
                parsed.get("regular_hours_json"),
                parsed.get("current_hours_json"),
                now_iso,
                spot["id"],
            ),
        )

    return {
        "id": spot["id"],
        "handle": spot.get("handle"),
        "name": spot["name"],
        "google_name": parsed.get("name"),
        "rating": parsed.get("rating"),
        "price_level": parsed.get("price_level"),
        "address": parsed.get("address"),
        "hours_fetched_at": now_iso,
        "summary": f"Refreshed '{spot['name']}' from Google.",
    }


def tool_delete_spot(db: Any, ref: str, hard: bool = False) -> dict:
    """
    Delete a spot. Soft delete (default) sets archived=True and hides it from
    list_spots. Hard delete (hard=True) permanently removes the spot and all
    its visits. Restore a soft-deleted spot with update_spot(ref, archived=False).
    Prefer handles: delete_spot('river-house') not delete_spot('<uuid>').
    """
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    if hard:
        with db.conn() as c:
            c.execute("DELETE FROM visits WHERE spot_id = ?", (spot["id"],))
            c.execute("DELETE FROM spots WHERE id = ?", (spot["id"],))
        return {
            "id": spot["id"],
            "handle": spot.get("handle"),
            "name": spot["name"],
            "deleted": True,
            "hard": True,
            "summary": f"Permanently deleted '{spot['name']}' and all its visits.",
        }
    else:
        with db.conn() as c:
            c.execute("UPDATE spots SET archived = 1 WHERE id = ?", (spot["id"],))
        return {
            "id": spot["id"],
            "handle": spot.get("handle"),
            "name": spot["name"],
            "deleted": False,
            "archived": True,
            "summary": (
                f"Soft-deleted '{spot['name']}'. "
                f"Restore with update_spot('{spot.get('handle')}', archived=False)."
            ),
        }


def tool_preview_spot(
    db: Any,
    google_client: Any,
    place_id: str,
    near: str | None = None,
) -> dict:
    """
    Preview a place from Google without saving it. Use after discover() to check
    hours, open status, and distance before committing to save_spot().
    place_id: the place_id from discover() results.
    near: optional spot handle, name, UUID, or 'lat,lng' — computes distance.
    Counts against Places Enterprise cap (same as save_spot).
    """
    from .google import CapExceededError, parse_place_details
    try:
        raw = google_client.place_details_full(place_id)
    except CapExceededError as e:
        raise ValueError(str(e)) from e

    parsed = parse_place_details(raw)

    # Build a temporary spot-like dict for _open_status
    tmp_spot = {
        "place_id": place_id,
        "regular_hours_json": parsed.get("regular_hours_json"),
        "current_hours_json": parsed.get("current_hours_json"),
        "hours_fetched_at": datetime.now(timezone.utc).isoformat(),
        "timezone": parsed.get("timezone"),
        "area_timezone": "UTC",
    }

    # Check if already saved
    with db.conn() as c:
        existing = c.execute(
            "SELECT id, handle, name FROM spots WHERE place_id = ?", (place_id,)
        ).fetchone()

    status = _open_status(tmp_spot)

    result: dict[str, Any] = {
        "place_id": place_id,
        "name": parsed.get("name"),
        "address": parsed.get("address"),
        "lat": parsed.get("lat"),
        "lng": parsed.get("lng"),
        "timezone": parsed.get("timezone"),
        "rating": parsed.get("rating"),
        "user_rating_count": parsed.get("user_rating_count"),
        "price_level": parsed.get("price_level"),
        "open_status": status["open_status"],
        "open_status_reason": status["reason"],
        "already_saved": existing is not None,
        "saved_as": dict(existing) if existing else None,
    }

    # Compute distance if near provided
    if near:
        near_lat, near_lng = _resolve_to_latlng(near, db)
        spot_lat = parsed.get("lat")
        spot_lng = parsed.get("lng")
        if near_lat is not None and spot_lat is not None:
            result["distance_km"] = round(
                haversine_km(near_lat, near_lng, spot_lat, spot_lng), 2
            )
        else:
            result["distance_km"] = None

    result["summary"] = (
        f"{parsed.get('name')} — {status['open_status']}. "
        + (f"{result['distance_km']} km away. " if "distance_km" in result else "")
        + ("Already saved." if existing else "Not yet saved — use save_spot() to add.")
    )
    return result


def tool_list_visits(
    db: Any,
    ref: str | None = None,
    area_id: str | None = None,
    limit: int = 25,
) -> dict:
    """
    List visit history, newest first.
    ref: optional spot handle, name, UUID, or place_id to filter to one spot.
    area_id: optional area to filter visits to spots in that area.
    limit: max visits to return (default 25, max 100).
    """
    limit = min(max(1, limit), 100)

    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError

    spot_id_filter: str | None = None
    if ref:
        try:
            with db.conn() as c:
                spot = resolve_spot(ref, c)
            spot_id_filter = spot["id"]
        except SpotNotFoundError as e:
            raise ValueError(str(e)) from e
        except SpotAmbiguousError as e:
            raise ValueError(str(e)) from e

    with db.conn() as c:
        if spot_id_filter:
            rows = c.execute(
                """
                SELECT v.*, s.name AS spot_name, s.handle AS spot_handle,
                       s.category, a.name AS area_name
                FROM visits v
                JOIN spots s ON v.spot_id = s.id
                JOIN areas a ON s.area_id = a.id
                WHERE v.spot_id = ?
                ORDER BY v.visited_at DESC
                LIMIT ?
                """,
                (spot_id_filter, limit),
            ).fetchall()
        elif area_id:
            rows = c.execute(
                """
                SELECT v.*, s.name AS spot_name, s.handle AS spot_handle,
                       s.category, a.name AS area_name
                FROM visits v
                JOIN spots s ON v.spot_id = s.id
                JOIN areas a ON s.area_id = a.id
                WHERE s.area_id = ?
                ORDER BY v.visited_at DESC
                LIMIT ?
                """,
                (area_id, limit),
            ).fetchall()
        else:
            rows = c.execute(
                """
                SELECT v.*, s.name AS spot_name, s.handle AS spot_handle,
                       s.category, a.name AS area_name
                FROM visits v
                JOIN spots s ON v.spot_id = s.id
                JOIN areas a ON s.area_id = a.id
                ORDER BY v.visited_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    visits = [dict(r) for r in rows]
    return {
        "visits": visits,
        "count": len(visits),
        "summary": f"{len(visits)} visit(s) returned.",
    }


def tool_list_spots(
    db: Any,
    google_client: Any,
    area_id: str | None = None,
    occasions: list[str] | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    near: str | None = None,
    max_distance_km: float | None = None,
    open_at: str | None = None,
    min_rating: float | None = None,
    max_price_level: int | None = None,
    query: str | None = None,
    ids: list[str] | None = None,
    include_archived: bool = False,
    limit: int = 25,
) -> dict:
    """
    List saved spots with optional filters. Returns short summaries;
    use get_spot(handle) for full detail.
    query: text search over name, handle, aliases, notes, tags.
    ids: list of refs (handle, name, UUID) to fetch specific spots.
    include_archived: include soft-deleted spots (default False).
    limit: max results (default 25, max 100).
    near: spot handle, name, UUID, or 'lat,lng' — sorts by distance.
    open_at: ISO-8601 datetime — interpreted in spot's timezone if no offset given.
    """
    limit = min(max(1, limit), 100)

    with db.conn() as c:
        where_parts: list[str] = []
        params: list[Any] = []

        if not include_archived:
            where_parts.append("s.archived = 0")

        if area_id:
            where_parts.append("s.area_id = ?")
            params.append(area_id)

        if category:
            where_parts.append("s.category = ?")
            params.append(category)

        if min_rating is not None:
            where_parts.append("(s.rating IS NULL OR s.rating >= ?)")
            params.append(min_rating)

        if max_price_level is not None:
            where_parts.append("(s.price_level IS NULL OR s.price_level <= ?)")
            params.append(max_price_level)

        if query:
            q = f"%{query.lower()}%"
            where_parts.append(
                "(lower(s.name) LIKE ? OR lower(s.handle) LIKE ? "
                "OR lower(s.notes) LIKE ? OR lower(s.aliases_json) LIKE ? "
                "OR lower(s.tags_json) LIKE ?)"
            )
            params.extend([q, q, q, q, q])

        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        rows = c.execute(
            f"""
            SELECT s.*, a.timezone AS area_timezone, a.name AS area_name,
                   a.center_lat, a.center_lng
            FROM spots s
            JOIN areas a ON s.area_id = a.id
            {where_sql}
            ORDER BY s.saved_at DESC
            """,
            params,
        ).fetchall()

    spots = [dict(r) for r in rows]

    # Filter by specific ids/refs if provided
    if ids:
        from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
        matched_ids: set[str] = set()
        with db.conn() as c:
            for r in ids:
                try:
                    s = resolve_spot(r, c)
                    matched_ids.add(s["id"])
                except (SpotNotFoundError, SpotAmbiguousError):
                    pass
        spots = [s for s in spots if s["id"] in matched_ids]

    # Filter by occasions
    if occasions:
        filtered = []
        for s in spots:
            spot_occasions = json.loads(s.get("occasions_json") or "[]")
            if any(o in spot_occasions for o in occasions):
                filtered.append(s)
        spots = filtered

    # Filter by tags
    if tags:
        filtered = []
        for s in spots:
            spot_tags = json.loads(s.get("tags_json") or "[]")
            if any(t in spot_tags for t in tags):
                filtered.append(s)
        spots = filtered

    # Resolve 'near'
    near_lat: float | None = None
    near_lng: float | None = None
    if near:
        near_lat, near_lng = _resolve_near(near, spots, db)

    if near_lat is not None and near_lng is not None:
        for s in spots:
            slat, slng = s.get("lat"), s.get("lng")
            if slat is not None and slng is not None:
                s["distance_km"] = round(haversine_km(near_lat, near_lng, slat, slng), 2)
            else:
                s["distance_km"] = None
        if max_distance_km is not None:
            spots = [
                s for s in spots
                if s.get("distance_km") is None or s["distance_km"] <= max_distance_km
            ]
        spots.sort(key=lambda s: s.get("distance_km") or float("inf"))

    # Resolve open_at datetime — interpret naive datetimes in spot's timezone
    check_dt: datetime | None = None
    if open_at:
        try:
            check_dt = datetime.fromisoformat(open_at)
            # Leave tzinfo as-is; _open_status will apply spot timezone to naive dts
        except ValueError:
            log.warning("Invalid open_at datetime: %s", open_at)

    # Refresh hours (capped at MAX_HOURS_REFRESH_PER_LIST)
    refresh_count = 0
    stale_remaining = 0
    result_spots = []
    for s in spots:
        if s.get("place_id") and _should_refresh_hours(s.get("hours_fetched_at")):
            if refresh_count < MAX_HOURS_REFRESH_PER_LIST:
                s = _maybe_refresh_hours(s, google_client, db)
                refresh_count += 1
            else:
                stale_remaining += 1
        status = _open_status(s, check_dt)
        summary = _spot_summary(s)
        summary["open_status"] = status["open_status"]
        summary["open_status_reason"] = status["reason"]
        summary["distance_km"] = s.get("distance_km")
        result_spots.append(summary)

    # Apply limit after all filters
    result_spots = result_spots[:limit]

    return {
        "spots": result_spots,
        "count": len(result_spots),
        "stale_remaining": stale_remaining,
        "summary": (
            f"{len(result_spots)} spot(s) found."
            + (f" {stale_remaining} spot(s) have stale hours (call get_spot or refresh_spot individually)." if stale_remaining else "")
        ),
    }


def tool_check_hours(
    db: Any,
    google_client: Any,
    ref: str,
    at: str | None = None,
) -> dict:
    """
    Check if a spot is open at a given datetime.
    ref: spot handle, name, UUID, or place_id. Prefer handles.
    at: ISO-8601 datetime string, or None for now. Naive datetimes are
        interpreted in the spot's own timezone, not UTC.
    Returns open_status: open | closed | unknown — never guesses.
    """
    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    spot = _maybe_refresh_hours(spot, google_client, db)

    check_dt: datetime | None = None
    if at:
        try:
            check_dt = datetime.fromisoformat(at)
            # _open_status handles naive → spot timezone conversion
        except ValueError:
            raise ValueError(f"Invalid datetime format for 'at': {at!r}")

    result = _open_status(spot, check_dt)
    return {
        "spot_id": spot["id"],
        "handle": spot.get("handle"),
        "name": spot["name"],
        "at": (check_dt or datetime.now(timezone.utc)).isoformat(),
        **result,
    }


def tool_log_visit(
    db: Any,
    ref: str,
    rating: int | None = None,
    notes: str | None = None,
    occasion: str | None = None,
    with_whom: str | None = None,
    visit_id: str | None = None,
) -> dict:
    """
    Log a visit to a spot. Idempotent: supply visit_id to avoid duplicates on retry.
    ref: spot handle, name, UUID, or place_id. Prefer handles.
    rating: 1-5.
    """
    if rating is not None and rating not in range(1, 6):
        raise ValueError("Rating must be 1-5.")

    from .db import resolve_spot, SpotNotFoundError, SpotAmbiguousError
    try:
        with db.conn() as c:
            spot = resolve_spot(ref, c)
    except SpotNotFoundError as e:
        raise ValueError(str(e)) from e
    except SpotAmbiguousError as e:
        raise ValueError(str(e)) from e

    vid = visit_id or str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()

    with db.conn() as c:
        # Idempotent: ignore if visit_id already exists
        existing = c.execute("SELECT id FROM visits WHERE id = ?", (vid,)).fetchone()
        if existing:
            return {
                "visit_id": vid,
                "spot_id": spot["id"],
                "spot_handle": spot.get("handle"),
                "spot_name": spot["name"],
                "already_logged": True,
                "summary": f"Visit already logged (id: {vid}).",
            }
        c.execute(
            """
            INSERT INTO visits (id, spot_id, visited_at, rating, notes, occasion, with_whom)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (vid, spot["id"], now_iso, rating, notes, occasion, with_whom),
        )

    return {
        "visit_id": vid,
        "spot_id": spot["id"],
        "spot_handle": spot.get("handle"),
        "spot_name": spot["name"],
        "visited_at": now_iso,
        "rating": rating,
        "summary": f"Visit to '{spot['name']}' logged.",
    }


def tool_discover(
    db: Any,
    google_client: Any,
    area_id: str,
    query: str,
    occasion: str | None = None,
    max_results: int = 10,
) -> dict:
    """
    Search Google for places matching query in the given area.
    Returns candidates with an already_saved flag and coordinates.
    Does not auto-save — use save_spot() after reviewing results.
    Use preview_spot(place_id) to check hours before saving.
    Distance from a saved spot can be computed by Claude from the lat/lng fields.
    """
    with db.conn() as c:
        area = c.execute("SELECT * FROM areas WHERE id = ?", (area_id,)).fetchone()
    if not area:
        raise ValueError(f"Area '{area_id}' not found.")

    area = dict(area)
    radius_m = area["radius_km"] * 1000

    from .google import CapExceededError
    try:
        raw_places = google_client.text_search(
            query=query,
            lat=area["center_lat"],
            lng=area["center_lng"],
            radius_m=radius_m,
            max_results=max_results,
        )
    except CapExceededError as e:
        raise ValueError(str(e)) from e

    place_ids = [p.get("id") for p in raw_places if p.get("id")]
    saved_ids: set[str] = set()
    saved_handles: dict[str, str] = {}
    if place_ids:
        with db.conn() as c:
            placeholders = ",".join("?" * len(place_ids))
            rows = c.execute(
                f"SELECT place_id, handle FROM spots WHERE place_id IN ({placeholders})",
                place_ids,
            ).fetchall()
        saved_ids = {r["place_id"] for r in rows}
        saved_handles = {r["place_id"]: r["handle"] for r in rows}

    candidates = []
    for p in raw_places:
        pid = p.get("id")
        location = p.get("location", {})
        display = p.get("displayName", {})
        candidates.append({
            "place_id": pid,
            "name": display.get("text") or display.get("languageCode", ""),
            "address": p.get("formattedAddress"),
            "lat": location.get("latitude"),
            "lng": location.get("longitude"),
            "rating": p.get("rating"),
            "user_rating_count": p.get("userRatingCount"),
            "price_level": p.get("priceLevel"),
            "already_saved": pid in saved_ids if pid else False,
            "saved_handle": saved_handles.get(pid) if pid else None,
        })

    return {
        "area": area["name"],
        "query": query,
        "occasion": occasion,
        "candidates": candidates,
        "count": len(candidates),
        "summary": (
            f"{len(candidates)} result(s) for '{query}' in {area['name']}. "
            f"{sum(1 for c in candidates if c['already_saved'])} already saved. "
            f"Use preview_spot(place_id) to check hours before saving."
        ),
    }


def tool_travel_time(
    db: Any,
    google_routes: Any,
    origin: str,
    destinations: list[str],
    mode: str = "DRIVE",
    depart_at: str | None = None,
) -> dict:
    """
    Get travel time from one origin to up to 5 destinations.
    origin / destinations: spot handle, name, UUID, place_id, or 'lat,lng'.
      - Saved spots: use handle (e.g. 'my-house') or UUID.
      - Unsaved places from discover(): pass the place_id directly (e.g.
        'ChIJETnatDhPtokRnbkcDDZirYY') — no Places API call, no extra cost.
      - Raw coordinates: 'lat,lng' string (e.g. '38.9531,-77.4565').
    mode: DRIVE | WALK | BICYCLE | TRANSIT
    depart_at: accepted but ignored — spotbook uses static routing only
               (no traffic). Durations are distance / speed limit and are
               identical regardless of time of day. For rush-hour routes
               (I-66, I-95), real drive time will be longer.
    Results are cached 24 hours. Cache hits cost nothing.
    Billing: Routes Essentials, 1 element per destination. Never Pro or Enterprise.
    One bad destination does not fail the whole batch — that destination gets ok=false.
    Call usage_status() first if planning many calls.
    """
    from .google import CapExceededError, _format_duration, _format_distance

    mode = mode.upper()
    if mode not in {"DRIVE", "WALK", "BICYCLE", "TRANSIT"}:
        raise ValueError(f"Invalid mode '{mode}'. Valid: DRIVE, WALK, BICYCLE, TRANSIT")

    if not destinations:
        raise ValueError("At least one destination is required.")
    if len(destinations) > 5:
        raise ValueError("Maximum 5 destinations per call.")

    # Resolve origin
    origin_wp = _resolve_to_waypoint(origin, db)
    if origin_wp is None:
        raise ValueError(f"Could not resolve origin '{origin}'. Use a saved spot handle, place_id, or 'lat,lng'.")
    if "place_id" in origin_wp:
        # Origin as placeId is supported by the Routes API
        origin_lat, origin_lng = None, None
    else:
        origin_lat, origin_lng = origin_wp["latlng"]

    # Resolve each destination independently — bad refs become ok=false rows
    resolved_waypoints: list[dict | None] = []
    for d in destinations:
        wp = _resolve_to_waypoint(d, db)
        resolved_waypoints.append(wp)

    # Build the list of valid destinations for the API call
    valid_indices: list[int] = []
    api_waypoints: list[dict] = []  # waypoint dicts for google.py
    for i, wp in enumerate(resolved_waypoints):
        if wp is not None:
            valid_indices.append(i)
            api_waypoints.append(wp)

    # Pre-build the full results list with errors for unresolved destinations
    results: list[dict] = []
    for i, (d, wp) in enumerate(zip(destinations, resolved_waypoints)):
        label = wp["label"] if wp else d
        if wp is None:
            results.append({
                "destination": label,
                "destination_index": i,
                "ok": False,
                "error": f"Could not resolve '{d}'. Use a saved handle, place_id, or 'lat,lng'.",
                "duration_seconds": None,
                "duration_text": "unavailable",
                "distance_meters": None,
                "distance_text": "unavailable",
            })
        else:
            results.append(None)  # placeholder — filled after API call

    if not api_waypoints:
        raise ValueError("No destinations could be resolved.")

    # Cache key uses all valid waypoints
    cache_key = google_routes.cache_key_waypoints(origin_wp, api_waypoints, mode)
    was_cached = google_routes._db.get_travel_time_cache(cache_key) is not None

    try:
        elements = google_routes.compute_route_matrix_waypoints(
            origin_wp=origin_wp,
            dest_waypoints=api_waypoints,
            mode=mode,
            depart_at=depart_at,
        )
    except CapExceededError as e:
        raise ValueError(str(e)) from e
    except Exception as e:
        raise ValueError(f"Routes API error: {e}") from e

    # Map API results (indexed 0..len(api_waypoints)-1) back to original indices
    indexed: dict[int, dict] = {}
    for el in elements:
        idx = el.get("destinationIndex", 0)
        indexed[idx] = el

    for api_idx, orig_idx in enumerate(valid_indices):
        wp = resolved_waypoints[orig_idx]
        label = wp["label"]
        el = indexed.get(api_idx, {})
        status = el.get("status", {})
        condition = el.get("condition", "ROUTE_EXISTS")
        ok = (
            (not status or status.get("code", 0) == 0)
            and condition == "ROUTE_EXISTS"
        )

        raw_dur = el.get("duration")
        dur_secs: int | None = None
        if raw_dur:
            try:
                if isinstance(raw_dur, str):
                    dur_secs = int(raw_dur.rstrip("s"))
                elif isinstance(raw_dur, dict):
                    dur_secs = int(raw_dur.get("seconds", 0))
            except (ValueError, TypeError):
                dur_secs = None

        dist_m = el.get("distanceMeters")
        results[orig_idx] = {
            "destination": label,
            "destination_index": orig_idx,
            "ok": ok,
            "duration_seconds": dur_secs,
            "duration_text": _format_duration(dur_secs) if ok else "unavailable",
            "distance_meters": dist_m,
            "distance_text": _format_distance(dist_m) if ok else "unavailable",
            "condition": condition,
            "status_code": status.get("code") if status else 0,
        }

    ok_count = sum(1 for r in results if r and r["ok"])
    summary = f"{ok_count}/{len(results)} route(s) found by {mode.lower()}"
    if was_cached:
        summary += " (cached)"
    summary += "."

    origin_label = origin_wp["label"]
    return {
        "origin": origin_label,
        "mode": mode,
        "traffic_aware": False,
        "note": "Durations are static (no traffic). depart_at is ignored.",
        "results": results,
        "cached": was_cached,
        "summary": summary,
    }


def tool_usage_status(
    db: Any,
    google_places: Any,
    google_routes: Any,
) -> dict:
    """
    Return current Google API usage by SKU — monthly count, cap, percentage,
    daily count, daily cap, and reset date. Useful before expensive operations
    or when asked how much quota remains.
    """
    from .google import (
        PLACES_SKU_ESSENTIALS, PLACES_SKU_PRO, PLACES_SKU_ENTERPRISE,
        ROUTES_SKU_ESSENTIALS, ROUTES_SKU_PRO, ROUTES_SKU_ENTERPRISE,
        _SKU_LABELS,
    )
    from .db import pacific_month, pacific_next_month_reset, utc_date_str

    month = pacific_month()
    today = utc_date_str()
    reset_date = pacific_next_month_reset()

    all_skus = [
        (PLACES_SKU_ESSENTIALS,  google_places._caps[PLACES_SKU_ESSENTIALS]),
        (PLACES_SKU_PRO,         google_places._caps[PLACES_SKU_PRO]),
        (PLACES_SKU_ENTERPRISE,  google_places._caps[PLACES_SKU_ENTERPRISE]),
        (ROUTES_SKU_ESSENTIALS,  google_routes._caps[ROUTES_SKU_ESSENTIALS]),
        (ROUTES_SKU_PRO,         google_routes._caps[ROUTES_SKU_PRO]),
        (ROUTES_SKU_ENTERPRISE,  google_routes._caps[ROUTES_SKU_ENTERPRISE]),
    ]

    daily_fraction = google_places._daily_cap_fraction
    skus_out = []
    any_warning = False

    for sku, monthly_cap in all_skus:
        monthly_count = db.get_api_usage(month, sku)
        daily_cap = max(1, int(monthly_cap * daily_fraction))
        daily_count = db.get_daily_usage(today, sku)
        monthly_pct = round(monthly_count / monthly_cap * 100, 1) if monthly_cap else 0
        daily_pct = round(daily_count / daily_cap * 100, 1) if daily_cap else 0
        warning = monthly_pct >= 80

        if warning:
            any_warning = True

        skus_out.append({
            "sku": sku,
            "label": _SKU_LABELS.get(sku, sku),
            "monthly_count": monthly_count,
            "monthly_cap": monthly_cap,
            "monthly_pct": monthly_pct,
            "daily_count": daily_count,
            "daily_cap": daily_cap,
            "daily_pct": daily_pct,
            "warning": warning,
        })

    summary = "All SKUs within normal limits." if not any_warning else \
        "One or more SKUs are at 80%+ of their monthly cap."

    return {
        "month": month,
        "reset_date": reset_date,
        "skus": skus_out,
        "cloud_console_quotas": {
            "note": "Hard quotas set in Google Cloud Console as a second safety layer.",
            "Routes API - ComputeRouteMatrix per-element/day": 500,
            "Routes API - ComputeRouteMatrix per-element/min": 100,
            "Places API (New) - GetPlaceRequest per day": 30,
            "Places API (New) - SearchTextRequest per day": 30,
        },
        "summary": summary,
    }
