"""Fake Overpass / Nominatim / Google Places servers for offline tests.

The fake Overpass applies the same bbox + keyword rules a real server would,
so the pipeline (query building, radius filter, dedupe) is exercised for real.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs

import httpx

from app.keywords import category_tags, keyword_regex

VIRAR = (19.4559, 72.8114)

BUSINESS_KEYS = {"shop", "amenity", "craft", "office", "industrial", "tourism", "healthcare", "man_made"}


def node(i, lat, lon, **tags):
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": tags}


def way(i, lat, lon, **tags):
    return {"type": "way", "id": i, "center": {"lat": lat, "lon": lon}, "tags": tags}


OSM_ELEMENTS = [
    node(1001, 19.4570, 72.8120, name="Shree Krishna Dry Fruits", shop="nuts", phone="+91 98200 11111",
         **{"addr:street": "Station Road", "addr:city": "Virar", "addr:postcode": "401303"}),
    way(2001, 19.4571, 72.8121, name="Shree Krishna Dry Fruits", shop="nuts", building="retail"),
    node(1002, 19.4183, 72.8190, name="Royal Dryfruit Mart", shop="supermarket",
         website="https://royaldryfruits.in", opening_hours="Mo-Su 09:00-21:00"),
    node(1003, 19.3919, 72.8397, name="Vasai Dry Fruits & Spices", shop="spices",
         **{"contact:zomato": "https://www.zomato.com/mumbai/vasai-dry-fruits"}),
    node(1004, 19.4650, 72.8300, name="Kaju Badam Corner", shop="nuts"),
    node(1005, 19.6600, 73.0300, name="Wada Road Dry Fruits", shop="nuts"),   # in bbox, ~32 km: outside radius
    node(1006, 19.4500, 72.8100, shop="nuts"),                                  # no name: not a usable lead
    node(1007, 19.4510, 72.8090, name="Dry Fruit Lane Apartments", building="residential"),  # not a business
    node(1008, 19.4400, 72.8000, name="मेवा भंडार Dry Fruits", shop="nuts", phone="022 2345 6789"),
    node(1009, 19.4555, 72.8150, name="Sweet Bites", shop="confectionery"),
    node(1010, 19.1972, 72.9722, name="Thane Dry Fruit House", shop="nuts"),   # outside bbox entirely
]

GOOGLE_PLACES = [
    {"id": "ChIJ_krishna", "displayName": {"text": "Shree Krishna Dry Fruits"},
     "location": {"latitude": 19.4572, "longitude": 72.8118}, "internationalPhoneNumber": "+91 98200 11111",
     "formattedAddress": "Station Rd, Virar West, Virar, Maharashtra 401303, India",
     "regularOpeningHours": {"weekdayDescriptions": ["Monday: 9:00 AM – 9:00 PM"]},
     "rating": 4.3, "userRatingCount": 120, "googleMapsUri": "https://maps.google.com/?cid=1",
     "primaryType": "store", "primaryTypeDisplayName": {"text": "Store"},
     "addressComponents": [{"longText": "401303", "types": ["postal_code"]},
                           {"longText": "Virar West", "types": ["sublocality_level_1", "sublocality"]},
                           {"longText": "Maharashtra", "types": ["administrative_area_level_1"]}]},
    {"id": "ChIJ_navkar", "displayName": {"text": "Navkar Dryfruits"},
     "location": {"latitude": 19.4300, "longitude": 72.8200}, "priceLevel": "PRICE_LEVEL_MODERATE",
     "googleMapsUri": "https://maps.google.com/?cid=2"},
    {"id": "ChIJ_closed", "displayName": {"text": "Old Dry Fruit Store"}, "businessStatus": "CLOSED_PERMANENTLY",
     "location": {"latitude": 19.4500, "longitude": 72.8100}},
]


class FakeProviders:
    def __init__(self):
        self.overpass_calls: list[str] = []
        self.google_calls: list[dict] = []
        self.overpass_fail = 0          # fail the next N overpass calls with 504
        self.overpass_always_fail = False
        self.overpass_timeout_if = None  # substring: queries containing it return a timeout remark
        self.google_places = GOOGLE_PLACES
        self.google_page_size = 20

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "interpreter" in url:
            return self._overpass(request)
        if "places.googleapis.com" in url:
            return self._google(request)
        if "/search" in url:
            return httpx.Response(200, json=[{"name": "Virar", "display_name": "Virar, Vasai-Virar, Palghar, Maharashtra, India",
                                              "lat": "19.4559", "lon": "72.8114", "osm_type": "relation", "osm_id": 1950884,
                                              "boundingbox": ["15.6", "22.1", "72.6", "80.9"],
                                              "address": {"state": "Maharashtra", "state_district": "Palghar", "town": "Virar"}}])
        return httpx.Response(404)

    def _overpass(self, request):
        query = parse_qs(request.content.decode())["data"][0]
        self.overpass_calls.append(query)
        if self.overpass_always_fail:
            return httpx.Response(500, text="server error")
        if self.overpass_fail > 0:
            self.overpass_fail -= 1
            return httpx.Response(504, text="Gateway timeout")
        if 'admin_level"="5"' in query:
            return httpx.Response(200, json={"elements": [
                {"type": "relation", "id": 1, "center": {"lat": 19.70, "lon": 72.77}, "tags": {"name": "Palghar"}},
                {"type": "relation", "id": 2, "center": {"lat": 19.08, "lon": 72.88}, "tags": {"name": "Mumbai Suburban"}},
            ]})
        if '"place"~' in query:
            return httpx.Response(200, json={"elements": [
                {"type": "node", "id": 5, "lat": 19.0760, "lon": 72.8777, "tags": {"name": "Mumbai", "place": "city"}},
                {"type": "node", "id": 6, "lat": 19.4559, "lon": 72.8114, "tags": {"name": "Virar", "place": "town"}},
            ]})
        if self.overpass_timeout_if and self.overpass_timeout_if in query:
            return httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out in \"query\""})
        bboxes = re.findall(r"\(([-\d.]+),([-\d.]+),([-\d.]+),([-\d.]+)\);", query)
        s, w, n, e = map(float, bboxes[0]) if bboxes else (-90, -180, 90, 180)  # area-only query
        rx = re.search(r'\]\[~"\^\(name[^"]*"~"([^"]+)",i\]', query).group(1)
        tag_filters = re.findall(r'nwr\["(\w+)"="([\w_]+)"\]', query)
        out = []
        for el in OSM_ELEMENTS:
            lat = el.get("lat", el.get("center", {}).get("lat"))
            lon = el.get("lon", el.get("center", {}).get("lon"))
            if not (s <= lat <= n and w <= lon <= e):
                continue
            t = el["tags"]
            is_biz = any(k in t for k in BUSINESS_KEYS)
            text_hit = is_biz and any(re.search(rx, str(t.get(k, "")), re.I) for k in
                                      ("name", "name:en", "brand", "shop", "amenity", "cuisine", "description"))
            tag_hit = any(t.get(k) == v and (t.get("name") or t.get("brand")) for k, v in tag_filters)
            if text_hit or tag_hit:
                out.append(el)
        return httpx.Response(200, json={"version": 0.6, "elements": out})

    def _google(self, request):
        body = json.loads(request.content)
        self.google_calls.append(body)
        rect = body["locationRestriction"]["rectangle"]
        lo, hi = rect["low"], rect["high"]
        hits = [p for p in self.google_places
                if lo["latitude"] <= p["location"]["latitude"] <= hi["latitude"]
                and lo["longitude"] <= p["location"]["longitude"] <= hi["longitude"]]
        start = int(body.get("pageToken") or 0)
        page = hits[start:start + self.google_page_size]
        resp = {"places": page}
        nxt = start + self.google_page_size
        if nxt < len(hits) and nxt < 60:
            resp["nextPageToken"] = str(nxt)
        return httpx.Response(200, json=resp)


# ---------------------------------------------------------------- Overture (local GeoParquet in the real schema)

OVERTURE_ROWS = [
    # id, name, lat, lon, phones, websites, socials, emails, taxonomy, conf, status, locality, sources
    ("ov-krishna", "Krishna Dryfruits", 19.4571, 72.8119, ["+919820011111"], [], ["https://www.facebook.com/krishnadf"],
     [], "grocery_store", 0.92, "open", "Virar", "meta"),
    ("ov-navjeevan", "Navjeevan Dry Fruits & Masala", 19.4410, 72.8200, ["+91 99300 22222"], ["https://navjeevandryfruits.in"],
     [], ["sales@navjeevan.in"], "grocery_store", 0.81, "open", "Virar West", "meta"),
    ("ov-ghost", "Ghost Dry Fruits", 19.4500, 72.8100, ["+919999999999"], [], [], [], "grocery_store", 0.2, "open", "Virar", "meta"),
    ("ov-closed", "Closed Dry Fruits", 19.4520, 72.8110, [], [], [], [], "grocery_store", 0.9, "permanently_closed", "Virar", "meta"),
    ("ov-iyengar", "Iyengar's", 19.4600, 72.8050, ["+91 98111 33333"], [], [], [], "bakery", 0.85, "open", "Virar", "microsoft"),
    ("ov-pune", "Pune Dry Fruit Centre", 18.5204, 73.8567, ["+919822044444"], [], [], [], "grocery_store", 0.9, "open", "Pune", "meta"),
    ("ov-hindi", "श्री मेवा भंडार Dry Fruits", 19.4300, 72.8150, [], [], [], [], "grocery_store", 0.7, "open", "Nalasopara", "meta"),
    # 1.1 km from Navjeevan with the SAME phone and nearly the same name: one shop listed twice
    ("ov-navjeevan2", "Navjeevan Dryfruits and Masala", 19.4510, 72.8200, ["+919930022222"], [], [], [],
     "grocery_store", 0.6, "open", "Virar West", "meta"),
    ("ov-delhi", "Chandni Chowk Dry Fruits", 28.6562, 77.2300, ["+911123456789"], [], [], [], "grocery_store", 0.9, "open", "Delhi", "meta"),
    # inside India's bounding rectangle but in Pakistan / without any address
    ("ov-lahore", "Lahore Dry Fruits", 31.5204, 74.3587, ["+924235555555"], [], [], [], "grocery_store", 0.9, "open", "Lahore:PK", "meta"),
    ("ov-noaddr", "Unknown Dry Fruits", 27.0000, 85.3000, [], [], [], [], "grocery_store", 0.9, "open", None, "meta"),
]


def write_overture_parquet(path) -> str:
    import duckdb

    con = duckdb.connect()
    con.execute("""
        CREATE TABLE p (
            id VARCHAR, names STRUCT("primary" VARCHAR), brand STRUCT(wikidata VARCHAR, names STRUCT("primary" VARCHAR)),
            taxonomy STRUCT("primary" VARCHAR, hierarchy VARCHAR[], alternates VARCHAR[]), basic_category VARCHAR,
            confidence DOUBLE, websites VARCHAR[], socials VARCHAR[], emails VARCHAR[], phones VARCHAR[],
            addresses STRUCT(freeform VARCHAR, locality VARCHAR, postcode VARCHAR, region VARCHAR, country VARCHAR)[],
            operating_status VARCHAR,
            sources STRUCT(property VARCHAR, dataset VARCHAR, record_id VARCHAR, update_time VARCHAR, confidence DOUBLE)[],
            bbox STRUCT(xmin FLOAT, xmax FLOAT, ymin FLOAT, ymax FLOAT), geometry BLOB)
    """)
    for (pid, name, lat, lon, phones, webs, socials, emails, tax, conf, status, loc, src) in OVERTURE_ROWS:
        con.execute(
            "INSERT INTO p VALUES (?, {'primary': ?}, NULL, {'primary': ?, 'hierarchy': ['shopping', ?], 'alternates': []},"
            " ?, ?, ?, ?, ?, ?, CASE WHEN ?::VARCHAR IS NULL THEN NULL ELSE [{'freeform': 'Shop 4, Station Road',"
            " 'locality': split_part(?, ':', 1), 'postcode': '401303', 'region': 'MH',"
            " 'country': coalesce(nullif(split_part(?, ':', 2), ''), 'IN')}] END, ?,"
            " [{'property': '', 'dataset': ?, 'record_id': ?,"
            " 'update_time': '2026-10-01T00:00:00Z', 'confidence': ?}], {'xmin': ?, 'xmax': ?, 'ymin': ?, 'ymax': ?}, NULL)",
            [pid, name, tax, tax, tax, conf, webs, socials, emails, phones, loc, loc, loc, status, src, pid, conf,
             lon, lon, lat, lat],
        )
    out = str(path / "places.parquet")
    con.execute(f"COPY p TO '{out}' (FORMAT parquet)")
    con.close()
    return out
