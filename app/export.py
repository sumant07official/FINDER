"""Excel export (.xlsx) – 4 worksheets, exact 19-column lead layout.

Uses openpyxl's write-only mode so tens of thousands of rows export with low memory.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import db, queries
from .config import settings
from .normalize import GOOGLE_ATTRIBUTION, OSM_ATTRIBUTION

LEAD_COLUMNS = [
    "Business Name", "Brand", "Full Address", "Phone", "Website", "Food Category", "Cuisine",
    "Opening Hours", "City / Locality", "Postcode", "Latitude", "Longitude", "OpenStreetMap ID",
    "OpenStreetMap URL", "Zomato URL", "Zomato Verification Status", "Price Range", "Rating",
    "All Original Source Tags (JSON)",
]
MAX_WIDTH = {"All Original Source Tags (JSON)": 80, "Full Address": 60, "Opening Hours": 50}

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def lead_row(b, sources: list) -> list:
    return [
        b["name"], b["brand"], b["full_address"], b["phone"], b["website"], b["food_category"], b["cuisine"],
        b["opening_hours"], b["city_locality"], b["postcode"], b["lat"], b["lon"], b["osm_id"], b["osm_url"],
        b["zomato_url"], b["zomato_status"], b["price_range"], b["rating"], queries.source_tags_json(sources),
    ]


class Sheet:
    """Write-only sheet with bold frozen header, filters and auto widths."""

    def __init__(self, wb: Workbook, title: str, headers: list[str], widths_from: int = 1000):
        self.ws = wb.create_sheet(title)
        self.headers = headers
        self.widths = [len(h) + 2 for h in headers]
        self.rows: list[list] = []  # buffered until widths are known
        self.widths_from = widths_from
        self.count = 0
        self.flushed = False

    def _cell(self, v, bold=False, wrap=False):
        if isinstance(v, str):
            v = ILLEGAL.sub("", v)
        c = WriteOnlyCell(self.ws, value=v)
        if isinstance(v, str) and v.startswith("="):
            c.data_type = "s"  # never let source text become an Excel formula
        if bold:
            c.font, c.fill = HEADER_FONT, HEADER_FILL
        if wrap:
            c.alignment = Alignment(wrap_text=True, vertical="top")
        return c

    def append(self, values: list) -> None:
        self.count += 1
        if not self.flushed:
            for i, v in enumerate(values):
                if v is not None:
                    self.widths[i] = max(self.widths[i], min(len(str(v)) + 2, 60))
            self.rows.append(values)
            if len(self.rows) >= self.widths_from:
                self._flush_header()
        else:
            self.ws.append([self._cell(v) for v in values])

    def _flush_header(self) -> None:
        if self.flushed:
            return
        for i, w in enumerate(self.widths):
            limit = MAX_WIDTH.get(self.headers[i], 50)
            self.ws.column_dimensions[get_column_letter(i + 1)].width = max(10, min(w, limit))
        self.ws.freeze_panes = "A2"
        last = get_column_letter(len(self.headers))
        self.ws.auto_filter.ref = f"A1:{last}{max(2, self.count + 1)}"
        self.ws.append([self._cell(h, bold=True) for h in self.headers])
        for r in self.rows:
            self.ws.append([self._cell(v) for v in r])
        self.rows = []
        self.flushed = True

    def close(self, total_rows: int | None = None) -> None:
        if not self.flushed:
            self._flush_header()
        # auto_filter.ref was set before all rows were known; correct it.
        last = get_column_letter(len(self.headers))
        self.ws.auto_filter.ref = f"A1:{last}{max(2, self.count + 1)}"


def build_workbook(f: queries.LeadFilter, unique: bool = True, path: Path | None = None) -> tuple[Path, int]:
    settings.export_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = path or settings.export_dir / f"business-leads-{stamp}.xlsx"

    wb = Workbook(write_only=True)
    leads = Sheet(wb, "Business Leads", LEAD_COLUMNS)
    src_sheet_rows: list[list] = []
    job_ids: set[int] = set()
    providers_used: set[str] = set()

    cursor = queries.fetch(f, sort="name", limit=None) if unique else queries.fetch_result_rows(f)
    batch: list = []

    def flush(batch_rows):
        srcs = queries.sources_for(list({b["id"] for b in batch_rows}))
        for b in batch_rows:
            s = srcs.get(b["id"], [])
            leads.append(lead_row(b, s))
            row_no = leads.count + 1  # excel row number (header is row 1)
            fs = db.loads(b["field_sources"], {})
            for src in s:
                providers_used.add(src["provider"])
                supplied = sorted(k for k, v in fs.items() if v == src["provider"])
                src_sheet_rows.append([
                    row_no, b["name"], src["provider"], src["provider_id"], src["source_url"],
                    src["attribution"], src["extracted_at"], src["match_method"], ", ".join(supplied),
                    "As published by the provider; not independently verified",
                ])

    for row in cursor:
        batch.append(row)
        if len(batch) >= 500:
            flush(batch)
            batch = []
    if batch:
        flush(batch)
    leads.close()

    # --- Search Summary
    conn = db.get_conn()
    if f.job_id is not None:
        job_ids = {f.job_id}
    else:
        job_ids = {r[0] for r in conn.execute("SELECT DISTINCT job_id FROM search_results")}
    summary = Sheet(wb, "Search Summary", [
        "Job ID", "Job Name", "Status", "Created (UTC)", "Finished (UTC)", "Providers", "Keywords", "State",
        "District", "City", "Locality", "Center Latitude", "Center Longitude", "Radius (km)",
        "Total Discovered", "Inside Radius", "Outside Radius", "Unique Businesses", "Duplicate Records",
        "With Phone", "With Website", "Coverage Notes",
    ])
    from .jobs import job_stats  # local import avoids a cycle
    for jid in sorted(job_ids):
        job = conn.execute("SELECT * FROM search_jobs WHERE id=?", (jid,)).fetchone()
        if not job:
            continue
        st = job_stats(jid)
        kws = ", ".join(r["keyword"] for r in conn.execute("SELECT keyword FROM search_keywords WHERE job_id=?", (jid,)))
        for loc in conn.execute("SELECT * FROM search_locations WHERE job_id=?", (jid,)):
            summary.append([
                jid, job["name"], job["status"], job["created_at"], job["finished_at"],
                ", ".join(db.loads(job["providers"], [])), kws, loc["state"], loc["district"], loc["city"],
                loc["locality"], loc["lat"], loc["lon"],
                loc["radius_km"] if loc["mode"] != "area" else "Entire area", st["total_discovered"],
                st["inside_radius"], st["outside_radius"], st["unique_businesses"], st["duplicate_records"],
                st["with_phone"], st["with_website"], " | ".join(db.loads(job["warnings"], [])),
            ])
    summary.close()

    # --- Source Information
    src = Sheet(wb, "Source Information", [
        "Lead Row #", "Business Name", "Provider", "Provider Record ID", "Source URL", "Attribution / Licence",
        "Extracted At (UTC)", "Duplicate Match Method", "Fields Supplied By This Source", "Verification",
    ])
    for r in src_sheet_rows:
        src.append(r)
    src.close()

    # --- Extraction Metadata
    meta = Sheet(wb, "Extraction Metadata", ["Item", "Value"])
    meta_rows = [
        ["Generated (local time)", datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
        ["Lead rows", leads.count],
        ["Mode", "Unique businesses (duplicates merged)" if unique else "One row per search hit"],
        ["Filters", db.dumps(f.as_dict()) if f.as_dict() else "None (all businesses)"],
        ["Providers in this file", ", ".join(sorted(providers_used)) or "-"],
        ["OpenStreetMap licence", OSM_ATTRIBUTION],
        ["Overture Maps licence", "© Overture Maps Foundation – Places theme, CDLA-Permissive-2.0 / Apache-2.0 "
                                  "(per source; see https://docs.overturemaps.org/attribution/). No OSM data."],
        ["Google Places", GOOGLE_ATTRIBUTION + " – subject to Google Maps Platform Terms (storage/caching limits)."],
        ["Blank cells", "The source did not publish that field. Nothing is guessed or filled in."],
        ["Zomato columns", "Filled only when a source record links to zomato.com. "
                           "No Zomato verification is claimed unless an authorised Zomato source confirms it."],
        ["Food Category", "The source's own category tag (OSM key=value, or Google primary type)."],
        ["Distance filter", "Haversine great-circle distance from each search centre; records outside the radius are excluded."],
        ["Coverage", "Providers only return what is mapped/listed; results are not a complete census of all businesses."],
    ]
    for r in meta_rows:
        meta.append(r)
    meta.close()

    wb.save(path)
    with db.tx() as c:
        c.execute("INSERT INTO export_history(created_at, filename, filters, row_count) VALUES (?,?,?,?)",
                  (db.now_iso(), path.name, db.dumps({**f.as_dict(), "unique": unique}), leads.count))
    return path, leads.count
