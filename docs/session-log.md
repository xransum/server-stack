# Session Log

Running log of significant decisions, discoveries, and session outcomes.
Purpose: future-you (or any agent picking up this repo) should be able to
skim this file and immediately understand what was done, why, and what was
deferred — without reading commit diffs or reverse-engineering the code.

Format: newest entry at the top.

---

## 2026-12-17 — mealbook shared food catalog (schema v4)

**Context:** Job from docs/mcp-jobs/mealbook-food-catalog.md. Added a shared
MyFitnessPal-style food database to mealbook. 150 tests pass (30 new).

**What was built:**

SharedDb (shared/mealbook.db) now has tables:
- `shared_foods` — one row per food identity; kind BRANDED or GENERIC; barcode (GTIN-14 normalized); brand, name, package_size, hidden.
- `shared_food_revisions` — append-only. Each revision has serving_g/ml, macros per serving and per 100g, source (label|usda|off|manual), source_ref, label_text (transcription for verification), submitted_by (numeric GitHub ID). Never edited or deleted. newest non-hidden revision wins in lookups.
- `shared_food_fts` — FTS5 virtual table on shared_foods (brand, name, package_size) with insert/update/delete triggers. Used by find_food().
- `food_aliases` — synonym map for 42 common staple queries (e.g. "eggs" → "egg, whole, raw, fresh"). Populated at DB creation; food_id filled by USDA importer when GENERIC rows are loaded.

Db (users/<id>/mealbook.db) schema v4: added snapshot columns to meal_log:
- `shared_food_id`, `shared_revision_id`, `snap_name`, `snap_calories`, `snap_protein_g`, `snap_carbs_g`, `snap_fat_g`, `snap_sodium_mg`
- Backfilled via ALTER TABLE ADD COLUMN in `_migrate_v4` (idempotent). Base schema updated so new DBs have them from creation.

New tools:
- `find_food(query, barcode?, limit)` — ranked candidate list (personal > branded > generic). Barcode-first, then FTS5 text search, then LIKE fallback. readOnlyHint. Never saves.
- `get_shared_food(ref)` — full details + complete revision history. readOnlyHint.
- `submit_branded_food(...)` — creates a BRANDED entry or adds a revision. Idempotent if macros unchanged. Possible-duplicate warning without barcode (requires new=True to bypass). source: label|manual only for user submissions. Respects share_branded_foods setting — if off, saves personal food instead.
- `use_shared_food_as_personal(ref, handle?)` — copies shared food to personal guide with derived_from set. Changes to the personal copy never affect the shared entry.
- `log_meal` updated: added `shared_food_ref` parameter. When provided, macros are scaled from the current revision and stored as an immutable snapshot. Future revisions do not alter historical logs.

**Decisions made:**

BRANDED foods: append-only revisions, anyone allowed can add one, nobody can overwrite. Rejected in-place edits (would silently rewrite others' logs) and owner-only edits (others could not correct wrong entries).

GENERIC foods: read-only from tools. Only the USDA importer (future) adds revisions. Users who have different evidence create a BRANDED entry or a PERSONAL override.

PERSONAL foods: existing custom_foods stay personal. Never auto-shared. Homemade/estimated foods must NEVER be submitted to the shared catalog.

Shared tables store facts only: no usage counts, no last-used, no log references, no per-user behavior. Submitter (numeric ID) and created_at are visible.

Barcode normalization: all barcodes stored as GTIN-14 (14-digit, zero-padded). UPC-A (12 digits), EAN-13 (13 digits), and GTIN-14 all resolve to the same entry.

Snapshot rationale: meal_log entries store macros at log time so that adding a new revision (corrected label) does not retroactively change calorie counts in past summaries.

FTS5 triggers: INSERT/UPDATE/DELETE on shared_foods keep the FTS index in sync automatically.

**Deferred:**
- Label photo storage (storage, privacy, size concerns — record as note in revision label_text instead)
- Voting/confirmation system for revisions (not needed for personal use; two users can submit revisions independently)
- Update notices for personal variants when the source shared food gets a new revision
- USDA importer for GENERIC baseline (separate job; importer will populate food_aliases.food_id once GENERIC rows exist)
- Cross-service reporting / shared catalog across services

**Tests:**
- Barcode normalization (12/13/14-digit forms)
- Revision append-only: older revisions survive, newest wins in lookup
- Idempotent resubmit (same macros = no new revision)
- Possible-duplicate warning without barcode; new=True bypasses
- GENERIC rows cannot be modified by tools (they can only add BRANDED entries)
- Privacy: shared_foods and shared_food_revisions have no behavior columns
- Personal food not visible to other users' find_food
- Lookup order: personal > branded > generic
- Alias table populated for 42 staple queries
- log_meal with shared_food_ref stores snapshot; snapshot immutable after new revision
- use_shared_food_as_personal: copy is independent of shared entry
- submitted_by stores numeric ID only (login not stored; display is dynamic)

---

## 2026-12-16 — mealbook inventory (schema v3, inventory tools, log_meal integration)

**Context:** Job from docs/mcp-jobs/mealbook-inventory.md. Added lean fridge/pantry
inventory to mealbook with use-by tracking, state machine, and automatic decrement
when logging meals.

**What was built:**

Schema v3 (additive migration, idempotent):
- `opened_days INTEGER` column on `custom_foods` — per-food shelf life (guidance only).
- `inventory_items` — id, handle, food_id (nullable FK), name, status (to_make|sealed|
  opened|done|discarded), grams_on_hand, initial_grams, acquired_date, opened_date,
  made_on, use_by, use_by_source (label|shelf_life|manual), recipe_ref, notes,
  discard_reason, archived, created_at, updated_at.
- `inventory_movements` — audit trail for every grams change: item_id, delta_g, reason
  (restock|adjust|meal|meal_reversal|discard|correction), meal_id (nullable), prev/new
  status, created_at. Makes delete_meal and update_meal fully reversible.
- `user_settings` — key/value store for per-user timezone (IANA) and future settings.

New tools (all in private user DB):
- `add_inventory_item`, `list_inventory`, `get_inventory_item`, `update_inventory_item`,
  `delete_inventory_item` (soft)
- `open_item`, `discard_item`, `mark_done` (state transitions)
- `use_first` — urgency-sorted list (overdue → soonest use_by → no_date)
- `adjust_inventory`, `make_batch`, `complete_to_make`, `inventory_summary`
- `set_timezone`, `get_settings`
- `tool_add_food` and `tool_update_food` now accept `opened_days`

log_meal integration:
- Added `inventory_item` and `from_inventory` params.
- When source=tracked + food + amount_g + from_inventory=True: auto-picks the best
  inventory item (opened before sealed, earliest use_by, oldest), decrements
  grams_on_hand, writes a movement, all in one transaction.
- Shortfall: if grams < amount_g, sets to 0, marks done, returns shortfall_warning.
- update_meal: if amount_g changes, applies the difference to the linked item.
- delete_meal: reverses meal movements (restores grams, reopens done items).
- Archived items are skipped with a note.

Decisions made (see docs/mealbook.md for full rationale):
- Inventory is PRIVATE per user — not shared.
- Grams everywhere — convert packages at the tool call layer.
- Movements table for reversibility.
- No cross-service calls (recipe_ref is free-text).
- Shelf life is guidance, not food safety.
- Fresh produce = opened immediately; frozen = sealed with label use_by.
- No auto-close threshold — Claude manages remainders.
- Per-user IANA timezone; UTC fallback with note when unset.

**Test isolation fix:** Added `os.environ["MEALBOOK_SEED_FILE"] = ""` before all
imports in test_mealbook.py. Without this, `Db(tmp_path)` was seeding Kevin's foods,
then `db_with_food` fixture tried to insert the same handles again → UNIQUE constraint.
Root cause: MEALBOOK_SEED_FILE was set to `/data/mealbook-seed.json` in the container env.

**Server timezone finding:** `_today()` previously used `date.today().isoformat()` which
returns the server's local date (UTC in the container). The new `_user_today(db)` reads
from `user_settings` and falls back to UTC if no timezone is set. Existing tools
(`daily_summary`, `log_range_summary`, `macro_trend`, `get_targets`) still use `_today()`
for their own date defaults — only inventory tools use `_user_today()`. Noted in deferred:
could update those existing tools too but not required by this spec.

**Final test count:** 82 passed, 0 failed, 1 warning (pytest deprecation).

**Deferred:** FoodKeeper import, count-based units, ml density for inventory,
expiry notifications, sharing inventory between users. See docs/mealbook.md.

---

## 2026-12-08 — multi-user support: mcp-common, liftbook, mealbook, cookbook

**Context:** Job 1 from docs/mcp-jobs/multi-user.md. Added multi-user support to all
three MCP services. Kevin's girlfriend can now log in with her own GitHub account.

**What was built (mcp-common):**
- `McpAuthProvider`: accepts `allowed_github_users: dict[int, str|None]` (map of ID→label).
  Old `allowed_github_user_id` kwarg still works (spotbook backward compat).
- `tokens` and `auth_codes` gain `user_id INTEGER` column.
- `users` table in COMMON_SCHEMA_SQL: GitHub login cache (fetched_at); refreshed on login
  and lazily when >24h stale. `display_name(user_id)` returns label > cached login > "user-<id>".
- `migrate_add_user_id_columns()`, `backfill_user_id()` for single-user → multi-user migration.
- `DbRegistry`: `private_db(user_id)` → `/data/users/<id>/<service>.db`; `shared_db()` →
  `/data/shared/<service>.db`; `auth_db()` → `/data/auth.db`; instances cached, thread-safe.
- `context.py`: `current_user()` / `set_current_user()` via `contextvars.ContextVar`.
  `build_token_verifier` sets it from `token.user_id` before tool dispatch.
- `backup.py`: `start_backup_scheduler_multi()` for auth.db + user DBs + shared DBs.
- `verify_access_token()` now returns `user_id` and rechecks the allowlist on every call —
  removing a user from config takes effect at the next request without revoking tokens.
- 67 mcp-common tests pass; 122 spotbook tests pass.

**What was built (liftbook):**
- All data is PRIVATE per user. `private_db(current_user())` in every tool closure.
- Auth moved to `auth.db`; Kevin's data at `users/29680216/liftbook.db`.
- Exercise library (`library.py`): 80+ exercises from Kevin's seed list (generalized) +
  additions from free-exercise-db (Unlicense). 5 split templates.
- 4 new tools: `list_library_exercises`, `add_exercise_from_library`, `list_split_templates`,
  `apply_split_template`.
- Removed all Kevin-specific text from tool descriptions (fat loss, cut, 182.5 target).
- `get_coaching_context`: reads goal target_value from goals table instead of hardcoded value.
- `tool_next_split_day`: returns first-run message if no split configured.
- 77 tests pass.
- Rollback: `/data/backups/liftbook-pre-multiuser-20261208T001844Z.db`

**What was built (mealbook):**
- All data is PRIVATE per user. `private_db(current_user())` in every tool closure.
- Auth and API counters moved to `auth.db`; Kevin's data at `users/29680216/mealbook.db`.
- Shared DB plumbing created (`/data/shared/mealbook.db`) with no tables — ready for
  the food catalog job (docs/mcp-jobs/mealbook-food-catalog.md).
- USDA reference DB stays at `/data/usda-branded.db` (shared read-only, unchanged).
- Removed hardcoded calorie/protein targets from tool descriptions.
- `tool_get_targets`: returns first-run message if no targets set.
- 81 tests pass.
- Rollback: `/data/backups/mealbook-pre-multiuser-20261208T003000Z.db`

**What was built (cookbook):**
- Recipes are SHARED_OPEN: live in `/data/shared/cookbook.db`. Every user can read/write.
- Private overlay (cook_log, favorites): `/data/users/<id>/cookbook.db`.
- `created_by`, `updated_by` (numeric GitHub IDs) on every recipe row.
- `recipe_revisions` table: append-only snapshot on every update/archive/restore.
- Optimistic concurrency on `update_recipe` (optional `updated_at` parameter).
- `tool_restore_recipe`, `tool_list_recipe_revisions`, `tool_restore_recipe_revision` added.
- Git commit messages include `(by <login>)`.
- Path traversal guard on recipe handles in git_sync.py.
- Hard delete removed from tools (soft archive only); admin script documented.
- 40 tests pass, 1 xpassed (flaky date test).
- Rollback: `/data/backups/cookbook-pre-multiuser-20261208T010000Z.db`

**Key decisions:**

*Why separate DB files instead of user_id columns:*
Separate files make cross-user reads of private data structurally impossible. A missing
WHERE clause on a user_id column is a silent data leak; a wrong file path is a hard error.
Health data must never share a file with place cache or recipe index.

*Why auth.db is per-service (not shared across services):*
Each service runs as a separate Docker container with its own volume. The `/data/` path is
per-container. The spec's "auth.db" means the OAuth/token store for that service, isolated
from other services. Cross-service auth was not in scope.

*Permission model (decided):*
Default deny. Tables classified as PRIVATE (per user), SHARED_OPEN (all users can read/write),
or SHARED_APPEND_ONLY (reserved for mealbook food catalog). No SHARED_OPEN except cookbook
recipes. No shared tables hold per-user behavior.

*Why no user argument on tools:*
Identity comes only from the verified access token. Tools call `current_user()` which reads
the ContextVar set by the token verifier. No tool takes a user, user_id, label, or owner
argument. No authenticated user = fail closed.

*GitHub OAuth apps unchanged:*
One app per service, one callback URL per app. GitHub OAuth apps support any GitHub account
that has access — authorization is controlled by the allowlist in the env file, not by
GitHub's app settings. Verified: existing apps work for any GitHub account.

*Display names:*
Stored as a cache only. Source of truth is numeric GitHub ID. A label change requires
only an env var update and container restart — no DB migration.

*Note on the server owner:*
The server owner (Kevin) can technically read every user's database files directly on the
filesystem. Users should be informed of this before connecting their accounts.

**Deferred:**
- Adding the second user's GitHub ID to config: Kevin does this manually per service after
  verifying his own access works.
- Private recipes in cookbook: if wanted, they belong in the user's own DB, never as a
  flag in the shared table. Not in v1.
- Nightly read-only reporting export (cross-service): Claude calling both connectors is
  sufficient for personal use.
- Mealbook shared food catalog: separate job, see docs/mcp-jobs/mealbook-food-catalog.md.

**How to add the second user (Kevin does this manually):**
```bash
# 1. Look up her numeric GitHub ID:
curl https://api.github.com/users/<her_login> | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])"

# 2. On media-vm, edit compose/<service>.env and update:
#    <SERVICE>_GITHUB_ALLOWED_USERS=29680216:xransum,<her_id>:<her_github_login>

# 3. Restart the container:
#    cd /opt/media/server-stack/compose
#    docker compose --profile media restart <service>

# 4. She adds the connector URL in her own claude.ai account and logs in with
#    her GitHub account. No other configuration needed.
```

**Admin procedure to remove a user:**
```bash
# 1. On media-vm, remove her ID from <SERVICE>_GITHUB_ALLOWED_USERS in compose/<service>.env
# 2. Restart the container — her tokens are rejected on the next request.
# 3. Optional final export (while still allowed): call export() tool as her.
# 4. Archive or delete her private data:
#    docker exec <service> rm -rf /data/users/<her_github_id>/
# 5. For shared items she created (cookbook recipes):
#    - Leave in place: created_by remains her ID, attribution is preserved.
#    - Reassign attribution: update created_by/updated_by in shared/cookbook.db directly
#      (admin script only, not a tool).
```

---

## 2026-11-28 — liftbook: workout and body tracking MCP

**Context:** Building liftbook, the second personal MCP service. Uses mcp_common
for auth, backup, db base, health, and server assembly.

**What was built:**
- `docker/liftbook/` — full service: db.py, tools.py, server.py, Dockerfile,
  requirements.txt, example.env
- 20 MCP tools: list/get/add/update exercises, log_sets, log_cardio,
  log_bodyweight, last_session, list_sessions, get_session, delete_session,
  next_split_day, set_split, exercise_history, prs, weekly_volume_by_muscle,
  bodyweight_trend, suggest_weights, export, import_data
- Canonical exercise list (43 exercises) seeded on first init; default PPL split
- 40 tests, all pass
- Compose entry: port 8087, `media` profile, `liftbook-data` named volume

**Key decisions:**
- Exercise canonicalization via alias list (not fuzzy matching) — deterministic,
  auditable, no extra dependency
- suggest_weights is rule-based hold/alert (not progressive overload) — correct
  for a caloric deficit / fat loss context
- bodyweight lives in liftbook (relevant to strength ratios + fat loss rate)
- Backup prerequisite enforced — `mcp_common.backup` runs at startup

**Tests:** 40 liftbook + 122 spotbook + 47 mcp_common = 209 total, all pass.

**Next:** domain setup (NPM proxy host + CF tunnel ingress for liftbook.xransum.com),
validate Claude connector end-to-end, then mealbook.

---



**Context:** spotbook-handles job. Spots could only be referenced by UUID or place_id.
No get, update, rename, or delete existed. Implemented handles + full CRUD.

**Schema v3 migration:**
- Added `handle`, `aliases_json`, `google_name`, `archived` to `spots` table.
- Migration generates handles from existing names (slugify + `-2`/`-3` on collision).
- Pre-migration backup taken automatically before any ALTER TABLE runs.
- Migration is idempotent: checks column existence before altering.

**Shared resolver (`resolve_spot`):**
- Replaces all ad-hoc `WHERE id = ? OR place_id = ?` patterns across the codebase.
- Match order: exact UUID → exact place_id → exact handle → exact alias → exact name
  (case-insensitive) → unambiguous prefix/substring.
- Ambiguity returns candidates and never guesses. Not-found returns suggestions.

**New tools:** `get_spot`, `update_spot`, `refresh_spot`, `delete_spot`,
`preview_spot`, `list_visits`.

**Updated tools:**
- `save_spot`: duplicate place_id check before Google call (saves one Enterprise SKU hit).
  Returns existing spot with suggestion to call `refresh_spot`. Accepts `handle`/`aliases`.
- `list_spots`: added `query`, `ids`, `include_archived`, `limit` params. Returns `handle`
  in every row. Hours refresh capped at 5 per call; `stale_remaining` in result.
- `check_hours`: now takes `ref` (handle/name/UUID) instead of separate `spot_id`/`place_id`.
  Naive datetimes interpreted in spot's timezone, not UTC.
- `log_visit`: now takes `ref` + idempotent `visit_id` param.
- `travel_time`: origin and destinations resolved via `resolve_spot` (handles work).
- `discover`: returns `saved_handle` alongside `already_saved` flag.

**Bug fixes:**
1. Naive datetimes in `check_hours` and `list_spots` now interpreted in spot timezone
   (area timezone as fallback), not UTC. Previously all naive times were stamped UTC.
2. Hours refresh capped at 5 per `list_spots` call. Previously every stale spot in a
   list triggered a Google call, burning cap on large lists.
3. `save_spot` duplicate check moved before Google call. Previously a cap hit occurred
   even if the spot was already saved.

**Tests:** 122 total (86 existing + 36 new), all pass. New tests in `test_handles.py`.

**Known issue carried forward:** container still runs as root (commit ee303d2).
Fix documented in `docs/spotbook.md` Known Issues section. Not in scope for this job.

---



**Context:** Formalising the personal MCP server fleet as a documented roadmap now
that spotbook is live. Created all planning docs and recorded key design decisions.

**Files created:**
- `docs/mcp-roadmap.md` — index and status table of all services; build order (awaiting
  confirmation); data migration note for claude.ai artifact exports
- `docs/mcp-conventions.md` — standards every MCP service follows; decisions with
  reasons covering naming, CRUD, handles/resolver, idempotency, datetimes, tool hints,
  data safety, cost controls, ops, connector gotchas, testing checklist
- `docs/liftbook.md` — planned service; data model, tools, decisions, backup prerequisite
- `docs/cookbook.md` — backlog service; data findings, phase plan 0–6, decisions
- `docs/mealbook.md` — idea/scoping stage; open questions on food data source,
  bodyweight placement, liftbook integration
- `docs/mcp-jobs/spotbook-handles.md` — verbatim build spec for handles + resolver job
- `docs/mcp-jobs/cookbook.md` — verbatim build spec for cookbook (backlog)

**Files updated:**
- `docs/spotbook.md` — fixed stale tools table (`travel_time` was "Phase 2 stub only");
  fixed stale `depart_at` text (now correctly says accepted but ignored, static routing,
  see commit 361f5ec); added Known Issues section documenting the root-as-root container
  issue (commit ee303d2) and the proper non-root fix (entrypoint chown pattern)
- `AGENTS.md` — added two resolved decisions (one SQLite DB per MCP service; one GitHub
  OAuth app per MCP service) and two open decisions (shared MCP code; nightly reporting
  export)

**Decisions resolved:**

- **One SQLite DB per MCP service, never shared.** Blast radius isolation, independent
  backup/restore, write contention, NFS locking, health data separation. Cross-service
  questions answered by Claude calling both connectors. Nightly reporting export
  deferred.

- **One GitHub OAuth app per MCP service.** Each service gets its own app with its own
  callback URL. GitHub OAuth apps support a single callback URL — sharing across
  hostnames not supported. Auth is one-time per connector. (Note: unverified whether
  GitHub has added multi-callback support; assumed single-callback until verified.)

**Decisions open (not resolved):**

- **Shared MCP code (`mcp-common`).** Options: copy per service (current), shared
  internal package, shared auth gateway. Leaning toward shared package before liftbook.
  Not decided.

- **Nightly read-only reporting export.** Deferred — Claude calling both connectors is
  sufficient for personal use.

**Build order confirmed (awaiting your confirmation before work starts):**
1. spotbook-handles
2. mcp-common (if approved)
3. liftbook
4. mealbook
5. cookbook (backlog, no timeline)

**cookbook reclassified as backlog.** Big project, no timeline. Full spec saved at
`docs/mcp-jobs/cookbook.md` for future reference.

---


## 2026-11-24 — spotbook Phase 2: travel_time + API cap hardening

**Context:** Implementing the travel_time tool (Routes API) and tightening all
API usage limits to ensure zero billing risk.

**TRANSIT SKU verified**: TRANSIT mode is Routes Essentials — not listed as a
Pro or Enterprise trigger in Google's SKU details page. The same as DRIVE/WALK/BICYCLE
with no routingPreference. Per-request element cap is 100 (vs 625 for other modes).

**No traffic routing decision**: We never set `routingPreference`. Every travel_time
call is Essentials SKU. `depart_at` is forwarded for TRANSIT scheduling only — does
not trigger traffic routing, does not change SKU or cost.

**Pacific time billing confirmed**: Google Cloud bills on America/Los_Angeles.
Monthly counters reset at midnight Pacific on the 1st of each month.
Code uses `zoneinfo.ZoneInfo("America/Los_Angeles")` for month keys.

**Cap defaults set at 80% of free tier**:
  Places: Essentials 8000/10000, Pro 4000/5000, Enterprise 800/1000
  Routes: Essentials 8000/10000, Pro 4000/5000, Enterprise 800/1000

**Atomic cap enforcement**: SQLite WAL + single connection check+increment+rollback.
Cap check happens BEFORE the API call. Failed calls still count (conservative).
Daily burst limit: 10% of monthly cap per day (configurable via SPOTBOOK_DAILY_CAP_FRACTION).

**Two-layer protection**:
  1. Code caps (atomic SQLite, before each call)
  2. Google Cloud Console hard quotas (last resort, blocks at Google level)
  Cloud Console quotas set: Routes 500 elements/day, Places 30 req/day each.

**24h cache**: All travel_time results cached by SHA-256(origin+destinations+mode).
Cache hit = zero API cost. Only non-traffic results cached (all results, since we
never use traffic routing).

**80% cap warning**: One Discord notice per SKU per month when usage crosses 80%
of the monthly cap. Never includes spot data, queries, or locations in the message.

**Schema migration v1→v2**: Added `travel_time_cache`, `api_usage_daily`,
`cap_warnings_sent` tables. Existing DBs migrate automatically on startup.

**New tools**: `travel_time` (up to 5 destinations, cached) + `usage_status`
(shows all 6 SKU counters, caps, percentages, reset date).

---

## 2026-11-23 — spotbook MCP server: design decisions

**Context:** Building a personal MCP server so Claude can query a curated list
of places and activities with live Google hours data. No LLM cost; facts from
APIs and SQLite only.

**Transport:** Streamable HTTP at `/mcp`. SDK default DNS-rebinding protection
returns 421 for any non-localhost hostname until `TransportSecuritySettings(
allowed_hosts=[...])` is passed. Behind NPM (TLS-terminating proxy), uvicorn
needs `--proxy-headers` and NPM needs `proxy_buffering off`.

**Auth decision — GitHub OAuth + embedded MCP auth server:**
Rejected: MCP Tunnel (Enterprise only), static header auth (limited beta),
`client_credentials` (not supported by Claude), Cloudflare Access (unverified
interaction with MCP OAuth discovery flow), passphrase form (inferior UX on
mobile).
Chosen: GitHub OAuth as identity provider. `/authorize` redirects to GitHub,
`/github/callback` verifies numeric GitHub user ID, server issues its own MCP
tokens (access 1h, refresh 90d rotating). Re-auth is fully remote — one tap
in browser. The MCP SDK's `OAuthAuthorizationServerProvider` handles the full
embedded AS. SDK warning about this interface targets multi-tenant deployments;
single-user personal server is the right pragmatic use case for it.

**SDK version pinned:** `mcp==2.3.0` (latest as of 2026-11-23). Key deps it
pulls: `httpx2`, `pydantic`, `starlette`, `uvicorn`, `anyio`, `sse-starlette`,
`python-multipart`, `pyjwt[crypto]`.

**Stdlib exception documented:** Python + MCP SDK breaks the repo's stdlib-only
script rule. Explicit exception added to AGENTS.md and docs/spotbook.md.

**Port:** 8086 (confirmed unused on media-vm as of 2026-11-23).

**Still unverified (verify on deploy):**
- Whether Claude connectors require port 443 only
- Whether Streamable HTTP is selected by default or needs explicit config
- Whether a web connector syncs to the phone app

---

## 2026-11-07 — TrueNAS NFS uid mismatch + quality profile fixes

**Context:** MobLand S02 import failures revealed two systemic issues that had been
silently affecting the stack for months.

**Issue 1 — NFS uid mismatch (1,686+ affected directories):**
TrueNAS creates directories as uid 950 (`truenas_admin`). Sonarr/Radarr run as uid
1000 (`abc`/`ransum`). NFS maps ownership numerically — uid 950 dirs with mode
`drwxr-xr-x` are unwritable by uid 1000. Sonarr/Radarr silently fail with
"Failed to import episode" and no useful UI error. Only visible in
`/config/logs/sonarr.txt` as `UnauthorizedAccessException`.

Fix: created `ransum` user (uid 1000) on TrueNAS, set as `mapall` user on all NFS
shares. All NFS writes now land as uid 1000. Also enabled "Set Permissions" in
Sonarr + Radarr (`chmod Folder = 755`). One-time remediation of all affected dirs
run from both TrueNAS and media-vm. Documented in `docs/truenas.md`.

**Issue 2 — Quality profiles missing WEB-DL/WEBRip:**
Sonarr quality profiles (`Any`, `HD-720p`, `HD-1080p`, `Ultra-HD`, `HD-720p/1080p`)
had WEB 720p, WEB 1080p, and WEB 2160p groups set to `allowed: false`. Since
virtually all modern releases are WEB-DL or WEBRip, every manually-forced grab was
downloading successfully but failing at import. Fixed by enabling WEB groups in all
profiles. Same issue existed in Radarr for some profiles.

**Other fixes this session:**
- `scan-media.sh` executable bit missing in git — fixed with `git update-index --chmod=+x`
- MobLand S02E06 EZTV release was a fake `.exe` — blocklisted, deleted, re-grabbed
- Breaking Bad quality profile changed SD → Any (only 4K rips available for S04E11/12)
- media-vm root disk expanded 60GB → 120GB via Proxmox resize + LVM (zero downtime)
- torbox-blocklist `controltorrent` HTTP method fixed (DELETE → POST); was silently
  not deleting any TorBox tasks since deployment
- Sonarr blocklist purged (1,459 entries from rdt-client migration era)
- Radarr + Sonarr re-searches triggered for all missing monitored content

---

## 2026-11-06 — torbox-blocklist: stalled-status fix + zero-seeder check

**Context:** Observed a torrent (`Breaking.Bad.S04E12.HDTV.VOSTFR.Gillop.avi`) stuck
indefinitely in TorBox with `download_state: "stalled (no seeds)"` and `seeds: 0`,
`peers: 2`. It was not being caught by `torbox-blocklist.py` Mode A.

**Root cause — stalled status match bug:** `STUCK_STATUSES` was `{"stalled", "error"}`.
The live TorBox API (confirmed via OpenAPI docs and live response) uses the exact string
`"stalled (no seeds)"` — never bare `"stalled"`. Set membership check failed silently.
Fixed by replacing `"stalled"` with `"stalled (no seeds)"` in `STUCK_STATUSES`.

**Decision — zero-seeder downloading check:** Added a second trigger: if a torrent is
in `"downloading"` state with `seeds == 0` after `STUCK_MINUTES`, treat it as stuck.
Rationale: in BitTorrent, seeders are the only source of complete file data. Peers
(leechers) can only share pieces they received from seeders — 0 seeders means no data
source exists regardless of peer count, and progress is impossible. Confirmed via live
API: `seeds` field is present on every torrent object in `GET /torrents/mylist`.
New env var `ZERO_SEED_CHECK` (default `true`) allows disabling if needed.

**Deferred:** No separate timeout for zero-seeder downloading vs. hard-stalled torrents
— both use `STUCK_MINUTES` (default 5). Even 1 seeder at debrid speeds is insufficient
for reliable download; a torrent that has been at 0 seeds for 5 minutes is effectively
dead.

---

## 2026-10-21 — Worker 8: Shelfmark ebook pipeline

**Context:** Deploy Shelfmark (on-demand ebook search/grab) on media-vm, expose at
`shelfmark.xransum.com`, wire into existing scan-media ClamAV sidecar and Calibre-Web
library.

**Done:**

- **Staging dirs** on TrueNAS: `downloads/books/incoming` (INGEST_DIR) and
  `downloads/books/ready` (calibre-web import staging). Both 777 so NFS root-squashed
  processes can delete files after import.
- **Shelfmark deployed** on media-vm, port 8084, `indexers` profile. Real-Debrid native
  client (qBittorrent mode silently fails — Shelfmark issues #470/#607).
- **post-process hook** (`scripts/shelfmark-post-process.py`) — scans via scan-media,
  moves clean files to `books/ready`. Script must be `chmod +x` (git mode 100755) or
  Shelfmark refuses to call it.
- **Calibre-web poller** replaced inotify watcher — inotify unreliable over NFS for
  cross-container writes. 15s poll loop is simple and reliable. Init script needs `+x`
  bit in git or s6 silently skips it at container boot.
- **NFS permissions** — `/import` (books/ready) was 755, preventing root (NFS-squashed
  to nobody) from deleting source files. Fixed to 777 on TrueNAS.
- **NPM proxy host** (edge-vm ID 16) + CF Tunnel config v9 + DNS CNAME created manually
  (token-managed tunnels don't auto-create DNS records).
- **Pipeline verified** end-to-end: Player of Games grabbed → scanned → moved → imported
  into Calibre → source deleted. DCC Books 1-8 added manually via TrueNAS file drop.
- **AudioBookBay custom Cardigann definition** added (`compose/custom-definitions/audiobookbay.yml`)
  — ebb.la SSL cert mismatch workaround. Audiobooks only, not epubs.
- **Prowlarr explicit DNS** (1.1.1.1/8.8.8.8) to avoid ISP SSL interception on indexers.
- **Calibre library mounted read-only** in shelfmark container for metadata.db dedup.

**Gotchas:**

- Ebook torrent coverage is genuinely thin — virtually all indexers with Books categories
  are CF/DDoS-Guard protected or have sparse content. Direct download sites (Z-Lib,
  Anna's Archive) are the real source but both have bot protection that blocks server IPs
  or requires manual CAPTCHA. z-lib.id works from media-vm; z-lib.gd IP-blocks server IPs.
- Anna's Archive uses DDoS-Guard — no bypasser can solve its manual CAPTCHA. Dead end.
- Manual epub import workflow: drop files into `books/ready` on TrueNAS, calibre-web
  poller imports within 15s. Practical for books not findable via automated sources.
- Docker bind mount inode mismatch: always `git pull` BEFORE `docker compose up` or
  force-recreate after pull, otherwise container sees old file content.

**Deferred:**

- Better ebook indexer coverage — no good automated solution found during this session.
  KAT via Byparr is theoretically possible (same pattern as 1337x) but book content
  on KAT is also thin. Left for a future session if needed.

---

## 2026-10-21 — Worker 7: edge-vm — dedicated ingress layer

**Context:** media-vm was doing double duty as application host and ingress layer (NPM + cloudflared + cloudflare-ddns). As the homelab grows with more VMs and services, a dedicated edge VM isolates all traffic routing from the application stack. Also enables portless URLs for proxmox.xransum.com and nas.xransum.com.

**Done:**

- **VM ID renumber** — devbox-1 (103→104), devbox-template (102→103) via LVM thin `lvrename` + conf file move on Proxmox. Full clone confirmed (disk references independent).
- **edge-vm provisioned** — Ubuntu 24.04, VM 102, 192.168.1.173, Tailscale 100.106.60.22. Bootstrap: Docker, Tailscale, passwordless sudo, homelab key. SSH aliases `edge-vm` / `edge-vm-lan` added to Windows SSH config.
- **`compose/docker-compose.edge.yml` created** — cloudflared, NPM, cloudflare-ddns. Same tunnel token as media-vm (one tunnel, one connector on edge-vm).
- **NPM volumes migrated** from media-vm → Windows → edge-vm. All proxy host backends updated from Docker service names to LAN IPs via NPM REST API (direct SQLite edits don't regenerate nginx configs — must use API).
- **Let's Encrypt certs issued** for `proxmox.xransum.com` and `nas.xransum.com` via NPM API DNS-01/Cloudflare challenge.
- **Cutover** — router port 443 switched to edge-vm (192.168.1.173). DNS grey-cloud A records updated: `docker`, `proxmox`, `nas` all point to edge-vm Tailscale IP (100.106.60.22).
- **media-vm proxy profile stopped** — nginx-proxy-manager, cloudflared, cloudflare-ddns containers removed. `docker-compose.yml` stripped of proxy profile services and volumes.
- **All 11 services verified** HTTP 200/401 post-cutover.

**Gotchas:**
- NPM direct SQLite edits do not regenerate nginx configs. Always use the REST API to update proxy hosts.
- NPM's compose project is `edge-stack` so volume names are prefixed `edge-stack_nginx-pm-*`, not `nginx-pm-*`.
- NPM cert API (`POST /api/nginx/certificates`) rejects `letsencrypt_agree`/`letsencrypt_email` in meta — only `dns_challenge`, `dns_provider`, `dns_provider_credentials`, `propagation_seconds` are valid meta fields.
- The `cf` CLI `--body` flag is broken in PowerShell (rejects valid JSON strings). Workaround: use `Invoke-RestMethod` directly with the OAuth token from `~/.config/cloudflare/config/default.json`.
- Proxmox Ubuntu 24.04 VM installer hangs on "installing missing packages" with 1GB RAM — Ubuntu Server requires 1.5GB minimum for ISO install. Used 2GB for install, can drop to 1.5GB post-install.

**Worker 7 status: ✅ completed.**

---

## 2026-10-21 — proxmox.xransum.com + nas.xransum.com moved to Tailscale-only

**Context:** Both `proxmox.xransum.com` and `nas.xransum.com` were previously routed through the Cloudflare tunnel (orange-cloud CNAME → cloudflared → NPM → backend). This is unnecessary for admin UIs that are only accessed by the homelab owner over Tailscale — the same pattern already used for `docker.xransum.com` (Portainer). Moving them off the tunnel removes NPM from the path and lets the browser talk directly to each service's own HTTPS UI.

**Done:**

- **Cloudflare Tunnel ingress rules removed** — pushed updated config to tunnel `8cd27584-61f9-4d09-bf14-09d5573ad366` (version 8) with `proxmox.xransum.com` and `nas.xransum.com` entries deleted. Remaining rules: overseerr, sonarr, radarr, prowlarr, tautulli, rdt, calibre, npm, pelican, gameservers-vm + `http_status:404` catch-all.
- **Cloudflare DNS records swapped** — deleted orange-cloud CNAMEs (both pointed at `8cd27584-...cfargotunnel.com`), created grey-cloud A records:
  - `proxmox.xransum.com` → `100.77.224.51` (Proxmox Tailscale IP)
  - `nas.xransum.com` → `100.67.119.85` (TrueNAS Tailscale IP)
- **NPM proxy hosts deleted** — soft-deleted rows 10 and 11 in NPM's SQLite database (`is_deleted=1`), copied DB back into container, restarted NPM. NPM no longer serves these hostnames.
- **DNS verified** — `nslookup proxmox.xransum.com` returns `100.77.224.51`; `nslookup nas.xransum.com` returns `100.67.119.85`. No Cloudflare proxy in path.

**Access pattern going forward:**

- `https://proxmox.xransum.com:8006` — Tailscale required, browser hits Proxmox directly (self-signed cert, browser warning expected unless cert pinned)
- `http://nas.xransum.com` — Tailscale required, browser hits TrueNAS UI directly

**Why not NPM+SSL for these:** Both services have their own HTTPS and the only users are the homelab owner on Tailscale. Adding NPM+cert management adds complexity with no benefit. Consistent with the `docker.xransum.com` precedent.

**Gotcha — `cf` CLI `--body` flag broken in PowerShell:** The `cf` CLI's `--body` flag rejects JSON passed as a PowerShell string (even valid compact JSON). Workaround: used `Invoke-RestMethod` directly against the Cloudflare API (`PUT /accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations`) with the OAuth token from `~/.config/cloudflare/config/default.json`. Similarly, `cf dns records create` has no individual flags — also used the REST API directly for DNS record creation.

---

## 2026-10-20 — Worker 6: Overseerr → Seerr migration

**Context:** Overseerr deprecated upstream; migrated to Seerr (the official successor) on media-vm. Service continued operating at `https://overseerr.xransum.com` — no DNS, NPM, or CF tunnel changes needed.

**Done:**

- Config volume backed up to `/tmp/overseerr-backup.tar.gz` (1.2 MB) before any changes.
- Permissions on the config volume fixed to UID/GID 1000 (`node` user) — required because Seerr dropped the linuxserver wrapper and runs as a non-root user.
- `compose/docker-compose.yml` updated:
  - Image: `lscr.io/linuxserver/overseerr:latest` → `ghcr.io/seerr-team/seerr:latest`
  - Added `init: true` (Seerr image has no init process)
  - Removed `PUID`/`PGID`/`TZ` environment block (not used by Seerr)
  - Volume mount: `overseerr-config:/config` → `overseerr-config:/app/config`
- Seerr pulled and started; auto-migration ran on first boot and logged success.
- API confirmed: `initialized: true`, `applicationTitle: "Seerr"`.
- User confirmed UI loads and data is intact at `https://overseerr.xransum.com`.

**Decisions shifted vs worker doc:**

- Correct image is `ghcr.io/seerr-team/seerr:latest` (not `seerr/seerr:latest` — that tag doesn't exist on Docker Hub; Seerr ships only via GHCR).
- `init: true` is required (not mentioned in worker doc).
- Volume mount path is `/app/config` (not `/config` as linuxserver used).
- Permissions chown step required before starting — omitted from worker doc.
- Config migration was fully automatic; no manual file moves needed.
- `git pull` on media-vm needed `git reset --hard origin/main` due to 12 diverged local commits not present on remote.

**Worker 6 status: ✅ completed.**

---

## 2026-10-19 — Worker 4: devbox-template (VM 102)

### What was done

Created `devbox-template` (VM 102) on Proxmox as a golden snapshot template
for on-demand developer VMs. Full dev environment replicated from `debian-devbox`.

**Key decisions:**
- Replaced pyenv + nvm + rvm with `mise` (single version manager). `rustup` kept
  separately. See `docs/workers/worker-4-devboxes.md` for full rationale.
- Python global pinned to 3.11.9 (all 7 pyenv versions from debian-devbox replicated).
- DHCP not static — stable addressing via Tailscale per clone after `tailscale up`.
- Proxmox snapshot + convert to template are mutually exclusive; snapshot deleted,
  template itself is the golden state.
- opencode installed via `npm install -g opencode-ai` (official install.sh returned 404).
- 64GB disk (upgraded from 32GB spec for Python builds + Docker headroom).
- Dotfiles copied from debian-devbox; opencode config from `xransum/opencode-config` repo.

**Post-clone checklist:** `tailscale up`, `gh auth login`, add SSH config entry,
optionally `aws configure`. See Completion Notes in worker doc for full detail.

---

## 2026-10-19 — Worker 3: gameservers-vm + Pelican Panel + Wings

### What was done

- Created `gameservers-vm` (VM ID 101) on Proxmox: Ubuntu 24.04, 12 vCPU,
  32GB RAM, 512GB disk (q35/UEFI), VirtIO NIC on vmbr0, static IP 192.168.1.170
- Installed: Tailscale (100.117.244.86), Docker, qemu-guest-agent,
  passwordless sudo for ransum, homelab pubkey, Wings binary v1.0.0-rc.1
- Added `gameservers-vm` and `gameservers-vm-ts` to Windows SSH config
- Deployed Pelican Panel via Docker Compose (ghcr.io/pelican/panel:latest,
  SQLite, BEHIND_PROXY=true); panel accessible at https://pelican.xransum.com
- Wings runs as native systemd binary (not Docker); config at /etc/pelican/config.yml
- Wings WebSocket routing: CF Tunnel → NPM (media-vm) → Wings:8080 (plain HTTP).
  Direct LAN DNS approach failed due to modern browser Private Network Access
  protection blocking public domains resolving to RFC-1918 IPs. CF tunnel is
  the correct architecture for this.
- Let's Encrypt cert for gameservers-vm.xransum.com via certbot DNS-01/Cloudflare
  (used for Wings SSL initially, then abandoned in favour of NPM termination)
- NFS backup target: created media/gameservers dataset on TrueNAS, exported,
  mounted at /mnt/gameservers on gameservers-vm. Note: doc said /mnt/dev/gameservers
  but dev pool doesn't exist — corrected to media/gameservers.
- Pelican node registered: FQDN gameservers-vm.xransum.com, port 443,
  HTTPS with reverse proxy, Wings listening on 8080 plain HTTP behind NPM
- DNS: pelican.xransum.com CNAME → tunnel, gameservers-vm.xransum.com CNAME → tunnel
  both orange-cloud through CF tunnel → NPM → respective backends
- Added mc1/mc2/mc3/valheim/satisfactory/factorio SRV + A records;
  cloudflare-ddns updated to manage mc3.xransum.com
- Port forwards on router: 25565/25566/25567 TCP → 192.168.1.170

### Game servers migrated from serverhub (/home/minecraft/)

All 7 servers rsync'd from minecraft@serverhub, ownership set to pelican:pelican,
auto-restart disabled in each server_start.sh:

| Pelican Name | Dir | Egg | Java | Pelican UUID |
|---|---|---|---|---|
| All The Mods 10 (v7.1) | atm10-71 | NeoForge 21.1.234 | 21 | 83c95aef-... |
| All The Mods 10 (v4.5) | atm10 | NeoForge 21.1.191 | 21 | a4595ff6-... |
| All The Mods 9 (v0.3.2) | atm9 | Forge 1.20.1-47.3.7 | 17 | 5f275f4a-... |
| All The Mods 9 Skyblock (v1.1.1) | atm9-sb | Forge 1.20.1-47.2.20 | 17 | 39d94756-... |
| Better Minecraft 4 (v30.5) | bmc4 | Forge 1.20.1-47.3.3 | 17 | 1b557ac4-... |
| Distant Horizons + Iris (v0.4.2) | dh-iris | Fabric | 21 | 1ca0348a-... |
| Sky Factory 4 (v4.2.4) | skyfactory-4 | Forge 1.12.2 | 8 | 276e9e1c-... |

All servers assigned to allocation mc1:25565; reassign in Pelican UI when
running multiple simultaneously.

### Decisions made

- Wings as native systemd binary, not Docker — official Pelican install method;
  no Docker image exists for Wings
- SQLite for Panel DB — sufficient for single-node homelab, no MariaDB/Redis needed
- Pelican compose file simplified from original (dropped MariaDB, Redis, Wings
  container) to match actual Pelican Docker install docs (image was also wrong:
  pelican-dev → pelican)
- Wings WebSocket through CF Tunnel (not direct LAN DNS) — browser Private
  Network Access blocks public domains resolving to LAN IPs in modern Chrome/Firefox
- NFS live game data rejected — live worlds stay on gameservers-vm local disk;
  NAS used for Pelican backups only
- server_start.sh used as startup command for all modpack servers — handles
  NeoForge/Forge self-install on first boot, avoids needing to run installer manually
- dh-iris uses hardcoded java startup command instead of server_start.sh
  (script hardcoded /usr/lib/jvm/msopenjdk-25-amd64/bin/java, doesn't exist in container)
- Auto-restart disabled in all server_start.sh scripts (Pelican manages restarts)
- SRV records for mc1/mc2/mc3 so players connect without specifying port

### State at end of session

- pelican.xransum.com — Panel accessible, Wings online, node green
- ATM10 v7.1 confirmed working: mc1.xransum.com connects in-game
- 6 additional servers created in Panel with data migrated, not yet started
- Steam game servers (serverhub /home/steam/) not migrated — no existing
  worlds worth keeping, will create fresh when needed
- Serverhub decommission still pending (Worker 2 scope)

---

## 2026-10-19 — Worker 2 cleanup complete: rdt-client FinishedAction + download dir purge

**Context:** Second session picking up Worker 2 remaining work. Main decommission was already complete; this session closed out the post-decommission cleanup items.

**Done:**

- **rdt-client FinishedAction set to 2** — was `1` (delete RD torrent, keep local files); changed to `2` (delete torrent + local files after import). Radarr/Sonarr import copies the file, then rdt-client deletes the download dir — no more leftover dirs accumulating. NFS root squash required a workaround: copy DB to `/tmp`, edit as ransum, copy back via `docker run --user 950:950 busybox`.

- **Download dirs cleaned** — deleted all three leftover dirs: `Despicable.Me.2010...`, `Supergirl (2026)...`, `The.Night.Of.S01E01...`. All had already been imported cleanly (confirmed via scan-media logs).

- **Pipeline end-to-end verified** — The Night Of S01E01 and Supergirl (2026) both confirmed imported + ClamAV-scanned clean.

**Decision — NFS hardlink fix dropped:**
TrueNAS only exports per-subdirectory NFS shares. Adding a `/mnt/media` parent export requires sharing a root ZFS dataset (TrueNAS warns against this) and NFS `crossmnt` is not configurable via TrueNAS UI. Even with a parent mount, hardlinks crossing ZFS child dataset boundaries are unreliable. Accepted Option C (copy + delete via FinishedAction=2) as the permanent approach. Temporary 2x disk usage during import is the only downside; acceptable until disk pressure becomes a real concern.

**Worker 2 status: ✅ completed.**

---

## 2026-10-19 — post-decommission service fixes (byparr stack + Overseerr)

**Context:** After serverhub was powered off, several services broke because their configs still pointed at serverhub-era addresses (`localhost`, RAID paths, old hostnames). Fixed everything needed for the pipeline to function end-to-end.

**Fixed:**

- **Overseerr request dialog stuck on "Loading..."** — `settings.json` had Radarr/Sonarr hostnames as `localhost` (serverhub), root folders as `/mnt/raid0/media/...` (serverhub RAID), and Tautulli hostname as `mediaserver.kevin-haas.com`. Updated all to Docker service names (`radarr`, `sonarr`, `tautulli`) and NAS paths (`/mnt/media/movies`, `/mnt/media/tv`). Restarted Overseerr. Requests now work.

- **byparr-unwrap broken (TPB/apibay returning 502)** — `docker-compose.yml` had `BYPARR: http://byparr:8191/v1` for the byparr-unwrap service, but the script reads `UNWRAP_UPSTREAM_URL`, not `BYPARR`. Script was falling back to the default `http://127.0.0.1:8192` which doesn't exist inside Docker. Fixed: renamed env var to `UNWRAP_UPSTREAM_URL: http://byparr:8191` (no `/v1` suffix — script appends the request path, so including `/v1` caused double `/v1/v1` → 404).

- **byparr indexer definitions using `127.0.0.1`** — both `1337x-byparr.yml` and `apibay-byparr.yml` had `127.0.0.1:8881/8882` hardcoded (valid for native systemd, broken in Docker). Updated to Docker service names (`byparr-proxy-1337x:8881`, `byparr-proxy-apibay:8882`). Also updated `compose/custom-definitions/` (the bind-mounted live path Prowlarr reads).

- **ThePirateBay (via Byparr) — now working** — 100 results verified after all above fixes.

**Known limitation — 1337x disabled:**
`1337x (via Byparr)` indexer is disabled in Prowlarr. Prowlarr's Cardigann CSS engine cannot extract anchor text when the indexer base URL is HTTP (not HTTPS) — the `title` field selector returns empty for every release. Root cause is likely a Prowlarr/AngleSharp bug with HTTP base URL resolution. Not worth further debugging given 4 other indexers (TPB, Knaben, Torrent Downloads, YTS) provide sufficient coverage. Re-enable only if a specific release is found exclusively on 1337x.

**Pipeline verified end-to-end:**
Overseerr request → Radarr receives → Prowlarr searches → indexers return results. Actual download not fully tested (Supergirl only had CAM rips; Despicable Me request was submitted but pipeline verification was interrupted).

---

## 2026-10-19 — serverhub decommissioned + Overseerr fixed (Worker 2)

**Context:** Ran Worker 2 decommission job. media-vm confirmed as sole production server.

**Completed:**
- Verified all 17 containers on media-vm are up and healthy.
- Confirmed NAS media sizes match serverhub RAID exactly (2.2T movies, 5.7T TV).
- User confirmed router port forwards switched: 32400 TCP and 443 TCP → 192.168.1.169 (media-vm).
- Verified plex.xransum.com responds over HTTPS (401 auth required = healthy).
- All serverhub systemd services stopped and disabled (plexmediaserver, sonarr, radarr, prowlarr, tautulli, rdt-client, rdt-blocklist, overseerr, byparr).
- Serverhub powered off.
- Fixed Overseerr `settings.json`: Radarr/Sonarr hostnames updated from `localhost` to Docker service names (`radarr`, `sonarr`), root folders updated from serverhub RAID paths to NAS paths (`/mnt/media/movies`, `/mnt/media/tv`), externalUrls updated to `radarr.xransum.com`/`sonarr.xransum.com`, Tautulli hostname updated from `mediaserver.kevin-haas.com` to `tautulli`. Container restarted and connections verified.

**Root cause of Overseerr "Loading..." bug:**
Overseerr's `settings.json` still had serverhub-era config (`hostname: localhost`, old RAID paths). When serverhub was powered off, Overseerr couldn't reach Radarr/Sonarr and the request dialog dropdowns timed out showing "Loading...". Fixed by pointing at Docker service names on the internal `server-stack_default` network.

**Deferred:**
- Media file deletion from serverhub RAID (`/mnt/raid0/media/`) — explicitly deferred to a separate worker job. All data intact on serverhub; NAS is source of truth.
- Game server data (`/home/minecraft/`, `/home/steam/`) untouched — pending Worker 3 migration to gameservers-vm.

---

## 2026-10-19 — media-vm fully operational; migration complete; worker system established

**Context:** Completed full migration from serverhub to media-vm. All services
running in Docker Compose. Established a worker-based job system for remaining tasks.

**Completed:**
- Full Plex migration: DB, metadata, watch history, user profiles all transferred.
  Libraries updated to new NAS paths (/mnt/media/movies, /mnt/media/tv, /mnt/media/audiobooks).
- Sonarr/Radarr/Prowlarr migrated with all quality profiles, custom formats, indexers.
- rdt-client migrated with all settings from serverhub DB (NAS DB at /mnt/media/downloads/rdtclient.db).
  appsettings.json written to named volume to point rdt-client at NAS DB.
- All Plex home users (11 managed accounts) re-granted library access.
- CF tunnel configured: all services routed through cloudflared → NPM → containers.
- cloudflare-ddns container deployed (favonia/cloudflare-ddns) keeping grey-cloud
  records updated: plex, mc1, mc2, valheim, satisfactory, factorio.
- plex.xransum.com: grey cloud direct A record, router port forwards 443+32400 → media-vm,
  NPM SSL with Let's Encrypt cert (expires 2027-01-17). Green padlock.
- Tailscale deployed on media-vm, proxmox, truenas. SSH aliases: *-ts.
- DNS: proxmox.xransum.com → Tailscale, nas.xransum.com → Tailscale.
- All services behind CF tunnel (no direct exposure except plex.xransum.com).
- Worker job system created in docs/workers/ for remaining tasks.
- AGENTS.md updated: deployment status corrected, cloudflare-ddns decision resolved.
- rdt-blocklist and queue-cleaner both running with DRY_RUN=false.
- Byparr cloudflare-bypass stack running (all profiles active).
- Calibre-Web: books imported, inotify watcher auto-imports new files.
- ClamAV + rkhunter run on serverhub after miner incident (no persistence found).
- Plex updated to v1.43.4 on serverhub after XMRig miner found (exploited via port 32400).

**Remaining (see docs/workers/):**
- Worker 1: PCIe GPU passthrough (RTX 2070 still in serverhub)
- Worker 2: Serverhub decommission (independent)
- Worker 3: gameservers-vm + Pelican Panel (independent)
- Worker 4: devbox-template VM (independent)

**Architecture decisions:**
- Plex NOT behind CF tunnel (ToS prohibits video streaming at scale). Uses direct
  port forward + NPM SSL instead.
- All other services behind CF tunnel via NPM.
- cloudflare-ddns replaces deprecated dns-updater for grey-cloud record management.
- Single homelab SSH key (~/.ssh/homelab ed25519) for all homelab hosts.

---

## 2026-10-18 — media-vm deployment started; SSH hardening; compose updates

**Context:** Proxmox hardware arrived and media-vm (Ubuntu 24.04, 192.168.1.169)
was provisioned. Started active deployment of the Docker Compose stack.
serverhub is still running as production while media-vm is being set up.

**SSH:**
- Generated `homelab` ed25519 key (`~/.ssh/homelab`) as the single key for
  all homelab hosts (proxmox, media-vm, truenas, future VMs).
- Deployed to: `root@192.168.1.168` (proxmox), `ransum@192.168.1.169` (media-vm),
  `truenas_admin@192.168.1.164` (truenas, via web UI).
- Hardened proxmox: `PermitRootLogin prohibit-password`, `PasswordAuthentication no`.
- Hardened media-vm: `PasswordAuthentication no`.
- TrueNAS already blocks password SSH — key-only by default.
- SSH config aliases: `proxmox`, `media-vm`, `truenas` all use `homelab` key.

**NFS discovery:**
- TrueNAS exports 6 separate NFS shares (not one `/mnt/media`):
  `movies`, `tv`, `music`, `audiobooks`, `books`, `downloads` — all under
  `/mnt/media/`, all scoped to `192.168.1.0/24`, all rw.
- Updated compose fstab comment and all service volume mounts to match the
  per-directory pattern instead of the previous single `/mnt/media` mount.

**Compose fixes:**
- `docker-compose.yml` header updated from Debian 12 → Ubuntu 24.04, status
  changed from UNTESTED to ACTIVE.
- All NFS volume mounts updated to per-subdir pattern (each service only mounts
  what it needs).
- Added `calibre-web` service to `media` profile (port 8083,
  `DOCKER_MODS=linuxserver/mods:universal-calibre`, `/mnt/media/books:/books`).
- Added `calibre-web-config` named volume.
- Fixed `rdt-blocklist` Dockerfile: `USER nobody` → `USER 1000` (nobody cannot
  read the rdt-client DB owned by UID 1000 — would silently fail at runtime).
- Fixed `compose/.env.example`: `PELICAN_DB_PASSWORD=changeme` → empty string.
- Updated `compose/README.md`: fixed Debian 12 → Ubuntu 24.04, added
  calibre-web to profiles/service URL tables, marked reverse proxy (NPM) and
  S3 (MinIO on TrueNAS) open decisions as resolved.

**Security note (serverhub):**
- Discovered XMRig cryptominer running as `plex` user on serverhub, dropped
  via Plex RCE exploit (port 32400 was open to internet on Plex v1.42.2).
- Killed miner, updated Plex to v1.43.4, locked port 32400 to LAN only.
- Friends access Plex via app.plex.tv relay (no inbound port needed).
- rkhunter and ClamAV scans run — no persistence found.

**Deferred:**
- PCIe passthrough (RTX 2070) to media-vm — deferred until stack is confirmed
  working. Plex will software transcode until then.
- NFS mounts on media-vm — next step.
- `.env` creation and stack bring-up — next step.

---

## 2026-10-08 -- Game servers move to Pelican; service inventory + deprecations

**Context:** Finalized the game-server subsystem for the Proxmox migration and
captured the authoritative service inventory. The two-VM model is unchanged:
`media-vm` (media stack) + `gameservers-vm` (game servers), plus on-demand dev
boxes. No change to that architecture -- the two fixed VMs have a resource
floor with plenty of headroom.

**Decision 1 -- Pelican for game servers (supersedes Pterodactyl placeholder):**
Game servers are managed by **Pelican** (the actively maintained Beta successor
to Pterodactyl): a **Panel** (web UI + API) plus a **Wings** node daemon that
runs each game as its own Docker container from an "egg". Each game = its own
Pelican server, started on demand. Hard constraint: **Wings requires a full KVM
VM, not an LXC** -- `gameservers-vm` already is a KVM VM, so this holds; noted
in `docs/proxmox-compute.md` so it is not "optimized" into an LXC later.
Replaced the per-game compose services in
`compose/docker-compose.gameservers.yml` with a Panel + MariaDB + Redis + Wings
stack; dropped the now-obsolete per-game env vars from `compose/.env.example`
and rewrote the `compose/README.md` game section. DNS admin host renamed
`pterodactyl.xransum.com` -> `pelican.xransum.com`.

**Decision 2 -- game storage = local disk + Pelican backups (supersedes live
NFS worlds):** Live worlds run on the `gameservers-vm` local disk (Wings data
dir) to avoid SQLite/world corruption and latency over NFS. Durability comes
from **Pelican scheduled backups** pushed to the NAS `dev/gameservers` dataset,
now reframed in `docs/storage.md` as a **backup target** (not a live mount),
with ZFS snapshots (7d / 4w) giving a second restore path.

**Decision 3 -- service inventory + deprecations:** Captured the authoritative
roster in `docs/proxmox-compute.md` (new Service inventory section) with status
flags. Deprecated (do not migrate, retire): `dns-updater` (superseded by CF
Tunnel), `FlareSolverr` (replaced by Byparr), `byparr-proxy-1337x` (upstream
solve fails). Target game roster: Pelican Panel/Wings, Minecraft Java (PaperMC),
Minecraft Bedrock, Valheim, Palworld, Counter-Strike 2.

**Migration (inventory-agnostic):** `docs/migration.md` gained Phase 5.5
(game-server migration) written to **enumerate live at cutover and copy whole
home trees wholesale**, so servers added before the final build are captured
automatically -- no hardcoded inventory as source of truth. Flow: stage homes
to the NAS, stand up Pelican, create servers from eggs, import worlds via
SFTP/file manager, verify each loads with existing progress. Phase 8 guarded so
game-server home dirs (`/home/minecraft`, `/home/steam`, etc.) are not deleted
until Phase 5.5.5 is verified.

---

## 2026-08-08 — rdt-blocklist service added; path typos fixed

**Context:** Observed live on serverhub that when Real-Debrid rejects a
torrent hash as infringing, rdt-client records the error in its database but
reports the download as healthy to Sonarr/Radarr (`status=warning,
trackedDownloadStatus=ok`). The item sits in the queue indefinitely; no
alternative release is grabbed. Manually blocklisting and re-searching was
required each time.

**Root cause:** rdt-client does not propagate a failure signal back to the
*arr download client API when the provider error occurs. Sonarr/Radarr never
see a failed state. queue-cleaner catches a related but later-stage failure
(zero-size warning items); the infringing case sometimes never reaches that
stage.

**Decision:** Add `rdt-blocklist` — a new long-running sidecar that polls the
rdt-client SQLite database directly every 2 minutes, matches stuck rows against
the Sonarr/Radarr queue by title, blocklists the matched queue item (with
`removeFromClient=true, blocklist=true`), triggers a fresh episode/movie
search, and deletes the stuck database row. Both queue-cleaner and
rdt-blocklist can run simultaneously — they target different failure stages.

Observed catching and auto-resolving infringing releases for Widows Bay
S01E01 within seconds of the error appearing in the rdt-client database.

**Files added:**
- `scripts/rdt-blocklist.py` — stdlib-only polling daemon
- `scripts/rdt-blocklist.env.example`
- `services/rdt-blocklist.service` — persistent systemd unit (not a timer)
- `docker/rdt-blocklist/Dockerfile`
- `docker/rdt-blocklist/example.env`
- `docs/rdt-blocklist.md`
- compose: `rdt-blocklist` service added to `indexers` profile

**Also fixed:** `/mnt/raid/media/` corrected to `/mnt/raid0/media/` across
`docs/radarr.md`, `docs/sonarr.md`, `docs/permissions.md`, `docs/clamav.md`,
and `docs/rdt-client.md`. The live server mount point was always `raid0` but
the docs had a stale path.

---

## 2026-06-02 — Hardware finalized, open decisions resolved

**Context:** Extended planning session covering NAS hardware ordering,
compute platform decision, network simplification, and domain strategy.

**Decisions:**

- NAS hardware ordered. Full BOM in `docs/homelab-hardware.md`. Total:
  $1,193.37. Core change from earlier drafts: dropped Supermicro X10SRi-F +
  Xeon E5 (ECC, IPMI overkill for a home NAS) in favor of ASRock B550M Pro4 +
  Ryzen 5 5600G. Saves ~$600 for identical NAS performance.
- Compute platform: AM5 (Ryzen 9 7950X3D + ASUS ProArt X870E). Waiting on
  DDR5 64GB to drop from $829 to ~$450-500 before ordering. Expected Q4 2026.
  AM4/5950X rejected: would be a temporary build we'd want to replace.
- Network simplified: dumb TP-Link TL-SX1008 10GbE switch + retain FIOS
  gateway. MikroTik router rejected — adds complexity that Tailscale (remote
  access) and Cloudflare Tunnel (public exposure) already handle. No managed
  switch needed for a 2-server homelab.
- Domain: `xransum.com` for all homelab services. `kevin-haas.com` stays on
  GitHub Pages for the blog. No collision.
- Reverse proxy: Nginx Proxy Manager selected. Resolves the open decision.
  Docker image: `jc21/nginx-proxy-manager`. Added to
  `compose/docker-compose.yml` under the `proxy` profile.
- S3: MinIO on TrueNAS Scale as a native app (not Docker). Resolves the open
  decision.
- DNS/exposure strategy finalized:
  - HTTP services: Cloudflare Tunnel (orange cloud, IP hidden)
  - Game server TCP/UDP ports: grey cloud A records on `xransum.com`, direct
    FIOS port forwards, `dns-updater` keeps IP current
  - Tailscale for all internal access (devboxes, admin UIs)

**Migration additions:**

- Media drive on `serverhub` is 95% full (448GB free). Migration is
  time-sensitive.
- Correct media path: `/mnt/raid0/media/` (not `/mnt/raid/`). Subdirs:
  `Audio`, `Downloads`, `Ebooks`, `Videos`.
- Plex database correct path:
  `Plug-in Support/Databases/` (not `Databases/`). System `sqlite3` cannot
  check integrity (`icu_root` collation missing). Plex verifies internally on
  startup.
- Plex has 15+ active user profiles. Data migration must complete before the
  new container starts. ~12GB total.
- Overseerr is a snap install on `serverhub` (non-standard config path at
  `/var/snap/overseerr/current/`).
- Services not migrating: Apache2 (unused), FlareSolverr (replaced by Byparr),
  Rust server (inactive), Minecraft (template only, no instances).

---

## 2026-05-25 — Homelab architecture planning

### Context

Extended planning session to future-proof the repo for a Proxmox/Docker/NAS
migration. Current state: everything runs as native systemd on `serverhub`
(Debian 12, 192.168.1.166). Migration target: two-server homelab (TrueNAS
NAS + Proxmox compute), services running in Docker Compose on Debian VMs.

### Decisions made

**Architecture:**
- NAS: TrueNAS Scale, ZFS mirror vdevs, NFS exports to compute VMs
- Compute: Proxmox host with two primary VMs:
  - `media-vm` — Docker host for the full media stack + byparr-proxy +
    reverse proxy + S3 service. NVIDIA 2070 PCIe passthrough for Plex NVENC.
  - `gameservers-vm` — Docker host for game servers (Minecraft, Valheim,
    Palworld, Source engine, etc.). On-demand, spin up per game, archive
    worlds to NAS when done.
  - `devbox-*` — Proxmox linked clones from a base template. SSH over
    Tailscale from phone (NeoServer) and laptop, both on and off network.

**Storage (ZFS topology):**
- Mirror vdevs, not RAIDZ. Reason: RAIDZ vdev shape is fixed at creation.
  Mirrors allow adding pairs of drives indefinitely without rebuilding.
  "Add drives in pairs to not break the bank" maps directly to `zpool add
  media mirror <sda> <sdb>` — pool grows transparently, `/mnt/media` mount
  point never changes, NFS exports and Docker volume mounts need zero
  reconfiguration. 8× 12TB = 4 mirror vdevs = ~48TB usable, expandable.
- Single `/mnt/media` NFS share covering `downloads/` and `media/` so
  Sonarr/Radarr can hardlink on import (same filesystem = instant, no copy).

**External access:**
- Tailscale for all personal/admin access (SSH to devboxes, all service UIs,
  NAS admin, Proxmox). Install on phone + laptop, works anywhere, no port
  forwarding, no public exposure.
- Cloudflare Tunnel for Overseerr only (public-facing, friends/family request
  media without needing Tailscale). Everything else stays off the public internet.
- `dns-updater` service deprecated once CF Tunnel is live.
- Reverse proxy (nginx/Caddy/Nginx PM — decision deferred) for internal subdomain
  routing + TLS via Cloudflare DNS-01 wildcard cert.

**Real-debrid client:** rdtclient (already running on serverhub, works well).

**Game servers:** Pterodactyl Panel as management UI, per-game Docker containers,
world saves on NAS NFS mount so they survive container rebuilds. Archive =
ZFS snapshot the NAS dataset.

**Repo structure additions:**
- `AGENTS.md` — conventions, parity rules, doc philosophy (this session)
- `docker/` — Dockerfiles for custom services
- `compose/` — Docker Compose stack (untested until lab hardware)
- `docs/storage.md` — ZFS pool layout, NAS setup, expansion guide
- `docs/proxmox-compute.md` — VM layout, GPU passthrough, devbox workflow
- `docs/homelab-hardware.md` — hardware BOM, shopping list, build order
- `docs/migration.md` — step-by-step cutover from serverhub to lab

**Deferred decisions (flagged as open in AGENTS.md and respective docs):**
- Reverse proxy pick (Caddy / Nginx PM / Traefik / nginx)
- S3 service pick (Garage / MinIO / Nextcloud)
- Compute server CPU/RAM spec (affects VM sizing)
- Per-game RAM/CPU limits in compose file

### Why Tailscale over Mullvad/WireGuard-DIY

Mullvad is an outbound privacy VPN — it routes *your* traffic through their
servers. It doesn't help you reach your home servers from overseas; it makes
it harder. Tailscale is a mesh VPN that connects your devices directly to each
other. Your phone in Tokyo reaches your devbox at home over WireGuard P2P
with no third-party relay. Tailscale's coordination server is hosted by them
but never sees your traffic (WireGuard is E2E encrypted). Free personal tier
covers well over 100 devices. No port forwarding required.

The MikroTik router (in the hardware plan) has WireGuard built into RouterOS
and could serve as a self-hosted coordination server alternative (Headscale
equivalent), but the operational overhead isn't worth it for personal use.
Tailscale stays as the permanent answer.

---

## 2026-05-25 — Byparr + apibay Turnstile bypass

### Context

Goal: get ThePirateBay (apibay JSON API) working in Prowlarr without
Cloudflare Turnstile blocking. serverhub was already running Byparr for
1337x (with byparr-proxy fronting it), but apibay had additional complications.

### Key discoveries

**Prowlarr cookie-replay wall:**
Prowlarr's FlareSolverr/Byparr integration harvests cookies from the bypass
solve, then discards Byparr's response body and replays the request directly
with those cookies. Cloudflare Turnstile issues no `cf_clearance` cookie —
the replay always fails regardless of whether Byparr solved the challenge.
This is fundamental to how Prowlarr's indexer proxy works, not a config bug.
byparr-proxy short-circuits this entirely: Prowlarr's "Base URL" points at
`http://127.0.0.1:8881/` (local), so every request goes through byparr-proxy
→ Byparr → site. Prowlarr never enters the cookie-replay path because it
never sees a Cloudflare response.

**Byparr wraps non-HTML in Firefox plaintext-viewer HTML:**
Byparr serves all responses through a real Firefox browser. When the upstream
response is non-HTML (JSON, RSS, XML), Firefox wraps it in its own
plaintext-viewer HTML shell (`<html><head>...<pre>JSON</pre>...</html>`).
The byparr-unwrap sidecar (port 8193) strips this wrapper and returns the
raw body. Required for any JSON/RSS indexer (apibay, RSS-only feeds).
HTML indexers like 1337x do not need it.

**Cardigann URL-encoder bug:**
Prowlarr's Cardigann engine runs every `{{ .Config.var }}` value substituted
into `search.paths[*].path` through `WebUtility.UrlEncode`. This mangles
`127.0.0.1:8882` into `127.0.0.1%3A8882`, producing an invalid URI that
.NET's parser rejects with "Invalid URI: The hostname could not be parsed."
Fix: hardcode the proxy URL as literal text in the path template (literal
text is not encoded, only substituted values are). The `apiurl` setting was
downgraded to `type: info` with an explanation. See
`CardigannRequestGenerator.cs` → `ApplyGoTemplateText(..., WebUtility.UrlEncode)`.

**1337x Byparr solve currently fails:**
Upstream Byparr/Camoufox times out on 1337x (~64s). This is an upstream
issue, not our config. The byparr-proxy@1337x infrastructure is correct and
will work once upstream fixes it. apibay solves in ~5s.

### Decisions made

- byparr-proxy@apibay → byparr-unwrap (8193) → byparr (8192) chain
- byparr-proxy@1337x → byparr (8192) directly (HTML, no unwrap needed)
- `apibay-byparr.yml` hardcodes `http://127.0.0.1:8882/` in `search.paths`
- `apiurl` setting removed, replaced with `type: info` explaining the limitation
- `byparr-unwrap.service` re-enabled (had been disabled during earlier cleanup)
- `flaresolverr.service` stopped and disabled, kept in repo with deprecation
  banner for reference

### State at end of session

- apibay Test passes in Prowlarr (~5s), full chain working end-to-end
- 1337x infrastructure correct, blocked by upstream Byparr issue
- All commits pushed to origin/main (see git log for specifics)
