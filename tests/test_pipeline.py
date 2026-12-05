"""End-to-end tests of the search pipeline, API and Excel export (providers faked)."""
import io
import json
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import db, export, jobs, queries
from app.config import settings
from app.main import app
from tests.conftest import run_sync
from tests.fakes import VIRAR

VIRAR_SEARCH = {
    "locations": [{"country": "India", "state": "Maharashtra", "district": "Palghar", "city": "Mumbai",
                   "locality": "Virar", "lat": VIRAR[0], "lon": VIRAR[1], "radius_km": 25}],
    "keywords": "Dry Fruits",
}


def wait_job(client, job_id, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_virar_25km_dry_fruits_full_pipeline(env, monkeypatch):
    """The required test case: Maharashtra > Mumbai > Virar, 25 km, 'Dry Fruits' -> map -> table -> Excel."""
    monkeypatch.setattr(settings, "google_api_key", "test-key")
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: jobs._queue.put(job_id))
    with TestClient(app) as client:
        # location hierarchy
        states = client.get("/api/locations/states").json()
        assert any(s["name"] == "Maharashtra" for s in states) and len(states) == 36
        districts = client.get("/api/locations/districts", params={"state": "Maharashtra"}).json()
        assert "Palghar" in [d["name"] for d in districts]
        place = client.get("/api/locations/search", params={"q": "Virar", "state": "Maharashtra"}).json()[0]
        assert abs(place["lat"] - VIRAR[0]) < 0.01

        r = client.post("/api/jobs", json={**VIRAR_SEARCH, "providers": ["osm", "google_places"]})
        assert r.status_code == 200, r.text
        job = wait_job(client, r.json()["id"])

    assert job["status"] == "completed", job
    s = job["stats"]
    # OSM returned: 1001, 2001, 1002, 1003, 1004, 1005 (outside), 1008 = 7 named records; Google: 2 open places
    assert s["total_discovered"] == 9
    assert s["outside_radius"] == 1                 # Wada Road (~32 km) dropped
    assert s["inside_radius"] == 8
    assert s["unique_businesses"] == 6              # node+way+google Krishna merged into one
    assert s["duplicate_records"] == 2
    assert s["with_phone"] == 2 and s["with_website"] == 1
    assert any("OSM coverage" in w for w in job["warnings"])

    with TestClient(app) as client:
        leads = client.get("/api/leads", params={"job_id": job["id"], "page_size": 50}).json()
        names = {l["name"] for l in leads["items"]}
        assert names == {"Shree Krishna Dry Fruits", "Royal Dryfruit Mart", "Vasai Dry Fruits & Spices",
                         "Kaju Badam Corner", "मेवा भंडार Dry Fruits", "Navkar Dryfruits"}
        assert all(l["distance_km"] <= 25 for l in leads["items"])
        assert "Sweet Bites" not in names and "Dry Fruit Lane Apartments" not in names

        pts = client.get("/api/leads/map", params={"job_id": job["id"]}).json()
        assert len(pts) == 6 and all("lat" in p for p in pts)

        krishna = next(l for l in leads["items"] if l["name"] == "Shree Krishna Dry Fruits")
        detail = client.get(f"/api/leads/{krishna['id']}").json()
        assert {s["provider"] for s in detail["sources"]} == {"osm", "google_places"}
        assert len(detail["sources"]) == 3

        x = client.get("/api/export", params={"job_id": job["id"]})
        assert x.status_code == 200 and x.headers["x-row-count"] == "6"
        wb = load_workbook(io.BytesIO(x.content))

    assert wb.sheetnames == ["Business Leads", "Search Summary", "Source Information", "Extraction Metadata"]
    ws = wb["Business Leads"]
    header = [c.value for c in ws[1]]
    assert header == export.LEAD_COLUMNS and len(header) == 19
    assert ws.freeze_panes == "A2" and ws.auto_filter.ref == "A1:S7"
    assert ws["A1"].font.bold
    rows = {r[0]: r for r in ws.iter_rows(min_row=2, values_only=True)}
    k = rows["Shree Krishna Dry Fruits"]
    assert isinstance(k[10], float) and isinstance(k[11], float)   # coordinates numeric
    assert k[3] == "+91 98200 11111" and k[12] == "node/1001" and k[17] == 4.3
    tags = json.loads(k[18])
    assert set(tags) == {"osm:node/1001", "osm:way/2001", "google_places:ChIJ_krishna"}
    kaju = rows["Kaju Badam Corner"]
    assert kaju[3] is None and kaju[4] is None and kaju[17] is None   # missing data stays blank
    assert "मेवा भंडार Dry Fruits" in rows                            # Unicode preserved
    vasai = rows["Vasai Dry Fruits & Spices"]
    assert vasai[14].startswith("https://www.zomato.com") and "Unverified" in vasai[15]
    for r in rows.values():
        json.loads(r[18])                                             # every tag cell is valid JSON
    src = list(wb["Source Information"].iter_rows(min_row=2, values_only=True))
    assert len(src) == 8 and {r[2] for r in src} == {"osm", "google_places"}
    summ = list(wb["Search Summary"].iter_rows(min_row=2, values_only=True))
    assert summ[0][9] == "Mumbai" and summ[0][10] == "Virar" and summ[0][13] == 25


def test_multiple_keywords_and_overlapping_locations(env):
    payload = {
        "locations": [VIRAR_SEARCH["locations"][0],
                      {"locality": "Nalasopara", "lat": 19.4183, "lon": 72.8190, "radius_km": 10}],
        "keywords": "Dry Fruits, Sweet Shops",
    }
    job_id = jobs.create_job(payload)
    run_sync(job_id)
    st = jobs.job_stats(job_id)
    assert st["tasks_total"] == 4 and st["tasks_done"] == 4
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=job_id), limit=None)}
    assert "Sweet Bites" in names                                    # found by the 2nd keyword
    assert db.get_conn().execute("SELECT COUNT(*) FROM businesses").fetchone()[0] == len(names)  # overlap -> no dupes
    only_sweets = queries.count(queries.LeadFilter(job_id=job_id, keyword="Sweet Shops"))
    assert only_sweets == 1


def test_google_pagination_split_and_budget(env, monkeypatch):
    monkeypatch.setattr(settings, "google_api_key", "k")
    # 150 places packed around Virar -> first query hits the 60 cap and must split
    env.google_places = [
        {"id": f"P{i}", "displayName": {"text": f"Dry Fruit Shop {i}"},
         "location": {"latitude": VIRAR[0] + (i % 15 - 7) * 0.01, "longitude": VIRAR[1] + (i // 15 - 5) * 0.01}}
        for i in range(150)
    ]
    job_id = jobs.create_job({**VIRAR_SEARCH, "providers": ["google_places"]})
    run_sync(job_id)
    st = jobs.job_stats(job_id)
    assert st["unique_businesses"] == 150
    assert any("pageToken" in c for c in env.google_calls)           # paginated
    assert len(env.google_calls) > 3                                 # split into tiles

    monkeypatch.setattr(settings, "google_max_requests_per_job", 2)
    job2 = jobs.create_job({**VIRAR_SEARCH, "providers": ["google_places"]})
    run_sync(job2)
    j = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job2,)).fetchone()
    assert any("budget" in w for w in json.loads(j["warnings"]))     # never claims full coverage


def test_retry_then_success(env):
    env.overpass_fail = 2       # two 504s, then OK -> retried with backoff
    job_id = jobs.create_job(VIRAR_SEARCH)
    run_sync(job_id)
    assert db.get_conn().execute("SELECT status FROM search_jobs WHERE id=?", (job_id,)).fetchone()[0] == "completed"


def test_provider_down_marks_job_failed_and_resumable(env):
    env.overpass_always_fail = True
    job_id = jobs.create_job(VIRAR_SEARCH)
    run_sync(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    assert job["status"] == "failed" and "500" in job["error"]

    env.overpass_always_fail = False
    jobs.resume_job(job_id)
    run_sync(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    assert job["status"] == "completed" and json.loads(job["stats"])["unique_businesses"] == 5


def test_partial_results_survive_interrupt(env):
    job_id = jobs.create_job({**VIRAR_SEARCH, "keywords": "Dry Fruits, Sweet Shops"})
    first = db.get_conn().execute("SELECT * FROM search_tasks WHERE job_id=? ORDER BY id LIMIT 1", (job_id,)).fetchone()
    jobs.run_task(dict(first))                       # one task done, then "crash"
    with db.tx() as c:
        c.execute("UPDATE search_jobs SET status='running' WHERE id=?", (job_id,))
        c.execute("UPDATE search_tasks SET status='running' WHERE id<>? AND job_id=?", (first["id"], job_id))
    assert queries.count(queries.LeadFilter(job_id=job_id)) == 5     # partial results saved
    run_sync(job_id)                                                  # restart resumes
    assert jobs.job_stats(job_id)["tasks_done"] == 2


def test_input_validation(env):
    with TestClient(app) as client:
        assert client.post("/api/jobs", json={"locations": [], "keywords": "x"}).status_code == 400
        bad = {"locations": [{"lat": 51.5, "lon": -0.1, "radius_km": 5}], "keywords": "x"}
        assert "outside India" in client.post("/api/jobs", json=bad).json()["detail"]
        big = {"locations": [{"lat": 19.4, "lon": 72.8, "radius_km": 500}], "keywords": "x"}
        assert client.post("/api/jobs", json=big).status_code == 400
        nokey = {**VIRAR_SEARCH, "providers": ["google_places"]}
        assert "not configured" in client.post("/api/jobs", json=nokey).json()["detail"]


def test_table_pagination_sort_and_filters(env):
    job_id = jobs.create_job(VIRAR_SEARCH)
    run_sync(job_id)
    with TestClient(app) as client:
        p1 = client.get("/api/leads", params={"job_id": job_id, "page_size": 2, "page": 1, "sort": "name"}).json()
        p3 = client.get("/api/leads", params={"job_id": job_id, "page_size": 2, "page": 3, "sort": "name"}).json()
        assert p1["total"] == 5 and len(p1["items"]) == 2 and len(p3["items"]) == 1
        assert p1["items"][0]["name"] <= p1["items"][1]["name"]
        assert client.get("/api/leads", params={"has_phone": 1}).json()["total"] == 2
        assert client.get("/api/leads", params={"has_website": 1}).json()["total"] == 1
        assert client.get("/api/leads", params={"q": "Kaju"}).json()["total"] == 1
        near = client.get("/api/leads", params={"job_id": job_id, "max_distance_km": 3, "sort": "distance"}).json()
        assert all(i["distance_km"] <= 3 for i in near["items"]) and near["total"] == 3
        assert client.get("/api/leads", params={"state": "Maharashtra"}).json()["total"] == 5
        assert client.get("/api/leads", params={"city": "Virar"}).json()["total"] == 5
        dash = client.get("/api/dashboard").json()
        assert dash["unique_businesses"] == 5 and dash["search_jobs"] == 1


def test_export_filters(env, tmp_path):
    job_id = jobs.create_job(VIRAR_SEARCH)
    run_sync(job_id)
    path, n = export.build_workbook(queries.LeadFilter(has_phone=True), path=tmp_path / "p.xlsx")
    assert n == 2
    ids = [r["id"] for r in queries.fetch(queries.LeadFilter(), limit=2)]
    path, n = export.build_workbook(queries.LeadFilter(ids=ids), path=tmp_path / "s.xlsx")
    assert n == 2
    two = jobs.create_job({**VIRAR_SEARCH, "locations": VIRAR_SEARCH["locations"] + [
        {"locality": "Nalasopara", "lat": 19.4183, "lon": 72.8190, "radius_km": 10}]})
    run_sync(two)
    _, n_all = export.build_workbook(queries.LeadFilter(job_id=two), unique=False, path=tmp_path / "a.xlsx")
    _, n_uni = export.build_workbook(queries.LeadFilter(job_id=two), unique=True, path=tmp_path / "u.xlsx")
    hits = db.get_conn().execute("SELECT COUNT(*) FROM search_results WHERE job_id=?", (two,)).fetchone()[0]
    assert n_uni == 5 and n_all == hits > n_uni   # one row per hit vs. unique businesses
    _, n_none = export.build_workbook(queries.LeadFilter(city="Pune"), path=tmp_path / "e.xlsx")
    assert n_none == 0
    ws = load_workbook(tmp_path / "e.xlsx")["Business Leads"]
    assert [c.value for c in ws[1]] == export.LEAD_COLUMNS   # empty export still has headers


def test_formula_injection_is_neutralised(env, tmp_path):
    from app.normalize import from_osm
    from app.store import save_record
    job_id = jobs.create_job(VIRAR_SEARCH)
    loc = db.get_conn().execute("SELECT id FROM search_locations WHERE job_id=?", (job_id,)).fetchone()[0]
    rec = from_osm({"type": "node", "id": 9, "lat": VIRAR[0], "lon": VIRAR[1],
                    "tags": {"name": '=HYPERLINK("http://evil","x")', "shop": "nuts"}})
    save_record(rec, job_id=job_id, location_id=loc, keyword="Dry Fruits", distance_km=0)
    path, _ = export.build_workbook(queries.LeadFilter(), path=tmp_path / "f.xlsx")
    cell = load_workbook(path)["Business Leads"]["A2"]
    assert cell.data_type == "s" and cell.value.startswith("=HYPERLINK")


@pytest.mark.parametrize("n", [20000])
def test_large_export(env, tmp_path, n):
    ts = db.now_iso()
    with db.tx() as c:
        jid = c.execute("INSERT INTO search_jobs(name,status,providers,created_at) VALUES ('big','completed','[]',?)", (ts,)).lastrowid
        lid = c.execute("INSERT INTO search_locations(job_id,lat,lon,radius_km,state) VALUES (?,?,?,50,'Maharashtra')",
                        (jid, *VIRAR)).lastrowid
        for i in range(n):
            bid = c.execute(
                "INSERT INTO businesses(name,name_norm,lat,lon,phone,primary_source,first_seen_at,updated_at,field_sources)"
                " VALUES (?,?,?,?,?,'osm',?,?,'{}')",
                (f"Shop {i}", f"shop {i}", VIRAR[0] + i * 1e-5, VIRAR[1], f"+91 90000 {i:05d}", ts, ts)).lastrowid
            c.execute("INSERT INTO business_sources(business_id,provider,provider_id,raw_json,extracted_at)"
                      " VALUES (?,?,?,?,?)", (bid, "osm", f"node/{i}", json.dumps({"tags": {"name": f"Shop {i}"}}), ts))
            c.execute("INSERT INTO search_results VALUES (?,?,?,?,?,?,?)", (jid, bid, lid, "x", "osm", 1.0, ts))
    t0 = time.time()
    path, rows = export.build_workbook(queries.LeadFilter(job_id=jid), path=tmp_path / "big.xlsx")
    took = time.time() - t0
    assert rows == n and took < 60, took
    ws = load_workbook(path, read_only=True)["Business Leads"]
    assert sum(1 for _ in ws.iter_rows(values_only=True)) == n + 1


# ---------------------------------------------------------------- whole-area search (no radius)

def test_whole_state_search_without_radius(env, tmp_path):
    job_id = jobs.create_job({"locations": [{"mode": "area", "state": "Maharashtra"}], "keywords": "Dry Fruits"})
    run_sync(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    assert job["status"] == "completed", job["error"]
    q = env.overpass_calls[-1]
    assert "(area.a);" in q and '["name"="Maharashtra"]' in q       # exact state boundary, no bbox
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=job_id), limit=None)}
    assert {"Wada Road Dry Fruits", "Thane Dry Fruit House", "Shree Krishna Dry Fruits"} <= names
    assert len(names) == 7                                           # node+way Krishna still merged
    loc = db.get_conn().execute("SELECT * FROM search_locations WHERE job_id=?", (job_id,)).fetchone()
    assert loc["mode"] == "area" and loc["radius_km"] == 0
    path, _ = export.build_workbook(queries.LeadFilter(job_id=job_id), path=tmp_path / "state.xlsx")
    summ = list(load_workbook(path)["Search Summary"].iter_rows(min_row=2, values_only=True))
    assert summ[0][13] == "Entire area"


def test_all_india_is_one_location_and_osm_splits_into_states(env):
    job_id = jobs.create_job({"locations": [{"mode": "area"}], "keywords": "Dry Fruits"})
    locs = db.get_conn().execute("SELECT * FROM search_locations WHERE job_id=?", (job_id,)).fetchall()
    assert len(locs) == 1 and locs[0]["state"] is None and locs[0]["label"] == "India"
    assert jobs.job_stats(job_id)["tasks_total"] == 1
    assert "all of India" in db.get_conn().execute("SELECT name FROM search_jobs WHERE id=?", (job_id,)).fetchone()[0]
    run_sync(job_id)
    state_queries = [q for q in env.overpass_calls if '"admin_level"="4"' in q and "(area.a);" in q]
    assert len(state_queries) == 36                                  # one OSM query per state
    assert jobs.job_stats(job_id)["unique_businesses"] == 7


def test_district_and_city_area_search(env):
    jid = jobs.create_job({"locations": [{"mode": "area", "state": "Maharashtra", "district": "Palghar"}],
                           "keywords": "Dry Fruits"})
    run_sync(jid)
    assert "area(3600000001)->.a;" in env.overpass_calls[-1]          # Palghar district relation
    assert jobs.job_stats(jid)["tasks_done"] == 1
    cid = jobs.create_job({"locations": [{"mode": "area", "state": "Maharashtra", "city": "Virar"}],
                           "keywords": "Dry Fruits"})
    run_sync(cid)
    assert f"area({3600000000 + 1950884})->.a;" in env.overpass_calls[-1]   # city boundary from Nominatim
    with pytest.raises(jobs.JobInputError):
        jobs.create_job({"locations": [{"mode": "area", "state": "Atlantis"}], "keywords": "x"})


def test_dense_state_splits_into_districts(env):
    env.overpass_timeout_if = '"admin_level"="4"'                    # whole-state query times out
    jid = jobs.create_job({"locations": [{"mode": "area", "state": "Maharashtra"}], "keywords": "Dry Fruits"})
    run_sync(jid)
    calls = env.overpass_calls
    assert any("area(3600000001)" in c for c in calls) and any("area(3600000002)" in c for c in calls)
    assert jobs.job_stats(jid)["unique_businesses"] == 7


# ---------------------------------------------------------------- Overture provider (real DuckDB query on local GeoParquet)

@pytest.fixture()
def overture_env(env, tmp_path, monkeypatch):
    from tests.fakes import write_overture_parquet
    monkeypatch.setattr(settings, "overture_path", write_overture_parquet(tmp_path))
    monkeypatch.setattr(settings, "overture_enabled", True)
    return env


def test_overture_search_merges_and_filters(overture_env, tmp_path):
    assert "overture" in jobs.available_providers()
    job_id = jobs.create_job({**VIRAR_SEARCH, "providers": ["osm", "overture"]})
    run_sync(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    assert job["status"] == "completed", job["error"]
    rows = {r["name"]: r for r in queries.fetch(queries.LeadFilter(job_id=job_id), limit=None)}
    assert "Navjeevan Dry Fruits & Masala" in rows and "श्री मेवा भंडार Dry Fruits" in rows
    assert "Ghost Dry Fruits" not in rows and "Closed Dry Fruits" not in rows   # low confidence / closed
    assert "Pune Dry Fruit Centre" not in rows and "Iyengar's" not in rows        # outside area / other keyword
    # Overture "Krishna Dryfruits" has the same phone as OSM "Shree Krishna Dry Fruits" 10 m away -> merged
    # (Overture now runs first, so the merged row carries Overture's name; OSM is attached as a 2nd source)
    krishna = [r for n, r in rows.items() if "krishna" in n.lower()]
    assert len(krishna) == 1
    k = krishna[0]
    srcs = queries.sources_for([k["id"]])[k["id"]]
    assert {s["provider"] for s in srcs} == {"osm", "overture"}
    n = rows["Navjeevan Dry Fruits & Masala"]
    assert n["phone"] == "+91 99300 22222" and n["website"] == "https://navjeevandryfruits.in"
    assert n["postcode"] == "401303" and n["food_category"] == "overture:grocery_store"
    assert abs(n["lat"] - 19.4410) < 1e-4
    path, _ = export.build_workbook(queries.LeadFilter(job_id=job_id), path=tmp_path / "ov.xlsx")
    wb = load_workbook(path)
    lead = {r[0]: r for r in wb["Business Leads"].iter_rows(min_row=2, values_only=True)}
    tags = json.loads(lead["Navjeevan Dry Fruits & Masala"][18])
    assert tags["overture:ov-navjeevan"]["emails"] == ["sales@navjeevan.in"]       # kept in source tags
    src = [r for r in wb["Source Information"].iter_rows(min_row=2, values_only=True) if r[2] == "overture"]
    assert src and "Overture Maps Foundation" in src[0][5] and "meta" in src[0][5]


def test_overture_taxonomy_match_and_area_mode(overture_env):
    jid = jobs.create_job({"locations": [{"mode": "area", "state": "Maharashtra"}], "keywords": "Bakeries",
                           "providers": ["overture"]})
    run_sync(jid)
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=jid), limit=None)}
    assert names == {"Iyengar's"}                                     # found via taxonomy 'bakery'


def test_overture_keyword_is_a_parameter_not_sql(overture_env):
    jid = jobs.create_job({**VIRAR_SEARCH, "keywords": "x') OR 1=1 --", "providers": ["overture"]})
    run_sync(jid)
    assert jobs.job_stats(jid)["unique_businesses"] == 0              # injection attempt matches nothing


def test_overture_unavailable_is_reported(env, monkeypatch):
    monkeypatch.setattr(settings, "overture_enabled", False)
    assert "overture" not in jobs.available_providers()
    with TestClient(app) as client:
        r = client.post("/api/jobs", json={**VIRAR_SEARCH, "providers": ["overture"]})
        assert r.status_code == 400 and "not configured" in r.json()["detail"]


def test_overture_one_scan_for_all_keywords(overture_env, monkeypatch):
    from app.providers import overture
    scans = []
    real = overture._connect
    monkeypatch.setattr(overture, "_connect", lambda: scans.append(1) or real())
    jid = jobs.create_job({**VIRAR_SEARCH, "keywords": "Dry Fruits, Bakeries, Sweet Shops", "providers": ["overture"]})
    run_sync(jid)
    assert len(scans) == 1                                            # 3 keywords, ONE scan
    st = jobs.job_stats(jid)
    assert st["tasks_done"] == 3 and st["tasks_failed"] == 0
    assert queries.count(queries.LeadFilter(job_id=jid, keyword="Bakeries")) == 1
    assert queries.count(queries.LeadFilter(job_id=jid, keyword="Sweet Shops")) == 0


def test_overture_whole_india_one_scan_indian_addresses_only(overture_env):
    jid = jobs.create_job({"locations": [{"mode": "area"}], "keywords": "Dry Fruits", "providers": ["overture"]})
    run_sync(jid)
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=jid), limit=None)}
    assert "Chandni Chowk Dry Fruits" in names and "Navjeevan Dry Fruits & Masala" in names
    assert "Lahore Dry Fruits" not in names and "Unknown Dry Fruits" not in names   # Pakistan / no address


def test_same_phone_similar_name_merged_within_5km(overture_env):
    jid = jobs.create_job({**VIRAR_SEARCH, "providers": ["overture"]})
    run_sync(jid)
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=jid), limit=None)}
    assert "Navjeevan Dry Fruits & Masala" in names and "Navjeevan Dryfruits and Masala" not in names
    m = db.get_conn().execute("SELECT match_method FROM business_sources WHERE provider_id='ov-navjeevan2'").fetchone()
    assert m[0] == "phone_name"


# ---------------------------------------------------------------- cancel, time budget, ordering

def test_cancel_stops_a_running_step_quickly(env, monkeypatch):
    env.overpass_always_fail = True               # servers "busy": the step would normally keep retrying
    job_id = jobs.create_job({**VIRAR_SEARCH, "keywords": "Dry Fruits, Bakeries"})
    real = env._overpass
    def busy_then_user_cancels(request):
        jobs.cancel_job(job_id)                     # user clicks Cancel while the step is waiting
        return real(request)
    monkeypatch.setattr(env, "_overpass", busy_then_user_cancels)
    run_sync(job_id)
    assert len(env.overpass_calls) <= 2             # stopped at the next check, not after all retry rounds
    job = db.get_conn().execute("SELECT status FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    tasks = [r[0] for r in db.get_conn().execute("SELECT status FROM search_tasks WHERE job_id=?", (job_id,))]
    assert job["status"] == "cancelled" and set(tasks) == {"pending"}   # resumable later


def test_busy_osm_gives_up_within_time_budget(env, monkeypatch):
    monkeypatch.setattr(settings, "osm_max_seconds", 0)
    env.overpass_always_fail = True
    job_id = jobs.create_job(VIRAR_SEARCH)
    run_sync(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    assert job["status"] == "failed" and "Retry failed" in job["error"] and len(env.overpass_calls) <= 1


def test_cancel_active_keeps_the_chosen_job(env):
    a = jobs.create_job(VIRAR_SEARCH)
    b = jobs.create_job(VIRAR_SEARCH)
    with TestClient(app) as client:
        assert client.get(f"/api/jobs/{b}").json()["waiting_for"] == [a]
        assert client.post(f"/api/jobs/cancel-active?except_id={b}").json()["cancelled"] == [a]
    st = dict(db.get_conn().execute("SELECT id, status FROM search_jobs").fetchall())
    assert st[a] == "cancelled" and st[b] == "queued"


def test_overture_runs_before_osm(overture_env):
    order = []
    real = jobs.run_task
    jid = jobs.create_job({**VIRAR_SEARCH, "providers": ["osm", "overture"]})
    import app.jobs as J
    J.run_task = lambda t: (order.append(t["provider"]), real(t))[1]
    try:
        run_sync(jid)
    finally:
        J.run_task = real
    assert order == ["overture", "osm"]


def test_local_india_copy_is_built_and_used(env, tmp_path, monkeypatch):
    from app.providers import overture
    from tests.fakes import write_overture_parquet
    src = write_overture_parquet(tmp_path)
    monkeypatch.setattr(settings, "overture_enabled", True)
    meta = overture.build_local(source=src)
    st = overture.local_status()
    assert st["exists"] and st["rows"] == meta["rows"] == 8   # 11 minus closed, Pakistani and no-address places
    assert not (settings.db_path.parent / "overture_india.parquet.part").exists()
    assert overture.data_path() == str(overture.local_file())       # searches now read the local copy
    jid = jobs.create_job({**VIRAR_SEARCH, "providers": ["overture"]})
    run_sync(jid)
    names = {r["name"] for r in queries.fetch(queries.LeadFilter(job_id=jid), limit=None)}
    assert "Navjeevan Dry Fruits & Masala" in names and "Ghost Dry Fruits" not in names
    warnings = db.get_conn().execute("SELECT warnings FROM search_jobs WHERE id=?", (jid,)).fetchone()[0]
    assert "read from the cloud" not in warnings


def test_failed_download_keeps_existing_copy(env, tmp_path, monkeypatch):
    from app.providers import overture
    monkeypatch.setattr(settings, "overture_enabled", True)
    good = overture.local_file()
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_bytes(b"existing copy")
    with pytest.raises(Exception):
        overture.build_local(source=str(tmp_path / "missing.parquet"))
    assert good.read_bytes() == b"existing copy" and overture.local_status()["error"]
