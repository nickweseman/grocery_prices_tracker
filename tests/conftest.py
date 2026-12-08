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


def add_pair(session, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111", amazon_size=1,
             walmart_size=1, size_unit="oz", default_qty=1, others=(), **product_fields):
    """An item with a preferred listing at each store (pass None to leave a store out), plus
    optional other sizes given as (store, listing_id, size)."""
    from arbiter.items import OptionIn, ProductIn, add_product

    opts = []
    for store, listing, size in (("amazon", amazon_asin, amazon_size), ("walmart", walmart_item_id, walmart_size)):
        if listing is not None:
            opts.append(OptionIn(store=store, listing_id=listing, size=size, qty=default_qty))
    for store, listing, size in others:
        opts.append(OptionIn(store=store, listing_id=listing, size=size, role="other"))
    return add_product(session, ProductIn(name=name, size_unit=size_unit, **product_fields), opts)


def opt(product, store, role="preferred"):
    """The product's first option at a store with that role."""
    return next(o for o in product.options if o.store == store and o.role == role)
