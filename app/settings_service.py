from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AppSettings, ShippingMethod
from app.pricing import CalcParams


def get_settings(db: Session) -> AppSettings:
    """Return the single settings row (id=1), creating it with defaults."""
    settings = db.get(AppSettings, 1)
    if settings is None:
        settings = AppSettings(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def calc_params_from_settings(s: AppSettings, filament_price_per_kg: Decimal) -> CalcParams:
    return CalcParams(
        filament_price_per_kg=filament_price_per_kg,
        machine_cost=s.machine_cost,
        depreciation_years=s.depreciation_years,
        hours_per_year=s.hours_per_year,
        watts=s.watts,
        kwh_price=s.kwh_price,
        hourly_rate=s.hourly_rate,
        consumables=s.consumables,
        wear=s.wear,
        profit=s.profit,
        discount=s.discount,
    )


def default_shipping(db: Session) -> ShippingMethod | None:
    return db.scalars(
        select(ShippingMethod).where(ShippingMethod.is_default.is_(True)).order_by(ShippingMethod.id)
    ).first()


def mask_iban(iban: str) -> str:
    """Show the first and last four characters, e.g. `DE02 **** **** **** **56 78`."""
    compact = "".join((iban or "").split()).upper()
    if len(compact) <= 8:
        return "*" * len(compact)
    masked = compact[:4] + "*" * (len(compact) - 8) + compact[-4:]
    return " ".join(masked[i : i + 4] for i in range(0, len(masked), 4))
