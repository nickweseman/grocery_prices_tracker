"""Engine, sessions and migrations for data/arbiter.db."""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from arbiter.config import DEFAULT_DB_PATH

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def db_url(path: Path | str) -> str:
    return f"sqlite:///{Path(path).as_posix()}"


def make_engine(path: Path | str = DEFAULT_DB_PATH) -> Engine:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(db_url(path))

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def alembic_config(path: Path | str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db_url(path))
    return cfg


def pending_migrations(path: Path | str) -> bool:
    """True when an existing database is behind the latest migration."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    engine = create_engine(db_url(path))
    try:
        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()
    return current != ScriptDirectory.from_config(alembic_config(path)).get_current_head()


def backup_copy(path: Path | str, prefix: str) -> Path:
    """Copy the database to <db folder>/backups/<prefix><timestamp>.db with SQLite's backup API."""
    import sqlite3
    from datetime import datetime

    path = Path(path)
    dest = path.parent / "backups" / f"{prefix}{datetime.now():%Y%m%d-%H%M%S}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dest


def upgrade(path: Path | str = DEFAULT_DB_PATH) -> None:
    """Bring the database to the latest migration (creates it if missing).

    An existing database with pending migrations is copied to backups/before-migration-*.db
    first; those copies are never deleted automatically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 0 and pending_migrations(path):
        backup_copy(path, "before-migration-")
    command.upgrade(alembic_config(path), "head")


def open_session(path: Path | str = DEFAULT_DB_PATH) -> Session:
    upgrade(path)
    return sessionmaker(make_engine(path), expire_on_commit=False)()
