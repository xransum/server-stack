"""
server.py — Starlette app factory for MCP services.

Provides build_app() which assembles:
  - OAuth 2.0 endpoints (DCR, authorize, token, GitHub callback)
  - /.well-known discovery documents
  - /health endpoint
  - MCP Streamable HTTP mount at /mcp
  - TransportSecuritySettings (required or every request returns 421)
  - Lifespan wiring (MCP session manager + backup scheduler)

Usage:
    from mcp_common.server import build_app, build_token_verifier

    app = build_app(
        mcp=mcp_server,
        auth_provider=auth,
        public_base_url="https://spotbook.xransum.com",
        service_name="spotbook",
        db_path="/data/spotbook.db",
        backup_dir="/data/backups",
        discord_webhook=webhook_url,
        extra_routes=[],   # optional additional Starlette routes
    )
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MCP SDK token verifier adapter
# ---------------------------------------------------------------------------

def build_token_verifier(auth_provider: Any, resource_url: str) -> Any:
    """
    Build an MCP SDK TokenVerifier that delegates to McpAuthProvider.

    Returns an instance compatible with the mcp SDK's TokenVerifier protocol.
    Import lazily to avoid requiring mcp SDK at import time (tests may not have it).

    Multi-user: populates current_user() ContextVar from token.user_id so that
    tool handlers can call current_user() without accepting a Context parameter.
    """
    from mcp.server.auth.provider import AccessToken, TokenVerifier
    from .context import set_current_user

    class _Verifier(TokenVerifier):
        def __init__(self, provider: Any, resource: str) -> None:
            self._provider = provider
            self._resource = resource

        async def verify_token(self, token: str) -> AccessToken | None:
            info = self._provider.verify_access_token(token)
            if info is None:
                set_current_user(None)
                return None
            user_id = info.get("user_id")
            # Propagate into the per-request ContextVar so current_user() works.
            set_current_user(int(user_id) if user_id is not None else None)
            return AccessToken(
                token=token,
                client_id=info["client_id"],
                scopes=(info.get("scope") or "").split() if info.get("scope") else [],
                resource=self._resource,
                # Store numeric user_id as subject (string) per RFC 7662.
                subject=str(user_id) if user_id is not None else None,
            )

    return _Verifier(auth_provider, resource_url)


# ---------------------------------------------------------------------------
# OAuth + discovery routes
# ---------------------------------------------------------------------------

def build_oauth_routes(auth_provider: Any, public_base_url: str) -> list[Route]:
    """Return Starlette Route objects for all OAuth and discovery endpoints."""
    base = public_base_url.rstrip("/")
    mcp_url = f"{base}/mcp"

    async def oauth_protected_resource(request: Request) -> Response:
        return JSONResponse({
            "resource": mcp_url,
            "authorization_servers": [base + "/"],
            "bearer_methods_supported": ["header"],
        })

    async def oauth_authorization_server(request: Request) -> Response:
        return JSONResponse({
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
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
            result = auth_provider.register_client(body)
            return JSONResponse(result, status_code=201)
        except ValueError as e:
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": str(e)},
                status_code=400,
            )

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
            github_url = auth_provider.begin_authorize(
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                state=state,
            )
        except ValueError as e:
            return HTMLResponse(
                f"<h1>Authorization Error</h1><p>{e}</p>", status_code=400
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

        client_ip = request.client.host if request.client else "unknown"

        try:
            redirect_url = auth_provider.handle_github_callback(
                code=code, state=state, client_ip=client_ip,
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
                f"<h1>Authorization Failed</h1><p>{e}</p>", status_code=400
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
                result = auth_provider.exchange_authorization_code(
                    client_id=client_id,
                    code=code,
                    redirect_uri=redirect_uri,
                    code_verifier=code_verifier,
                )
                return JSONResponse(result)
            except ValueError:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

        elif grant_type == "refresh_token":
            client_id = body.get("client_id", "")
            refresh_token = body.get("refresh_token", "")

            if not all([client_id, refresh_token]):
                return JSONResponse({"error": "invalid_request"}, status_code=400)

            try:
                result = auth_provider.exchange_refresh_token(
                    client_id=client_id, refresh_token=refresh_token,
                )
                return JSONResponse(result)
            except ValueError:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    return [
        Route("/.well-known/oauth-protected-resource", oauth_protected_resource),
        Route("/.well-known/oauth-authorization-server", oauth_authorization_server),
        Route("/register", register, methods=["POST"]),
        Route("/authorize", authorize, methods=["GET"]),
        Route("/github/callback", github_callback, methods=["GET"]),
        Route("/token", token, methods=["POST"]),
    ]


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def build_app(
    mcp: Any,
    auth_provider: Any,
    public_base_url: str,
    service_name: str,
    db_path: str,
    backup_dir: str,
    discord_webhook: str = "",
    extra_routes: list[Route] | None = None,
) -> Starlette:
    """
    Build the full Starlette ASGI application for an MCP service.

    mcp: MCPServer instance (already has tools registered).
    auth_provider: McpAuthProvider instance.
    public_base_url: full public URL e.g. 'https://spotbook.xransum.com'.
    service_name: used in log messages and backup filenames.
    db_path: path to the SQLite database file.
    backup_dir: path to the backup directory.
    discord_webhook: optional Discord webhook URL for operational alerts.
    extra_routes: optional additional Starlette routes (before MCP mount).
    """
    from mcp.server.transport_security import TransportSecuritySettings
    from .backup import start_backup_scheduler
    from .health import health_route

    base = public_base_url.rstrip("/")
    public_hostname = base.removeprefix("https://").removeprefix("http://")

    security = TransportSecuritySettings(
        allowed_hosts=[public_hostname, f"{public_hostname}:*"],
    )
    mcp_app = mcp.streamable_http_app(transport_security=security)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            start_backup_scheduler(
                db_path=db_path,
                backup_dir=backup_dir,
                service_name=service_name,
                discord_webhook=discord_webhook,
            )
            log.info("%s started — %s/mcp", service_name, base)
            yield
        log.info("%s shutdown.", service_name)

    oauth_routes = build_oauth_routes(auth_provider, base)
    all_routes = oauth_routes + [health_route] + (extra_routes or []) + [
        Mount("/", app=mcp_app),
    ]

    return Starlette(routes=all_routes, lifespan=lifespan)
