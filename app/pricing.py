"""Reine Preisformel und Rundung (Spec 5.7). Nur Decimal, keine Zwischenrundung."""

from dataclasses import dataclass, fields
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum

_CENT = Decimal("0.01")
_TEN_CENT = Decimal("0.1")
_NINETY_NINE = Decimal("0.99")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_SIXTY = Decimal("60")
_THOUSAND = Decimal("1000")


class RoundingMode(StrEnum):
    CENT = "cent"
    TEN_CENT = "10ct"
    NINETY_NINE = "99"


@dataclass(frozen=True)
class CalcParams:
    filament_price_per_kg: Decimal
    machine_cost: Decimal
    depreciation_years: Decimal
    hours_per_year: Decimal
    watts: Decimal
    kwh_price: Decimal
    hourly_rate: Decimal
    consumables: Decimal
    wear: Decimal  # Faktoren: 0.40 = 40 %
    profit: Decimal
    discount: Decimal


@dataclass(frozen=True)
class PrintJob:
    grams: Decimal
    print_minutes: Decimal
    labor_minutes: Decimal
    pieces_per_plate: int
    accessory_cost_per_piece: Decimal
    material_cost: Decimal | None = None  # sum over several filament sorts; None = grams x price


@dataclass(frozen=True)
class PriceResult:
    material: Decimal
    machine: Decimal
    energy: Decimal
    labor: Decimal
    consumables: Decimal
    accessories: Decimal
    cost_per_plate: Decimal
    price_per_plate: Decimal
    cost_per_piece: Decimal
    unit_price_raw: Decimal
    unit_price: Decimal
    manual: bool


def round_price(value: Decimal, mode: RoundingMode) -> Decimal:
    """Rundet immer aufwaerts."""
    if mode == RoundingMode.CENT:
        return value.quantize(_CENT, rounding=ROUND_CEILING)
    if mode == RoundingMode.TEN_CENT:
        return value.quantize(_TEN_CENT, rounding=ROUND_CEILING).quantize(_CENT)
    if mode == RoundingMode.NINETY_NINE:
        if value == 0:
            return Decimal("0")
        n = value.to_integral_value(rounding=ROUND_FLOOR)
        if value <= n + _NINETY_NINE:
            return n + _NINETY_NINE
        return n + _ONE + _NINETY_NINE
    raise ValueError(f"Unbekannter Rundungsmodus: {mode!r}")


def calculate(
    job: PrintJob,
    params: CalcParams,
    mode: RoundingMode,
    *,
    rounding_enabled: bool = True,
    manual_price: Decimal | None = None,
) -> PriceResult:
    if job.pieces_per_plate <= 0:
        raise ValueError("pieces_per_plate muss groesser als 0 sein")

    print_hours = job.print_minutes / _SIXTY
    labor_hours = job.labor_minutes / _SIXTY

    material = (
        job.material_cost
        if job.material_cost is not None
        else job.grams * params.filament_price_per_kg / _THOUSAND
    )
    machine = (
        print_hours * params.machine_cost / params.depreciation_years / params.hours_per_year
    )
    energy = print_hours * params.watts / _THOUSAND * params.kwh_price
    labor = labor_hours * params.hourly_rate
    consumables = params.consumables
    accessories = job.accessory_cost_per_piece * job.pieces_per_plate

    cost_per_plate = (
        material + machine + energy + consumables + labor
    ) * (_ONE + params.wear) + accessories
    price_per_plate = cost_per_plate * (_ONE + params.profit) * (_ONE - params.discount)
    pieces = Decimal(job.pieces_per_plate)
    cost_per_piece = cost_per_plate / pieces
    unit_price_raw = price_per_plate / pieces

    if manual_price is not None:
        unit_price = manual_price
    elif rounding_enabled:
        unit_price = round_price(unit_price_raw, mode)
    else:
        unit_price = round_price(unit_price_raw, RoundingMode.CENT)

    return PriceResult(
        material=material,
        machine=machine,
        energy=energy,
        labor=labor,
        consumables=consumables,
        accessories=accessories,
        cost_per_plate=cost_per_plate,
        price_per_plate=price_per_plate,
        cost_per_piece=cost_per_piece,
        unit_price_raw=unit_price_raw,
        unit_price=unit_price,
        manual=manual_price is not None,
    )


def profit_eur(result: PriceResult, quantity: int) -> Decimal:
    value = (result.unit_price - result.cost_per_piece) * quantity
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _to_str(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def params_to_dict(p: CalcParams) -> dict[str, str]:
    return {f.name: _to_str(getattr(p, f.name)) for f in fields(p)}


def result_to_dict(r: PriceResult) -> dict[str, str]:
    return {f.name: _to_str(getattr(r, f.name)) for f in fields(r)}
