# liftbook

**Status: planned, not built.**

Personal MCP server for workout and body tracking. Part of the personal MCP fleet —
see `docs/mcp-roadmap.md` for context and build order.

---

## Why This Exists

Workout data currently lives in a claude.ai artifact database with no durable storage,
no query tools, and no history across sessions. Claude can suggest a weight or rep
target based on the last session in context, but has no access to trends, PRs, or
volume by muscle group across time. liftbook gives Claude persistent, queryable access
to the full training history so suggestions are based on real data rather than the
current session's context window.

The goal context is **fat loss with muscle retention**: suggestions should favour
holding weight and reps, alert on strength drops (potential muscle loss signal), flag
low weekly volume per muscle group, and track bodyweight trend.

---

## Existing Data

Three sessions exist in a claude.ai artifact database with the following shape:

```json
{
  "date": "YYYY-MM-DD",
  "day": "Push / Pull / Legs / etc.",
  "notes": "free text",
  "exercises": [
    {
      "name": "Incline DB Press",
      "note": "free text per exercise",
      "sets": [{"r": 10, "w": 70}]
    }
  ]
}
```

**Findings:**
- Exercise names are inconsistent across sessions (e.g. "Incline DB" vs "Incline
  Dumbbell Press" vs "Incline Press"). A canonical exercise list with aliases is needed,
  seeded from the gym's equipment.
- Per-exercise notes carry real information: stack maxed at a weight, form cues, assumed
  bar weights. These must be preserved and queryable, not discarded.
- Sets can be skipped (injury, fatigue) or recorded out of order. The model must handle
  gaps without breaking streak or volume calculations.

**Export required:** the artifact database cannot be read by any agent. Export must be
done manually from the Claude chat session as JSON and handed to the agent that runs
the import. See `docs/mcp-roadmap.md` data migration note.

---

## Data Model

```
exercises           canonical exercise list
  id, handle, name, muscle_group, equipment, aliases_json, notes

sessions            one per training day
  id, date, day_label, notes, created_at

session_exercises   exercises within a session
  id, session_id, exercise_id, raw_name, note, sort_order

sets                individual sets
  id, session_exercise_id, reps, weight_kg, skipped, sort_order

cardio_entries      optional cardio log
  id, session_id, activity, duration_minutes, notes

bodyweight_entries  daily bodyweight
  id, date, weight_kg, notes
```

**Open decision:** where bodyweight lives. Current lean: bodyweight stays in liftbook
because it is directly relevant to strength-to-bodyweight ratios and fat loss tracking.
mealbook may read it via Claude calling both connectors, not via shared DB.

---

## Tools (Planned)

| Tool | Description | Hint |
|---|---|---|
| `log_sets(session_id, exercise, sets[])` | Batch log sets for an exercise. Idempotent via client-supplied id. | write |
| `last_session(day_label?)` | Returns the most recent session, optionally filtered by day label. | readOnly |
| `next_split_day()` | Returns the next day in the configured split rotation based on last session date. | readOnly |
| `exercise_history(exercise, limit)` | Last N sessions for an exercise: sets, weight, reps, date. | readOnly |
| `prs(exercise?, muscle_group?)` | Personal records by exercise or muscle group. | readOnly |
| `weekly_volume_by_muscle(weeks)` | Total sets per muscle group per week. Flags weeks below minimum effective volume. | readOnly |
| `log_bodyweight(date, weight_kg, notes?)` | Log a bodyweight entry. Idempotent. | write |
| `bodyweight_trend(days)` | Rolling average, total delta, rate per week. | readOnly |
| `suggest_weights(exercise)` | Rule-based suggestion: hold weight/reps if trend is flat or down; flag strength drop if weight dropped two sessions in a row. No LLM. | readOnly |
| `get_exercise(ref)` | Full exercise detail including aliases and muscle group. | readOnly |
| `update_exercise(ref, ...)` | Update canonical name, aliases, muscle group, notes. | write |
| `list_exercises(query?, muscle_group?)` | Search canonical exercise list. | readOnly |
| `export()` | Full JSON export of all personal data. | readOnly |
| `import(data)` | Import from the JSON export format. Idempotent. | write |

Standard CRUD tools (`get_session`, `update_session`, `delete_session`, etc.) follow
the conventions in `docs/mcp-conventions.md`.

---

## Decisions (Planned — Not Yet Made)

The following decisions will be made and recorded in this doc when the build starts.

- **Split rotation config:** how the split (Push/Pull/Legs, PPL, Upper/Lower, etc.) is
  defined and stored. Options: hardcoded in env, stored in DB, inferred from session
  labels. Leaning: stored in DB as an ordered list of day labels, editable via tool.
- **Weight units:** kg or lbs. Lean: store in kg, display in configured unit. The
  existing data uses kg (inferred from set weights).
- **Strength drop threshold:** how many consecutive sessions of reduced weight before
  `suggest_weights` raises an alert. Lean: 2 sessions.
- **Minimum effective volume:** sets per muscle group per week below which
  `weekly_volume_by_muscle` flags a warning. Lean: configurable per muscle group,
  default 10 sets/week.
- **Optional dashboard:** a simple read-only HTML page on the same container showing
  recent sessions, bodyweight chart, volume chart. Deferred — not in Phase 1.

---

## Backup

Backup to the NAS is a **prerequisite, not optional.** Workout history is irreplaceable
personal data. The service must not be deployed without a working daily backup.

Backup target: TrueNAS NAS via the same mechanism used by spotbook (daily SQLite
`.backup()` to a local path that is then rsynced or volume-mounted to NAS).

**Open item:** backup destination path on TrueNAS not yet decided. Options: a new
`personal/liftbook` dataset on TrueNAS, or the same `media/backups` dataset used by
spotbook under a subdirectory. Decide at build time.

---

## Native Install

**Not built yet.** This section will document the native (non-Docker) install steps
once the service exists.

---

## Docker Install

**Not built yet.** This section will document the Docker install and compose integration
once the service exists. The service will follow the pattern in `docker/spotbook/` and
`compose/docker-compose.yml`.

Expected:
- `docker/liftbook/` — Dockerfile, `example.env`
- `compose/docker-compose.yml` — `liftbook` service, `media` profile, port TBD
- `compose/liftbook.env` — live secrets on media-vm, gitignored
- Hostname: `liftbook.xransum.com`
- NPM proxy host on edge-vm, CF Tunnel ingress rule

---

## Known Limitations (Anticipated)

- `suggest_weights` is rule-based only. It has no model of periodization, deload weeks,
  or RPE. It will give conservative hold/flag signals, not progressive overload programs.
- Exercise name canonicalization is a one-time seeding problem. New exercises must be
  added to the canonical list manually or via `update_exercise` before they appear in
  history queries.
- No rest timer, no in-session logging flow. liftbook is a post-session log, not a
  live workout tracker.

---

## Deferred

- **Dashboard page:** read-only HTML charts for bodyweight and volume trends. Deferred
  to after Phase 1 is working.
- **Workout plan / programming:** storing a planned program and tracking adherence to
  it. Out of scope for Phase 1.
- **Integration with mealbook:** liftbook and mealbook share no DB. Claude calls both
  connectors. A nightly read-only export for cross-service reporting is deferred.
