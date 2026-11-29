"""
server.py — MCP server entry point for cookbook.

Run:
  uvicorn cookbook.server:app --host 0.0.0.0 --port 8089 --proxy-headers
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
    tool_ingest_from_url,
    tool_add_recipe,
    tool_get_recipe,
    tool_update_recipe,
    tool_delete_recipe,
    tool_list_recipes,
    tool_search_recipes,
    tool_set_favorite,
    tool_log_cook,
    tool_list_cook_log,
    tool_list_supported_sites,
)

log = logging.getLogger(__name__)


def _build_config() -> dict:
    return {
        "public_base_url":        require_env("COOKBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "db_path":                optional_env("COOKBOOK_DB_PATH", "/data/cookbook.db"),
        "backup_dir":             optional_env("COOKBOOK_BACKUP_DIR", "/data/backups"),
        "github_client_id":       require_env("COOKBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret":   require_env("COOKBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_user_id": int(require_env("COOKBOOK_GITHUB_ALLOWED_USER_ID")),
        "discord_webhook":        optional_env("COOKBOOK_DISCORD_WEBHOOK", ""),
        "recipes_repo":           optional_env("COOKBOOK_RECIPES_REPO", ""),
        "github_token":           optional_env("COOKBOOK_GITHUB_TOKEN", ""),
    }


def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()
    os.environ.setdefault("MCP_SERVICE_NAME", "cookbook")

    # Expose git-sync config to git_sync module via env
    if cfg["recipes_repo"]:
        os.environ["COOKBOOK_RECIPES_REPO"] = cfg["recipes_repo"]
    if cfg["github_token"]:
        os.environ["COOKBOOK_GITHUB_TOKEN"] = cfg["github_token"]

    db = Db(cfg["db_path"])
    auth_provider = McpAuthProvider(
        db=db,
        service_name="cookbook",
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_user_id=cfg["allowed_github_user_id"],
        discord_webhook=cfg["discord_webhook"],
    )

    mcp_url = f"{cfg['public_base_url']}/mcp"
    token_verifier = build_token_verifier(auth_provider, mcp_url)

    mcp = MCPServer(
        "cookbook",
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

    @mcp.tool()
    def ingest_from_url(
        url: str,
        tags: list[str] | None = None,
    ) -> dict:
        """
        Fetch a recipe from a URL, extract structured data, save to DB, and
        sync to xransum/recipes. Supports 500+ recipe sites automatically.
        tags: optional extra tags to add beyond what the site provides.
        Use this whenever the user pastes a recipe URL.
        """
        return tool_ingest_from_url(db, url=url, tags=tags)

    @mcp.tool()
    def add_recipe(
        title: str,
        ingredients: list[str],
        directions: list[str],
        source_url: str | None = None,
        source: str | None = None,
        description: str | None = None,
        servings: str | None = None,
        prep_time_min: int | None = None,
        cook_time_min: int | None = None,
        tags: list[str] | None = None,
        handle: str | None = None,
        favorite: bool = False,
    ) -> dict:
        """
        Manually add a recipe. Use ingest_from_url() instead when you have a URL.
        ingredients: list of raw strings, e.g. ["1 cup flour", "2 eggs"].
        directions: list of step strings.
        tags: list of tag strings, e.g. ["chicken", "quick", "dinner"].
        """
        return tool_add_recipe(
            db,
            title=title,
            ingredients=ingredients,
            directions=directions,
            source_url=source_url,
            source=source,
            description=description,
            servings=servings,
            prep_time_min=prep_time_min,
            cook_time_min=cook_time_min,
            tags=tags,
            handle=handle,
            favorite=favorite,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_recipe(ref: str) -> dict:
        """
        Get a full recipe by handle, title substring, or UUID.
        Prefer handles (e.g. 'chicken-tikka-masala').
        """
        return tool_get_recipe(db, ref=ref)

    @mcp.tool()
    def update_recipe(
        ref: str,
        title: str | None = None,
        description: str | None = None,
        source_url: str | None = None,
        source: str | None = None,
        servings: str | None = None,
        prep_time_min: int | None = None,
        cook_time_min: int | None = None,
        ingredients: list[str] | None = None,
        directions: list[str] | None = None,
        tags: list[str] | None = None,
        favorite: bool | None = None,
        archived: bool | None = None,
    ) -> dict:
        """
        Update any fields of a saved recipe. Only provided fields are changed.
        ref: handle, title substring, or UUID.
        ingredients/directions replace the full list when provided.
        """
        return tool_update_recipe(
            db,
            ref=ref,
            title=title,
            description=description,
            source_url=source_url,
            source=source,
            servings=servings,
            prep_time_min=prep_time_min,
            cook_time_min=cook_time_min,
            ingredients=ingredients,
            directions=directions,
            tags=tags,
            favorite=favorite,
            archived=archived,
        )

    @mcp.tool()
    def delete_recipe(ref: str, hard: bool = False) -> dict:
        """
        Delete a recipe. Soft delete (default) archives it; hard=True removes permanently.
        ref: handle, title substring, or UUID.
        """
        return tool_delete_recipe(db, ref=ref, hard=hard)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_recipes(
        favorite_only: bool = False,
        tags: list[str] | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List saved recipes. Filter by favorite or tags.
        Returns id, handle, title, tags, favorite, source, times — not full ingredients.
        Call get_recipe() for the full recipe.
        """
        return tool_list_recipes(
            db,
            favorite_only=favorite_only,
            tags=tags,
            include_archived=include_archived,
            limit=limit,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def search_recipes(query: str, limit: int = 20) -> dict:
        """
        Full-text search over recipe titles, ingredients, and tags.
        Returns ranked results. Call get_recipe() for the full recipe.
        query: plain text search terms, e.g. "chicken lemon garlic".
        """
        return tool_search_recipes(db, query=query, limit=limit)

    @mcp.tool()
    def set_favorite(ref: str, favorite: bool) -> dict:
        """Toggle favorite status on a recipe."""
        return tool_set_favorite(db, ref=ref, favorite=favorite)

    @mcp.tool()
    def log_cook(
        ref: str,
        cooked_at: str | None = None,
        rating: int | None = None,
        notes: str | None = None,
    ) -> dict:
        """
        Record a cook session for a recipe.
        cooked_at: YYYY-MM-DD (defaults to today).
        rating: 1-5.
        notes: how it went, what you changed, etc.
        """
        return tool_log_cook(db, ref=ref, cooked_at=cooked_at, rating=rating, notes=notes)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_cook_log(
        ref: str | None = None,
        limit: int = 30,
    ) -> dict:
        """
        List cook history. Optionally filter to one recipe by ref.
        Returns entries newest first.
        """
        return tool_list_cook_log(db, ref=ref, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_supported_sites() -> dict:
        """
        List all recipe sites natively supported by ingest_from_url().
        Returns a sorted list of domain names and a count.
        ingest_from_url() also attempts a generic scrape on unlisted sites,
        but quality is best on sites in this list.
        """
        return tool_list_supported_sites()

    # -----------------------------------------------------------------------
    # Assemble app
    # -----------------------------------------------------------------------

    return build_app(
        mcp=mcp,
        auth_provider=auth_provider,
        public_base_url=cfg["public_base_url"],
        service_name="cookbook",
        db_path=cfg["db_path"],
        backup_dir=cfg["backup_dir"],
        discord_webhook=cfg["discord_webhook"],
    )


app = create_app()
