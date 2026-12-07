"""Automatic backups taken before each run: a copy of the database plus the item catalog as CSV."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

PREFIX = "before-run-"
KEEP = 30


def backup_before_run(db_path: Path, keep: int = KEEP, now: datetime | None = None) -> Path:
    """Copy the database to <db folder>/backups and write its items as CSV; keep the newest `keep` pairs.

    Uses SQLite's backup API, so it is safe while the web app has the database open.
    Only automatic backups (named before-run-*) are ever deleted.
    """
    from sqlalchemy.orm import Session

    from arbiter.db import make_engine
    from arbiter.items import export_csv

    db_path = Path(db_path)
    dest_dir = db_path.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    dest = dest_dir / f"{PREFIX}{stamp}.db"

    src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()

    engine = make_engine(dest)  # read the copy as is: no migrations, nothing written to it
    try:
        with Session(engine) as s:
            dest.with_suffix(".csv").write_text(export_csv(s), encoding="utf-8", newline="")
    finally:
        engine.dispose()

    for old in sorted(dest_dir.glob(f"{PREFIX}*.db"))[:-keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".csv").unlink(missing_ok=True)
    return dest
