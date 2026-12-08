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


# ---------------------------------------------------------------------------
# auth.py — multi-user support
# ---------------------------------------------------------------------------

@pytest.fixture
def multi_auth_db(tmp_path):
    return MinimalDb(str(tmp_path / "auth.db"))


@pytest.fixture
def multi_auth_provider(multi_auth_db):
    """McpAuthProvider with two allowed users (new dict-based API)."""
    return McpAuthProvider(
        db=multi_auth_db,
        service_name="testsvc",
        public_base_url="https://testsvc.example.com",
        github_client_id="gh-client-id",
        github_client_secret="gh-secret",
        allowed_github_users={12345: "alice", 99999: "bob"},
        discord_webhook="",
    )


def test_multi_user_allowed(multi_auth_provider):
    """Both users in the allowlist should be recognized as allowed."""
    assert multi_auth_provider._is_allowed(12345)
    assert multi_auth_provider._is_allowed(99999)


def test_multi_user_not_allowed(multi_auth_provider):
    assert not multi_auth_provider._is_allowed(11111)


def test_multi_user_label(multi_auth_provider):
    assert multi_auth_provider._label_for(12345) == "alice"
    assert multi_auth_provider._label_for(99999) == "bob"
    assert multi_auth_provider._label_for(11111) is None


def test_legacy_single_user_still_works(multi_auth_db):
    """Old allowed_github_user_id= kwarg must keep working (spotbook compatibility)."""
    provider = McpAuthProvider(
        db=multi_auth_db,
        service_name="testsvc",
        public_base_url="https://testsvc.example.com",
        github_client_id="gh-client-id",
        github_client_secret="gh-secret",
        allowed_github_user_id=12345,
        discord_webhook="",
    )
    assert provider._is_allowed(12345)
    assert not provider._is_allowed(99999)


def test_no_allowed_users_raises():
    """Omitting both kwarg variants must raise ValueError."""
    with pytest.raises(ValueError):
        McpAuthProvider(
            db=MinimalDb.__new__(MinimalDb),
            service_name="x",
            public_base_url="https://x.example.com",
            github_client_id="id",
            github_client_secret="secret",
        )


def _insert_token(db, token_hash, token_type, client_id, expires_at, user_id=None):
    """Helper: insert a token row directly for testing."""
    with db.conn() as c:
        c.execute(
            """INSERT INTO tokens
                (token_hash, token_type, client_id, scope, expires_at,
                 refresh_token_hash, access_token_hash, revoked, user_id)
               VALUES (?,?,?,NULL,?,NULL,NULL,0,?)""",
            (token_hash, token_type, client_id, expires_at, user_id),
        )


def test_verify_access_token_returns_user_id(multi_auth_provider, multi_auth_db):
    """verify_access_token must return user_id in the token dict."""
    from mcp_common.auth import _sha256_hex, _expires_iso
    raw = "test_token_abc123"
    h = _sha256_hex(raw)
    exp = _expires_iso(3600)
    _insert_token(multi_auth_db, h, "access", "claude-test", exp, user_id=12345)
    result = multi_auth_provider.verify_access_token(raw)
    assert result is not None
    assert result["user_id"] == 12345


def test_verify_access_token_rejects_removed_user(multi_auth_db):
    """Token for a user no longer in the allowlist must be rejected."""
    from mcp_common.auth import _sha256_hex, _expires_iso, McpAuthProvider
    raw = "token_for_removed_user"
    h = _sha256_hex(raw)
    exp = _expires_iso(3600)
    _insert_token(multi_auth_db, h, "access", "claude-test", exp, user_id=55555)
    # Provider does NOT include 55555
    provider = McpAuthProvider(
        db=multi_auth_db,
        service_name="testsvc",
        public_base_url="https://testsvc.example.com",
        github_client_id="id",
        github_client_secret="secret",
        allowed_github_users={12345: None},
    )
    assert provider.verify_access_token(raw) is None


def test_backfill_user_id(tmp_path):
    """backfill_user_id() must update NULL user_id rows and return count."""
    db = MinimalDb(str(tmp_path / "backfill.db"))
    from mcp_common.auth import _sha256_hex, _expires_iso
    # Insert two tokens with no user_id
    for i, raw in enumerate(["tok1", "tok2"]):
        h = _sha256_hex(raw)
        _insert_token(db, h, "access", "client", _expires_iso(3600), user_id=None)
    # Insert one with existing user_id — should not be touched
    h3 = _sha256_hex("tok3")
    _insert_token(db, h3, "access", "client", _expires_iso(3600), user_id=99999)

    count = db.backfill_user_id(29680216)
    assert count == 2  # 2 tokens updated (no auth_codes in this test)

    with db.conn() as c:
        rows = c.execute("SELECT user_id FROM tokens").fetchall()
    ids = [r[0] for r in rows]
    assert 29680216 in ids
    assert 99999 in ids
    # Should not have overwritten 99999
    assert ids.count(99999) == 1


def test_user_login_cache(tmp_path):
    """Display name cache: upsert and retrieve login from users table."""
    db = MinimalDb(str(tmp_path / "users.db"))
    provider = McpAuthProvider(
        db=db,
        service_name="testsvc",
        public_base_url="https://x.example.com",
        github_client_id="id",
        github_client_secret="secret",
        allowed_github_users={12345: None},
    )
    # Before cache: should fall back to "user-12345"
    assert provider.display_name(12345) == "user-12345"

    # After caching login:
    provider._upsert_user_cache(12345, "alice")
    assert provider.display_name(12345) == "alice"


def test_user_label_overrides_cache(tmp_path):
    """Configured label takes priority over cached login."""
    db = MinimalDb(str(tmp_path / "users2.db"))
    provider = McpAuthProvider(
        db=db,
        service_name="testsvc",
        public_base_url="https://x.example.com",
        github_client_id="id",
        github_client_secret="secret",
        allowed_github_users={12345: "my-label"},
    )
    provider._upsert_user_cache(12345, "some-login")
    # label wins
    assert provider.display_name(12345) == "my-label"


def test_migrate_add_user_id_columns(tmp_path):
    """migrate_add_user_id_columns() is idempotent and adds expected columns."""
    db = MinimalDb(str(tmp_path / "migrate.db"))
    # Run twice — must be idempotent
    db.migrate_add_user_id_columns()
    db.migrate_add_user_id_columns()
    with db.conn() as c:
        token_cols = {r[1] for r in c.execute("PRAGMA table_info(tokens)").fetchall()}
        code_cols = {r[1] for r in c.execute("PRAGMA table_info(auth_codes)").fetchall()}
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    assert "user_id" in token_cols
    assert "user_id" in code_cols
    assert "users" in tables


# ---------------------------------------------------------------------------
# db.py — DbRegistry
# ---------------------------------------------------------------------------

from mcp_common.db import DbRegistry


def test_registry_private_db_creates_path(tmp_path):
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
    )
    db = registry.private_db(user_id=12345)
    assert db is not None
    expected = tmp_path / "users" / "12345" / "testsvc.db"
    assert expected.exists()


def test_registry_private_db_cached(tmp_path):
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
    )
    db1 = registry.private_db(12345)
    db2 = registry.private_db(12345)
    assert db1 is db2


def test_registry_two_users_independent(tmp_path):
    """Two users must get separate DB instances and separate files."""
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
    )
    db_a = registry.private_db(11111)
    db_b = registry.private_db(22222)
    assert db_a is not db_b
    assert db_a._path != db_b._path

    # Write a row to user A's DB
    with db_a.conn() as c:
        c.execute("INSERT INTO things (id, name, handle, aliases_json) VALUES ('a1','Foo','foo','[]')")

    # User B should not see it
    with db_b.conn() as c:
        row = c.execute("SELECT * FROM things WHERE id='a1'").fetchone()
    assert row is None


def test_registry_no_shared_db_raises(tmp_path):
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
    )
    with pytest.raises(RuntimeError, match="no shared database class"):
        registry.shared_db()


def test_registry_shared_db_created(tmp_path):
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
        shared_db_class=MinimalDb,
    )
    db = registry.shared_db()
    assert db is not None
    expected = tmp_path / "shared" / "testsvc.db"
    assert expected.exists()


def test_registry_scan_user_db_paths(tmp_path):
    registry = DbRegistry(
        data_root=str(tmp_path),
        service_name="testsvc",
        db_class=MinimalDb,
    )
    # Create two users
    registry.private_db(11111)
    registry.private_db(22222)
    paths = registry.scan_user_db_paths()
    assert len(paths) == 2
    assert all("testsvc.db" in p for p in paths)


# ---------------------------------------------------------------------------
# context.py — current_user()
# ---------------------------------------------------------------------------

from mcp_common.context import current_user, set_current_user, get_current_user_or_none


def test_current_user_raises_when_not_set():
    set_current_user(None)
    with pytest.raises(RuntimeError, match="No authenticated user"):
        current_user()


def test_current_user_returns_set_value():
    set_current_user(12345)
    assert current_user() == 12345
    set_current_user(None)  # cleanup


def test_get_current_user_or_none_returns_none():
    set_current_user(None)
    assert get_current_user_or_none() is None

