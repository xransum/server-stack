"""
auth.py — Thin wrapper around mcp_common.auth for spotbook.

SpotbookAuthProvider wraps McpAuthProvider with service_name="spotbook"
defaulted so existing call sites don't need to be updated.
"""
from mcp_common.auth import (
    McpAuthProvider,
    ALLOWED_REDIRECT_URI,
    _pkce_verify,
    _sha256_hex,
    _generate_token,
    _generate_code,
)
from typing import Any


class SpotbookAuthProvider(McpAuthProvider):
    """McpAuthProvider pre-configured for spotbook (service_name defaults to 'spotbook')."""

    def __init__(
        self,
        db: Any,
        public_base_url: str,
        github_client_id: str,
        github_client_secret: str,
        allowed_github_user_id: int,
        discord_webhook: str = "",
        service_name: str = "spotbook",
    ) -> None:
        super().__init__(
            db=db,
            service_name=service_name,
            public_base_url=public_base_url,
            github_client_id=github_client_id,
            github_client_secret=github_client_secret,
            allowed_github_user_id=allowed_github_user_id,
            discord_webhook=discord_webhook,
        )


__all__ = [
    "SpotbookAuthProvider",
    "McpAuthProvider",
    "ALLOWED_REDIRECT_URI",
    "_pkce_verify",
    "_sha256_hex",
    "_generate_token",
    "_generate_code",
]
