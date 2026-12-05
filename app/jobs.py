"""Search jobs: create, run in the background, track progress, resume after restart.

A job is split into tasks of (location x keyword x provider). Each task's
results are committed as soon as it finishes, so partial results survive a
crash and a restarted server continues with the remaining tasks.
"""
from __future__ import annotations

import logging
import queue
import threading
import traceback

from . import db
from .config import settings
from .geo import circle_bbox, haversine_km
from .http import Cancelled, ProviderError
from .http import ctx as http_ctx
from .india import MAX_RADIUS_KM, STATE_BY_NAME, STATES
from .keywords import split_keywords
from .providers import geocode, google_places, osm, overture
from .store import save_many, save_record

log = logging.getLogger("leads.jobs")

PROVIDERS = {
    "osm": "OpenStreetMap (Overpass)",
    "overture": "Overture Maps Places (free open data)",
    "google_places": "Google Places API",
}
MAX_TASK_ATTEMPTS = 2

_queue: "queue.Queue[int]" = queue.Queue()
_workers: list[threading.Thread] = []
_budgets: dict[int, google_places.Budget] = {}
_active: set[int] = set()
_cancelled: set[int] = set()  # checked by running steps so Cancel works within seconds
_active_lock = threading.Lock()


class JobInputError(ValueError):
    pass


def available_providers() -> list[str]:
    return (["osm"] + (["overture"] if overture.available()[0] else [])
            + (["google_places"] if settings.google_enabled else []))


def create_job(payload: dict) -> int:
    locations = payload.get("locations") or []
    keywords = payload.get("keywords")
    if isinstance(keywords, str):
        keywords = split_keywords(keywords)
    keywords = split_keywords(",".join(keywords or []))
    providers = [p for p in (payload.get("providers") or available_providers()) if p in PROVIDERS]
    if not locations:
        raise JobInputError("Choose at least one search location.")
    if not keywords:
        raise JobInputError("Enter at least one business keyword.")
    for p in providers:
        if p not in available_providers():
            raise JobInputError(f"Provider '{p}' is not configured.")
    if not providers:
        raise JobInputError("Choose at least one data provider.")
    expanded = []
    for loc in locations:
        if loc.get("mode") == "area":
            # Whole area: India (-> every state), a state, a district or a city. No radius.
            if loc.get("state") and loc["state"].lower() not in STATE_BY_NAME:
                raise JobInputError(f"Unknown state '{loc['state']}'.")
            if not loc.get("state"):
                # All India = ONE location. Overture/Google scan the whole country at once;
                # OpenStreetMap is split into states automatically when the task runs.
                expanded.append({"mode": "area", "country": "India", "state": None, "district": None,
                                 "city": None, "locality": None, "radius_km": 0, "label": "India",
                                 "lat": 22.5, "lon": 79.0})
                continue
            for t in [loc]:
                st = STATE_BY_NAME[t["state"].lower()]
                expanded.append({
                    "mode": "area", "country": "India", "state": st["name"], "district": t.get("district") or None,
                    "city": t.get("city") or None, "locality": None, "radius_km": 0,
                    "label": ", ".join(p for p in [t.get("city"), t.get("district"), st["name"]] if p),
                    "lat": st["lat"], "lon": st["lon"],  # replaced by the real centre when the task runs
                })
            continue
        try:
            lat, lon, r = float(loc["lat"]), float(loc["lon"]), float(loc["radius_km"])
        except (KeyError, TypeError, ValueError):
            raise JobInputError("Each location needs lat, lon and radius_km (or mode 'area').")
        if not (6 <= lat <= 37.5 and 68 <= lon <= 97.5):
            raise JobInputError(f"Location {lat},{lon} is outside India.")
        if not (0.1 <= r <= MAX_RADIUS_KM):
            raise JobInputError(f"Radius must be between 0.1 and {MAX_RADIUS_KM} km.")
        expanded.append({**loc, "mode": "radius"})
    locations = expanded

    ts = db.now_iso()
    name = payload.get("name") or (
        f"{', '.join(keywords)} – " + "; ".join(
            (f"all of {l['label']}" if l["mode"] == "area" else
             f"{l.get('locality') or l.get('city') or l.get('label') or 'map point'} {l['radius_km']} km")
            for l in locations
        )
    )
    with db.tx() as conn:
        job_id = conn.execute(
            "INSERT INTO search_jobs(name, status, providers, created_at) VALUES (?,?,?,?)",
            (name[:200], "queued", db.dumps(providers), ts),
        ).lastrowid
        loc_ids = []
        for loc in locations:
            loc_ids.append(conn.execute(
                "INSERT INTO search_locations(job_id, country, state, district, city, locality, label, lat, lon,"
                " radius_km, mode) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, loc.get("country") or "India", loc.get("state"), loc.get("district"), loc.get("city"),
                 loc.get("locality"), loc.get("label"), float(loc["lat"]), float(loc["lon"]),
                 float(loc["radius_km"]), loc["mode"]),
            ).lastrowid)
        kw_ids = [conn.execute("INSERT INTO search_keywords(job_id, keyword) VALUES (?,?)", (job_id, k)).lastrowid
                  for k in keywords]
        n = 0
        for lid in loc_ids:
            for kid in kw_ids:
                for p in providers:
                    conn.execute(
                        "INSERT INTO search_tasks(job_id, location_id, keyword_id, provider, updated_at) VALUES (?,?,?,?,?)",
                        (job_id, lid, kid, p, ts),
                    )
                    n += 1
        conn.execute("UPDATE search_jobs SET progress_total=? WHERE id=?", (n, job_id))
    enqueue(job_id)
    return job_id


def enqueue(job_id: int) -> None:
    _queue.put(job_id)


def job_stats(job_id: int) -> dict:
    conn = db.get_conn()
    t = conn.execute(
        "SELECT COALESCE(SUM(raw_count),0) raw, COALESCE(SUM(inside_count),0) inside,"
        " COALESCE(SUM(outside_count),0) outside, COALESCE(SUM(requests),0) requests,"
        " SUM(status='done') done, SUM(status='failed') failed, COUNT(*) total FROM search_tasks WHERE job_id=?",
        (job_id,),
    ).fetchone()
    b = conn.execute(
        "SELECT COUNT(*) uniq,"
        " SUM(b.phone IS NOT NULL AND b.phone<>'') phone,"
        " SUM(b.website IS NOT NULL AND b.website<>'') web,"
        " COUNT(DISTINCT b.city_locality) cities"
        " FROM businesses b WHERE b.id IN (SELECT business_id FROM search_results WHERE job_id=?)",
        (job_id,),
    ).fetchone()
    unique = b["uniq"] or 0
    return {
        "total_discovered": t["raw"],
        "inside_radius": t["inside"],
        "outside_radius": t["outside"],
        "unique_businesses": unique,
        "duplicate_records": max(0, t["inside"] - unique),
        "with_phone": b["phone"] or 0,
        "with_website": b["web"] or 0,
        "localities": b["cities"] or 0,
        "requests": t["requests"],
        "tasks_done": t["done"] or 0,
        "tasks_failed": t["failed"] or 0,
        "tasks_total": t["total"],
    }


def _add_warning(job_id: int, msg: str) -> None:
    with db.tx() as conn:
        row = conn.execute("SELECT warnings FROM search_jobs WHERE id=?", (job_id,)).fetchone()
        warnings = db.loads(row["warnings"], [])
        if msg not in warnings:
            warnings.append(msg)
            conn.execute("UPDATE search_jobs SET warnings=? WHERE id=?", (db.dumps(warnings), job_id))


def _scope(loc) -> dict:
    """Where a location searches: centre, rectangle, optional admin area, and filters."""
    if loc["mode"] != "area":
        return {"lat": loc["lat"], "lon": loc["lon"], "radius": loc["radius_km"], "area": None,
                "bbox": circle_bbox(loc["lat"], loc["lon"], loc["radius_km"]), "india": False, "label": loc["label"]}
    if not loc["state"]:  # All India
        return {"lat": 22.5, "lon": 79.0, "radius": None, "area": None, "bbox": overture.INDIA_BBOX,
                "india": True, "label": "India"}
    area = geocode.resolve_area(loc["state"], loc["district"], loc["city"])
    with db.tx() as c:  # store the real centre so distances and the map make sense
        c.execute("UPDATE search_locations SET lat=?, lon=? WHERE id=?", (area["lat"], area["lon"], loc["id"]))
    return {"lat": area["lat"], "lon": area["lon"], "radius": None, "area": area, "bbox": area["bbox"],
            "india": False, "label": area["label"]}


def _inside(sc: dict, rec) -> tuple[bool, float]:
    d = haversine_km(sc["lat"], sc["lon"], rec.lat, rec.lon)
    if sc["radius"] is not None:
        return d <= sc["radius"], d
    b = sc["bbox"]
    return (b is None or (b.south <= rec.lat <= b.north and b.west <= rec.lon <= b.east)), d


def _save_task(task: dict, loc, kw: str, sc: dict, records: list, requests: int, complete: bool) -> None:
    inside = outside = 0
    keep = []
    for rec in records:
        ok, d = _inside(sc, rec)
        if not ok:
            outside += 1
            continue
        inside += 1
        keep.append((rec, kw, d))
    results = save_many(keep, job_id=task["job_id"], location_id=loc["id"])
    merged = sum(1 for r in results if not r["new_business"])
    with db.tx() as c:
        c.execute(
            "UPDATE search_tasks SET status='done', raw_count=?, inside_count=?, outside_count=?, merged_count=?,"
            " requests=requests+?, note=?, error=NULL, updated_at=? WHERE id=?",
            (len(records), inside, outside, merged, requests,
             "complete" if complete else "incomplete", db.now_iso(), task["id"]),
        )


def _run_overture_group(task: dict, loc, sc: dict) -> None:
    """Overture: one scan of the area answers every keyword of this location at once.
    The sibling tasks (same location, other keywords) are completed in the same pass."""
    conn = db.get_conn()
    group = [dict(r) for r in conn.execute(
        "SELECT t.*, k.keyword FROM search_tasks t JOIN search_keywords k ON k.id=t.keyword_id"
        " WHERE t.job_id=? AND t.location_id=? AND t.provider='overture' AND (t.id=? OR t.status='pending')",
        (task["job_id"], task["location_id"], task["id"]),
    )]
    if sc["bbox"] is None:
        raise ProviderError(f"No boundary rectangle for {sc['label']}; Overture search skipped.", retryable=False)
    outcome, matched = overture.search_multi(sc["bbox"], [g["keyword"] for g in group], whole_india=sc["india"])
    if sc["area"] is not None or sc["india"]:
        outcome.notes.append(f"Overture: '{sc['label']}' searched by its bounding rectangle"
                             + (" (Indian addresses only)." if sc["india"] else
                                "; a few places just outside the boundary may be included."))
    for note in outcome.notes:
        _add_warning(task["job_id"], note)
    for g in group:
        recs = [r for r, kws in zip(outcome.records, matched) if g["keyword"] in kws]
        _save_task(g, loc, g["keyword"], sc, recs, 1 if g["id"] == task["id"] else 0, outcome.complete)


def run_task(task: dict) -> None:
    conn = db.get_conn()
    loc = conn.execute("SELECT * FROM search_locations WHERE id=?", (task["location_id"],)).fetchone()
    kw = conn.execute("SELECT keyword FROM search_keywords WHERE id=?", (task["keyword_id"],)).fetchone()["keyword"]
    budget = _budgets.setdefault(task["job_id"], google_places.Budget(settings.google_max_requests_per_job))
    sc = _scope(loc)

    if task["provider"] == "overture":
        return _run_overture_group(task, loc, sc)

    if task["provider"] == "osm":
        if sc["india"]:  # whole country: one OSM search per state, keep going if one fails
            outcome = osm.SearchOutcome()
            for st in STATES:
                try:
                    part = osm.search_area(geocode.resolve_area(st["name"]), kw)
                except ProviderError as exc:
                    outcome.complete = False
                    outcome.notes.append(f"OSM: {st['name']} could not be searched ({str(exc)[:80]}).")
                    continue
                outcome.records += part.records
                outcome.requests += part.requests
                outcome.notes += [n for n in part.notes if n not in outcome.notes]
                outcome.complete &= part.complete
        elif sc["area"] is not None:
            outcome = osm.search_area(sc["area"], kw)
        else:
            outcome = osm.search(sc["lat"], sc["lon"], sc["radius"], kw)
    else:  # google_places
        if sc["radius"] is not None:
            outcome = google_places.search(sc["lat"], sc["lon"], sc["radius"], kw, budget)
        elif sc["bbox"] is not None:
            outcome = google_places.search_bbox(sc["bbox"], kw, budget)
            outcome.notes.append(f"Google: '{sc['label']}' searched by its bounding rectangle; a few places "
                                 "just outside the boundary may be included.")
        else:
            raise ProviderError(f"No boundary rectangle for {sc['label']}; Google search skipped.", retryable=False)

    for note in outcome.notes:
        _add_warning(task["job_id"], note)
    _save_task(task, loc, kw, sc, outcome.records, outcome.requests, outcome.complete)


def run_job(job_id: int) -> None:
    conn = db.get_conn()
    job = conn.execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] in ("completed", "cancelled", "failed", "partial"):
        return
    with db.tx() as c:
        c.execute("UPDATE search_jobs SET status='running', started_at=COALESCE(started_at, ?) WHERE id=?",
                  (db.now_iso(), job_id))
        c.execute("UPDATE search_tasks SET status='pending' WHERE job_id=? AND status='running'", (job_id,))

    while True:
        status = conn.execute("SELECT status FROM search_jobs WHERE id=?", (job_id,)).fetchone()["status"]
        if status == "cancelled":
            return
        task = conn.execute(
            # Fast, rich sources first: Overture, then Google, then the slow public OpenStreetMap servers.
            "SELECT * FROM search_tasks WHERE job_id=? AND status='pending'"
            " ORDER BY CASE provider WHEN 'overture' THEN 0 WHEN 'google_places' THEN 1 ELSE 2 END, id LIMIT 1",
            (job_id,)
        ).fetchone()
        if not task:
            break
        task = dict(task)
        with db.tx() as c:
            c.execute("UPDATE search_tasks SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
                      (db.now_iso(), task["id"]))
        http_ctx.cancelled = lambda j=job_id: j in _cancelled
        try:
            run_task(task)
        except Cancelled:
            with db.tx() as c:  # leave the step pending so "Resume" can redo it
                c.execute("UPDATE search_tasks SET status='pending', updated_at=? WHERE id=?", (db.now_iso(), task["id"]))
            _update_progress(job_id)
            return
        except Exception as exc:  # noqa: BLE001 - one task must not kill the job
            log.error("task %s failed: %s\n%s", task["id"], exc, traceback.format_exc())
            retry = isinstance(exc, ProviderError) and exc.retryable and task["attempts"] + 1 < MAX_TASK_ATTEMPTS
            with db.tx() as c:
                c.execute("UPDATE search_tasks SET status=?, error=?, updated_at=? WHERE id=?",
                          ("pending" if retry else "failed", str(exc)[:500], db.now_iso(), task["id"]))
        _update_progress(job_id)

    stats = job_stats(job_id)
    if stats["tasks_failed"] == 0:
        final = "completed"
    elif stats["tasks_done"] > 0:
        final = "partial"
    else:
        final = "failed"
    err = None
    if stats["tasks_failed"]:
        rows = conn.execute("SELECT DISTINCT error FROM search_tasks WHERE job_id=? AND status='failed'",
                            (job_id,)).fetchall()
        err = " | ".join(r["error"] for r in rows if r["error"])[:1000]
    with db.tx() as c:
        c.execute("UPDATE search_jobs SET status=?, finished_at=?, stats=?, error=? WHERE id=?",
                  (final, db.now_iso(), db.dumps(stats), err, job_id))
    _budgets.pop(job_id, None)


def _update_progress(job_id: int) -> None:
    stats = job_stats(job_id)
    with db.tx() as c:
        c.execute("UPDATE search_jobs SET progress_done=?, stats=? WHERE id=?",
                  (stats["tasks_done"] + stats["tasks_failed"], db.dumps(stats), job_id))


def cancel_job(job_id: int) -> None:
    _cancelled.add(job_id)  # a running step notices this within about a second
    stats = job_stats(job_id)
    with db.tx() as c:
        c.execute("UPDATE search_jobs SET status='cancelled', finished_at=?, stats=? WHERE id=? AND status IN ('queued','running')",
                  (db.now_iso(), db.dumps(stats), job_id))
        c.execute("UPDATE search_tasks SET status='pending' WHERE job_id=? AND status='running'", (job_id,))


def cancel_active(except_id: int | None = None) -> list[int]:
    """Cancel every queued or running job (optionally keeping one)."""
    ids = [r["id"] for r in db.get_conn().execute("SELECT id FROM search_jobs WHERE status IN ('queued','running')")
           if r["id"] != except_id]
    for i in ids:
        cancel_job(i)
    return ids


def resume_job(job_id: int) -> None:
    """Retry failed tasks / continue a cancelled or partial job."""
    _cancelled.discard(job_id)
    with db.tx() as c:
        c.execute("UPDATE search_tasks SET status='pending', attempts=0 WHERE job_id=? AND status IN ('failed','running')",
                  (job_id,))
        c.execute("UPDATE search_jobs SET status='queued', finished_at=NULL, error=NULL WHERE id=?", (job_id,))
    enqueue(job_id)


def _worker() -> None:
    while True:
        job_id = _queue.get()
        with _active_lock:
            busy = job_id in _active
            _active.add(job_id)
        if busy:  # already being processed by another worker
            _queue.task_done()
            continue
        try:
            run_job(job_id)
        except Exception:  # noqa: BLE001
            log.exception("job %s crashed", job_id)
            with db.tx() as c:
                c.execute("UPDATE search_jobs SET status='failed', error=? WHERE id=?",
                          (traceback.format_exc()[-1000:], job_id))
        finally:
            with _active_lock:
                _active.discard(job_id)
            _queue.task_done()


def start_workers() -> None:
    if _workers:
        return
    for _ in range(max(1, settings.worker_threads)):
        t = threading.Thread(target=_worker, daemon=True, name="lead-worker")
        t.start()
        _workers.append(t)
    # Resume anything interrupted by a restart.
    rows = db.get_conn().execute("SELECT id FROM search_jobs WHERE status IN ('queued','running') ORDER BY id").fetchall()
    for r in rows:
        enqueue(r["id"])


def wait_idle() -> None:
    """Block until the queue is empty (used by tests and the CLI)."""
    _queue.join()
