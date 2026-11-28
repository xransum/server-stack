"""
config.py — Environment variable helpers for MCP services.

Usage:
    from mcp_common.config import require_env, optional_env
"""

from __future__ import annotations

import os


def require_env(name: str) -> str:
    """Return env var value or raise RuntimeError if not set or empty."""
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"Required environment variable {name!r} is not set.")
    return val


def optional_env(name: str, default: str = "") -> str:
    """Return env var value or default if not set."""
    return os.environ.get(name, default)


def optional_int_env(name: str, default: int) -> int:
    """Return env var as int or default if not set or not parseable."""
    val = os.environ.get(name)
    if val is None:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def optional_float_env(name: str, default: float) -> float:
    """Return env var as float or default if not set or not parseable."""
    val = os.environ.get(name)
    if val is None:
        return default
    try:
        return float(val)
    except ValueError:
        return default
