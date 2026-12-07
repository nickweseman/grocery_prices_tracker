import pytest

from arbiter.pricing.units import Size, UnitError, parse_size_text, to_base, unit_mismatch
from tests.conftest import D


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        ("16", "oz", Size(D(16), "oz")),
        ("2", "lb", Size(D(32), "oz")),
        ("1", "kg", Size(D("35.2740"), "oz")),
        ("453.59237", "g", Size(D("16.0000"), "oz")),
        ("1", "gal", Size(D(128), "fl_oz")),
        ("1", "qt", Size(D(32), "fl_oz")),
        ("1", "L", Size(D("33.8140"), "fl_oz")),
        ("500", "ml", Size(D("16.9070"), "fl_oz")),
        ("64", "fl oz", Size(D(64), "fl_oz")),
        ("24", "ct", Size(D(24), "count")),
    ],
)
def test_to_base(value, unit, expected):
    assert to_base(value, unit) == expected


def test_unknown_unit():
    with pytest.raises(UnitError):
        to_base("1", "furlong")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12 x 1.5 oz", Size(D(18), "oz")),
        ("Pack of 6, 12 fl oz", Size(D(72), "fl_oz")),
        ("16.9 Fl Oz (Pack of 24)", Size(D("405.6"), "fl_oz")),
        ("2 lb bag", Size(D(32), "oz")),
        ("24 ct", Size(D(24), "count")),
        ("Pack of 12", Size(D(12), "count")),
        ("1 Gallon", Size(D(128), "fl_oz")),
        ("40 Ounce", Size(D(40), "oz")),
    ],
)
def test_parse_size_text(text, expected):
    assert parse_size_text(text) == expected


def test_parse_size_text_fails_loudly():
    with pytest.raises(UnitError):
        parse_size_text("Family size")


def test_size_must_be_positive_base_unit():
    with pytest.raises(UnitError):
        Size(D(0), "oz")
    with pytest.raises(UnitError):
        Size(D(1), "lb")


def test_unit_mismatch():
    assert unit_mismatch(Size(D(1), "oz"), Size(D(1), "fl_oz"))
    assert unit_mismatch(Size(D(1), "count"), Size(D(1), "oz"))
    assert not unit_mismatch(Size(D(1), "oz"), Size(D(2), "oz"))
