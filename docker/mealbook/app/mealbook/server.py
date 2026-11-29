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
from mcp_common.server import build_app, build_token_verifier

from .db import Db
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
)

log = logging.getLogger(__name__)


def _build_config() -> dict:
    return {
        "public_base_url":        require_env("MEALBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "db_path":                optional_env("MEALBOOK_DB_PATH", "/data/mealbook.db"),
        "backup_dir":             optional_env("MEALBOOK_BACKUP_DIR", "/data/backups"),
        "github_client_id":       require_env("MEALBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret":   require_env("MEALBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_user_id": int(require_env("MEALBOOK_GITHUB_ALLOWED_USER_ID")),
        "discord_webhook":        optional_env("MEALBOOK_DISCORD_WEBHOOK", ""),
        # USDA / lookup config — all optional, degrade cleanly if missing
        "usda_db_path":           optional_env("MEALBOOK_USDA_DB_PATH", "/data/usda-branded.db"),
        "usda_api_key":           optional_env("MEALBOOK_USDA_API_KEY", ""),
        "usda_sync_enabled":      optional_env("MEALBOOK_USDA_SYNC_ENABLED", "true").lower() == "true",
        "off_user_agent":         optional_env("MEALBOOK_OFF_USER_AGENT",
                                               "mealbook-mcp/1.0 (xransum@users.noreply.github.com)"),
    }


def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()
    os.environ.setdefault("MCP_SERVICE_NAME", "mealbook")

    db = Db(cfg["db_path"])

    # Start USDA sync scheduler (background thread, daemon)
    from .usda_importer import start_sync_scheduler
    start_sync_scheduler(
        usda_db_path=cfg["usda_db_path"],
        discord_webhook=cfg["discord_webhook"],
        enabled=cfg["usda_sync_enabled"],
    )

    auth_provider = McpAuthProvider(
        db=db,
        service_name="mealbook",
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_user_id=cfg["allowed_github_user_id"],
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
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_foods(
        query: str | None = None,
        food_group: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List foods in the guide. ALWAYS call search_foods() before asking about
        a food — it may already be in the guide.
        food_group: Protein | Carbs | Veggies | Extras
        """
        return tool_list_foods(db, query=query, food_group=food_group,
                               include_archived=include_archived, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def search_foods(query: str) -> dict:
        """
        Search foods by name, handle, or alias. Call this FIRST before
        asking Kevin about a food or looking it up online.
        """
        return tool_search_foods(db, query)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_food(ref: str) -> dict:
        """Get full detail for a food by handle, name, or UUID. Prefer handles."""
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
    ) -> dict:
        """
        Add a food to the guide. calories and protein_g required.
        carbs_g/fat_g/sodium_mg are optional — add later when you have the label.
        sodium_mg: milligrams of sodium per reference serving.
        barcode: raw barcode digits (normalized to GTIN-14 automatically).
        source: personal | label | usda | off (default: personal).
        notes: label source, preparation state (raw/cooked), assumptions.
        food_group: Protein | Carbs | Veggies | Extras
        """
        return tool_add_food(db, name=name, calories=calories, protein_g=protein_g,
                             food_group=food_group, amount_g=amount_g, amount_ml=amount_ml,
                             carbs_g=carbs_g, fat_g=fat_g, fiber_g=fiber_g, sugar_g=sugar_g,
                             sodium_mg=sodium_mg, barcode=barcode, brand=brand,
                             source=source, serving_label=serving_label,
                             notes=notes, handle=handle, aliases=aliases)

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
        archived: bool | None = None,
    ) -> dict:
        """
        Update a food entry. Use this to add carbs/fat/sodium_mg when you get the label.
        sodium_mg: milligrams of sodium per reference serving.
        barcode: raw barcode digits (normalized to GTIN-14 automatically).
        source: personal | label | usda | off.
        ref: handle, name, or UUID. Prefer handles.
        """
        return tool_update_food(db, ref, name=name, handle=handle, aliases=aliases,
                                food_group=food_group, amount_g=amount_g, amount_ml=amount_ml,
                                calories=calories, protein_g=protein_g, carbs_g=carbs_g,
                                fat_g=fat_g, fiber_g=fiber_g, sugar_g=sugar_g,
                                sodium_mg=sodium_mg, barcode=barcode, brand=brand,
                                source=source, serving_label=serving_label,
                                notes=notes, archived=archived)

    @mcp.tool()
    def delete_food(ref: str, hard: bool = False) -> dict:
        """
        Delete a food. Soft delete (default) archives it.
        Hard delete (hard=True) permanently removes it.
        """
        return tool_delete_food(db, ref, hard=hard)

    @mcp.tool()
    def import_foods(foods: list[dict]) -> dict:
        """
        Bulk import foods from a list. Idempotent — skips existing handles.
        Each item: {name, calories, protein_g, food_group?, amount_g?,
        amount_ml?, carbs_g?, fat_g?, notes?, handle?}
        """
        return tool_import_foods(db, foods)

    @mcp.tool(annotations={"readOnlyHint": True})
    def export_foods() -> dict:
        """Export all foods in the guide as JSON."""
        return tool_export_foods(db)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_templates(include_archived: bool = False) -> dict:
        """List saved meal templates."""
        return tool_list_templates(db, include_archived=include_archived)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_template(ref: str) -> dict:
        """Get a meal template by handle, name, or UUID."""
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
        Macros are estimated from the food guide.
        """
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
        return tool_update_template(db, ref, name=name, description=description,
                                    items=items, notes=notes, archived=archived)

    @mcp.tool()
    def delete_template(ref: str, hard: bool = False) -> dict:
        """Delete a meal template. Soft delete by default."""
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
        Current targets: 1700-1800 cal, 150g protein.
        """
        return tool_set_targets(db, calories_low=calories_low, calories_high=calories_high,
                                protein_g=protein_g, effective_date=effective_date,
                                carbs_g=carbs_g, fat_g=fat_g, notes=notes)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_targets(target_date: str | None = None) -> dict:
        """Get targets effective on a date (default today)."""
        return tool_get_targets(db, target_date=target_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_targets() -> dict:
        """List all target configurations, newest first."""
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
    ) -> dict:
        """
        Log a food item. Each food is a separate entry.
        For tracked items: provide food (handle/name) and amount_g/amount_ml.
          Macros computed from the guide automatically.
        For estimated items: food=None, provide calories/protein_g,
          source='estimated', notes='what you had and how macros were estimated'.
          Example: Musashi hibachi, chicken+shrimp+veggies, ~900 cal best estimate.
        For untracked items: food=None, source='untracked', notes='what you ate'.
          Macros logged as 0, day shows as incomplete rather than missing.
        date: YYYY-MM-DD
        meal_label: breakfast | lunch | dinner | snack | other
        """
        return tool_log_meal(db, date=date, meal_label=meal_label, food=food,
                             amount_g=amount_g, amount_ml=amount_ml,
                             calories=calories, protein_g=protein_g,
                             carbs_g=carbs_g, fat_g=fat_g,
                             source=source, notes=notes)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_meals(
        date: str | None = None,
        limit: int = 30,
    ) -> dict:
        """
        List meal log entries. date: YYYY-MM-DD to filter to one day.
        """
        return tool_list_meals(db, date=date, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_meal(meal_id: str) -> dict:
        """Get a single meal log entry by id."""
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
        return tool_update_meal(db, meal_id, amount_g=amount_g, amount_ml=amount_ml,
                                calories=calories, protein_g=protein_g,
                                notes=notes, source=source)

    @mcp.tool()
    def delete_meal(meal_id: str) -> dict:
        """Permanently delete a meal log entry."""
        return tool_delete_meal(db, meal_id)

    @mcp.tool(annotations={"readOnlyHint": True})
    def daily_summary(summary_date: str | None = None) -> dict:
        """
        Daily macro summary: totals vs targets, per-meal breakdown,
        remaining macros, flags for estimated/untracked entries.
        summary_date: YYYY-MM-DD (default today).
        """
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
        return tool_log_range_summary(db, start_date=start_date, end_date=end_date)

    @mcp.tool(annotations={"readOnlyHint": True})
    def macro_trend(days: int = 14) -> dict:
        """
        Rolling macro averages vs targets for the last N days.
        Flags days with untracked entries and protein shortfalls.
        days: lookback window (default 14, max 90).
        """
        return tool_macro_trend(db, days=days)

    @mcp.tool(annotations={"readOnlyHint": True})
    def export() -> dict:
        """
        Full JSON export of all mealbook data.
        Use before migrations or as backup.
        """
        return tool_export(db)

    # -----------------------------------------------------------------------
    # Lookup / barcode tools
    # -----------------------------------------------------------------------

    @mcp.tool(annotations={"readOnlyHint": True})
    def lookup_barcode(code: str) -> dict:
        """
        Look up a food by barcode (UPC-A, EAN-13, or GTIN-14 digits).
        Read the barcode digits from the photo; pass them here as a string.
        Returns candidates ranked: personal foods first, then USDA local DB, then OFF.
        Each candidate includes per-serving and per-100g macros (calories, protein,
        carbs, fat, fiber, sugar, sodium). already_saved=true means it's in the guide.
        Does NOT save anything. Call save_food_from_lookup(confirm=True) after showing
        the candidate to the user. If nothing found, read the label from a photo and
        use add_food() instead.
        """
        return tool_lookup_barcode(db, code,
                                   usda_db_path=cfg["usda_db_path"],
                                   usda_api_key=cfg["usda_api_key"])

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
        return tool_search_foods_external(db, query,
                                          usda_db_path=cfg["usda_db_path"],
                                          usda_api_key=cfg["usda_api_key"],
                                          brand=brand, limit=limit)

    @mcp.tool()
    def save_food_from_lookup(
        candidate: dict,
        confirm: bool = False,
        handle: str | None = None,
        food_group: str | None = None,
    ) -> dict:
        """
        Save a candidate from lookup_barcode() or search_foods_external() to the
        personal food guide. confirm=True is REQUIRED — never call without showing
        the full candidate (name, brand, macros, sodium) to the user first.
        Idempotent on barcode: same barcode twice updates rather than duplicates.
        food_group: Protein | Carbs | Veggies | Extras.
        """
        return tool_save_food_from_lookup(db, candidate, confirm=confirm,
                                          handle=handle, food_group=food_group)

    @mcp.tool(annotations={"readOnlyHint": True})
    def usda_status() -> dict:
        """
        Status of the local USDA Branded Foods database.
        Shows release name, row count, last check/import, OFF cache size.
        Call before lookup_barcode() if you want to verify the DB is ready.
        """
        return tool_usda_status(db, cfg["usda_db_path"])

    # -----------------------------------------------------------------------
    # Assemble app
    # -----------------------------------------------------------------------

    return build_app(
        mcp=mcp,
        auth_provider=auth_provider,
        public_base_url=cfg["public_base_url"],
        service_name="mealbook",
        db_path=cfg["db_path"],
        backup_dir=cfg["backup_dir"],
        discord_webhook=cfg["discord_webhook"],
    )


app = create_app()
