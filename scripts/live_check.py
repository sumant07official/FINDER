"""Live end-to-end check against the REAL providers (needs internet).

    python scripts/live_check.py                       # Virar, 25 km, "Dry Fruits"
    python scripts/live_check.py --keywords "Bakeries" --lat 18.52 --lon 73.86 --radius 5

Writes to a separate database (data/live_check.db) and saves an Excel file.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LEADS_DB_PATH", str(ROOT / "data" / "live_check.db"))

from app import db, export, jobs, queries  # noqa: E402
from app.providers import geocode  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="Maharashtra")
    ap.add_argument("--city", default="Mumbai")
    ap.add_argument("--locality", default="Virar")
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--radius", type=float, default=25)
    ap.add_argument("--keywords", default="Dry Fruits")
    ap.add_argument("--providers", default="", help="osm,overture,google_places (default: all configured)")
    ap.add_argument("--area", choices=["india", "state"], help="search all of India / all of --state (no radius)")
    a = ap.parse_args()

    db.init_db()
    lat, lon, district = a.lat, a.lon, None
    if a.area:
        loc = {"mode": "area", "state": a.state if a.area == "state" else None}
    elif lat is None:
        hits = geocode.search_place(a.locality, a.state)
        if not hits:
            sys.exit(f"Could not find '{a.locality}' in {a.state}")
        lat, lon, district = hits[0]["lat"], hits[0]["lon"], hits[0].get("district")
        print(f"Centre: {hits[0]['display_name']} ({lat:.5f}, {lon:.5f})")
    if not a.area:
        loc = {"state": a.state, "district": district, "city": a.city, "locality": a.locality,
               "lat": lat, "lon": lon, "radius_km": a.radius}

    t0 = time.time()
    job_id = jobs.create_job({
        "locations": [loc],
        "keywords": a.keywords,
        "providers": [p for p in a.providers.split(",") if p] or None,
    })
    jobs.run_job(job_id)
    job = db.get_conn().execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
    stats = jobs.job_stats(job_id)
    print(f"\nJob #{job_id}: {job['status']} in {time.time() - t0:.1f}s")
    for k, v in stats.items():
        print(f"  {k:20s} {v}")
    for w in db.loads(job["warnings"], []):
        print("  note:", w)
    if job["error"]:
        print("  error:", job["error"])

    for r in queries.fetch(queries.LeadFilter(job_id=job_id), sort="distance", limit=10):
        print(f"  {r['dist']:6.2f} km  {r['name'][:40]:40s}  {r['phone'] or '':18s} {r['osm_id'] or ''}")

    path, n = export.build_workbook(queries.LeadFilter(job_id=job_id))
    print(f"\nExcel: {path} ({n} rows)")


if __name__ == "__main__":
    main()
