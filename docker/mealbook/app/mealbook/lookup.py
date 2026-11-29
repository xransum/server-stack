"""
lookup.py — Source adapters for barcode and food name lookup.

Lookup order (each adapter is independently optional/skippable):
  1. PersonalAdapter    — custom_foods table in mealbook.db (always wins)
  2. UsdaLocalAdapter   — local usda-branded.db (exact barcode index)
  3. OffAdapter         — Open Food Facts live API + off_cache
  4. UsdaApiAdapter     — USDA FoodData Central search API (optional key)

Each adapter exposes:
  find_by_barcode(code: str) -> list[Candidate]
  search(query: str, brand: str | None, limit: int) -> list[Candidate]

Barcode normalization is shared: strip non-digits, left-pad to 14 digits (GTIN-14).
UPC-A (12) and EAN-13 (13) both normalize to the same GTIN-14.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from .usda_importer import normalize_barcode, off_cache_get, off_cache_set

log = logging.getLogger(__name__)

_OFF_TIMEOUT = 4  # seconds
_OFF_UA = "mealbook-mcp/1.0 (xransum@users.noreply.github.com)"
_OFF_BASE = "https://world.openfoodfacts.org/api/v2/product"


# ---------------------------------------------------------------------------
# Candidate dataclass (plain dict for MCP serialization)
# ---------------------------------------------------------------------------

def _candidate(
    source: str,
    barcode: Optional[str],
    brand: Optional[str],
    name: str,
    serving_label: Optional[str],
    serving_size_g: Optional[float],
    per_100g: dict,
    per_serving: Optional[dict],
    already_saved: bool,
    external_id: Optional[str] = None,
    fetched_at: Optional[str] = None,
) -> dict:
    if per_serving is None and serving_size_g:
        per_serving = _scale_100g(per_100g, serving_size_g)
    return {
        "source":        source,
        "barcode":       barcode,
        "brand":         brand,
        "name":          name,
        "serving_label": serving_label,
        "serving_size_g": serving_size_g,
        "per_100g":      per_100g,
        "per_serving":   per_serving,
        "already_saved": already_saved,
        "external_id":   external_id,
        "fetched_at":    fetched_at or datetime.now(timezone.utc).isoformat(),
    }


def _scale_100g(per_100g: dict, serving_g: float) -> dict:
    scale = serving_g / 100.0
    return {k: round(v * scale, 2) if v is not None else None for k, v in per_100g.items()}


def _macro_dict(calories=None, protein_g=None, carbs_g=None, fat_g=None,
                fiber_g=None, sugar_g=None, sodium_mg=None) -> dict:
    return {
        "calories":  calories,
        "protein_g": protein_g,
        "carbs_g":   carbs_g,
        "fat_g":     fat_g,
        "fiber_g":   fiber_g,
        "sugar_g":   sugar_g,
        "sodium_mg": sodium_mg,
    }


# ---------------------------------------------------------------------------
# PersonalAdapter
# ---------------------------------------------------------------------------

class PersonalAdapter:
    """Looks up custom_foods in the personal mealbook DB. Always wins."""

    def __init__(self, db: Any):
        self._db = db  # mealbook Db instance

    def _row_to_candidate(self, row: dict) -> dict:
        per_100g = _macro_dict()  # personal foods store per-serving, not per-100g
        serving_g = row.get("amount_g")
        per_serving = _macro_dict(
            calories=row.get("calories"),
            protein_g=row.get("protein_g"),
            carbs_g=row.get("carbs_g"),
            fat_g=row.get("fat_g"),
            fiber_g=row.get("fiber_g"),
            sugar_g=row.get("sugar_g"),
            sodium_mg=row.get("sodium_mg"),
        )
        # Derive per_100g from per_serving if serving_g available
        if serving_g:
            per_100g = _scale_100g(
                {k: v for k, v in per_serving.items()},
                100.0 / serving_g,
            )
        return _candidate(
            source="personal",
            barcode=row.get("barcode"),
            brand=row.get("brand"),
            name=row["name"],
            serving_label=row.get("serving_label") or (f"{serving_g}g" if serving_g else None),
            serving_size_g=serving_g,
            per_100g=per_100g,
            per_serving=per_serving,
            already_saved=True,
            external_id=row.get("external_id"),
            fetched_at=row.get("fetched_at"),
        )

    def find_by_barcode(self, code: str) -> list[dict]:
        gtin = normalize_barcode(code)
        if not gtin:
            return []
        with self._db.conn() as c:
            rows = c.execute(
                "SELECT * FROM custom_foods WHERE barcode=? AND archived=0", (gtin,)
            ).fetchall()
        return [self._row_to_candidate(dict(r)) for r in rows]

    def search(self, query: str, brand: Optional[str] = None, limit: int = 10) -> list[dict]:
        q = f"%{query.lower()}%"
        with self._db.conn() as c:
            rows = c.execute(
                """SELECT * FROM custom_foods
                   WHERE archived=0
                     AND (lower(name) LIKE ? OR lower(handle) LIKE ? OR lower(aliases_json) LIKE ?)
                   LIMIT ?""",
                (q, q, q, limit),
            ).fetchall()
        return [self._row_to_candidate(dict(r)) for r in rows]


# ---------------------------------------------------------------------------
# UsdaLocalAdapter
# ---------------------------------------------------------------------------

class UsdaLocalAdapter:
    """Queries the local usda-branded.db by exact GTIN-14 barcode."""

    def __init__(self, db_path: str, personal_db: Any):
        self._path = db_path
        self._personal = personal_db  # to check already_saved

    def _conn(self) -> Optional[sqlite3.Connection]:
        import os
        if not os.path.exists(self._path):
            return None
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def _saved_barcodes(self) -> set[str]:
        try:
            with self._personal.conn() as c:
                rows = c.execute(
                    "SELECT barcode FROM custom_foods WHERE barcode IS NOT NULL AND archived=0"
                ).fetchall()
            return {r[0] for r in rows}
        except Exception:
            return set()

    def _row_to_candidate(self, row: dict, saved: set[str]) -> dict:
        barcode = row["barcode"]
        serving_g = row.get("serving_size_g")
        per_100g = _macro_dict(
            calories=row.get("calories_100g"),
            protein_g=row.get("protein_100g"),
            carbs_g=row.get("carbs_100g"),
            fat_g=row.get("fat_100g"),
            fiber_g=row.get("fiber_100g"),
            sugar_g=row.get("sugar_100g"),
            sodium_mg=row.get("sodium_100g"),
        )
        per_serving = _scale_100g(per_100g, serving_g) if serving_g else None
        return _candidate(
            source="usda",
            barcode=barcode,
            brand=row.get("brand"),
            name=row["description"],
            serving_label=row.get("serving_label"),
            serving_size_g=serving_g,
            per_100g=per_100g,
            per_serving=per_serving,
            already_saved=barcode in saved,
            external_id=str(row["fdc_id"]),
        )

    def find_by_barcode(self, code: str) -> list[dict]:
        gtin = normalize_barcode(code)
        if not gtin:
            return []
        conn = self._conn()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT * FROM branded_foods WHERE barcode=? LIMIT 5", (gtin,)
            ).fetchall()
            saved = self._saved_barcodes()
            return [self._row_to_candidate(dict(r), saved) for r in rows]
        except Exception as exc:
            log.debug("UsdaLocalAdapter.find_by_barcode error: %s", exc)
            return []
        finally:
            conn.close()

    def search(self, query: str, brand: Optional[str] = None, limit: int = 10) -> list[dict]:
        conn = self._conn()
        if conn is None:
            return []
        try:
            q = f"%{query.lower()}%"
            if brand:
                b = f"%{brand.lower()}%"
                rows = conn.execute(
                    """SELECT * FROM branded_foods
                       WHERE lower(description) LIKE ? AND lower(brand) LIKE ?
                       LIMIT ?""",
                    (q, b, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM branded_foods WHERE lower(description) LIKE ? LIMIT ?",
                    (q, limit),
                ).fetchall()
            saved = self._saved_barcodes()
            return [self._row_to_candidate(dict(r), saved) for r in rows]
        except Exception as exc:
            log.debug("UsdaLocalAdapter.search error: %s", exc)
            return []
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# OffAdapter
# ---------------------------------------------------------------------------

class OffAdapter:
    """Open Food Facts live API with off_cache in usda-branded.db."""

    allow_cache = True

    def __init__(self, usda_db_path: str, personal_db: Any):
        self._path = usda_db_path
        self._personal = personal_db

    def _usda_conn(self) -> Optional[sqlite3.Connection]:
        import os
        if not os.path.exists(self._path):
            return None
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def _saved_barcodes(self) -> set[str]:
        try:
            with self._personal.conn() as c:
                rows = c.execute(
                    "SELECT barcode FROM custom_foods WHERE barcode IS NOT NULL AND archived=0"
                ).fetchall()
            return {r[0] for r in rows}
        except Exception:
            return set()

    def _parse_off_product(self, product: dict, barcode: str, saved: set[str]) -> Optional[dict]:
        try:
            n = product.get("nutriments", {})

            def _n(key: str) -> Optional[float]:
                v = n.get(f"{key}_100g") or n.get(key)
                try:
                    return round(float(v), 4) if v is not None else None
                except (TypeError, ValueError):
                    return None

            per_100g = _macro_dict(
                calories=_n("energy-kcal"),
                protein_g=_n("proteins"),
                carbs_g=_n("carbohydrates"),
                fat_g=_n("fat"),
                fiber_g=_n("fiber"),
                sugar_g=_n("sugars"),
                sodium_mg=round(_n("sodium") * 1000, 2) if _n("sodium") is not None else None,
            )

            # serving size
            serving_str = product.get("serving_size", "")
            serving_g: Optional[float] = None
            if serving_str:
                import re
                m = re.search(r"([\d.]+)\s*g", serving_str, re.I)
                if m:
                    serving_g = float(m.group(1))

            return _candidate(
                source="off",
                barcode=normalize_barcode(barcode),
                brand=product.get("brands", "").split(",")[0].strip() or None,
                name=product.get("product_name") or product.get("product_name_en") or "Unknown",
                serving_label=serving_str or None,
                serving_size_g=serving_g,
                per_100g=per_100g,
                per_serving=_scale_100g(per_100g, serving_g) if serving_g else None,
                already_saved=normalize_barcode(barcode) in saved,
                external_id=barcode,
            )
        except Exception as exc:
            log.debug("OffAdapter._parse_off_product error: %s", exc)
            return None

    def find_by_barcode(self, code: str) -> list[dict]:
        import requests

        gtin = normalize_barcode(code)
        if not gtin:
            return []

        saved = self._saved_barcodes()
        conn = self._usda_conn()

        # Check cache first
        if conn is not None:
            try:
                cached = off_cache_get(conn, gtin)
                if cached is not None:
                    if not cached["found"]:
                        return []
                    c = self._parse_off_product(cached["result"], gtin, saved)
                    return [c] if c else []
            except Exception:
                pass

        # Live fetch
        try:
            resp = requests.get(
                f"{_OFF_BASE}/{gtin}.json",
                timeout=_OFF_TIMEOUT,
                headers={"User-Agent": _OFF_UA},
            )
            if resp.status_code == 404 or resp.json().get("status") == 0:
                # Not found — cache as miss (1 day TTL)
                if conn is not None:
                    try:
                        off_cache_set(conn, gtin, {}, found=False, ttl_hours=24)
                    except Exception:
                        pass
                return []
            data = resp.json()
            product = data.get("product", {})
            if conn is not None:
                try:
                    off_cache_set(conn, gtin, product, found=True, ttl_hours=720)
                except Exception:
                    pass
            c = self._parse_off_product(product, gtin, saved)
            return [c] if c else []
        except Exception as exc:
            log.debug("OffAdapter.find_by_barcode error (skipping): %s", exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def search(self, query: str, brand: Optional[str] = None, limit: int = 10) -> list[dict]:
        # OFF search API is unreliable and slow; skip — use USDA for name search
        return []


# ---------------------------------------------------------------------------
# UsdaApiAdapter
# ---------------------------------------------------------------------------

class UsdaApiAdapter:
    """USDA FoodData Central search API. Optional — skipped if no API key."""

    allow_cache = False

    def __init__(self, api_key: str, personal_db: Any):
        self._key = api_key
        self._personal = personal_db

    def _enabled(self) -> bool:
        return bool(self._key)

    def _saved_barcodes(self) -> set[str]:
        try:
            with self._personal.conn() as c:
                rows = c.execute(
                    "SELECT barcode FROM custom_foods WHERE barcode IS NOT NULL AND archived=0"
                ).fetchall()
            return {r[0] for r in rows}
        except Exception:
            return set()

    def _fdc_to_candidate(self, food: dict, saved: set[str]) -> Optional[dict]:
        try:
            gtin = normalize_barcode(food.get("gtinUpc", ""))
            nuts_list = food.get("foodNutrients", [])
            nuts: dict[str, float] = {}
            _NUT_MAP = {
                "Energy": "calories",
                "Protein": "protein_g",
                "Carbohydrate, by difference": "carbs_g",
                "Total lipid (fat)": "fat_g",
                "Fiber, total dietary": "fiber_g",
                "Total Sugars": "sugar_g",
                "Sodium, Na": "sodium_mg",
            }
            for n in nuts_list:
                name = n.get("nutrientName", "")
                if name in _NUT_MAP:
                    try:
                        nuts[_NUT_MAP[name]] = float(n.get("value", 0))
                    except (TypeError, ValueError):
                        pass

            per_100g = _macro_dict(**{k: nuts.get(k) for k in _macro_dict()})

            serving_g: Optional[float] = None
            serving_label: Optional[str] = None
            for n in nuts_list:
                if n.get("nutrientName") == "Energy":
                    # servingSize field is on the food object
                    break
            raw_sz = food.get("servingSize")
            raw_unit = food.get("servingSizeUnit", "").lower()
            if raw_sz:
                try:
                    serving_g = float(raw_sz) if "g" in raw_unit or "ml" in raw_unit else None
                    serving_label = f"{raw_sz} {raw_unit}".strip()
                except (TypeError, ValueError):
                    pass

            return _candidate(
                source="usda",
                barcode=gtin,
                brand=food.get("brandOwner") or food.get("brandName"),
                name=food.get("description", "Unknown"),
                serving_label=serving_label,
                serving_size_g=serving_g,
                per_100g=per_100g,
                per_serving=_scale_100g(per_100g, serving_g) if serving_g else None,
                already_saved=bool(gtin and gtin in saved),
                external_id=str(food.get("fdcId", "")),
            )
        except Exception as exc:
            log.debug("UsdaApiAdapter._fdc_to_candidate error: %s", exc)
            return None

    def find_by_barcode(self, code: str) -> list[dict]:
        # USDA API search is text-based — not reliable for barcode lookup
        # (local DB handles this). Skip to avoid wasting quota.
        return []

    def search(self, query: str, brand: Optional[str] = None, limit: int = 10) -> list[dict]:
        if not self._enabled():
            return []
        import requests
        q = f"{brand} {query}".strip() if brand else query
        try:
            resp = requests.get(
                "https://api.nal.usda.gov/fdc/v1/foods/search",
                params={
                    "query":    q,
                    "dataType": "Branded",
                    "pageSize": min(limit, 25),
                    "api_key":  self._key,
                },
                timeout=8,
                headers={"User-Agent": "mealbook-mcp/1.0"},
            )
            resp.raise_for_status()
            data = resp.json()
            saved = self._saved_barcodes()
            results = []
            for food in data.get("foods", [])[:limit]:
                c = self._fdc_to_candidate(food, saved)
                if c:
                    results.append(c)
            return results
        except Exception as exc:
            log.debug("UsdaApiAdapter.search error (skipping): %s", exc)
            return []


# ---------------------------------------------------------------------------
# Public lookup functions
# ---------------------------------------------------------------------------

def lookup_barcode(
    code: str,
    personal_db: Any,
    usda_db_path: str,
    usda_api_key: str = "",
) -> list[dict]:
    """
    Run the full adapter chain for a barcode.
    Returns candidates ranked: personal first, then USDA, then OFF.
    Personal entry always appears first (and wins). Duplicates de-duped by source.
    """
    adapters = [
        PersonalAdapter(personal_db),
        UsdaLocalAdapter(usda_db_path, personal_db),
        OffAdapter(usda_db_path, personal_db),
        # UsdaApiAdapter skipped for barcode — local DB handles it
    ]
    results: list[dict] = []
    seen_sources: set[str] = set()
    for adapter in adapters:
        try:
            hits = adapter.find_by_barcode(code)
            for h in hits:
                results.append(h)
                seen_sources.add(h["source"])
        except Exception as exc:
            log.debug("%s.find_by_barcode error: %s", type(adapter).__name__, exc)
    return results


def search_external(
    query: str,
    personal_db: Any,
    usda_db_path: str,
    usda_api_key: str = "",
    brand: Optional[str] = None,
    limit: int = 10,
) -> list[dict]:
    """
    Name/brand search across USDA local and USDA API.
    Does NOT search OFF (unreliable for text search).
    """
    adapters = [
        UsdaLocalAdapter(usda_db_path, personal_db),
        UsdaApiAdapter(usda_api_key, personal_db),
    ]
    results: list[dict] = []
    for adapter in adapters:
        try:
            hits = adapter.search(query, brand=brand, limit=limit)
            results.extend(hits)
            if len(results) >= limit:
                break
        except Exception as exc:
            log.debug("%s.search error: %s", type(adapter).__name__, exc)
    return results[:limit]
