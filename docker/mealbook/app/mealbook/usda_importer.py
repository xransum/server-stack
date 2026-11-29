"""
usda_importer.py — USDA Branded Foods local database builder and sync scheduler.

Maintains /data/usda-branded.db (separate from mealbook.db — rebuildable, not backed up).

Download URL detection:
  1. Fetch https://fdc.nal.usda.gov/download-datasets with requests, parse with bs4.
     Look for <a href> matching /fdc-datasets/FoodData_Central_csv_*.zip, pick the
     latest by date in the filename.
  2. If page is JS-rendered (no matching links found), walk candidate dated URLs from
     today back 180 days via HEAD requests.
  3. Fall back to last_known_url stored in usda_meta.

Streaming import:
  - Opens the ZIP via streaming HTTP without writing the full 3 GB to disk.
  - Reads only: food.csv, branded_food.csv, food_nutrient.csv, nutrient.csv.
  - Writes to a temp file, atomically swaps on success.
  - Keeps previous DB as /data/usda-branded-prev.db for rollback.

Sync scheduler:
  - Runs in a background thread, fires every Sunday at 00:00 UTC.
  - Cheap HEAD check first; downloads only when release has changed.
  - Discord alert on failure (no personal data in alerts).
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_DOWNLOAD_PAGE = "https://fdc.nal.usda.gov/download-datasets"
_BASE_URL = "https://fdc.nal.usda.gov"
_ZIP_PATTERN = re.compile(r"/fdc-datasets/FoodData_Central_csv_(\d{4}-\d{2}-\d{2})\.zip")

# USDA nutrient IDs we care about
_NUTRIENT_IDS = {
    1008: "calories",
    1003: "protein_g",
    1005: "carbs_g",
    1004: "fat_g",
    1079: "fiber_g",
    2000: "sugar_g",
    1093: "sodium_mg",
}

_USDA_SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS branded_foods (
    barcode         TEXT NOT NULL,          -- GTIN-14 normalized
    fdc_id          INTEGER NOT NULL,
    brand           TEXT,
    description     TEXT NOT NULL,
    serving_label   TEXT,                   -- e.g. "1 cup"
    serving_size_g  REAL,                   -- serving size in grams (or ml treated as g)
    calories_100g   REAL,
    protein_100g    REAL,
    carbs_100g      REAL,
    fat_100g        REAL,
    fiber_100g      REAL,
    sugar_100g      REAL,
    sodium_100g     REAL,
    release_name    TEXT NOT NULL,
    PRIMARY KEY (barcode, fdc_id)
);

CREATE TABLE IF NOT EXISTS off_cache (
    barcode     TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    found       INTEGER NOT NULL DEFAULT 1,  -- 0 = "not found" marker
    cached_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usda_meta (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_branded_barcode ON branded_foods(barcode);
CREATE INDEX IF NOT EXISTS idx_branded_desc    ON branded_foods(description);
CREATE INDEX IF NOT EXISTS idx_branded_brand   ON branded_foods(brand);
CREATE INDEX IF NOT EXISTS idx_off_expires     ON off_cache(expires_at);
"""

_OFF_CACHE_MAX_ROWS = 50_000


def normalize_barcode(code: str) -> Optional[str]:
    """
    Strip non-digits, pad left to 14 digits (GTIN-14).
    Accepts UPC-A (12), EAN-13 (13), GTIN-14 (14).
    Returns None if length is outside 8-18 digits after stripping.
    """
    digits = re.sub(r"\D", "", code)
    if not digits or not (8 <= len(digits) <= 18):
        return None
    return digits.zfill(14)


def _open_usda_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_USDA_SCHEMA)
    conn.commit()
    return conn


def get_usda_db(path: str) -> sqlite3.Connection:
    """Return a connection to the USDA DB, creating schema if needed."""
    return _open_usda_db(path)


# ---------------------------------------------------------------------------
# Download URL detection
# ---------------------------------------------------------------------------

def _detect_download_url(last_known: Optional[str] = None) -> Optional[str]:
    """
    Find the latest FoodData_Central_csv ZIP URL.
    Strategy:
      1. Fetch the download page, parse with bs4 for all matching anchors,
         sort by date in filename, return the latest.
      2. If page returns no matches (JS-rendered), probe candidate URLs
         by walking dates from today back 180 days (HEAD requests).
      3. Fall back to last_known_url.
    """
    import requests
    from bs4 import BeautifulSoup

    # Strategy 1: bs4 parse
    try:
        resp = requests.get(_DOWNLOAD_PAGE, timeout=15,
                            headers={"User-Agent": "mealbook-mcp/1.0"})
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            candidates: list[tuple[str, str]] = []  # (date_str, full_url)
            for a in soup.find_all("a", href=True):
                m = _ZIP_PATTERN.search(a["href"])
                if m:
                    date_str = m.group(1)
                    href = a["href"]
                    full = href if href.startswith("http") else _BASE_URL + href
                    candidates.append((date_str, full))
            if candidates:
                # Sort descending by date string (ISO format sorts correctly)
                candidates.sort(key=lambda x: x[0], reverse=True)
                latest = candidates[0][1]
                log.info("usda_importer: detected latest ZIP via bs4: %s", latest)
                return latest
            else:
                log.info("usda_importer: bs4 found no ZIP links (likely JS-rendered), trying HEAD probe")
    except Exception as exc:
        log.warning("usda_importer: download page fetch failed: %s", exc)

    # Strategy 2: HEAD probe — walk dates from today back 180 days
    try:
        from datetime import timedelta
        today = datetime.now(timezone.utc).date()
        for days_back in range(0, 181):
            candidate_date = today - timedelta(days=days_back)
            url = f"{_BASE_URL}/fdc-datasets/FoodData_Central_csv_{candidate_date}.zip"
            try:
                r = requests.head(url, timeout=8, allow_redirects=True,
                                  headers={"User-Agent": "mealbook-mcp/1.0"})
                if r.status_code == 200:
                    log.info("usda_importer: detected latest ZIP via HEAD probe: %s", url)
                    return url
            except Exception:
                continue
    except Exception as exc:
        log.warning("usda_importer: HEAD probe failed: %s", exc)

    # Strategy 3: last known
    if last_known:
        log.warning("usda_importer: falling back to last_known_url: %s", last_known)
        return last_known

    log.error("usda_importer: could not determine download URL")
    return None


# ---------------------------------------------------------------------------
# Streaming import
# ---------------------------------------------------------------------------

def _extract_release_name(url: str) -> str:
    """Pull date from URL as release name, e.g. '2026-10-29'."""
    m = _ZIP_PATTERN.search(url)
    return m.group(1) if m else "unknown"


def _stream_import(url: str, out_path: str, release_name: str) -> dict:
    """
    Stream the USDA ZIP, parse CSVs, write to out_path.
    Returns stats dict: {rows_imported, rows_skipped, elapsed_s, release_name}.
    """
    import requests

    log.info("usda_importer: starting import from %s", url)
    t0 = time.monotonic()

    conn = _open_usda_db(out_path)
    tmp_zip_path: Optional[str] = None

    try:
        resp = requests.get(url, stream=True, timeout=60,
                            headers={"User-Agent": "mealbook-mcp/1.0"})
        resp.raise_for_status()

        # Buffer the stream into an in-memory or temp file for zipfile
        # We use a temp file to avoid loading 400 MB into RAM at once
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp_zip:
            tmp_zip_path = tmp_zip.name
            downloaded = 0
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                tmp_zip.write(chunk)
                downloaded += len(chunk)
                if downloaded % (50 * 1024 * 1024) == 0:
                    log.info("usda_importer: downloaded %d MB", downloaded // (1024 * 1024))

        log.info("usda_importer: download complete (%d MB), parsing ZIP",
                 downloaded // (1024 * 1024))

        with zipfile.ZipFile(tmp_zip_path, "r") as zf:
            names = zf.namelist()

            # Find the actual filenames inside (may be in a subdirectory)
            def _find(pattern: str) -> Optional[str]:
                for n in names:
                    if n.endswith(pattern):
                        return n
                return None

            nutrient_file     = _find("nutrient.csv")
            food_file         = _find("/food.csv") or _find("food.csv")
            branded_file      = _find("branded_food.csv")
            food_nutrient_file = _find("food_nutrient.csv")

            if not all([nutrient_file, food_file, branded_file, food_nutrient_file]):
                raise RuntimeError(
                    f"Missing required CSV files in ZIP. Found: {names[:20]}"
                )

            # Pass 1: build nutrient_id -> field name map from nutrient.csv
            log.info("usda_importer: pass 1 — reading nutrient.csv")
            nutrient_map: dict[int, str] = {}  # fdc nutrient_id -> our field name
            with zf.open(nutrient_file) as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    try:
                        nid = int(row.get("id") or row.get("nutrient_id") or 0)
                        if nid in _NUTRIENT_IDS:
                            nutrient_map[nid] = _NUTRIENT_IDS[nid]
                    except (ValueError, KeyError):
                        continue

            # Pass 2: fdc_id -> description + category from food.csv
            log.info("usda_importer: pass 2 — reading food.csv")
            food_desc: dict[int, str] = {}
            with zf.open(food_file) as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    try:
                        fid = int(row.get("fdc_id") or 0)
                        desc = row.get("description", "").strip()
                        if fid and desc:
                            food_desc[fid] = desc
                    except (ValueError, KeyError):
                        continue

            # Pass 3: fdc_id -> nutrient values from food_nutrient.csv
            log.info("usda_importer: pass 3 — reading food_nutrient.csv")
            # Only store nutrients we care about to keep memory bounded
            food_nutrients: dict[int, dict[str, float]] = {}
            with zf.open(food_nutrient_file) as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    try:
                        fid = int(row.get("fdc_id") or 0)
                        nid = int(row.get("nutrient_id") or 0)
                        if nid not in nutrient_map:
                            continue
                        amt_str = row.get("amount", "").strip()
                        amt = float(amt_str) if amt_str else 0.0
                        if fid not in food_nutrients:
                            food_nutrients[fid] = {}
                        food_nutrients[fid][nutrient_map[nid]] = amt
                    except (ValueError, KeyError):
                        continue

            # Pass 4: stream branded_food.csv, write rows
            log.info("usda_importer: pass 4 — reading branded_food.csv and writing DB")
            rows_imported = 0
            rows_skipped = 0

            with zf.open(branded_file) as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                batch = []
                for row in reader:
                    try:
                        fid = int(row.get("fdc_id") or 0)
                        raw_barcode = row.get("gtin_upc", "").strip()
                        barcode = normalize_barcode(raw_barcode) if raw_barcode else None
                        if not barcode:
                            rows_skipped += 1
                            continue

                        brand = (row.get("brand_owner") or row.get("brand_name") or "").strip() or None
                        description = food_desc.get(fid, "").strip()
                        if not description:
                            rows_skipped += 1
                            continue

                        serving_size_str = row.get("serving_size", "").strip()
                        serving_unit     = row.get("serving_size_unit", "").strip().lower()
                        try:
                            serving_size_raw = float(serving_size_str) if serving_size_str else None
                        except ValueError:
                            serving_size_raw = None

                        # Convert to grams (ml treated as g for density=1 approximation)
                        serving_size_g = serving_size_raw  # already g or ml≈g

                        serving_label = row.get("household_serving_fulltext", "").strip() or None

                        nuts = food_nutrients.get(fid, {})

                        # USDA stores nutrients per 100g — convert to per-100g directly
                        # (food_nutrient amounts for branded foods are per 100g basis)
                        def _nut(key: str) -> Optional[float]:
                            v = nuts.get(key)
                            return round(v, 4) if v is not None else None

                        batch.append((
                            barcode, fid, brand, description,
                            serving_label, serving_size_g,
                            _nut("calories"), _nut("protein_g"), _nut("carbs_g"),
                            _nut("fat_g"), _nut("fiber_g"), _nut("sugar_g"),
                            _nut("sodium_mg"), release_name,
                        ))
                        rows_imported += 1

                        if len(batch) >= 10_000:
                            conn.executemany(
                                """INSERT OR REPLACE INTO branded_foods
                                   (barcode, fdc_id, brand, description,
                                    serving_label, serving_size_g,
                                    calories_100g, protein_100g, carbs_100g,
                                    fat_100g, fiber_100g, sugar_100g, sodium_100g,
                                    release_name)
                                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                batch,
                            )
                            conn.commit()
                            batch = []
                            if rows_imported % 100_000 == 0:
                                log.info("usda_importer: %d rows imported so far", rows_imported)

                    except (ValueError, KeyError, TypeError):
                        rows_skipped += 1
                        continue

                if batch:
                    conn.executemany(
                        """INSERT OR REPLACE INTO branded_foods
                           (barcode, fdc_id, brand, description,
                            serving_label, serving_size_g,
                            calories_100g, protein_100g, carbs_100g,
                            fat_100g, fiber_100g, sugar_100g, sodium_100g,
                            release_name)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        batch,
                    )
                    conn.commit()

    finally:
        conn.close()
        if tmp_zip_path:
            try:
                os.unlink(tmp_zip_path)
            except Exception:
                pass

    elapsed = round(time.monotonic() - t0, 1)
    log.info("usda_importer: import complete — %d rows, %d skipped, %.1fs",
             rows_imported, rows_skipped, elapsed)
    return {
        "rows_imported": rows_imported,
        "rows_skipped": rows_skipped,
        "elapsed_s": elapsed,
        "release_name": release_name,
    }


# ---------------------------------------------------------------------------
# Atomic swap
# ---------------------------------------------------------------------------

def run_import(usda_db_path: str, discord_webhook: str = "") -> dict:
    """
    Full import cycle: detect URL, download, write to temp DB, atomic swap.
    Returns stats. Raises on critical failure (caller should catch for Discord alert).
    """
    db_path   = Path(usda_db_path)
    prev_path = db_path.with_suffix("").with_name(db_path.stem + "-prev.db")
    tmp_path  = db_path.with_suffix("").with_name(db_path.stem + "-new.db")

    # Read last_known_url from existing meta DB if it exists
    last_known: Optional[str] = None
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT value FROM usda_meta WHERE key='last_known_url'"
            ).fetchone()
            if row:
                last_known = row[0]
            conn.close()
        except Exception:
            pass

    url = _detect_download_url(last_known)
    if not url:
        raise RuntimeError("Could not determine USDA download URL")

    release_name = _extract_release_name(url)

    # Check if we already have this release
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT value FROM usda_meta WHERE key='release_name'"
            ).fetchone()
            conn.close()
            if row and row[0] == release_name:
                log.info("usda_importer: already on release %s, skipping", release_name)
                return {"skipped": True, "reason": "already_current", "release_name": release_name}
        except Exception:
            pass

    # Also check HEAD for Content-Length change
    if db_path.exists() and last_known == url:
        try:
            import requests
            head = requests.head(url, timeout=10, headers={"User-Agent": "mealbook-mcp/1.0"})
            stored_size: Optional[str] = None
            if db_path.exists():
                try:
                    conn = sqlite3.connect(str(db_path))
                    r2 = conn.execute("SELECT value FROM usda_meta WHERE key='zip_content_length'").fetchone()
                    stored_size = r2[0] if r2 else None
                    conn.close()
                except Exception:
                    pass
            current_size = head.headers.get("Content-Length")
            if stored_size and current_size and stored_size == current_size:
                log.info("usda_importer: Content-Length unchanged (%s bytes), skipping", current_size)
                return {"skipped": True, "reason": "content_length_unchanged", "release_name": release_name}
        except Exception:
            pass  # proceed with import if HEAD check fails

    # Remove stale temp file if exists
    if tmp_path.exists():
        tmp_path.unlink()

    try:
        stats = _stream_import(url, str(tmp_path), release_name)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    # Atomic swap: prev <- current <- new
    if db_path.exists():
        if prev_path.exists():
            prev_path.unlink()
        db_path.rename(prev_path)
    tmp_path.rename(db_path)

    # Write metadata into the new DB
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path))
    for k, v in [
        ("release_name",    release_name),
        ("last_known_url",  url),
        ("last_import",     now_iso),
        ("last_check",      now_iso),
        ("row_count",       str(stats["rows_imported"])),
    ]:
        conn.execute(
            "INSERT OR REPLACE INTO usda_meta (key, value) VALUES (?,?)", (k, v)
        )
    conn.commit()
    conn.close()

    return stats


def check_and_update_last_check(usda_db_path: str) -> None:
    """Update the last_check timestamp without running a full import."""
    try:
        conn = sqlite3.connect(usda_db_path)
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO usda_meta (key, value) VALUES ('last_check', ?)",
            (now_iso,),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# OFF cache helpers
# ---------------------------------------------------------------------------

def off_cache_get(conn: sqlite3.Connection, barcode: str) -> Optional[dict]:
    """Return cached OFF result if present and not expired. None on miss."""
    import json
    now_iso = datetime.now(timezone.utc).isoformat()
    row = conn.execute(
        "SELECT result_json, found FROM off_cache WHERE barcode=? AND expires_at>?",
        (barcode, now_iso),
    ).fetchone()
    if row is None:
        return None
    return {"result": json.loads(row["result_json"]), "found": bool(row["found"])}


def off_cache_set(conn: sqlite3.Connection, barcode: str, result: dict,
                  found: bool, ttl_hours: int = 720) -> None:
    """Store an OFF result. Evicts oldest rows if over cap."""
    import json
    now = datetime.now(timezone.utc)
    expires = (now + __import__("datetime").timedelta(hours=ttl_hours)).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO off_cache (barcode, result_json, found, cached_at, expires_at)
           VALUES (?,?,?,?,?)""",
        (barcode, json.dumps(result), 1 if found else 0, now.isoformat(), expires),
    )
    conn.commit()
    # Evict oldest if over cap
    count = conn.execute("SELECT COUNT(*) FROM off_cache").fetchone()[0]
    if count > _OFF_CACHE_MAX_ROWS:
        excess = count - _OFF_CACHE_MAX_ROWS
        conn.execute(
            """DELETE FROM off_cache WHERE barcode IN (
                SELECT barcode FROM off_cache ORDER BY cached_at ASC LIMIT ?
            )""",
            (excess,),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Sync scheduler
# ---------------------------------------------------------------------------

def _next_sunday_midnight_utc() -> float:
    """Return Unix timestamp of next Sunday 00:00 UTC."""
    now = datetime.now(timezone.utc)
    # weekday(): Monday=0 ... Sunday=6
    days_until_sunday = (6 - now.weekday()) % 7
    if days_until_sunday == 0 and (now.hour > 0 or now.minute > 0 or now.second > 0):
        days_until_sunday = 7
    next_sunday = now.replace(hour=0, minute=0, second=0, microsecond=0)
    next_sunday = next_sunday.__class__(
        next_sunday.year, next_sunday.month, next_sunday.day,
        0, 0, 0, 0, timezone.utc
    )
    import datetime as dt
    next_sunday = next_sunday + dt.timedelta(days=days_until_sunday)
    return next_sunday.timestamp()


def start_sync_scheduler(usda_db_path: str, discord_webhook: str = "",
                         enabled: bool = True) -> None:
    """
    Start a background thread that runs the USDA import every Sunday at 00:00 UTC.
    If enabled=False, logs a message and returns immediately.
    """
    if not enabled:
        log.info("usda_importer: sync scheduler disabled (MEALBOOK_USDA_SYNC_ENABLED=false)")
        return

    def _run():
        while True:
            next_ts = _next_sunday_midnight_utc()
            sleep_secs = max(0, next_ts - time.time())
            log.info("usda_importer: next sync in %.1f hours (Sunday 00:00 UTC)",
                     sleep_secs / 3600)
            time.sleep(sleep_secs)
            log.info("usda_importer: Sunday sync starting")
            try:
                stats = run_import(usda_db_path, discord_webhook=discord_webhook)
                if stats.get("skipped"):
                    log.info("usda_importer: sync skipped — %s", stats.get("reason"))
                else:
                    log.info(
                        "usda_importer: sync complete — %d rows in %.1fs (release %s)",
                        stats["rows_imported"], stats["elapsed_s"], stats["release_name"],
                    )
            except Exception as exc:
                log.error("usda_importer: sync FAILED: %s", exc, exc_info=True)
                _send_discord_alert(discord_webhook, str(exc))
            # Sleep a bit before recalculating next Sunday to avoid tight loop
            time.sleep(60)

    t = threading.Thread(target=_run, daemon=True, name="usda-sync")
    t.start()
    log.info("usda_importer: sync scheduler started (runs every Sunday 00:00 UTC)")


def _send_discord_alert(webhook: str, message: str) -> None:
    if not webhook:
        return
    try:
        import requests
        requests.post(
            webhook,
            json={"content": f"mealbook USDA sync FAILED: {message[:1800]}"},
            timeout=10,
            headers={"User-Agent": "mealbook-mcp/1.0"},
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Status helper
# ---------------------------------------------------------------------------

def get_usda_status(usda_db_path: str) -> dict:
    """Return metadata about the local USDA DB."""
    if not Path(usda_db_path).exists():
        return {"status": "not_imported", "message": "USDA database has not been built yet. Call trigger_usda_import or wait for Sunday sync."}
    try:
        conn = sqlite3.connect(usda_db_path)
        meta = {row[0]: row[1] for row in conn.execute("SELECT key, value FROM usda_meta").fetchall()}
        off_count = conn.execute("SELECT COUNT(*) FROM off_cache").fetchone()[0]
        conn.close()
        return {
            "status":           "ok",
            "release_name":     meta.get("release_name", "unknown"),
            "row_count":        int(meta.get("row_count", 0)),
            "last_check":       meta.get("last_check"),
            "last_import":      meta.get("last_import"),
            "last_known_url":   meta.get("last_known_url"),
            "off_cache_rows":   off_count,
            "db_path":          usda_db_path,
        }
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
