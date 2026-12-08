#!/usr/bin/env python3
"""
cookbook_migrate.py — Migrate cookbook.db to multi-user layout.

Run via:
  docker exec cookbook python3 /tmp/cookbook_migrate.py

Layout after migration:
  /data/auth.db                      — merged oauth tables (shared with liftbook)
  /data/shared/cookbook.db           — recipes (SHARED_OPEN)
  /data/users/29680216/cookbook.db   — Kevin's cook_log, favorites
  /data/cookbook.db                  — UNCHANGED (rollback)
"""

import json
import os
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone

OWNER_USER_ID = 29680216
DATA_ROOT = "/data"
OLD_DB = f"{DATA_ROOT}/cookbook.db"
AUTH_DB = f"{DATA_ROOT}/auth.db"
SHARED_DB = f"{DATA_ROOT}/shared/cookbook.db"
USER_DIR = f"{DATA_ROOT}/users/{OWNER_USER_ID}"
USER_DB = f"{USER_DIR}/cookbook.db"
BACKUP = f"{DATA_ROOT}/backups/cookbook-pre-multiuser-20261208T010000Z.db"


def now():
    return datetime.now(timezone.utc).isoformat()


def dict_factory(cursor, row):
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def open_db(path, readonly=False):
    uri = f"file:{path}{'?mode=ro' if readonly else ''}"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = dict_factory
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def step(msg):
    print(f"\n>>> {msg}")


def check(cond, msg):
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    print(f"    OK: {msg}")


# ---------------------------------------------------------------------------
# 1. Verify source DB exists and is accessible
# ---------------------------------------------------------------------------
step("Verifying source DB")
check(os.path.exists(OLD_DB), f"{OLD_DB} exists")

old = open_db(OLD_DB, readonly=True)
old_recipes = old.execute("SELECT * FROM recipes").fetchall()
old_cook_log = old.execute("SELECT * FROM cook_log").fetchall()
old_clients = old.execute("SELECT * FROM oauth_clients").fetchall()
old_tokens = old.execute("SELECT * FROM tokens").fetchall()
old_codes = old.execute("SELECT * FROM auth_codes").fetchall()
old_failures_rows = []
try:
    old_failures_rows = old.execute("SELECT * FROM auth_failures").fetchall()
except Exception:
    pass

print(f"    recipes: {len(old_recipes)}")
print(f"    cook_log: {len(old_cook_log)}")
print(f"    oauth_clients: {len(old_clients)}")
print(f"    tokens: {len(old_tokens)}")
print(f"    auth_codes: {len(old_codes)}")
old.close()

# ---------------------------------------------------------------------------
# 2. Create directory layout
# ---------------------------------------------------------------------------
step("Creating directories")
os.makedirs(f"{DATA_ROOT}/shared", exist_ok=True)
os.makedirs(USER_DIR, exist_ok=True)
print(f"    {DATA_ROOT}/shared/  created")
print(f"    {USER_DIR}/  created")

# ---------------------------------------------------------------------------
# 3. Create /data/shared/cookbook.db with SharedDb schema
# ---------------------------------------------------------------------------
step("Creating /data/shared/cookbook.db")
shared = open_db(SHARED_DB)
shared.executescript("""
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=OFF;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS recipes (
    id              TEXT PRIMARY KEY,
    handle          TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    description     TEXT,
    source_url      TEXT,
    source          TEXT,
    servings        TEXT,
    prep_time_min   INTEGER,
    cook_time_min   INTEGER,
    ingredients_json TEXT NOT NULL DEFAULT '[]',
    directions_json  TEXT NOT NULL DEFAULT '[]',
    tags_json        TEXT NOT NULL DEFAULT '[]',
    archived        INTEGER NOT NULL DEFAULT 0,
    created_by      INTEGER,
    updated_by      INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recipe_revisions (
    id          TEXT PRIMARY KEY,
    recipe_id   TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    changed_by  INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    action      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recipes_archived    ON recipes(archived);
CREATE INDEX IF NOT EXISTS idx_revisions_recipe    ON recipe_revisions(recipe_id);

CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts USING fts5(
    title, ingredients_text, tags_text,
    content='recipes', content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS recipes_ai AFTER INSERT ON recipes BEGIN
    INSERT INTO recipes_fts(rowid, title, ingredients_text, tags_text)
    VALUES (new.rowid, new.title, new.ingredients_json, new.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS recipes_ad AFTER DELETE ON recipes BEGIN
    INSERT INTO recipes_fts(recipes_fts, rowid, title, ingredients_text, tags_text)
    VALUES ('delete', old.rowid, old.title, old.ingredients_json, old.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS recipes_au AFTER UPDATE ON recipes BEGIN
    INSERT INTO recipes_fts(recipes_fts, rowid, title, ingredients_text, tags_text)
    VALUES ('delete', old.rowid, old.title, old.ingredients_json, old.tags_json);
    INSERT INTO recipes_fts(rowid, title, ingredients_text, tags_text)
    VALUES (new.rowid, new.title, new.ingredients_json, new.tags_json);
END;
""")
shared.execute("INSERT INTO schema_version (version) VALUES (1)")
shared.commit()
print("    schema created")

# ---------------------------------------------------------------------------
# 4. Copy 23 recipes into shared DB
# ---------------------------------------------------------------------------
step("Copying recipes to shared DB")
old = open_db(OLD_DB, readonly=True)
old_recipes = old.execute("SELECT * FROM recipes").fetchall()
favorites_recipe_ids = set()

for r in old_recipes:
    if r.get("favorite", 0):
        favorites_recipe_ids.add(r["id"])

    shared.execute(
        """
        INSERT OR IGNORE INTO recipes
          (id, handle, title, aliases_json, description, source_url, source, servings,
           prep_time_min, cook_time_min, ingredients_json, directions_json,
           tags_json, archived, created_by, updated_by, created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            r["id"], r["handle"], r["title"],
            r.get("aliases_json", "[]"),
            r.get("description"), r.get("source_url"), r.get("source"),
            r.get("servings"),
            r.get("prep_time_min"), r.get("cook_time_min"),
            r.get("ingredients_json", "[]"),
            r.get("directions_json", "[]"),
            r.get("tags_json", "[]"),
            r.get("archived", 0),
            OWNER_USER_ID,  # created_by
            OWNER_USER_ID,  # updated_by
            r["created_at"], r["updated_at"],
        ),
    )

shared.commit()
shared_count = shared.execute("SELECT COUNT(*) as cnt FROM recipes").fetchone()["cnt"]
print(f"    recipes copied: {shared_count}")
check(shared_count == len(old_recipes), f"all {len(old_recipes)} recipes migrated")

# ---------------------------------------------------------------------------
# 5. Create /data/users/29680216/cookbook.db (private overlay)
# ---------------------------------------------------------------------------
step("Creating private overlay DB")
user = open_db(USER_DB)
user.executescript("""
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=OFF;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS cook_log (
    id          TEXT PRIMARY KEY,
    recipe_id   TEXT NOT NULL,
    recipe_title TEXT,
    cooked_at   TEXT NOT NULL,
    rating      INTEGER,
    notes       TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS favorites (
    recipe_id   TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cook_log_recipe ON cook_log(recipe_id);
CREATE INDEX IF NOT EXISTS idx_cook_log_date   ON cook_log(cooked_at);
""")
user.execute("INSERT INTO schema_version (version) VALUES (1)")
user.commit()
print("    schema created")

# Copy cook_log entries (may be 0)
old_cook_log = old.execute("SELECT * FROM cook_log").fetchall()
for entry in old_cook_log:
    # Look up recipe title from shared
    title_row = shared.execute("SELECT title FROM recipes WHERE id=?", (entry["recipe_id"],)).fetchone()
    recipe_title = title_row["title"] if title_row else None
    user.execute(
        """
        INSERT OR IGNORE INTO cook_log (id, recipe_id, recipe_title, cooked_at, rating, notes, created_at)
        VALUES (?,?,?,?,?,?,?)
        """,
        (
            entry["id"], entry["recipe_id"], recipe_title,
            entry["cooked_at"], entry.get("rating"), entry.get("notes"),
            entry["created_at"],
        ),
    )

# Copy favorites from old recipe.favorite=1
for rid in favorites_recipe_ids:
    user.execute(
        "INSERT OR IGNORE INTO favorites (recipe_id, created_at) VALUES (?,?)",
        (rid, now()),
    )

user.commit()
cook_log_count = user.execute("SELECT COUNT(*) as cnt FROM cook_log").fetchone()["cnt"]
fav_count = user.execute("SELECT COUNT(*) as cnt FROM favorites").fetchone()["cnt"]
print(f"    cook_log copied: {cook_log_count}")
print(f"    favorites migrated: {fav_count} (from recipe.favorite=1)")

# ---------------------------------------------------------------------------
# 6. Merge oauth tables into /data/auth.db
# ---------------------------------------------------------------------------
step("Merging oauth tables into auth.db")
auth_exists = os.path.exists(AUTH_DB)
print(f"    auth.db exists: {auth_exists}")

auth = open_db(AUTH_DB)

if not auth_exists:
    # Create from scratch with COMMON_SCHEMA_SQL tables
    auth.executescript("""
    PRAGMA journal_mode=WAL;
    PRAGMA foreign_keys=OFF;

    CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

    CREATE TABLE IF NOT EXISTS api_usage (
        month   TEXT NOT NULL, sku TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (month, sku)
    );
    CREATE TABLE IF NOT EXISTS api_usage_daily (
        date    TEXT NOT NULL, sku TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (date, sku)
    );
    CREATE TABLE IF NOT EXISTS result_cache (
        cache_key TEXT PRIMARY KEY, result_json TEXT NOT NULL,
        cached_at TEXT NOT NULL, expires_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id TEXT PRIMARY KEY, client_secret_hash TEXT,
        redirect_uris_json TEXT NOT NULL, client_name TEXT, registered_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS auth_codes (
        code TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL, scope TEXT, expires_at TEXT NOT NULL,
        used INTEGER NOT NULL DEFAULT 0, user_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS tokens (
        token_hash TEXT PRIMARY KEY, token_type TEXT NOT NULL,
        client_id TEXT NOT NULL, scope TEXT, expires_at TEXT NOT NULL,
        refresh_token_hash TEXT, access_token_hash TEXT,
        revoked INTEGER NOT NULL DEFAULT 0, user_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS auth_failures (
        ip TEXT NOT NULL, failed_at TEXT NOT NULL, endpoint TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cap_warnings_sent (
        month TEXT NOT NULL, sku TEXT NOT NULL, PRIMARY KEY (month, sku)
    );
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, github_login TEXT NOT NULL, fetched_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_result_cache_expires ON result_cache(expires_at);
    CREATE INDEX IF NOT EXISTS idx_tokens_expires       ON tokens(expires_at);
    CREATE INDEX IF NOT EXISTS idx_codes_expires        ON auth_codes(expires_at);
    CREATE INDEX IF NOT EXISTS idx_failures_ip          ON auth_failures(ip, failed_at);
    """)
    auth.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (1)")
    auth.commit()
    print("    created fresh auth.db")
else:
    # Ensure tables exist (safe to run IF NOT EXISTS)
    auth.executescript("""
    CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id TEXT PRIMARY KEY, client_secret_hash TEXT,
        redirect_uris_json TEXT NOT NULL, client_name TEXT, registered_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS auth_codes (
        code TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL, scope TEXT, expires_at TEXT NOT NULL,
        used INTEGER NOT NULL DEFAULT 0, user_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS tokens (
        token_hash TEXT PRIMARY KEY, token_type TEXT NOT NULL,
        client_id TEXT NOT NULL, scope TEXT, expires_at TEXT NOT NULL,
        refresh_token_hash TEXT, access_token_hash TEXT,
        revoked INTEGER NOT NULL DEFAULT 0, user_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS auth_failures (
        ip TEXT NOT NULL, failed_at TEXT NOT NULL, endpoint TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, github_login TEXT NOT NULL, fetched_at TEXT NOT NULL
    );
    """)
    auth.commit()

# INSERT OR IGNORE oauth_clients
inserted_clients = 0
for row in old_clients:
    cur = auth.execute(
        "INSERT OR IGNORE INTO oauth_clients (client_id, client_secret_hash, redirect_uris_json, client_name, registered_at) VALUES (?,?,?,?,?)",
        (row["client_id"], row.get("client_secret_hash"), row.get("redirect_uris_json", "[]"),
         row.get("client_name"), row["registered_at"]),
    )
    if cur.rowcount:
        inserted_clients += 1

# INSERT OR IGNORE tokens (backfill user_id=OWNER_USER_ID on NULL rows)
inserted_tokens = 0
for row in old_tokens:
    uid = row.get("user_id") or OWNER_USER_ID
    cur = auth.execute(
        """INSERT OR IGNORE INTO tokens
           (token_hash, token_type, client_id, scope, expires_at,
            refresh_token_hash, access_token_hash, revoked, user_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (row["token_hash"], row["token_type"], row["client_id"],
         row.get("scope"), row["expires_at"],
         row.get("refresh_token_hash"), row.get("access_token_hash"),
         row.get("revoked", 0), uid),
    )
    if cur.rowcount:
        inserted_tokens += 1

# INSERT OR IGNORE auth_codes (backfill user_id)
inserted_codes = 0
for row in old_codes:
    uid = row.get("user_id") or OWNER_USER_ID
    cur = auth.execute(
        """INSERT OR IGNORE INTO auth_codes
           (code, client_id, redirect_uri, code_challenge, scope, expires_at, used, user_id)
           VALUES (?,?,?,?,?,?,?,?)""",
        (row["code"], row["client_id"], row["redirect_uri"],
         row["code_challenge"], row.get("scope"), row["expires_at"],
         row.get("used", 0), uid),
    )
    if cur.rowcount:
        inserted_codes += 1

# INSERT OR IGNORE auth_failures
inserted_failures = 0
for row in old_failures_rows:
    cur = auth.execute(
        "INSERT OR IGNORE INTO auth_failures (ip, failed_at, endpoint) VALUES (?,?,?)",
        (row["ip"], row["failed_at"], row.get("endpoint", "")),
    )
    if cur.rowcount:
        inserted_failures += 1

auth.commit()
print(f"    oauth_clients inserted: {inserted_clients} (of {len(old_clients)})")
print(f"    tokens inserted: {inserted_tokens} (of {len(old_tokens)})")
print(f"    auth_codes inserted: {inserted_codes} (of {len(old_codes)})")
print(f"    auth_failures inserted: {inserted_failures}")

old.close()

# ---------------------------------------------------------------------------
# 7. Verify counts
# ---------------------------------------------------------------------------
step("Verifying final counts")
shared_final = shared.execute("SELECT COUNT(*) as cnt FROM recipes").fetchone()["cnt"]
fts_final = shared.execute("SELECT COUNT(*) as cnt FROM recipes_fts").fetchone()["cnt"]
user_cl = user.execute("SELECT COUNT(*) as cnt FROM cook_log").fetchone()["cnt"]
user_fav = user.execute("SELECT COUNT(*) as cnt FROM favorites").fetchone()["cnt"]

check(shared_final == 23, f"shared cookbook.db has 23 recipes (got {shared_final})")
print(f"    shared/cookbook.db: recipes={shared_final}, fts={fts_final}")
print(f"    users/{OWNER_USER_ID}/cookbook.db: cook_log={user_cl}, favorites={user_fav}")

shared.close()
user.close()
auth.close()

# ---------------------------------------------------------------------------
# 8. Done
# ---------------------------------------------------------------------------
print("\n" + "=" * 60)
print("Migration complete.")
print(f"  Rollback: {BACKUP}")
print(f"  Shared DB: {SHARED_DB}  (recipes={shared_final})")
print(f"  User DB:   {USER_DB}    (cook_log={user_cl}, favorites={user_fav})")
print("=" * 60)
