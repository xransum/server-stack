JOB: multi-user support for liftbook, mealbook and cookbook (with sharing rules)

Read AGENTS.md and docs/mcp-conventions.md first and follow them. Work directly on
main, no branch and no PR. Commit format "<service>: imperative summary" (use
"mcp-common:" for the library). Push to main only when the full test suite passes.
Small commits per step so each can be reverted alone. No secrets in git, logs or
docs. Save this spec verbatim as docs/mcp-jobs/multi-user.md.
Start by reading current main: other jobs may have landed since this was written.
Do not undo anything already there.

GOAL
liftbook, mealbook and cookbook must support more than one user. Kevin and his
girlfriend each log in with their own GitHub account through the same connector URLs.
Each service has an explicit permission model (below). spotbook is out of scope and
must keep working unchanged as a single-user service.

IDENTITY (decided)
- The permanent identity of a user is their numeric GitHub ID. Usernames can change
  and can be re-registered by someone else, so a username is never used as a key.
- Paths are users/<github_id>/<service>.db. created_by, updated_by, submitted_by,
  ownership and any other attribution columns store the numeric GitHub ID, never a
  name.
- Display name = the user's current GitHub login, resolved from the ID. Store login
  and fetched_at on the users row in auth.db. Refresh it (1) at every successful
  OAuth login, from the GitHub user response the callback already receives, and (2)
  as a fallback through GitHub's get-user-by-ID endpoint (verify it exists:
  GET /user/{account_id}) when the cached value is older than 24 hours. Never block a
  save, a commit or a tool response on this lookup; on failure use the cached login,
  else "user-<github_id>". Commit messages use the cached login ("(by <login>)").
- Config: <SERVICE>_GITHUB_ALLOWED_USERS=<github_id>[:<label>], comma separated. The
  label is optional and overrides the display name. Keep the old
  <SERVICE>_GITHUB_ALLOWED_USER_ID working as a one-user list. The allowlist is also
  checked when a token is verified, not only at login, so removing someone from
  config cuts them off at the next request.
- Identity comes only from the verified access token. No tool takes a user, user_id,
  label or owner argument, ever. Tool handlers get databases from helpers
  (current_user(), private_db(), shared_db()) that read the authenticated user from
  the MCP SDK auth context for the current request. No authenticated user means fail
  closed.
- GitHub OAuth apps: no new apps. Verify against GitHub's docs that the existing app
  works for any allowed GitHub account and record it. Unauthorized users still get
  403 and the existing operational Discord alert (no personal data).

PERMISSION MODEL (decided; record it in the docs with the rejected alternatives)
Default deny. Every table is classified in a schema manifest as exactly one of:
- PRIVATE: lives only in that user's own database file. Only the owner can read or
  write it through tools, exports or search. No sharing.
- SHARED_OPEN: lives in the per-service shared database. Every allowed user can read
  and write it. Used only for cookbook recipes (see below).
- SHARED_APPEND_ONLY: reserved for the mealbook shared food catalog, which a separate
  job builds. Do not create any catalog tables or tools in this job.
Classification:
- liftbook: everything PRIVATE (exercises, notes, sessions, sets, cardio, bodyweight,
  split, goals, coaching notes, settings). No shared database and no sharing tools.
- mealbook: everything PRIVATE for now (meal_log, daily_targets, meal_templates,
  custom_foods, settings). Create only the shared database plumbing
  (shared/mealbook.db, the shared_db() helper, attribution helpers, manifest
  support) with no tables or tools.
- cookbook: recipes (and their full-text index) are SHARED_OPEN. The overlay is
  PRIVATE per user: favorite flag, cook_log, ratings, personal notes.
Rules:
1. Shared tables store content and facts only, never per-user behavior (amounts
   eaten, usage, logs, favorites). No tool may reveal another user's activity.
2. A manifest test fails if any table is unclassified, or if a shared table holds a
   column that is per-user behavior. New tables are PRIVATE until declared.
3. No foreign keys across database files; logs keep a title or name snapshot so they
   survive shared items being archived.
4. Queries that combine private and shared data may ATTACH the shared database
   read-only to the caller's connection. Never attach another user's file. Writes to
   shared tables go only through shared_db helpers. Verify ATTACH and FTS behavior
   and record the result.

LAYOUT AND DESIGN
- /data/auth.db (oauth_clients, auth_codes, tokens, auth_failures, users, global API
  usage counters), /data/users/<github_id>/<service>.db (PRIVATE data),
  /data/shared/<service>.db (shared data, mealbook and cookbook only).
- Why not shared tables with a user_id column: resolve_entity() and the tool queries
  have no user filter, so a user_id column is a large surface where one missing WHERE
  leaks health data; separate files make cross-user reads of private data
  structurally impossible. Update the AGENTS.md row for "one SQLite DB per service"
  and say it was refined.

MCP-COMMON (lib/mcp-common, backward compatible, spotbook tests must still pass)
- auth: allowed users as a mapping of GitHub ID to optional label; tokens, auth_codes
  and refresh rotation carry the user ID; /github/callback stores the matched user on
  the auth code and refreshes the cached login; token exchange and refresh propagate
  it; verify_access_token returns it and rechecks the allowlist. Backfill existing
  oauth rows to the single existing user so Kevin's connector keeps working without
  re-auth (add a test).
- database registry: private_db(user_id) opens or creates the user's file and runs
  that file's migrations with the existing pre-migration backup; shared_db() does the
  same for the shared file; instances cached, safe under concurrent requests.
- attribution helpers (created_by/updated_by by ID, display name lookup), the schema
  manifest check.
- backup: the scheduler backs up auth.db, every shared database and every user db; 14
  kept per file; failure alert as today.
- health: reachability only, no personal data.

PER-SERVICE WORK (liftbook first, then mealbook, then cookbook)
For each service:
1. BEFORE anything: take a fresh backup of the live db and record row counts of every
   table plus the counts the key tools return (list_foods, daily_summary,
   list_sessions, list_recipes, list_cook_log and so on).
2. Migrate Kevin's existing data: private data into users/<his github_id>/, shared
   data (recipes) into shared/cookbook.db with created_by = his ID, oauth tables into
   auth.db. Copy, verify counts match, then switch; keep the old file as a rollback
   and report where.
3. Replace every module-level db use with the helpers. Grep for global db references
   and report that none remain.
4. Per-user defaults and seeding:
   - The seed file loads only for the user it declares (optional "user" field, a
     GitHub ID or a configured label; default Kevin). A new user's database must
     never receive Kevin's foods, templates, targets, logs, coaching notes, goals,
     exercise notes or recipes.
   - New users start with neutral defaults only (see per-service items below).
   - Remove everything hard-coded for Kevin: liftbook suggest_weights assumes a fat
     loss cut and thresholds are in lbs (about 1 lb/week target, alert above 2
     lbs/week), so add a per-user goal (cut, maintain, gain), unit and thresholds;
     the default split; mealbook default calorie and protein targets; any text in
     tool descriptions or docs about Kevin's goals or gym. Tool descriptions are
     visible to every user and must contain nothing personal.
   - First-run: a tool that needs a missing setting (goal, targets, split) returns a
     clear message telling Claude to ask the user and set it, never Kevin's value.
5. Idempotency keys and handles are scoped per user (shared items: unique handle
   within the shared database; on collision generate a suffix).
6. Each service's export tool exports only the caller's private data and shared items
   they created, never anyone else's private data.

LIFTBOOK: generic exercise library
Liftbook stays fully PRIVATE. Replace any "generic canonical exercise list" with a
static, versioned exercise library file in the repo, outside any user's data. For
each exercise it holds the name, aliases, equipment type, primary and secondary
muscle groups and movement pattern, plus a small set of generic split templates
(push/pull/legs, upper/lower, full body, body part split). Build it from two sources
and record provenance in docs: (1) a generalized version of Kevin's current seeded
exercises (names, equipment type, muscles), excluding anything specific to his gym or
notes (stack maxes, assumed bar weights, which machine his gym has); report what you
excluded. (2) Structured facts only from github.com/yuhonas/free-exercise-db: verify
its LICENSE.md (Unlicense) and record it; use name, equipment, force, mechanic,
primaryMuscles, secondaryMuscles, level and category; do NOT import images or
instruction text. Filter to categories useful for gym strength and cardio logging,
drop stretching and exotic categories, and report what was dropped and why. Map its
muscle vocabulary onto liftbook's muscle groups so weekly_volume_by_muscle works, and
report the mapping. Deduplicate against source (1); on name collisions source (1)
wins. Build a small alias list so common gym names ("lat pulldown", "chest press
machine") resolve, and report coverage against 30 common exercises. Pin the source
commit hash in the docs. The library is a static file regenerated by a documented
script, never by a runtime call. New users get the library copied into their private
db on first use. Tools: list_library_exercises(query),
add_exercise_from_library(ref), list_split_templates, apply_split_template. Library
updates never modify any existing private exercise. Equipment availability, notes and
settings are per user. Tests: a library update leaves existing private exercises
unchanged; the library contains no Kevin-specific data; two users stay independent.

COOKBOOK: open-shared recipes and sync
- Recipes are SHARED_OPEN: every allowed user can create, read, update, archive and
  restore any recipe. No owner-only restriction and no fork tool. created_by and
  updated_by (IDs) are attribution only, not permission. There are no private recipes
  in version one (record as deferred: if wanted, private recipes belong in the user's
  own database, never as a flag in the shared table).
- Safeguards instead of ownership: (a) users can only soft delete; archived recipes
  are hidden from search and restorable with restore_recipe; hard delete exists only
  as an admin script. (b) an append-only recipe_revisions table keeps a full snapshot
  on every update and archive with who and when, plus list_recipe_revisions and
  restore_recipe_revision. (c) optimistic concurrency: update_recipe takes the
  updated_at the caller read and returns a conflict message if the recipe changed
  since.
- Split the schema: recipes (shared) from the overlay (favorite, cook_log, ratings,
  personal notes, private). Move recipes.favorite and cook_log out of the shared row;
  cook_log keeps a recipe title snapshot and a soft reference.
- SYNC: one git target for the whole service: COOKBOOK_RECIPES_REPO (default
  xransum/recipes), branch main, folder personal, existing token and commit identity.
  Every shared recipe syncs there regardless of who created or last edited it; no
  per-user targets, branches or folders. Existing files and behavior for current
  recipes are unchanged. Handles are unique across the shared database, so file names
  cannot collide. Commit messages: "cookbook: upsert <handle> (by <login>)" and
  "cookbook: archive <handle> (by <login>)". Archiving removes the file from the
  repo (git history keeps it). Only recipes sync: favorites, cook logs, ratings,
  personal notes and anything private never reach the repo. File names are validated
  (no path separators, no ".."). A failed push is reported but never blocks the save.
  The repo is public on github.com and on the recipes site; state that plainly in
  docs/cookbook.md and the env example. (The site is moving to recipes.xransum.com in
  a separate job; do not change domains here.)

MEALBOOK: this job only
Create the shared database plumbing and make all mealbook data private per user, with
neutral defaults for new users (empty food library, no targets, first-run messages).
Do not build any shared food catalog; a separate job
(docs/mcp-jobs/mealbook-food-catalog.md) does that. Keep the existing lookup and the
USDA reference database working (the local USDA copy is shared reference data and
stays read-only for all users). External API usage caps and the USDA key are global to
the service, so counters live in auth.db.

TESTS (this is the heart of the job)
- PRIVATE isolation: two users with identical handles and names ("chest-press",
  "oatmeal"): each sees and edits only their own; the resolver never returns the
  other's row; no tool, search or export exposes the other's logs, sessions, sets,
  bodyweight, targets, templates, meal entries or overlay data. Using ids and
  handles from user A while authenticated as B fails not-found.
- Recipes: B can update, archive and restore A's recipe; revisions record who and
  when; a concurrent update returns a conflict; archived recipes are absent from
  search; favorites, cook logs and notes of one user are invisible to the other.
- Sync: every user's create, update and archive produce the right file change and
  commit message; the private overlay never appears in any synced file; a handle
  containing "../" cannot write or delete outside personal/; a failed push does not
  block the save; nothing outside personal/ is ever touched.
- Identity: a token can only open its own user's database; a token for a user removed
  from the allowlist is rejected on the next request; refresh rotation and reuse
  detection work per user; a tool call with no authenticated user fails closed; a
  GitHub username change appears in later commit messages and output with no path or
  data change; a failed display-name lookup falls back to the cache and delays
  nothing; nothing in logs or Discord exposes tokens.
- Manifest: a test fails if a table is unclassified or a shared table holds per-user
  behavior.
- Backups: cover auth.db, shared databases and every user db; restoring one user does
  not affect the other; export returns only the caller's data.
- Seed isolation: Kevin's seed never loads into another user's db. New users start
  neutral with no Kevin data; first-run messages appear when settings are missing.
- Migration of Kevin's data keeps all counts identical; his existing connector token
  still works without re-auth.
- Library: see the liftbook tests above.
- mcp-common tests and all spotbook tests still pass. Report real test counts.

ROLLOUT AND SAFETY (there is no PR to catch mistakes)
- Order: mcp-common, then liftbook, mealbook, cookbook, each fully verified and
  deployed before starting the next. After each deploy: /health responds, recorded
  counts match, and a Kevin-authenticated tool call works.
- Do NOT add the second user's GitHub ID to any config yourself. I will do that per
  service after Kevin's own verification passes. Document the exact steps: how to
  look up her numeric GitHub ID (curl https://api.github.com/users/<login>), where
  the allowlist entry goes, restart commands, and how she adds each connector URL in
  her own Claude account and logs in with her GitHub account.
- Write an admin procedure to remove a user: revoke tokens, final export, then
  archive or delete users/<github_id>/; for shared items they created, document how
  to leave them in place or reassign attribution.

DOCS
Update docs/mcp-conventions.md (identity key, display name, permission scopes, helper
names, the no-user-argument rule, per-user defaults rule, seed "user" field, manifest
rule), each service doc and decision log, the AGENTS.md resolved-decision row, the
roadmap and docs/session-log.md. State plainly that the server owner can technically
read every user's database files, so users should be told that.

CHECKS BEFORE YOU FINISH
No secrets in git or logs. Nothing of Kevin's personal data in any tool description,
default, test fixture, library file or doc. Existing data unchanged. Report before
and after row counts, anything you were unsure about, and anything you chose not to
do.
