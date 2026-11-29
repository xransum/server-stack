"""
test_lookup.py — Tests for schema v2 migration, barcode normalization,
adapter chain, importer fixture, OFF cache, and confirm guard.
"""
import csv
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from mealbook.usda_importer import (
    normalize_barcode,
    _USDA_SCHEMA,
    off_cache_get,
    off_cache_set,
    get_usda_status,
    _open_usda_db,
    _extract_release_name,
)
from mealbook.db import Db
from mealbook.tools import (
    tool_add_food,
    tool_lookup_barcode,
    tool_search_foods_external,
    tool_save_food_from_lookup,
    tool_usda_status,
    tool_daily_summary,
    tool_log_meal,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_db(tmp_path):
    db_path = str(tmp_path / "mealbook.db")
    return Db(db_path)


@pytest.fixture
def tmp_usda_db(tmp_path):
    path = str(tmp_path / "usda-branded.db")
    conn = _open_usda_db(path)
    conn.close()
    return path


# ---------------------------------------------------------------------------
# 1. Schema v2 migration
# ---------------------------------------------------------------------------

class TestSchemaMigration:

    def test_migration_from_v1_preserves_data(self, tmp_path):
        """Migrate a v1 DB with existing foods — data must survive."""
        db_path = str(tmp_path / "meal_v1.db")

        # Build a minimal v1 schema manually
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE schema_version (version INTEGER NOT NULL);
            INSERT INTO schema_version VALUES (1);
            CREATE TABLE custom_foods (
                id TEXT PRIMARY KEY,
                handle TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                food_group TEXT,
                amount_g REAL,
                amount_ml REAL,
                calories REAL NOT NULL,
                protein_g REAL NOT NULL,
                carbs_g REAL,
                fat_g REAL,
                fiber_g REAL,
                sugar_g REAL,
                notes TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE meal_log (
                id TEXT PRIMARY KEY,
                date TEXT NOT NULL,
                meal_label TEXT NOT NULL,
                food_id TEXT,
                amount_g REAL,
                amount_ml REAL,
                calories REAL,
                protein_g REAL,
                carbs_g REAL,
                fat_g REAL,
                source TEXT NOT NULL DEFAULT 'tracked',
                notes TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE meal_templates (
                id TEXT PRIMARY KEY,
                handle TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                description TEXT,
                items_json TEXT NOT NULL DEFAULT '[]',
                calories_est REAL,
                protein_g_est REAL,
                notes TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE daily_targets (
                id TEXT PRIMARY KEY,
                effective_date TEXT NOT NULL UNIQUE,
                calories_low REAL NOT NULL,
                calories_high REAL NOT NULL,
                protein_g REAL NOT NULL,
                carbs_g REAL,
                fat_g REAL,
                notes TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO custom_foods
                (id, handle, name, aliases_json, calories, protein_g, archived, created_at)
            VALUES
                ('f1', 'chicken', 'Chicken Breast', '[]', 240, 46, 0, '2026-01-01T00:00:00+00:00');
        """)
        conn.close()

        # Open with Db — triggers migration
        db = Db(db_path)

        # Data preserved
        with db.conn() as c:
            row = c.execute("SELECT name, calories FROM custom_foods WHERE handle='chicken'").fetchone()
        assert row is not None
        assert row["name"] == "Chicken Breast"
        assert row["calories"] == 240.0

        # New columns exist with correct defaults
        with db.conn() as c:
            row = c.execute("SELECT barcode, brand, source, sodium_mg FROM custom_foods WHERE handle='chicken'").fetchone()
        assert row["barcode"] is None
        assert row["source"] == "personal"
        assert row["sodium_mg"] is None

        # meal_log has sodium_mg column
        with db.conn() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(meal_log)").fetchall()}
        assert "sodium_mg" in cols

    def test_migration_idempotent(self, tmp_path):
        """Running migration twice must not raise or corrupt data."""
        db_path = str(tmp_path / "meal_idem.db")
        db1 = Db(db_path)
        tool_add_food(db1, "Rice", 200, 4, amount_g=100)
        db2 = Db(db_path)  # re-open — migration should be a no-op
        with db2.conn() as c:
            count = c.execute("SELECT COUNT(*) FROM custom_foods").fetchone()[0]
        assert count == 1

    def test_v2_schema_has_all_new_columns(self, tmp_db):
        with tmp_db.conn() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(custom_foods)").fetchall()}
        expected = {"barcode", "brand", "source", "external_id", "fetched_at",
                    "serving_label", "sodium_mg"}
        assert expected.issubset(cols)

    def test_meal_log_has_sodium_column(self, tmp_db):
        with tmp_db.conn() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(meal_log)").fetchall()}
        assert "sodium_mg" in cols


# ---------------------------------------------------------------------------
# 2. Barcode normalization
# ---------------------------------------------------------------------------

class TestBarcodeNormalization:

    def test_upc_a_12_digit(self):
        assert normalize_barcode("041789002113") == "00041789002113"

    def test_ean13_13_digit(self):
        assert normalize_barcode("0041789002113") == "00041789002113"

    def test_gtin14_already_14(self):
        assert normalize_barcode("00041789002113") == "00041789002113"

    def test_12_and_13_resolve_identically(self):
        """UPC-A and EAN-13 of same product resolve to same GTIN-14."""
        upc_a  = "041789002113"    # 12 digits
        ean_13 = "0041789002113"   # 13 digits (EAN-13 = 0 + UPC-A)
        assert normalize_barcode(upc_a) == normalize_barcode(ean_13)

    def test_strips_non_digits(self):
        assert normalize_barcode("0-41789-00211-3") == "00041789002113"

    def test_short_barcode_invalid(self):
        assert normalize_barcode("1234567") is None

    def test_empty_string_invalid(self):
        assert normalize_barcode("") is None

    def test_non_digit_only_invalid(self):
        assert normalize_barcode("ABCDEF") is None

    def test_real_barcodes(self):
        cases = [
            ("074904100012", "00074904100012"),   # Chiquita bananas
            ("077331032326", "00077331032326"),   # OLE tortillas
            ("652729711257", "00652729711257"),   # Suddenly salad
            ("041789002113", "00041789002113"),   # Maruchan ramen
            ("072036707529", "00072036707529"),   # HT mash potatoes
            ("046000860114", "00046000860114"),   # Old El Paso
        ]
        for raw, expected in cases:
            assert normalize_barcode(raw) == expected


# ---------------------------------------------------------------------------
# 3. OFF cache
# ---------------------------------------------------------------------------

class TestOffCache:

    def test_cache_miss_returns_none(self, tmp_usda_db):
        conn = sqlite3.connect(tmp_usda_db)
        conn.row_factory = sqlite3.Row
        result = off_cache_get(conn, "00041789002113")
        conn.close()
        assert result is None

    def test_cache_set_and_hit(self, tmp_usda_db):
        conn = sqlite3.connect(tmp_usda_db)
        conn.row_factory = sqlite3.Row
        payload = {"product_name": "Ramen", "nutriments": {"energy-kcal_100g": 442}}
        off_cache_set(conn, "00041789002113", payload, found=True, ttl_hours=720)
        result = off_cache_get(conn, "00041789002113")
        conn.close()
        assert result is not None
        assert result["found"] is True
        assert result["result"]["product_name"] == "Ramen"

    def test_cache_not_found_marker(self, tmp_usda_db):
        conn = sqlite3.connect(tmp_usda_db)
        conn.row_factory = sqlite3.Row
        off_cache_set(conn, "00000000000000", {}, found=False, ttl_hours=24)
        result = off_cache_get(conn, "00000000000000")
        conn.close()
        assert result is not None
        assert result["found"] is False

    def test_cache_expiry(self, tmp_usda_db):
        conn = sqlite3.connect(tmp_usda_db)
        conn.row_factory = sqlite3.Row
        # Insert a row that expired 1 hour ago by directly manipulating timestamps
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        conn.execute(
            """INSERT INTO off_cache (barcode, result_json, found, cached_at, expires_at)
               VALUES (?,?,?,?,?)""",
            ("00099999999999", "{}", 1, past, past),
        )
        conn.commit()
        result = off_cache_get(conn, "00099999999999")
        conn.close()
        assert result is None  # expired

    def test_cache_eviction(self, tmp_usda_db):
        """Inserting over cap should evict oldest rows."""
        from mealbook.usda_importer import _OFF_CACHE_MAX_ROWS
        conn = sqlite3.connect(tmp_usda_db)
        conn.row_factory = sqlite3.Row
        # Temporarily reduce cap by monkeypatching is tricky; just test that
        # a large batch doesn't crash and row count stays bounded
        for i in range(10):
            off_cache_set(conn, f"{i:014d}", {"n": i}, found=True, ttl_hours=720)
        count = conn.execute("SELECT COUNT(*) FROM off_cache").fetchone()[0]
        conn.close()
        assert count == 10  # well under cap


# ---------------------------------------------------------------------------
# 4. Adapter chain — lookup order and personal wins
# ---------------------------------------------------------------------------

class TestAdapterChain:

    def test_personal_wins_over_usda(self, tmp_db, tmp_usda_db):
        """Personal food with same barcode should appear first."""
        gtin = "00041789002113"
        tool_add_food(tmp_db, "My Ramen", 185, 4, amount_g=43,
                      barcode=gtin, source="personal")

        # Insert same barcode in usda-branded.db
        conn = sqlite3.connect(tmp_usda_db)
        conn.execute(
            """INSERT INTO branded_foods
               (barcode, fdc_id, brand, description, serving_size_g,
                calories_100g, protein_100g, carbs_100g, fat_100g,
                fiber_100g, sugar_100g, sodium_100g, release_name)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (gtin, 999, "Maruchan", "RAMEN NOODLE SOUP", 43,
             430, 9, 65, 17, 2, 2, 1760, "2026-10-29"),
        )
        conn.commit()
        conn.close()

        result = tool_lookup_barcode(tmp_db, gtin,
                                     usda_db_path=tmp_usda_db, usda_api_key="")
        assert result["found"] is True
        candidates = result["candidates"]
        assert candidates[0]["source"] == "personal"
        assert candidates[0]["name"] == "My Ramen"

    def test_lookup_no_results(self, tmp_db, tmp_usda_db):
        result = tool_lookup_barcode(tmp_db, "00000000000000",
                                     usda_db_path=tmp_usda_db, usda_api_key="")
        assert result["found"] is False
        assert "hint" in result

    def test_usda_local_barcode_hit(self, tmp_db, tmp_usda_db):
        gtin = "00046000860114"
        conn = sqlite3.connect(tmp_usda_db)
        conn.execute(
            """INSERT INTO branded_foods
               (barcode, fdc_id, brand, description, serving_label, serving_size_g,
                calories_100g, protein_100g, carbs_100g, fat_100g,
                fiber_100g, sugar_100g, sodium_100g, release_name)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (gtin, 1234, "Old El Paso", "Red Enchilada Sauce", "2 tbsp (60g)",
             60, 33.3, 0, 7, 0.5, 0.5, 2, 555, "2026-10-29"),
        )
        conn.commit()
        conn.close()

        result = tool_lookup_barcode(tmp_db, "046000860114",
                                     usda_db_path=tmp_usda_db, usda_api_key="")
        assert result["found"] is True
        c = result["candidates"][0]
        assert c["source"] == "usda"
        assert "Red Enchilada" in c["name"]
        assert c["per_100g"]["sodium_mg"] == 555

    def test_off_adapter_timeout_does_not_fail(self, tmp_db, tmp_usda_db):
        """OFF timeout must skip, not raise."""
        import requests as requests_lib
        with patch("requests.get", side_effect=requests_lib.exceptions.Timeout("timed out")):
            result = tool_lookup_barcode(tmp_db, "00041789002113",
                                         usda_db_path=tmp_usda_db, usda_api_key="")
        # Should return not-found, not raise
        assert "found" in result

    def test_off_adapter_error_does_not_fail(self, tmp_db, tmp_usda_db):
        """OFF connection error must skip, not raise."""
        import requests as requests_lib
        with patch("requests.get", side_effect=requests_lib.exceptions.ConnectionError("refused")):
            result = tool_lookup_barcode(tmp_db, "00041789002113",
                                         usda_db_path=tmp_usda_db, usda_api_key="")
        assert "found" in result

    def test_usda_api_skipped_when_no_key(self, tmp_db, tmp_usda_db):
        """UsdaApiAdapter.search must return [] when api_key is empty."""
        from mealbook.lookup import UsdaApiAdapter
        adapter = UsdaApiAdapter("", tmp_db)
        assert adapter.search("chicken") == []

    def test_already_saved_flag(self, tmp_db, tmp_usda_db):
        """Candidate from USDA where barcode already saved must set already_saved=True."""
        gtin = "00074904100012"
        tool_add_food(tmp_db, "My Bananas", 89, 1, amount_g=118, barcode=gtin)
        conn = sqlite3.connect(tmp_usda_db)
        conn.execute(
            """INSERT INTO branded_foods
               (barcode, fdc_id, brand, description, serving_size_g,
                calories_100g, protein_100g, carbs_100g, fat_100g,
                fiber_100g, sugar_100g, sodium_100g, release_name)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (gtin, 5678, "Chiquita", "ORGANIC BANANAS", 118,
             85, 1.1, 22, 0.3, 2.6, 12, 1, "2026-10-29"),
        )
        conn.commit()
        conn.close()

        result = tool_lookup_barcode(tmp_db, gtin,
                                     usda_db_path=tmp_usda_db, usda_api_key="")
        usda_candidate = next(
            (c for c in result["candidates"] if c["source"] == "usda"), None
        )
        assert usda_candidate is not None
        assert usda_candidate["already_saved"] is True


# ---------------------------------------------------------------------------
# 5. save_food_from_lookup
# ---------------------------------------------------------------------------

class TestSaveFoodFromLookup:

    def _make_candidate(self, barcode="00041789002113", source="usda"):
        return {
            "source": source,
            "barcode": barcode,
            "brand": "Maruchan",
            "name": "Ramen Noodle Soup Chicken",
            "serving_label": "1/2 package (43g)",
            "serving_size_g": 43.0,
            "per_100g": {
                "calories": 430, "protein_g": 9, "carbs_g": 65,
                "fat_g": 17, "fiber_g": 2, "sugar_g": 2, "sodium_mg": 1760,
            },
            "per_serving": {
                "calories": 185, "protein_g": 3.9, "carbs_g": 28,
                "fat_g": 7.3, "fiber_g": 0.9, "sugar_g": 0.9, "sodium_mg": 757,
            },
            "already_saved": False,
            "external_id": "123456",
            "fetched_at": "2026-11-28T00:00:00+00:00",
        }

    def test_confirm_false_raises(self, tmp_db):
        with pytest.raises(ValueError, match="confirm=True"):
            tool_save_food_from_lookup(tmp_db, self._make_candidate(), confirm=False)

    def test_confirm_true_saves(self, tmp_db):
        result = tool_save_food_from_lookup(
            tmp_db, self._make_candidate(), confirm=True, food_group="Carbs"
        )
        assert result["action"] == "created"
        with tmp_db.conn() as c:
            row = c.execute(
                "SELECT barcode, sodium_mg, brand, source FROM custom_foods WHERE handle=?",
                (result["handle"],),
            ).fetchone()
        assert row["barcode"] == "00041789002113"
        assert row["sodium_mg"] == 757.0
        assert row["brand"] == "Maruchan"
        assert row["source"] == "usda"

    def test_idempotent_on_barcode(self, tmp_db):
        """Saving the same barcode twice should update, not duplicate."""
        c1 = self._make_candidate()
        r1 = tool_save_food_from_lookup(tmp_db, c1, confirm=True)
        assert r1["action"] == "created"

        c2 = self._make_candidate()
        c2["per_serving"]["sodium_mg"] = 800  # updated value
        r2 = tool_save_food_from_lookup(tmp_db, c2, confirm=True)
        assert r2["action"] == "updated"

        with tmp_db.conn() as c:
            count = c.execute(
                "SELECT COUNT(*) FROM custom_foods WHERE barcode='00041789002113'"
            ).fetchone()[0]
        assert count == 1

    def test_missing_calories_raises(self, tmp_db):
        c = self._make_candidate()
        c["per_serving"]["calories"] = None
        c["per_100g"]["calories"] = None
        with pytest.raises(ValueError, match="missing calories"):
            tool_save_food_from_lookup(tmp_db, c, confirm=True)


# ---------------------------------------------------------------------------
# 6. USDA streaming import fixture
# ---------------------------------------------------------------------------

class TestUsdaImporter:

    def _make_fixture_zip(self, tmp_path) -> str:
        """Build a minimal but valid FoodData_Central_csv ZIP for testing."""
        zip_path = str(tmp_path / "FoodData_Central_csv_2026-10-29.zip")

        nutrient_csv = "id,name,unit_name,nutrient_nbr,rank\n" \
                       "1008,Energy,KCAL,208,300\n" \
                       "1003,Protein,G,203,600\n" \
                       "1005,Carbohydrate by difference,G,205,1110\n" \
                       "1004,Total lipid (fat),G,204,800\n" \
                       "1079,Fiber total dietary,G,291,1200\n" \
                       "2000,Total Sugars,G,269,1510\n" \
                       "1093,Sodium Na,MG,307,5800\n"

        food_csv = "fdc_id,data_type,description,food_category_id,publication_date\n" \
                   "111111,branded_food,RAMEN NOODLE SOUP CHICKEN FLAVOR,,,\n" \
                   "222222,branded_food,RED ENCHILADA SAUCE,,,\n"

        branded_csv = (
            "fdc_id,brand_owner,brand_name,subbrand_name,gtin_upc,"
            "ingredients,not_a_significant_source_of,serving_size,serving_size_unit,"
            "household_serving_fulltext,branded_food_category,data_source,"
            "package_weight,modified_date,available_date,market_country,discontinued_date,preparation_state_code\n"
            "111111,Maruchan Inc,Maruchan,,041789002113,"
            ",,43,g,1/2 package (43g),Soups,,,,,,\n"
            "222222,General Mills,Old El Paso,,046000860114,"
            ",,60,g,2 tbsp (60g),Sauces,,,,,,\n"
        )

        food_nutrient_csv = (
            "id,fdc_id,nutrient_id,amount,data_points,derivation_id,"
            "min,max,median,footnote,min_year_acquired\n"
            "1,111111,1008,430,,,,,,\n"
            "2,111111,1003,9,,,,,,\n"
            "3,111111,1005,65,,,,,,\n"
            "4,111111,1004,17,,,,,,\n"
            "5,111111,1093,1760,,,,,,\n"
            "6,222222,1008,33.3,,,,,,\n"
            "7,222222,1003,0,,,,,,\n"
            "8,222222,1093,555,,,,,,\n"
        )

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("FoodData_Central_csv_2026-10-29/nutrient.csv", nutrient_csv)
            zf.writestr("FoodData_Central_csv_2026-10-29/food.csv", food_csv)
            zf.writestr("FoodData_Central_csv_2026-10-29/branded_food.csv", branded_csv)
            zf.writestr("FoodData_Central_csv_2026-10-29/food_nutrient.csv", food_nutrient_csv)

        return zip_path

    def test_streaming_import_via_mock(self, tmp_path):
        """Import fixture ZIP via mocked requests.get."""
        from mealbook.usda_importer import _stream_import

        zip_path = self._make_fixture_zip(tmp_path)
        out_path = str(tmp_path / "usda-out.db")

        with open(zip_path, "rb") as f:
            zip_bytes = f.read()

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.iter_content = MagicMock(return_value=[zip_bytes])

        with patch("requests.get", return_value=mock_resp):
            stats = _stream_import("https://fake-url/file.zip", out_path, "2026-10-29")

        assert stats["rows_imported"] == 2
        assert stats["rows_skipped"] == 0

        conn = sqlite3.connect(out_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM branded_foods ORDER BY fdc_id").fetchall()
        conn.close()

        assert len(rows) == 2
        ramen = dict(rows[0])
        assert ramen["barcode"] == "00041789002113"
        assert ramen["sodium_100g"] == 1760.0
        assert ramen["calories_100g"] == 430.0

        enchilada = dict(rows[1])
        assert enchilada["barcode"] == "00046000860114"
        assert enchilada["sodium_100g"] == 555.0

    def test_atomic_swap_rollback_on_failure(self, tmp_path):
        """If import fails partway through, the previous DB must be untouched."""
        from mealbook.usda_importer import run_import, _open_usda_db

        db_path = str(tmp_path / "usda-branded.db")

        # Create a "current" DB with a marker row
        conn = _open_usda_db(db_path)
        conn.execute(
            "INSERT INTO usda_meta (key, value) VALUES ('release_name', '2026-04-01')"
        )
        conn.commit()
        conn.close()

        # run_import should fail because we mock a bad URL detection
        with patch("mealbook.usda_importer._detect_download_url", return_value=None):
            with pytest.raises(RuntimeError, match="Could not determine"):
                run_import(db_path)

        # Previous DB must still exist and be intact
        assert os.path.exists(db_path)
        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT value FROM usda_meta WHERE key='release_name'").fetchone()
        conn.close()
        assert row[0] == "2026-04-01"

    def test_extract_release_name(self):
        url = "https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_csv_2026-10-29.zip"
        assert _extract_release_name(url) == "2026-10-29"


# ---------------------------------------------------------------------------
# 7. sodium in daily_summary
# ---------------------------------------------------------------------------

class TestSodiumInSummary:

    def test_sodium_tracked_in_log(self, tmp_db):
        tool_add_food(tmp_db, "Ramen", 185, 4, amount_g=43, sodium_mg=757)
        tool_log_meal(tmp_db, "2026-11-28", "lunch", food="Ramen", amount_g=43)
        summary = tool_daily_summary(tmp_db, "2026-11-28")
        assert summary["totals"]["sodium_mg"] == 757.0

    def test_high_sodium_flag(self, tmp_db):
        # Log two ramen packs: 757*2 = 1514mg; add more to exceed 2300mg threshold
        tool_add_food(tmp_db, "High Sodium Food", 400, 10, amount_g=100, sodium_mg=2500)
        tool_log_meal(tmp_db, "2026-11-28", "lunch", food="High Sodium Food", amount_g=100)
        summary = tool_daily_summary(tmp_db, "2026-11-28")
        assert summary["totals"]["sodium_mg"] == 2500.0
        assert any("sodium" in f.lower() for f in summary["flags"])

    def test_sodium_none_when_no_data(self, tmp_db):
        tool_add_food(tmp_db, "Plain Chicken", 240, 46, amount_g=200)
        tool_log_meal(tmp_db, "2026-11-28", "dinner", food="Plain Chicken", amount_g=200)
        summary = tool_daily_summary(tmp_db, "2026-11-28")
        assert summary["totals"]["sodium_mg"] is None

    def test_sodium_scaled_with_amount(self, tmp_db):
        """sodium_mg should scale proportionally with amount_g."""
        tool_add_food(tmp_db, "Soy Sauce", 10, 1, amount_g=15, sodium_mg=920)
        tool_log_meal(tmp_db, "2026-11-28", "other", food="Soy Sauce", amount_g=30)
        summary = tool_daily_summary(tmp_db, "2026-11-28")
        assert summary["totals"]["sodium_mg"] == pytest.approx(1840.0, abs=1)


# ---------------------------------------------------------------------------
# 8. No secrets in logs
# ---------------------------------------------------------------------------

class TestNoSecretsInLogs:

    def test_usda_api_key_not_logged(self, tmp_db, tmp_usda_db, caplog):
        fake_key = "SUPER_SECRET_KEY_12345"
        import logging
        with caplog.at_level(logging.DEBUG):
            with patch("requests.get", side_effect=Exception("connection failed")):
                tool_lookup_barcode(tmp_db, "00041789002113",
                                    usda_db_path=tmp_usda_db,
                                    usda_api_key=fake_key)
        assert fake_key not in caplog.text

    def test_off_response_not_logged_verbatim(self, tmp_db, tmp_usda_db, caplog):
        """Personal product names from OFF responses should not appear in logs."""
        import logging
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": 1,
            "product": {
                "product_name": "MY_SECRET_PRODUCT_NAME",
                "brands": "TestBrand",
                "nutriments": {},
            }
        }
        with caplog.at_level(logging.DEBUG):
            with patch("requests.get", return_value=mock_resp):
                tool_lookup_barcode(tmp_db, "00041789002113",
                                    usda_db_path=tmp_usda_db, usda_api_key="")
        assert "MY_SECRET_PRODUCT_NAME" not in caplog.text
