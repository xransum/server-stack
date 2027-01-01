# liftbook

**Status: live — deployed to services-vm, available at `https://liftbook.xransum.com/mcp`.**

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
  id, session_exercise_id, reps, weight_lbs, skipped, sort_order

cardio_entries      optional cardio log
  id, session_id, activity, duration_minutes, notes

bodyweight_entries  daily bodyweight
  id, date, weight_lbs, notes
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
| `log_bodyweight(date, weight_lbs, notes?)` | Log a bodyweight entry. Idempotent. | write |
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
- **Weight units:** lbs or lbs. Lean: store in lbs, display in configured unit. The
  existing data uses lbs (inferred from set weights).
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

```bash
cd docker/liftbook/app
python -m venv .venv
source .venv/bin/activate   # or .venv\Scripts\activate on Windows
pip install -e ../../../lib/mcp-common
pip install -r ../requirements.txt
# create .env with required vars (see example.env)
python -m uvicorn liftbook.server:app --host 0.0.0.0 --port 8087 --proxy-headers
```

Run tests:
```bash
python -m pytest tests/ -v
```

---

## Docker Install

See `compose/docker-compose.yml` for the service block. Build context is repo root.

```bash
# On services-vm
cd /opt/services/server-stack/compose
docker compose --profile apps build liftbook
docker compose --profile apps up -d liftbook
docker logs liftbook --tail 20

# Check health
curl http://localhost:8087/health
```

**NPM setup (edge-vm):**
- Proxy host: `liftbook.xransum.com` → `192.168.1.169:8087`
- SSL: existing wildcard cert or new DNS-01 cert
- Custom Nginx (Advanced tab): `proxy_buffering off;`
- Websockets: not required

**Cloudflare Tunnel:**
- Add public hostname: `liftbook.xransum.com` → same NPM backend as other hosts

**GitHub OAuth App setup:**
1. github.com → Settings → Developer settings → OAuth Apps → New OAuth App
2. Application name: `liftbook`
3. Homepage URL: `https://liftbook.xransum.com`
4. Authorization callback URL: `https://liftbook.xransum.com/github/callback`
5. Store `CLIENT_ID` and `CLIENT_SECRET` in `compose/liftbook.env` on services-vm only

---

## MCP Tools Reference

| Tool | Type | Description |
|---|---|---|
| `list_exercises` | read | List canonical exercises. Supports query, muscle_group filter. |
| `get_exercise(ref)` | read | Full detail for an exercise by handle, name, or UUID. |
| `add_exercise(name, ...)` | write | Add a new exercise to the canonical list. |
| `update_exercise(ref, ...)` | write | Update exercise fields. Renaming handle keeps old as alias. |
| `log_sets(date, exercise, sets, ...)` | write | Batch log sets for one exercise. Creates/reuses session for the date. |
| `log_cardio(date, activity, ...)` | write | Log cardio entry for a session. |
| `log_bodyweight(weight_lbs, date?)` | write | Log daily bodyweight. Idempotent. |
| `last_session(day_label?)` | read | Most recent session with full detail. Optional day label filter. |
| `list_sessions(limit?, day_label?)` | read | Recent sessions list, newest first. |
| `get_session(session_id)` | read | Full session detail: exercises, sets, cardio, notes. |
| `delete_session(session_id)` | write | Permanently delete a session. Cannot be undone. |
| `next_split_day()` | read | Next day label in the configured split rotation. |
| `set_split(days)` | write | Set the split rotation (e.g. ['Push', 'Pull', 'Legs']). |
| `exercise_history(exercise, limit?)` | read | Last N sessions for an exercise. |
| `prs(exercise?, muscle_group?)` | read | Personal records (heaviest set) per exercise. |
| `weekly_volume_by_muscle(weeks?)` | read | Sets/week per muscle group. Flags weeks below MEV. |
| `bodyweight_trend(days?)` | read | Rolling average, delta, rate/week. Goal: ~1 lb/week loss. |
| `suggest_weights(exercise)` | read | Rule-based suggestion. Holds weight/reps on a cut. Alerts on drops. |
| `export()` | read | Full JSON export of all personal data. |
| `import_data(data)` | write | Import from export(). Idempotent. |

---

## Decisions (2026-11-28)

### Why exercise names are inconsistent and what we do about it

Existing workout log data has names like "Incline DB", "Incline Dumbbell Press",
"Incline Press" for the same movement. liftbook solves this with a canonical exercise
list (seeded from common gym equipment) plus an aliases system. When importing
historical data, map raw names to canonical handles via `update_exercise(..., aliases=[...])`.
The resolver accepts any alias.

**Rejected:** free-text exercise names with fuzzy matching at query time — fuzzy
matching requires a dependency (`rapidfuzz`) and produces non-deterministic results.
Canonical list + aliases is deterministic and auditable.

### Why suggest_weights is rule-based, not a programming algorithm

On a caloric deficit, the goal is to hold strength, not progress it. A simple rule —
hold the last session's weight and reps — is the right default. Progressive overload
programs assume a surplus. An alert fires if weight drops two sessions in a row, which
signals a recovery or nutrition problem worth investigating.

**Rejected:** progressive overload suggestions (increase weight when reps hit top of
range) — inappropriate on a cut, would chase PRs that aren't there.

### Why bodyweight lives in liftbook, not mealbook

Bodyweight is directly relevant to strength tracking (strength-to-bodyweight ratios)
and fat loss rate monitoring. liftbook is the primary tool for training. mealbook
reads bodyweight by Claude calling both connectors — no shared DB needed.

### Why backup to NAS is a prerequisite

Workout history is irreplaceable. The daily backup runs at startup via `mcp_common.backup`.
Backup target: `/data/backups` local volume on services-vm. NAS target is a future step
(same open item as spotbook).

---

## Known Issues

None at launch.

---

## Deferred

- **Dashboard:** read-only HTML charts for bodyweight and volume trends. Deferred.
- **Workout plan / programming:** storing a planned program and tracking adherence. Out of scope.
- **NAS backup target:** backup currently writes to local `/data/backups` volume.
  Proper target: TrueNAS NAS. Same open item as spotbook.
- **Non-root container:** currently runs as root (same named volume ownership issue as
  spotbook commit ee303d2). Fix: entrypoint chown pattern. Tracked.
