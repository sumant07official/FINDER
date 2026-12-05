"""Runtime configuration, read from environment variables / .env.

API keys live only on the server. They are never sent to the browser.
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Settings:
    db_path: Path = Path(os.environ.get("LEADS_DB_PATH", BASE_DIR / "data" / "leads.db"))
    export_dir: Path = Path(os.environ.get("LEADS_EXPORT_DIR", BASE_DIR / "data" / "exports"))

    # Contact string required by the OSM usage policies (Nominatim / Overpass).
    contact_email: str = os.environ.get("OSM_CONTACT_EMAIL", "")
    user_agent: str = os.environ.get(
        "HTTP_USER_AGENT", "NavratanLeadFinder/1.0 (B2B lead research; contact: {email})"
    )

    overpass_urls: list[str] = [
        u.strip()
        for u in os.environ.get(
            "OVERPASS_URLS",
            "https://overpass-api.de/api/interpreter,"
            "https://overpass.kumi.systems/api/interpreter,"
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
        ).split(",")
        if u.strip()
    ]
    nominatim_url: str = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org")

    google_api_key: str = os.environ.get("GOOGLE_PLACES_API_KEY", "")
    # Hard cap on paid Google requests per search job (each page = 1 request).
    google_max_requests_per_job: int = _int("GOOGLE_MAX_REQUESTS_PER_JOB", 150)
    google_max_split_depth: int = _int("GOOGLE_MAX_SPLIT_DEPTH", 3)

    # Overture Maps Places (free open data, no key). Read directly from Overture's public bucket.
    overture_enabled: bool = os.environ.get("OVERTURE_ENABLED", "1").lower() not in ("0", "false", "no")
    overture_release: str = os.environ.get("OVERTURE_RELEASE", "auto")   # auto = latest
    overture_path: str = os.environ.get("OVERTURE_PATH", "")             # optional local parquet copy
    overture_min_confidence: float = float(os.environ.get("OVERTURE_MIN_CONFIDENCE", "0.5"))
    overture_max_rows: int = _int("OVERTURE_MAX_ROWS", 100000)

    # One OpenStreetMap step gives up after this many seconds when the public servers are busy.
    osm_max_seconds: int = _int("OSM_MAX_SECONDS", 240)
    osm_request_timeout: int = _int("OSM_REQUEST_TIMEOUT", 120)

    # Optional satellite view: a free ArcGIS Location Platform API key limited to basemaps.
    esri_basemap_key: str = os.environ.get("ESRI_BASEMAP_KEY", "")

    worker_threads: int = _int("WORKER_THREADS", 2)
    http_timeout: int = _int("HTTP_TIMEOUT", 190)
    max_retries: int = _int("HTTP_MAX_RETRIES", 4)

    @property
    def ua(self) -> str:
        return self.user_agent.format(email=self.contact_email or "not-set")

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_api_key)


settings = Settings()
