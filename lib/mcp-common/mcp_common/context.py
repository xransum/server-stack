"""
context.py — Per-request user context for multi-user MCP services.

Provides current_user() which returns the authenticated GitHub user ID for
the current MCP tool call.

The user_id is propagated from the token verifier (via build_token_verifier in
server.py) into an async ContextVar, so it is automatically scoped to the
current asyncio Task and therefore to the current request.

Usage in tool handlers:
    from mcp_common.context import current_user

    @mcp.tool()
    def my_tool(...) -> dict:
        user_id = current_user()   # raises if not authenticated
        db = registry.private_db(user_id)
        ...

Design note:
    We use contextvars.ContextVar so the value is task-local. Each incoming
    HTTP request runs in its own asyncio Task in Starlette's async machinery,
    so there is no cross-request contamination.

    Tool functions decorated with @mcp.tool() can optionally accept a
    Context parameter (the MCP SDK injects it). We do NOT require that here —
    current_user() reads from the ContextVar which was set by build_token_verifier
    before the tool function runs.
"""

from __future__ import annotations

import contextvars
import logging

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Per-request ContextVar carrying the authenticated GitHub numeric user ID.
# Set to None when no authentication context is active.
# ---------------------------------------------------------------------------

_current_user_id: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_current_user_id", default=None
)


def set_current_user(user_id: int | None) -> None:
    """Set the authenticated user for the current async context. Called by the token verifier."""
    _current_user_id.set(user_id)


def current_user() -> int:
    """
    Return the numeric GitHub ID of the authenticated user for this request.

    Raises RuntimeError if called outside of an authenticated MCP tool call.
    This is intentional: a tool that cannot identify its user must fail closed,
    never fall back to a default user.
    """
    uid = _current_user_id.get()
    if uid is None:
        raise RuntimeError(
            "No authenticated user in the current request context. "
            "Ensure the tool is called through the authenticated MCP endpoint."
        )
    return uid


def get_current_user_or_none() -> int | None:
    """Return the current user ID or None. Use only for optional/unauthenticated paths."""
    return _current_user_id.get()
