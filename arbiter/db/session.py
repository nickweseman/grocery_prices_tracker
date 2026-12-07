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


def upgrade(path: Path | str = DEFAULT_DB_PATH) -> None:
    """Bring the database to the latest migration (creates it if missing)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(path), "head")


def open_session(path: Path | str = DEFAULT_DB_PATH) -> Session:
    upgrade(path)
    return sessionmaker(make_engine(path), expire_on_commit=False)()
