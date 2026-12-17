from decimal import Decimal

import pytest

from app.numbers import format_decimal, format_eur, parse_decimal


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("0,41", Decimal("0.41")),
        ("1.234,50", Decimal("1234.50")),
        (" 15 ", Decimal("15")),
        ("0.41", Decimal("0.41")),
        ("1234.5", Decimal("1234.5")),
        ("-3", Decimal("-3")),
        ("12.345.678,9", Decimal("12345678.9")),
        ("-1.234,5", Decimal("-1234.5")),
        ("1.234", Decimal("1.234")),  # no comma: dot is the decimal separator
    ],
)
def test_parse_decimal(raw, expected):
    assert parse_decimal(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "1,2,3", "1e5", "NaN", "Infinity", "1.2,5", "12.34,5", "1.2.3,4", "1.23,4"])
def test_parse_decimal_rejects(raw):
    with pytest.raises(ValueError, match="Ungültige Zahl"):
        parse_decimal(raw)


def test_parse_decimal_empty():
    assert parse_decimal("", allow_empty=True) is None
    assert parse_decimal(None, allow_empty=True) is None
    assert parse_decimal("   ", allow_empty=True) is None
    with pytest.raises(ValueError):
        parse_decimal("")
    with pytest.raises(ValueError):
        parse_decimal(None)


def test_format_eur():
    assert format_eur(Decimal("1234.5")) == "1.234,50 €"
    assert format_eur(Decimal("0.4")) == "0,40 €"
    assert format_eur(Decimal("-12.345")) == "-12,35 €"


def test_format_decimal():
    assert format_decimal(Decimal("0.41")) == "0,41"
    assert format_decimal(Decimal("1234.5"), places=1) == "1.234,5"
