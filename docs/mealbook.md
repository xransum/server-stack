# mealbook

**Status: idea — needs scoping.**

Personal MCP server for meal logging, macro tracking, and food database integration.
Part of the personal MCP fleet — see `docs/mcp-roadmap.md` for context and build order.

This doc records what is known so far and the open questions that must be resolved
before a build spec can be written.

---

## Why This Exists

Food intake data currently lives in claude.ai artifact files (Food Guide, Portion Cheat
Sheet, Meal Planner) that no agent can read across sessions. There is no durable macro
log, no daily target tracking, and no way to link meals to recipes or to bodyweight
trend. mealbook would give Claude persistent, queryable access to daily food intake so
it can reason about nutrition alongside workout data from liftbook.

---

## Existing Data

The following personal datasets exist in claude.ai artifact databases. Each must be
exported manually as JSON before import into mealbook. See `docs/mcp-roadmap.md` for
the export workflow note.

| Dataset | Description |
|---|---|
| Food Guide | Personal reference of common foods with per-gram macros and label values |
| Portion Cheat Sheet | Common portion sizes for personal staples |
| Meal Planner | Historical or template meal plans |

Exact JSON shapes are unknown until the exports are done. Shapes must be recorded here
before the import tool is built.

---

## Proposed Scope

- Log meals with amounts in grams.
- Per-gram macros for all foods (protein, carbs, fat, calories).
- Daily macro targets, configurable.
- Custom foods for personal staples with label values (from Food Guide).
- Public food database for everything else.
- Links to cookbook recipes by handle. Macros estimated from ingredient list.
- Import from the existing Food Guide, Portion Cheat Sheet, and Meal Planner data.

---

## Open Questions (Must Be Resolved Before Build)

**1. Food data source**

The main open question. Options:

| Option | Pros | Cons |
|---|---|---|
| USDA FoodData Central | Free, comprehensive, US-centric, no API key required for bulk download | Large dataset to host locally; nutrient data varies by food entry quality |
| Open Food Facts | Free, Creative Commons, barcode scanning possible, global coverage | Quality varies widely; many entries are incomplete or incorrect |
| Custom only | Zero dependency, full control | Coverage limited to foods you manually enter; impractical for general use |

**Decision needed:** which public food database to use. Must verify license terms and
whether bulk download is available (to avoid runtime API calls). Current lean: USDA
FoodData Central for the foundation, with Open Food Facts as a supplement for branded
products. **Unverified — verify at build time.**

**2. Bodyweight**

Should bodyweight live in mealbook or liftbook? Current lean: **bodyweight stays in
liftbook** because it is directly relevant to strength tracking and fat loss signals.
mealbook can read bodyweight trend through Claude calling the liftbook connector, not
through a shared database.

**Decision needed:** confirm before building either service. If bodyweight moves to
mealbook later, liftbook's `log_bodyweight` and `bodyweight_trend` tools must be
removed and redirected.

**3. Integration with liftbook**

mealbook and liftbook do not share a database. Cross-service questions (e.g. "am I
eating enough protein relative to my training volume this week?") are answered by
Claude calling both connectors and reasoning over the combined results. A nightly
read-only export for automated cross-service reporting is deferred.

**Decision needed:** confirm this integration model is sufficient before building.

**4. Cookbook recipe macros**

Linking a meal log entry to a cookbook recipe is straightforward (store the recipe
handle). Estimating macros from the recipe's ingredient list requires parsed ingredients
(Phase 1 of cookbook) and canonical ingredient → food DB mapping (Phase 5 of cookbook).
Both are deferred. Until they exist, recipe-linked meals log macros manually.

**Decision needed:** whether mealbook should wait for cookbook Phase 1 before building,
or build now with manual macro entry and add recipe linking later.

---

## Anticipated Data Model (Sketch)

Not final — decisions above affect the shape.

```
foods               custom and imported foods
  id, handle, name, source (custom | usda | off), external_id,
  calories_per_100g, protein_per_100g, carbs_per_100g, fat_per_100g,
  notes

daily_targets       configurable macro targets
  id, effective_date, calories, protein_g, carbs_g, fat_g

meal_logs           one entry per food item logged
  id, date, meal_label (breakfast | lunch | dinner | snack | other),
  food_id, amount_g, recipe_handle (nullable), notes, created_at
```

---

## Anticipated Tools (Sketch)

| Tool | Description |
|---|---|
| `log_meal(date, meal, food, amount_g, notes?)` | Log a food item. Idempotent via client id. |
| `daily_summary(date)` | Total macros for a date, vs. targets, meal breakdown. |
| `macro_trend(days)` | Rolling average macros per day, vs. targets. |
| `find_food(query)` | Search custom + public food database. |
| `add_custom_food(name, macros, notes?)` | Add a personal food with known macros. |
| `set_targets(calories, protein, carbs, fat, effective_date?)` | Update daily macro targets. |
| `list_meals(date?, limit)` | Recent meal log entries. |
| `export()` | Full JSON export of personal.db. |

---

## Native Install

**Not built yet.** This section will document the native install steps once the service
exists.

---

## Docker Install

**Not built yet.** This section will document the Docker install and compose integration
once the service exists.

Expected:
- `docker/mealbook/` — Dockerfile, `example.env`
- `compose/docker-compose.yml` — `mealbook` service, `media` profile, port TBD
- `compose/mealbook.env` — live secrets on media-vm, gitignored
- Hostname: `mealbook.xransum.com`
- NPM proxy host on edge-vm, CF Tunnel ingress rule

---

## Deferred

- **Cookbook recipe macros:** requires cookbook Phase 1 (parsed ingredients) and
  Phase 5 (nutrition mapping). No timeline.
- **Barcode scanning:** Open Food Facts supports barcode lookup. Not useful for a
  CLI/Claude workflow. Deferred indefinitely.
- **Automated cross-service reporting with liftbook:** nightly export and joined
  reporting deferred. Claude calling both connectors is sufficient for personal use.
