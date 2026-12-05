"""Download all Indian places from Overture Maps once, for fast offline searches.

    python scripts/download_india.py

Takes roughly 10-30 minutes depending on your internet speed. The result is
saved as data/overture_india.parquet; the app uses it automatically (no restart
needed). Run it again any time to refresh with Overture's latest release.
A failed or interrupted download never damages an existing copy.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.providers import overture  # noqa: E402


def main() -> None:
    ok, why = overture.available()
    if not ok:
        sys.exit(f"Overture unavailable: {why}")
    db.init_db()
    print(f"Overture release: {overture.latest_release()}")
    print("Downloading Indian places (this reads only India's part of Overture's data)…")
    t0 = time.time()
    last = [-10.0]

    def progress(pct: float) -> None:
        if pct - last[0] >= 5:
            last[0] = pct
            print(f"  {pct:5.1f}%  ({(time.time() - t0) / 60:.1f} min)", flush=True)

    meta = overture.build_local(on_progress=progress)
    st = overture.local_status()
    print(f"\nDone in {(time.time() - t0) / 60:.1f} min: {meta['rows']:,} places, {st['size_mb']:,} MB")
    print(f"Saved to {overture.local_file()}")


if __name__ == "__main__":
    main()
