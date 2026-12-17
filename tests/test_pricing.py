from dataclasses import fields, replace
from decimal import Decimal

import pytest

from app.pricing import (
    CalcParams,
    PriceResult,
    PrintJob,
    RoundingMode,
    calculate,
    params_to_dict,
    profit_eur,
    result_to_dict,
    round_price,
)

D = Decimal

PARAMS = CalcParams(
    filament_price_per_kg=D("20"),
    machine_cost=D("1000"),
    depreciation_years=D("3"),
    hours_per_year=D("2500"),
    watts=D("300"),
    kwh_price=D("0.41"),
    hourly_rate=D("15"),
    consumables=D("0.20"),
    wear=D("0.40"),
    profit=D("1.00"),
    discount=D("0"),
)

JOB = PrintJob(
    grams=D("100"),
    print_minutes=D("120"),
    labor_minutes=D("15"),
    pieces_per_plate=4,
    accessory_cost_per_piece=D("0.32"),  # 4 x 0,08 EUR
)


def test_reference_example():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE)
    assert r.material == Decimal("2.00")
    assert r.energy == Decimal("0.246")
    assert r.labor == Decimal("3.75")
    assert r.accessories == Decimal("1.28")
    assert r.unit_price_raw.quantize(Decimal("0.0001")) == Decimal("5.1639")
    assert r.unit_price == Decimal("5.99")
    assert profit_eur(r, 3) == Decimal("10.22")


@pytest.mark.parametrize(
    "mode,expected",
    [
        (RoundingMode.CENT, "5.17"),
        (RoundingMode.TEN_CENT, "5.20"),
        (RoundingMode.NINETY_NINE, "5.99"),
    ],
)
def test_rounding_modes(mode, expected):
    assert calculate(JOB, PARAMS, mode).unit_price == Decimal(expected)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("3.48", "3.99"),
        ("4.02", "4.99"),
        ("3.99", "3.99"),
        ("3.991", "4.99"),
        ("0.35", "0.99"),
        ("0", "0"),
    ],
)
def test_round_99(value, expected):
    assert round_price(Decimal(value), RoundingMode.NINETY_NINE) == Decimal(expected)


def test_round_always_up():
    assert round_price(Decimal("5.001"), RoundingMode.CENT) == Decimal("5.01")


def test_round_ten_cent_always_up():
    assert round_price(Decimal("5.001"), RoundingMode.TEN_CENT) == Decimal("5.10")
    assert round_price(Decimal("5.10"), RoundingMode.TEN_CENT) == Decimal("5.10")


def test_manual_price_not_rounded():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE, manual_price=Decimal("4.20"))
    assert r.unit_price == Decimal("4.20") and r.manual


def test_rounding_disabled_uses_cent():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE, rounding_enabled=False)
    assert r.unit_price == Decimal("5.17")
    assert not r.manual


def test_discount_applies_before_division():
    params = replace(PARAMS, discount=Decimal("0.10"))
    r = calculate(JOB, params, RoundingMode.NINETY_NINE)
    expected = (Decimal("5.1638667") * Decimal("0.9")).quantize(Decimal("0.0001"))
    assert r.unit_price_raw.quantize(Decimal("0.0001")) == expected


def test_pieces_per_plate_must_be_positive():
    with pytest.raises(ValueError):
        calculate(replace(JOB, pieces_per_plate=0), PARAMS, RoundingMode.CENT)


def test_profit_uses_manual_price_against_cost():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE, manual_price=Decimal("4.20"))
    # (4.20 - 2.58193...) * 2 = 3.2361 -> 3.24
    assert profit_eur(r, 2) == Decimal("3.24")


def test_dict_keys_match_dataclass_fields():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE)
    pd = params_to_dict(PARAMS)
    rd = result_to_dict(r)
    assert set(pd) == {f.name for f in fields(CalcParams)}
    assert set(rd) == {f.name for f in fields(PriceResult)}
    assert pd["wear"] == "0.40"
    assert rd["manual"] == "false"
    assert result_to_dict(
        calculate(JOB, PARAMS, RoundingMode.CENT, manual_price=Decimal("1"))
    )["manual"] == "true"
    assert all(isinstance(v, str) for v in {**pd, **rd}.values())
