import pytest
from pydantic import ValidationError

from arbiter import items as catalog
from tests.conftest import D, FIXTURES


@pytest.mark.parametrize(
    "text,asin",
    [
        ("B00EXAMPL1", "B00EXAMPL1"),
        ("b00exampl1", "B00EXAMPL1"),
        ("https://www.amazon.com/Some-Product-Name/dp/B07XJ8C8F5?th=1", "B07XJ8C8F5"),
        ("https://www.amazon.com/gp/product/B07XJ8C8F5/ref=ox_sc", "B07XJ8C8F5"),
        ("https://www.amazon.com/dp/B07XJ8C8F5", "B07XJ8C8F5"),
    ],
)
def test_extract_asin(text, asin):
    assert catalog.extract_asin(text) == asin


@pytest.mark.parametrize(
    "text,wid",
    [
        ("10450114", "10450114"),
        ("https://www.walmart.com/ip/Great-Value-Whole-Milk-1-Gallon/10450114", "10450114"),
        ("https://www.walmart.com/ip/10450114?classType=REGULAR", "10450114"),
    ],
)
def test_extract_walmart_id(text, wid):
    assert catalog.extract_walmart_id(text) == wid


@pytest.mark.parametrize("bad", ["https://www.amazon.com/s?k=milk", "B00SHORT", ""])
def test_extract_asin_rejects(bad):
    with pytest.raises(ValueError):
        catalog.extract_asin(bad)


def test_import_5_item_csv(session):
    res = catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    assert res.ok, res.errors
    assert (res.added, res.updated) == (5, 0)
    rows = catalog.list_items(session)
    assert [r.amazon_asin for r in rows] == ["B00EXAMPL1", "B00EXAMPL2", "B00EXAMPL3", "B00EXAMPL4", "B00EXAMPL5"]
    milk = rows[1]
    assert milk.walmart_item_id == "10450115" and milk.size_unit == "fl_oz" and milk.default_qty == 2
    assert rows[2].walmart_item_id == "123456789"
    coffee = rows[4]
    assert coffee.active is False and coffee.amazon_size == D("24.2") and coffee.walmart_size == D("30.5")
    assert rows[0].notes is None and rows[0].category == "Pantry"
    assert len(catalog.list_items(session, include_inactive=False)) == 4


def test_reimport_updates_not_duplicates(session):
    catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    res = catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    assert (res.added, res.updated) == (0, 5)
    assert len(catalog.list_items(session)) == 5


def test_export_import_round_trip(session, tmp_path):
    catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    text = catalog.export_csv(session)
    assert text.splitlines()[0] == ",".join(catalog.CSV_COLUMNS)
    catalog.update_item(session, 1, name="changed")
    res = catalog.import_csv(session, text)
    assert res.ok and res.updated == 5
    assert catalog.get_item(session, 1).name == "Peanut butter creamy 40 oz"


def test_bad_csv_is_all_or_nothing(session):
    text = (
        "name,amazon_asin,walmart_item_id,amazon_size,walmart_size,size_unit\n"
        "Good,B00EXAMPL1,111,16,16,oz\n"
        "Bad unit,B00EXAMPL2,222,16,16,lb\n"
        "Bad size,B00EXAMPL3,333,-1,16,oz\n"
        "Dup,B00EXAMPL1,111,16,16,oz\n"
    )
    res = catalog.import_csv(session, text)
    assert not res.ok
    assert any(e.startswith("line 3:") and "size_unit" in e for e in res.errors)
    assert any(e.startswith("line 4:") and "amazon_size" in e for e in res.errors)
    assert any(e.startswith("line 5:") and "duplicate" in e for e in res.errors)
    assert catalog.list_items(session) == []


def test_csv_unknown_and_missing_columns(session):
    res = catalog.import_csv(session, "name,amazon_asin,price\nX,B00EXAMPL1,3\n")
    assert not res.ok
    assert any("unknown columns: price" in e for e in res.errors)
    assert any("missing required columns" in e for e in res.errors)


def test_crud(session):
    data = catalog.ItemIn(name=" Eggs ", amazon_asin="B00EXAMPL4", walmart_item_id="55555555",
                          amazon_size="18", walmart_size="18", size_unit="ct")
    it = catalog.add_item(session, data)
    assert it.name == "Eggs" and it.size_unit == "count" and it.active and it.default_qty == 1
    with pytest.raises(ValueError):
        catalog.add_item(session, data)
    catalog.update_item(session, it.id, default_qty=3, walmart_size=D(12))
    assert catalog.get_item(session, it.id).default_qty == 3
    with pytest.raises(ValidationError):
        catalog.update_item(session, it.id, size_unit="grams")
    catalog.set_active(session, it.id, False)
    assert catalog.list_items(session, include_inactive=False) == []
    catalog.delete_item(session, it.id)
    with pytest.raises(LookupError):
        catalog.get_item(session, it.id)
