"""Filament list and price resolution (Bambuddy catalog and local filaments)."""

import logging
import re
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bambuddy import BambuddyError, CatalogFilament
from app.models import Accessory, Article, ArticleAccessory, LocalFilament
from app.pricing import CalcParams, PriceResult, PrintJob, RoundingMode, calculate
from app.settings_service import calc_params_from_settings, get_settings

if TYPE_CHECKING:
    from app.bambuddy import BambuddyClient

log = logging.getLogger(__name__)

CATALOG_TTL_SECONDS = 300.0
BAMBUDDY_DOWN_HINT = "Bambuddy nicht erreichbar – lokale Filamentliste wird verwendet"

# Filament catalog per Bambuddy URL: (time loaded, entries). Failures are remembered by the
# client module instead (`app.bambuddy`, a short pause), so a down Bambuddy costs one timeout.
_CATALOG_CACHE: dict[str, tuple[float, list[CatalogFilament]]] = {}


def _now() -> float:
    return time.monotonic()


def clear_catalog_cache() -> None:
    _CATALOG_CACHE.clear()


class LoadedCatalog:
    """Stands in for the Bambuddy client while SQLite's write lock is held.

    Answers only with the catalog that was loaded before (and still fresh then); without one
    it raises BambuddyError, so the stored fallback prices apply. It never uses the network.
    """

    def __init__(self, base_url: str, items: list[CatalogFilament] | None) -> None:
        self.base_url = base_url
        self.items = items
        self.last_error: BambuddyError | None = None

    def list_filaments(self) -> list[CatalogFilament]:
        if self.items is None:
            raise BambuddyError("Bambuddy-Filamentkatalog nicht geladen.")
        return self.items


def _catalog(client: "BambuddyClient | LoadedCatalog") -> list[CatalogFilament]:
    """The Bambuddy filament catalog, cached for five minutes; raises BambuddyError."""
    if isinstance(client, LoadedCatalog):
        return client.list_filaments()
    hit = _CATALOG_CACHE.get(client.base_url)
    if hit is not None and _now() - hit[0] < CATALOG_TTL_SECONDS:
        return hit[1]
    items = client.list_filaments()
    _CATALOG_CACHE[client.base_url] = (_now(), items)
    return items


def load_catalog_for_lock(client: "BambuddyClient | None") -> LoadedCatalog | None:
    """Load (or reuse) the catalog now, before a write lock; see `LoadedCatalog`."""
    if client is None:
        return None
    try:
        items: list[CatalogFilament] | None = _catalog(client)
    except BambuddyError:  # already logged by the client; fallback prices apply
        items = None
    except Exception:  # unexpected: finalizing goes on with the fallback prices, with a trace
        log.exception("Bambuddy-Filamentkatalog: unerwarteter Fehler, Rückfallpreis gilt")
        items = None
    return LoadedCatalog(client.base_url, items)


class NoFilamentPrice(ValueError):
    """The article has no filament price at all."""

    def __init__(self) -> None:
        super().__init__("Kein Filament/Preis hinterlegt")


@dataclass(frozen=True)
class FilamentOption:
    source: str  # "bambuddy" | "local"
    ref: str
    name: str
    price_per_kg: Decimal
    type: str | None = None  # material (PLA, PETG, ...) when known


def default_local_filament(db: Session) -> LocalFilament | None:
    """The default local filament, else the first one, else None."""
    rows = db.scalars(select(LocalFilament).order_by(LocalFilament.id)).all()
    for row in rows:
        if row.is_default:
            return row
    return rows[0] if rows else None


def _catalog_name(item: CatalogFilament) -> str:
    brand = item.brand or ""
    if brand and not item.name.lower().startswith(brand.lower()):
        return f"{brand} {item.name}"
    return item.name


def list_filaments(
    db: Session, client: "BambuddyClient | None"
) -> tuple[list[FilamentOption], str | None]:
    """Selectable filaments (Bambuddy catalog first, then local) plus a note if Bambuddy failed."""
    local = [
        FilamentOption("local", str(f.id), f.name, f.price_per_kg)
        for f in db.scalars(select(LocalFilament).order_by(LocalFilament.id))
    ]
    if client is None:
        return local, None
    try:
        catalog = _catalog(client)
    except BambuddyError:
        return local, BAMBUDDY_DOWN_HINT
    except Exception:  # unexpected: the local list must keep working, but leave a trace
        log.exception("Bambuddy-Filamentliste: unerwarteter Fehler")
        return local, BAMBUDDY_DOWN_HINT
    remote = [
        FilamentOption("bambuddy", str(c.id), _catalog_name(c), c.cost_per_kg, c.type or None)
        for c in catalog
    ]
    return remote + local, None


def match_filament(
    options: list[FilamentOption], filament_type: str | None, filament_color: str | None
) -> FilamentOption | None:
    """First option of the given material (case-insensitive); None if nothing fits.

    Only the type counts for now (`filament_color` is accepted for later). Options without a
    type (local filaments) match when the material is a word of their name ("PLA Weiß").
    """
    wanted = (filament_type or "").strip().lower()
    if not wanted:
        return None
    for option in options:
        if option.type is not None:
            if option.type.strip().lower() == wanted:
                return option
        elif wanted in re.split(r"[^\w+]+", option.name.lower()):
            return option
    return None


def _store_fallback(article: Article, name: str, price: Decimal) -> None:
    """Remember the current name/price on the article, touching it only if they changed."""
    if article.filament_price_per_kg != price:
        article.filament_price_per_kg = price
    if article.filament_name != name:
        article.filament_name = name


def commit_fallbacks(db: Session) -> None:
    """Persist refreshed fallback prices after a page priced articles (no-op if none changed).

    Without this a read-only page would show the live Bambuddy price while the database still
    holds the old one, and a later finalize with Bambuddy down would freeze the stale price.
    """
    if db.dirty:
        db.commit()


def resolve_filament_price(db: Session, article: Article, client: "BambuddyClient | None") -> Decimal:
    """Current price per kg; updates the article's stored fallback price.

    A Bambuddy filament is looked up in the catalog; if Bambuddy is unreachable or no longer
    has it, the stored fallback price applies.
    """
    if article.filament_source == "local" and article.filament_ref:
        try:
            fil = db.get(LocalFilament, int(article.filament_ref))
        except ValueError:
            fil = None
        if fil is not None:
            _store_fallback(article, fil.name, fil.price_per_kg)
            return fil.price_per_kg
    if article.filament_source == "bambuddy" and article.filament_ref and client is not None:
        try:
            catalog = _catalog(client)
        except BambuddyError:  # already logged by the client; the stored price applies
            catalog = []
        except Exception:  # unexpected: pricing still falls back and goes on, with a trace
            log.exception("Bambuddy-Filamentkatalog: unerwarteter Fehler, Rückfallpreis gilt")
            catalog = []
        for item in catalog:
            if str(item.id) == article.filament_ref:
                _store_fallback(article, _catalog_name(item), item.cost_per_kg)
                return item.cost_per_kg
    if article.filament_price_per_kg is None:
        raise NoFilamentPrice
    return article.filament_price_per_kg


def accessory_cost_for(db: Session, bom: dict[int, int]) -> Decimal:
    """Cost per piece of a bill of materials {accessory_id: qty_per_piece} at current prices."""
    total = Decimal("0")
    for acc_id, qty in bom.items():
        acc = db.get(Accessory, acc_id)
        if acc is not None:
            total += Decimal(qty) * acc.unit_cost
    return total


def accessory_cost_per_piece(db: Session, article_id: int | None) -> Decimal:
    if article_id is None:
        return Decimal("0")
    rows = db.execute(
        select(ArticleAccessory.accessory_id, ArticleAccessory.qty_per_piece).where(
            ArticleAccessory.article_id == article_id
        )
    ).all()
    return accessory_cost_for(db, {a: q for a, q in rows})

def calc_for_values(
    db: Session,
    *,
    grams: Decimal,
    print_minutes: Decimal,
    labor_minutes: Decimal,
    pieces_per_plate: int,
    filament_price_per_kg: Decimal,
    accessory_cost: Decimal,
    wear: Decimal | None = None,
    profit: Decimal | None = None,
    discount: Decimal | None = None,
    consumables: Decimal | None = None,
    manual_price: Decimal | None = None,
    rounding_enabled: bool = True,
) -> tuple[CalcParams, PriceResult]:
    """Combine settings with per-article overrides (None = use the settings default).

    Returns the effective parameters together with the result (frozen at finalizing).
    """
    settings = get_settings(db)
    params = calc_params_from_settings(settings, filament_price_per_kg)
    overrides = {"wear": wear, "profit": profit, "discount": discount, "consumables": consumables}
    params = replace(params, **{k: v for k, v in overrides.items() if v is not None})
    job = PrintJob(grams, print_minutes, labor_minutes, pieces_per_plate, accessory_cost)
    result = calculate(
        job, params, RoundingMode(settings.rounding_mode),
        rounding_enabled=rounding_enabled, manual_price=manual_price,
    )  # fmt: skip
    return params, result


def price_for_values(db: Session, **values) -> PriceResult:
    """Like `calc_for_values`, only the result."""
    return calc_for_values(db, **values)[1]


def article_price(
    db: Session,
    article: Article,
    client: "BambuddyClient | None",
    quantity: int = 1,
    *,
    bom: dict[int, int] | None = None,
    overrides: dict[str, Decimal | bool | None] | None = None,
) -> PriceResult:
    """Price of a print article (single resolution path, also used by the live calculation).

    `quantity` is accepted for symmetry; the unit price does not depend on it. `bom` overrides the
    stored bill of materials (used for unsaved form values). `overrides` (invoice line values:
    wear, profit, discount, consumables, manual_price, rounding_enabled) layer on top of the
    article's own overrides; a None value means "inherit from the article".
    """
    return article_calc(db, article, client, quantity, bom=bom, overrides=overrides)[1]


def article_calc(
    db: Session,
    article: Article,
    client: "BambuddyClient | None",
    quantity: int = 1,
    *,
    bom: dict[int, int] | None = None,
    overrides: dict[str, Decimal | bool | None] | None = None,
) -> tuple[CalcParams, PriceResult]:
    """`article_price` plus the effective calculation parameters."""
    if article.kind != "print":
        raise ValueError("Nur Druckprodukte werden kalkuliert")
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    return calc_for_values(
        db,
        grams=article.grams or Decimal("0"),
        print_minutes=Decimal(article.print_minutes or 0),
        labor_minutes=Decimal(article.labor_minutes or 0),
        pieces_per_plate=article.pieces_per_plate or 1,
        filament_price_per_kg=resolve_filament_price(db, article, client),
        accessory_cost=(
            accessory_cost_per_piece(db, article.id) if bom is None else accessory_cost_for(db, bom)
        ),
        wear=ov.get("wear", article.wear),
        profit=ov.get("profit", article.profit),
        discount=ov.get("discount", article.discount),
        consumables=ov.get("consumables", article.consumables),
        manual_price=ov.get("manual_price", article.manual_price),
        rounding_enabled=ov.get("rounding_enabled", article.rounding_enabled),
    )
