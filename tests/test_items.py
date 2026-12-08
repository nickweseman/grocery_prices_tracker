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


def _pref(p, store):
    return p.preferred(store)


def test_import_5_item_csv(session):
    res = catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    assert res.ok, res.errors
    assert (res.added, res.updated, res.options_added) == (5, 0, 11)
    rows = catalog.list_products(session)
    assert [_pref(r, "amazon").listing_id for r in rows] == ["B00EXAMPL1", "B00EXAMPL2", "B00EXAMPL3", "B00EXAMPL4", "B00EXAMPL5"]
    milk = rows[1]
    assert _pref(milk, "walmart").listing_id == "10450115" and milk.size_unit == "fl_oz" and _pref(milk, "walmart").qty == 2
    assert _pref(rows[2], "walmart").listing_id == "123456789" and _pref(rows[2], "walmart").role == "preferred"
    coffee = rows[4]
    assert coffee.active is False and _pref(coffee, "amazon").size == D("24.2") and _pref(coffee, "walmart").size == D("30.5")
    other = [o for o in coffee.options if o.role == "other"]
    assert [(o.store, o.listing_id, o.size) for o in other] == [("walmart", "987654322", D(48))]
    assert rows[0].notes is None and rows[0].category == "Pantry"
    assert len(catalog.list_products(session, include_inactive=False)) == 4


def test_reimport_updates_not_duplicates(session):
    catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    text = catalog.export_csv(session)
    res = catalog.import_csv(session, text)
    assert res.ok, res.errors
    assert (res.added, res.updated, res.options_added, res.options_updated) == (0, 5, 0, 11)
    assert len(catalog.list_products(session)) == 5


def test_reimport_without_ids_matches_listings(session):
    catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    res = catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    # no product_id column: rows group by name into new items, whose listings already belong to the old ones
    assert not res.ok and any("belongs to item" in e for e in res.errors)


def test_export_import_round_trip(session, tmp_path):
    catalog.import_csv_file(session, FIXTURES / "items_5.csv")
    text = catalog.export_csv(session)
    assert text.splitlines()[0] == ",".join(catalog.CSV_COLUMNS)
    assert len(text.splitlines()) == 12
    catalog.update_product(session, 1, name="changed")
    res = catalog.import_csv(session, text)
    assert res.ok and res.updated == 5
    assert catalog.get_product(session, 1).name == "Peanut butter creamy 40 oz"


def test_bad_csv_is_all_or_nothing(session):
    text = (
        "name,size_unit,store,listing_id,size,role\n"
        "Good,oz,amazon,B00EXAMPL1,16,\n"
        "Bad unit,lb,amazon,B00EXAMPL2,16,\n"
        "Bad size,oz,walmart,333,-1,\n"
        "Dup,oz,amazon,B00EXAMPL1,16,\n"
        "Two preferred,oz,walmart,444,16,preferred\n"
        "Two preferred,oz,walmart,445,32,\n"
    )
    res = catalog.import_csv(session, text)
    assert not res.ok
    assert any(e.startswith("line 3:") and "size_unit" in e for e in res.errors)
    assert any(e.startswith("line 4:") and "size" in e for e in res.errors)
    assert any(e.startswith("line 5:") and "also on line 2" in e for e in res.errors)
    assert any("2 preferred Walmart" in e for e in res.errors)
    assert catalog.list_products(session) == []


def test_csv_unknown_and_missing_columns(session):
    res = catalog.import_csv(session, "name,listing_id,price\nX,B00EXAMPL1,3\n")
    assert not res.ok
    assert any("unknown columns: price" in e for e in res.errors)
    assert any("missing required columns" in e for e in res.errors)


def _eggs(session):
    return catalog.add_product(session, catalog.ProductIn(name=" Eggs ", size_unit="ct"), [
        catalog.OptionIn(store="amazon", listing_id="B00EXAMPL4", size="12"),
        catalog.OptionIn(store="walmart", listing_id="55555555", size="18"),
    ])


def test_crud(session):
    it = _eggs(session)
    assert it.name == "Eggs" and it.size_unit == "count" and it.active
    assert {(o.store, o.role, o.qty) for o in it.options} == {("amazon", "preferred", 1), ("walmart", "preferred", 1)}
    with pytest.raises(ValueError, match="already used by item"):
        _eggs(session)
    catalog.update_product(session, it.id, notes="XL at Amazon", suggest_larger_threshold="30%")
    p = catalog.get_product(session, it.id)
    assert p.notes == "XL at Amazon" and p.suggest_larger_threshold == D("0.3")
    with pytest.raises(ValidationError):
        catalog.update_product(session, it.id, size_unit="grams")
    catalog.set_active(session, it.id, False)
    assert catalog.list_products(session, include_inactive=False) == []
    catalog.delete_product(session, it.id)
    with pytest.raises(LookupError):
        catalog.get_product(session, it.id)


def test_add_product_needs_a_listing_and_one_preferred_per_store(session):
    with pytest.raises(ValueError, match="at least one"):
        catalog.add_product(session, catalog.ProductIn(name="X", size_unit="oz"), [])
    with pytest.raises(ValueError, match="only one preferred"):
        catalog.add_product(session, catalog.ProductIn(name="X", size_unit="oz"), [
            catalog.OptionIn(store="walmart", listing_id="1", size="9"),
            catalog.OptionIn(store="walmart", listing_id="2", size="16"),
        ])
    # one store only is fine
    p = catalog.add_product(session, catalog.ProductIn(name="Sweet potato", size_unit="oz"),
                            [catalog.OptionIn(store="walmart", listing_id="3", size="17.27")])
    assert p.preferred("amazon") is None and p.preferred("walmart").listing_id == "3"


def test_options_add_switch_and_remove(session):
    it = _eggs(session)
    big = catalog.add_option(session, it.id, catalog.OptionIn(store="walmart", listing_id="66666666", size="36", role="other"))
    assert big.role == "other" and catalog.get_product(session, it.id).preferred("walmart").listing_id == "55555555"
    with pytest.raises(ValueError, match="already used by this item"):
        catalog.add_option(session, it.id, catalog.OptionIn(store="walmart", listing_id="66666666", size="36"))
    # making a listing preferred turns the store's old preferred listing into an other size
    catalog.update_option(session, big.id, role="preferred")
    p = catalog.get_product(session, it.id)
    assert p.preferred("walmart").id == big.id
    assert [o.role for o in p.options_at("walmart") if o.listing_id == "55555555"] == ["other"]
    # an inactive preferred listing does not count
    catalog.update_option(session, big.id, active=False)
    assert catalog.get_product(session, it.id).preferred("walmart") is None
    catalog.delete_option(session, big.id)
    assert {o.listing_id for o in catalog.get_product(session, it.id).options} == {"B00EXAMPL4", "55555555"}
    amazon = catalog.get_product(session, it.id).preferred("amazon")
    catalog.delete_option(session, amazon.id)
    only = catalog.get_product(session, it.id).options[0]
    with pytest.raises(ValueError, match="only listing"):
        catalog.delete_option(session, only.id)


def test_tracked_options(session):
    it = _eggs(session)
    catalog.add_option(session, it.id, catalog.OptionIn(store="walmart", listing_id="66666666", size="36",
                                                        role="other", active=False))
    other = catalog.add_product(session, catalog.ProductIn(name="Off", size_unit="oz", active=False),
                                [catalog.OptionIn(store="amazon", listing_id="B00EXAMPL9", size="1")])
    assert [o.listing_id for o in catalog.tracked_options(session)] == ["B00EXAMPL4", "55555555"]
    assert [o.listing_id for o in catalog.tracked_options(session, [other.id])] == ["B00EXAMPL9"]
    assert [o.listing_id for o in catalog.tracked_options(session, store="walmart")] == ["55555555"]
