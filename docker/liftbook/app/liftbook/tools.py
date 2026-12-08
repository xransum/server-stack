"""
tools.py — All MCP tool implementations for liftbook.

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

        if cfg_row is None:
            return {
                "status": "no_split_configured",
                "message": "No workout split is configured. Use set_split(['Push', 'Pull', 'Legs']) or similar to get started.",
            }

        split = json.loads(cfg_row["value"])
        if not split:
            return {
                "status": "no_split_configured",
                "message": "No workout split is configured. Use set_split(['Push', 'Pull', 'Legs']) or similar to get started.",
            }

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
        trend_note = "Losing weight rapidly (>2 lbs/week)."
    elif -1.5 <= rate <= -0.5:
        trend_note = "Losing weight steadily (~1 lb/week)."
    elif rate > 0.5:
        trend_note = "Gaining weight."
    elif -0.5 < rate < 0.5:
        trend_note = "Weight maintaining."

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
    Rule-based weight/rep suggestion for an exercise based on recent training history.
    - If last session same as the one before: suggest same weight, same reps.
    - If weight dropped 2+ consecutive sessions: alert on possible strength decline.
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
        "note": "Suggestion based on your recent training history.",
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


# ---------------------------------------------------------------------------
# Gap-fill tools: exercise delete, bodyweight CRUD, cardio CRUD,
#                 set/session_exercise edit/delete
# ---------------------------------------------------------------------------

def tool_delete_exercise(db: Any, ref: str, hard: bool = False) -> dict:
    """
    Delete an exercise from the canonical list.
    Soft delete (default) sets archived=True — exercise hidden from list but
    history is preserved. Hard delete (hard=True) permanently removes the
    exercise; only safe if no sessions reference it.
    ref: handle, name, or UUID. Prefer handles.
    Restore a soft-deleted exercise with update_exercise(ref, archived=False).
    """
    from .db import resolve_exercise, ExerciseNotFoundError, ExerciseAmbiguousError
    try:
        with db.conn() as c:
            ex = resolve_exercise(ref, c)
    except ExerciseNotFoundError as e:
        raise ValueError(str(e)) from e
    except ExerciseAmbiguousError as e:
        raise ValueError(str(e)) from e

    if hard:
        with db.conn() as c:
            c.execute("DELETE FROM exercises WHERE id = ?", (ex["id"],))
        return {
            "id": ex["id"], "handle": ex["handle"], "name": ex["name"],
            "deleted": True, "hard": True,
            "summary": f"Permanently deleted exercise '{ex['name']}'.",
        }
    else:
        with db.conn() as c:
            c.execute("UPDATE exercises SET archived = 1 WHERE id = ?", (ex["id"],))
        return {
            "id": ex["id"], "handle": ex["handle"], "name": ex["name"],
            "archived": True,
            "summary": f"Archived '{ex['name']}'. Restore with update_exercise('{ex['handle']}', archived=False).",
        }


def tool_list_bodyweight(
    db: Any,
    limit: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """
    List bodyweight entries, newest first.
    start_date / end_date: YYYY-MM-DD to filter a date range.
    limit: max entries (default 30, max 365).
    """
    limit = min(max(1, limit), 365)
    with db.conn() as c:
        where, params = [], []
        if start_date:
            where.append("date >= ?"); params.append(start_date)
        if end_date:
            where.append("date <= ?"); params.append(end_date)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = c.execute(
            f"SELECT * FROM bodyweight_entries {where_sql} ORDER BY date DESC LIMIT ?",
            params + [limit],
        ).fetchall()
    entries = [dict(r) for r in rows]
    return {"entries": entries, "count": len(entries), "summary": f"{len(entries)} weigh-in(s)."}


def tool_get_bodyweight(db: Any, date: str) -> dict:
    """
    Get a single bodyweight entry by date (YYYY-MM-DD).
    """
    with db.conn() as c:
        row = c.execute("SELECT * FROM bodyweight_entries WHERE date = ?", (date,)).fetchone()
    if not row:
        raise ValueError(f"No bodyweight entry for {date}.")
    return dict(row)


def tool_update_bodyweight(
    db: Any,
    date: str,
    weight_lbs: float | None = None,
    notes: str | None = None,
) -> dict:
    """
    Update a bodyweight entry. At least one field required.
    date: YYYY-MM-DD of the entry to update.
    """
    updates: dict = {}
    if weight_lbs is not None:
        updates["weight_lbs"] = weight_lbs
    if notes is not None:
        updates["notes"] = notes
    if not updates:
        raise ValueError("Provide weight_lbs or notes to update.")
    with db.conn() as c:
        row = c.execute("SELECT id FROM bodyweight_entries WHERE date = ?", (date,)).fetchone()
        if not row:
            raise ValueError(f"No bodyweight entry for {date}.")
        sets_sql = ", ".join(f"{k} = ?" for k in updates)
        c.execute(f"UPDATE bodyweight_entries SET {sets_sql} WHERE date = ?",
                  list(updates.values()) + [date])
    return {
        "date": date, **updates,
        "summary": f"Updated bodyweight entry for {date}.",
    }


def tool_delete_bodyweight(db: Any, date: str) -> dict:
    """
    Permanently delete a bodyweight entry by date (YYYY-MM-DD).
    """
    with db.conn() as c:
        row = c.execute("SELECT id, weight_lbs FROM bodyweight_entries WHERE date = ?", (date,)).fetchone()
        if not row:
            raise ValueError(f"No bodyweight entry for {date}.")
        c.execute("DELETE FROM bodyweight_entries WHERE date = ?", (date,))
    return {"date": date, "summary": f"Deleted bodyweight entry for {date}."}


def tool_list_cardio(
    db: Any,
    limit: int = 20,
    session_id: str | None = None,
) -> dict:
    """
    List cardio entries, newest first.
    session_id: optional filter to one session.
    limit: max entries (default 20, max 100).
    """
    limit = min(max(1, limit), 100)
    with db.conn() as c:
        if session_id:
            rows = c.execute(
                """SELECT ce.*, s.date FROM cardio_entries ce
                   JOIN sessions s ON ce.session_id = s.id
                   WHERE ce.session_id = ? ORDER BY s.date DESC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT ce.*, s.date FROM cardio_entries ce
                   JOIN sessions s ON ce.session_id = s.id
                   ORDER BY s.date DESC LIMIT ?""",
                (limit,),
            ).fetchall()
    entries = [dict(r) for r in rows]
    return {"entries": entries, "count": len(entries), "summary": f"{len(entries)} cardio entry/entries."}


def tool_get_cardio(db: Any, entry_id: str) -> dict:
    """Get a single cardio entry by id."""
    with db.conn() as c:
        row = c.execute(
            "SELECT ce.*, s.date FROM cardio_entries ce JOIN sessions s ON ce.session_id = s.id WHERE ce.id = ?",
            (entry_id,),
        ).fetchone()
    if not row:
        raise ValueError(f"Cardio entry '{entry_id}' not found.")
    return dict(row)


def tool_update_cardio(
    db: Any,
    entry_id: str,
    activity: str | None = None,
    duration_minutes: int | None = None,
    notes: str | None = None,
) -> dict:
    """Update a cardio entry. Provide fields to change."""
    updates: dict = {}
    if activity is not None:
        updates["activity"] = activity
    if duration_minutes is not None:
        updates["duration_minutes"] = duration_minutes
    if notes is not None:
        updates["notes"] = notes
    if not updates:
        raise ValueError("Provide at least one field to update.")
    with db.conn() as c:
        row = c.execute("SELECT id FROM cardio_entries WHERE id = ?", (entry_id,)).fetchone()
        if not row:
            raise ValueError(f"Cardio entry '{entry_id}' not found.")
        sets_sql = ", ".join(f"{k} = ?" for k in updates)
        c.execute(f"UPDATE cardio_entries SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [entry_id])
    return {"entry_id": entry_id, **updates, "summary": "Cardio entry updated."}


def tool_delete_cardio(db: Any, entry_id: str) -> dict:
    """Permanently delete a cardio entry."""
    with db.conn() as c:
        row = c.execute("SELECT activity FROM cardio_entries WHERE id = ?", (entry_id,)).fetchone()
        if not row:
            raise ValueError(f"Cardio entry '{entry_id}' not found.")
        c.execute("DELETE FROM cardio_entries WHERE id = ?", (entry_id,))
    return {"entry_id": entry_id, "summary": f"Deleted cardio entry ({row['activity']})."}


def tool_update_set(
    db: Any,
    set_id: str,
    reps: int | None = None,
    weight_lbs: float | None = None,
    skipped: bool | None = None,
) -> dict:
    """
    Correct a specific set within a session.
    set_id: from get_session() — each set has an id field.
    Use this to fix a wrong rep count or weight without deleting the session.
    """
    updates: dict = {}
    if reps is not None:
        updates["reps"] = reps
    if weight_lbs is not None:
        updates["weight_lbs"] = weight_lbs
    if skipped is not None:
        updates["skipped"] = 1 if skipped else 0
    if not updates:
        raise ValueError("Provide reps, weight_lbs, or skipped to update.")
    with db.conn() as c:
        row = c.execute("SELECT id FROM sets WHERE id = ?", (set_id,)).fetchone()
        if not row:
            raise ValueError(f"Set '{set_id}' not found.")
        sets_sql = ", ".join(f"{k} = ?" for k in updates)
        c.execute(f"UPDATE sets SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [set_id])
    return {"set_id": set_id, **updates, "summary": "Set updated."}


def tool_delete_set(db: Any, set_id: str) -> dict:
    """
    Remove a specific set from a session.
    Use this to remove an accidentally logged set without deleting the whole session.
    set_id: from get_session().
    """
    with db.conn() as c:
        row = c.execute("SELECT reps, weight_lbs FROM sets WHERE id = ?", (set_id,)).fetchone()
        if not row:
            raise ValueError(f"Set '{set_id}' not found.")
        c.execute("DELETE FROM sets WHERE id = ?", (set_id,))
    return {
        "set_id": set_id,
        "summary": f"Deleted set ({row['reps']} reps @ {row['weight_lbs']} lbs).",
    }


def tool_delete_session_exercise(db: Any, session_exercise_id: str) -> dict:
    """
    Remove one exercise entry from a session, including all its sets.
    Use this when you logged the wrong exercise in a session.
    session_exercise_id: the 'id' field from get_session() exercises list.
    ON DELETE CASCADE removes all sets for this entry automatically.
    """
    with db.conn() as c:
        row = c.execute(
            """SELECT se.id, e.name, e.handle
               FROM session_exercises se JOIN exercises e ON se.exercise_id = e.id
               WHERE se.id = ?""",
            (session_exercise_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Session exercise '{session_exercise_id}' not found.")
        c.execute("DELETE FROM session_exercises WHERE id = ?", (session_exercise_id,))
    return {
        "session_exercise_id": session_exercise_id,
        "exercise": row["name"],
        "summary": f"Removed {row['name']} from session (and all its sets).",
    }


# ---------------------------------------------------------------------------
# Coaching tools
# ---------------------------------------------------------------------------

def tool_get_coaching_context(db: Any) -> dict:
    """
    Get full coaching context for this session. Call this at the start of
    every liftbook conversation to orient yourself without asking the user to
    repeat anything. Returns active goals, coaching notes, bodyweight trend,
    training recency, top PRs, and any active flags.
    This is the single source of truth for all persistent coaching knowledge.
    """
    from datetime import date, timedelta
    import json

    with db.conn() as c:
        # Goals
        goals = [dict(r) for r in c.execute(
            "SELECT * FROM goals WHERE status = 'active' ORDER BY type DESC, created_at"
        ).fetchall()]

        # Coaching notes grouped by category (active, non-expired)
        today = date.today().isoformat()
        notes_rows = c.execute(
            """SELECT * FROM coaching_notes
               WHERE active = 1 AND (expires_at IS NULL OR expires_at > ?)
               ORDER BY category, created_at""",
            (today,),
        ).fetchall()
        notes_by_category: dict[str, list] = {}
        flags = []
        for r in notes_rows:
            n = dict(r)
            n["tags"] = json.loads(n.get("tags_json") or "[]")
            notes_by_category.setdefault(n["category"], []).append(n)
            if n["category"] == "flag":
                flags.append(n)

        # Bodyweight trend
        bw_rows = c.execute(
            "SELECT date, weight_lbs FROM bodyweight_entries ORDER BY date DESC LIMIT 30"
        ).fetchall()
        bw_entries = [dict(r) for r in bw_rows]

        bw_summary: dict = {
            "entries_count": len(bw_entries),
            "latest": bw_entries[0] if bw_entries else None,
            "7d_avg": None,
            "rate_lbs_per_week": None,
            "lbs_to_target": None,
            "estimated_weeks_to_target": None,
            "flags": [],
        }

        # Find primary goal target if set
        primary_goal = c.execute(
            "SELECT target_value, target_unit FROM goals WHERE type = 'primary' AND status = 'active' ORDER BY created_at LIMIT 1"
        ).fetchone()
        target_value = float(primary_goal["target_value"]) if primary_goal and primary_goal["target_value"] else None

        if len(bw_entries) >= 3:
            recent = bw_entries[:7]
            avg = round(sum(e["weight_lbs"] for e in recent) / len(recent), 1)
            bw_summary["7d_avg"] = avg

            if target_value is not None:
                bw_summary["lbs_to_target"] = round(avg - target_value, 1)

            if len(bw_entries) >= 7:
                oldest = bw_entries[-1]
                newest = bw_entries[0]
                n_days = max(1, (date.fromisoformat(newest["date"]) -
                                 date.fromisoformat(oldest["date"])).days)
                delta = newest["weight_lbs"] - oldest["weight_lbs"]
                rate = round(delta / n_days * 7, 2)
                bw_summary["rate_lbs_per_week"] = rate
                if rate < -2.0:
                    bw_summary["flags"].append(
                        "Losing >2 lbs/week — monitor for excessive rate."
                    )
                elif target_value is not None and rate > -0.1 and avg > target_value:
                    bw_summary["flags"].append(
                        f"Weight stalled for {n_days} days. Consider reviewing nutrition targets."
                    )
                if target_value is not None and abs(rate) > 0.1 and avg > target_value:
                    weeks = round((avg - target_value) / abs(rate), 0) if rate < 0 else None
                    bw_summary["estimated_weeks_to_target"] = weeks

        # Training recency
        seven_days_ago = (date.today() - timedelta(days=7)).isoformat()
        recent_sessions = c.execute(
            "SELECT id, date, day_label FROM sessions WHERE date >= ? ORDER BY date DESC",
            (seven_days_ago,),
        ).fetchall()
        last_session = c.execute(
            "SELECT id, date, day_label, notes FROM sessions ORDER BY date DESC LIMIT 1"
        ).fetchone()

        training_flags = []
        if len(recent_sessions) < 3:
            training_flags.append(
                f"Only {len(recent_sessions)} session(s) in the last 7 days. Goal is 4x/week."
            )

        # Top 5 PRs
        pr_rows = c.execute(
            """SELECT e.name, e.handle, MAX(s.weight_lbs) AS best_weight, s.reps AS reps
               FROM sets s
               JOIN session_exercises se ON s.session_exercise_id = se.id
               JOIN exercises e ON se.exercise_id = e.id
               WHERE s.skipped = 0 AND s.weight_lbs > 0
               GROUP BY e.id ORDER BY best_weight DESC LIMIT 5"""
        ).fetchall()

    return {
        "goals": goals,
        "coaching_notes": notes_by_category,
        "bodyweight": bw_summary,
        "training": {
            "last_session": dict(last_session) if last_session else None,
            "sessions_last_7_days": len(recent_sessions),
            "flags": training_flags,
        },
        "prs_top5": [dict(r) for r in pr_rows],
        "open_flags": flags,
        "summary": (
            f"{len(goals)} active goal(s). "
            f"Bodyweight: {bw_summary['latest']['weight_lbs'] if bw_summary['latest'] else 'no data'} lbs. "
            f"{len(recent_sessions)} session(s) in last 7 days. "
            f"{len(flags)} open flag(s)."
        ),
    }


def tool_add_coaching_note(
    db: Any,
    category: str,
    title: str,
    content: str,
    tags: list[str] | None = None,
    expires_at: str | None = None,
) -> dict:
    """
    Store a coaching note. Claude calls this to persist anything worth
    remembering across sessions — preferences, observations, equipment notes,
    injury flags, patterns noticed in the data.
    category: goal | injury | equipment | preference | observation | flag
    title: short descriptive title (used as handle base).
    content: full detail — be thorough, this is the persistent record.
    tags: optional list for filtering (e.g. ['chest', 'exercise']).
    expires_at: optional YYYY-MM-DD for time-bound notes (e.g. injuries).
    """
    from mcp_common.db import generate_handle
    import json
    now = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()

    valid_categories = {"goal", "injury", "equipment", "preference", "observation", "flag"}
    if category not in valid_categories:
        raise ValueError(f"Invalid category '{category}'. Valid: {sorted(valid_categories)}")

    with db.conn() as c:
        existing_handles = {r[0] for r in c.execute(
            "SELECT handle FROM coaching_notes WHERE handle IS NOT NULL"
        ).fetchall()}
    handle = generate_handle(title, existing_handles)

    nid = __import__('uuid').uuid4().__str__()
    with db.conn() as c:
        c.execute(
            """INSERT INTO coaching_notes
               (id, handle, category, title, content, tags_json, active, expires_at,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,1,?,?,?)""",
            (nid, handle, category, title, content,
             json.dumps(tags or []), expires_at, now, now),
        )
    return {
        "id": nid, "handle": handle, "category": category, "title": title,
        "summary": f"Stored coaching note '{title}' ({category}).",
    }


def tool_get_coaching_note(db: Any, ref: str) -> dict:
    """Get a coaching note by handle, title, or id."""
    from mcp_common.db import resolve_entity, EntityNotFoundError, EntityAmbiguousError
    import json
    try:
        with db.conn() as c:
            note = resolve_entity(ref, c, "coaching_notes", place_id_col=None,
                                  handle_col="handle", aliases_col="tags_json",
                                  name_col="title")
    except EntityNotFoundError as e:
        raise ValueError(str(e)) from e
    except EntityAmbiguousError as e:
        raise ValueError(str(e)) from e
    note["tags"] = json.loads(note.get("tags_json") or "[]")
    return note


def tool_update_coaching_note(
    db: Any,
    ref: str,
    title: str | None = None,
    content: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    active: bool | None = None,
    expires_at: str | None = None,
) -> dict:
    """
    Update a coaching note. Use active=False to archive, active=True to restore.
    ref: handle, title fragment, or id.
    """
    from mcp_common.db import resolve_entity, EntityNotFoundError, EntityAmbiguousError
    import json
    try:
        with db.conn() as c:
            note = resolve_entity(ref, c, "coaching_notes", place_id_col=None,
                                  handle_col="handle", aliases_col="tags_json",
                                  name_col="title")
    except EntityNotFoundError as e:
        raise ValueError(str(e)) from e
    except EntityAmbiguousError as e:
        raise ValueError(str(e)) from e

    updates: dict = {}
    if title is not None:
        updates["title"] = title
    if content is not None:
        updates["content"] = content
    if category is not None:
        updates["category"] = category
    if tags is not None:
        updates["tags_json"] = json.dumps(tags)
    if active is not None:
        updates["active"] = 1 if active else 0
    if expires_at is not None:
        updates["expires_at"] = expires_at
    if not updates:
        raise ValueError("No fields to update.")

    now = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()
    updates["updated_at"] = now
    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE coaching_notes SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [note["id"]])
    return {
        "id": note["id"], "handle": note["handle"],
        "updated_fields": list(updates.keys()),
        "summary": f"Updated coaching note '{note['title']}'.",
    }


def tool_delete_coaching_note(db: Any, ref: str) -> dict:
    """
    Permanently delete a coaching note. Prefer update with active=False to archive.
    ref: handle, title fragment, or id.
    """
    from mcp_common.db import resolve_entity, EntityNotFoundError, EntityAmbiguousError
    try:
        with db.conn() as c:
            note = resolve_entity(ref, c, "coaching_notes", place_id_col=None,
                                  handle_col="handle", aliases_col="tags_json",
                                  name_col="title")
    except EntityNotFoundError as e:
        raise ValueError(str(e)) from e
    except EntityAmbiguousError as e:
        raise ValueError(str(e)) from e
    with db.conn() as c:
        c.execute("DELETE FROM coaching_notes WHERE id = ?", (note["id"],))
    return {"id": note["id"], "handle": note["handle"],
            "summary": f"Deleted coaching note '{note['title']}'."}


def tool_list_coaching_notes(
    db: Any,
    category: str | None = None,
    include_archived: bool = False,
    tags: list[str] | None = None,
) -> dict:
    """
    List coaching notes, grouped by category.
    category: filter to one category (goal|injury|equipment|preference|observation|flag).
    include_archived: include inactive notes (default False).
    tags: filter to notes containing any of these tags.
    """
    import json
    with db.conn() as c:
        where, params = [], []
        if not include_archived:
            where.append("active = 1")
        if category:
            where.append("category = ?"); params.append(category)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = c.execute(
            f"SELECT * FROM coaching_notes {where_sql} ORDER BY category, created_at",
            params,
        ).fetchall()

    notes = []
    for r in rows:
        n = dict(r)
        n["tags"] = json.loads(n.get("tags_json") or "[]")
        if tags and not any(t in n["tags"] for t in tags):
            continue
        notes.append(n)

    grouped: dict[str, list] = {}
    for n in notes:
        grouped.setdefault(n["category"], []).append({
            "id": n["id"], "handle": n["handle"], "title": n["title"],
            "active": bool(n["active"]), "expires_at": n.get("expires_at"),
            "tags": n["tags"],
        })

    return {
        "notes": grouped,
        "total": len(notes),
        "summary": f"{len(notes)} coaching note(s).",
    }


def tool_add_goal(
    db: Any,
    type: str,
    title: str,
    description: str,
    target_value: float | None = None,
    target_unit: str | None = None,
    target_date: str | None = None,
) -> dict:
    """
    Add a new goal.
    type: 'primary' (e.g. target weight) or 'process' (e.g. train 4x/week).
    title: short title.
    description: full context including what Claude should track against it.
    target_value: numeric target (e.g. 182.5 for weight, 4.0 for sessions/week).
    target_unit: unit label (e.g. 'lbs', 'sessions/week').
    target_date: optional YYYY-MM-DD deadline.
    """
    from mcp_common.db import generate_handle
    import uuid
    if type not in ("primary", "process"):
        raise ValueError("type must be 'primary' or 'process'.")
    now = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()
    with db.conn() as c:
        existing = {r[0] for r in c.execute("SELECT handle FROM goals").fetchall()}
    handle = generate_handle(title, existing)
    gid = str(uuid.uuid4())
    with db.conn() as c:
        c.execute(
            """INSERT INTO goals (id, handle, type, title, description, target_value,
               target_unit, target_date, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,'active',?,?)""",
            (gid, handle, type, title, description, target_value,
             target_unit, target_date, now, now),
        )
    return {"id": gid, "handle": handle, "type": type, "title": title,
            "summary": f"Added {type} goal '{title}'."}


def tool_update_goal(
    db: Any,
    ref: str,
    title: str | None = None,
    description: str | None = None,
    target_value: float | None = None,
    target_date: str | None = None,
    status: str | None = None,
) -> dict:
    """
    Update a goal. Use status='achieved' or status='abandoned' to close it.
    ref: handle, title fragment, or id.
    """
    from mcp_common.db import resolve_entity, EntityNotFoundError, EntityAmbiguousError
    try:
        with db.conn() as c:
            goal = resolve_entity(ref, c, "goals", place_id_col=None,
                                  handle_col="handle", aliases_col="title",
                                  name_col="title")
    except EntityNotFoundError as e:
        raise ValueError(str(e)) from e
    except EntityAmbiguousError as e:
        raise ValueError(str(e)) from e

    updates: dict = {}
    if title is not None:
        updates["title"] = title
    if description is not None:
        updates["description"] = description
    if target_value is not None:
        updates["target_value"] = target_value
    if target_date is not None:
        updates["target_date"] = target_date
    if status is not None:
        if status not in ("active", "achieved", "abandoned"):
            raise ValueError("status must be active, achieved, or abandoned.")
        updates["status"] = status
    if not updates:
        raise ValueError("No fields to update.")

    now = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()
    updates["updated_at"] = now
    sets_sql = ", ".join(f"{k} = ?" for k in updates)
    with db.conn() as c:
        c.execute(f"UPDATE goals SET {sets_sql} WHERE id = ?",
                  list(updates.values()) + [goal["id"]])
    return {"id": goal["id"], "handle": goal["handle"],
            "updated_fields": list(updates.keys()),
            "summary": f"Updated goal '{goal['title']}'."}


def tool_list_goals(db: Any, status: str | None = None) -> dict:
    """
    List goals. status: active | achieved | abandoned (default: all active).
    """
    with db.conn() as c:
        if status:
            rows = c.execute("SELECT * FROM goals WHERE status = ? ORDER BY type DESC, created_at",
                             (status,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM goals WHERE status = 'active' ORDER BY type DESC, created_at").fetchall()
    goals = [dict(r) for r in rows]
    return {"goals": goals, "count": len(goals), "summary": f"{len(goals)} goal(s)."}


def tool_delete_goal(db: Any, ref: str) -> dict:
    """
    Permanently delete a goal. Prefer update_goal with status='abandoned'.
    ref: handle, title fragment, or id.
    """
    from mcp_common.db import resolve_entity, EntityNotFoundError, EntityAmbiguousError
    try:
        with db.conn() as c:
            goal = resolve_entity(ref, c, "goals", place_id_col=None,
                                  handle_col="handle", aliases_col="title",
                                  name_col="title")
    except EntityNotFoundError as e:
        raise ValueError(str(e)) from e
    except EntityAmbiguousError as e:
        raise ValueError(str(e)) from e
    with db.conn() as c:
        c.execute("DELETE FROM goals WHERE id = ?", (goal["id"],))
    return {"id": goal["id"], "handle": goal["handle"],
            "summary": f"Deleted goal '{goal['title']}'."}


# ---------------------------------------------------------------------------
# Exercise library tools
# ---------------------------------------------------------------------------

def tool_list_library_exercises(
    query: str | None = None,
    muscle_group: str | None = None,
    equipment: str | None = None,
    limit: int = 50,
) -> dict:
    """
    List exercises from the built-in library.
    query: text search over name, handle, aliases.
    muscle_group: chest | back | legs | shoulders | arms | core.
    equipment: barbell | dumbbell | cable | machine | bodyweight.
    limit: max results (default 50, max 200).
    """
    from .library import EXERCISE_LIBRARY
    limit = min(max(1, limit), 200)
    results = EXERCISE_LIBRARY
    if query:
        q = query.lower()
        results = [
            e for e in results
            if q in e["name"].lower()
            or q in e["handle"]
            or any(q in a.lower() for a in e.get("aliases", []))
        ]
    if muscle_group:
        results = [e for e in results if e.get("muscle_group") == muscle_group.lower()]
    if equipment:
        results = [e for e in results if e.get("equipment") == equipment.lower()]
    return {
        "exercises": results[:limit],
        "total": len(results),
        "summary": f"{len(results)} exercise(s) in library matching your query.",
    }


def tool_add_exercise_from_library(db: Any, ref: str) -> dict:
    """
    Add an exercise from the built-in library to the user's exercise list.
    ref: library handle, name, or alias.
    Idempotent — returns existing exercise if handle already in user's DB.
    """
    from .library import EXERCISE_LIBRARY
    ref_lower = ref.lower().strip()

    # Find in library by handle, name, or alias
    match = None
    for entry in EXERCISE_LIBRARY:
        if (entry["handle"] == ref_lower
                or entry["name"].lower() == ref_lower
                or any(a.lower() == ref_lower for a in entry.get("aliases", []))):
            match = entry
            break
    if match is None:
        # Partial match fallback
        candidates = [
            e for e in EXERCISE_LIBRARY
            if ref_lower in e["name"].lower() or ref_lower in e["handle"]
        ]
        if len(candidates) == 1:
            match = candidates[0]
        elif len(candidates) > 1:
            names = [e["handle"] for e in candidates[:5]]
            raise ValueError(
                f"'{ref}' matches multiple library exercises. Be more specific: "
                + ", ".join(names)
            )
        else:
            raise ValueError(f"No library exercise found for '{ref}'.")

    # Check if already in user's DB
    with db.conn() as c:
        existing = c.execute(
            "SELECT id, handle, name FROM exercises WHERE handle = ? AND archived = 0",
            (match["handle"],),
        ).fetchone()
    if existing:
        return {
            "id": existing["id"],
            "handle": existing["handle"],
            "name": existing["name"],
            "already_exists": True,
            "summary": f"Exercise '{existing['name']}' already in your list.",
        }

    return tool_add_exercise(
        db,
        name=match["name"],
        muscle_group=match.get("muscle_group"),
        equipment=match.get("equipment"),
        aliases=match.get("aliases", []) or None,
        notes=None,
        handle=match["handle"],
    )


def tool_list_split_templates() -> dict:
    """
    List built-in workout split templates.
    Use tool_apply_split_template to apply one.
    """
    from .library import SPLIT_TEMPLATES
    return {
        "templates": SPLIT_TEMPLATES,
        "count": len(SPLIT_TEMPLATES),
        "summary": f"{len(SPLIT_TEMPLATES)} split template(s) available.",
    }


def tool_apply_split_template(db: Any, template_ref: str) -> dict:
    """
    Apply a built-in split template to the user's split configuration.
    template_ref: template handle or name (e.g. 'push-pull-legs').
    """
    from .library import SPLIT_TEMPLATES
    ref_lower = template_ref.lower().strip()

    match = None
    for t in SPLIT_TEMPLATES:
        if t["handle"] == ref_lower or t["name"].lower() == ref_lower:
            match = t
            break
    if match is None:
        candidates = [t for t in SPLIT_TEMPLATES if ref_lower in t["handle"] or ref_lower in t["name"].lower()]
        if len(candidates) == 1:
            match = candidates[0]
        elif len(candidates) > 1:
            names = [t["handle"] for t in candidates]
            raise ValueError(f"'{template_ref}' matches multiple templates: {', '.join(names)}")
        else:
            handles = [t["handle"] for t in SPLIT_TEMPLATES]
            raise ValueError(
                f"No split template found for '{template_ref}'. "
                f"Available: {', '.join(handles)}"
            )

    result = tool_set_split(db, match["days"])
    return {
        **result,
        "template": match["handle"],
        "template_name": match["name"],
        "summary": f"Applied '{match['name']}' split template: {' / '.join(match['days'])}.",
    }


