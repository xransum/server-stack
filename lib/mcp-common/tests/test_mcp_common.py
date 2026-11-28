"""
Tests for mcp_common — no network calls, no MCP SDK required.
"""

import json
import os
import sqlite3
import tempfile
import uuid
from unittest.mock import patch

import pytest

from mcp_common.config import require_env, optional_env, optional_int_env, optional_float_env
from mcp_common.db import (
    BaseDb,
    slugify,
    generate_handle,
    resolve_entity,
    EntityNotFoundError,
    EntityAmbiguousError,
    CapExceededError,
    pacific_month,
    utc_date_str,
)
from mcp_common.discord import notify as discord_notify
from mcp_common.backup import run_backup, _prune_backups
from mcp_common.auth import McpAuthProvider, _pkce_verify, _sha256_hex


# ---------------------------------------------------------------------------
# Minimal concrete Db subclass for testing
# ---------------------------------------------------------------------------

class MinimalDb(BaseDb):
    SCHEMA_VERSION = 1
    SCHEMA_SQL = """
        CREATE TABLE IF NOT EXISTS things (
            id           TEXT PRIMARY KEY,
            name         TEXT NOT NULL,
            handle       TEXT UNIQUE,
            aliases_json TEXT NOT NULL DEFAULT '[]',
            archived     INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_things_handle ON things(handle);
    """

    def _seed(self, c: sqlite3.Connection) -> None:
        pass

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        pass


@pytest.fixture
def tmp_db(tmp_path):
    return MinimalDb(str(tmp_path / "test.db"))


# ---------------------------------------------------------------------------
# config.py
# ---------------------------------------------------------------------------

def test_require_env_present():
    with patch.dict(os.environ, {"TEST_VAR": "hello"}):
        assert require_env("TEST_VAR") == "hello"


def test_require_env_missing():
    os.environ.pop("MISSING_VAR_XYZ", None)
    with pytest.raises(RuntimeError, match="MISSING_VAR_XYZ"):
        require_env("MISSING_VAR_XYZ")


def test_optional_env_default():
    os.environ.pop("OPT_VAR_XYZ", None)
    assert optional_env("OPT_VAR_XYZ", "fallback") == "fallback"


def test_optional_int_env():
    with patch.dict(os.environ, {"INT_VAR": "42"}):
        assert optional_int_env("INT_VAR", 0) == 42


def test_optional_int_env_default():
    os.environ.pop("INT_VAR_XYZ", None)
    assert optional_int_env("INT_VAR_XYZ", 99) == 99


def test_optional_float_env():
    with patch.dict(os.environ, {"FLOAT_VAR": "3.14"}):
        assert abs(optional_float_env("FLOAT_VAR", 0.0) - 3.14) < 0.001


# ---------------------------------------------------------------------------
# discord.py
# ---------------------------------------------------------------------------

def test_discord_notify_no_url():
    # Should not raise, just no-op
    discord_notify(None, "test message")
    discord_notify("", "test message")


def test_discord_notify_error_swallowed():
    # Bad URL should log warning, not raise
    discord_notify("http://localhost:0/bad", "test", service_name="test")


# ---------------------------------------------------------------------------
# db.py — slugify
# ---------------------------------------------------------------------------

def test_slugify_basic():
    assert slugify("River House") == "river-house"


def test_slugify_special_chars():
    assert slugify("Cristal's Crib!") == "cristal-s-crib"


def test_slugify_numbers():
    assert slugify("Spot 42") == "spot-42"


def test_slugify_truncates():
    assert len(slugify("a" * 50)) == 40


def test_slugify_empty_fallback():
    assert slugify("!!!") == "item"


def test_slugify_collapse_hyphens():
    assert slugify("a---b") == "a-b"


# ---------------------------------------------------------------------------
# db.py — generate_handle
# ---------------------------------------------------------------------------

def test_generate_handle_no_collision():
    assert generate_handle("River House", set()) == "river-house"


def test_generate_handle_collision():
    assert generate_handle("River House", {"river-house"}) == "river-house-2"


def test_generate_handle_multiple_collisions():
    existing = {"river-house", "river-house-2", "river-house-3"}
    assert generate_handle("River House", existing) == "river-house-4"


# ---------------------------------------------------------------------------
# db.py — BaseDb and cap enforcement
# ---------------------------------------------------------------------------

def test_basedb_creates_common_tables(tmp_db):
    with tmp_db.conn() as c:
        tables = {
            r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "api_usage" in tables
    assert "tokens" in tables
    assert "oauth_clients" in tables
    assert "result_cache" in tables


def test_basedb_creates_service_tables(tmp_db):
    with tmp_db.conn() as c:
        tables = {
            r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "things" in tables


def test_check_and_increment_usage_ok(tmp_db):
    monthly, daily = tmp_db.check_and_increment_usage(
        sku="test_sku", amount=1, monthly_cap=10, daily_cap=5
    )
    assert monthly == 1
    assert daily == 1


def test_check_and_increment_usage_monthly_cap(tmp_db):
    # Fill up to cap-1
    for _ in range(9):
        tmp_db.check_and_increment_usage("sku2", 1, 10, 100)
    # Next one would hit 10 == cap → still ok (cap is > not >=)
    tmp_db.check_and_increment_usage("sku2", 1, 10, 100)
    # Now at 10, next should exceed
    with pytest.raises(CapExceededError) as exc:
        tmp_db.check_and_increment_usage("sku2", 1, 10, 100)
    assert exc.value.limit_type == "monthly"
    # Count must not have incremented
    month = pacific_month()
    assert tmp_db.get_api_usage(month, "sku2") == 10


def test_check_and_increment_usage_daily_cap(tmp_db):
    for _ in range(3):
        tmp_db.check_and_increment_usage("sku3", 1, 1000, 3)
    with pytest.raises(CapExceededError) as exc:
        tmp_db.check_and_increment_usage("sku3", 1, 1000, 3)
    assert exc.value.limit_type == "daily"


def test_result_cache_set_and_get(tmp_db):
    tmp_db.set_cache("key1", {"data": 42}, ttl_hours=1)
    result = tmp_db.get_cache("key1")
    assert result == {"data": 42}


def test_result_cache_miss(tmp_db):
    assert tmp_db.get_cache("nonexistent") is None


def test_cap_warning_tracking(tmp_db):
    month = pacific_month()
    assert not tmp_db.has_warned_cap(month, "sku_w")
    tmp_db.record_cap_warning(month, "sku_w")
    assert tmp_db.has_warned_cap(month, "sku_w")
    # Idempotent
    tmp_db.record_cap_warning(month, "sku_w")
    assert tmp_db.has_warned_cap(month, "sku_w")


# ---------------------------------------------------------------------------
# db.py — resolve_entity
# ---------------------------------------------------------------------------

def _insert_thing(db, id_, name, handle, aliases=None, archived=0):
    with db.conn() as c:
        c.execute(
            "INSERT INTO things (id, name, handle, aliases_json, archived) "
            "VALUES (?, ?, ?, ?, ?)",
            (id_, name, handle, json.dumps(aliases or []), archived),
        )


def test_resolve_exact_id(tmp_db):
    _insert_thing(tmp_db, "t1", "River House", "river-house")
    with tmp_db.conn() as c:
        r = resolve_entity("t1", c, "things", place_id_col=None)
    assert r["id"] == "t1"


def test_resolve_exact_handle(tmp_db):
    _insert_thing(tmp_db, "t2", "River House", "river-house")
    with tmp_db.conn() as c:
        r = resolve_entity("river-house", c, "things", place_id_col=None)
    assert r["id"] == "t2"


def test_resolve_handle_case_insensitive(tmp_db):
    _insert_thing(tmp_db, "t3", "River House", "river-house")
    with tmp_db.conn() as c:
        r = resolve_entity("RIVER-HOUSE", c, "things", place_id_col=None)
    assert r["id"] == "t3"


def test_resolve_exact_alias(tmp_db):
    _insert_thing(tmp_db, "t4", "River House", "river-house", aliases=["rh", "the river"])
    with tmp_db.conn() as c:
        r = resolve_entity("rh", c, "things", place_id_col=None)
    assert r["id"] == "t4"


def test_resolve_exact_name(tmp_db):
    _insert_thing(tmp_db, "t5", "River House", "river-house")
    with tmp_db.conn() as c:
        r = resolve_entity("river house", c, "things", place_id_col=None)
    assert r["id"] == "t5"


def test_resolve_prefix_unambiguous(tmp_db):
    _insert_thing(tmp_db, "t6", "River House", "river-house")
    with tmp_db.conn() as c:
        r = resolve_entity("river", c, "things", place_id_col=None)
    assert r["id"] == "t6"


def test_resolve_ambiguity(tmp_db):
    _insert_thing(tmp_db, "ta", "River House", "river-house")
    _insert_thing(tmp_db, "tb", "River Cafe", "river-cafe")
    with tmp_db.conn() as c:
        with pytest.raises(EntityAmbiguousError):
            resolve_entity("river", c, "things", place_id_col=None)


def test_resolve_not_found(tmp_db):
    with tmp_db.conn() as c:
        with pytest.raises(EntityNotFoundError):
            resolve_entity("zzz-not-here", c, "things", place_id_col=None)


# ---------------------------------------------------------------------------
# backup.py
# ---------------------------------------------------------------------------

def test_run_backup_creates_file(tmp_path):
    db_path = str(tmp_path / "test.db")
    backup_dir = str(tmp_path / "backups")
    # Create a minimal sqlite db
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.commit()
    conn.close()

    ok = run_backup(db_path, backup_dir, service_name="testsvc")
    assert ok is True
    backups = list((tmp_path / "backups").glob("testsvc-*.db"))
    assert len(backups) == 1


def test_run_backup_bad_path():
    ok = run_backup("/nonexistent/path/db.db", "/tmp/backups_xyz", service_name="test")
    assert ok is False


def test_prune_backups_keeps_14(tmp_path):
    from pathlib import Path
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for i in range(20):
        (backup_dir / f"svc-20260101T{i:06d}Z.db").write_text("x")

    _prune_backups(backup_dir, "svc")
    remaining = list(backup_dir.glob("svc-*.db"))
    assert len(remaining) == 14


# ---------------------------------------------------------------------------
# auth.py — crypto helpers
# ---------------------------------------------------------------------------

def test_pkce_verify_valid():
    import base64, hashlib
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    assert _pkce_verify(verifier, challenge)


def test_pkce_verify_invalid():
    assert not _pkce_verify("wrong_verifier", "some_challenge")


def test_sha256_hex_stable():
    h1 = _sha256_hex("test_token")
    h2 = _sha256_hex("test_token")
    assert h1 == h2
    assert len(h1) == 64


# ---------------------------------------------------------------------------
# auth.py — McpAuthProvider
# ---------------------------------------------------------------------------

@pytest.fixture
def auth_db(tmp_path):
    return MinimalDb(str(tmp_path / "auth.db"))


@pytest.fixture
def auth_provider(auth_db):
    return McpAuthProvider(
        db=auth_db,
        service_name="testsvc",
        public_base_url="https://testsvc.example.com",
        github_client_id="gh-client-id",
        github_client_secret="gh-secret",
        allowed_github_user_id=12345,
        discord_webhook="",
    )


def test_register_client_valid(auth_provider):
    result = auth_provider.register_client({
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "client_name": "test",
    })
    assert result["client_id"].startswith("claude-")
    assert result["grant_types"] == ["authorization_code", "refresh_token"]


def test_register_client_bad_redirect(auth_provider):
    with pytest.raises(ValueError, match="not allowed"):
        auth_provider.register_client({
            "redirect_uris": ["https://evil.com/callback"],
        })


def test_get_client_after_register(auth_provider):
    r = auth_provider.register_client({
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    })
    client = auth_provider.get_client(r["client_id"])
    assert client is not None
    assert client["client_id"] == r["client_id"]


def test_begin_authorize_unknown_client(auth_provider):
    with pytest.raises(ValueError, match="Unknown client_id"):
        auth_provider.begin_authorize(
            client_id="nonexistent",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            code_challenge="abc",
            code_challenge_method="S256",
            scope=None,
            state="s",
        )


def test_begin_authorize_valid(auth_provider):
    r = auth_provider.register_client({
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    })
    url = auth_provider.begin_authorize(
        client_id=r["client_id"],
        redirect_uri="https://claude.ai/api/mcp/auth_callback",
        code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        code_challenge_method="S256",
        scope=None,
        state="mystate",
    )
    assert "github.com/login/oauth/authorize" in url
    assert "state=" in url


def test_verify_access_token_invalid(auth_provider):
    assert auth_provider.verify_access_token("bad_token") is None


def test_exchange_authorization_code_invalid(auth_provider):
    with pytest.raises(ValueError, match="invalid_grant"):
        auth_provider.exchange_authorization_code(
            client_id="c", code="bad", redirect_uri="r", code_verifier="v"
        )


def test_rate_limit(auth_provider):
    """6 failures in a row should trigger rate limit on the 6th."""
    for i in range(5):
        try:
            auth_provider.handle_github_callback("bad", "bad", "1.2.3.4")
        except (ValueError, PermissionError):
            pass
    with pytest.raises(PermissionError, match="Too many"):
        auth_provider.handle_github_callback("bad", "bad", "1.2.3.4")
