"""
server.py — MCP server entry point for mealbook.

Run:
  uvicorn mealbook.server:app --host 0.0.0.0 --port 8088 --proxy-headers
    --forwarded-allow-ips='*'
"""

from __future__ import annotations

import logging
import os

from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl

from mcp_common.auth import McpAuthProvider
from mcp_common.config import require_env, optional_env
from mcp_common.context import current_user
from mcp_common.db import DbRegistry
from mcp_common.server import build_app, build_token_verifier
from mcp_common.backup import start_backup_scheduler_multi

from .db import Db, AuthDb, SharedDb
from .tools import (
    tool_add_food,
    tool_add_template,
    tool_daily_summary,
    tool_delete_food,
    tool_delete_meal,
    tool_delete_template,
    tool_export,
    tool_export_foods,
    tool_get_food,
    tool_get_meal,
    tool_get_targets,
    tool_get_template,
    tool_import_foods,
    tool_list_foods,
    tool_list_meals,
    tool_list_targets,
    tool_list_templates,
    tool_log_meal,
    tool_log_range_summary,
    tool_lookup_barcode,
    tool_macro_trend,
    tool_save_food_from_lookup,
    tool_search_foods,
    tool_search_foods_external,
    tool_set_targets,
    tool_update_food,
    tool_update_meal,
    tool_update_template,
    tool_usda_status,
    # Inventory
    tool_add_inventory_item,
    tool_list_inventory,
    tool_get_inventory_item,
    tool_update_inventory_item,
    tool_delete_inventory_item,
    tool_use_first,
    tool_open_item,
    tool_discard_item,
    tool_mark_done,
    tool_adjust_inventory,
    tool_make_batch,
    tool_complete_to_make,
    tool_inventory_summary,
    tool_set_timezone,
    tool_get_settings,
    # Shared food catalog
    tool_find_food,
    tool_get_shared_food,
    tool_submit_branded_food,
    tool_use_shared_food_as_personal,
)

log = logging.getLogger(__name__)


def _parse_allowed_users(multi_str: str, single_id_str: str) -> dict[int, str | None]:
    """
    Parse MEALBOOK_GITHUB_ALLOWED_USERS (multi-user) or fall back to
    MEALBOOK_GITHUB_ALLOWED_USER_ID (legacy single-user).

    Multi format: "29680216:xransum,99999:otheruser" or "29680216,99999"
    Single format: "29680216"
    """
    if multi_str:
        result: dict[int, str | None] = {}
        for entry in multi_str.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                id_str, label = entry.split(":", 1)
                result[int(id_str.strip())] = label.strip() or None
            else:
                result[int(entry)] = None
        return result
    elif single_id_str:
        return {int(single_id_str): None}
    else:
        raise RuntimeError(
            "MEALBOOK_GITHUB_ALLOWED_USERS or MEALBOOK_GITHUB_ALLOWED_USER_ID is required"
        )


def _build_config() -> dict:
    return {
        "public_base_url":      require_env("MEALBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "data_root":            optional_env("MEALBOOK_DATA_ROOT", "/data"),
        "backup_dir":           optional_env("MEALBOOK_BACKUP_DIR", "/data/backups"),
        "github_client_id":     require_env("MEALBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret": require_env("MEALBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_users": _parse_allowed_users(
            optional_env("MEALBOOK_GITHUB_ALLOWED_USERS", ""),
            optional_env("MEALBOOK_GITHUB_ALLOWED_USER_ID", ""),
        ),
        "discord_webhook":      optional_env("MEALBOOK_DISCORD_WEBHOOK", ""),
        # USDA / lookup config — all optional, degrade cleanly if missing
        "usda_db_path":         optional_env("MEALBOOK_USDA_DB_PATH", "/data/usda-branded.db"),
        "usda_api_key":         optional_env("MEALBOOK_USDA_API_KEY", ""),
        "usda_sync_enabled":    optional_env("MEALBOOK_USDA_SYNC_ENABLED", "true").lower() == "true",
        "off_user_agent":       optional_env("MEALBOOK_OFF_USER_AGENT",
                                             "mealbook-mcp/1.0 (xransum@users.noreply.github.com)"),
    }


def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()
    os.environ.setdefault("MCP_SERVICE_NAME", "mealbook")

    data_root = cfg["data_root"]
    auth_db_path = f"{data_root}/auth.db"
    shared_db_path = f"{data_root}/shared/mealbook.db"

    # Per-user private DB registry (each user gets /data/users/<id>/mealbook.db)
    registry = DbRegistry(
        data_root=data_root,
        service_name="mealbook",
        db_class=Db,
    )

    # Shared auth DB — oauth/tokens/users/api_usage counters
    auth_db = AuthDb(auth_db_path)
    auth_db.migrate_add_user_id_columns()

    # Shared food catalog DB — active food catalog
    shared_db = SharedDb(shared_db_path)

    # Start USDA sync scheduler (background thread, daemon)
    from .usda_importer import start_sync_scheduler
    start_sync_scheduler(
        usda_db_path=cfg["usda_db_path"],
        discord_webhook=cfg["discord_webhook"],
        enabled=cfg["usda_sync_enabled"],
    )

    auth_provider = McpAuthProvider(
        db=auth_db,
        service_name="mealbook",
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_users=cfg["allowed_github_users"],
        discord_webhook=cfg["discord_webhook"],
    )

    mcp_url = f"{cfg['public_base_url']}/mcp"
    token_verifier = build_token_verifier(auth_provider, mcp_url)

    mcp = MCPServer(
        "mealbook",
        token_verifier=token_verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(cfg["public_base_url"]),
            resource_server_url=AnyHttpUrl(mcp_url),
            required_scopes=[],
            validate_token_resource=True,
        ),
    )

    # -----------------------------------------------------------------------
    # Register tools
    # All tools call current_user() to get the per-request user ID, then
    # use registry.private_db(user_id) to get the user-specific database.
    # API cap tools (lookup_barcode, search_foods_external, usda_status)
    # also receive auth_db so counters are tracked globally in auth.db.
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_foods(
        query: str | None = None,
        food_group: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List foods in your personal food guide.
        ALWAYS call search_foods() before asking about a food — it may already
        be in your guide.
        food_group: Protein | Carbs | Veggies | Extras
        """
        db = registry.private_db(current_user())
        return tool_list_foods(db, query=query, food_group=food_group,
                               include_archived=include_archived, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def search_foods(query: str) -> dict:
        """
        Search your personal foods by name, handle, or alias.
        Call this FIRST before asking about a food or looking it up online.
        """
        db = registry.private_db(current_user())
        return tool_search_foods(db, query)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_food(ref: str) -> dict:
        """Get full detail for a food by handle, name, or UUID. Prefer handles."""
        db = registry.private_db(current_user())
        return tool_get_food(db, ref)

    @mcp.tool()
    def add_food(
        name: str,
        calories: float,
        protein_g: float,
        food_group: str | None = None,
        amount_g: float | None = None,
        amount_ml: float | None = None,
        carbs_g: float | None = None,
        fat_g: float | None = None,
        fiber_g: float | None = None,
        sugar_g: float | None = None,
        sodium_mg: float | None = None,
        barcode: str | None = None,
        brand: str | None = None,
        source: str | None = None,
        serving_label: str | None = None,
        notes: str | None = None,
        handle: str | None = None,
        aliases: list[str] | None = None,
        opened_days: int | None = None,
    ) -> dict:
        """
        Add a food to your personal guide. calories and protein_g required.
        carbs_g/fat_g/sodium_mg are optional — add later when you have the label.
        sodium_mg: milligrams of sodium per reference serving.
        barcode: raw barcode digits (normalized to GTIN-14 automatically).
        source: personal | label | usda | off (default: personal).
        notes: label source, preparation state (raw/cooked), assumptions.
        food_group: Protein | Carbs | Veggies | Extras
        opened_days: days a food stays good after opening (shelf life guidance, not
        food safety). Set when the user tells you a shelf life. Used by inventory
        to auto-calculate use_by when open_item() is called.
        """
        db = registry.private_db(current_user())
        return tool_add_food(db, name=name, calories=calories, protein_g=protein_g,
                             food_group=food_group, amount_g=amount_g, amount_ml=amount_ml,
                             carbs_g=carbs_g, fat_g=fat_g, fiber_g=fiber_g, sugar_g=sugar_g,
                             sodium_mg=sodium_mg, barcode=barcode, brand=brand,
                             source=source, serving_label=serving_label,
                             notes=notes, handle=handle, aliases=aliases,
                             opened_days=opened_days)

    @mcp.tool()
    def update_food(
        ref: str,
        name: str | None = None,
        handle: str | None = None,
        aliases: list[str] | None = None,
        food_group: str | None = None,
        amount_g: float | None = None,
        amount_ml: float | None = None,
        calories: float | None = None,
        protein_g: float | None = None,
        carbs_g: float | None = None,
        fat_g: float | None = None,
        fiber_g: float | None = None,
        sugar_g: float | None = None,
        sodium_mg: float | None = None,
        barcode: str | None = None,
        brand: str | None = None,
        source: str | None = None,
        serving_label: str | None = None,
        notes: str | None = None,
        opened_days: int | None = None,
        archived: bool | None = None,
    ) -> dict:
        """
        Update a food entry. Use this to add carbs/fat/sodium_mg when you get the label.
        sodium_mg: milligrams of sodium per reference serving.
        barcode: raw barcode digits (normalized to GTIN-14 automatically).
        source: personal | label | usda | off.
        opened_days: days a food stays good after opening (shelf life guidance).
        Set when the user tells you a shelf life for a food.
        ref: handle, name, or UUID. Prefer handles.
        """
        db = registry.private_db(current_user())
        return tool_update_food(db, ref, name=name, handle=handle, aliases=aliases,
                                food_group=food_group, amount_g=amount_g, amount_ml=amount_ml,
                                calories=calories, protein_g=protein_g, carbs_g=carbs_g,
                                fat_g=fat_g, fiber_g=fiber_g, sugar_g=sugar_g,
                                sodium_mg=sodium_mg, barcode=barcode, brand=brand,
                                source=source, serving_label=serving_label,
                                notes=notes, opened_days=opened_days, archived=archived)

    @mcp.tool()
    def delete_food(ref: str, hard: bool = False) -> dict:
        """
        Delete a food. Soft delete (default) archives it.
        Hard delete (hard=True) permanently removes it.
        """
        db = registry.private_db(current_user())
        return tool_delete_food(db, ref, hard=hard)

    @mcp.tool()
    def import_foods(foods: list[dict]) -> dict:
        """
        Bulk import foods from a list. Idempotent — skips existing handles.
        Each item: {name, calories, protein_g, food_group?, amount_g?,
        amount_ml?, carbs_g?, fat_g?, notes?, handle?}
        """
        db = registry.private_db(current_user())
        return tool_import_foods(db, foods)

    @mcp.tool(annotations={"readOnlyHint": True})
    def export_foods() -> dict:
        """Export all foods in your personal guide as JSON."""
        db = registry.private_db(current_user())
        return tool_export_foods(db)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_templates(include_archived: bool = False) -> dict:
        """List saved meal templates."""
        db = registry.private_db(current_user())
        return tool_list_templates(db, include_archived=include_archived)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_template(ref: str) -> dict:
        """Get a meal template by handle, name, or UUID."""
        db = registry.private_db(current_user())
        return tool_get_template(db, ref)

    @mcp.tool()
    def add_template(
        name: str,
        items: list[dict],
        description: str | None = None,
        notes: str | None = None,
        handle: str | None = None,
    ) -> dict:
        """
        Save a meal template. items: [{food_handle, grams}].
        Templates are reference-only — logging always records individual food items.
        Macros are estimated from your food guide.
        """
        db = registry.private_db(current_user())
        return tool_add_template(db, name=name, items=items, description=description,
                                 notes=notes, handle=handle)

    @mcp.tool()
    def update_template(
        ref: str,
        name: str | None = None,
        description: str | None = None,
        items: list[dict] | None = None,
        notes: str | None = None,
        archived: bool | None = None,
    ) -> dict:
        """Update a meal template. ref: handle, name, or UUID."""
        db = registry.private_db(current_user())
        return tool_update_template(db, ref, name=name, description=description,
                                    items=items, notes=notes, archived=archived)

    @mcp.tool()
    def delete_template(ref: str, hard: bool = False) -> dict:
        """Delete a meal template. Soft delete by default."""
        db = registry.private_db(current_user())
        return tool_delete_template(db, ref, hard=hard)

    @mcp.tool()
    def set_targets(
        calories_low: float,
        calories_high: float,
        protein_g: float,
        effective_date: str | None = None,
        carbs_g: float | None = None,
        fat_g: float | None = None,
        notes: str | None = None,
    ) -> dict:
        """
        Set daily macro targets. effective_date defaults to today.
        New targets take effect from effective_date forward.
        """
        db = registry.private_db(current_user())
        return tool_set_targets(db, calories_low=calories_low, calories_high=calories_high,
                                protein_g=protein_g, effective_date=effective_date,
                                carbs_g=carbs_g, fat_g=fat_g, notes=notes)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_targets(target_date: str | None = None) -> dict:
        """Get targets effective on a date (default today)."""
        db = registry.private_db(current_user())
        return tool_get_targets(db, target_date=target_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_targets() -> dict:
        """List all target configurations, newest first."""
        db = registry.private_db(current_user())
        return tool_list_targets(db)

    @mcp.tool()
    def log_meal(
        date: str,
        meal_label: str,
        food: str | None = None,
        amount_g: float | None = None,
        amount_ml: float | None = None,
        calories: float | None = None,
        protein_g: float | None = None,
        carbs_g: float | None = None,
        fat_g: float | None = None,
        source: str = "tracked",
        notes: str | None = None,
        inventory_item: str | None = None,
        from_inventory: bool = True,
        shared_food_ref: str | None = None,
    ) -> dict:
        """
        Log a food item. Each food is a separate entry.
        For tracked items: provide food (handle/name) and amount_g/amount_ml.
          Macros computed from your guide automatically.
        For shared catalog items: provide shared_food_ref (UUID from find_food())
          and amount_g. Macros are scaled and snapshotted — future revisions do
          not change this log entry.
        For estimated items: food=None, provide calories/protein_g,
          source='estimated', notes='what you had and how macros were estimated'.
        For untracked items: food=None, source='untracked', notes='what you ate'.
          Macros logged as 0, day shows as incomplete rather than missing.
        inventory_item: explicit inventory item ref to deduct from.
        from_inventory: set False if eating out or food not from stock.
          When True (default), automatically decrements the best matching inventory item.
        date: YYYY-MM-DD
        meal_label: breakfast | lunch | dinner | snack | other
        """
        db = registry.private_db(current_user())
        return tool_log_meal(db, date=date, meal_label=meal_label, food=food,
                             amount_g=amount_g, amount_ml=amount_ml,
                             calories=calories, protein_g=protein_g,
                             carbs_g=carbs_g, fat_g=fat_g,
                             source=source, notes=notes,
                             inventory_item=inventory_item,
                             from_inventory=from_inventory,
                             shared_food_ref=shared_food_ref,
                             shared_db=shared_db)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_meals(
        date: str | None = None,
        limit: int = 30,
    ) -> dict:
        """
        List meal log entries. date: YYYY-MM-DD to filter to one day.
        """
        db = registry.private_db(current_user())
        return tool_list_meals(db, date=date, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_meal(meal_id: str) -> dict:
        """Get a single meal log entry by id."""
        db = registry.private_db(current_user())
        return tool_get_meal(db, meal_id)

    @mcp.tool()
    def update_meal(
        meal_id: str,
        amount_g: float | None = None,
        amount_ml: float | None = None,
        calories: float | None = None,
        protein_g: float | None = None,
        notes: str | None = None,
        source: str | None = None,
    ) -> dict:
        """
        Correct a meal entry. Recalculates macros if amount changes.
        meal_id: from list_meals() or daily_summary().
        """
        db = registry.private_db(current_user())
        return tool_update_meal(db, meal_id, amount_g=amount_g, amount_ml=amount_ml,
                                calories=calories, protein_g=protein_g,
                                notes=notes, source=source)

    @mcp.tool()
    def delete_meal(meal_id: str) -> dict:
        """Permanently delete a meal log entry."""
        db = registry.private_db(current_user())
        return tool_delete_meal(db, meal_id)

    @mcp.tool(annotations={"readOnlyHint": True})
    def daily_summary(summary_date: str | None = None) -> dict:
        """
        Daily macro summary: totals vs targets, per-meal breakdown,
        remaining macros, flags for estimated/untracked entries.
        summary_date: YYYY-MM-DD (default today).
        If no targets are configured, totals are shown without targets.
        """
        db = registry.private_db(current_user())
        return tool_daily_summary(db, summary_date=summary_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def log_range_summary(
        start_date: str,
        end_date: str | None = None,
    ) -> dict:
        """
        Multi-day macro summary. Shows daily totals and averages.
        end_date defaults to today.
        """
        db = registry.private_db(current_user())
        return tool_log_range_summary(db, start_date=start_date, end_date=end_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def macro_trend(days: int = 14) -> dict:
        """
        Rolling macro averages vs targets for the last N days.
        Flags days with untracked entries and protein shortfalls.
        days: lookback window (default 14, max 90).
        """
        db = registry.private_db(current_user())
        return tool_macro_trend(db, days=days)

    @mcp.tool(annotations={"readOnlyHint": True})
    def export() -> dict:
        """
        Full JSON export of all mealbook data.
        Use before migrations or as backup.
        """
        db = registry.private_db(current_user())
        return tool_export(db)

    # -----------------------------------------------------------------------
    # Lookup / barcode tools
    # API cap counters are tracked in auth_db (global across users).
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def lookup_barcode(code: str) -> dict:
        """
        Look up a food by barcode (UPC-A, EAN-13, or GTIN-14 digits).
        Read the barcode digits from the photo; pass them here as a string.
        Returns candidates ranked: personal foods first, then USDA local DB, then OFF.
        Each candidate includes per-serving and per-100g macros (calories, protein,
        carbs, fat, fiber, sugar, sodium). already_saved=true means it's in your guide.
        Does NOT save anything. Call save_food_from_lookup(confirm=True) after showing
        the candidate to the user. If nothing found, read the label from a photo and
        use add_food() instead.
        """
        db = registry.private_db(current_user())
        return tool_lookup_barcode(db, code,
                                   usda_db_path=cfg["usda_db_path"],
                                   usda_api_key=cfg["usda_api_key"],
                                   auth_db=auth_db)

    @mcp.tool(annotations={"readOnlyHint": True})
    def search_foods_external(
        query: str,
        brand: str | None = None,
        limit: int = 10,
    ) -> dict:
        """
        Search the USDA local database by food name and optional brand.
        Use when you don't have a barcode. Does NOT search personal foods
        (use search_foods() for that). Does NOT save — call save_food_from_lookup()
        with confirm=True after user confirms. limit: max 25.
        """
        db = registry.private_db(current_user())
        return tool_search_foods_external(db, query,
                                          usda_db_path=cfg["usda_db_path"],
                                          usda_api_key=cfg["usda_api_key"],
                                          brand=brand, limit=limit,
                                          auth_db=auth_db)

    @mcp.tool()
    def save_food_from_lookup(
        candidate: dict,
        confirm: bool = False,
        handle: str | None = None,
        food_group: str | None = None,
    ) -> dict:
        """
        Save a candidate from lookup_barcode() or search_foods_external() to your
        personal food guide. confirm=True is REQUIRED — never call without showing
        the full candidate (name, brand, macros, sodium) to the user first.
        Idempotent on barcode: same barcode twice updates rather than duplicates.
        food_group: Protein | Carbs | Veggies | Extras.
        """
        db = registry.private_db(current_user())
        return tool_save_food_from_lookup(db, candidate, confirm=confirm,
                                          handle=handle, food_group=food_group)

    @mcp.tool(annotations={"readOnlyHint": True})
    def usda_status() -> dict:
        """
        Status of the local USDA Branded Foods database.
        Shows release name, row count, last check/import, OFF cache size.
        Call before lookup_barcode() if you want to verify the DB is ready.
        """
        db = registry.private_db(current_user())
        return tool_usda_status(db, cfg["usda_db_path"])

    # -----------------------------------------------------------------------
    # Inventory tools
    # -----------------------------------------------------------------------

    @mcp.tool()
    def add_inventory_item(
        food_or_name: str,
        grams: float | None = None,
        status: str = "sealed",
        use_by: str | None = None,
        acquired_date: str | None = None,
        notes: str | None = None,
        handle: str | None = None,
        recipe_ref: str | None = None,
    ) -> dict:
        """
        Add an item to inventory.
        food_or_name: food handle/name from your food guide, or a free-text name.
        grams: grams on hand (required for sealed/opened; omit for to_make).
        status: sealed (default) | opened | to_make.
        use_by: YYYY-MM-DD label date.
        acquired_date: YYYY-MM-DD (default today in your timezone).
        Convert package sizes to grams before calling (e.g. 20 oz = 567 g).
        Fresh produce: status=opened with opened_days set on the food.
        Frozen/packaged goods: status=sealed with the label use_by date.
        Shelf-life values are guidance, not food-safety guarantees.
        """
        db = registry.private_db(current_user())
        return tool_add_inventory_item(db, food_or_name, grams=grams, status=status,
                                       use_by=use_by, acquired_date=acquired_date,
                                       notes=notes, handle=handle, recipe_ref=recipe_ref)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_inventory(
        status: str | None = None,
        food: str | None = None,
        expiring_within_days: int | None = None,
        include_done: bool = False,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List inventory items.
        status: filter by to_make|sealed|opened|done|discarded.
        expiring_within_days: show items expiring within N days.
        Default: active items only (excludes done/discarded/archived).
        Call use_first() when asked what to eat or what is about to expire.
        """
        db = registry.private_db(current_user())
        return tool_list_inventory(db, status=status, food=food,
                                   expiring_within_days=expiring_within_days,
                                   include_done=include_done,
                                   include_archived=include_archived, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_inventory_item(ref: str) -> dict:
        """Get full detail for an inventory item including movement history."""
        db = registry.private_db(current_user())
        return tool_get_inventory_item(db, ref)

    @mcp.tool()
    def update_inventory_item(
        ref: str,
        name: str | None = None,
        grams_on_hand: float | None = None,
        use_by: str | None = None,
        notes: str | None = None,
        recipe_ref: str | None = None,
        archived: bool | None = None,
    ) -> dict:
        """
        Update editable fields of an inventory item.
        For status changes use open_item(), mark_done(), or discard_item().
        ref: handle, name, or UUID. Prefer handles.
        """
        db = registry.private_db(current_user())
        return tool_update_inventory_item(db, ref, name=name,
                                          grams_on_hand=grams_on_hand, use_by=use_by,
                                          notes=notes, recipe_ref=recipe_ref,
                                          archived=archived)

    @mcp.tool()
    def delete_inventory_item(ref: str) -> dict:
        """
        Soft delete (archive) an inventory item.
        Restore with update_inventory_item(ref, archived=False).
        """
        db = registry.private_db(current_user())
        return tool_delete_inventory_item(db, ref)

    @mcp.tool(annotations={"readOnlyHint": True})
    def use_first(limit: int = 10, include_planned: bool = False,
                  include_done: bool = False) -> dict:
        """
        Return items to use first, sorted by urgency.
        Order: overdue → soonest use_by → no use_by (opened before sealed, oldest first).
        Each row: name, handle, grams_on_hand, status, use_by, days_left, flag.
        flag: overdue | today | soon (≤7 days) | ok | no_date.
        Call this when asked what to eat, what is about to expire, or what needs to be used up.
        Shelf-life values are guidance, not food-safety guarantees.
        """
        db = registry.private_db(current_user())
        return tool_use_first(db, limit=limit, include_planned=include_planned,
                              include_done=include_done)

    @mcp.tool()
    def open_item(ref: str, opened_date: str | None = None) -> dict:
        """
        Mark an item as opened. Sets opened_date (default today in your timezone).
        Recalculates use_by = min(label_use_by, opened_date + food.opened_days).
        Valid from: sealed, to_make.
        Shelf-life values are guidance, not food-safety guarantees.
        """
        db = registry.private_db(current_user())
        return tool_open_item(db, ref, opened_date=opened_date)

    @mcp.tool()
    def discard_item(ref: str, reason: str) -> dict:
        """
        Mark an item as discarded with a reason.
        Writes a movement for waste tracking in inventory_summary.
        Ask the user before discarding. Valid from: sealed, opened.
        """
        db = registry.private_db(current_user())
        return tool_discard_item(db, ref, reason)

    @mcp.tool()
    def mark_done(ref: str) -> dict:
        """
        Mark an item as done (fully used). Sets grams_on_hand to 0.
        Use when a small remainder is negligible and not worth tracking.
        Valid from: sealed, opened.
        """
        db = registry.private_db(current_user())
        return tool_mark_done(db, ref)

    @mcp.tool()
    def adjust_inventory(
        ref: str,
        delta_g: float | None = None,
        set_g: float | None = None,
        reason: str = "correction",
    ) -> dict:
        """
        Manual adjustment. Provide either delta_g (signed) or set_g (absolute).
        reason: correction | restock | adjust. Writes a movement row.
        """
        db = registry.private_db(current_user())
        return tool_adjust_inventory(db, ref, delta_g=delta_g, set_g=set_g,
                                     reason=reason)

    @mcp.tool()
    def make_batch(
        name: str,
        total_grams: float,
        total_calories: float,
        total_protein_g: float,
        carbs_g: float | None = None,
        fat_g: float | None = None,
        sodium_mg: float | None = None,
        made_on: str | None = None,
        recipe_ref: str | None = None,
        food_group: str | None = None,
    ) -> dict:
        """
        Create a batch-cooked food and stock it in one transaction.
        Computes per-100g macros from totals. Use when meal-prepping.
        total_grams: total weight of the cooked batch.
        made_on: YYYY-MM-DD (default today). recipe_ref: cookbook recipe handle.
        Shelf-life values are guidance, not food-safety guarantees.
        """
        db = registry.private_db(current_user())
        return tool_make_batch(db, name=name, total_grams=total_grams,
                               total_calories=total_calories,
                               total_protein_g=total_protein_g,
                               carbs_g=carbs_g, fat_g=fat_g, sodium_mg=sodium_mg,
                               made_on=made_on, recipe_ref=recipe_ref,
                               food_group=food_group)

    @mcp.tool()
    def complete_to_make(
        ref: str,
        grams_made: float,
        made_on: str | None = None,
        total_calories: float | None = None,
        total_protein_g: float | None = None,
        carbs_g: float | None = None,
        fat_g: float | None = None,
    ) -> dict:
        """
        Complete a to_make item — stock it with actual grams.
        If the item has a food_id, macros are taken from that food.
        If no food_id: provide total_calories + total_protein_g to create a food.
        made_on: YYYY-MM-DD (default today).
        """
        db = registry.private_db(current_user())
        return tool_complete_to_make(db, ref, grams_made=grams_made, made_on=made_on,
                                     total_calories=total_calories,
                                     total_protein_g=total_protein_g,
                                     carbs_g=carbs_g, fat_g=fat_g)

    @mcp.tool(annotations={"readOnlyHint": True})
    def inventory_summary() -> dict:
        """
        Summary: counts by status, grams on hand, overdue/expiring items,
        waste (discarded grams) over last 30 days.
        """
        db = registry.private_db(current_user())
        return tool_inventory_summary(db)

    @mcp.tool()
    def set_timezone(timezone: str) -> dict:
        """
        Set your local timezone (IANA name, e.g. 'America/New_York').
        Required so inventory dates and 'today' defaults are correct in your local time.
        Run this once after first login. Example: 'America/Chicago', 'Europe/London'.
        """
        db = registry.private_db(current_user())
        return tool_set_timezone(db, timezone)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_settings() -> dict:
        """Get your user settings including timezone."""
        db = registry.private_db(current_user())
        return tool_get_settings(db)

    # -----------------------------------------------------------------------
    # Shared food catalog tools
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def find_food(
        query: str,
        barcode: str | None = None,
        limit: int = 10,
    ) -> dict:
        """
        Search for a food by name or barcode. Returns a ranked candidate list.

        Call this FIRST before logging any meal. Never log a meal without
        showing candidates to the user and getting confirmation.

        Lookup order: personal foods → shared branded → shared generic.
        Barcode search is highest confidence. Text search uses FTS5 + alias
        expansion (e.g. "eggs" finds the USDA egg entry).

        Returns kind, brand, name, serving, macros per 100g and per serving,
        evidence source, label_verified, and submitter.
        Never saves anything.
        """
        db = registry.private_db(current_user())
        return tool_find_food(db, shared_db, query=query, barcode=barcode, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_shared_food(ref: str) -> dict:
        """
        Get full details and revision history for a shared food entry.

        ref: shared_foods.id (UUID from find_food())

        Returns current revision, all revisions, evidence, and submitter info.
        Use this to verify label evidence before logging or submitting a revision.
        """
        return tool_get_shared_food(shared_db, ref=ref)

    @mcp.tool()
    def submit_branded_food(
        name: str,
        brand: str | None = None,
        package_size: str | None = None,
        barcode: str | None = None,
        serving_g: float | None = None,
        serving_ml: float | None = None,
        serving_label: str | None = None,
        calories_per_serving: float = 0.0,
        protein_g_per_serving: float = 0.0,
        carbs_g_per_serving: float | None = None,
        fat_g_per_serving: float | None = None,
        fiber_g_per_serving: float | None = None,
        sugar_g_per_serving: float | None = None,
        sodium_mg_per_serving: float | None = None,
        calories_per_100g: float | None = None,
        protein_g_per_100g: float | None = None,
        carbs_g_per_100g: float | None = None,
        fat_g_per_100g: float | None = None,
        source: str = "label",
        source_ref: str | None = None,
        label_text: str | None = None,
        new: bool = False,
    ) -> dict:
        """
        Submit a branded food to the shared catalog, or add a new revision.

        Call find_food() first. Only submit if no match exists or the label
        differs from the current entry. Submitting shows your GitHub username.

        NEVER submit homemade foods, estimated entries, or personal overrides.
        NEVER invent macro values — only submit what a label or database states.

        source: label (from photo/physical label) | manual (typed from recall)
        label_text: transcription of label text for future verification.
        new: set True to force a new entry when possible-duplicate warning shown.
        """
        from mcp_common.auth import display_name as _dn
        user_id = current_user()
        login = auth_provider.display_name(user_id)
        db = registry.private_db(user_id)
        # Check share_branded_foods setting
        with db.conn() as c:
            row = c.execute(
                "SELECT value FROM user_settings WHERE key='share_branded_foods'"
            ).fetchone()
            share = row[0].lower() not in ("false", "0", "no") if row else True
        if not share:
            # Save as personal food instead
            from .tools import tool_add_food
            return tool_add_food(
                db,
                name=name,
                brand=brand,
                amount_g=serving_g,
                amount_ml=serving_ml,
                serving_label=serving_label,
                calories=calories_per_serving,
                protein_g=protein_g_per_serving,
                carbs_g=carbs_g_per_serving,
                fat_g=fat_g_per_serving,
                sodium_mg=sodium_mg_per_serving,
                barcode=barcode,
                source=source,
                notes="share_branded_foods=off — saved as personal food only",
            )
        return tool_submit_branded_food(
            shared_db,
            submitted_by=user_id,
            submitter_login=login,
            name=name,
            brand=brand,
            package_size=package_size,
            barcode=barcode,
            serving_g=serving_g,
            serving_ml=serving_ml,
            serving_label=serving_label,
            calories_per_serving=calories_per_serving,
            protein_g_per_serving=protein_g_per_serving,
            carbs_g_per_serving=carbs_g_per_serving,
            fat_g_per_serving=fat_g_per_serving,
            fiber_g_per_serving=fiber_g_per_serving,
            sugar_g_per_serving=sugar_g_per_serving,
            sodium_mg_per_serving=sodium_mg_per_serving,
            calories_per_100g=calories_per_100g,
            protein_g_per_100g=protein_g_per_100g,
            carbs_g_per_100g=carbs_g_per_100g,
            fat_g_per_100g=fat_g_per_100g,
            source=source,
            source_ref=source_ref,
            label_text=label_text,
            new=new,
        )

    @mcp.tool()
    def use_shared_food_as_personal(ref: str, handle: str | None = None) -> dict:
        """
        Copy a shared food entry into your personal food guide as an editable variant.

        Use when you want to adjust macros for your preparation, or reference
        a shared food quickly without the shared catalog UUID.

        Your personal copy is private — changes do not affect the shared entry.
        ref: shared_foods.id from find_food() or get_shared_food()
        """
        db = registry.private_db(current_user())
        return tool_use_shared_food_as_personal(db, shared_db, ref=ref, handle=handle)

    # -----------------------------------------------------------------------
    # Assemble app
    # -----------------------------------------------------------------------

    # Start multi-DB backup scheduler for per-user databases.
    # auth.db is backed up by build_app's internal single-db scheduler.
    def _get_user_backup_paths() -> list[tuple[str, str]]:
        import os as _os
        paths = []
        for p in registry.scan_user_db_paths():
            user_id = _os.path.basename(_os.path.dirname(p))
            paths.append((p, f"mealbook-user-{user_id}"))
        return paths

    start_backup_scheduler_multi(
        get_db_paths=_get_user_backup_paths,
        backup_dir=cfg["backup_dir"],
        service_name="mealbook",
        discord_webhook=cfg["discord_webhook"],
    )

    return build_app(
        mcp=mcp,
        auth_provider=auth_provider,
        public_base_url=cfg["public_base_url"],
        service_name="mealbook",
        db_path=auth_db_path,
        backup_dir=cfg["backup_dir"],
        discord_webhook=cfg["discord_webhook"],
    )


app = create_app()
