"""Filament options and price resolution through filament sorts (Bambuddy spools, local).

An article points to a sort by its key (`filament_source="sort"`, `filament_ref=<key>`). Its
price per kg comes from the sort in the database; the stored `filament_price_per_kg` follows it
as fallback (used when the sort is gone or has no price). Pages that have a Bambuddy client
refresh the Bambuddy sorts first (`ensure_fresh_sorts`, at most once per five minutes, never
while Bambuddy is in its failure pause). Pricing with `client=None` never uses the network: that
is how finalizing prices under SQLite's write lock.

v1 references (`filament_source` "bambuddy" = catalog id, "local" = local filament id) and
sort articles without a key price from the fallback only and need a new sort
(`Article.needs_filament_reassign`).
"""

import logging
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import local_now
from app.db import holds_write_lock
from app.filament_sorts import ensure_fresh_sorts, find_sort, selectable_sorts
from app.models import Accessory, Article, ArticleAccessory, ArticleFilament, FilamentSort
from app.pricing import CalcParams, PriceResult, PrintJob, RoundingMode, calculate
from app.settings_service import calc_params_from_settings, get_settings

if TYPE_CHECKING:
    from app.bambuddy import BambuddyClient

log = logging.getLogger(__name__)

SORT_PREFIX = "sort:"
MAX_SORT_KEY_LENGTH = 500  # four parts of at most 100 characters plus separators, with room
PRICE_NOTE_SUFFIX = "Es gelten die zuletzt geladenen Filamentpreise bzw. die gespeicherten Rückfallpreise."
SORTS_NOTE_SUFFIX = "Es gilt der zuletzt geladene Stand der Filament-Sorten."
GROUP_BAMBUDDY = "Bambuddy"
GROUP_LOCAL = "Lokal"


class NoFilamentPrice(ValueError):
    """The article has no filament price at all."""

    def __init__(self) -> None:
        super().__init__("Kein Filament/Preis hinterlegt")


@dataclass(frozen=True)
class FilamentOption:
    source: str  # always "sort" (form value "sort:<key>")
    ref: str  # the sort key
    name: str  # "Hersteller Material Subtyp Farbe"
    price_per_kg: Decimal | None
    note: str | None = None  # "nicht mehr in Bambuddy", "Preise weichen ab", "ohne Preis"
    group: str = GROUP_LOCAL  # "Bambuddy" | "Lokal"
    material: str = ""
    color: str = ""
    rgba: str | None = None
    brand: str = ""

    @property
    def value(self) -> str:
        return f"{self.source}:{self.ref}"

    @property
    def selectable(self) -> bool:
        """Only sorts with a price can be chosen (an article must be priceable)."""
        return self.price_per_kg is not None


def sort_name(row: FilamentSort) -> str:
    parts = (row.brand, row.material, row.subtype, row.color)
    return " ".join(" ".join(p.split()) for p in parts if p and p.strip())


def option_for(row: FilamentSort) -> FilamentOption:
    notes = []
    if row.source == "bambuddy" and row.stale:
        notes.append("nicht mehr in Bambuddy")
    if row.price_mismatch:
        notes.append("Preise weichen ab")
    if row.price_per_kg is None:
        notes.append("ohne Preis")
    return FilamentOption(
        source="sort", ref=row.key, name=sort_name(row) or row.key, price_per_kg=row.price_per_kg,
        note=", ".join(notes) or None,
        group=GROUP_BAMBUDDY if row.source == "bambuddy" else GROUP_LOCAL,
        material=row.material or "", color=row.color or "", rgba=row.rgba, brand=row.brand or "",
    )  # fmt: skip


def refresh_sorts(db: Session, client: "BambuddyClient | None") -> str | None:
    """`ensure_fresh_sorts` now (network only with a client; never call it under a write lock);
    returns the sync failure reason, if any.

    The sync runs in its own short session, so its commit (or a rollback after an unexpected
    error) never touches pending changes of `db` (e.g. a draft about to be finalized). Sorts
    `db` had loaded are expired afterwards and read again. While `db` holds the write lock
    nothing is synced (the side session would wait for it). An unexpected error is logged
    and pricing goes on with the sorts as stored.
    """
    if holds_write_lock(db):  # a second writer would wait for us: use the sorts as stored
        return get_settings(db).filament_sync_note if client is not None else None
    try:
        with Session(bind=db.get_bind(), autoflush=False, expire_on_commit=False) as side:
            note = ensure_fresh_sorts(side, client, local_now())
    except Exception:  # pricing must keep working; leave a trace
        log.exception("Bambuddy-Spuleninventar: unerwarteter Fehler, gespeicherte Sorten gelten")
        note = "Bambuddy-Spuleninventar konnte nicht geladen werden."
    for obj in list(db.identity_map.values()):
        if isinstance(obj, FilamentSort) and obj not in db.dirty:
            db.expire(obj)  # read again: the sync may have changed them
    return note


def list_filaments(
    db: Session, client: "BambuddyClient | None"
) -> tuple[list[FilamentOption], str | None]:
    """Selectable sorts (Bambuddy first precedence, then local) plus a hint if the sync failed."""
    note = refresh_sorts(db, client) if client is not None else None
    options = [option_for(row) for row in selectable_sorts(db)]
    return options, (f"{note} {SORTS_NOTE_SUFFIX}" if note else None)


def pricing_note(db: Session, client: "BambuddyClient | None") -> str | None:
    """Hint for pages that price something while the Bambuddy sync fails (None = all fine)."""
    if client is None:
        return None
    note = refresh_sorts(db, client)
    return f"{note} {PRICE_NOTE_SUFFIX}" if note else None


_HEX = re.compile(r"#?([0-9a-f]{6})([0-9a-f]{2})?")


def _hex(value: str | None) -> str | None:
    m = _HEX.fullmatch((value or "").strip().casefold())
    return m.group(1) if m else None


COLOR_NEAR = 30  # RGB distance up to which two hex colors count as the same color


def _rgb(value: str | None) -> tuple[int, int, int] | None:
    h = _hex(value)
    return None if h is None else (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _same_color(option: FilamentOption, color: str) -> bool:
    if not color:
        return False
    if option.color.strip().casefold() == color:
        return True
    wanted = _rgb(color)
    if wanted is None:
        return False
    for other in (_rgb(option.rgba), _rgb(option.color)):
        if other is not None and sum((a - b) ** 2 for a, b in zip(wanted, other)) <= COLOR_NEAR**2:
            return True
    return False


def match_filament(
    options: list[FilamentOption],
    filament_type: str | None,
    filament_color: str | None,
    brand: str | None = None,
) -> FilamentOption | None:
    """Preselection for a filament of an archive: ONLY when exactly one priced sort matches the
    material (casefold contains), the color (name equal, or hex equal/near the sort's rgba) and,
    if the data names a brand, the brand. Anything else gives None (the user chooses)."""
    wanted = (filament_type or "").strip().casefold()
    color = (filament_color or "").strip().casefold()
    if not wanted or not color:
        return None
    found = [
        o for o in options
        if o.selectable and wanted in o.material.casefold() and _same_color(o, color)
        and (not brand or brand.casefold() in f"{o.brand} {o.name}".casefold())
    ]  # fmt: skip
    return found[0] if len(found) == 1 else None


def _store_fallback(article: Article, name: str, price: Decimal) -> None:
    """Remember the current name/price on the article, touching it only if they changed."""
    if article.filament_price_per_kg != price:
        article.filament_price_per_kg = price
    if article.filament_name != name:
        article.filament_name = name


def commit_fallbacks(db: Session) -> None:
    """Persist refreshed fallback prices after a page priced articles (no-op if none changed).

    Without this a read-only page would show the live sort price while the database still
    holds the old fallback, which a later change of the sort (deleted, no price) would bring back.
    """
    if db.dirty:
        db.commit()


def resolve_filament_price(db: Session, article: Article, client: "BambuddyClient | None") -> Decimal:
    """Current price per kg; updates the article's stored fallback price.

    Source "sort": the sort's price (Bambuddy sort before a local one with the same key; stale
    sorts keep their last price); sort gone or without price -> fallback. Legacy sources
    ("bambuddy" catalog, "local", sort without key): fallback only. No price -> NoFilamentPrice.
    With a client the Bambuddy sorts are refreshed first (see `refresh_sorts`); without one
    only the database is read.
    """
    if article.filament_source == "sort" and article.filament_ref:
        if client is not None:
            refresh_sorts(db, client)
        row = find_sort(db, article.filament_ref)
        if row is not None and row.price_per_kg is not None:
            _store_fallback(article, sort_name(row) or row.key, row.price_per_kg)
            return row.price_per_kg
    if article.filament_price_per_kg is None:
        raise NoFilamentPrice
    return article.filament_price_per_kg


def filament_rows(db: Session, article: Article) -> list:
    """The filament rows of a saved article (by position); legacy articles without rows give
    the article itself (it has the same attributes)."""
    rows = []
    if article.id is not None:
        rows = list(db.scalars(
            select(ArticleFilament).where(ArticleFilament.article_id == article.id)
            .order_by(ArticleFilament.position, ArticleFilament.id)
        ))
    if rows:
        return rows
    return [article]  # same attribute names: grams, filament_*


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
    material_cost: Decimal | None = None,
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
    job = PrintJob(grams, print_minutes, labor_minutes, pieces_per_plate, accessory_cost, material_cost)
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
    filaments: list | None = None,
) -> PriceResult:
    """Price of a print article (single resolution path, also used by the live calculation).

    `quantity` is accepted for symmetry; the unit price does not depend on it. `bom` overrides the
    stored bill of materials (used for unsaved form values). `overrides` (invoice line values:
    wear, profit, discount, consumables, manual_price, rounding_enabled) layer on top of the
    article's own overrides; a None value means "inherit from the article".
    """
    return article_calc(
        db, article, client, quantity, bom=bom, overrides=overrides, filaments=filaments
    )[1]


def article_calc(
    db: Session,
    article: Article,
    client: "BambuddyClient | None",
    quantity: int = 1,
    *,
    bom: dict[int, int] | None = None,
    overrides: dict[str, Decimal | bool | None] | None = None,
    filaments: list | None = None,
) -> tuple[CalcParams, PriceResult]:
    """`article_price` plus the effective calculation parameters. `filaments` = unsaved rows
    (form values); else the article's own rows. Material cost = sum of grams/1000 x price."""
    if article.kind != "print":
        raise ValueError("Nur Druckprodukte werden kalkuliert")
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    rows = filaments if filaments is not None else filament_rows(db, article)
    prices = [resolve_filament_price(db, r, client) for r in rows]
    material = sum((r.grams * p / 1000 for r, p in zip(rows, prices)), Decimal("0"))
    grams = sum((r.grams for r in rows), Decimal("0"))
    return calc_for_values(
        db,
        grams=grams,
        material_cost=material,
        print_minutes=Decimal(article.print_minutes or 0),
        labor_minutes=Decimal(article.labor_minutes or 0),
        pieces_per_plate=article.pieces_per_plate or 1,
        filament_price_per_kg=prices[0],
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
