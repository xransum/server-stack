JOB: spotbook-handles (human-readable handles, get/update/delete, resolver, fixes)

Read AGENTS.md first and follow it. Branch: spotbook-handles. Commit format
"spotbook: imperative summary". Open a PR, do not merge. No secrets anywhere.
Also save this spec verbatim as docs/mcp-jobs/spotbook-handles.md.

PROBLEM
Spots can only be referenced by UUID or place_id. There is no get, update, rename or
delete. Claude has to remember that an id means "River House". I want to set names like
"River House", "Cristal's Crib", "My house" and have every tool accept them.

SCHEMA (migration v3, SCHEMA_VERSION=3)
- Back up the DB before migrating (reuse backup.py). Migration must be idempotent and
  tested against a copy of a v2 database with data.
- spots gains: handle (TEXT UNIQUE, lowercase slug, for example "river-house"),
  aliases_json (list of strings), google_name (the Google display name, refreshed
  from Google), archived (0/1, soft delete).
- name stays as the editable display name. On migration, handle is generated from name,
  with -2, -3 suffixes on collisions; google_name is initialized from name.
- Handle rules: lowercase, a-z 0-9 and hyphens, max 40 chars, unique among all spots
  including archived ones.

ONE SHARED RESOLVER
Replace every ad hoc lookup (the "id = ? OR place_id = ?" pattern in _resolve_near,
_resolve_to_latlng, _dest_label, tool_check_hours, tool_log_visit, and any other)
with one function resolve_spot(ref). Match order: exact id, exact place_id, exact
handle, exact alias, exact name (case-insensitive), then unambiguous prefix or
substring. If more than one spot matches, return an ambiguity error listing candidates
(handle, name, area) and never guess. If none match, return a clear not-found error with
close suggestions. Every tool that takes a spot reference uses it, including travel_time
origins and destinations and log_visit.

TOOLS
New:
- get_spot(ref): full detail, including hours summary, visits count, last visit.
- update_spot(ref, name?, handle?, aliases?, category?, notes?, occasions?, tags?,
  price_level?): no Google calls. Validates handle rules. Changing handle keeps the old
  one as an alias.
- refresh_spot(ref): re-fetch from Google, updating hours, rating, price, address,
  google_name only. Counts against the usage caps like any Google call.
- delete_spot(ref, hard=false): soft delete sets archived=1; hard delete requires
  hard=true and removes visits too. Restore through update_spot(archived=false).
- list_visits(ref?, area?, limit): visits newest first.
Changed:
- list_spots gains query (matches name, handle, aliases, notes, tags), ids (list of
  refs), include_archived (default false), limit (default 25, max 100), and returns
  handle in every row. Results are short summaries, full detail only through get_spot.
- save_spot gains optional handle and aliases; the default handle is generated from the
  name.
- Tool descriptions tell Claude to prefer handles and names over ids and to call
  list_spots with query first if unsure.
- Read-only tools carry readOnlyHint.

FIXES FOUND IN REVIEW
1. Naive datetimes in list_spots and check_hours are currently stamped as UTC. Read
   them in the spot's own timezone instead (area default timezone as fallback).
2. _maybe_refresh_hours runs for every stale spot in a list call. Cap it at 5
   refreshes per call and say in the result how many remain stale.
3. tool_save_spot calls Google before checking for an existing place_id. Check for the
   duplicate first and return the existing spot without spending a call.
4. Docs cleanup in docs/spotbook.md: the tools table says travel_time is "Phase 2 stub
   only" and the depart_at text contradicts the later commit (travel_time is static,
   see 361f5ec). Fix both, document the new tools, handles and resolver, and add a
   decision-log entry for each design decision with rejected alternatives.
5. Report back, without changing it, why the container runs as root (commit ee303d2,
   named volume ownership) and what the proper non-root fix would be.

TESTS
Add tests for: migration from v2 with data and collisions, the backup before migration,
resolver order and ambiguity, update and rename keeping the old handle as an alias,
soft delete and restore, list filters and limit, naive datetime in the spot's timezone,
the refresh cap, the duplicate check before the Google call. Keep all existing tests
passing and report the real test count.

CHECKS BEFORE YOU FINISH
No secrets in git, logs or docs. Container still starts and /health works. docs and
session-log updated. Report what you changed and anything you were unsure about.
