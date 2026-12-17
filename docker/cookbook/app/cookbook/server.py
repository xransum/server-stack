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
from mcp_common.context import current_user
from mcp_common.db import DbRegistry
from mcp_common.server import build_app, build_token_verifier
from mcp_common.backup import start_backup_scheduler_multi

from .db import Db, SharedDb, AuthDb
from .tools import (
    tool_ingest_from_url,
    tool_add_recipe,
    tool_get_recipe,
    tool_update_recipe,
    tool_delete_recipe,
    tool_restore_recipe,
    tool_list_recipe_revisions,
    tool_restore_recipe_revision,
    tool_list_recipes,
    tool_search_recipes,
    tool_set_favorite,
    tool_log_cook,
    tool_list_cook_log,
    tool_list_supported_sites,
)

log = logging.getLogger(__name__)


def _parse_allowed_users(multi_str: str, single_id_str: str) -> dict[int, str | None]:
    """
    Parse COOKBOOK_GITHUB_ALLOWED_USERS (multi-user) or fall back to
    COOKBOOK_GITHUB_ALLOWED_USER_ID (legacy single-user).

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
            "COOKBOOK_GITHUB_ALLOWED_USERS or COOKBOOK_GITHUB_ALLOWED_USER_ID is required"
        )


def _build_config() -> dict:
    return {
        "public_base_url":      require_env("COOKBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "data_root":            optional_env("COOKBOOK_DATA_ROOT", "/data"),
        "backup_dir":           optional_env("COOKBOOK_BACKUP_DIR", "/data/backups"),
        "github_client_id":     require_env("COOKBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret": require_env("COOKBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_users": _parse_allowed_users(
            optional_env("COOKBOOK_GITHUB_ALLOWED_USERS", ""),
            optional_env("COOKBOOK_GITHUB_ALLOWED_USER_ID", ""),
        ),
        "discord_webhook":      optional_env("COOKBOOK_DISCORD_WEBHOOK", ""),
        "recipes_repo":         optional_env("COOKBOOK_RECIPES_REPO", ""),
        "github_token":         optional_env("COOKBOOK_GITHUB_TOKEN", ""),
    }


def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()
    os.environ.setdefault("MCP_SERVICE_NAME", "cookbook")

    if cfg["recipes_repo"]:
        os.environ["COOKBOOK_RECIPES_REPO"] = cfg["recipes_repo"]
    if cfg["github_token"]:
        os.environ["COOKBOOK_GITHUB_TOKEN"] = cfg["github_token"]

    data_root = cfg["data_root"]
    auth_db_path = f"{data_root}/auth.db"
    shared_db_path = f"{data_root}/shared/cookbook.db"

    # Ensure directories exist
    os.makedirs(f"{data_root}/shared", exist_ok=True)

    # Shared recipe DB (SHARED_OPEN)
    shared_db = SharedDb(shared_db_path)

    # Per-user private overlay DB registry
    registry = DbRegistry(
        data_root=data_root,
        service_name="cookbook",
        db_class=Db,
    )

    # Shared auth DB
    auth_db = AuthDb(auth_db_path)
    auth_db.migrate_add_user_id_columns()

    auth_provider = McpAuthProvider(
        db=auth_db,
        service_name="cookbook",
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_users=cfg["allowed_github_users"],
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
        return tool_ingest_from_url(
            shared_db, url=url, tags=tags,
            user_id=current_user(), auth_provider=auth_provider,
        )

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
    ) -> dict:
        """
        Manually add a recipe. Use ingest_from_url() instead when you have a URL.
        ingredients: list of raw strings, e.g. ["1 cup flour", "2 eggs"].
        directions: list of step strings.
        tags: list of tag strings, e.g. ["chicken", "quick", "dinner"].
        """
        return tool_add_recipe(
            shared_db,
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
            user_id=current_user(),
            auth_provider=auth_provider,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_recipe(ref: str) -> dict:
        """
        Get a full recipe by handle, title substring, or UUID.
        Prefer handles (e.g. 'chicken-tikka-masala').
        """
        uid = current_user()
        private = registry.private_db(uid)
        return tool_get_recipe(shared_db, ref=ref, private_db=private, user_id=uid)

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
        archived: bool | None = None,
        updated_at: str | None = None,
    ) -> dict:
        """
        Update any fields of a saved recipe. Only provided fields are changed.
        ref: handle, title substring, or UUID.
        ingredients/directions replace the full list when provided.
        updated_at: pass the last-seen updated_at for optimistic concurrency (conflict detection).
        """
        return tool_update_recipe(
            shared_db,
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
            archived=archived,
            user_id=current_user(),
            auth_provider=auth_provider,
            updated_at=updated_at,
        )

    @mcp.tool()
    def delete_recipe(ref: str) -> dict:
        """
        Archive a recipe (soft delete). Archived recipes are hidden from default lists.
        Use restore_recipe() to un-archive. ref: handle, title substring, or UUID.
        """
        return tool_delete_recipe(
            shared_db, ref=ref,
            user_id=current_user(), auth_provider=auth_provider,
        )

    @mcp.tool()
    def restore_recipe(ref: str) -> dict:
        """
        Restore an archived recipe. ref: handle, title substring, or UUID.
        """
        return tool_restore_recipe(
            shared_db, ref=ref,
            user_id=current_user(), auth_provider=auth_provider,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_recipe_revisions(ref: str) -> dict:
        """
        List all edit history for a recipe in chronological order.
        ref: handle, title substring, or UUID.
        Returns: revision id, changed_by, display_name, changed_at, action.
        """
        return tool_list_recipe_revisions(shared_db, ref=ref, auth_provider=auth_provider)

    @mcp.tool()
    def restore_recipe_revision(ref: str, revision_id: str) -> dict:
        """
        Restore a recipe to a specific historical revision.
        ref: handle, title substring, or UUID.
        revision_id: from list_recipe_revisions().
        """
        return tool_restore_recipe_revision(
            shared_db, ref=ref, revision_id=revision_id,
            user_id=current_user(), auth_provider=auth_provider,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_recipes(
        favorite_only: bool = False,
        tags: list[str] | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """
        List saved recipes. Filter by favorite or tags.
        Returns id, handle, title, tags, is_favorite, source, times — not full ingredients.
        Call get_recipe() for the full recipe.
        """
        uid = current_user()
        private = registry.private_db(uid)
        return tool_list_recipes(
            shared_db,
            private_db=private,
            user_id=uid,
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
        uid = current_user()
        private = registry.private_db(uid)
        return tool_search_recipes(shared_db, query=query, private_db=private, user_id=uid, limit=limit)

    @mcp.tool()
    def set_favorite(ref: str, favorite: bool) -> dict:
        """Toggle favorite status on a recipe (private per user)."""
        uid = current_user()
        private = registry.private_db(uid)
        return tool_set_favorite(shared_db, private, ref=ref, favorite=favorite, user_id=uid)

    @mcp.tool()
    def log_cook(
        ref: str,
        cooked_at: str | None = None,
        rating: int | None = None,
        notes: str | None = None,
    ) -> dict:
        """
        Record a cook session for a recipe (private per user).
        cooked_at: YYYY-MM-DD (defaults to today).
        rating: 1-5.
        notes: how it went, what you changed, etc.
        """
        uid = current_user()
        private = registry.private_db(uid)
        return tool_log_cook(
            shared_db, private,
            ref=ref, cooked_at=cooked_at, rating=rating, notes=notes,
            user_id=uid,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_cook_log(
        ref: str | None = None,
        limit: int = 30,
    ) -> dict:
        """
        List your personal cook history. Optionally filter to one recipe by ref.
        Returns entries newest first.
        """
        uid = current_user()
        private = registry.private_db(uid)
        return tool_list_cook_log(private, ref=ref, limit=limit, shared_db=shared_db)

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
    # Backup scheduler
    # -----------------------------------------------------------------------

    def _get_cookbook_backup_paths() -> list[tuple[str, str]]:
        paths = []
        # shared recipes DB
        paths.append((shared_db_path, "cookbook-shared"))
        # per-user overlay DBs
        for p in registry.scan_user_db_paths():
            user_id_str = os.path.basename(os.path.dirname(p))
            paths.append((p, f"cookbook-user-{user_id_str}"))
        return paths

    start_backup_scheduler_multi(
        get_db_paths=_get_cookbook_backup_paths,
        backup_dir=cfg["backup_dir"],
        service_name="cookbook",
        discord_webhook=cfg["discord_webhook"],
    )

    return build_app(
        mcp=mcp,
        auth_provider=auth_provider,
        public_base_url=cfg["public_base_url"],
        service_name="cookbook",
        db_path=auth_db_path,
        backup_dir=cfg["backup_dir"],
        discord_webhook=cfg["discord_webhook"],
    )


app = create_app()
