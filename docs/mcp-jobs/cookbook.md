JOB: cookbook (recipe MCP, phased, heaviest parsing first)

Read AGENTS.md first and follow it. Branch: cookbook. Commit format
"cookbook: imperative summary". Open a PR per phase, do not merge. No secrets.
Also save this spec verbatim as docs/mcp-jobs/cookbook.md.
Do phase 0 and 1 now and plan phases 2 to 6 in docs only (docs/cookbook.md).

CONTEXT
Source data: repo xransum/recipes (served at recipes.kevin-haas.com), 70K+ recipes at
recipes/individual/*.json with keys title, directions[], ingredients[] (free text),
lang, tags[] (empty in samples), source, sourceUrl. No servings, times or nutrition.
Near-duplicates exist. The site search is title-only with a 6.3 MB recipes/index.json.
scripts/build regenerates the HTML and indexes and handles slug collisions; do not break
it. This is a separate connector from spotbook, with its own hostname, port, GitHub
OAuth app (verify whether one app can serve multiple callback URLs) and container.

HARD RULES
- No LLM and no paid API anywhere in the pipeline or at runtime.
- Never overwrite original recipe files. Enriched data goes to a separate tree.
- Two SQLite files on local disk: recipes.db (derived, rebuildable from the repo) and
  personal.db (irreplaceable: saved recipes, personal recipes, notes, ratings, pantry,
  shopping lists, meal plans), which is backed up daily like spotbook (14 kept) and
  gets a pre-migration backup.
- Follow the MCP conventions: handles, get/update/delete for every entity, idempotent
  writes, short results, readOnlyHint, non-root container, /health.
- Python stdlib for scripts where practical; new dependencies need a line in the
  decision log with why and license. Candidates, unverified: ingredient-parser-nlp for
  parsing, rapidfuzz for fuzzy matching. Verify they install and work before relying
  on them.

PHASES
Phase 0, ingest: script that reads the repo checkout and builds recipes.db with
FTS5 (bm25) over title, ingredients and directions. Report counts, parse failures,
languages, empty fields.
Phase 1, parse and canonicalize (the heavy part): parse every free text ingredient line
into quantity, unit, name, preparation notes. Map names to a canonical ingredient list
through an alias YAML file plus fuzzy matching. Produce a real coverage report: percent
of lines parsed, percent mapped to a canonical ingredient, top 200 unmapped names by
frequency. I expand the alias file from that report and re-run until coverage is
acceptable. Store parsed rows in recipe_ingredients. Make the run resumable and time it.
Phase 2, dedupe: detect near-duplicate recipes (title plus ingredient-set similarity),
cluster them, pick a canonical one, keep links to the rest. Report clusters before
removing anything from search results.
Phase 3, tags: conservative rule-based tags (diet, meal type, main ingredient,
cuisine only where the evidence is strong). Every tag records the rule that produced
it. Report counts.
Phase 4, write-back (plan, then build): write enriched JSON (parsed ingredients,
canonical names, tags, cluster id) to a separate tree in xransum/recipes, for example
recipes/enriched/, without touching originals, plus a better search index for the site.
Phase 5, nutrition (plan only): USDA FoodData Central mapping from canonical
ingredients, labeled as estimates. Verify license and rate limits first.
Phase 6, semantic search (plan only): local embeddings only, no API. Evaluate size and
speed on the homelab hardware first.

TOOLS (phase 1 delivers the first group; later phases extend)
search_recipes(query, include, exclude, tags, limit), get_recipe(ref),
find_by_pantry(ingredients, max_missing), shopping_list(recipe_refs, servings?),
save_recipe, add_personal_recipe, update_recipe, delete_recipe (soft), rate_recipe,
list_saved, export. Recipes get stable handles from their slug. Results are summaries;
full detail only through get_recipe.

DELIVERABLES
Phase 0 and 1 code under docker/cookbook/, Dockerfile, example.env, compose entry,
docs/cookbook.md decision log (why, rejected alternatives, gotchas, deferred items,
limitations), tests, coverage report committed as docs, session-log entry.

CHECKS BEFORE YOU FINISH
Nothing in the original recipe files changed. No secrets in git or logs. Report real
timings, real coverage numbers, parse failures, and anything you were unsure about.
