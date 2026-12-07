from decimal import Decimal
from pathlib import Path

import pytest

from arbiter.config import Settings
from arbiter.db import open_session

FIXTURES = Path(__file__).parent / "fixtures"


def D(x) -> Decimal:
    return Decimal(str(x))


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "arbiter.db"


@pytest.fixture
def session(db_path):
    s = open_session(db_path)
    yield s
    s.close()
