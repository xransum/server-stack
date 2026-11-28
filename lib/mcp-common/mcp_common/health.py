"""
health.py — /health endpoint for MCP services.

Returns {"status": "ok"} with HTTP 200. No auth required.
Used by NPM health checks and manual verification after deploy.

Usage:
    from mcp_common.health import health_route
    # health_route is a Starlette Route — add to your routes list
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


async def _health_handler(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


health_route = Route("/health", _health_handler, methods=["GET"])
