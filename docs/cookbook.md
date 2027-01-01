# cookbook

**Status: backlog — no timeline.**

Personal MCP server for the xransum/recipes recipe collection (70K+ recipes). Search,
pantry matching, shopping lists, personal recipes. Part of the personal MCP fleet —
see `docs/mcp-roadmap.md` for context and build order.

The full build spec is saved verbatim at `docs/mcp-jobs/cookbook.md`. This doc
records the design decisions and data findings that have already been made, plus
the phase plan.

---

## Why This Exists

The xransum/recipes repo contains 70K+ recipes scraped from various sources. The site
search is title-only. Claude has no access to the recipe data at all — it cannot search
by ingredient, filter by diet, suggest what to make from a pantry, or generate a
shopping list. cookbook gives Claude structured access to the full collection plus a
personal layer (saved recipes, ratings, pantry, shopping lists, meal plans).

---

## Source Data Findings

Source: `xransum/recipes` repo, `recipes/individual/*.json`.

Each recipe has:
- `title` (string)
- `directions[]` (array of strings)
- `ingredients[]` (array of free-text strings, e.g. `"2 cups all-purpose flour, sifted"`)
- `lang` (language code)
- `tags[]` (array — **empty in all sampled files**)
- `source` (string)
- `sourceUrl` (string)

Missing from source data: servings, prep time, cook time, nutrition.

**Near-duplicates exist.** The same recipe appears multiple times under slightly
different titles or from different sources. Phase 2 (dedupe) addresses this.

**Site search is title-only** via a 6.3 MB `recipes/index.json`. FTS5 over ingredients
and directions is not available on the site — it is only available through cookbook.

**`scripts/build`** regenerates the HTML and indexes and handles slug collisions.
cookbook must never touch original recipe files. All enriched data goes to a separate
tree (e.g. `recipes/enriched/`) or stays in `recipes.db` only.

---

## Decisions

**Two SQLite databases:**
- `recipes.db` — derived, rebuildable from the repo. FTS5 index, parsed ingredients,
  canonical names, tags, cluster IDs. Safe to delete and rebuild.
- `personal.db` — irreplaceable. Saved recipes, personal recipes, notes, ratings,
  pantry, shopping lists, meal plans. Backed up daily (14 kept) with a pre-migration
  backup. Never rebuilt from source.

**Reason:** blast radius isolation. A rebuild of the recipe index never touches personal
data. The personal DB follows the same backup rules as spotbook.

**No LLM, no paid API anywhere in the pipeline or at runtime.**

**Reason:** ingredient parsing and canonicalization must be fast, free, deterministic,
and runnable offline. LLM-based parsing introduces cost, latency, and non-determinism
into a batch pipeline over 70K+ recipes. Fuzzy matching with an alias YAML file is
maintainable and auditable.

**Candidate libraries (unverified at time of writing):**
- `ingredient-parser-nlp` for parsing free-text ingredient lines into quantity/unit/name
- `rapidfuzz` for fuzzy name matching

Both must be verified to install and produce acceptable output before the build relies
on them. Alternatives or stdlib fallbacks must be documented if they do not.

**Never overwrite original recipe files.** Enriched data goes to `recipes/enriched/`
in the recipes repo or stays in `recipes.db`. The `scripts/build` pipeline must
continue to work unchanged.

**Separate connector from spotbook.** cookbook has its own hostname, port, GitHub OAuth
app, and container. It is added to Claude as a separate MCP connector.

**Handles from slugs.** Recipes get stable handles derived from their existing slug
in the recipes repo. Handle collisions resolved with `-2`, `-3` suffixes.

---

## Phase Plan

| Phase | Description | Status |
|---|---|---|
| 0 — Ingest | Read repo, build `recipes.db` with FTS5 (bm25) over title, ingredients, directions. Report counts, parse failures, languages, empty fields. | Planned |
| 1 — Parse and canonicalize | Parse every free-text ingredient line into quantity/unit/name/prep. Map names to canonical list via alias YAML + fuzzy matching. Coverage report: % parsed, % mapped, top 200 unmapped. Resumable, timed. Store in `recipe_ingredients`. | Planned |
| 2 — Dedupe | Near-duplicate detection via title + ingredient-set similarity. Cluster, pick canonical, keep links. Report clusters before removing anything from search. | Planned |
| 3 — Tags | Rule-based tags: diet, meal type, main ingredient, cuisine (conservative — only where evidence is strong). Every tag records the rule that produced it. | Planned |
| 4 — Write-back | Write enriched JSON to `recipes/enriched/` in the recipes repo (not originals). Better search index for the site. Build before implementing. | Planned |
| 5 — Nutrition | USDA FoodData Central mapping from canonical ingredients. Labeled as estimates. Verify license and rate limits before starting. | Planned (no timeline) |
| 6 — Semantic search | Local embeddings only, no API. Evaluate size and speed on homelab hardware first. | Planned (no timeline) |

**Current plan: do phases 0 and 1 when this job is activated. Plan phases 2–6 in this
doc first. Do not start phases 2+ without updating the plan here.**

---

## Tools (Planned)

| Tool | Description | Hint |
|---|---|---|
| `search_recipes(query, include, exclude, tags, limit)` | FTS5 search over title, ingredients, directions. Filter by must-include or must-exclude ingredients. | readOnly |
| `get_recipe(ref)` | Full recipe detail: title, ingredients (raw + parsed), directions, tags, source, handle. | readOnly |
| `find_by_pantry(ingredients, max_missing)` | Recipes where all ingredients are available, or at most `max_missing` are not. | readOnly |
| `shopping_list(recipe_refs, servings?)` | Aggregate ingredient list for a set of recipes, optionally scaled by servings. | readOnly |
| `save_recipe(ref)` | Save a public recipe to `personal.db`. | write |
| `add_personal_recipe(title, ingredients, directions, ...)` | Add a hand-written personal recipe. Gets a handle. Idempotent. | write |
| `update_recipe(ref, ...)` | Update personal recipe or notes/rating on a saved public recipe. | write |
| `delete_recipe(ref, hard?)` | Soft delete (default) or hard delete a saved/personal recipe. | write |
| `rate_recipe(ref, rating, notes?)` | Rate a recipe 1–5. | write |
| `list_saved(tags?, limit)` | List saved and personal recipes. | readOnly |
| `export()` | Full JSON export of `personal.db`. | readOnly |

---

## Native Install

**Not built yet.** This section will document the native install steps once the service
exists.

---

## Docker Install

**Not built yet.** This section will document the Docker install and compose integration
once the service exists.

Expected:
- `docker/cookbook/` — Dockerfile, `example.env`
- `compose/docker-compose.yml` — `cookbook` service, `apps` profile, port TBD
- `compose/cookbook.env` — live secrets on services-vm, gitignored
- Hostname: `cookbook.xransum.com`
- NPM proxy host on edge-vm, CF Tunnel ingress rule

---

## Deferred

- **Nutrition (Phase 5):** USDA FoodData Central mapping. License and rate limits must
  be verified before starting. Labeled as estimates only — not suitable for medical use.
- **Semantic search (Phase 6):** local embeddings only. Must evaluate model size and
  inference speed on services-vm hardware before committing.
- **Meal planning integration:** cookbook provides recipes; mealbook references them by
  handle. No shared DB. Integration is through Claude calling both connectors.
- **Site search improvement (Phase 4):** a better search index for recipes.kevin-haas.com
  is a nice-to-have, not a prerequisite for the MCP connector.
