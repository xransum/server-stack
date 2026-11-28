"""
server.py — MCP server entry point for liftbook.

Run:
  uvicorn liftbook.server:app --host 0.0.0.0 --port 8087 --proxy-headers
    --forwarded-allow-ips='*'
"""

from __future__ import annotations

import logging
import os

from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl

from mcp_common.auth import McpAuthProvider
from mcp_common.config import require_env, optional_env, optional_int_env, optional_float_env
from mcp_common.server import build_app, build_token_verifier

from .db import Db
from .tools import (
    tool_add_exercise,
    tool_add_coaching_note,
    tool_add_goal,
    tool_bodyweight_trend,
    tool_delete_bodyweight,
    tool_delete_cardio,
    tool_delete_coaching_note,
    tool_delete_exercise,
    tool_delete_goal,
    tool_delete_session,
    tool_delete_session_exercise,
    tool_delete_set,
    tool_exercise_history,
    tool_export,
    tool_get_bodyweight,
    tool_get_cardio,
    tool_get_coaching_context,
    tool_get_coaching_note,
    tool_get_exercise,
    tool_get_session,
    tool_import_data,
    tool_last_session,
    tool_list_bodyweight,
    tool_list_cardio,
    tool_list_coaching_notes,
    tool_list_exercises,
    tool_list_goals,
    tool_list_sessions,
    tool_log_bodyweight,
    tool_log_cardio,
    tool_log_sets,
    tool_next_split_day,
    tool_prs,
    tool_set_split,
    tool_suggest_weights,
    tool_update_bodyweight,
    tool_update_cardio,
    tool_update_coaching_note,
    tool_update_exercise,
    tool_update_exercise_note,
    tool_update_goal,
    tool_update_session,
    tool_update_set,
    tool_weekly_volume_by_muscle,
)

log = logging.getLogger(__name__)


def _build_config() -> dict:
    return {
        "public_base_url":        require_env("LIFTBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "db_path":                optional_env("LIFTBOOK_DB_PATH", "/data/liftbook.db"),
        "backup_dir":             optional_env("LIFTBOOK_BACKUP_DIR", "/data/backups"),
        "github_client_id":       require_env("LIFTBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret":   require_env("LIFTBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_user_id": int(require_env("LIFTBOOK_GITHUB_ALLOWED_USER_ID")),
        "discord_webhook":        optional_env("LIFTBOOK_DISCORD_WEBHOOK", ""),
    }


def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()
    os.environ.setdefault("MCP_SERVICE_NAME", "liftbook")

    db = Db(cfg["db_path"])
    auth_provider = McpAuthProvider(
        db=db,
        service_name="liftbook",
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_user_id=cfg["allowed_github_user_id"],
        discord_webhook=cfg["discord_webhook"],
    )

    mcp_url = f"{cfg['public_base_url']}/mcp"
    token_verifier = build_token_verifier(auth_provider, mcp_url)

    mcp = MCPServer(
        "liftbook",
        token_verifier=token_verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(cfg["public_base_url"]),
            resource_server_url=AnyHttpUrl(mcp_url),
            required_scopes=[],
            validate_token_resource=True,
        ),
    )

    # -----------------------------------------------------------------------
    # Register tools
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_exercises(
        query: str | None = None,
        muscle_group: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List canonical exercises. Prefer handles when referencing exercises.
        query: text search over name, handle, aliases.
        muscle_group: chest | back | legs | shoulders | arms | core.
        If unsure of a handle, use list_exercises(query='bench') first.
        """
        return tool_list_exercises(db, query=query, muscle_group=muscle_group,
                                   include_archived=include_archived, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_exercise(ref: str) -> dict:
        """
        Get full detail for an exercise by handle, name, or UUID.
        Prefer handles: get_exercise('barbell-bench-press').
        """
        return tool_get_exercise(db, ref)

    @mcp.tool()
    def add_exercise(
        name: str,
        muscle_group: str | None = None,
        equipment: str | None = None,
        aliases: list[str] | None = None,
        notes: str | None = None,
        handle: str | None = None,
    ) -> dict:
        """
        Add a new exercise to the canonical list.
        muscle_group: chest | back | legs | shoulders | arms | core.
        equipment: barbell | dumbbell | cable | machine | bodyweight.
        aliases: alternate names (e.g. ['DB Press', 'Flat Press']).
        """
        return tool_add_exercise(db, name, muscle_group=muscle_group,
                                 equipment=equipment, aliases=aliases,
                                 notes=notes, handle=handle)

    @mcp.tool()
    def update_exercise(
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
        Only provide fields you want to change.
        """
        return tool_update_exercise(db, ref, name=name, handle=handle,
                                    aliases=aliases, muscle_group=muscle_group,
                                    equipment=equipment, notes=notes, archived=archived)

    @mcp.tool()
    def log_sets(
        date: str,
        exercise: str,
        sets: list[dict],
        day_label: str | None = None,
        session_notes: str | None = None,
        exercise_note: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        """
        Batch log sets for one exercise. Creates or reuses a session for the date.
        date: YYYY-MM-DD (local date).
        exercise: handle, name, or UUID. Prefer handles: 'barbell-bench-press'.
        sets: list of {reps: int, weight_lbs: float, skipped?: bool}.
        day_label: Push | Pull | Legs | Upper | Lower | etc.
        exercise_note: per-exercise note — stack maxed, form cues, assumed bar weight.
                       These notes carry important history; always log them.
        session_id: optional UUID for idempotency across retries.
        """
        return tool_log_sets(db, date=date, exercise=exercise, sets=sets,
                             day_label=day_label, session_notes=session_notes,
                             exercise_note=exercise_note, session_id=session_id)

    @mcp.tool()
    def log_cardio(
        date: str,
        activity: str,
        duration_minutes: int | None = None,
        notes: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        """
        Log a cardio entry for a session.
        date: YYYY-MM-DD. Session is created or reused from that date.
        activity: treadmill | elliptical | bike | row | walk | run | other.
        """
        return tool_log_cardio(db, date=date, activity=activity,
                               duration_minutes=duration_minutes,
                               notes=notes, session_id=session_id)

    @mcp.tool()
    def log_bodyweight(
        weight_lbs: float,
        date: str | None = None,
        notes: str | None = None,
    ) -> dict:
        """
        Log daily bodyweight in lbs. Idempotent — updates if entry exists for date.
        date: YYYY-MM-DD (defaults to today).
        Goal context: tracking for fat loss. Log daily for accurate trends.
        """
        from liftbook.tools import _today
        return tool_log_bodyweight(db, date=date or _today(),
                                   weight_lbs=weight_lbs, notes=notes)

    @mcp.tool(annotations={"readOnlyHint": True})
    def last_session(day_label: str | None = None) -> dict:
        """
        Return the most recent session with full exercise and set detail.
        day_label: optional filter (e.g. 'Push') to get the last Push session.
        """
        return tool_last_session(db, day_label=day_label)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_sessions(
        limit: int = 20,
        day_label: str | None = None,
    ) -> dict:
        """
        List recent sessions, newest first. Use get_session for full detail.
        day_label: filter by day label.
        """
        return tool_list_sessions(db, limit=limit, day_label=day_label)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_session(session_id: str) -> dict:
        """
        Get full detail for a session: exercises, sets, cardio, notes.
        """
        return tool_get_session(db, session_id)

    @mcp.tool()
    def delete_session(session_id: str) -> dict:
        """
        Permanently delete a session and all its data. Cannot be undone.
        """
        return tool_delete_session(db, session_id)

    @mcp.tool()
    def update_session(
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
        return tool_update_session(db, session_id, notes=notes, day_label=day_label)

    @mcp.tool()
    def update_exercise_note(
        session_id: str,
        exercise: str,
        note: str,
    ) -> dict:
        """
        Update the per-exercise note within a session.
        Use this to fix or add notes like 'stack maxed', form cues,
        assumed bar weights, RPE, etc.
        session_id: from list_sessions() or last_session().
        exercise: handle, name, or UUID. Prefer handles.
        note: new note text. Pass empty string to clear.
        """
        return tool_update_exercise_note(db, session_id, exercise, note)

    @mcp.tool(annotations={"readOnlyHint": True})
    def next_split_day() -> dict:
        """
        Return the next day label in the configured split rotation, based on
        the most recently logged session.
        """
        return tool_next_split_day(db)

    @mcp.tool()
    def set_split(days: list[str]) -> dict:
        """
        Set the workout split rotation.
        days: ordered list, e.g. ['Push', 'Pull', 'Legs'] or ['Upper', 'Lower'].
        """
        return tool_set_split(db, days)

    @mcp.tool(annotations={"readOnlyHint": True})
    def exercise_history(exercise: str, limit: int = 10) -> dict:
        """
        Last N sessions for an exercise: sets, weight, reps, date, notes.
        exercise: handle, name, or UUID. Prefer handles.
        Useful for checking progression before logging today's session.
        """
        return tool_exercise_history(db, exercise=exercise, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def prs(
        exercise: str | None = None,
        muscle_group: str | None = None,
    ) -> dict:
        """
        Personal records (heaviest set) per exercise.
        exercise: optional — filter to one exercise.
        muscle_group: optional — filter by muscle group.
        """
        return tool_prs(db, exercise=exercise, muscle_group=muscle_group)

    @mcp.tool(annotations={"readOnlyHint": True})
    def weekly_volume_by_muscle(weeks: int = 4) -> dict:
        """
        Total sets per muscle group per week for the last N weeks.
        Flags weeks below minimum effective volume (10 sets/muscle/week).
        Goal context: fat loss + muscle retention — low volume risks muscle loss.
        """
        return tool_weekly_volume_by_muscle(db, weeks=weeks)

    @mcp.tool(annotations={"readOnlyHint": True})
    def bodyweight_trend(days: int = 30) -> dict:
        """
        Bodyweight trend: rolling 7-day average, total delta, rate per week.
        Goal context: fat loss — target ~1 lb/week loss rate.
        days: lookback window (default 30, max 365).
        """
        return tool_bodyweight_trend(db, days=days)

    @mcp.tool(annotations={"readOnlyHint": True})
    def suggest_weights(exercise: str) -> dict:
        """
        Rule-based weight/rep suggestion for an exercise.
        Goal context: fat loss + muscle retention — hold weight/reps, don't
        chase PRs on a cut. Alerts on consecutive strength drops.
        exercise: handle, name, or UUID. Prefer handles.
        """
        return tool_suggest_weights(db, exercise=exercise)

    @mcp.tool(annotations={"readOnlyHint": True})
    def export() -> dict:
        """
        Full JSON export of all liftbook data: exercises, sessions, sets,
        cardio, bodyweight, split config. Use before migrations or as backup.
        """
        return tool_export(db)

    @mcp.tool()
    def import_data(data: dict) -> dict:
        """
        Import data from an export() result. Idempotent — INSERT OR IGNORE.
        Does not delete existing data. Use for restoring from backup or
        importing workout history from a JSON export.
        """
        return tool_import_data(db, data)

    # -----------------------------------------------------------------------
    # Gap-fill tools
    # -----------------------------------------------------------------------

    @mcp.tool()
    def delete_exercise(ref: str, hard: bool = False) -> dict:
        """
        Delete an exercise. Soft delete (default) archives it; history preserved.
        Hard delete (hard=True) permanently removes it.
        ref: handle, name, or UUID. Prefer handles.
        """
        return tool_delete_exercise(db, ref, hard=hard)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_bodyweight(
        limit: int = 30,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict:
        """List bodyweight entries newest first. Filter by date range."""
        return tool_list_bodyweight(db, limit=limit, start_date=start_date, end_date=end_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_bodyweight(date: str) -> dict:
        """Get a single bodyweight entry by date (YYYY-MM-DD)."""
        return tool_get_bodyweight(db, date)

    @mcp.tool()
    def update_bodyweight(
        date: str,
        weight_lbs: float | None = None,
        notes: str | None = None,
    ) -> dict:
        """Correct a bodyweight entry. date: YYYY-MM-DD."""
        return tool_update_bodyweight(db, date, weight_lbs=weight_lbs, notes=notes)

    @mcp.tool()
    def delete_bodyweight(date: str) -> dict:
        """Permanently delete a bodyweight entry by date (YYYY-MM-DD)."""
        return tool_delete_bodyweight(db, date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_cardio(limit: int = 20, session_id: str | None = None) -> dict:
        """List cardio entries newest first. Filter by session_id."""
        return tool_list_cardio(db, limit=limit, session_id=session_id)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_cardio(entry_id: str) -> dict:
        """Get a single cardio entry by id."""
        return tool_get_cardio(db, entry_id)

    @mcp.tool()
    def update_cardio(
        entry_id: str,
        activity: str | None = None,
        duration_minutes: int | None = None,
        notes: str | None = None,
    ) -> dict:
        """Correct a cardio entry."""
        return tool_update_cardio(db, entry_id, activity=activity,
                                  duration_minutes=duration_minutes, notes=notes)

    @mcp.tool()
    def delete_cardio(entry_id: str) -> dict:
        """Permanently delete a cardio entry."""
        return tool_delete_cardio(db, entry_id)

    @mcp.tool()
    def update_set(
        set_id: str,
        reps: int | None = None,
        weight_lbs: float | None = None,
        skipped: bool | None = None,
    ) -> dict:
        """
        Correct a specific set. set_id from get_session().
        Use this to fix a wrong rep count or weight without deleting the session.
        """
        return tool_update_set(db, set_id, reps=reps, weight_lbs=weight_lbs, skipped=skipped)

    @mcp.tool()
    def delete_set(set_id: str) -> dict:
        """
        Remove a specific set. set_id from get_session().
        Use this to remove an accidental set without deleting the whole session.
        """
        return tool_delete_set(db, set_id)

    @mcp.tool()
    def delete_session_exercise(session_exercise_id: str) -> dict:
        """
        Remove one exercise entry from a session (cascades to its sets).
        Use when you logged the wrong exercise. session_exercise_id from get_session().
        """
        return tool_delete_session_exercise(db, session_exercise_id)

    # -----------------------------------------------------------------------
    # Coaching tools
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_coaching_context() -> dict:
        """
        Get full coaching context. CALL THIS AT THE START OF EVERY LIFTBOOK
        CONVERSATION before doing anything else. Returns active goals, all
        coaching notes, bodyweight trend, training recency, top PRs, and open
        flags. This is the persistent memory that survives context compaction.
        Never ask Kevin to repeat information that is in this context.
        """
        return tool_get_coaching_context(db)

    @mcp.tool()
    def add_coaching_note(
        category: str,
        title: str,
        content: str,
        tags: list[str] | None = None,
        expires_at: str | None = None,
    ) -> dict:
        """
        Store a coaching note. Call this proactively when you observe something
        worth remembering: preferences stated, patterns noticed, equipment limits,
        injury flags, things that have or haven't worked.
        category: goal | injury | equipment | preference | observation | flag
        expires_at: optional YYYY-MM-DD for time-bound notes (injuries, etc.).
        """
        return tool_add_coaching_note(db, category, title, content,
                                      tags=tags, expires_at=expires_at)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_coaching_note(ref: str) -> dict:
        """Get a coaching note by handle, title fragment, or id."""
        return tool_get_coaching_note(db, ref)

    @mcp.tool()
    def update_coaching_note(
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
        return tool_update_coaching_note(db, ref, title=title, content=content,
                                         category=category, tags=tags,
                                         active=active, expires_at=expires_at)

    @mcp.tool()
    def delete_coaching_note(ref: str) -> dict:
        """
        Permanently delete a coaching note. Prefer update with active=False to archive.
        """
        return tool_delete_coaching_note(db, ref)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_coaching_notes(
        category: str | None = None,
        include_archived: bool = False,
        tags: list[str] | None = None,
    ) -> dict:
        """
        List coaching notes grouped by category.
        category: goal|injury|equipment|preference|observation|flag
        """
        return tool_list_coaching_notes(db, category=category,
                                        include_archived=include_archived, tags=tags)

    @mcp.tool()
    def add_goal(
        type: str,
        title: str,
        description: str,
        target_value: float | None = None,
        target_unit: str | None = None,
        target_date: str | None = None,
    ) -> dict:
        """
        Add a goal. type: 'primary' (e.g. target weight) or 'process'
        (e.g. train 4x/week). Include what Claude should track against it
        in the description.
        """
        return tool_add_goal(db, type=type, title=title, description=description,
                             target_value=target_value, target_unit=target_unit,
                             target_date=target_date)

    @mcp.tool()
    def update_goal(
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
        return tool_update_goal(db, ref, title=title, description=description,
                                target_value=target_value, target_date=target_date,
                                status=status)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_goals(status: str | None = None) -> dict:
        """
        List goals. status: active | achieved | abandoned.
        Defaults to active goals only.
        """
        return tool_list_goals(db, status=status)

    @mcp.tool()
    def delete_goal(ref: str) -> dict:
        """
        Permanently delete a goal. Prefer update_goal with status='abandoned'.
        """
        return tool_delete_goal(db, ref)

    # -----------------------------------------------------------------------
    # Assemble app via mcp_common factory
    # -----------------------------------------------------------------------

    return build_app(
        mcp=mcp,
        auth_provider=auth_provider,
        public_base_url=cfg["public_base_url"],
        service_name="liftbook",
        db_path=cfg["db_path"],
        backup_dir=cfg["backup_dir"],
        discord_webhook=cfg["discord_webhook"],
    )


app = create_app()
