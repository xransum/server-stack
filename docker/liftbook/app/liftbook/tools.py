"""
tools.py — All MCP tool implementations for liftbook.

Goal context: fat loss with muscle retention.
- suggest_weights favors holding weight/reps, alerts on strength drops
- weekly_volume_by_muscle flags weeks below minimum effective volume
- bodyweight_trend tracks rate of change

All tools are pure Python — no network calls.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import datetime, date, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

# Minimum effective volume (sets/week per muscle group) below which
# weekly_volume_by_muscle flags a warning.
MIN_EFFECTIVE_VOLUME = 10

# Strength drop threshold: consecutive sessions of reduced weight before
# suggest_weights raises an alert.
STRENGTH_DROP_THRESHOLD = 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return date.today().isoformat()


def _exercise_summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "handle": row["handle"],
        "name": row["name"],
        "muscle_group": row.get("muscle_group"),
        "equipment": row.get("equipment"),
        "aliases": json.loads(row.get("aliases_json") or "[]"),
        "archived": bool(row.get("archived", 0)),
    }


def _session_summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "date": row["date"],
        "day_label": row.get("day_label"),
        "notes": row.get("notes"),
    }


# ---------------------------------------------------------------------------
# Exercise CRUD
# ---------------------------------------------------------------------------

def tool_list_exercises(
    db: Any,
    query: str | None = None,
    muscle_group: str | None = None,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    """
    List canonical exercises. Returns short summaries.
    query: text search over name, handle, aliases.
    muscle_group: filter by muscle group (chest, back, legs, shoulders, arms, core).
    include_archived: show archived exercises (default False).
    Prefer handles over ids when referencing exercises in other tools.
    """
    limit = min(max(1, limit), 200)
    with db.conn() as c:
        where = []
        params: list[Any] = []
        if not include_archived:
            where.append("archived = 0")
        if muscle_group:
            where.append("muscle_group = ?")
            params.append(muscle_group.lower())
        if query:
            q = f"%{query.lower()}%"
            where.append(
                "(lower(name) LIKE ? OR lower(handle) LIKE ? OR lower(aliases_json) LIKE ?)"
            )
            params.extend([q, q, q])
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = c.execute(
            f"SELECT * FROM exercises {where_sql} ORDER BY muscle_group, name LIMIT ?",
            params + [limit],
        ).fetchall()
    return {
        "exercises": [_exercise_summary(dict(r)) for r in rows],
        "count": len(rows),
        "summary": f"{len(rows)} exercise(s).",
    }


def tool_get_exercise(db: Any, ref: str) -> dict:
    """
    Get full detail for an exercise by handle, name, or UUID.
    Prefer handles: get_exercise('barbell-bench-press').
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(ref, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    return {
        **_exercise_summary(ex),
        "notes": ex.get("notes"),
        "created_at": ex.get("created_at"),
        "summary": f"{ex['name']} ({ex['handle']}) — {ex.get('muscle_group', 'unknown')}.",
    }


def tool_update_exercise(
    db: Any,
    ref: str,
    name: str | None = None,
    handle: str | None = None,
    aliases: list[str] | None = None,
    muscle_group: str | None = None,
    equipment: str | None = None,
    notes: str | None = None,
    archived: bool | None = None,
) -> dict:
    """
    Update a canonical exercise. Renaming handle keeps old handle as alias.
    ref: handle, name, or UUID. Prefer handles.
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    from mcp_common.db import slugify, generate_handle
    try:
        with db.conn() as c:
            ex = resolve_exercise(ref, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if handle is not None:
        new_handle = slugify(handle)
        old_handle = ex.get("handle")
        if new_handle != old_handle:
            with db.conn() as c:
                clash = c.execute(
                    "SELECT id FROM exercises WHERE handle = ? AND id != ?",
                    (new_handle, ex["id"]),
                ).fetchone()
            if clash:
                raise ValueError(f"Handle '{new_handle}' is already in use.")
            updates["handle"] = new_handle
            existing_aliases = json.loads(ex.get("aliases_json") or "[]")
            if old_handle and old_handle not in existing_aliases:
                existing_aliases.append(old_handle)
            updates["aliases_json"] = json.dumps(existing_aliases)
    if aliases is not None:
        base = json.loads(updates.get("aliases_json", ex.get("aliases_json") or "[]"))
        updates["aliases_json"] = json.dumps(list(dict.fromkeys(base + aliases)))
    if muscle_group is not None:
        updates["muscle_group"] = muscle_group.lower()
    if equipment is not None:
        updates["equipment"] = equipment.lower()
    if notes is not None:
        updates["notes"] = notes
    if archived is not None:
        updates["archived"] = 1 if archived else 0

    if not updates:
        raise ValueError("No valid fields to update.")

    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE exercises SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [ex["id"]])

    return {
        "id": ex["id"],
        "handle": updates.get("handle", ex["handle"]),
        "name": updates.get("name", ex["name"]),
        "updated_fields": list(updates.keys()),
        "summary": f"Updated '{updates.get('name', ex['name'])}'.",
    }


def tool_add_exercise(
    db: Any,
    name: str,
    muscle_group: str | None = None,
    equipment: str | None = None,
    aliases: list[str] | None = None,
    notes: str | None = None,
    handle: str | None = None,
) -> dict:
    """
    Add a new exercise to the canonical list.
    handle is auto-generated from name if not provided.
    """
    from mcp_common.db import slugify, generate_handle
    with db.conn() as c:
        existing_handles = {
            r[0] for r in c.execute(
                "SELECT handle FROM exercises WHERE handle IS NOT NULL"
            ).fetchall()
        }
    final_handle = slugify(handle) if handle else generate_handle(name, existing_handles)

    ex_id = str(uuid.uuid4())
    now = _now_iso()
    with db.conn() as c:
        c.execute(
            """
            INSERT INTO exercises
                (id, handle, name, aliases_json, muscle_group, equipment, notes, archived, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (ex_id, final_handle, name,
             json.dumps(aliases or []),
             muscle_group.lower() if muscle_group else None,
             equipment.lower() if equipment else None,
             notes, now),
        )
    return {
        "id": ex_id,
        "handle": final_handle,
        "name": name,
        "muscle_group": muscle_group,
        "summary": f"Added '{name}' as '{final_handle}'.",
    }


# ---------------------------------------------------------------------------
# Session CRUD
# ---------------------------------------------------------------------------

def tool_list_sessions(
    db: Any,
    limit: int = 20,
    day_label: str | None = None,
) -> dict:
    """
    List recent training sessions, newest first.
    day_label: filter by day label (e.g. 'Push', 'Pull', 'Legs').
    limit: max sessions to return (default 20, max 100).
    """
    limit = min(max(1, limit), 100)
    with db.conn() as c:
        if day_label:
            rows = c.execute(
                "SELECT * FROM sessions WHERE day_label = ? ORDER BY date DESC LIMIT ?",
                (day_label, limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM sessions ORDER BY date DESC LIMIT ?",
                (limit,),
            ).fetchall()
    sessions = [_session_summary(dict(r)) for r in rows]
    return {
        "sessions": sessions,
        "count": len(sessions),
        "summary": f"{len(sessions)} session(s).",
    }


def tool_get_session(db: Any, session_id: str) -> dict:
    """
    Get full detail for a session: exercises, sets, notes, cardio.
    """
    with db.conn() as c:
        sess = c.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not sess:
            raise ValueError(f"Session '{session_id}' not found.")
        sess = dict(sess)

        ses_exs = c.execute(
            """
            SELECT se.*, e.name AS exercise_name, e.handle AS exercise_handle,
                   e.muscle_group
            FROM session_exercises se
            JOIN exercises e ON se.exercise_id = e.id
            WHERE se.session_id = ?
            ORDER BY se.sort_order
            """,
            (session_id,),
        ).fetchall()

        exercises_out = []
        for se in ses_exs:
            se = dict(se)
            sets = c.execute(
                "SELECT * FROM sets WHERE session_exercise_id = ? ORDER BY sort_order",
                (se["id"],),
            ).fetchall()
            se["sets"] = [dict(s) for s in sets]
            exercises_out.append(se)

        cardio = c.execute(
            "SELECT * FROM cardio_entries WHERE session_id = ?", (session_id,)
        ).fetchall()

    return {
        **_session_summary(sess),
        "exercises": exercises_out,
        "cardio": [dict(c) for c in cardio],
        "summary": (
            f"Session on {sess['date']} ({sess.get('day_label', 'unlabeled')}): "
            f"{len(exercises_out)} exercise(s)."
        ),
    }


def tool_delete_session(db: Any, session_id: str) -> dict:
    """
    Permanently delete a session and all its sets and cardio entries.
    This cannot be undone.
    """
    with db.conn() as c:
        sess = c.execute(
            "SELECT date, day_label FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not sess:
            raise ValueError(f"Session '{session_id}' not found.")
        # ON DELETE CASCADE handles session_exercises, sets, cardio_entries
        c.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    return {
        "session_id": session_id,
        "date": sess["date"],
        "summary": f"Deleted session on {sess['date']}.",
    }


def tool_update_session(
    db: Any,
    session_id: str,
    notes: str | None = None,
    day_label: str | None = None,
) -> dict:
    """
    Update a session's notes or day label.
    session_id: from list_sessions() or last_session().
    notes: session-level note (overall session comment).
    day_label: Push | Pull | Legs | Upper | Lower | etc.
    """
    updates: dict = {}
    if notes is not None:
        updates["notes"] = notes
    if day_label is not None:
        updates["day_label"] = day_label
    if not updates:
        raise ValueError("Provide notes or day_label to update.")

    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        sess = c.execute("SELECT id, date FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not sess:
            raise ValueError(f"Session '{session_id}' not found.")
        c.execute(f"UPDATE sessions SET {sets_sql} WHERE id = ?", list(updates.values()) + [session_id])

    return {
        "session_id": session_id,
        "date": sess["date"],
        "updated_fields": list(updates.keys()),
        "summary": f"Updated session on {sess['date']}.",
    }


def tool_update_exercise_note(
    db: Any,
    session_id: str,
    exercise: str,
    note: str,
) -> dict:
    """
    Update the per-exercise note within a session.
    This is the note that records things like 'stack maxed', form cues,
    assumed bar weights, etc.
    session_id: from list_sessions() or last_session().
    exercise: handle, name, or UUID of the exercise.
    note: the new note text. Pass empty string to clear it.
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(exercise, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    with db.conn() as c:
        se = c.execute(
            "SELECT id FROM session_exercises WHERE session_id = ? AND exercise_id = ?",
            (session_id, ex["id"]),
        ).fetchone()
        if not se:
            raise ValueError(
                f"Exercise '{ex['name']}' not found in session '{session_id}'. "
                f"Use get_session() to see what's logged."
            )
        c.execute(
            "UPDATE session_exercises SET note = ? WHERE id = ?",
            (note or None, se["id"]),
        )

    return {
        "session_id": session_id,
        "exercise": ex["name"],
        "exercise_handle": ex["handle"],
        "note": note,
        "summary": f"Updated note for {ex['name']} in session.",
    }


# ---------------------------------------------------------------------------
# Logging tools
# ---------------------------------------------------------------------------

def tool_log_sets(
    db: Any,
    date: str,
    exercise: str,
    sets: list[dict],
    day_label: str | None = None,
    session_notes: str | None = None,
    exercise_note: str | None = None,
    session_id: str | None = None,
) -> dict:
    """
    Batch log sets for one exercise in a session. Idempotent via session_id.
    date: YYYY-MM-DD (local date of the session).
    exercise: handle, name, or UUID of the canonical exercise.
    sets: list of {reps, weight_lbs, skipped?} dicts.
    session_id: optional client-supplied UUID — if a session with this id
                already exists on this date, the exercise is appended to it.
    day_label: Push | Pull | Legs | Upper | Lower | etc.
    exercise_note: per-exercise note (stack maxed, form cues, assumed bar weight, etc.)
    Goal context: fat loss + muscle retention. Notes carry important history.
    Prefer exercise handles over names: 'barbell-bench-press' not 'Bench Press'.
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(exercise, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    now = _now_iso()

    with db.conn() as c:
        # Find or create session
        if session_id:
            sess = c.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        else:
            sess = c.execute(
                "SELECT * FROM sessions WHERE date = ? ORDER BY created_at DESC LIMIT 1",
                (date,),
            ).fetchone()

        if not sess:
            sid = session_id or str(uuid.uuid4())
            c.execute(
                "INSERT INTO sessions (id, date, day_label, notes, created_at) VALUES (?,?,?,?,?)",
                (sid, date, day_label, session_notes, now),
            )
            session_id = sid
        else:
            session_id = sess["id"]
            # Update day_label / notes if provided and session is new
            if day_label and not sess["day_label"]:
                c.execute("UPDATE sessions SET day_label = ? WHERE id = ?",
                          (day_label, session_id))
            if session_notes and not sess["notes"]:
                c.execute("UPDATE sessions SET notes = ? WHERE id = ?",
                          (session_notes, session_id))

        # Count existing exercises for sort order
        sort_order = c.execute(
            "SELECT COUNT(*) FROM session_exercises WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]

        se_id = str(uuid.uuid4())
        c.execute(
            """
            INSERT INTO session_exercises
                (id, session_id, exercise_id, raw_name, note, sort_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (se_id, session_id, ex["id"], exercise, exercise_note, sort_order),
        )

        sets_logged = []
        for i, s in enumerate(sets):
            set_id = str(uuid.uuid4())
            reps = s.get("reps")
            weight_lbs = s.get("weight_lbs")
            skipped = 1 if s.get("skipped") else 0
            c.execute(
                """
                INSERT INTO sets (id, session_exercise_id, reps, weight_lbs, skipped, sort_order)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (set_id, se_id, reps, weight_lbs, skipped, i),
            )
            sets_logged.append({"reps": reps, "weight_lbs": weight_lbs, "skipped": bool(skipped)})

    return {
        "session_id": session_id,
        "date": date,
        "day_label": day_label,
        "exercise": ex["name"],
        "exercise_handle": ex["handle"],
        "sets_logged": len(sets_logged),
        "sets": sets_logged,
        "summary": (
            f"Logged {len(sets_logged)} set(s) of {ex['name']} on {date}."
        ),
    }


def tool_log_cardio(
    db: Any,
    date: str,
    activity: str,
    duration_minutes: int | None = None,
    notes: str | None = None,
    session_id: str | None = None,
) -> dict:
    """
    Log a cardio entry for a session.
    date: YYYY-MM-DD. Session is created or reused from that date.
    activity: e.g. treadmill, elliptical, bike, row.
    """
    now = _now_iso()
    with db.conn() as c:
        if session_id:
            sess = c.execute(
                "SELECT id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        else:
            sess = c.execute(
                "SELECT id FROM sessions WHERE date = ? ORDER BY created_at DESC LIMIT 1",
                (date,),
            ).fetchone()

        if not sess:
            sid = str(uuid.uuid4())
            c.execute(
                "INSERT INTO sessions (id, date, day_label, notes, created_at) VALUES (?,?,NULL,NULL,?)",
                (sid, date, now),
            )
            session_id = sid
        else:
            session_id = sess["id"]

        entry_id = str(uuid.uuid4())
        c.execute(
            """
            INSERT INTO cardio_entries (id, session_id, activity, duration_minutes, notes)
            VALUES (?, ?, ?, ?, ?)
            """,
            (entry_id, session_id, activity, duration_minutes, notes),
        )

    return {
        "entry_id": entry_id,
        "session_id": session_id,
        "date": date,
        "activity": activity,
        "duration_minutes": duration_minutes,
        "summary": f"Logged {duration_minutes or '?'} min {activity} on {date}.",
    }


def tool_log_bodyweight(
    db: Any,
    date: str,
    weight_lbs: float,
    notes: str | None = None,
) -> dict:
    """
    Log a daily bodyweight entry. Idempotent — updates if entry exists for date.
    date: YYYY-MM-DD (defaults to today if not provided).
    weight_lbs: bodyweight in lbs.
    """
    now = _now_iso()
    entry_id = str(uuid.uuid4())
    with db.conn() as c:
        existing = c.execute(
            "SELECT id FROM bodyweight_entries WHERE date = ?", (date,)
        ).fetchone()
        if existing:
            c.execute(
                "UPDATE bodyweight_entries SET weight_lbs = ?, notes = ? WHERE date = ?",
                (weight_lbs, notes, date),
            )
            entry_id = existing["id"]
            updated = True
        else:
            c.execute(
                "INSERT INTO bodyweight_entries (id, date, weight_lbs, notes, created_at) VALUES (?,?,?,?,?)",
                (entry_id, date, weight_lbs, notes, now),
            )
            updated = False

    return {
        "entry_id": entry_id,
        "date": date,
        "weight_lbs": weight_lbs,
        "updated": updated,
        "summary": f"{'Updated' if updated else 'Logged'} bodyweight {weight_lbs} lbs on {date}.",
    }


# ---------------------------------------------------------------------------
# Query tools
# ---------------------------------------------------------------------------

def tool_last_session(db: Any, day_label: str | None = None) -> dict:
    """
    Return the most recent session, optionally filtered by day label.
    Includes exercises and sets.
    """
    with db.conn() as c:
        if day_label:
            sess = c.execute(
                "SELECT * FROM sessions WHERE day_label = ? ORDER BY date DESC LIMIT 1",
                (day_label,),
            ).fetchone()
        else:
            sess = c.execute(
                "SELECT * FROM sessions ORDER BY date DESC LIMIT 1"
            ).fetchone()
    if not sess:
        return {"session": None, "summary": "No sessions logged yet."}
    return tool_get_session(db, dict(sess)["id"])


def tool_next_split_day(db: Any) -> dict:
    """
    Return the next day label in the configured split rotation, based on
    the most recently logged session's day label.
    If no sessions exist, returns the first day in the split.
    """
    with db.conn() as c:
        cfg_row = c.execute(
            "SELECT value FROM split_config WHERE key = 'split'"
        ).fetchone()
        split = json.loads(cfg_row["value"]) if cfg_row else ["Push", "Pull", "Legs"]

        last = c.execute(
            "SELECT day_label FROM sessions WHERE day_label IS NOT NULL "
            "ORDER BY date DESC LIMIT 1"
        ).fetchone()

    if not last or not last["day_label"]:
        next_day = split[0] if split else None
    else:
        last_label = last["day_label"]
        try:
            idx = split.index(last_label)
            next_day = split[(idx + 1) % len(split)]
        except ValueError:
            next_day = split[0] if split else None

    return {
        "split": split,
        "last_day": last["day_label"] if last else None,
        "next_day": next_day,
        "summary": f"Next day: {next_day}." if next_day else "No split configured.",
    }


def tool_set_split(db: Any, days: list[str]) -> dict:
    """
    Set the split rotation. days: ordered list of day labels.
    Example: ['Push', 'Pull', 'Legs'] or ['Upper', 'Lower'].
    """
    if not days:
        raise ValueError("Split must have at least one day.")
    with db.conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO split_config (key, value) VALUES ('split', ?)",
            (json.dumps(days),),
        )
    return {
        "split": days,
        "summary": f"Split set to: {' / '.join(days)}.",
    }


def tool_exercise_history(
    db: Any,
    exercise: str,
    limit: int = 10,
) -> dict:
    """
    Last N sessions for an exercise: sets, weight, reps, date, notes.
    exercise: handle, name, or UUID. Prefer handles.
    Shows progression over time — useful for weight/rep suggestions.
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(exercise, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    limit = min(max(1, limit), 50)
    with db.conn() as c:
        rows = c.execute(
            """
            SELECT s.date, se.note, se.id AS se_id
            FROM session_exercises se
            JOIN sessions s ON se.session_id = s.id
            WHERE se.exercise_id = ?
            ORDER BY s.date DESC
            LIMIT ?
            """,
            (ex["id"], limit),
        ).fetchall()

        history = []
        for row in rows:
            sets = c.execute(
                "SELECT reps, weight_lbs, skipped FROM sets WHERE session_exercise_id = ? ORDER BY sort_order",
                (row["se_id"],),
            ).fetchall()
            history.append({
                "date": row["date"],
                "note": row["note"],
                "sets": [dict(s) for s in sets],
            })

    return {
        "exercise": ex["name"],
        "exercise_handle": ex["handle"],
        "muscle_group": ex.get("muscle_group"),
        "history": history,
        "count": len(history),
        "summary": f"{len(history)} session(s) of {ex['name']}.",
    }


def tool_prs(
    db: Any,
    exercise: str | None = None,
    muscle_group: str | None = None,
) -> dict:
    """
    Personal records (heaviest single set by weight, then reps) per exercise.
    exercise: optional — if provided, return PRs for that exercise only.
    muscle_group: optional — filter by muscle group.
    """
    with db.conn() as c:
        if exercise:
            from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
            try:
                ex = resolve_exercise(exercise, c)
                ex_filter = f"AND e.id = '{ex['id']}'"
            except (ExerciseNotFoundError, ExerciseAmbiguousError) as err:
                raise ValueError(str(err)) from err
        else:
            ex_filter = ""

        mg_filter = f"AND e.muscle_group = '{muscle_group.lower()}'" if muscle_group else ""

        rows = c.execute(
            f"""
            SELECT e.handle, e.name, e.muscle_group,
                   MAX(st.weight_lbs) AS best_weight,
                   st.reps AS best_reps,
                   s.date AS pr_date
            FROM sets st
            JOIN session_exercises se ON st.session_exercise_id = se.id
            JOIN exercises e ON se.exercise_id = e.id
            JOIN sessions s ON se.session_id = s.id
            WHERE st.skipped = 0 AND st.weight_lbs IS NOT NULL
            {ex_filter} {mg_filter}
            GROUP BY e.id
            ORDER BY e.muscle_group, e.name
            """
        ).fetchall()

    prs = []
    for r in rows:
        prs.append({
            "exercise": r["name"],
            "handle": r["handle"],
            "muscle_group": r["muscle_group"],
            "best_weight_lbs": r["best_weight"],
            "reps": r["best_reps"],
            "date": r["pr_date"],
        })

    return {
        "prs": prs,
        "count": len(prs),
        "summary": f"{len(prs)} PR(s) found.",
    }


def tool_weekly_volume_by_muscle(db: Any, weeks: int = 4) -> dict:
    """
    Total sets per muscle group per week for the last N weeks.
    Flags weeks below minimum effective volume (default 10 sets/week per group).
    Goal context: fat loss + muscle retention — low volume weeks risk muscle loss.
    """
    weeks = min(max(1, weeks), 26)
    cutoff = (date.today() - timedelta(weeks=weeks)).isoformat()

    with db.conn() as c:
        rows = c.execute(
            """
            SELECT
                strftime('%Y-W%W', s.date) AS week,
                e.muscle_group,
                COUNT(st.id) AS set_count
            FROM sets st
            JOIN session_exercises se ON st.session_exercise_id = se.id
            JOIN exercises e ON se.exercise_id = e.id
            JOIN sessions s ON se.session_id = s.id
            WHERE st.skipped = 0 AND s.date >= ? AND e.muscle_group IS NOT NULL
            GROUP BY week, e.muscle_group
            ORDER BY week DESC, e.muscle_group
            """,
            (cutoff,),
        ).fetchall()

    # Build week × muscle_group matrix
    data: dict[str, dict[str, int]] = {}
    for r in rows:
        w = r["week"]
        mg = r["muscle_group"]
        data.setdefault(w, {})[mg] = r["set_count"]

    out = []
    warnings = []
    for week in sorted(data.keys(), reverse=True):
        week_data = data[week]
        week_warnings = []
        for mg, count in week_data.items():
            if count < MIN_EFFECTIVE_VOLUME:
                week_warnings.append(
                    f"{mg}: {count}/{MIN_EFFECTIVE_VOLUME} sets"
                )
        out.append({
            "week": week,
            "volume": week_data,
            "warnings": week_warnings,
        })
        warnings.extend(week_warnings)

    return {
        "weeks": out,
        "min_effective_volume": MIN_EFFECTIVE_VOLUME,
        "total_warnings": len(warnings),
        "summary": (
            f"{len(out)} week(s) of volume data."
            + (f" {len(warnings)} muscle group(s) below minimum effective volume." if warnings else "")
        ),
    }


def tool_bodyweight_trend(db: Any, days: int = 30) -> dict:
    """
    Bodyweight trend over the last N days.
    Returns rolling 7-day average, total delta, and rate per week.
    Goal context: fat loss — target slow consistent loss (~1 lb/week).
    """
    days = min(max(7, days), 365)
    cutoff = (date.today() - timedelta(days=days)).isoformat()

    with db.conn() as c:
        rows = c.execute(
            "SELECT date, weight_lbs FROM bodyweight_entries WHERE date >= ? ORDER BY date",
            (cutoff,),
        ).fetchall()

    if not rows:
        return {
            "entries": [],
            "total_delta_lbs": None,
            "rate_lbs_per_week": None,
            "summary": "No bodyweight data in this period.",
        }

    entries = [{"date": r["date"], "weight_lbs": r["weight_lbs"]} for r in rows]

    # Rolling 7-day average
    for i, entry in enumerate(entries):
        window = [e["weight_lbs"] for e in entries[max(0, i - 6): i + 1]]
        entry["rolling_avg_7d"] = round(sum(window) / len(window), 2)

    first_w = entries[0]["weight_lbs"]
    last_w = entries[-1]["weight_lbs"]
    total_delta = round(last_w - first_w, 2)

    # Rate per week
    n_days = max(1, (date.fromisoformat(entries[-1]["date"]) -
                     date.fromisoformat(entries[0]["date"])).days)
    rate = round(total_delta / n_days * 7, 2)

    trend_note = ""
    if rate < -2.0:
        trend_note = "Losing weight faster than 2 lbs/week — may risk muscle loss."
    elif -1.5 <= rate <= -0.5:
        trend_note = "On track for fat loss (~1 lb/week)."
    elif rate > 0.5:
        trend_note = "Gaining weight."

    return {
        "entries": entries,
        "first_weight_lbs": first_w,
        "last_weight_lbs": last_w,
        "total_delta_lbs": total_delta,
        "rate_lbs_per_week": rate,
        "days_tracked": len(entries),
        "trend_note": trend_note,
        "summary": (
            f"{len(entries)} entries over {n_days} days. "
            f"Delta: {total_delta:+.1f} lbs ({rate:+.2f} lbs/week). "
            + trend_note
        ),
    }


def tool_suggest_weights(db: Any, exercise: str) -> dict:
    """
    Rule-based weight/rep suggestion for an exercise.
    Strategy (fat loss + muscle retention):
    - If last session same as the one before: suggest same weight, same reps.
    - If last session was stronger: suggest holding (don't chase PRs on a cut).
    - If weight dropped 2+ consecutive sessions: alert on possible strength loss.
    - Suggests based on the heaviest working set (non-skipped, weight > 0).
    exercise: handle, name, or UUID. Prefer handles.
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(exercise, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    # Get last 5 sessions for this exercise
    with db.conn() as c:
        rows = c.execute(
            """
            SELECT s.date, MAX(st.weight_lbs) AS top_weight, MAX(st.reps) AS top_reps
            FROM sets st
            JOIN session_exercises se ON st.session_exercise_id = se.id
            JOIN sessions s ON se.session_id = s.id
            WHERE se.exercise_id = ? AND st.skipped = 0 AND st.weight_lbs > 0
            GROUP BY s.id
            ORDER BY s.date DESC
            LIMIT 5
            """,
            (ex["id"],),
        ).fetchall()

    if not rows:
        return {
            "exercise": ex["name"],
            "handle": ex["handle"],
            "suggestion": None,
            "alert": None,
            "summary": f"No data for {ex['name']} yet. Log your first session.",
        }

    history = [{"date": r["date"], "weight_lbs": r["top_weight"], "reps": r["top_reps"]}
               for r in rows]

    last = history[0]
    suggestion_weight = last["weight_lbs"]
    suggestion_reps = last["reps"]
    alert = None

    # Check for consecutive drops
    if len(history) >= STRENGTH_DROP_THRESHOLD + 1:
        drops = 0
        for i in range(STRENGTH_DROP_THRESHOLD):
            if history[i]["weight_lbs"] < history[i + 1]["weight_lbs"]:
                drops += 1
        if drops >= STRENGTH_DROP_THRESHOLD:
            alert = (
                f"Strength drop detected: weight has decreased for "
                f"{drops} consecutive sessions. "
                f"Consider checking recovery, sleep, and nutrition."
            )

    return {
        "exercise": ex["name"],
        "handle": ex["handle"],
        "suggested_weight_lbs": suggestion_weight,
        "suggested_reps": suggestion_reps,
        "last_sessions": history,
        "alert": alert,
        "note": (
            "On a cut, hold weight and reps — do not chase PRs. "
            "Only increase if the last 2+ sessions felt easy."
        ),
        "summary": (
            f"Suggest {suggestion_weight} lbs × {suggestion_reps} reps for {ex['name']}."
            + (f" ALERT: {alert}" if alert else "")
        ),
    }


def tool_export(db: Any) -> dict:
    """
    Full JSON export of all personal liftbook data.
    Includes exercises, sessions, sets, cardio, bodyweight, split config.
    Use this to back up data before migrations or destructive operations.
    """
    with db.conn() as c:
        exercises = [dict(r) for r in c.execute("SELECT * FROM exercises").fetchall()]
        sessions = [dict(r) for r in c.execute("SELECT * FROM sessions").fetchall()]
        session_exercises = [dict(r) for r in c.execute("SELECT * FROM session_exercises").fetchall()]
        sets = [dict(r) for r in c.execute("SELECT * FROM sets").fetchall()]
        cardio = [dict(r) for r in c.execute("SELECT * FROM cardio_entries").fetchall()]
        bodyweight = [dict(r) for r in c.execute("SELECT * FROM bodyweight_entries").fetchall()]
        split_rows = [dict(r) for r in c.execute("SELECT * FROM split_config").fetchall()]

    return {
        "export_date": _today(),
        "exercises": exercises,
        "sessions": sessions,
        "session_exercises": session_exercises,
        "sets": sets,
        "cardio_entries": cardio,
        "bodyweight_entries": bodyweight,
        "split_config": split_rows,
        "summary": (
            f"Exported {len(sessions)} sessions, {len(sets)} sets, "
            f"{len(bodyweight)} bodyweight entries."
        ),
    }


def tool_import_data(db: Any, data: dict) -> dict:
    """
    Import data from an export. Idempotent — uses INSERT OR IGNORE.
    data: the dict returned by export().
    Use for restoring from backup or migrating from a JSON export.
    WARNING: does not delete existing data — only adds missing records.
    """
    now = _now_iso()
    counts: dict[str, int] = {}

    with db.conn() as c:
        for ex in data.get("exercises", []):
            try:
                c.execute(
                    """
                    INSERT OR IGNORE INTO exercises
                        (id, handle, name, aliases_json, muscle_group, equipment, notes, archived, created_at)
                    VALUES (:id, :handle, :name, :aliases_json, :muscle_group, :equipment, :notes, :archived, :created_at)
                    """,
                    {**ex, "created_at": ex.get("created_at", now)},
                )
            except Exception:
                pass
        counts["exercises"] = len(data.get("exercises", []))

        for sess in data.get("sessions", []):
            try:
                c.execute(
                    "INSERT OR IGNORE INTO sessions (id, date, day_label, notes, created_at) VALUES (:id, :date, :day_label, :notes, :created_at)",
                    {**sess, "created_at": sess.get("created_at", now)},
                )
            except Exception:
                pass
        counts["sessions"] = len(data.get("sessions", []))

        for se in data.get("session_exercises", []):
            try:
                c.execute(
                    "INSERT OR IGNORE INTO session_exercises (id, session_id, exercise_id, raw_name, note, sort_order) VALUES (:id, :session_id, :exercise_id, :raw_name, :note, :sort_order)",
                    se,
                )
            except Exception:
                pass

        for s in data.get("sets", []):
            try:
                c.execute(
                    "INSERT OR IGNORE INTO sets (id, session_exercise_id, reps, weight_lbs, skipped, sort_order) VALUES (:id, :session_exercise_id, :reps, :weight_lbs, :skipped, :sort_order)",
                    s,
                )
            except Exception:
                pass
        counts["sets"] = len(data.get("sets", []))

        for ce in data.get("cardio_entries", []):
            try:
                c.execute(
                    "INSERT OR IGNORE INTO cardio_entries (id, session_id, activity, duration_minutes, notes) VALUES (:id, :session_id, :activity, :duration_minutes, :notes)",
                    ce,
                )
            except Exception:
                pass

        for bw in data.get("bodyweight_entries", []):
            try:
                c.execute(
                    "INSERT OR IGNORE INTO bodyweight_entries (id, date, weight_lbs, notes, created_at) VALUES (:id, :date, :weight_lbs, :notes, :created_at)",
                    {**bw, "created_at": bw.get("created_at", now)},
                )
            except Exception:
                pass
        counts["bodyweight_entries"] = len(data.get("bodyweight_entries", []))

        for sc in data.get("split_config", []):
            try:
                c.execute(
                    "INSERT OR REPLACE INTO split_config (key, value) VALUES (:key, :value)", sc
                )
            except Exception:
                pass

    return {
        "imported": counts,
        "summary": (
            f"Imported: {counts.get('sessions', 0)} sessions, "
            f"{counts.get('sets', 0)} sets, "
            f"{counts.get('bodyweight_entries', 0)} bodyweight entries."
        ),
    }
