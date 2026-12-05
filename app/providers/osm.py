"""OpenStreetMap via the Overpass API (free, no key, ODbL licensed).

Usage policy: keep requests modest, one at a time, identify the app with a
User-Agent. We run one Overpass request at a time with a gap between calls.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .. import http
from ..config import settings
from ..geo import BBox, circle_bbox
from ..keywords import TEXT_KEYS, category_tags, keyword_regex
from ..normalize import Record, from_osm

log = logging.getLogger("leads.osm")

BUSINESS_KEY_LIST = ["shop", "amenity", "craft", "office", "industrial", "tourism", "healthcare", "man_made"]
MAX_SPLIT_DEPTH = 3


@dataclass
class SearchOutcome:
    records: list[Record] = field(default_factory=list)
    requests: int = 0
    notes: list[str] = field(default_factory=list)
    complete: bool = True


def build_query(keyword: str, bbox: BBox | None, timeout: int = 180, area_stmt: str | None = None) -> str:
    """area_stmt (optional) defines the set `.a`, e.g. 'area(3601234)->.a;'.
    With an area, results are limited to that admin boundary (state/district/city);
    a bbox can be added on top to split a dense area into smaller pieces."""
    rx = keyword_regex(keyword).replace('"', "")
    scope = ("(area.a)" if area_stmt else "") + (f"({bbox.overpass()})" if bbox else "")
    # One statement per business key: exact-key filters use Overpass's index and
    # are much faster than a regex over all keys.
    parts = [f'nwr["{key}"][~"{TEXT_KEYS}"~"{rx}",i]{scope};' for key in BUSINESS_KEY_LIST]
    for k, v in category_tags(keyword):
        parts.append(f'nwr["{k}"="{v}"][~"^(name|name:en|brand)$"~"."]{scope};')
    body = "\n  ".join(parts)
    head = f"[out:json][timeout:{timeout}];\n" + (area_stmt + "\n" if area_stmt else "")
    return f"{head}(\n  {body}\n);\nout center tags;"


def overpass(query: str, rounds: int = 4) -> dict:
    """Run a query across the public Overpass servers.

    Public servers are often "at capacity" (HTTP 502/504/429). Their guidance is
    to back off exponentially, so we try every server once per round and wait
    5, 10, 20 ... seconds between rounds instead of hammering one server.
    """
    last: Exception | None = None
    deadline = time.monotonic() + settings.osm_max_seconds
    for rnd in range(rounds):
        for url in settings.overpass_urls:
            if time.monotonic() > deadline:
                break
            try:
                resp = http.request(
                    "POST", url, data={"data": query}, limiter_key="overpass", min_interval=1.0, retries=0,
                    timeout=settings.osm_request_timeout,
                )
                try:
                    return resp.json()
                except ValueError:
                    raise http.ProviderError(
                        f"non-JSON reply from {url}: {resp.text[:120]!r}", status=502, retryable=True
                    )
            except http.ProviderError as exc:
                log.warning("overpass %s failed (round %s): %s", url, rnd + 1, str(exc)[:160])
                last = exc
                if exc.status == 400:  # bad query: no server will accept it
                    raise
        if time.monotonic() > deadline:
            break
        if rnd < rounds - 1:
            wait = min(60, 5 * 2**rnd)
            log.info("all Overpass servers busy, waiting %ss before retrying", wait)
            http.pause(wait)
    raise http.ProviderError(
        f"OpenStreetMap servers are busy, please retry later with 'Retry failed' ({str(last)[:200]})",
        status=getattr(last, "status", None), retryable=True,
    )


def _search_box(keyword: str, bbox: BBox | None, depth: int, out: SearchOutcome, seen: set[str],
                area_stmt: str | None = None, split=None) -> None:
    # Busy/overloaded servers raise ProviderError: not fixed by splitting the
    # area (that only sends more queries), so it propagates and the task retries.
    out.requests += 1
    data = overpass(build_query(keyword, bbox, area_stmt=area_stmt))

    remark = (data.get("remark") or "").lower()
    if "runtime error" in remark or "timed out" in remark:
        if depth < MAX_SPLIT_DEPTH:
            if split:  # e.g. a state is split into its districts
                for sub_area, sub_bbox in split():
                    _search_box(keyword, sub_bbox, depth + 1, out, seen, area_stmt=sub_area)
                return
            if bbox:
                for sub in bbox.split4():
                    _search_box(keyword, sub, depth + 1, out, seen, area_stmt=area_stmt)
                return
        out.complete = False
        out.notes.append(f"OSM: area too dense for '{keyword}', some results may be missing ({remark[:120]})")

    for el in data.get("elements", []):
        key = f"{el.get('type')}/{el.get('id')}"
        if key in seen:
            continue
        seen.add(key)
        rec = from_osm(el)
        if rec:
            out.records.append(rec)


COVERAGE_NOTE = "OSM coverage depends on community mapping; many Indian shops are not yet mapped."


def search(lat: float, lon: float, radius_km: float, keyword: str) -> SearchOutcome:
    out = SearchOutcome()
    _search_box(keyword, circle_bbox(lat, lon, radius_km), 0, out, set())
    out.notes.append(COVERAGE_NOTE)
    return out


def search_area(area: dict, keyword: str) -> SearchOutcome:
    """Search inside a whole admin area (see geocode.resolve_area)."""
    out = SearchOutcome()
    _search_box(keyword, None if area.get("area_stmt") else area["bbox"], 0, out, set(),
                area_stmt=area.get("area_stmt"), split=area.get("split"))
    out.notes.append(COVERAGE_NOTE)
    return out
