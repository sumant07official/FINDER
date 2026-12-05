"""SQLite storage. One file, no server needed. WAL mode allows the API and the
background workers to read/write at the same time."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS search_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT,
    status          TEXT NOT NULL DEFAULT 'queued',   -- queued|running|completed|partial|failed|cancelled
    providers       TEXT NOT NULL,                     -- JSON list
    created_at      TEXT NOT NULL,
    started_at      TEXT,
    finished_at     TEXT,
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stats           TEXT NOT NULL DEFAULT '{}',        -- JSON counters
    warnings        TEXT NOT NULL DEFAULT '[]',        -- JSON list of coverage/limit notes
    error           TEXT
);

CREATE TABLE IF NOT EXISTS search_locations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES search_jobs(id) ON DELETE CASCADE,
    country     TEXT NOT NULL DEFAULT 'India',
    state       TEXT,
    district    TEXT,
    city        TEXT,
    locality    TEXT,
    label       TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    radius_km   REAL NOT NULL,                 -- 0 when mode='area'
    mode        TEXT NOT NULL DEFAULT 'radius' -- radius | area (whole state/district/city)
);

CREATE TABLE IF NOT EXISTS search_keywords (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id   INTEGER NOT NULL REFERENCES search_jobs(id) ON DELETE CASCADE,
    keyword  TEXT NOT NULL
);

-- One unit of work = one (location, keyword, provider). Enables progress + resume.
CREATE TABLE IF NOT EXISTS search_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL REFERENCES search_jobs(id) ON DELETE CASCADE,
    location_id  INTEGER NOT NULL REFERENCES search_locations(id) ON DELETE CASCADE,
    keyword_id   INTEGER NOT NULL REFERENCES search_keywords(id) ON DELETE CASCADE,
    provider     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',   -- pending|running|done|failed
    attempts     INTEGER NOT NULL DEFAULT 0,
    raw_count    INTEGER NOT NULL DEFAULT 0,   -- records returned by the provider
    inside_count INTEGER NOT NULL DEFAULT 0,   -- inside the radius
    outside_count INTEGER NOT NULL DEFAULT 0,  -- dropped: outside the radius
    merged_count INTEGER NOT NULL DEFAULT 0,   -- matched an existing business (duplicate)
    requests     INTEGER NOT NULL DEFAULT 0,
    note         TEXT,
    error        TEXT,
    updated_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_tasks_job ON search_tasks(job_id, status);

CREATE TABLE IF NOT EXISTS businesses (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT NOT NULL,
    name_norm          TEXT NOT NULL,
    brand              TEXT,
    full_address       TEXT,
    phone              TEXT,
    phone_norm         TEXT,
    website            TEXT,
    website_domain     TEXT,
    food_category      TEXT,
    cuisine            TEXT,
    opening_hours      TEXT,
    city_locality      TEXT,
    state              TEXT,
    postcode           TEXT,
    lat                REAL NOT NULL,
    lon                REAL NOT NULL,
    osm_id             TEXT,
    osm_url            TEXT,
    zomato_url         TEXT,
    zomato_status      TEXT,
    price_range        TEXT,
    rating             REAL,
    rating_count       INTEGER,
    field_sources      TEXT NOT NULL DEFAULT '{}',  -- JSON: field -> provider it came from
    primary_source     TEXT NOT NULL,
    first_seen_at      TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_biz_latlon ON businesses(lat, lon);
CREATE INDEX IF NOT EXISTS ix_biz_phone ON businesses(phone_norm);
CREATE INDEX IF NOT EXISTS ix_biz_domain ON businesses(website_domain);
CREATE INDEX IF NOT EXISTS ix_biz_name ON businesses(name_norm);
CREATE UNIQUE INDEX IF NOT EXISTS ux_biz_osm ON businesses(osm_id) WHERE osm_id IS NOT NULL;

-- Every original record from every provider, linked to the merged business.
CREATE TABLE IF NOT EXISTS business_sources (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id   INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    provider      TEXT NOT NULL,             -- osm | google_places
    provider_id   TEXT NOT NULL,             -- node/123, ChIJ...
    source_url    TEXT,
    raw_json      TEXT NOT NULL,             -- original payload, untouched
    attribution   TEXT,
    extracted_at  TEXT NOT NULL,
    match_method  TEXT,                      -- how it was linked: new|provider_id|phone|domain|name_geo
    UNIQUE(provider, provider_id)
);
CREATE INDEX IF NOT EXISTS ix_src_biz ON business_sources(business_id);

CREATE TABLE IF NOT EXISTS business_source_tags (
    source_id  INTEGER NOT NULL REFERENCES business_sources(id) ON DELETE CASCADE,
    key        TEXT NOT NULL,
    value      TEXT,
    PRIMARY KEY (source_id, key)
);
CREATE INDEX IF NOT EXISTS ix_tags_kv ON business_source_tags(key, value);

CREATE TABLE IF NOT EXISTS search_results (
    job_id        INTEGER NOT NULL REFERENCES search_jobs(id) ON DELETE CASCADE,
    business_id   INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    location_id   INTEGER NOT NULL REFERENCES search_locations(id) ON DELETE CASCADE,
    keyword       TEXT NOT NULL,
    provider      TEXT NOT NULL,
    distance_km   REAL NOT NULL,
    found_at      TEXT NOT NULL,
    PRIMARY KEY (job_id, business_id, location_id, keyword, provider)
);
CREATE INDEX IF NOT EXISTS ix_results_biz ON search_results(business_id);

CREATE TABLE IF NOT EXISTS export_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    filename    TEXT NOT NULL,
    filters     TEXT NOT NULL,
    row_count   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS saved_locations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    state       TEXT, district TEXT, city TEXT, locality TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    radius_km   REAL NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS geo_cache (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""

_local = threading.local()
_init_lock = threading.Lock()
_initialised: set[str] = set()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # Safe with WAL (no corruption on crash); avoids a slow disk flush on every commit.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(path: Path | None = None) -> None:
    path = path or settings.db_path
    with _init_lock:
        conn = _connect(path)
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
        conn.close()
        _initialised.add(str(path))


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns/tables introduced after a database was first created."""
    # Phone numbers in their own indexed table: duplicate checks by phone become a direct lookup.
    conn.execute("CREATE TABLE IF NOT EXISTS business_phones (phone TEXT NOT NULL, business_id INTEGER NOT NULL"
                 " REFERENCES businesses(id) ON DELETE CASCADE, PRIMARY KEY (phone, business_id))")
    if conn.execute("SELECT 1 FROM business_phones LIMIT 1").fetchone() is None:
        rows = conn.execute("SELECT id, phone_norm FROM businesses WHERE phone_norm IS NOT NULL").fetchall()
        conn.executemany("INSERT OR IGNORE INTO business_phones(phone, business_id) VALUES (?,?)",
                         [(p, r[0]) for r in rows for p in r[1].split(",") if p])
    cols = {r[1] for r in conn.execute("PRAGMA table_info(search_locations)")}
    if "mode" not in cols:
        conn.execute("ALTER TABLE search_locations ADD COLUMN mode TEXT NOT NULL DEFAULT 'radius'")


def get_conn() -> sqlite3.Connection:
    """One connection per thread, re-created if the DB path changed (tests)."""
    path = str(settings.db_path)
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", None) != path:
        if path not in _initialised:
            init_db(Path(path))
        conn = _connect(Path(path))
        _local.conn, _local.path = conn, path
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def loads(s, default=None):
    if s is None:
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def cache_get(key: str):
    row = get_conn().execute("SELECT value FROM geo_cache WHERE key=?", (key,)).fetchone()
    return loads(row["value"]) if row else None


def cache_set(key: str, value) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO geo_cache(key, value, created_at) VALUES (?,?,?)",
        (key, dumps(value), now_iso()),
    )
    conn.commit()
