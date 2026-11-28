"""
server.py — MCP server entry point for spotbook.

Wires together:
  - MCPServer (mcp SDK) with custom auth routes
  - Starlette app for HTTP (Streamable HTTP transport at /mcp)
  - SQLite DB
  - Google Places client
  - SpotbookAuthProvider (GitHub OAuth + MCP token lifecycle)
  - Backup scheduler
  - All MCP tools

Transport notes:
  - TransportSecuritySettings: required or every request returns 421
  - proxy-headers: uvicorn must run with --proxy-headers when behind NPM
  - /mcp is the Streamable HTTP endpoint (not /sse — that is the legacy transport)

Run:
  uvicorn spotbook.server:app --host 0.0.0.0 --port 8086 --proxy-headers
    --forwarded-allow-ips='*'
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from mcp.server import MCPServer
from mcp.server.auth.provider import (
    AccessToken,
    OAuthAuthorizationServerProvider,
    TokenVerifier,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from .auth import SpotbookAuthProvider
from .backup import start_backup_scheduler
from .db import Db
from .google import GooglePlacesClient, GoogleRoutesClient
from .tools import (
    tool_add_area,
    tool_check_hours,
    tool_delete_spot,
    tool_discover,
    tool_get_spot,
    tool_list_areas,
    tool_list_spots,
    tool_list_visits,
    tool_log_visit,
    tool_preview_spot,
    tool_refresh_spot,
    tool_save_spot,
    tool_travel_time,
    tool_update_area,
    tool_update_spot,
    tool_usage_status,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config from environment
# ---------------------------------------------------------------------------

def _require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"Required environment variable {name!r} is not set.")
    return val


def _build_config() -> dict[str, Any]:
    return {
        "public_base_url": _require_env("SPOTBOOK_PUBLIC_BASE_URL").rstrip("/"),
        "db_path": os.environ.get("SPOTBOOK_DB_PATH", "/data/spotbook.db"),
        "backup_dir": os.environ.get("SPOTBOOK_BACKUP_DIR", "/data/backups"),
        "google_api_key": _require_env("GOOGLE_MAPS_API_KEY"),
        "github_client_id": _require_env("SPOTBOOK_GITHUB_CLIENT_ID"),
        "github_client_secret": _require_env("SPOTBOOK_GITHUB_CLIENT_SECRET"),
        "allowed_github_user_id": int(_require_env("SPOTBOOK_GITHUB_ALLOWED_USER_ID")),
        "discord_webhook": os.environ.get("SPOTBOOK_DISCORD_WEBHOOK", ""),
        # Places caps (80% of free tier)
        "places_essentials_cap": int(os.environ.get("SPOTBOOK_ESSENTIALS_MONTHLY_CAP", "8000")),
        "places_pro_cap": int(os.environ.get("SPOTBOOK_PRO_MONTHLY_CAP", "4000")),
        "places_enterprise_cap": int(os.environ.get("SPOTBOOK_ENTERPRISE_MONTHLY_CAP", "800")),
        # Routes caps (80% of free tier)
        "routes_essentials_cap": int(os.environ.get("SPOTBOOK_ROUTES_ESSENTIALS_MONTHLY_CAP", "8000")),
        "routes_pro_cap": int(os.environ.get("SPOTBOOK_ROUTES_PRO_MONTHLY_CAP", "4000")),
        "routes_enterprise_cap": int(os.environ.get("SPOTBOOK_ROUTES_ENTERPRISE_MONTHLY_CAP", "800")),
        # Daily burst: fraction of monthly cap allowed per day
        "daily_cap_fraction": float(os.environ.get("SPOTBOOK_DAILY_CAP_FRACTION", "0.1")),
    }


# ---------------------------------------------------------------------------
# MCP SDK adapter — wrap SpotbookAuthProvider into the SDK interfaces
# ---------------------------------------------------------------------------

class SpotbookTokenVerifier(TokenVerifier):
    """Verify bearer tokens against SpotbookAuthProvider."""

    def __init__(self, provider: SpotbookAuthProvider, resource_url: str) -> None:
        self._provider = provider
        self._resource_url = resource_url

    async def verify_token(self, token: str) -> AccessToken | None:
        info = self._provider.verify_access_token(token)
        if info is None:
            return None
        return AccessToken(
            token=token,
            client_id=info["client_id"],
            scopes=(info.get("scope") or "").split() if info.get("scope") else [],
            resource=self._resource_url,
        )


# ---------------------------------------------------------------------------
# Custom Starlette routes for OAuth endpoints
# ---------------------------------------------------------------------------

def build_oauth_routes(auth: SpotbookAuthProvider, public_base_url: str) -> list[Route]:
    """Return Starlette Route objects for all OAuth and discovery endpoints."""

    mcp_url = f"{public_base_url}/mcp"
    issuer_url = public_base_url

    async def oauth_protected_resource(request: Request) -> Response:
        return JSONResponse({
            "resource": mcp_url,
            "authorization_servers": [issuer_url + "/"],
            "bearer_methods_supported": ["header"],
        })

    async def oauth_authorization_server(request: Request) -> Response:
        return JSONResponse({
            "issuer": issuer_url,
            "authorization_endpoint": f"{issuer_url}/authorize",
            "token_endpoint": f"{issuer_url}/token",
            "registration_endpoint": f"{issuer_url}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        })

    async def register(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_request"}, status_code=400)

        try:
            result = auth.register_client(body)
            return JSONResponse(result, status_code=201)
        except ValueError as e:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": str(e)}, status_code=400)

    async def authorize(request: Request) -> Response:
        p = request.query_params
        client_id = p.get("client_id", "")
        redirect_uri = p.get("redirect_uri", "")
        code_challenge = p.get("code_challenge", "")
        code_challenge_method = p.get("code_challenge_method", "S256")
        scope = p.get("scope")
        state = p.get("state")

        if not client_id or not redirect_uri or not code_challenge:
            return HTMLResponse(
                "<h1>Bad Request</h1><p>Missing required OAuth parameters.</p>",
                status_code=400,
            )

        try:
            github_url = auth.begin_authorize(
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                state=state,
            )
        except ValueError as e:
            return HTMLResponse(
                f"<h1>Authorization Error</h1><p>{e}</p>",
                status_code=400,
            )

        return RedirectResponse(github_url, status_code=302)

    async def github_callback(request: Request) -> Response:
        p = request.query_params
        code = p.get("code", "")
        state = p.get("state", "")

        if not code or not state:
            return HTMLResponse(
                "<h1>Bad Request</h1><p>Missing code or state from GitHub.</p>",
                status_code=400,
            )

        # Get client IP (behind proxy, trust X-Forwarded-For via uvicorn --proxy-headers)
        client_ip = request.client.host if request.client else "unknown"

        try:
            redirect_url = auth.handle_github_callback(
                code=code,
                state=state,
                client_ip=client_ip,
            )
        except PermissionError as e:
            status = 429 if "Too many" in str(e) else 403
            return HTMLResponse(
                f"<h1>{'Too Many Requests' if status == 429 else 'Forbidden'}</h1>"
                f"<p>{e}</p>",
                status_code=status,
            )
        except ValueError as e:
            return HTMLResponse(
                f"<h1>Authorization Failed</h1><p>{e}</p>",
                status_code=400,
            )

        return RedirectResponse(redirect_url, status_code=302)

    async def token(request: Request) -> Response:
        try:
            body = await request.form()
        except Exception:
            return JSONResponse({"error": "invalid_request"}, status_code=400)

        grant_type = body.get("grant_type", "")

        if grant_type == "authorization_code":
            client_id = body.get("client_id", "")
            code = body.get("code", "")
            redirect_uri = body.get("redirect_uri", "")
            code_verifier = body.get("code_verifier", "")

            if not all([client_id, code, redirect_uri, code_verifier]):
                return JSONResponse({"error": "invalid_request"}, status_code=400)

            try:
                result = auth.exchange_authorization_code(
                    client_id=client_id,
                    code=code,
                    redirect_uri=redirect_uri,
                    code_verifier=code_verifier,
                )
                return JSONResponse(result)
            except ValueError as e:
                error = str(e)
                return JSONResponse(
                    {"error": error if error == "invalid_grant" else "invalid_grant"},
                    status_code=400,
                )

        elif grant_type == "refresh_token":
            client_id = body.get("client_id", "")
            refresh_token = body.get("refresh_token", "")

            if not all([client_id, refresh_token]):
                return JSONResponse({"error": "invalid_request"}, status_code=400)

            try:
                result = auth.exchange_refresh_token(
                    client_id=client_id,
                    refresh_token=refresh_token,
                )
                return JSONResponse(result)
            except ValueError as e:
                error = str(e)
                return JSONResponse(
                    {"error": error if error == "invalid_grant" else "invalid_grant"},
                    status_code=400,
                )

        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return [
        Route("/.well-known/oauth-protected-resource", oauth_protected_resource),
        Route("/.well-known/oauth-authorization-server", oauth_authorization_server),
        Route("/register", register, methods=["POST"]),
        Route("/authorize", authorize, methods=["GET"]),
        Route("/github/callback", github_callback, methods=["GET"]),
        Route("/token", token, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
    ]


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app() -> Starlette:
    """Build the full Starlette ASGI application."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = _build_config()

    db = Db(cfg["db_path"])
    google = GooglePlacesClient(
        api_key=cfg["google_api_key"],
        db=db,
        discord_webhook=cfg["discord_webhook"],
        essentials_cap=cfg["places_essentials_cap"],
        pro_cap=cfg["places_pro_cap"],
        enterprise_cap=cfg["places_enterprise_cap"],
        daily_cap_fraction=cfg["daily_cap_fraction"],
    )
    google_routes = GoogleRoutesClient(
        api_key=cfg["google_api_key"],
        db=db,
        discord_webhook=cfg["discord_webhook"],
        essentials_cap=cfg["routes_essentials_cap"],
        pro_cap=cfg["routes_pro_cap"],
        enterprise_cap=cfg["routes_enterprise_cap"],
        daily_cap_fraction=cfg["daily_cap_fraction"],
    )
    auth_provider = SpotbookAuthProvider(
        db=db,
        public_base_url=cfg["public_base_url"],
        github_client_id=cfg["github_client_id"],
        github_client_secret=cfg["github_client_secret"],
        allowed_github_user_id=cfg["allowed_github_user_id"],
        discord_webhook=cfg["discord_webhook"],
    )

    mcp_url = f"{cfg['public_base_url']}/mcp"
    token_verifier = SpotbookTokenVerifier(auth_provider, mcp_url)

    mcp = MCPServer(
        "spotbook",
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
    def list_areas() -> dict:
        """
        List all configured geographic areas (e.g. Manassas VA, Redmond WA).
        Each area has a name, timezone, center coordinates, and search radius.
        """
        return tool_list_areas(db)

    @mcp.tool()
    def add_area(
        name: str,
        timezone: str,
        center_lat: float,
        center_lng: float,
        radius_km: float,
    ) -> dict:
        """
        Add a new geographic area for organizing spots.
        timezone: IANA timezone string (e.g. 'America/New_York').
        center_lat/center_lng: center of the area for biasing searches.
        radius_km: search radius in kilometers.
        """
        return tool_add_area(db, name, timezone, center_lat, center_lng, radius_km)

    @mcp.tool()
    def update_area(
        area_id: str,
        name: str | None = None,
        timezone: str | None = None,
        center_lat: float | None = None,
        center_lng: float | None = None,
        radius_km: float | None = None,
    ) -> dict:
        """
        Update an existing area's name, timezone, center, or radius.
        Only provide the fields you want to change.
        """
        return tool_update_area(
            db, area_id,
            name=name, timezone=timezone,
            center_lat=center_lat, center_lng=center_lng, radius_km=radius_km,
        )

    @mcp.tool()
    def save_spot(
        area_id: str,
        place_id: str | None = None,
        name: str | None = None,
        address: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
        category: str = "other",
        occasions: list[str] | None = None,
        tags: list[str] | None = None,
        notes: str | None = None,
        handle: str | None = None,
        aliases: list[str] | None = None,
    ) -> dict:
        """
        Save a place to the spotbook. Prefer using place_id from discover() results.
        If place_id is provided, details are fetched from Google (hours, rating, address).
        If place_id is None, name is required (manual spot — no hours data).
        Duplicate place_id returns the existing spot without a Google call;
        use refresh_spot() to update data from Google.
        handle: optional slug override (auto-generated from name if omitted).
        category: restaurant | bar | coffee | activity | outdoors | venue | other
        occasions: list of contexts (e.g. ['date', 'friends', 'solo', 'family', 'group'])
        aliases: optional alternate names or handles for this spot.
        """
        return tool_save_spot(
            db, google, area_id,
            place_id=place_id, name=name, address=address,
            lat=lat, lng=lng, category=category,
            occasions=occasions, tags=tags, notes=notes,
            handle=handle, aliases=aliases,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_spot(ref: str) -> dict:
        """
        Get full detail for a saved spot: hours, rating, visit count, last visit.
        ref: spot handle, name, UUID, or place_id. Prefer handles over UUIDs.
        Example: get_spot('river-house') not get_spot('<long-uuid>').
        If you are unsure of the handle, call list_spots(query='river') first.
        """
        return tool_get_spot(db, google, ref)

    @mcp.tool()
    def update_spot(
        ref: str,
        name: str | None = None,
        handle: str | None = None,
        aliases: list[str] | None = None,
        category: str | None = None,
        notes: str | None = None,
        occasions: list[str] | None = None,
        tags: list[str] | None = None,
        price_level: int | None = None,
        archived: bool | None = None,
    ) -> dict:
        """
        Update a saved spot's editable fields. No Google calls.
        ref: spot handle, name, UUID, or place_id. Prefer handles.
        Renaming the handle keeps the old handle as an alias automatically.
        Use archived=False to restore a soft-deleted spot.
        Only provide the fields you want to change.
        """
        return tool_update_spot(
            db, ref, name=name, handle=handle, aliases=aliases,
            category=category, notes=notes, occasions=occasions,
            tags=tags, price_level=price_level, archived=archived,
        )

    @mcp.tool()
    def refresh_spot(ref: str) -> dict:
        """
        Re-fetch a spot's data from Google: hours, rating, price, address.
        The editable display name is never overwritten — only google_name is updated.
        ref: spot handle, name, UUID, or place_id. Prefer handles.
        Counts against Places Enterprise cap. Use sparingly.
        """
        return tool_refresh_spot(db, google, ref)

    @mcp.tool()
    def delete_spot(ref: str, hard: bool = False) -> dict:
        """
        Delete a spot. Soft delete (default) hides it from list_spots.
        Hard delete (hard=True) permanently removes the spot and all its visits.
        Restore a soft-deleted spot with update_spot(ref, archived=False).
        ref: spot handle, name, UUID, or place_id. Prefer handles.
        """
        return tool_delete_spot(db, ref, hard=hard)

    @mcp.tool(annotations={"readOnlyHint": True})
    def preview_spot(place_id: str, near: str | None = None) -> dict:
        """
        Preview a place from Google without saving it.
        Use after discover() to check hours, open status, and distance before
        committing to save_spot(). place_id: from discover() results.
        near: optional spot handle, name, or 'lat,lng' — computes distance.
        Counts against Places Enterprise cap (same as save_spot).
        """
        return tool_preview_spot(db, google, place_id, near=near)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_spots(
        area_id: str | None = None,
        occasions: list[str] | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        near: str | None = None,
        max_distance_km: float | None = None,
        open_at: str | None = None,
        min_rating: float | None = None,
        max_price_level: int | None = None,
        query: str | None = None,
        ids: list[str] | None = None,
        include_archived: bool = False,
        limit: int = 25,
    ) -> dict:
        """
        List saved spots with optional filters. Returns short summaries.
        Use get_spot(handle) for full detail on a specific spot.
        query: text search over name, handle, aliases, notes, tags.
        If unsure of a handle or id, use query= to search by name fragment.
        near: spot handle, name, UUID, or 'lat,lng' — sorts by distance.
        open_at: ISO-8601 datetime — naive times interpreted in spot's timezone.
        include_archived: show soft-deleted spots (default False).
        limit: max results, default 25, max 100.
        """
        return tool_list_spots(
            db, google,
            area_id=area_id, occasions=occasions, category=category, tags=tags,
            near=near, max_distance_km=max_distance_km, open_at=open_at,
            min_rating=min_rating, max_price_level=max_price_level,
            query=query, ids=ids, include_archived=include_archived, limit=limit,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def check_hours(
        ref: str,
        at: str | None = None,
    ) -> dict:
        """
        Check if a spot is open at a given time. Returns open/closed/unknown.
        Never guesses — returns unknown if no hours data is available.
        ref: spot handle, name, UUID, or place_id. Prefer handles.
        at: ISO-8601 datetime string (default: now).
            Naive datetimes (no timezone offset) are interpreted in the spot's
            own timezone, not UTC.
        """
        return tool_check_hours(db, google, ref, at=at)

    @mcp.tool()
    def log_visit(
        ref: str,
        rating: int | None = None,
        notes: str | None = None,
        occasion: str | None = None,
        with_whom: str | None = None,
        visit_id: str | None = None,
    ) -> dict:
        """
        Record a visit to a saved spot.
        ref: spot handle, name, UUID, or place_id. Prefer handles.
        rating: 1 (poor) to 5 (excellent).
        occasion: context for the visit (e.g. 'date', 'friends', 'solo').
        with_whom: free text, e.g. 'Sarah' or 'work team'.
        visit_id: optional client-supplied UUID for idempotency on retry.
        """
        return tool_log_visit(db, ref, rating=rating, notes=notes,
                              occasion=occasion, with_whom=with_whom,
                              visit_id=visit_id)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_visits(
        ref: str | None = None,
        area_id: str | None = None,
        limit: int = 25,
    ) -> dict:
        """
        List visit history, newest first.
        ref: optional spot handle, name, UUID, or place_id to filter to one spot.
        area_id: optional area to filter visits to spots in that area.
        limit: max visits to return (default 25, max 100).
        """
        return tool_list_visits(db, ref=ref, area_id=area_id, limit=limit)

    @mcp.tool(annotations={"readOnlyHint": True})
    def discover(
        area_id: str,
        query: str,
        occasion: str | None = None,
        max_results: int = 10,
    ) -> dict:
        """
        Search Google for places matching the query in the given area.
        Returns candidates with name, address, lat, lng, rating, price, and an
        already_saved flag. Does not save anything — use save_spot() to add.
        Use preview_spot(place_id) to check hours before saving.
        Claude can estimate distance from a saved spot using the lat/lng fields.
        occasion: optional context hint (does not filter results).
        """
        return tool_discover(db, google, area_id, query, occasion=occasion,
                             max_results=max_results)

    @mcp.tool(annotations={"readOnlyHint": True})
    def travel_time(
        origin: str,
        destinations: list[str],
        mode: str = "DRIVE",
        depart_at: str | None = None,
    ) -> dict:
        """
        Get travel time from one origin to up to 5 destinations.
        origin / destinations: spot handle, name, UUID, place_id, or 'lat,lng'.
        Prefer handles: 'my-house' instead of a UUID.
        mode: DRIVE | WALK | BICYCLE | TRANSIT
        depart_at: accepted but ignored — spotbook uses static routing only
                   (no traffic). Durations are distance / speed limit and are
                   identical regardless of time of day. For rush-hour routes
                   (I-66, I-95), real drive time will be longer than reported.
        Results are cached 24 hours. Billing: Routes Essentials, 1 element per destination.
        Call usage_status() first if planning multiple calls.
        """
        return tool_travel_time(
            db=db,
            google_routes=google_routes,
            origin=origin,
            destinations=destinations,
            mode=mode,
            depart_at=depart_at,
        )

    @mcp.tool(annotations={"readOnlyHint": True})
    def usage_status() -> dict:
        """
        Return current Google API usage by SKU — monthly count, cap, percentage,
        daily count, daily cap, and reset date. Call this proactively before
        multi-destination travel_time calls, or when asked how much quota remains.
        """
        return tool_usage_status(db=db, google_places=google, google_routes=google_routes)

    # -----------------------------------------------------------------------
    # Build MCP streamable HTTP app with transport security
    # -----------------------------------------------------------------------

    public_hostname = cfg["public_base_url"].removeprefix("https://").removeprefix("http://")
    security = TransportSecuritySettings(
        allowed_hosts=[public_hostname, f"{public_hostname}:*"],
    )

    mcp_app = mcp.streamable_http_app(transport_security=security)

    # -----------------------------------------------------------------------
    # Lifespan — start session manager + backup scheduler
    # -----------------------------------------------------------------------

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            start_backup_scheduler(
                db_path=cfg["db_path"],
                backup_dir=cfg["backup_dir"],
                discord_webhook=cfg["discord_webhook"],
            )
            log.info("spotbook started — %s", mcp_url)
            yield
        log.info("spotbook shutdown.")

    # -----------------------------------------------------------------------
    # Assemble routes: OAuth + health first, then MCP mount (catches all)
    # -----------------------------------------------------------------------

    oauth_routes = build_oauth_routes(auth_provider, cfg["public_base_url"])

    app = Starlette(
        routes=oauth_routes + [Mount("/", app=mcp_app)],
        lifespan=lifespan,
    )

    return app


# Module-level app object for uvicorn
app = create_app()
