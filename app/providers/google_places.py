"""Google Places API (New) – Text Search. Optional; enabled when
GOOGLE_PLACES_API_KEY is set. The key is used only on the server.

Text Search returns at most 60 results (3 pages of 20) per query. To cover a
larger area we split it into smaller rectangles, but only where a rectangle
came back full (adaptive quadtree, idea from gosom/google-maps-scraper's grid
package). A per-job request budget keeps the bill predictable.

Billing note: the fields requested below (phone, website, hours, rating) fall
in a paid Places SKU. Check Google's current pricing and Maps Platform Terms,
which restrict how long Places content may be stored (place IDs may be kept).
"""
from __future__ import annotations

import logging
import threading

from .. import http
from ..config import settings
from ..geo import BBox, circle_bbox, haversine_km
from ..normalize import from_google
from .osm import SearchOutcome

log = logging.getLogger("leads.google")

URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = ",".join(
    "places." + f
    for f in [
        "id", "displayName", "formattedAddress", "addressComponents", "location",
        "nationalPhoneNumber", "internationalPhoneNumber", "websiteUri",
        "regularOpeningHours.weekdayDescriptions", "rating", "userRatingCount",
        "priceLevel", "priceRange", "primaryType", "primaryTypeDisplayName", "types",
        "googleMapsUri", "businessStatus",
    ]
) + ",nextPageToken"
MAX_PAGES = 3


class Budget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True


def _page(keyword: str, box: BBox, token: str | None) -> dict:
    body: dict = {
        "textQuery": keyword,
        "pageSize": 20,
        "regionCode": "IN",
        "languageCode": "en",
        "locationRestriction": {
            "rectangle": {
                "low": {"latitude": box.south, "longitude": box.west},
                "high": {"latitude": box.north, "longitude": box.east},
            }
        },
    }
    if token:
        body["pageToken"] = token
    resp = http.request(
        "POST", URL, json=body, limiter_key="google", min_interval=0.2,
        headers={"X-Goog-Api-Key": settings.google_api_key, "X-Goog-FieldMask": FIELD_MASK},
    )
    return resp.json()


def _search_box(keyword, box, lat, lon, radius_km, depth, budget, out, seen):
    token, got, pages = None, 0, 0
    while pages < MAX_PAGES:
        if not budget.take():
            out.complete = False
            out.notes.append(
                f"Google: request budget ({budget.limit}/job) reached; results for '{keyword}' are incomplete."
            )
            return
        data = _page(keyword, box, token)
        out.requests += 1
        pages += 1
        for place in data.get("places", []):
            got += 1
            if place.get("id") in seen:
                continue
            seen.add(place.get("id"))
            rec = from_google(place)
            if rec:
                out.records.append(rec)
        token = data.get("nextPageToken")
        if not token:
            break
    if got < MAX_PAGES * 20:
        return
    # Three full pages: Google stopped at its 60-result cap. Zoom in.
    if depth < settings.google_max_split_depth:
        for sub in box.split4():
            if sub.intersects_circle(lat, lon, radius_km):
                _search_box(keyword, sub, lat, lon, radius_km, depth + 1, budget, out, seen)
    else:
        out.complete = False
        out.notes.append(
            f"Google: dense area for '{keyword}' hit the 60-result cap at the smallest tile; some places may be missing."
        )


def search(lat: float, lon: float, radius_km: float, keyword: str, budget: Budget) -> SearchOutcome:
    if not settings.google_enabled:
        raise http.ProviderError("GOOGLE_PLACES_API_KEY is not set", retryable=False)
    out = SearchOutcome()
    _search_box(keyword, circle_bbox(lat, lon, radius_km), lat, lon, radius_km, 0, budget, out, set())
    return out


def search_bbox(box: BBox, keyword: str, budget: Budget) -> SearchOutcome:
    """Search a whole rectangle (used for state/district/city searches)."""
    if not settings.google_enabled:
        raise http.ProviderError("GOOGLE_PLACES_API_KEY is not set", retryable=False)
    lat, lon = (box.south + box.north) / 2, (box.west + box.east) / 2
    radius = haversine_km(lat, lon, box.north, box.east) + 1  # circle around the whole box
    out = SearchOutcome()
    _search_box(keyword, box, lat, lon, radius, 0, budget, out, set())
    return out
