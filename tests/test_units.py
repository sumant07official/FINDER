from app import db
from app.geo import bbox_cells, circle_bbox, haversine_km
from app.keywords import category_tags, keyword_regex, matches_keyword, split_keywords
from app.normalize import from_google, from_osm, phone_numbers, website_domain
from app.store import name_similarity, save_record
from tests.fakes import GOOGLE_PLACES, OSM_ELEMENTS, VIRAR


# ---------------------------------------------------------------- radius maths

def test_haversine_known_distances():
    assert haversine_km(*VIRAR, *VIRAR) == 0
    # Mumbai (CSMT) -> Pune station, cross-checked with the spherical law of cosines
    import math
    a, b, c, d_ = map(math.radians, (18.9398, 72.8355, 18.5204, 73.8567))
    expected = 6371.0088 * math.acos(math.sin(a) * math.sin(c) + math.cos(a) * math.cos(c) * math.cos(d_ - b))
    d = haversine_km(18.9398, 72.8355, 18.5204, 73.8567)
    assert abs(d - expected) < 0.01 and 115 < d < 119
    # 1 degree of latitude ~ 111.2 km
    assert abs(haversine_km(19, 72.8, 20, 72.8) - 111.2) < 0.3


def test_circle_bbox_contains_radius():
    box = circle_bbox(*VIRAR, 25)
    assert abs(haversine_km(VIRAR[0], VIRAR[1], box.north, VIRAR[1]) - 25) < 0.2
    assert abs(haversine_km(VIRAR[0], VIRAR[1], VIRAR[0], box.east) - 25) < 0.2


def test_grid_cells_cover_circle_only():
    cells = bbox_cells(*VIRAR, 25, 10)
    assert 9 <= len(cells) <= 25
    assert all(c.intersects_circle(*VIRAR, 25) for c in cells)


# ---------------------------------------------------------------- keywords

def test_split_keywords_dedupes():
    assert split_keywords("Dry Fruits, Sweet Shops,bakeries, dry fruits ,") == ["Dry Fruits", "Sweet Shops", "bakeries"]


def test_keyword_variants():
    for name in ["Shree Dryfruit Mart", "DRY-FRUITS HOUSE", "Dry Fruit Centre", "dry_fruits"]:
        assert matches_keyword("Dry Fruits", name), name
    assert not matches_keyword("Dry Fruits", "Fruit Juice Centre")
    assert matches_keyword("Bakeries", "Iyengar Bakery")
    assert matches_keyword("Grocery Stores", "Patel Grocery")
    assert ("shop", "nuts") in category_tags("Dry Fruits")
    assert ("amenity", "pharmacy") in category_tags("Pharmacies")
    assert category_tags("Corrugated Rolls") == []          # any keyword still works via text match
    assert '"' not in keyword_regex('Bad "quote" kw')


# ---------------------------------------------------------------- normalisation / missing data

def test_osm_missing_fields_stay_blank():
    rec = from_osm(next(e for e in OSM_ELEMENTS if e["id"] == 1004))
    assert rec.name == "Kaju Badam Corner"
    for f in ("phone", "website", "brand", "opening_hours", "full_address", "postcode", "rating",
              "zomato_url", "zomato_status", "price_range", "cuisine"):
        assert getattr(rec, f) is None, f
    assert rec.food_category == "shop=nuts"
    assert rec.osm_url == "https://www.openstreetmap.org/node/1004"


def test_osm_address_and_unnamed():
    rec = from_osm(OSM_ELEMENTS[0])
    assert rec.full_address == "Station Road, Virar 401303"
    assert rec.city_locality == "Virar" and rec.postcode == "401303"
    assert from_osm(next(e for e in OSM_ELEMENTS if e["id"] == 1006)) is None
    way = from_osm(next(e for e in OSM_ELEMENTS if e["id"] == 2001))
    assert way.osm_id == "way/2001" and way.lat == 19.4571


def test_zomato_never_claimed_verified():
    rec = from_osm(next(e for e in OSM_ELEMENTS if e["id"] == 1003))
    assert rec.zomato_url.startswith("https://www.zomato.com/")
    assert "Unverified" in rec.zomato_status


def test_google_normalisation():
    g = from_google(GOOGLE_PLACES[0])
    assert g.rating == 4.3 and g.rating_count == 120
    assert g.postcode == "401303" and g.city_locality == "Virar West"
    assert g.brand is None and g.cuisine is None
    assert from_google(GOOGLE_PLACES[2]) is None  # permanently closed
    assert from_google(GOOGLE_PLACES[1]).price_range == "Moderate (₹₹)"


def test_phone_and_domain_normalisation():
    assert phone_numbers("+91 98200 11111; 022-2345-6789") == ["9820011111", "2223456789"]
    assert phone_numbers("") == []
    assert website_domain("https://www.RoyalDryFruits.in/shop") == "royaldryfruits.in"


# ---------------------------------------------------------------- duplicates

def _job(conn_job=1):
    with db.tx() as c:
        jid = c.execute("INSERT INTO search_jobs(name,status,providers,created_at) VALUES ('t','running','[]','x')").lastrowid
        lid = c.execute("INSERT INTO search_locations(job_id,lat,lon,radius_km) VALUES (?,?,?,25)", (jid, *VIRAR)).lastrowid
    return jid, lid


def test_duplicate_detection(env):
    jid, lid = _job()
    kw = dict(job_id=jid, location_id=lid, keyword="Dry Fruits", distance_km=1)
    a = save_record(from_osm(OSM_ELEMENTS[0]), **kw)              # node
    b = save_record(from_osm(OSM_ELEMENTS[1]), **kw)              # way, same shop -> name+geo
    c = save_record(from_google(GOOGLE_PLACES[0]), **kw)          # google, same phone
    again = save_record(from_osm(OSM_ELEMENTS[0]), **kw)          # re-scrape -> provider id
    assert a["new_business"] and not b["new_business"] and not c["new_business"]
    assert (b["method"], c["method"], again["method"]) == ("name_geo", "phone", "provider_id")
    assert len({a["business_id"], b["business_id"], c["business_id"]}) == 1

    conn = db.get_conn()
    biz = conn.execute("SELECT * FROM businesses").fetchall()
    assert len(biz) == 1
    assert biz[0]["rating"] == 4.3                      # filled from Google
    assert biz[0]["osm_id"] == "node/1001"              # original kept
    fs = db.loads(biz[0]["field_sources"])
    assert fs["phone"] == "osm" and fs["rating"] == "google_places"
    assert conn.execute("SELECT COUNT(*) FROM business_sources").fetchone()[0] == 3  # nothing lost


def test_chain_branches_not_merged(env):
    jid, lid = _job()
    kw = dict(job_id=jid, location_id=lid, keyword="Dry Fruits", distance_km=1)
    base = {"type": "node", "tags": {"name": "Haldiram Dry Fruits", "shop": "nuts", "phone": "1800 123 4567"}}
    save_record(from_osm({**base, "id": 1, "lat": 19.40, "lon": 72.80}), **kw)
    r = save_record(from_osm({**base, "id": 2, "lat": 19.45, "lon": 72.81}), **kw)  # ~5.6 km away
    assert r["new_business"]


def test_name_similarity():
    assert name_similarity("Shree Krishna Dry Fruits Pvt. Ltd.", "Shree Krishna Dry Fruits") == 1
    assert name_similarity("Royal Dryfruit Mart", "Royal Dry Fruit Mart") > 0.9
    assert name_similarity("Royal Dry Fruits", "Krishna Sweets") < 0.6


def test_overpass_query_shape():
    from app.providers.osm import build_query
    q = build_query("Dry Fruits", circle_bbox(*VIRAR, 25))
    assert q.startswith("[out:json][timeout:180];") and q.rstrip().endswith("out center tags;")
    assert 'nwr["shop"][~"^(name|name:en|brand' in q and '"dr(y|ies)[ _-]?fruits?",i]' in q
    assert 'nwr["shop"="nuts"]' in q and q.count("nwr[") == 10


def test_phone_index_backfilled_for_existing_databases(env):
    conn = db.get_conn()
    ts = db.now_iso()
    with db.tx() as c:
        c.execute("DELETE FROM business_phones")
        c.execute("INSERT INTO businesses(name,name_norm,lat,lon,phone,phone_norm,primary_source,first_seen_at,updated_at)"
                  " VALUES ('Old Shop','old shop',19.4,72.8,'+91 98200 11111',',9820011111,','osm',?,?)", (ts, ts))
    db.init_db()  # runs the migration, as on server start
    assert conn.execute("SELECT phone FROM business_phones").fetchall()[0][0] == "9820011111"
