JOB: mealbook barcode and label lookup (extends the live mealbook service)

Read AGENTS.md and docs/mcp-conventions.md first and follow them. Work directly on
main, no branch and no PR. Commit format "mealbook: imperative summary", and push to
main when the tests pass. Make small commits per step (schema migration, adapters,
importer, tools, docs) so each one can be reverted on its own. No secrets in git,
logs or docs. Also save this spec verbatim as docs/mcp-jobs/mealbook-lookup.md.

CONTEXT
Mealbook is live (port 8088, schema v1, 25 tools, built on lib/mcp-common). Read
docker/mealbook/app/mealbook/db.py and tools.py before changing anything. Foods live
in custom_foods and store macros per reference serving (amount_g, calories,
protein_g, nullable carbs_g, fat_g, fiber_g, sugar_g). Personal data comes from a
gitignored seed file in the container volume and must never enter git.
Goal: I send Claude a photo of a barcode or a nutrition label, or just a brand and
item name, and mealbook finds nutrition facts for it, with confirmation before
anything is saved. Claude reads the photo itself, so the server needs no image or
barcode scanning, only lookup by barcode digits and by brand and name.

LOOKUP ORDER (source adapters, each optional and skippable)
1. Personal foods table (custom_foods). Always checked first, and a personal entry
   always wins over any imported data.
2. Local USDA Branded Foods copy (see below), by normalized barcode.
3. Open Food Facts live API, by barcode. Needs a custom User-Agent naming the app.
   It has been unreliable: short timeout (3 to 5 seconds), and any error or timeout
   means skip to the next source, never fail the call.
4. Nothing found: return not_found plus a hint that Claude should read the label
   from a photo and save it with add_food.
For brand and item name search: local USDA copy first, then the USDA FoodData
Central search API (free data.gov key, optional) filtered to Branded.
Every adapter implements find_by_barcode(code) and search(brand, name) so more
sources can be added later. FatSecret is deliberately NOT included: its free Basic
tier excludes barcode lookup, and its terms on storing data are unverified.

SCHEMA (migration v2, back up before migrating, reuse the mcp-common pattern)
custom_foods gains: barcode (normalized GTIN, indexed, nullable), brand (nullable),
source (personal | label | usda | off, default personal for existing rows),
external_id, fetched_at, serving_label (for example "1 cup (240 g)").
Barcode normalization: strip non-digits, accept UPC-A (12), EAN-13, GTIN-14, and
normalize all to one canonical form (suggest GTIN-14 by left-padding zeros) in both
the importer and every lookup. Test that the same product scanned as 12 and 13
digits resolves identically.

LOCAL USDA COPY (separate rebuildable database)
- Separate SQLite file (for example /data/usda-branded.db), NOT inside mealbook.db,
  and excluded from the daily personal backup. It is disposable.
- Source: the USDA FoodData Central download page (fdc.nal.usda.gov/download-datasets),
  Branded Foods CSV (October 2026 release listed at about 432 MB zipped, about 3 GB
  unzipped). Releases appear roughly every April and October. Find the real download
  URL from the page. Verify the license/terms of the download (the API guide says CC0
  public domain, the download page states none) and record the result in the docs.
- Import by streaming from the zip, reading only the files needed to build rows of
  barcode, brand, description, serving size and unit in grams or ml, calories,
  protein, carbs, fat, fiber, sugar, and the fdc_id and release name. Do not load
  3 GB into memory. Check free disk on services-vm first and report it. Convert to a
  consistent basis and store per-100 g values plus serving size so mealbook can
  scale. Report import time, row counts, and rows skipped and why.
- Build into a temporary file and swap atomically only if the import succeeded;
  keep the previous release as rollback.
- Sync job: runs on a schedule (daily or weekly is fine), but a cheap check first:
  compare the release name or the file's Last-Modified/size, and download only when
  a new release exists. Never run in the request path. Failure sends an operational
  Discord alert via the existing webhook mechanism, with no personal data.
- Expose usda_status (read-only): release name, row count, last check, last import.

CACHING
Reuse the result cache in mcp-common if it fits (check its API and limits first);
do not build a second one. Cache live API responses in the rebuildable database,
not the personal one. Hits about 30 days, "not found" about 1 day, with a row cap and
oldest-first eviction. Each adapter has an allow_cache flag for sources whose terms
forbid storing.

TOOLS (follow conventions: short summaries, readOnlyHint on reads, handles)
- lookup_barcode(code): runs the lookup order, returns candidates with source,
  brand, name, serving, macros per serving and per 100 g, and whether it is already
  saved. Never saves.
- search_foods_external(brand?, query, limit<=10): same idea for name search.
- save_food_from_lookup(candidate_ref or fields, handle?, confirm=true): saves to
  custom_foods with source, barcode, external_id and fetched_at. Requires an explicit
  confirm so nothing is saved silently. Idempotent on barcode.
- add_food and update_food accept the new fields (barcode, brand, source,
  serving_label) so a label photo can create a food or fill the nullable carbs, fat
  and fiber on the existing 83 foods without changing their macros otherwise.
- usda_status as above.
Tool descriptions must tell Claude: read the barcode digits or the label from the
photo; show the top candidates with serving size and macros per 100 g and per
serving; confirm before saving; prefer personal foods; if a label and a database
disagree, trust the label.

CONFIG (add to example.env, live values only in compose/mealbook.env on services-vm)
MEALBOOK_USDA_API_KEY (optional), MEALBOOK_USDA_DB_PATH, MEALBOOK_OFF_USER_AGENT,
MEALBOOK_USDA_SYNC_ENABLED, plus a timeout setting. Missing key must degrade
cleanly, not crash. I have already created the USDA key and will put it in
compose/mealbook.env myself. Never write it anywhere else.

TESTS
Migration v2 from a v1 database with data; barcode normalization across formats;
lookup order and the personal entry winning; each adapter timing out or erroring
without failing the call; atomic swap leaving the old copy on a failed import;
streaming import on a small fixture CSV; confirm required before save; idempotent
save; cache hit, miss and expiry; no secrets in logs. The full suite must pass
before every push, not only the last one.
Before relying on assumptions, test 5 real pantry barcodes against the local import
and the live USDA search (I will supply them) and report the hit rate. Also report
whether the 12-digit and 13-digit forms of the same barcode resolve to the same
product.

DEPLOY AND SAFETY (there is no PR to catch mistakes)
- Before running the migration on the live volume, confirm a fresh backup of
  mealbook.db exists.
- Record the counts from list_foods, daily_summary and list_meals before migrating.
- Redeploy the container only after the final push. Then verify /health responds,
  call list_foods and daily_summary, and confirm the counts match what they were
  before the migration.
- The seed file and the USDA data must not appear in git.

DOCS
Update docs/mealbook.md: it still says "idea, needs scoping", so rewrite it as the
real service doc and decision log (why, rejected alternatives including FatSecret and
paid APIs, gotchas, deferred items, limitations such as US-centric USDA data and
release lag of up to about six months). Update the roadmap row, the conventions
doc if a new pattern was added, and docs/session-log.md.

CHECKS BEFORE YOU FINISH
Existing mealbook tests still pass, the container still starts and /health works,
existing logged meals and foods are unchanged after migration, and no secrets are in
git or logs. Report real numbers (import time, rows, disk use, test count) and
anything you were unsure about.