"""Overture Maps Places (free, open data, no API key).

Overture publishes its Places theme as GeoParquet files in a public, read-only
cloud bucket. DuckDB reads only the parts of those files that overlap the
search rectangle, so nothing is uploaded and no account or key is needed.

Licence: CDLA-Permissive-2.0 / Apache-2.0 depending on the source (Meta,
Microsoft, Foursquare, ...). It contains no OpenStreetMap data.
https://docs.overturemaps.org/attribution/

Safety notes
- Read-only: we only SELECT from public files; nothing is written anywhere but
  our own SQLite database.
- The SQL is built from fixed text; user keywords and coordinates are passed as
  bound parameters, never pasted into the query.
- Low-confidence and permanently-closed places are dropped (configurable).
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime

from .. import db, http
from ..config import settings
from ..geo import BBox
import re

from ..keywords import keyword_regex
from ..normalize import Record, clean
from .osm import SearchOutcome

log = logging.getLogger("leads.overture")

FALLBACK_RELEASE = "2026-11-18.0"
STAC_CATALOG = "https://stac.overturemaps.org/catalog.json"
ATTRIBUTION = "© Overture Maps Foundation – Places (CDLA-Permissive-2.0 / Apache-2.0). Sources: {sources}"
INDIA_BBOX = BBox(south=6.5, west=68.0, north=37.6, east=97.5)
_lock = threading.Lock()  # one DuckDB scan at a time keeps memory and bandwidth modest


def available() -> tuple[bool, str]:
    if not settings.overture_enabled:
        return False, "disabled in .env (OVERTURE_ENABLED=0)"
    try:
        import duckdb  # noqa: F401
    except ImportError:
        return False, "Python package 'duckdb' is not installed (pip install -r requirements.txt)"
    return True, "ok"


def latest_release() -> str:
    """Latest release id from Overture's official STAC catalog, cached for a day."""
    if settings.overture_release and settings.overture_release != "auto":
        return settings.overture_release
    row = db.get_conn().execute("SELECT value, created_at FROM geo_cache WHERE key='overture:release'").fetchone()
    if row and (datetime.fromisoformat(db.now_iso()) - datetime.fromisoformat(row["created_at"])).days < 1:
        return db.loads(row["value"])
    try:
        rel = http.request("GET", STAC_CATALOG, limiter_key="overture-stac", min_interval=1, retries=1).json()["latest"]
        db.cache_set("overture:release", rel)
        return rel
    except Exception as exc:  # noqa: BLE001 - catalog down: use the last known good release
        log.warning("could not read Overture release catalog (%s); using %s", exc, FALLBACK_RELEASE)
        return db.loads(row["value"]) if row else FALLBACK_RELEASE


def remote_path(release: str | None = None) -> str:
    return f"s3://overturemaps-us-west-2/release/{release or latest_release()}/theme=places/type=place/*"


# ------------------------------------------------------------ local India copy (one-time download)
# Reading the cloud files for every search is slow for big areas (a state can take 10+ minutes).
# Downloading India's places once (~10-30 min) makes every later search take seconds.

def local_file():
    return settings.db_path.parent / "overture_india.parquet"


def _meta_file():
    return settings.db_path.parent / "overture_india.json"


_build = {"running": False, "progress": 0.0, "message": "", "error": None, "started": None}
_build_lock = threading.Lock()


def local_status() -> dict:
    f, m = local_file(), _meta_file()
    meta = {}
    if m.exists():
        try:
            meta = json.loads(m.read_text(encoding="utf-8"))
        except ValueError:
            meta = {}
    return {
        "exists": f.exists(),
        "size_mb": round(f.stat().st_size / 1e6, 1) if f.exists() else 0,
        "release": meta.get("release"), "rows": meta.get("rows"), "built_at": meta.get("built_at"),
        "building": _build["running"], "progress": round(_build["progress"], 1),
        "message": _build["message"], "error": _build["error"],
    }


def data_path() -> str:
    if settings.overture_path:  # explicit local files, e.g. for tests
        return settings.overture_path
    if local_file().exists():
        return str(local_file())
    return remote_path()


LOCAL_COPY = """
COPY (
  SELECT id, names, brand, taxonomy, basic_category, confidence, websites, socials, emails, phones,
         addresses, operating_status, sources, bbox
  FROM read_parquet('{src}', union_by_name = true)
  WHERE bbox.xmin BETWEEN {w} AND {e} AND bbox.ymin BETWEEN {s} AND {n}
    AND coalesce(addresses[1].country, 'XX') = 'IN'
    AND coalesce(operating_status, 'open') <> 'permanently_closed'
) TO '{dst}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 50000)
"""


def build_local(source: str | None = None, on_progress=None) -> dict:
    """Download every Indian place from Overture into data/overture_india.parquet.
    Writes to a temporary file first, so a failed or cancelled download never
    damages a copy you already have."""
    with _build_lock:
        if _build["running"]:
            raise RuntimeError("A download is already running.")
        _build.update(running=True, progress=0.0, message="Starting…", error=None, started=db.now_iso())
    release = None if source else latest_release()
    src = (source or remote_path(release)).replace("'", "")
    dst = local_file()
    tmp = dst.with_suffix(".parquet.part")
    dst.parent.mkdir(parents=True, exist_ok=True)
    b = INDIA_BBOX
    try:
        con = _connect(remote=source is None, cache_dir=dst.parent / "duckdb_tmp")
        done = threading.Event()

        def watch():
            while not done.wait(2):
                try:
                    pct = con.query_progress()
                except Exception:  # noqa: BLE001
                    pct = -1
                if pct >= 0:
                    _build["progress"] = pct
                    _build["message"] = f"Downloading Indian places from Overture… {pct:.0f}%"
                    if on_progress:
                        on_progress(pct)

        threading.Thread(target=watch, daemon=True).start()
        try:
            if tmp.exists():
                tmp.unlink()
            con.execute(LOCAL_COPY.format(src=src, dst=str(tmp).replace("'", ""),
                                          w=b.west, e=b.east, s=b.south, n=b.north))
            rows = con.execute(f"SELECT count(*) FROM read_parquet('{str(tmp).replace(chr(39), '')}')").fetchone()[0]
        finally:
            done.set()
            con.close()
        tmp.replace(dst)
        meta = {"release": release or "local-source", "rows": rows, "built_at": db.now_iso()}
        _meta_file().write_text(json.dumps(meta), encoding="utf-8")
        _build.update(progress=100.0, message=f"Done: {rows:,} Indian places saved.")
        return meta
    except Exception as exc:  # noqa: BLE001
        _build.update(error=str(exc)[:400], message="Download failed.")
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    finally:
        _build["running"] = False


def build_local_async() -> None:
    def run():
        try:
            build_local()
        except Exception:  # noqa: BLE001 - status already holds the error
            log.exception("Overture India download failed")
    threading.Thread(target=run, daemon=True, name="overture-download").start()


QUERY = """
SELECT id, names, brand, taxonomy, basic_category, confidence, websites, socials, emails, phones,
       addresses, operating_status, sources, bbox
FROM read_parquet('{path}', union_by_name = true)
WHERE bbox.xmin BETWEEN $west AND $east
  AND bbox.ymin BETWEEN $south AND $north
  AND coalesce(confidence, 1) >= $min_conf
  AND coalesce(operating_status, 'open') <> 'permanently_closed'
  AND coalesce(addresses[1].country, $missing_country) = 'IN'
  AND (
        regexp_matches(lower(coalesce(names.primary, '')), $rx)
     OR regexp_matches(lower(coalesce(brand.names.primary, '')), $rx)
     OR regexp_matches(lower(coalesce(taxonomy.primary, '')), $rx)
     OR regexp_matches(lower(coalesce(basic_category, '')), $rx)
     OR regexp_matches(lower(coalesce(array_to_string(taxonomy.hierarchy, ' '), '')), $rx)
  )
LIMIT {limit}
"""


def _connect(remote: bool | None = None, cache_dir=None):
    import duckdb

    if remote is None:
        remote = data_path().startswith("s3://")
    con = duckdb.connect(database=":memory:")
    con.execute("SET memory_limit='1GB'")
    con.execute("SET threads=4")
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory='{str(cache_dir).replace(chr(39), '')}'")
    con.execute("SET enable_progress_bar=true")
    con.execute("SET enable_progress_bar_print=false")
    if remote:
        con.execute("INSTALL httpfs")
        con.execute("LOAD httpfs")
        con.execute("SET s3_region='us-west-2'")
        con.execute("SET http_retries=5")
    return con


def _jsonable(v):
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    return v


def _flat_tags(row: dict) -> dict[str, str]:
    out = {}
    for k, v in row.items():
        if v is None:
            continue
        out[k] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return out


def to_record(row: dict) -> Record | None:
    row = _jsonable(row)
    name = clean((row.get("names") or {}).get("primary"))
    bb = row.get("bbox") or {}
    if not name or bb.get("xmin") is None:
        return None
    lat = (bb["ymin"] + bb["ymax"]) / 2
    lon = (bb["xmin"] + bb["xmax"]) / 2
    addr = (row.get("addresses") or [{}])[0] or {}
    parts = [clean(addr.get("freeform")), clean(addr.get("locality")), clean(addr.get("region"))]
    address = ", ".join(p for p in parts if p) or None
    if address and clean(addr.get("postcode")) and addr["postcode"] not in address:
        address += f" {addr['postcode']}"
    phones = [p for p in (row.get("phones") or []) if clean(p)]
    websites = [w for w in (row.get("websites") or []) if clean(w)]
    tax = row.get("taxonomy") or {}
    category = clean(tax.get("primary")) or clean(row.get("basic_category"))
    datasets = sorted({s.get("dataset") for s in (row.get("sources") or []) if s.get("dataset")})
    return Record(
        provider="overture",
        provider_id=row["id"],
        lat=lat,
        lon=lon,
        name=name,
        raw=row,
        tags=_flat_tags(row),
        source_url=None,  # Overture has no public per-place web page
        attribution=ATTRIBUTION.format(sources=", ".join(datasets) or "n/a"),
        brand=clean(((row.get("brand") or {}).get("names") or {}).get("primary")),
        full_address=address,
        phone="; ".join(phones) or None,
        website=websites[0] if websites else None,  # social pages stay in the source tags, not here
        food_category=f"overture:{category}" if category else None,
        city_locality=clean(addr.get("locality")),
        state=clean(addr.get("region")),
        postcode=clean(addr.get("postcode")),
    )


def _match_text(row: dict) -> str:
    tax = row.get("taxonomy") or {}
    brand = ((row.get("brand") or {}).get("names") or {}).get("primary")
    parts = [(row.get("names") or {}).get("primary"), brand, tax.get("primary"), row.get("basic_category"),
             " ".join(tax.get("hierarchy") or [])]
    return " ".join(p for p in parts if p).lower()


def search_multi(box: BBox, keywords: list[str], whole_india: bool = False) -> tuple[SearchOutcome, list[list[str]]]:
    """ONE scan of the area for all keywords together (much faster than one scan per keyword).
    Returns the records plus, for each record, which keywords it matched."""
    ok, why = available()
    if not ok:
        raise http.ProviderError(f"Overture unavailable: {why}", retryable=False)
    max_rows = settings.overture_max_rows
    path = data_path().replace("'", "")
    sql = QUERY.format(path=path, limit=max_rows + 1)
    patterns = {k: keyword_regex(k) for k in keywords}
    params = {
        "west": box.west, "east": box.east, "south": box.south, "north": box.north,
        "min_conf": settings.overture_min_confidence,
        "rx": "|".join(f"({p})" for p in patterns.values()),
        # Whole-India scans cover neighbouring countries too, so require an Indian address there;
        # smaller areas also keep places that simply have no address.
        "missing_country": "XX" if whole_india else "IN",
    }
    out = SearchOutcome(requests=1)
    cancel_fn = getattr(http.ctx, "cancelled", None)
    with _lock:
        http.check_cancel()
        try:
            con = _connect()
            done = threading.Event()

            def watch():  # stop the scan right away if the user cancels the job
                while not done.wait(1):
                    if cancel_fn is not None and cancel_fn():
                        con.interrupt()
                        return

            threading.Thread(target=watch, daemon=True).start()
            try:
                cur = con.execute(sql, params)
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            finally:
                done.set()
                con.close()
        except Exception as exc:  # noqa: BLE001 - network/IO errors from DuckDB
            http.check_cancel()  # an interrupted scan surfaces as Cancelled, not as a failure
            raise http.ProviderError(f"Overture read failed: {str(exc)[:300]}", retryable=True) from exc
    if len(rows) > max_rows:
        rows = rows[:max_rows]
        out.complete = False
        out.notes.append(f"Overture: more than {max_rows:,} matches in this area; only the first {max_rows:,} "
                         "were kept. Search smaller areas (or fewer keywords) to get the rest.")
    compiled = {k: re.compile(p, re.IGNORECASE) for k, p in patterns.items()}
    matched: list[list[str]] = []
    for r in rows:
        rec = to_record(r)
        if not rec:
            continue
        text = _match_text(_jsonable(r))
        kws = [k for k, rx in compiled.items() if rx.search(text)]
        if kws:
            out.records.append(rec)
            matched.append(kws)
    if path.startswith("s3://"):
        out.notes.append("Overture: read from the cloud. Download the India data once (Settings) to make "
                         "searches take seconds.")
    out.notes.append(
        f"Overture: places with confidence below {settings.overture_min_confidence} and permanently "
        "closed places are excluded; some listings come from older social-media pages."
    )
    return out, matched


def search_bbox(box: BBox, keyword: str) -> SearchOutcome:
    return search_multi(box, [keyword])[0]
