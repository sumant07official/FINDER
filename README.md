# Lead Finder: geo-based business leads with Excel export

Pick a **State → District → City → Locality**, set a **radius**, and enter **any business keywords**. Lead Finder:
- queries authorised map-data APIs
- keeps only businesses inside the radius
- merges duplicates
- shows the results on a map and in a 19-column table
- exports everything to a 4-sheet Excel file

It is built for B2B outreach by a printing and packaging company (boxes, labels, stickers, corrugated cartons).

## Quick start

```bash
# Windows: double-click run.bat
# macOS / Linux:
./run.sh                 # creates .venv, installs, starts http://localhost:8000
```

Before the first run, edit `.env` (it is copied from `.env.example`):

| Setting | What it is |
|---|---|
| `OSM_CONTACT_EMAIL` | Your e-mail. OpenStreetMap's usage policy asks apps to identify themselves. |
| `GOOGLE_PLACES_API_KEY` | Optional. Adds Google Places as a second source. This is a paid API. |
| `GOOGLE_MAX_REQUESTS_PER_JOB` | Spending cap per search: 1 request returns 1 page of up to 20 places. |

You need Python 3.10 or newer. There is no database server, no Node.js and no build step.

## The required test case: Virar, 25 km, Dry Fruits

In the UI:
1. Go to **New Search** and choose **Maharashtra**.
2. Type **Virar** in Locality and pick the suggestion. Virar is in the **Palghar** district, not in Mumbai's districts. Locality search handles this, so you don't need to know the district.
3. Choose **25 km**, add the keyword **Dry Fruits**, then **Start Search**.
4. Use **View leads**, **View on map** or **Download Excel**.

From the command line, against the live APIs:

```bash
python scripts/live_check.py            # prints stats + nearest 10 leads, writes an .xlsx
```

Automated tests run offline against fake providers and cover the whole pipeline:

```bash
pytest -q
```

The tests cover:
- the location hierarchy and the job API
- Overpass query building, pagination, tiling and the request budget
- the radius filter, including records inside the search box but outside the circle
- duplicate merging and missing data
- Unicode names and JSON validity
- Excel layout, formula-injection safety and a 20,000-row export
- retry/backoff, a provider outage, resuming a job and partial results

## How it works

```
UI (static/)  ──►  FastAPI (app/main.py)  ──►  jobs.py  (background workers, resumable tasks)
                                                  │
                     providers/osm.py  ◄──────────┤  Overpass API (free, ODbL)
                     providers/google_places.py ◄─┤  Places API (New) Text Search (optional)
                     providers/geocode.py         │  Nominatim + Overpass for State/District/City/Locality
                                                  ▼
                     normalize.py → geo.py (Haversine) → store.py (dedupe/merge) → SQLite
                                                  ▼
                     queries.py (filters) → export.py (.xlsx, 4 sheets)
```

| File | Role |
|---|---|
| `app/keywords.py` | Turns a free-text keyword into OSM filters. Handles plurals and spacing (`Dry Fruits` also matches `Dryfruit` and `dry-fruits`). Also maps known keywords to OSM tags, e.g. `Pharmacies` → `amenity=pharmacy`. Any keyword works. |
| `app/providers/osm.py` | Overpass query per keyword and search box. If an area is too dense or times out, it is split into 4 parts (up to 3 levels deep). Falls back across mirrors. |
| `app/providers/google_places.py` | Text Search limited to a rectangle, with up to 3 pages (60 results). Rectangles that come back full are split into quarters. Stops at the per-job request budget. |
| `app/geo.py` | Haversine distance and the search box. Only records within the radius are saved. Outside-radius records are counted, not stored. |
| `app/store.py` | Duplicate detection: same provider ID → shared phone within 500 m → same website domain within 500 m → similar name within 150 m. Merging fills blank fields only and keeps every original source record. |
| `app/jobs.py` | Each location × keyword × provider is one task. Tasks commit as they finish, so partial results survive a crash and a restart resumes pending tasks. Failed tasks can be retried with **Resume**. |
| `app/export.py` | Write-only openpyxl export with bold frozen headers, filters, auto widths and numeric coordinates. |

### Database (SQLite, `data/leads.db`)

| Table | Holds |
|---|---|
| `search_jobs`, `search_locations`, `search_keywords`, `search_tasks` | What was searched, progress and per-task counts |
| `businesses` | Merged leads (the 19 columns) plus `field_sources`, which records the provider each field came from |
| `business_sources` | Each original provider record (raw JSON, URL, attribution, extracted-at, match method) |
| `business_source_tags` | Original tags as key/value rows, indexed |
| `search_results` | Which job, location and keyword found each business, and its distance |
| `export_history`, `saved_locations`, `geo_cache` | Exports, saved places, and cached districts and cities (30 days) |

Spatial lookups use a lat/lon index with a bounding-box prefilter and Haversine. This is fast up to hundreds of thousands of businesses. Move to PostGIS only if you outgrow that.

## Excel file

- **Business Leads**: exactly these 19 columns: Business Name, Brand, Full Address, Phone, Website, Food Category, Cuisine, Opening Hours, City / Locality, Postcode, Latitude, Longitude, OpenStreetMap ID, OpenStreetMap URL, Zomato URL, Zomato Verification Status, Price Range, Rating, All Original Source Tags (JSON).
- **Search Summary**: one row per search location, with the counts (discovered, inside and outside radius, unique, duplicates, with phone, with website) and coverage notes.
- **Source Information**: one row per original source record: provider, ID, URL, licence, extraction time, how it was matched, which fields it supplied.
- **Extraction Metadata**: filters used, licences, and the rules for blank fields.

Export filters: all, selected rows, state, city/area, keyword, max distance from the centre, has phone, has website, and unique-only versus one row per search hit.

## Data honesty rules (enforced in code)

- A blank cell means the source did not publish that field. Phones, websites, brands and hours are never guessed.
- **Food Category** is the source's own tag (`shop=nuts`, or Google's primary type).
- **Zomato**: neither OSM nor Google confirms Zomato listings. The URL is filled only if a source record links to zomato.com, and it is marked *Unverified (URL from OSM tag)*. Nothing is ever marked verified without an authorised Zomato source.
- Coverage notes appear whenever a provider limit was hit (Google's 60-result cap, the request budget, a dense area). The app never claims complete coverage.

## Data sources, licences and limits

- **Overture Maps Places** (default, free, no key): open data from the Overture Maps Foundation (Meta, Microsoft, Amazon and others), licensed CDLA-Permissive-2.0 / Apache-2.0 depending on the source, with no OpenStreetMap data inside. It usually has many more Indian shops than OpenStreetMap, often with phone numbers and websites, because much of it comes from businesses' Facebook pages. The app reads only your search rectangle from Overture's public, read-only files using DuckDB: no upload, no account, no rate limit. Places with confidence below `OVERTURE_MIN_CONFIDENCE` (default 0.5) and permanently closed places are excluded. Some listings are old, so call before you visit. E-mails and social pages are kept in the source-tags column.
- **OpenStreetMap** (default): free, licensed under ODbL. Keep the attribution "© OpenStreetMap contributors" in exports (already included). Coverage of small Indian shops varies a lot by area, and many shops are not mapped. Phone numbers are often missing.
- **Google Places API (New)** (optional): usually finds far more Indian shops and adds ratings, hours and phone numbers. It is **paid**: the fields used here fall in a higher-priced SKU. The Google Maps Platform Terms limit caching and storing Places content: place IDs may be stored, and most other content only briefly. Check the current terms for your use, in particular storing results in this database and exporting them to Excel, before enabling it in production.
- Zomato, Justdial, IndiaMART and similar sites have no open API for this use, and their terms forbid scraping. They are intentionally not used.

## About the reference repositories

| Reference | What was reused | What was not used, and why |
|---|---|---|
| gosom/google-maps-scraper (Go) | The idea of splitting an area into a **grid** to get past per-query result caps. This became the adaptive quadtree in both providers. Also its lead schema and job/queue structure. | Its scraping engine. It drives a headless browser against Google Maps pages, which Google's terms do not allow. Here, Google is reached only through the official Places API. |
| first-customer-finder (skill) | Its rules: evidence-backed records, no invented contacts, label speculation, deduplicate, record sources and dates, never send outreach automatically. | It researches online demand signals for a product, not map listings. |
| Obscura (Rust headless browser) | — | It is a stealth browser built to avoid bot detection. That goes against the "no bypassing restrictions" requirement, so it is not used. |
