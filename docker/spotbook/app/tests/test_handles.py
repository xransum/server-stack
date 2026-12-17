"""
test_handles.py — Tests for schema v3 migration, handle generation, spot resolver,
new CRUD tools, list_spots enhancements, and bug fixes.

No network calls — all Google API calls are mocked.
"""

import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from spotbook.db import (
    Db,
    slugify,
    generate_handle,
    resolve_spot,
    SpotNotFoundError,
    SpotAmbiguousError,
)
from spotbook.tools import (
    tool_save_spot,
    tool_get_spot,
    tool_update_spot,
    tool_delete_spot,
    tool_list_spots,
    tool_check_hours,
    tool_log_visit,
    tool_list_visits,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_v2_db(path: str) -> sqlite3.Connection:
    """
    Build a minimal v2 schema database at path with one area and two spots.
    Used to test migration.
    """
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        PRAGMA journal_mode = WAL;
        PRAGMA foreign_keys = ON;

        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version VALUES (2);

        CREATE TABLE areas (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            timezone TEXT NOT NULL,
            center_lat REAL NOT NULL,
            center_lng REAL NOT NULL,
            radius_km REAL NOT NULL
        );

        CREATE TABLE spots (
            id TEXT PRIMARY KEY,
            place_id TEXT UNIQUE,
            area_id TEXT NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            address TEXT,
            lat REAL,
            lng REAL,
            timezone TEXT,
            price_level INTEGER,
            rating REAL,
            user_rating_count INTEGER,
            regular_hours_json TEXT,
            current_hours_json TEXT,
            hours_fetched_at TEXT,
            occasions_json TEXT DEFAULT '[]',
            tags_json TEXT DEFAULT '[]',
            notes TEXT,
            saved_at TEXT NOT NULL
        );

        CREATE TABLE visits (
            id TEXT PRIMARY KEY,
            spot_id TEXT NOT NULL,
            visited_at TEXT NOT NULL,
            rating INTEGER,
            notes TEXT,
            occasion TEXT,
            with_whom TEXT
        );

        CREATE TABLE oauth_clients (
            client_id TEXT PRIMARY KEY,
            client_secret_hash TEXT,
            redirect_uris_json TEXT NOT NULL,
            client_name TEXT,
            registered_at TEXT NOT NULL
        );

        CREATE TABLE auth_codes (
            code TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            redirect_uri TEXT NOT NULL,
            code_challenge TEXT NOT NULL,
            scope TEXT,
            expires_at TEXT NOT NULL,
            used INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE tokens (
            token_hash TEXT PRIMARY KEY,
            token_type TEXT NOT NULL,
            client_id TEXT NOT NULL,
            scope TEXT,
            expires_at TEXT NOT NULL,
            refresh_token_hash TEXT,
            access_token_hash TEXT,
            revoked INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE api_usage (
            month TEXT NOT NULL,
            sku TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (month, sku)
        );

        CREATE TABLE api_usage_daily (
            date TEXT NOT NULL,
            sku TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (date, sku)
        );

        CREATE TABLE travel_time_cache (
            cache_key TEXT PRIMARY KEY,
            result_json TEXT NOT NULL,
            cached_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        CREATE TABLE cap_warnings_sent (
            month TEXT NOT NULL,
            sku TEXT NOT NULL,
            PRIMARY KEY (month, sku)
        );

        CREATE TABLE auth_failures (
            ip TEXT NOT NULL,
            failed_at TEXT NOT NULL,
            endpoint TEXT NOT NULL
        );

        INSERT INTO areas VALUES (
            'area-test', 'Test Area', 'America/New_York',
            38.75, -77.47, 25.0
        );

        INSERT INTO spots VALUES (
            'spot-1', 'place-abc', 'area-test', 'River House',
            'restaurant', '123 River Rd', 38.76, -77.48, 'America/New_York',
            2, 4.5, 100, NULL, NULL, NULL, '[]', '[]', NULL,
            '2026-01-01T00:00:00+00:00'
        );

        INSERT INTO spots VALUES (
            'spot-2', 'place-def', 'area-test', 'River Cafe',
            'coffee', '124 River Rd', 38.77, -77.49, 'America/New_York',
            1, 4.2, 50, NULL, NULL, NULL, '[]', '[]', NULL,
            '2026-01-02T00:00:00+00:00'
        );
    """)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_db(tmp_path):
    return Db(str(tmp_path / "test.db"))


@pytest.fixture
def tmp_db_with_spot(tmp_db):
    """tmp_db with one area (seeded) and one saved spot."""
    with tmp_db.conn() as c:
        c.execute("""
            INSERT INTO spots (
                id, place_id, area_id, name, handle, aliases_json,
                google_name, archived, category, address, lat, lng,
                timezone, price_level, rating, user_rating_count,
                regular_hours_json, current_hours_json, hours_fetched_at,
                occasions_json, tags_json, notes, saved_at
            ) VALUES (
                'spot-a', 'place-aaa', 'area-manassas-va', 'River House',
                'river-house', '["rh"]', 'River House Google',
                0, 'restaurant', '1 River Rd', 38.76, -77.48,
                'America/New_York', 2, 4.5, 100,
                NULL, NULL, NULL, '[]', '[]', NULL,
                '2026-01-01T00:00:00+00:00'
            )
        """)
    return tmp_db


@pytest.fixture
def mock_google(tmp_path):
    g = MagicMock()
    g.place_details_full.return_value = {
        "id": "place-new",
        "displayName": {"text": "New Place"},
        "formattedAddress": "5 New St",
        "location": {"latitude": 38.80, "longitude": -77.50},
        "timeZone": {"id": "America/New_York"},
        "priceLevel": "PRICE_LEVEL_MODERATE",
        "rating": 4.0,
        "userRatingCount": 20,
        "regularOpeningHours": None,
        "currentOpeningHours": None,
    }
    return g


# ---------------------------------------------------------------------------
# Phase 1: slugify and generate_handle
# ---------------------------------------------------------------------------

def test_slugify_basic():
    assert slugify("River House") == "river-house"


def test_slugify_special_chars():
    assert slugify("Cristal's Crib!") == "cristal-s-crib"


def test_slugify_truncates_at_40():
    long = "a" * 50
    assert len(slugify(long)) == 40


def test_slugify_empty_fallback():
    assert slugify("!!!") == "item"  # mcp_common fallback


def test_generate_handle_no_collision():
    assert generate_handle("River House", set()) == "river-house"


def test_generate_handle_collision():
    existing = {"river-house"}
    assert generate_handle("River House", existing) == "river-house-2"


def test_generate_handle_multiple_collisions():
    existing = {"river-house", "river-house-2", "river-house-3"}
    assert generate_handle("River House", existing) == "river-house-4"


# ---------------------------------------------------------------------------
# Phase 1: Migration v2 → v3
# ---------------------------------------------------------------------------

def test_migration_v2_to_v3(tmp_path):
    db_path = str(tmp_path / "v2.db")
    _make_v2_db(db_path)
    # Opening Db triggers migration
    db = Db(db_path)
    with db.conn() as c:
        rows = c.execute("SELECT id, name, handle, google_name, archived FROM spots").fetchall()
    assert len(rows) == 2
    handles = {r["handle"] for r in rows}
    assert "river-house" in handles
    assert "river-cafe" in handles
    for r in rows:
        assert r["handle"] is not None
        assert r["google_name"] == r["name"]
        assert r["archived"] == 0


def test_migration_handle_collisions(tmp_path):
    """Two spots with names that slugify to the same string get distinct handles."""
    db_path = str(tmp_path / "collision.db")
    conn = sqlite3.connect(db_path)
    # Build minimal v2 DB with two spots that collide
    conn.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version VALUES (2);
        CREATE TABLE areas (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            timezone TEXT NOT NULL, center_lat REAL NOT NULL,
            center_lng REAL NOT NULL, radius_km REAL NOT NULL
        );
        CREATE TABLE spots (
            id TEXT PRIMARY KEY, place_id TEXT UNIQUE,
            area_id TEXT NOT NULL, name TEXT NOT NULL, category TEXT NOT NULL,
            address TEXT, lat REAL, lng REAL, timezone TEXT, price_level INTEGER,
            rating REAL, user_rating_count INTEGER,
            regular_hours_json TEXT, current_hours_json TEXT, hours_fetched_at TEXT,
            occasions_json TEXT DEFAULT '[]', tags_json TEXT DEFAULT '[]',
            notes TEXT, saved_at TEXT NOT NULL
        );
        CREATE TABLE visits (id TEXT PRIMARY KEY, spot_id TEXT NOT NULL,
            visited_at TEXT NOT NULL, rating INTEGER, notes TEXT,
            occasion TEXT, with_whom TEXT);
        CREATE TABLE oauth_clients (client_id TEXT PRIMARY KEY,
            client_secret_hash TEXT, redirect_uris_json TEXT NOT NULL,
            client_name TEXT, registered_at TEXT NOT NULL);
        CREATE TABLE auth_codes (code TEXT PRIMARY KEY, client_id TEXT NOT NULL,
            redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL, scope TEXT,
            expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, token_type TEXT NOT NULL,
            client_id TEXT NOT NULL, scope TEXT, expires_at TEXT NOT NULL,
            refresh_token_hash TEXT, access_token_hash TEXT,
            revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE api_usage (month TEXT NOT NULL, sku TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (month, sku));
        CREATE TABLE api_usage_daily (date TEXT NOT NULL, sku TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (date, sku));
        CREATE TABLE travel_time_cache (cache_key TEXT PRIMARY KEY,
            result_json TEXT NOT NULL, cached_at TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE cap_warnings_sent (month TEXT NOT NULL, sku TEXT NOT NULL,
            PRIMARY KEY (month, sku));
        CREATE TABLE auth_failures (ip TEXT NOT NULL, failed_at TEXT NOT NULL,
            endpoint TEXT NOT NULL);
        INSERT INTO areas VALUES ('area-test','Test','America/New_York',38.75,-77.47,25.0);
        INSERT INTO spots VALUES ('s1',NULL,'area-test','River House','restaurant',
            NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'[]','[]',NULL,
            '2026-01-01T00:00:00+00:00');
        INSERT INTO spots VALUES ('s2',NULL,'area-test','River House','restaurant',
            NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'[]','[]',NULL,
            '2026-01-02T00:00:00+00:00');
    """)
    conn.commit()
    conn.close()

    db = Db(db_path)
    with db.conn() as c:
        rows = c.execute("SELECT handle FROM spots ORDER BY saved_at").fetchall()
    handles = [r["handle"] for r in rows]
    assert len(set(handles)) == 2
    assert "river-house" in handles
    assert "river-house-2" in handles


def test_backup_before_migration(tmp_path):
    db_path = str(tmp_path / "v2.db")
    backup_dir = str(tmp_path / "backups")
    _make_v2_db(db_path)

    with patch.dict(os.environ, {"SPOTBOOK_BACKUP_DIR": backup_dir}):
        db = Db(db_path)

    backups = list((tmp_path / "backups").glob("spotbook-*.db"))
    assert len(backups) == 1, "Expected exactly one backup before migration"


# ---------------------------------------------------------------------------
# Phase 1: resolve_spot
# ---------------------------------------------------------------------------

def test_resolve_exact_id(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("spot-a", c)
    assert spot["id"] == "spot-a"


def test_resolve_exact_place_id(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("place-aaa", c)
    assert spot["id"] == "spot-a"


def test_resolve_exact_handle(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("river-house", c)
    assert spot["id"] == "spot-a"


def test_resolve_exact_handle_case_insensitive(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("RIVER-HOUSE", c)
    assert spot["id"] == "spot-a"


def test_resolve_exact_alias(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("rh", c)
    assert spot["id"] == "spot-a"


def test_resolve_exact_name_case_insensitive(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("river house", c)
    assert spot["id"] == "spot-a"


def test_resolve_prefix_unambiguous(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        spot = resolve_spot("river", c)
    assert spot["id"] == "spot-a"


def test_resolve_ambiguity(tmp_db):
    """Two spots with 'river' in the name → ambiguity error."""
    with tmp_db.conn() as c:
        c.execute("""
            INSERT INTO spots (id, place_id, area_id, name, handle, aliases_json,
                google_name, archived, category, address, lat, lng, timezone,
                price_level, rating, user_rating_count, regular_hours_json,
                current_hours_json, hours_fetched_at, occasions_json, tags_json,
                notes, saved_at)
            VALUES ('s1','p1','area-manassas-va','River House','river-house','[]',
                'River House',0,'restaurant',NULL,NULL,NULL,NULL,NULL,NULL,NULL,
                NULL,NULL,NULL,'[]','[]',NULL,'2026-01-01T00:00:00+00:00')
        """)
        c.execute("""
            INSERT INTO spots (id, place_id, area_id, name, handle, aliases_json,
                google_name, archived, category, address, lat, lng, timezone,
                price_level, rating, user_rating_count, regular_hours_json,
                current_hours_json, hours_fetched_at, occasions_json, tags_json,
                notes, saved_at)
            VALUES ('s2','p2','area-manassas-va','River Cafe','river-cafe','[]',
                'River Cafe',0,'coffee',NULL,NULL,NULL,NULL,NULL,NULL,NULL,
                NULL,NULL,NULL,'[]','[]',NULL,'2026-01-02T00:00:00+00:00')
        """)
    with tmp_db.conn() as c:
        with pytest.raises(SpotAmbiguousError) as exc_info:
            resolve_spot("river", c)
    assert "river-house" in str(exc_info.value) or "river-cafe" in str(exc_info.value)


def test_resolve_not_found(tmp_db_with_spot):
    with tmp_db_with_spot.conn() as c:
        with pytest.raises(SpotNotFoundError):
            resolve_spot("nonexistent-xyz-999", c)


# ---------------------------------------------------------------------------
# Phase 2: update_spot — rename keeps old handle as alias
# ---------------------------------------------------------------------------

def test_update_rename_keeps_old_handle_as_alias(tmp_db_with_spot):
    result = tool_update_spot(tmp_db_with_spot, "river-house", handle="rh-new")
    assert result["handle"] == "rh-new"

    with tmp_db_with_spot.conn() as c:
        row = c.execute("SELECT aliases_json FROM spots WHERE id = 'spot-a'").fetchone()
    aliases = json.loads(row["aliases_json"])
    assert "river-house" in aliases


def test_update_name(tmp_db_with_spot):
    result = tool_update_spot(tmp_db_with_spot, "river-house", name="River House Bistro")
    assert result["name"] == "River House Bistro"


def test_update_category_validation(tmp_db_with_spot):
    with pytest.raises(ValueError, match="Invalid category"):
        tool_update_spot(tmp_db_with_spot, "river-house", category="invalid")


# ---------------------------------------------------------------------------
# Phase 2: delete_spot — soft delete and restore
# ---------------------------------------------------------------------------

def test_soft_delete(tmp_db_with_spot):
    result = tool_delete_spot(tmp_db_with_spot, "river-house")
    assert result["archived"] is True

    # Should not appear in default list
    google_mock = MagicMock()
    google_mock.place_details_hours_only.return_value = {}
    spots = tool_list_spots(tmp_db_with_spot, google_mock)
    assert all(s["id"] != "spot-a" for s in spots["spots"])


def test_soft_delete_restore(tmp_db_with_spot):
    tool_delete_spot(tmp_db_with_spot, "river-house")
    tool_update_spot(tmp_db_with_spot, "river-house", archived=False)

    google_mock = MagicMock()
    spots = tool_list_spots(tmp_db_with_spot, google_mock)
    ids = [s["id"] for s in spots["spots"]]
    assert "spot-a" in ids


def test_hard_delete_removes_visits(tmp_db_with_spot):
    # Add a visit first
    tool_log_visit(tmp_db_with_spot, "river-house", rating=5)
    result = tool_delete_spot(tmp_db_with_spot, "river-house", hard=True)
    assert result["hard"] is True

    with tmp_db_with_spot.conn() as c:
        spot_row = c.execute("SELECT id FROM spots WHERE id = 'spot-a'").fetchone()
        visit_rows = c.execute("SELECT id FROM visits WHERE spot_id = 'spot-a'").fetchall()
    assert spot_row is None
    assert len(visit_rows) == 0


# ---------------------------------------------------------------------------
# Phase 3: list_spots enhancements
# ---------------------------------------------------------------------------

def test_list_spots_query_filter(tmp_db_with_spot):
    google_mock = MagicMock()
    result = tool_list_spots(tmp_db_with_spot, google_mock, query="river")
    assert len(result["spots"]) == 1
    assert result["spots"][0]["id"] == "spot-a"


def test_list_spots_query_no_match(tmp_db_with_spot):
    google_mock = MagicMock()
    result = tool_list_spots(tmp_db_with_spot, google_mock, query="zzz-no-match")
    assert result["count"] == 0


def test_list_spots_limit(tmp_db):
    """Insert 5 spots, request limit=2 — expect 2 results."""
    with tmp_db.conn() as c:
        for i in range(5):
            c.execute("""
                INSERT INTO spots (id, place_id, area_id, name, handle, aliases_json,
                    google_name, archived, category, address, lat, lng, timezone,
                    price_level, rating, user_rating_count, regular_hours_json,
                    current_hours_json, hours_fetched_at, occasions_json, tags_json,
                    notes, saved_at)
                VALUES (?,?,?,'Spot {}','spot-{}','[]',NULL,0,'other',NULL,NULL,NULL,
                    NULL,NULL,NULL,NULL,NULL,NULL,NULL,'[]','[]',NULL,
                    '2026-01-0{}T00:00:00+00:00')
            """.format(i, i, i + 1), (f"s{i}", f"p{i}", "area-manassas-va"))

    google_mock = MagicMock()
    result = tool_list_spots(tmp_db, google_mock, limit=2)
    assert result["count"] == 2


def test_list_spots_include_archived(tmp_db_with_spot):
    tool_delete_spot(tmp_db_with_spot, "river-house")
    google_mock = MagicMock()

    without = tool_list_spots(tmp_db_with_spot, google_mock, include_archived=False)
    with_ = tool_list_spots(tmp_db_with_spot, google_mock, include_archived=True)
    assert without["count"] == 0
    assert with_["count"] == 1


def test_list_spots_returns_handle(tmp_db_with_spot):
    google_mock = MagicMock()
    result = tool_list_spots(tmp_db_with_spot, google_mock)
    assert result["spots"][0]["handle"] == "river-house"


# ---------------------------------------------------------------------------
# Phase 3: naive datetime in spot timezone
# ---------------------------------------------------------------------------

def test_naive_datetime_in_spot_timezone(tmp_db_with_spot):
    """
    A naive open_at string without a timezone offset should not raise.
    _open_status should interpret it in the spot's timezone (America/New_York),
    not UTC. We just verify it doesn't crash and returns a valid open_status.
    """
    google_mock = MagicMock()
    google_mock.place_details_hours_only.return_value = {}
    result = tool_check_hours(tmp_db_with_spot, google_mock, "river-house", at="2026-06-15T14:00:00")
    assert result["open_status"] in {"open", "closed", "unknown"}


# ---------------------------------------------------------------------------
# Phase 3: hours refresh cap in list_spots
# ---------------------------------------------------------------------------

def test_refresh_cap_at_5(tmp_db):
    """
    6 stale spots → only 5 refreshed, stale_remaining == 1.
    _maybe_refresh_hours is called at most MAX_HOURS_REFRESH_PER_LIST times.
    """
    stale_time = "2020-01-01T00:00:00+00:00"  # very old
    with tmp_db.conn() as c:
        for i in range(6):
            c.execute("""
                INSERT INTO spots (id, place_id, area_id, name, handle, aliases_json,
                    google_name, archived, category, address, lat, lng, timezone,
                    price_level, rating, user_rating_count, regular_hours_json,
                    current_hours_json, hours_fetched_at, occasions_json, tags_json,
                    notes, saved_at)
                VALUES (?,?,?,'Stale Spot {}','stale-{}','[]',NULL,0,'other',NULL,
                    NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,?,
                    '[]','[]',NULL,'2026-01-01T00:00:00+00:00')
            """.format(i, i, i), (f"stale-{i}", f"place-stale-{i}", "area-manassas-va", stale_time))

    google_mock = MagicMock()
    google_mock.place_details_hours_only.return_value = {
        "regularOpeningHours": None,
        "currentOpeningHours": None,
    }
    result = tool_list_spots(tmp_db, google_mock, limit=100)
    assert result["stale_remaining"] == 1
    # Google was called exactly 5 times
    assert google_mock.place_details_hours_only.call_count == 5


# ---------------------------------------------------------------------------
# Phase 3: duplicate check before Google call in save_spot
# ---------------------------------------------------------------------------

def test_save_spot_duplicate_returns_existing_without_google_call(tmp_db_with_spot):
    """
    Saving a place_id that already exists should return the existing spot
    immediately, without calling Google.
    """
    google_mock = MagicMock()
    result = tool_save_spot(
        tmp_db_with_spot, google_mock, "area-manassas-va",
        place_id="place-aaa", category="restaurant"
    )
    assert result["already_saved"] is True
    assert result["handle"] == "river-house"
    google_mock.place_details_full.assert_not_called()


# ---------------------------------------------------------------------------
# Phase 2: log_visit idempotency
# ---------------------------------------------------------------------------

def test_log_visit_idempotent(tmp_db_with_spot):
    vid = str(uuid.uuid4())
    r1 = tool_log_visit(tmp_db_with_spot, "river-house", rating=5, visit_id=vid)
    r2 = tool_log_visit(tmp_db_with_spot, "river-house", rating=5, visit_id=vid)
    assert r1["visit_id"] == r2["visit_id"]
    assert r2.get("already_logged") is True

    with tmp_db_with_spot.conn() as c:
        count = c.execute("SELECT COUNT(*) FROM visits WHERE id = ?", (vid,)).fetchone()[0]
    assert count == 1


# ---------------------------------------------------------------------------
# Phase 2: list_visits
# ---------------------------------------------------------------------------

def test_list_visits_newest_first(tmp_db_with_spot):
    tool_log_visit(tmp_db_with_spot, "river-house", rating=3, notes="first")
    tool_log_visit(tmp_db_with_spot, "river-house", rating=5, notes="second")
    result = tool_list_visits(tmp_db_with_spot, ref="river-house")
    assert result["count"] == 2
    # newest first
    assert result["visits"][0]["notes"] == "second"


def test_list_visits_limit(tmp_db_with_spot):
    for i in range(5):
        tool_log_visit(tmp_db_with_spot, "river-house", rating=i + 1)
    result = tool_list_visits(tmp_db_with_spot, ref="river-house", limit=3)
    assert result["count"] == 3


# ---------------------------------------------------------------------------
# travel_time resolver — unsaved place_ids, per-destination isolation
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock, patch as mock_patch
from spotbook.tools import _resolve_to_waypoint, _looks_like_place_id


def test_looks_like_place_id():
    assert _looks_like_place_id("ChIJETnatDhPtokRnbkcDDZirYY")
    assert not _looks_like_place_id("38.9531,-77.4565")
    assert not _looks_like_place_id("my-spot-handle")
    assert not _looks_like_place_id("River House")


def test_resolve_latlng_string(tmp_db_with_spot):
    wp = _resolve_to_waypoint("38.9531,-77.4565", tmp_db_with_spot)
    assert wp is not None
    assert "latlng" in wp
    assert abs(wp["latlng"][0] - 38.9531) < 0.001


def test_resolve_saved_handle(tmp_db_with_spot):
    wp = _resolve_to_waypoint("river-house", tmp_db_with_spot)
    assert wp is not None
    assert "latlng" in wp


def test_resolve_unsaved_place_id(tmp_db_with_spot):
    # An unsaved place_id should be passed through as a placeId waypoint
    wp = _resolve_to_waypoint("ChIJETnatDhPtokRnbkcDDZirYY", tmp_db_with_spot)
    assert wp is not None
    assert wp["place_id"] == "ChIJETnatDhPtokRnbkcDDZirYY"
    assert "latlng" not in wp


def test_resolve_bad_ref_returns_none(tmp_db_with_spot):
    wp = _resolve_to_waypoint("zzz-not-a-real-thing", tmp_db_with_spot)
    assert wp is None


def _make_mock_routes(elements):
    """Build a mock GoogleRoutesClient that returns canned elements."""
    mock = MagicMock()
    mock._db.get_travel_time_cache.return_value = None
    mock.cache_key_waypoints.return_value = "test-cache-key"
    mock.compute_route_matrix_waypoints.return_value = elements
    return mock


def test_travel_time_unsaved_place_id(tmp_db_with_spot):
    """Unsaved place_id in destinations resolves as placeId waypoint, not error."""
    elements = [
        {"destinationIndex": 0, "condition": "ROUTE_EXISTS",
         "duration": "1200s", "distanceMeters": 20000, "status": {}},
    ]
    mock_routes = _make_mock_routes(elements)

    from spotbook.tools import tool_travel_time
    result = tool_travel_time(
        db=tmp_db_with_spot,
        google_routes=mock_routes,
        origin="38.9531,-77.4565",
        destinations=["ChIJETnatDhPtokRnbkcDDZirYY"],
        mode="DRIVE",
    )
    assert result["results"][0]["ok"] is True
    assert result["results"][0]["duration_seconds"] == 1200
    # Verify placeId was passed to the API, not lat/lng
    call_kwargs = mock_routes.compute_route_matrix_waypoints.call_args
    dest_wps = call_kwargs[1]["dest_waypoints"] if call_kwargs[1] else call_kwargs[0][1]
    assert dest_wps[0]["place_id"] == "ChIJETnatDhPtokRnbkcDDZirYY"


def test_travel_time_mixed_batch_bad_ref_isolated(tmp_db_with_spot):
    """One bad destination returns ok=false without failing the whole batch."""
    elements = [
        {"destinationIndex": 0, "condition": "ROUTE_EXISTS",
         "duration": "900s", "distanceMeters": 15000, "status": {}},
    ]
    mock_routes = _make_mock_routes(elements)

    from spotbook.tools import tool_travel_time
    result = tool_travel_time(
        db=tmp_db_with_spot,
        google_routes=mock_routes,
        origin="38.9531,-77.4565",
        destinations=["river-house", "zzz-not-a-real-thing"],
        mode="DRIVE",
    )
    # First destination resolves, second doesn't
    ok_results = [r for r in result["results"] if r["ok"]]
    bad_results = [r for r in result["results"] if not r["ok"]]
    assert len(ok_results) == 1
    assert len(bad_results) == 1
    assert "Could not resolve" in bad_results[0]["error"]


def test_travel_time_saved_handle_still_works(tmp_db_with_spot):
    """Saved spot handle still resolves correctly after the waypoint refactor."""
    elements = [
        {"destinationIndex": 0, "condition": "ROUTE_EXISTS",
         "duration": "600s", "distanceMeters": 8000, "status": {}},
    ]
    mock_routes = _make_mock_routes(elements)

    from spotbook.tools import tool_travel_time
    result = tool_travel_time(
        db=tmp_db_with_spot,
        google_routes=mock_routes,
        origin="38.9531,-77.4565",
        destinations=["river-house"],
        mode="DRIVE",
    )
    assert result["results"][0]["ok"] is True
    assert result["results"][0]["duration_seconds"] == 600
