"""Shared lead filtering, used by the leads table, the map and the Excel export."""
from __future__ import annotations

from dataclasses import dataclass, field

from . import db

SORTABLE = {
    "name": "b.name", "city": "b.city_locality", "rating": "b.rating", "postcode": "b.postcode",
    "category": "b.food_category", "updated": "b.updated_at", "id": "b.id", "distance": "dist",
}


@dataclass
class LeadFilter:
    job_id: int | None = None
    ids: list[int] = field(default_factory=list)
    state: str | None = None
    city: str | None = None
    keyword: str | None = None          # the search keyword / category that found it
    max_distance_km: float | None = None
    has_phone: bool = False
    has_website: bool = False
    q: str | None = None                # free-text search over name/address/phone
    provider: str | None = None

    @classmethod
    def from_params(cls, p: dict) -> "LeadFilter":
        def b(v):
            return str(v).lower() in ("1", "true", "yes", "on")

        ids = p.get("ids") or []
        if isinstance(ids, str):
            ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
        return cls(
            job_id=int(p["job_id"]) if p.get("job_id") not in (None, "", "all") else None,
            ids=[int(i) for i in ids],
            state=p.get("state") or None,
            city=p.get("city") or None,
            keyword=p.get("keyword") or None,
            max_distance_km=float(p["max_distance_km"]) if p.get("max_distance_km") not in (None, "") else None,
            has_phone=b(p.get("has_phone", False)),
            has_website=b(p.get("has_website", False)),
            q=p.get("q") or None,
            provider=p.get("provider") or None,
        )

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, [], False, "")}


def _where(f: LeadFilter) -> tuple[str, list]:
    conds, args = [], []
    rconds, rargs = [], []
    if f.job_id is not None:
        rconds.append("r.job_id=?")
        rargs.append(f.job_id)
    if f.keyword:
        rconds.append("lower(r.keyword)=lower(?)")
        rargs.append(f.keyword)
    if f.max_distance_km is not None:
        rconds.append("r.distance_km<=?")
        rargs.append(f.max_distance_km)
    if f.provider:
        rconds.append("r.provider=?")
        rargs.append(f.provider)
    if f.state:
        rconds.append("(lower(l.state)=lower(?) OR lower(b2.state)=lower(?))")
        rargs += [f.state, f.state]
    if f.city:
        rconds.append(
            "(lower(l.city)=lower(?) OR lower(l.locality)=lower(?) OR lower(l.district)=lower(?)"
            " OR lower(b2.city_locality) LIKE lower(?))"
        )
        rargs += [f.city, f.city, f.city, f"%{f.city}%"]
    if rconds:
        conds.append(
            "b.id IN (SELECT r.business_id FROM search_results r JOIN search_locations l ON l.id=r.location_id"
            " JOIN businesses b2 ON b2.id=r.business_id WHERE " + " AND ".join(rconds) + ")"
        )
        args += rargs
    if f.ids:
        conds.append(f"b.id IN ({','.join('?' * len(f.ids))})")
        args += f.ids
    if f.has_phone:
        conds.append("b.phone IS NOT NULL AND b.phone<>''")
    if f.has_website:
        conds.append("b.website IS NOT NULL AND b.website<>''")
    if f.q:
        conds.append("(b.name LIKE ? OR b.full_address LIKE ? OR b.phone LIKE ? OR b.food_category LIKE ?)")
        args += [f"%{f.q}%"] * 4
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


def _dist_expr(f: LeadFilter) -> str:
    if f.job_id is not None:
        return f"(SELECT MIN(distance_km) FROM search_results WHERE business_id=b.id AND job_id={int(f.job_id)})"
    return "(SELECT MIN(distance_km) FROM search_results WHERE business_id=b.id)"


def count(f: LeadFilter) -> int:
    where, args = _where(f)
    return db.get_conn().execute(f"SELECT COUNT(*) FROM businesses b{where}", args).fetchone()[0]


def fetch(f: LeadFilter, *, sort: str = "name", desc: bool = False, limit: int | None = 50, offset: int = 0):
    where, args = _where(f)
    order = SORTABLE.get(sort, "b.name")
    direction = "DESC" if desc else "ASC"
    sql = (
        f"SELECT b.*, {_dist_expr(f)} AS dist,"
        " (SELECT group_concat(DISTINCT keyword) FROM search_results WHERE business_id=b.id) AS keywords,"
        " (SELECT group_concat(DISTINCT provider) FROM business_sources WHERE business_id=b.id) AS providers"
        f" FROM businesses b{where} ORDER BY {order} IS NULL, {order} {direction}, b.id"
    )
    if limit is not None:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    return db.get_conn().execute(sql, args)


def fetch_result_rows(f: LeadFilter):
    """Non-unique mode: one row per (business, location, keyword, provider) hit."""
    where, args = _where(f)
    extra, eargs = [], []
    if f.job_id is not None:
        extra.append("r.job_id=?")
        eargs.append(f.job_id)
    if f.keyword:
        extra.append("lower(r.keyword)=lower(?)")
        eargs.append(f.keyword)
    if f.max_distance_km is not None:
        extra.append("r.distance_km<=?")
        eargs.append(f.max_distance_km)
    sql = (
        "SELECT b.*, r.distance_km AS dist, r.keyword AS keywords, r.provider AS providers"
        f" FROM businesses b JOIN search_results r ON r.business_id=b.id{where}"
    )
    if extra:
        sql += (" AND " if where else " WHERE ") + " AND ".join(extra)
    sql += " ORDER BY b.name, r.distance_km"
    return db.get_conn().execute(sql, args + eargs)


def sources_for(business_ids: list[int]) -> dict[int, list]:
    out: dict[int, list] = {}
    conn = db.get_conn()
    for i in range(0, len(business_ids), 500):
        chunk = business_ids[i:i + 500]
        rows = conn.execute(
            f"SELECT * FROM business_sources WHERE business_id IN ({','.join('?' * len(chunk))}) ORDER BY id",
            chunk,
        ).fetchall()
        for r in rows:
            out.setdefault(r["business_id"], []).append(r)
    return out


def source_tags_json(sources: list) -> str:
    """All original source tags as valid JSON: {"osm:node/1": {...tags}, "google_places:ChIJ..": {...}}."""
    obj = {}
    for s in sources:
        raw = db.loads(s["raw_json"], {})
        obj[f"{s['provider']}:{s['provider_id']}"] = raw.get("tags", {}) if s["provider"] == "osm" else raw
    text = db.dumps(obj)
    if len(text) > 32000:  # Excel cell limit is 32,767 characters
        slim = {k: ({kk: vv for kk, vv in v.items() if not isinstance(vv, (list, dict))} if isinstance(v, dict) else v)
                for k, v in obj.items()}
        slim["_note"] = "Nested fields omitted to fit an Excel cell; full data in the database."
        text = db.dumps(slim)[:32000]
        if not text.endswith("}"):
            text = db.dumps({"_note": "Source tags too large for one Excel cell; see database.",
                             "sources": list(obj.keys())})
    return text
