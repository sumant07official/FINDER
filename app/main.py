"""FastAPI app: JSON API + the dashboard (static files).

Run:  uvicorn app.main:app --port 8000
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import db, export, jobs, queries
from .config import BASE_DIR, settings
from .http import ProviderError
from .india import MAX_RADIUS_KM, RADIUS_OPTIONS_KM, STATES
from .providers import geocode, overture

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    jobs.start_workers()
    yield


app = FastAPI(title="Business Lead Finder", lifespan=lifespan)


@app.exception_handler(ProviderError)
async def provider_error(_: Request, exc: ProviderError):
    return JSONResponse({"detail": f"Map data provider unavailable: {exc}"}, status_code=502)


@app.exception_handler(jobs.JobInputError)
async def input_error(_: Request, exc: jobs.JobInputError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


# ------------------------------------------------------------------ config & locations

@app.get("/api/config")
def config():
    return {
        "providers": [{"id": p, "name": jobs.PROVIDERS[p], "enabled": p in jobs.available_providers(),
                       "note": overture.available()[1] if p == "overture" else None}
                      for p in jobs.PROVIDERS],
        "radius_options": RADIUS_OPTIONS_KM,
        "max_radius_km": MAX_RADIUS_KM,
        "osm_contact_set": bool(settings.contact_email),
        "google_max_requests_per_job": settings.google_max_requests_per_job,
        # Map-tile keys are meant to be used in the browser; restrict it to "basemaps" in ArcGIS.
        "esri_key": settings.esri_basemap_key or None,
    }


@app.get("/api/locations/states")
def states():
    return STATES


@app.get("/api/locations/districts")
def districts(state: str):
    return geocode.districts(state) or []


@app.get("/api/locations/cities")
def cities(state: str, district: str | None = None):
    return geocode.cities(state, district) or []


@app.get("/api/locations/localities")
def localities(state: str, lat: float, lon: float, district: str | None = None, km: float = 20):
    return geocode.localities(state, district, lat, lon, min(km, 40)) or []


@app.get("/api/locations/search")
def search_place(q: str = Query(min_length=2), state: str | None = None):
    return geocode.search_place(q, state)


@app.get("/api/locations/reverse")
def reverse(lat: float, lon: float):
    return geocode.reverse(lat, lon)


@app.get("/api/saved-locations")
def saved_locations():
    return [dict(r) for r in db.get_conn().execute("SELECT * FROM saved_locations ORDER BY id DESC")]


@app.post("/api/saved-locations")
async def save_location(request: Request):
    d = await request.json()
    try:
        vals = (str(d.get("label") or "Saved location")[:120], d.get("state"), d.get("district"), d.get("city"),
                d.get("locality"), float(d["lat"]), float(d["lon"]), float(d.get("radius_km") or 5), db.now_iso())
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "lat and lon are required")
    with db.tx() as c:
        new_id = c.execute(
            "INSERT INTO saved_locations(label,state,district,city,locality,lat,lon,radius_km,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)", vals).lastrowid
    return {"id": new_id}


@app.delete("/api/saved-locations/{loc_id}")
def delete_saved_location(loc_id: int):
    with db.tx() as c:
        c.execute("DELETE FROM saved_locations WHERE id=?", (loc_id,))
    return {"ok": True}


# ------------------------------------------------------------------ jobs

def _job_json(row) -> dict:
    conn = db.get_conn()
    d = dict(row)
    d["providers"] = db.loads(d["providers"], [])
    d["stats"] = db.loads(d["stats"], {})
    d["warnings"] = db.loads(d["warnings"], [])
    d["locations"] = [dict(r) for r in conn.execute("SELECT * FROM search_locations WHERE job_id=?", (d["id"],))]
    d["keywords"] = [r["keyword"] for r in conn.execute("SELECT keyword FROM search_keywords WHERE job_id=?", (d["id"],))]
    return d


@app.post("/api/jobs")
async def create_job(request: Request):
    job_id = await run_in_threadpool(jobs.create_job, await request.json())
    return {"id": job_id}


@app.get("/api/jobs")
def list_jobs(limit: int = 100):
    rows = db.get_conn().execute("SELECT * FROM search_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_job_json(r) for r in rows]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    row = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    d = _job_json(row)
    if d["status"] in ("queued", "running"):
        d["stats"] = jobs.job_stats(job_id)
    if d["status"] == "queued":
        d["waiting_for"] = [r["id"] for r in db.get_conn().execute(
            "SELECT id FROM search_jobs WHERE status IN ('queued','running') AND id<? ORDER BY id", (job_id,))]
    d["tasks"] = [dict(r) for r in db.get_conn().execute(
        "SELECT t.id, t.provider, t.status, t.raw_count, t.inside_count, t.outside_count, t.merged_count,"
        " t.requests, t.note, t.error, k.keyword, l.label, l.locality, l.city FROM search_tasks t"
        " JOIN search_keywords k ON k.id=t.keyword_id JOIN search_locations l ON l.id=t.location_id"
        " WHERE t.job_id=? ORDER BY t.id", (job_id,))]
    return d


@app.get("/api/overture/local")
def overture_local_status():
    return overture.local_status()


@app.post("/api/overture/local/build")
def overture_local_build():
    ok, why = overture.available()
    if not ok:
        raise HTTPException(400, f"Overture unavailable: {why}")
    if overture.local_status()["building"]:
        raise HTTPException(409, "A download is already running.")
    overture.build_local_async()
    return {"started": True}


@app.post("/api/jobs/cancel-active")
def cancel_active(except_id: int | None = None):
    return {"cancelled": jobs.cancel_active(except_id)}


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: int):
    jobs.cancel_job(job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/resume")
def resume(job_id: int):
    jobs.resume_job(job_id)
    return {"ok": True}


# ------------------------------------------------------------------ leads

def _lead_json(r, sources=None) -> dict:
    d = {k: r[k] for k in r.keys() if k not in ("name_norm", "phone_norm")}
    d["field_sources"] = db.loads(d.get("field_sources"), {})
    d["distance_km"] = round(r["dist"], 2) if r["dist"] is not None else None
    if sources is not None:
        d["sources"] = [{
            "provider": s["provider"], "provider_id": s["provider_id"], "source_url": s["source_url"],
            "attribution": s["attribution"], "extracted_at": s["extracted_at"], "match_method": s["match_method"],
            "raw": db.loads(s["raw_json"], {}),
        } for s in sources]
    return d


@app.get("/api/leads")
def list_leads(request: Request, page: int = 1, page_size: int = 50, sort: str = "name", desc: bool = False):
    f = queries.LeadFilter.from_params(dict(request.query_params))
    page_size = max(1, min(page_size, 500))
    total = queries.count(f)
    rows = queries.fetch(f, sort=sort, desc=desc, limit=page_size, offset=(max(1, page) - 1) * page_size).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [_lead_json(r) for r in rows]}


@app.get("/api/leads/map")
def map_points(request: Request, limit: int = 5000):
    f = queries.LeadFilter.from_params(dict(request.query_params))
    rows = queries.fetch(f, sort="name", limit=min(limit, 20000)).fetchall()
    return [{
        "id": r["id"], "name": r["name"], "lat": r["lat"], "lon": r["lon"], "category": r["food_category"],
        "keywords": r["keywords"], "phone": r["phone"], "website": r["website"], "rating": r["rating"],
        "address": r["full_address"],
    } for r in rows]


@app.get("/api/leads/{biz_id}")
def get_lead(biz_id: int):
    f = queries.LeadFilter(ids=[biz_id])
    row = queries.fetch(f, limit=1).fetchone()
    if not row:
        raise HTTPException(404, "Business not found")
    return _lead_json(row, queries.sources_for([biz_id]).get(biz_id, []))


@app.get("/api/categories")
def categories():
    conn = db.get_conn()
    kw = conn.execute(
        "SELECT keyword, COUNT(DISTINCT business_id) n FROM search_results GROUP BY lower(keyword) ORDER BY n DESC"
    ).fetchall()
    cats = conn.execute(
        "SELECT food_category, COUNT(*) n FROM businesses WHERE food_category IS NOT NULL"
        " GROUP BY food_category ORDER BY n DESC LIMIT 100"
    ).fetchall()
    return {"keywords": [dict(r) for r in kw], "source_categories": [dict(r) for r in cats]}


@app.get("/api/filters")
def filter_values():
    conn = db.get_conn()
    return {
        "states": [r[0] for r in conn.execute(
            "SELECT DISTINCT state FROM search_locations WHERE state IS NOT NULL ORDER BY state")],
        "cities": [r[0] for r in conn.execute(
            "SELECT DISTINCT COALESCE(locality, city) FROM search_locations WHERE COALESCE(locality, city) IS NOT NULL")],
        "keywords": [r[0] for r in conn.execute("SELECT DISTINCT keyword FROM search_keywords ORDER BY keyword")],
        "jobs": [{"id": r["id"], "name": r["name"]} for r in conn.execute(
            "SELECT id, name FROM search_jobs ORDER BY id DESC LIMIT 200")],
    }


@app.get("/api/dashboard")
def dashboard():
    conn = db.get_conn()
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "total_leads": one("SELECT COUNT(*) FROM search_results"),
        "unique_businesses": one("SELECT COUNT(*) FROM businesses"),
        "with_phone": one("SELECT COUNT(*) FROM businesses WHERE phone IS NOT NULL AND phone<>''"),
        "with_website": one("SELECT COUNT(*) FROM businesses WHERE website IS NOT NULL AND website<>''"),
        "cities_covered": one("SELECT COUNT(DISTINCT lower(COALESCE(locality, city, label))) FROM search_locations"),
        "search_jobs": one("SELECT COUNT(*) FROM search_jobs"),
        "recent_jobs": [_job_json(r) for r in conn.execute("SELECT * FROM search_jobs ORDER BY id DESC LIMIT 5")],
    }


# ------------------------------------------------------------------ export

@app.api_route("/api/export", methods=["GET", "POST"])
async def export_xlsx(request: Request):
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            params.update(await request.json())
        except ValueError:
            pass
    f = queries.LeadFilter.from_params(params)
    unique = str(params.get("unique", "true")).lower() not in ("0", "false", "no")
    path, n = await run_in_threadpool(export.build_workbook, f, unique)
    return FileResponse(
        path, filename=path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"X-Row-Count": str(n)},
    )


@app.get("/api/exports")
def export_history():
    return [dict(r) for r in db.get_conn().execute("SELECT * FROM export_history ORDER BY id DESC LIMIT 100")]


@app.get("/api/exports/{export_id}/download")
def download_export(export_id: int):
    row = db.get_conn().execute("SELECT filename FROM export_history WHERE id=?", (export_id,)).fetchone()
    path = settings.export_dir / row["filename"] if row else None
    if not path or not path.exists():
        raise HTTPException(404, "Export file not found")
    return FileResponse(path, filename=path.name)


# ------------------------------------------------------------------ UI

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")
