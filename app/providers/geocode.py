"""Location hierarchy: State -> District -> City -> Locality, from OpenStreetMap.

Districts/cities/localities come from Overpass (cached in SQLite for 30 days),
free-text place search from Nominatim (max 1 request/second per its policy).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import db, http
from ..config import settings
from ..geo import BBox
from ..india import STATE_BY_NAME
from .osm import overpass

CACHE_DAYS = 30


def _cached(key: str, fn):
    row = db.get_conn().execute("SELECT value, created_at FROM geo_cache WHERE key=?", (key,)).fetchone()
    if row:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"])
        if age < timedelta(days=CACHE_DAYS):
            return db.loads(row["value"])
    value = fn()
    if value:
        db.cache_set(key, value)
    return value


def _state_area(state: str) -> str:
    s = STATE_BY_NAME.get(state.lower())
    iso = s["iso"] if s else ""
    name = (s["name"] if s else state).replace('"', "")
    return (
        f'(area["boundary"="administrative"]["admin_level"="4"]["name"="{name}"];'
        f'area["boundary"="administrative"]["admin_level"="4"]["name:en"="{name}"];'
        f'area["admin_level"="4"]["ISO3166-2"="{iso}"];)->.s;'
    )


def _named(elements) -> list[dict]:
    out, seen = [], set()
    for el in elements:
        t = el.get("tags", {})
        name = t.get("name:en") or t.get("name")
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({
            "name": name, "lat": lat, "lon": lon, "osm_id": f"{el['type']}/{el['id']}",
            "place": t.get("place"), "population": t.get("population"),
        })
    return sorted(out, key=lambda x: x["name"])


def districts(state: str) -> list[dict]:
    def fetch():
        q = (f"[out:json][timeout:90];{_state_area(state)}"
             'rel(area.s)["boundary"="administrative"]["admin_level"="5"];out tags;')
        return _named(overpass(q, rounds=2).get("elements", []))
    return _cached(f"districts:{state.lower()}", fetch)


def _area_for(state: str, district: str | None) -> str:
    if not district:
        return _state_area(state) + "(.s;)->.a;"
    for d in districts(state) or []:
        if d["name"].lower() == district.lower() and d["osm_id"].startswith("relation/"):
            area_id = 3600000000 + int(d["osm_id"].split("/")[1])
            return f"area({area_id})->.a;"
    return _state_area(state) + "(.s;)->.a;"


def cities(state: str, district: str | None = None) -> list[dict]:
    def fetch():
        # District level also lists suburbs: e.g. Mumbai City District has no
        # "town" nodes, only suburbs (Colaba, Dadar, ...).
        places = "city|town|suburb" if district else "city|town"
        q = (f"[out:json][timeout:90];{_area_for(state, district)}"
             f'node(area.a)["place"~"^({places})$"];out body;')
        return _named(overpass(q, rounds=2).get("elements", []))
    return _cached(f"places2:{state.lower()}:{(district or '').lower()}", fetch)


def localities(state: str, district: str | None, near_lat: float, near_lon: float, km: float = 20) -> list[dict]:
    def fetch():
        q = (f"[out:json][timeout:90];{_area_for(state, district)}"
             f'node(area.a)(around:{int(km * 1000)},{near_lat},{near_lon})'
             '["place"~"^(suburb|neighbourhood|quarter|town|village|locality)$"];out body 3000;')
        return _named(overpass(q, rounds=2).get("elements", []))
    return _cached(f"localities2:{state.lower()}:{(district or '').lower()}:{near_lat:.3f},{near_lon:.3f}", fetch)


def search_place(q: str, state: str | None = None) -> list[dict]:
    query = ", ".join(p for p in [q, state, "India"] if p)

    def fetch():
        resp = http.request(
            "GET", f"{settings.nominatim_url}/search", limiter_key="nominatim", min_interval=1.1,
            params={"q": query, "format": "jsonv2", "countrycodes": "in", "limit": 8, "addressdetails": 1},
        )
        out = []
        for r in resp.json():
            a = r.get("address", {})
            out.append({
                "name": r.get("name") or r.get("display_name", "").split(",")[0],
                "display_name": r.get("display_name"),
                "lat": float(r["lat"]), "lon": float(r["lon"]),
                "state": a.get("state"),
                "district": a.get("state_district") or a.get("county"),
                "city": a.get("city") or a.get("town") or a.get("village"),
                "osm_id": f"{r.get('osm_type')}/{r.get('osm_id')}",
            })
        return out
    return _cached(f"nominatim:{query.lower()}", fetch) or []


def reverse(lat: float, lon: float) -> dict:
    def fetch():
        resp = http.request(
            "GET", f"{settings.nominatim_url}/reverse", limiter_key="nominatim", min_interval=1.1,
            params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 14, "addressdetails": 1},
        )
        r = resp.json()
        a = r.get("address", {})
        return {
            "display_name": r.get("display_name"),
            "state": a.get("state"),
            "district": a.get("state_district") or a.get("county"),
            "city": a.get("city") or a.get("town") or a.get("village"),
            "locality": a.get("suburb") or a.get("neighbourhood") or a.get("quarter"),
        }
    return _cached(f"reverse:{lat:.4f},{lon:.4f}", fetch) or {}


# ------------------------------------------------------------ whole-area search

def _nominatim_area(q: str, feature_type: str | None = None) -> dict | None:
    """Best Nominatim match for an admin area, preferring boundary relations."""
    def fetch():
        params = {"q": q, "format": "jsonv2", "countrycodes": "in", "limit": 5}
        if feature_type:
            params["featureType"] = feature_type
        resp = http.request("GET", f"{settings.nominatim_url}/search", limiter_key="nominatim",
                            min_interval=1.1, params=params)
        rows = resp.json()
        if not rows:
            return None
        r = next((x for x in rows if x.get("osm_type") == "relation"), rows[0])
        bb = r.get("boundingbox")
        return {
            "lat": float(r["lat"]), "lon": float(r["lon"]), "display_name": r.get("display_name"),
            "osm_type": r.get("osm_type"), "osm_id": r.get("osm_id"),
            "bbox": [float(bb[0]), float(bb[2]), float(bb[1]), float(bb[3])] if bb else None,  # s, w, n, e
        }
    return _cached(f"nomarea:{(feature_type or '')}:{q.lower()}", fetch)


def _area_id(osm_type: str | None, osm_id) -> str | None:
    if osm_type == "relation" and osm_id:
        return f"area({3600000000 + int(osm_id)})->.a;"
    return None


def resolve_area(state: str | None, district: str | None = None, city: str | None = None) -> dict:
    """Admin area to search in full. Returns label, centre (lat/lon), bbox,
    an Overpass `.a` area statement (exact boundary) and a split() fallback
    used when the area is too dense for one query."""
    if not state:
        raise http.ProviderError("Choose a state (whole-India searches are split into states).", status=400)
    st = STATE_BY_NAME.get(state.lower())
    centre = (st["lat"], st["lon"]) if st else (22.0, 79.0)
    area_stmt, nom, label = None, None, state

    if city:
        label = f"{city}, {district or state}"
        nom = _nominatim_area(", ".join(p for p in [city, district, state, "India"] if p), "settlement")
        if nom:
            area_stmt = _area_id(nom["osm_type"], nom["osm_id"])
    elif district:
        label = f"{district}, {state}"
        for d in districts(state) or []:
            if d["name"].lower() == district.lower() and d["osm_id"].startswith("relation/"):
                area_stmt = f"area({3600000000 + int(d['osm_id'].split('/')[1])})->.a;"
        nom = _nominatim_area(f"{district}, {state}, India")
        if nom and not area_stmt:
            area_stmt = _area_id(nom["osm_type"], nom["osm_id"])
    else:
        area_stmt = _state_area(state) + "(.s;)->.a;"
        nom = _nominatim_area(f"{state}, India", "state")

    bbox = BBox(*nom["bbox"]) if nom and nom.get("bbox") else None
    if nom:
        centre = (nom["lat"], nom["lon"])
    if not area_stmt and not bbox:
        raise http.ProviderError(f"Could not find the boundary of '{label}' on OpenStreetMap.", status=404)

    def split():
        if not city and not district:  # state -> its districts
            ds = [d for d in (districts(state) or []) if d["osm_id"].startswith("relation/")]
            if ds:
                return [(f"area({3600000000 + int(d['osm_id'].split('/')[1])})->.a;", None) for d in ds]
        return [(area_stmt, q) for q in bbox.split4()] if bbox else []

    return {"label": label, "lat": centre[0], "lon": centre[1], "bbox": bbox, "area_stmt": area_stmt, "split": split}
