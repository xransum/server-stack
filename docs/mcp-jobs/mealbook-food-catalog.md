JOB: mealbook shared food catalog (community entries, label evidence, generic baseline)

Read AGENTS.md and docs/mcp-conventions.md first and follow them. Work directly on
main, no branch and no PR. Commit format "mealbook: imperative summary". Push to main
only when the full test suite passes. Small commits per step. No secrets in git, logs
or docs. Save this spec verbatim as docs/mcp-jobs/mealbook-food-catalog.md.
Start by reading current main. This job needs the multi-user work for mealbook
(shared database plumbing, private_db/shared_db helpers, identity by numeric GitHub
ID) and the lookup work (barcode normalization, adapters, local USDA copy). If either
is missing, stop and report. This job supersedes any earlier mealbook food-sharing
rules in docs/mcp-jobs/multi-user.md.

IDENTITY
Wherever this spec says submitted_by or "submitter", store the numeric GitHub ID and
display the current GitHub login, as defined in docs/mcp-jobs/multi-user.md.

GOAL
A MyFitnessPal-style food database shared by all allowed users. When a user says "I
ate chicken nuggets", Claude finds an existing entry ("we have Better Good chicken
nuggets, 20 oz bag, label-verified") instead of re-entering nutrition data. Shared
data is facts about foods only, never anyone's eating.

FOOD KINDS AND RULES (decided; record with rejected alternatives)
1. BRANDED (shared, append-only): identified by normalized barcode when present,
   otherwise brand + name + package size. Entries are never edited in place by anyone.
   A correction or a reformulated label is a NEW REVISION with its own evidence;
   earlier revisions stay readable. Anyone allowed can add a revision; nobody can
   overwrite or delete one. The newest revision is the current one for lookups, with
   evidence ranking shown (label > usda > off > manual). Rejected: in-place edits
   (a change would silently rewrite what others logged) and owner-only edits (others
   could not fix a wrong entry).
2. GENERIC (shared, read-only baseline): generic foods such as egg, chicken breast,
   rice, loaded from USDA Foundation Foods and SR Legacy downloads
   (fdc.nal.usda.gov/download-datasets; verify the real file names, formats and the
   terms of the downloads and record them). Users never edit generic rows. A new
   USDA release creates new revisions through the importer only. If a user has
   evidence that differs from the generic baseline, it becomes either a new BRANDED
   entry (when it has a brand or barcode) or a PERSONAL override. Generic rows must
   stay stable, because many logs point at them.
3. PERSONAL (private, per user): free to edit, fully private, wins over shared entries
   in that user's searches. Homemade foods, private overrides and anything estimated
   are never shared and never auto-shared. Existing foods migrated from the old
   custom_foods stay personal; do not publish any of Kevin's existing foods
   automatically.
4. Shared tables store facts only: brand, name, package size, barcode, serving size
   in g or ml, macros per serving and per 100 g, evidence fields, submitted_by (ID),
   created_at, supersedes. Never amounts eaten, dates of use, usage counts, last-used
   or anything about who uses an entry. No tool may reveal usage. Submitter and time
   of submission are visible.
5. Evidence: source (label | usda | off | manual), source_ref (fdc_id, Open Food
   Facts code, or "nutrition label read from a photo"), and a short transcription of
   the label text read by Claude so a revision can be checked. Label photos are not
   stored in this version (deferred; record why: storage, privacy, size).
6. Logs: meal_log entries record the kind and reference (personal id, or shared id
   plus revision id) AND a snapshot of name and macros at log time. No foreign keys
   across database files. Revisions are immutable, so a log's reference never
   changes meaning. Existing logs keep working unchanged.
7. Sharing default: when a user saves a branded food from a label photo, it is
   submitted to the shared catalog by default. A per-user setting share_branded_foods
   (default on) turns this off, in which case the food stays personal. Say plainly
   in the tool descriptions that submitting shows who added the entry.
8. Dedupe: submitting a branded food with an existing barcode adds a revision only if
   the values differ, otherwise returns the existing entry (idempotent). Without a
   barcode, near-matches on normalized brand + name + size are returned as possible
   duplicates and require an explicit new=true. Never merge silently.
9. Admin: an admin script (documented, not a tool) to revert or hide a bad revision
   and to reassign or remove a submitter when a user is removed.

LOOKUP ORDER (find_food, one tool Claude calls first)
1. The user's own personal foods (ranked by the user's own use, private).
2. Shared branded catalog (current revisions), by barcode first, then by text.
3. Shared generic baseline.
4. Local USDA branded copy.
5. Open Food Facts live (optional, skipped quietly on error or timeout).
6. Nothing found: tell Claude to read the label from a photo and call
   submit_branded_food (or add a personal food).
find_food returns a short ranked candidate list: kind, brand, name, size, serving,
macros per 100 g and per serving, evidence, whether label-verified, and the
submitter. It never saves anything and never auto-selects. Text search uses FTS5 with
a small alias list for common staples ("egg", "eggs", "large egg" map to the generic
egg entry); report coverage on a test list of 50 common foods.

TOOLS (short summaries, readOnlyHint on reads, handles, per conventions)
- find_food(query, barcode?, limit<=10).
- get_shared_food(ref) with full revision history.
- submit_branded_food(brand, name, package_size?, barcode?, serving, macros, source,
  source_ref, label_text?, new?): creates the entry or a new revision per rule 8.
- use_shared_food_as_personal(ref, handle?): makes a personal editable variant with
  derived_from set (for overrides).
- log_meal accepts a shared reference or a personal reference and stores the snapshot.
- Setting: share_branded_foods.
Tool descriptions must tell Claude: call find_food first; show candidates and ask
before using a match; prefer label-verified and the newest revision; if the label in
the photo differs from the entry, submit a new revision with the label evidence
instead of editing; never invent generic values, load them from the baseline; never
share homemade or estimated foods.

MIGRATION AND SAFETY (no PR to catch mistakes)
- Back up all mealbook databases first and record row counts and the counts returned
  by list_foods, list_meals and daily_summary for each user.
- Existing meal_log rows and foods are unchanged; add the new reference and snapshot
  columns as additive migrations and backfill snapshots for existing logs from the
  macros already stored on them.
- Generic baseline import: stream the downloads, report row counts, skipped rows and
  disk use; build into a temp file and swap only on success; the importer is
  re-runnable and creates new revisions, never edits.

TESTS
- Branded revisions: a revision never alters an earlier one; older logs still show
  their original snapshot; idempotent resubmit; barcode normalization (12 vs 13
  digits resolves to the same entry); possible-duplicate handling without barcode;
  newest revision wins in lookups.
- Generic rows cannot be modified or deleted by any tool; the importer adds revisions
  only.
- Privacy: shared tables contain no per-user behavior (schema manifest test); no tool
  or search reveals usage; personal foods are never visible to another user; with
  share_branded_foods off nothing is submitted; homemade foods are never submitted.
- Lookup order and ranking; personal override wins for that user only; another user
  still sees the shared entry; alias coverage on the 50-food list.
- Logging with a shared reference after the entry gets a new revision keeps the old
  snapshot; hidden revisions do not break history.
- A GitHub username change changes the displayed submitter name but no stored data.
- All earlier mealbook and mcp-common tests still pass. Report real test counts.

DOCS
Update docs/mealbook.md (the decision log for the three food kinds, the append-only
rule, evidence, lookup order, rejected alternatives, deferred: label photo storage,
confirmations and voting, update notices for personal variants), docs/mcp-conventions.md
(shared-catalog pattern), the roadmap and docs/session-log.md.

CHECKS BEFORE YOU FINISH
No secrets in git or logs. Nothing of Kevin's personal foods in the shared catalog.
Counts unchanged after migration. Report anything you were unsure about.
