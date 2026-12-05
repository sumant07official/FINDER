"""Turn a free-text business keyword into OpenStreetMap search filters.

Two complementary strategies:
1. Text match: the keyword (with plural/spacing variants) against name, brand,
   description and the category tags themselves.
2. Category match: well-known keywords map to OSM tags, so e.g. "Pharmacies"
   also finds amenity=pharmacy shops whose name does not contain "pharmacy".
Users are never limited to this list - any keyword works through (1).
"""
from __future__ import annotations

import re

# keyword stem -> list of (key, value) OSM tags
CATEGORY_TAGS: dict[str, list[tuple[str, str]]] = {
    "dry fruit": [("shop", "nuts"), ("shop", "dried_fruits")],
    "nut": [("shop", "nuts")],
    "sweet": [("shop", "confectionery"), ("shop", "pastry")],
    "mithai": [("shop", "confectionery")],
    "restaurant": [("amenity", "restaurant")],
    "cafe": [("amenity", "cafe")],
    "bakery": [("shop", "bakery")],
    "bakeries": [("shop", "bakery")],
    "hotel": [("tourism", "hotel")],
    "supermarket": [("shop", "supermarket")],
    "grocery": [("shop", "convenience"), ("shop", "greengrocer"), ("shop", "supermarket")],
    "kirana": [("shop", "convenience")],
    "pharmacy": [("amenity", "pharmacy"), ("shop", "chemist")],
    "pharmacies": [("amenity", "pharmacy"), ("shop", "chemist")],
    "medical store": [("amenity", "pharmacy"), ("shop", "chemist")],
    "chemist": [("amenity", "pharmacy"), ("shop", "chemist")],
    "clothing": [("shop", "clothes")],
    "garment": [("shop", "clothes")],
    "furniture": [("shop", "furniture")],
    "electronic": [("shop", "electronics")],
    "cosmetic": [("shop", "cosmetics"), ("shop", "beauty")],
    "manufacturer": [("man_made", "works")],
    "factory": [("man_made", "works")],
    "packaging": [("industrial", "packaging")],
    "food processing": [("industrial", "food_industry")],
    "wholesale": [("shop", "wholesale")],
    "distributor": [("shop", "wholesale")],
    "spice": [("shop", "spices")],
    "tea": [("shop", "tea")],
    "jewel": [("shop", "jewelry")],
    "chocolate": [("shop", "chocolate")],
    "ice cream": [("amenity", "ice_cream")],
    "fast food": [("amenity", "fast_food")],
    "dairy": [("shop", "dairy")],
    "butcher": [("shop", "butcher")],
    "printing": [("shop", "copyshop"), ("craft", "printer")],
}

TEXT_KEYS = "^(name|name:en|brand|operator|description|shop|amenity|cuisine|craft|industrial|product|trade|office)$"


def split_keywords(raw: str) -> list[str]:
    seen, out = set(), []
    for part in re.split(r"[,;\n]", raw or ""):
        kw = " ".join(part.split()).strip()
        if kw and kw.lower() not in seen:
            seen.add(kw.lower())
            out.append(kw)
    return out


def _word_pattern(word: str) -> str:
    # Words only contain letters/digits/_ (see keyword_regex), so the pattern is
    # safe for both Python `re` and Overpass's POSIX regex without escaping.
    w = word.lower().replace("'", ".?")
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "(y|ies)"
    if w.endswith("y") and len(w) > 2:
        return w[:-1] + "(y|ies)"
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1] + "s?"
    return w + "s?"


GENERIC_WORDS = {
    "store", "stores", "shop", "shops", "company", "companies", "centre", "center",
    "mart", "outlet", "outlets", "business", "businesses", "dealer", "dealers",
}


def keyword_regex(keyword: str) -> str:
    """'Dry Fruits' -> 'dr(y|ies)[ _-]?fruits?' (matches dryfruit, dry-fruits, ...).
    Generic words are dropped: 'Grocery Stores' matches any name with 'grocery'."""
    words = re.findall(r"[\w']+", keyword, flags=re.UNICODE)
    core = [w for w in words if w.lower() not in GENERIC_WORDS]
    words = core or words
    if not words:
        return "a^"  # matches nothing
    return "[ _-]?".join(_word_pattern(w) for w in words)


def category_tags(keyword: str) -> list[tuple[str, str]]:
    k = " ".join(keyword.lower().split())
    tags: list[tuple[str, str]] = []
    for stem, mapped in CATEGORY_TAGS.items():
        if re.search(r"\b" + re.escape(stem) + r"(s|es)?\b", k) or re.search(
            r"\b" + re.escape(stem) + r"\w*", k
        ) and len(stem) >= 6:
            for t in mapped:
                if t not in tags:
                    tags.append(t)
    return tags


def matches_keyword(keyword: str, text: str) -> bool:
    return re.search(keyword_regex(keyword), text or "", flags=re.IGNORECASE) is not None
