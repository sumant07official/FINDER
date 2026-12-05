"""Convert provider records into one standard schema.

Rule: only copy what the source actually says. Missing -> None (blank cell).
Nothing is guessed, inferred or 'enriched'.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .db import now_iso

OSM_ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)"
GOOGLE_ATTRIBUTION = "Google Maps Platform – Places API"

# Domains that are directories/social profiles, not the business's own website.
# They are kept as data but never used to decide that two records are the same business.
SHARED_DOMAINS = {
    "facebook.com", "instagram.com", "zomato.com", "swiggy.com", "justdial.com",
    "indiamart.com", "google.com", "goo.gl", "wa.me", "whatsapp.com", "linktr.ee",
    "business.site", "sulekha.com", "magicpin.in", "twitter.com", "x.com",
    "youtube.com", "linkedin.com", "tradeindia.com", "dunzo.com", "blinkit.com",
}

LEGAL_WORDS = {"pvt", "private", "ltd", "limited", "llp", "the", "co", "company", "and", "m/s", "ms"}


@dataclass
class Record:
    provider: str
    provider_id: str
    lat: float
    lon: float
    name: str
    raw: dict[str, Any]
    tags: dict[str, str] = field(default_factory=dict)
    source_url: str | None = None
    attribution: str | None = None
    brand: str | None = None
    full_address: str | None = None
    phone: str | None = None
    website: str | None = None
    food_category: str | None = None
    cuisine: str | None = None
    opening_hours: str | None = None
    city_locality: str | None = None
    state: str | None = None
    postcode: str | None = None
    osm_id: str | None = None
    osm_url: str | None = None
    zomato_url: str | None = None
    zomato_status: str | None = None
    price_range: str | None = None
    rating: float | None = None
    rating_count: int | None = None
    extracted_at: str = field(default_factory=now_iso)

    # Columns in the business table that a source can fill.
    FIELDS = (
        "brand", "full_address", "phone", "website", "food_category", "cuisine",
        "opening_hours", "city_locality", "state", "postcode", "osm_id", "osm_url",
        "zomato_url", "zomato_status", "price_range", "rating", "rating_count",
    )


def clean(v: Any) -> str | None:
    if v is None:
        return None
    s = " ".join(str(v).split())
    return s or None


def normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    words = [w for w in s.split() if w not in LEGAL_WORDS]
    return " ".join(words)


def phone_numbers(phone: str | None) -> list[str]:
    """All numbers in a phone field, reduced to their last 10 digits (Indian format)."""
    if not phone:
        return []
    out = []
    for part in re.split(r"[;,/]|\s{2,}", phone):
        digits = re.sub(r"\D", "", part)
        if len(digits) >= 8:
            n = digits[-10:]
            if n not in out:
                out.append(n)
    return out


def phone_key(phone: str | None) -> str | None:
    nums = phone_numbers(phone)
    return "," + ",".join(nums) + "," if nums else None


def website_domain(url: str | None) -> str | None:
    if not url:
        return None
    u = url.strip()
    if "://" not in u:
        u = "http://" + u
    host = (urlparse(u).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or None


def matchable_domain(domain: str | None) -> str | None:
    if not domain:
        return None
    for shared in SHARED_DOMAINS:
        if domain == shared or domain.endswith("." + shared):
            return None
    return domain


# ---------------------------------------------------------------- OpenStreetMap

CATEGORY_KEYS = ("shop", "amenity", "craft", "industrial", "office", "tourism", "healthcare", "man_made")


def _first(tags: dict, *keys: str) -> str | None:
    for k in keys:
        v = clean(tags.get(k))
        if v:
            return v
    return None


def osm_address(tags: dict) -> str | None:
    full = _first(tags, "addr:full")
    if full:
        return full
    parts = []
    house = " ".join(p for p in [clean(tags.get("addr:housename")), clean(tags.get("addr:housenumber"))] if p)
    for p in [house, tags.get("addr:street"), tags.get("addr:place"), tags.get("addr:suburb"),
              tags.get("addr:city"), tags.get("addr:district"), tags.get("addr:state")]:
        p = clean(p)
        if p and p not in parts:
            parts.append(p)
    pc = clean(tags.get("addr:postcode"))
    if not parts:
        return None
    addr = ", ".join(parts)
    return f"{addr} {pc}" if pc else addr


def from_osm(el: dict) -> Record | None:
    tags = {k: str(v) for k, v in (el.get("tags") or {}).items()}
    name = _first(tags, "name", "name:en", "brand", "operator")
    if el.get("type") == "node":
        lat, lon = el.get("lat"), el.get("lon")
    else:
        c = el.get("center") or {}
        lat, lon = c.get("lat"), c.get("lon")
    if not name or lat is None or lon is None:
        return None  # an unnamed or unlocated object is not a usable lead
    osm_id = f"{el['type']}/{el['id']}"
    osm_url = f"https://www.openstreetmap.org/{osm_id}"

    category = None
    for k in CATEGORY_KEYS:
        if clean(tags.get(k)):
            category = f"{k}={tags[k]}"
            break

    zomato = None
    for k, v in tags.items():
        if "zomato.com" in v.lower():
            zomato = v.split(";")[0].strip()
            break

    return Record(
        provider="osm",
        provider_id=osm_id,
        lat=float(lat),
        lon=float(lon),
        name=name,
        raw=el,
        tags=tags,
        source_url=osm_url,
        attribution=OSM_ATTRIBUTION,
        brand=_first(tags, "brand"),
        full_address=osm_address(tags),
        phone=_first(tags, "phone", "contact:phone", "contact:mobile", "mobile"),
        website=_first(tags, "website", "contact:website", "url"),
        food_category=category,
        cuisine=_first(tags, "cuisine"),
        opening_hours=_first(tags, "opening_hours"),
        city_locality=_first(tags, "addr:suburb", "addr:city", "addr:place", "is_in:city"),
        state=_first(tags, "addr:state"),
        postcode=_first(tags, "addr:postcode"),
        osm_id=osm_id,
        osm_url=osm_url,
        zomato_url=zomato,
        # An OSM tag is community-contributed; it is NOT verification by Zomato.
        zomato_status="Unverified (URL from OSM tag)" if zomato else None,
        price_range=None,
        rating=None,
    )


# ---------------------------------------------------------------- Google Places (New)

PRICE_LEVELS = {
    "PRICE_LEVEL_FREE": "Free",
    "PRICE_LEVEL_INEXPENSIVE": "Inexpensive (₹)",
    "PRICE_LEVEL_MODERATE": "Moderate (₹₹)",
    "PRICE_LEVEL_EXPENSIVE": "Expensive (₹₹₹)",
    "PRICE_LEVEL_VERY_EXPENSIVE": "Very expensive (₹₹₹₹)",
}


def _component(place: dict, *types: str) -> str | None:
    for t in types:
        for comp in place.get("addressComponents") or []:
            if t in (comp.get("types") or []):
                return clean(comp.get("longText"))
    return None


def _flatten(d: Any, prefix: str = "") -> dict[str, str]:
    """{'a': {'b': 1}, 'c': [..]} -> {'a.b': '1', 'c': '[..]'} for the tag table."""
    out: dict[str, str] = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}{k}."))
    elif isinstance(d, list):
        out[prefix.rstrip(".")] = json.dumps(d, ensure_ascii=False)
    else:
        out[prefix.rstrip(".")] = "" if d is None else str(d)
    return out


def from_google(place: dict) -> Record | None:
    pid = place.get("id")
    loc = place.get("location") or {}
    name = clean((place.get("displayName") or {}).get("text"))
    if not pid or not name or loc.get("latitude") is None:
        return None
    if place.get("businessStatus") == "CLOSED_PERMANENTLY":
        return None
    hours = (place.get("regularOpeningHours") or {}).get("weekdayDescriptions")
    price = place.get("priceLevel")
    pr = place.get("priceRange") or {}
    if not price and pr:
        lo = (pr.get("startPrice") or {}).get("units")
        hi = (pr.get("endPrice") or {}).get("units")
        price = f"₹{lo or '?'}–₹{hi or '?'}" if (lo or hi) else None
    category = clean((place.get("primaryTypeDisplayName") or {}).get("text")) or clean(place.get("primaryType"))
    return Record(
        provider="google_places",
        provider_id=pid,
        lat=float(loc["latitude"]),
        lon=float(loc["longitude"]),
        name=name,
        raw=place,
        tags=_flatten(place),
        source_url=place.get("googleMapsUri"),
        attribution=GOOGLE_ATTRIBUTION,
        brand=None,  # Google does not supply a brand field; never guessed from the name
        full_address=clean(place.get("formattedAddress")),
        phone=clean(place.get("internationalPhoneNumber") or place.get("nationalPhoneNumber")),
        website=clean(place.get("websiteUri")),
        food_category=category,
        cuisine=None,
        opening_hours="; ".join(hours) if hours else None,
        city_locality=_component(place, "sublocality_level_1", "sublocality", "locality"),
        state=_component(place, "administrative_area_level_1"),
        postcode=_component(place, "postal_code"),
        price_range=PRICE_LEVELS.get(price, price) if price else None,
        rating=place.get("rating"),
        rating_count=place.get("userRatingCount"),
    )
