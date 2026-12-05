"""Save normalized records: duplicate detection + merge, keeping every original source.

Match order (first hit wins):
  1. same provider + provider ID          (exact)
  2. shared phone number   within 500 m
  3. same own-website domain within 500 m
  4. shared phone + similar name within 5 km (same shop listed twice / one number)
  5. similar name          within 150 m (very similar names within 300 m)
Distance guards stop different branches of one chain (shared phone / website)
from being merged into one business.
"""
from __future__ import annotations

import sqlite3
from difflib import SequenceMatcher

from . import db
from .geo import haversine_km
from .normalize import Record, matchable_domain, normalize_name, phone_key, phone_numbers, website_domain

PHONE_KM = 0.5
DOMAIN_KM = 0.5
NAME_KM = 0.15
NAME_STRONG_KM = 0.3
PHONE_NAME_KM = 5.0   # same phone AND similar name: one listing or branch sharing one number


def name_similarity(a: str, b: str) -> float:
    a, b = normalize_name(a), normalize_name(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    jacc = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    shorter, longer = sorted([a.replace(" ", ""), b.replace(" ", "")], key=len)
    contained = 0.9 if len(shorter) >= 6 and shorter in longer else 0.0
    return max(ratio, jacc, contained)


def _box(lat: float, lon: float, km: float) -> tuple[float, float, float, float]:
    d = km / 111.0 * 1.5  # generous box; the exact distance is checked afterwards
    return lat - d, lat + d, lon - d, lon + d


_COLS = "id, name, lat, lon, phone_norm, website_domain"


def find_match(conn: sqlite3.Connection, rec: Record) -> tuple[int | None, str]:
    """Each rule asks SQLite only for the few rows that could match (indexed lat/lon box plus the
    phone / website / distance condition) instead of loading every business nearby into Python."""
    row = conn.execute(
        "SELECT business_id FROM business_sources WHERE provider=? AND provider_id=?",
        (rec.provider, rec.provider_id),
    ).fetchone()
    if row:
        return row["business_id"], "provider_id"

    nums = phone_numbers(rec.phone)
    if nums:
        s, n, w, e = _box(rec.lat, rec.lon, PHONE_NAME_KM)
        cands = {}
        for num in nums:
            for b in conn.execute(
                "SELECT b.id, b.name, b.lat, b.lon FROM business_phones p JOIN businesses b ON b.id=p.business_id"
                " WHERE p.phone=? AND b.lat BETWEEN ? AND ? AND b.lon BETWEEN ? AND ?", (num, s, n, w, e),
            ):
                cands[b["id"]] = (haversine_km(rec.lat, rec.lon, b["lat"], b["lon"]), b)
        ranked = sorted(cands.values(), key=lambda x: x[0])
        for d, b in ranked:
            if d <= PHONE_KM:
                return b["id"], "phone"
        for d, b in ranked:
            if d <= PHONE_NAME_KM and name_similarity(rec.name, b["name"]) >= 0.85:
                return b["id"], "phone_name"

    dom = matchable_domain(website_domain(rec.website))
    if dom:
        s, n, w, e = _box(rec.lat, rec.lon, DOMAIN_KM)
        for b in conn.execute(
            f"SELECT {_COLS} FROM businesses WHERE website_domain=? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (dom, s, n, w, e),
        ):
            if haversine_km(rec.lat, rec.lon, b["lat"], b["lon"]) <= DOMAIN_KM:
                return b["id"], "domain"

    best, best_score = None, 0.0
    s, n, w, e = _box(rec.lat, rec.lon, NAME_STRONG_KM)
    for b in conn.execute(
        f"SELECT {_COLS} FROM businesses WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?", (s, n, w, e)
    ):
        d = haversine_km(rec.lat, rec.lon, b["lat"], b["lon"])
        if d > NAME_STRONG_KM:
            continue
        score = name_similarity(rec.name, b["name"])
        if ((d <= NAME_KM and score >= 0.85) or score >= 0.97) and score > best_score:
            best, best_score = b["id"], score
    if best:
        return best, "name_geo"
    return None, "new"


def _index_phones(conn, biz_id: int, phone: str | None) -> None:
    conn.executemany("INSERT OR IGNORE INTO business_phones(phone, business_id) VALUES (?,?)",
                     [(p, biz_id) for p in phone_numbers(phone)])


def _record_fields(rec: Record) -> dict:
    return {f: getattr(rec, f) for f in Record.FIELDS}


def save_record(rec: Record, *, job_id: int, location_id: int, keyword: str, distance_km: float) -> dict:
    """Insert or merge one record. Returns {'business_id', 'new_business', 'method'}."""
    with db.tx() as conn:
        return _save(conn, rec, job_id, location_id, keyword, distance_km)


def save_many(items, *, job_id: int, location_id: int, batch: int = 1000) -> list[dict]:
    """Save many (record, keyword, distance_km) items, committing once per batch.
    One commit per record was the slow part (each commit is a disk flush)."""
    results: list[dict] = []
    items = list(items)
    for i in range(0, len(items), batch):
        with db.tx() as conn:
            for rec, keyword, d in items[i:i + batch]:
                results.append(_save(conn, rec, job_id, location_id, keyword, d))
    return results


def _save(conn, rec: Record, job_id: int, location_id: int, keyword: str, distance_km: float) -> dict:
    ts = db.now_iso()
    biz_id, method = find_match(conn, rec)
    fields = _record_fields(rec)
    if biz_id is None:
        field_sources = {k: rec.provider for k, v in fields.items() if v not in (None, "")}
        field_sources["name"] = rec.provider
        cols = ["name", "name_norm", "phone_norm", "website_domain", "lat", "lon",
                "field_sources", "primary_source", "first_seen_at", "updated_at", *fields]
        vals = [rec.name, normalize_name(rec.name), phone_key(rec.phone), website_domain(rec.website),
                rec.lat, rec.lon, db.dumps(field_sources), rec.provider, ts, ts, *fields.values()]
        cur = conn.execute(
            f"INSERT INTO businesses({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals
        )
        biz_id = cur.lastrowid
        new_business = True
        _index_phones(conn, biz_id, rec.phone)
    else:
        new_business = False
        b = conn.execute("SELECT * FROM businesses WHERE id=?", (biz_id,)).fetchone()
        field_sources = db.loads(b["field_sources"], {})
        updates: dict = {}
        for k, v in fields.items():
            if v in (None, ""):
                continue
            if b[k] in (None, ""):
                updates[k] = v
                field_sources[k] = rec.provider
            elif field_sources.get(k) == rec.provider and b[k] != v and method == "provider_id":
                updates[k] = v  # same source re-scraped with newer value
        if updates.get("osm_id"):
            clash = conn.execute("SELECT 1 FROM businesses WHERE osm_id=? AND id<>?",
                                 (updates["osm_id"], biz_id)).fetchone()
            if clash:
                updates.pop("osm_id")
                updates.pop("osm_url", None)
        if "phone" in updates:
            updates["phone_norm"] = phone_key(updates["phone"])
            _index_phones(conn, biz_id, updates["phone"])
        if "website" in updates:
            updates["website_domain"] = website_domain(updates["website"])
        updates["field_sources"] = db.dumps(field_sources)
        updates["updated_at"] = ts
        conn.execute(
            f"UPDATE businesses SET {', '.join(k + '=?' for k in updates)} WHERE id=?",
            [*updates.values(), biz_id],
        )

    src = conn.execute(
        "SELECT id FROM business_sources WHERE provider=? AND provider_id=?",
        (rec.provider, rec.provider_id),
    ).fetchone()
    if src:
        src_id = src["id"]
        conn.execute(
            "UPDATE business_sources SET raw_json=?, source_url=?, extracted_at=? WHERE id=?",
            (db.dumps(rec.raw), rec.source_url, rec.extracted_at, src_id),
        )
        conn.execute("DELETE FROM business_source_tags WHERE source_id=?", (src_id,))
    else:
        src_id = conn.execute(
            "INSERT INTO business_sources(business_id, provider, provider_id, source_url, raw_json,"
            " attribution, extracted_at, match_method) VALUES (?,?,?,?,?,?,?,?)",
            (biz_id, rec.provider, rec.provider_id, rec.source_url, db.dumps(rec.raw),
             rec.attribution, rec.extracted_at, method),
        ).lastrowid
    conn.executemany(
        "INSERT OR REPLACE INTO business_source_tags(source_id, key, value) VALUES (?,?,?)",
        [(src_id, k, v) for k, v in rec.tags.items()],
    )
    conn.execute(
        "INSERT OR IGNORE INTO search_results(job_id, business_id, location_id, keyword, provider,"
        " distance_km, found_at) VALUES (?,?,?,?,?,?,?)",
        (job_id, biz_id, location_id, keyword, rec.provider, round(distance_km, 3), ts),
    )
    return {"business_id": biz_id, "new_business": new_business, "method": method}
