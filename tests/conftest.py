import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, http, jobs  # noqa: E402
from app.config import settings  # noqa: E402
from tests.fakes import FakeProviders  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "export_dir", tmp_path / "exports")
    monkeypatch.setattr(settings, "google_api_key", "")
    monkeypatch.setattr(settings, "overture_enabled", False)  # enabled per-test with a local parquet file
    monkeypatch.setattr(settings, "overture_path", "")
    monkeypatch.setattr(settings, "overpass_urls", ["https://overpass.test/api/interpreter"])
    monkeypatch.setattr(settings, "nominatim_url", "https://nominatim.test")
    monkeypatch.setattr(http, "SLEEP", lambda s: None)
    fake = FakeProviders()
    http.set_transport(fake.transport())
    db.init_db()
    jobs._budgets.clear()
    jobs._cancelled.clear()  # job ids restart at 1 in every fresh test database
    # Tests run jobs synchronously; only the API test re-enables the background queue.
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: None)
    while not jobs._queue.empty():  # drop job ids queued by earlier tests
        jobs._queue.get_nowait()
        jobs._queue.task_done()
    yield fake
    http.set_transport(None)


def run_sync(job_id: int) -> None:
    """Run a job in the test thread (no background worker)."""
    jobs.run_job(job_id)
