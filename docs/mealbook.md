# mealbook

Personal MCP server for meal logging, macro tracking, barcode lookup, and inventory management.
Part of the personal MCP fleet — see `docs/mcp-roadmap.md` for context and build order.

---

## Why This Exists

Food intake data was spread across Claude.ai artifact files with no durable log and no cross-session
access. mealbook gives Claude persistent, queryable access to daily food intake, macro targets,
a personal food guide with barcode lookup, and fridge/pantry inventory — all private per user.

---

## Status

- Schema v3 (inventory_items, inventory_movements, user_settings, opened_days on custom_foods)
- Multi-user live: each user has `/data/users/<github_id>/mealbook.db`
- Auth via GitHub OAuth; allowlist controlled by `MEALBOOK_GITHUB_ALLOWED_USERS`
- USDA Branded Foods local DB with weekly sync; Open Food Facts fallback
- Inventory with use-by tracking, state machine, and automatic log_meal decrement
- Per-user timezone (IANA) stored in `user_settings`

---

## Schema history

| Version | Changes |
|---|---|
| v1 | custom_foods, meal_templates, daily_targets, meal_log |
| v2 | barcode, brand, source, external_id, fetched_at, serving_label, sodium_mg on custom_foods; sodium_mg on meal_log |
| v3 | opened_days on custom_foods; inventory_items, inventory_movements, user_settings tables |

---

## Tools

| Tool | Type | Description |
|---|---|---|
| `list_foods` / `search_foods` / `get_food` | read | Food guide CRUD |
| `add_food` / `update_food` / `delete_food` | write | Food guide CRUD |
| `import_foods` / `export_foods` | write/read | Bulk food operations |
| `add_template` / `list_templates` / `get_template` / `update_template` / `delete_template` | write/read | Meal templates |
| `set_targets` / `get_targets` / `list_targets` | write/read | Daily macro targets |
| `log_meal` / `list_meals` / `get_meal` / `update_meal` / `delete_meal` | write/read | Meal log |
| `daily_summary` / `log_range_summary` / `macro_trend` | read | Analytics |
| `lookup_barcode` / `search_foods_external` / `save_food_from_lookup` / `usda_status` | read/write | Barcode lookup |
| `add_inventory_item` / `list_inventory` / `get_inventory_item` / `update_inventory_item` / `delete_inventory_item` | write/read | Inventory CRUD |
| `open_item` / `discard_item` / `mark_done` | write | Inventory state transitions |
| `use_first` | read | What to eat first (urgency sorted) |
| `adjust_inventory` / `make_batch` / `complete_to_make` / `inventory_summary` | write/read | Inventory operations |
| `set_timezone` / `get_settings` | write/read | User settings |
| `export` | read | Full data export |

---

## Inventory feature

### Design decisions

**1. Private scope per user**

Inventory shows what someone has at home. It is classified PRIVATE: all inventory tables
live in `/data/users/<id>/mealbook.db`. Nothing goes to the shared database or the
future shared food catalog. Rejected: shared inventory (makes no sense for a household
tracker; different users have different fridges).

**2. Grams everywhere**

All amounts are in grams on hand. Tool descriptions tell Claude to convert package sizes
at the call layer (e.g. 20 oz = 567 g). This keeps the schema and all math uniform.
Rejected: count-based units (requires a unit→gram conversion table per food — deferred).
Rejected: ml without density (ml foods are skipped for inventory decrement unless a
density is known — noted in log_meal).

**3. Movements table for reversibility**

Every change to `grams_on_hand` writes a row to `inventory_movements` (item_id,
delta_g, reason, meal_id, prev_status, new_status). This makes delete_meal and
update_meal fully reversible without storing old values: just reverse the movements.
Reasons: `restock | adjust | meal | meal_reversal | discard | correction`.
Rejected: updating grams_on_hand only — no audit trail, no reversal path.

**4. No cross-service calls**

A `to_make` inventory item can carry a free-text `recipe_ref` (a cookbook handle).
Claude orchestrates between connectors; mealbook never calls cookbook. This avoids
coupling, circular auth, and failure-mode cascades.

**5. Shelf life is guidance, not food safety**

`opened_days` on custom_foods is a user-configured shelf life. It is used by
`open_item()` and `add_inventory_item(status=opened)` to auto-calculate a `use_by` date.
Every tool description that surfaces this date explicitly states it is guidance, not a
food-safety guarantee. Rejected for now: importing USDA FoodKeeper dataset (license
verification and format assessment needed — deferred, see below).

**6. Fresh produce vs frozen/packaged pattern**

- Fresh produce (broccoli, bananas, apples): stock as `opened` immediately.
  `opened_days` on the food drives `use_by` automatically. `use_first()` surfaces
  these ahead of longer-shelf items as days_left shrinks.
- Frozen/packaged goods: stock as `sealed` with the label `use_by`. `open_item()`
  recalculates `use_by = min(label_use_by, opened_date + opened_days)` when first
  opened.
- Claude classifies which pattern applies based on context; the tool handles the math.
- `use_by_source` records which won: `label | shelf_life | manual`.

**7. No auto-close threshold**

There is no code-level threshold for closing small remainders (e.g. 40g left after a
460g meal from a 500g bag). Claude manages these explicitly using `mark_done()` or
`discard_item()` based on context. What counts as negligible is food-dependent and
serving-dependent — a fixed number in code would be wrong for most foods. Claude sees
the remainder and decides.

**8. Per-user timezone**

`user_settings` table stores an IANA timezone string (e.g. `America/New_York`). When
set, `_user_today()` returns today's date in that timezone instead of UTC. This matters
for inventory tools: a midnight log in UTC might be "yesterday" in New York. When unset,
tools use UTC and include a note telling Claude to ask the user for their timezone and
call `set_timezone()`. Existing explicit date arguments always take priority.

### State machine

```
to_make  ──→  sealed
         ──→  opened
sealed   ──→  opened
         ──→  done
         ──→  discarded
opened   ──→  done
         ──→  discarded
done     ──→  opened  (restore only)
         ──→  sealed  (restore only)
discarded──→  opened  (restore only)
         ──→  sealed  (restore only)
```

Invalid transitions return a clear error listing allowed transitions from the current status.

### log_meal integration

When `source='tracked'`, `food` is provided, `amount_g` is provided, and
`from_inventory=True` (default):

1. If `inventory_item` is explicitly given, use that item. If its `food_id` doesn't
   match the logged food, raise an error.
2. Otherwise auto-pick: among items for that food with `grams_on_hand > 0` and
   `status IN ('opened','sealed')`, choose opened before sealed, then earliest use_by,
   then oldest (created_at).
3. If no item exists: log the meal normally, no inventory change, no error.
4. All three operations (meal INSERT, inventory UPDATE, movement INSERT) are done in
   a single connection block — atomically in SQLite WAL mode.
5. If `grams_to_deduct > grams_on_hand`: set grams to 0, mark done, return a
   `shortfall_warning` in `inventory_change`.
6. The response always includes `inventory_change` when a decrement happened.

`update_meal` applies the grams difference to the linked item when `amount_g` changes.
`delete_meal` reverses all `meal` movements for that meal_id, restoring grams and
reopening items that were marked done by that movement. Archived items are skipped with
a note.

`from_inventory=False` bypasses all inventory logic (eating out, meal not from stock).
Estimated and untracked entries never touch inventory.

---

## Native install

**Decommissioned.** The native serverhub target was decommissioned 2026-10-21.
See `services/mealbook.service` for historical reference.

---

## Docker install

```
docker/mealbook/
  Dockerfile
  example.env
compose/docker-compose.yml  — mealbook service, media profile, port 8088
compose/mealbook.env        — live secrets on services-vm (gitignored)
```

Hostname: `mealbook.xransum.com` (CF Tunnel via NPM on edge-vm)

Data layout on services-vm:
```
/data/auth.db                              — OAuth, tokens, API counters
/data/shared/mealbook.db                   — empty (future shared food catalog)
/data/users/<github_id>/mealbook.db        — private per-user data
/data/backups/                             — nightly backups
/data/mealbook-seed.json                   — personal food guide seed (gitignored)
/data/usda-branded.db                      — USDA Branded Foods local DB (rebuildable)
```

---

## Deferred

| Item | Notes |
|---|---|
| FoodKeeper import | USDA FoodKeeper shelf-life dataset. Verify license and format before building. Record as a possible import, do not build yet. |
| Count-based units | e.g. "3 eggs" or "1 can". Requires unit→gram conversion table per food. Deferred. |
| ml density for inventory | ml-measured foods need a density to convert to grams for decrement. Skipped with a note when density unknown. Deferred. |
| Expiry notifications | Push/Discord alert when items are about to expire. `use_first()` covers interactive use. Deferred. |
| Sharing inventory between users | Inventory is private by design. Cross-user sharing would require a separate shared scope and consent model. Deferred indefinitely. |
| Cross-service liftbook+mealbook reporting | Joined reporting via nightly export. Claude calling both connectors is sufficient. Deferred. |
| Shared food catalog | SharedDb is initialized but empty. A shared catalog of common foods visible to all users is planned but not built. |
