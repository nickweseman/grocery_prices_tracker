"""Sizes in base units: weight in oz, liquid in fl_oz, multipacks as total count."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

BaseUnit = Literal["oz", "fl_oz", "count"]
BASE_UNITS: tuple[str, ...] = ("oz", "fl_oz", "count")

SIZE_PLACES = Decimal("0.0001")

# unit alias -> (base unit, factor to base)
_CONVERSIONS: dict[str, tuple[str, Decimal]] = {}


def _reg(base: str, factor: str, *aliases: str) -> None:
    for a in aliases:
        _CONVERSIONS[a] = (base, Decimal(factor))


# Weight -> ounces (1 oz = 28.349523125 g exactly)
_reg("oz", "1", "oz", "ounce", "ounces", "wt oz", "net wt oz")
_reg("oz", "16", "lb", "lbs", "pound", "pounds")
_reg("oz", str(Decimal(1) / Decimal("28.349523125")), "g", "gram", "grams", "gr")
_reg("oz", str(Decimal(1000) / Decimal("28.349523125")), "kg", "kilogram", "kilograms")
# Liquid -> US fluid ounces (1 fl oz = 29.5735295625 mL exactly)
_reg("fl_oz", "1", "fl oz", "fl_oz", "fl. oz", "fl.oz", "floz", "fluid ounce", "fluid ounces")
_reg("fl_oz", str(Decimal(1) / Decimal("29.5735295625")), "ml", "milliliter", "milliliters")
_reg("fl_oz", str(Decimal(1000) / Decimal("29.5735295625")), "l", "liter", "liters", "litre", "litres")
_reg("fl_oz", "128", "gal", "gallon", "gallons")
_reg("fl_oz", "32", "qt", "quart", "quarts")
_reg("fl_oz", "16", "pt", "pint", "pints")
_reg("fl_oz", "8", "cup", "cups")
# Count
_reg("count", "1", "count", "ct", "cnt", "each", "ea", "pack", "pk", "piece", "pieces", "pc", "pcs")


class UnitError(ValueError):
    pass


@dataclass(frozen=True)
class Size:
    value: Decimal
    unit: BaseUnit

    def __post_init__(self):
        if self.unit not in BASE_UNITS:
            raise UnitError(f"not a base unit: {self.unit!r}")
        if not isinstance(self.value, Decimal):
            raise TypeError("Size.value must be Decimal")
        if self.value <= 0:
            raise UnitError("size must be positive")


def _norm_unit(unit: str) -> str:
    u = unit.strip().lower().replace("_", " ")
    u = re.sub(r"\s+", " ", u)
    return u.rstrip(".")


def to_base(value: Decimal | str | int, unit: str) -> Size:
    """Convert a value in any supported unit to a Size in its base unit, 4 decimal places."""
    value = Decimal(str(value))
    key = _norm_unit(unit)
    if key not in _CONVERSIONS:
        # Allow "fl_oz" written as "fl oz" etc. after normalization
        raise UnitError(f"unknown unit: {unit!r}")
    base, factor = _CONVERSIONS[key]
    return Size((value * factor).quantize(SIZE_PLACES), base)  # type: ignore[arg-type]


_NUM = r"(\d+(?:\.\d+)?)"
_UNIT_ALT = "|".join(sorted((re.escape(k) for k in _CONVERSIONS), key=len, reverse=True))
_MULTI = re.compile(rf"{_NUM}\s*(?:x|×|\*)\s*{_NUM}\s*-?\s*({_UNIT_ALT})\b", re.I)
_SINGLE = re.compile(rf"{_NUM}\s*-?\s*({_UNIT_ALT})(?![a-z])", re.I)
_PACK_OF = re.compile(rf"(?:pack of|case of|set of)\s*{_NUM}|{_NUM}\s*-?\s*(?:pack|pk|count|ct)\b", re.I)


def parse_size_text(text: str) -> Size:
    """Parse displayed size text such as '12 x 1.5 oz', '2 lb', '64 fl oz', '24 ct'.

    A multipack 'N x M unit' becomes N*M base units. A 'Pack of N' alongside a per-unit
    weight or volume multiplies it. Raises UnitError when no size is recognized.
    """
    t = text.strip()
    m = _MULTI.search(t)
    if m:
        n, each, unit = m.groups()
        s = to_base(Decimal(each), unit)
        return Size((s.value * Decimal(n)).quantize(SIZE_PLACES), s.unit)

    measures = [to_base(Decimal(v), u) for v, u in _SINGLE.findall(t)]
    non_count = [s for s in measures if s.unit != "count"]
    if non_count:
        s = non_count[0]
        pack = _PACK_OF.search(t)
        if pack:
            n = Decimal(pack.group(1) or pack.group(2))
            # Only multiply when the pack count is not the measure itself
            if n > 1 and not re.search(r"\btotal\b", t, re.I):
                return Size((s.value * n).quantize(SIZE_PLACES), s.unit)
        return s
    if measures:
        return measures[0]
    pack = _PACK_OF.search(t)
    if pack:
        return Size(Decimal(pack.group(1) or pack.group(2)).quantize(SIZE_PLACES), "count")
    raise UnitError(f"could not parse size from {text!r}")


def unit_mismatch(a: Size | None, b: Size | None) -> bool:
    """True when both sizes are known and use different base units."""
    return a is not None and b is not None and a.unit != b.unit
