"""Invoice drafts, their lines and finalizing (payment and cancellation come in later tasks).

Drafts never store prices: `InvoiceLine.unit_price` / `line_total` stay NULL and every display
computes them live from the current settings, article and line overrides. Finalizing freezes
them together with number, snapshots and PDF.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import lock_for_write
from app.filaments import NoFilamentPrice, article_calc
from app.models import (
    Accessory,
    AppSettings,
    Article,
    ArticleAccessory,
    Customer,
    Invoice,
    InvoiceLine,
    ShippingMethod,
)
from app.numbering import allocate_number
from app.pdf import InvoiceDocument, document_from_invoice, render_invoice_pdf, store_pdf
from app.pricing import CalcParams, PriceResult, params_to_dict, profit_eur, result_to_dict
from app.settings_service import default_shipping, get_settings
from app.snapshot import build_company_snapshot, build_customer_snapshot
from app.stock import book_invoice

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.bambuddy import BambuddyClient

_CENT = Decimal("0.01")
_ZERO = Decimal("0")
LINE_FIELDS = frozenset(
    {
        "description", "unit", "quantity", "wear", "profit", "discount", "consumables",
        "manual_price", "rounding_enabled",
    }
)  # fmt: skip
DELETED_ARTICLE_HINT = "Artikel gelöscht – bitte Preis von Hand setzen"
NOT_PRINT_HINT = "Artikel ist kein Druckprodukt mehr – bitte Preis von Hand setzen"


class DraftError(ValueError):
    """The invoice is not a draft or a value is not allowed."""


class InvoiceError(ValueError):
    """Finalizing is not possible; the message is shown to the user."""


class AlreadyFinalized(InvoiceError):
    def __init__(self) -> None:
        super().__init__("Rechnung ist bereits finalisiert")


class DraftLine(NamedTuple):
    line: InvoiceLine
    unit_price: Decimal | None  # None = cannot be priced (see `problem`)
    line_total: Decimal | None
    profit: Decimal | None  # None = unknown (fixed/free lines, unpriced lines)
    problem: str | None = None
    calc: "tuple[CalcParams, PriceResult] | None" = None  # print lines priced by the formula


@dataclass
class DraftTotals:
    lines: list[DraftLine] = field(default_factory=list)
    shipping: Decimal = _ZERO
    total: Decimal = _ZERO
    profit: Decimal = _ZERO

    @property
    def has_problems(self) -> bool:
        return any(x.problem for x in self.lines)


def _cent(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def create_draft(db: Session, now: datetime) -> Invoice:
    """New draft: payment term from the settings, shipping = default shipping method."""
    shipping = default_shipping(db)
    invoice = Invoice(
        kind="invoice",
        status="draft",
        payment_days=get_settings(db).payment_days,
        shipping_method_id=shipping.id if shipping else None,
        shipping_name=shipping.name if shipping else "",
        shipping_amount=shipping.price if shipping else _ZERO,
        created_at=now,
    )
    db.add(invoice)
    db.commit()
    return invoice


def require_draft(invoice: Invoice) -> None:
    if invoice.status != "draft":
        raise DraftError("Nur Entwürfe können bearbeitet werden")


def set_shipping(
    db: Session, invoice: Invoice, method: ShippingMethod | None, amount: Decimal | None
) -> None:
    """Select a shipping method (name and amount are copied) and optionally override the amount."""
    require_draft(invoice)
    old_amount = invoice.shipping_amount
    if method is None:
        invoice.shipping_method_id = None
        invoice.shipping_name = ""
        invoice.shipping_amount = _ZERO
    elif method.id != invoice.shipping_method_id:
        invoice.shipping_method_id = method.id
        invoice.shipping_name = method.name
        invoice.shipping_amount = method.price
        # The form always prefills the old amount: only a different value is a deliberate override.
        if amount is not None and amount != old_amount:
            invoice.shipping_amount = amount
        db.commit()
        return
    if amount is not None:
        invoice.shipping_amount = amount
    db.commit()

def _next_position(db: Session, invoice: Invoice) -> int:
    last = db.scalars(
        select(InvoiceLine.position)
        .where(InvoiceLine.invoice_id == invoice.id)
        .order_by(InvoiceLine.position.desc())
    ).first()
    return (last or 0) + 1


def add_line_from_article(db: Session, invoice: Invoice, article: Article, quantity: int) -> InvoiceLine:
    require_draft(invoice)
    line = InvoiceLine(
        invoice_id=invoice.id,
        position=_next_position(db, invoice),
        kind=article.kind,
        article_id=article.id,
        description=article.name,
        unit=article.unit,
        quantity=quantity,
        rounding_enabled=article.rounding_enabled if article.kind == "print" else True,
    )
    db.add(line)
    db.commit()
    return line


def add_free_line(
    db: Session, invoice: Invoice, description: str, unit: str, quantity: int, unit_price: Decimal
) -> InvoiceLine:
    """Free line; its price is kept in `manual_price` (drafts never store `unit_price`)."""
    require_draft(invoice)
    line = InvoiceLine(
        invoice_id=invoice.id,
        position=_next_position(db, invoice),
        kind="free",
        description=description,
        unit=unit,
        quantity=quantity,
        manual_price=unit_price,
    )
    db.add(line)
    db.commit()
    return line


def update_line(db: Session, line: InvoiceLine, **fields: object) -> None:
    unknown = set(fields) - LINE_FIELDS
    if unknown:
        raise ValueError(f"Unbekannte Felder: {', '.join(sorted(unknown))}")
    require_draft(db.get(Invoice, line.invoice_id))
    for key, value in fields.items():
        setattr(line, key, value)
    db.commit()


def delete_line(db: Session, line: InvoiceLine) -> None:
    """Delete a line and renumber the remaining ones 1..n."""
    invoice_id = line.invoice_id
    require_draft(db.get(Invoice, invoice_id))
    db.delete(line)
    db.flush()
    rest = db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id).order_by(InvoiceLine.position)
    ).all()
    for index, other in enumerate(rest, start=1):
        other.position = index
    db.commit()


def delete_draft(db: Session, invoice: Invoice) -> None:
    """Delete a draft with its lines (ORM deletes, so the finalize guard checks them)."""
    require_draft(invoice)
    for line in db.scalars(select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id)):
        db.delete(line)
    db.flush()  # lines first (no ORM relationship orders the deletes)
    db.delete(invoice)
    db.commit()


def compute_line(db: Session, line: InvoiceLine, client: "BambuddyClient | None") -> PriceResult | None:
    """Live price of a print line, or None (fixed/free lines, article gone, no filament price).

    Same path as the article calculation: settings <- article overrides <- line overrides.
    """
    calc = compute_line_calc(db, line, client)
    return None if calc is None else calc[1]


def compute_line_calc(
    db: Session, line: InvoiceLine, client: "BambuddyClient | None"
) -> tuple[CalcParams, PriceResult] | None:
    """`compute_line` plus the effective calculation parameters."""
    if line.kind != "print" or line.article_id is None:
        return None
    article = db.get(Article, line.article_id)
    if article is None or article.kind != "print":
        return None
    try:
        return article_calc(
            db, article, client, line.quantity,
            overrides={
                "wear": line.wear, "profit": line.profit, "discount": line.discount,
                "consumables": line.consumables, "manual_price": line.manual_price,
                "rounding_enabled": line.rounding_enabled,
            },
        )  # fmt: skip
    except NoFilamentPrice:
        return None


def article_is_not_print(db: Session, line: InvoiceLine) -> bool:
    article = db.get(Article, line.article_id) if line.article_id else None
    return article is not None and article.kind != "print"


def _price_line(db: Session, line: InvoiceLine, client: "BambuddyClient | None") -> DraftLine:
    unit_price: Decimal | None = None
    profit: Decimal | None = None
    problem: str | None = None
    calc = None
    if line.kind == "print":
        calc = compute_line_calc(db, line, client)
        result = None if calc is None else calc[1]
        if result is not None:
            unit_price = result.unit_price
            profit = profit_eur(result, line.quantity)
        elif line.manual_price is not None:
            unit_price = line.manual_price  # hand price set after the article is gone
        elif line.article_id is None:
            problem = DELETED_ARTICLE_HINT
        elif article_is_not_print(db, line):
            problem = NOT_PRINT_HINT
        else:
            problem = "Kein Filamentpreis hinterlegt – bitte Preis von Hand setzen"
    elif line.kind == "fixed":
        article = db.get(Article, line.article_id) if line.article_id else None
        if line.manual_price is not None:
            unit_price = line.manual_price
        elif article is not None and article.fixed_price is not None:
            unit_price = article.fixed_price
        else:
            problem = DELETED_ARTICLE_HINT
    else:
        unit_price = line.manual_price
        if unit_price is None:
            problem = "Bitte einen Preis angeben"
    total = None if unit_price is None else _cent(unit_price * line.quantity)
    return DraftLine(line, unit_price, total, profit, problem, calc)


def draft_totals(db: Session, invoice: Invoice, client: "BambuddyClient | None") -> DraftTotals:
    """Live prices, shipping, total and profit of a draft (unpriced lines count as 0)."""
    lines = db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id).order_by(InvoiceLine.position)
    ).all()
    priced = [_price_line(db, line, client) for line in lines]
    sum_lines = sum((x.line_total or _ZERO for x in priced), _ZERO)
    shipping = invoice.shipping_amount or _ZERO
    return DraftTotals(
        lines=priced,
        shipping=shipping,
        total=sum_lines + shipping,
        profit=sum((x.profit or _ZERO for x in priced), _ZERO),
    )


# ---- finalizing -------------------------------------------------------------------------

Renderer = Callable[[InvoiceDocument, Path | None], bytes]


def _bom_snapshot(db: Session, line: InvoiceLine) -> list[dict]:
    """Accessories of a print line's article as frozen at finalizing (booked from this list)."""
    if line.kind != "print" or line.article_id is None:
        return []
    article = db.get(Article, line.article_id)
    if article is None or article.kind != "print":
        return []
    rows = db.execute(
        select(ArticleAccessory.accessory_id, ArticleAccessory.qty_per_piece, Accessory.name,
               Accessory.unit_cost)
        .join(Accessory, Accessory.id == ArticleAccessory.accessory_id)
        .where(ArticleAccessory.article_id == article.id)
        .order_by(ArticleAccessory.id)
    ).all()  # fmt: skip
    return [
        {"accessory_id": acc_id, "name": name, "qty_per_piece": qty, "unit_cost": str(cost)}
        for acc_id, qty, name, cost in rows
    ]


def _set_aside_orphan(path: Path) -> None:
    """Rename a leftover file of a number that was never committed (e.g. crash before commit).

    Only called under the write lock for a freshly allocated number, so no finalized invoice
    can refer to the file; it is kept (renamed) instead of deleted, just in case.
    """
    if path.exists():
        orphan = path.with_name(f"{path.name}.orphan-{datetime.now():%Y%m%d%H%M%S%f}")
        path.rename(orphan)
        log.warning("Verwaiste Datei %s nach %s verschoben", path.name, orphan.name)


def _copy_logo(data_dir: Path, settings: AppSettings, number: str, written: list[Path]) -> Path | None:
    """Copy the current logo to `invoices/assets/{number}-logo.<ext>`; None without logo."""
    name = settings.logo_filename
    if not name:
        return None
    source = data_dir / "uploads" / name
    if Path(name).name != name or not source.is_file():
        log.warning("Logo-Datei fehlt, Rechnung %s wird ohne Logo erstellt", number)
        return None
    target = data_dir / "invoices" / "assets" / f"{number}-logo{source.suffix.lower()}"
    target.parent.mkdir(parents=True, exist_ok=True)
    _set_aside_orphan(target)
    data = source.read_bytes()
    with open(target, "xb") as f:
        written.append(target)
        f.write(data)
    return target


def finalize_invoice(
    db: Session,
    invoice_id: int,
    today: date,
    client: "BambuddyClient | None",
    *,
    data_dir: Path,
    render: Renderer = render_invoice_pdf,
    now: datetime | None = None,
) -> Invoice:
    """Turn a draft into a numbered, immutable invoice with PDF, in one transaction.

    Takes SQLite's write lock first (BEGIN IMMEDIATE), so a second, concurrent attempt waits and
    then sees the finalized status (`AlreadyFinalized`). Freezes dates, number, line prices with
    their calculation, shipping, total, company/customer snapshots and logo; renders and stores
    the PDF; books the accessories; sets status "open". On any error everything is rolled back
    and files written so far are removed. Pending changes of the session are flushed into (and
    committed or rolled back with) this transaction.
    """
    data_dir = Path(data_dir)
    now = now or datetime.now()
    get_settings(db)  # make sure the settings row exists (would commit on its own otherwise)
    written: list[Path] = []
    try:
        db.flush()
        lock_for_write(db)
        db.expire_all()  # everything below is read fresh under the lock
        invoice = db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceError("Rechnung nicht gefunden")
        if invoice.status != "draft":
            raise AlreadyFinalized
        customer = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
        if customer is None:
            raise InvoiceError("Bitte zuerst einen Kunden auswählen.")
        totals = draft_totals(db, invoice, client)
        if not totals.lines:
            raise InvoiceError("Bitte mindestens eine Position anlegen.")
        if totals.has_problems:
            details = "; ".join(
                f"Position {x.line.position}: {x.problem}" for x in totals.lines if x.problem
            )
            raise InvoiceError(f"Bitte zuerst alle Positionen mit einem Preis versehen ({details}).")

        invoice.invoice_date = today
        if invoice.delivery_date is None:
            invoice.delivery_date = today
        seq, number = allocate_number(db, today.year)
        invoice.year, invoice.seq, invoice.number = today.year, seq, number
        for row in totals.lines:
            line = row.line
            line.unit_price = row.unit_price
            line.line_total = row.line_total
            snapshot: dict = {}
            if row.calc is not None:
                params, result = row.calc
                snapshot = {"params": params_to_dict(params), "result": result_to_dict(result)}
            snapshot["accessories"] = _bom_snapshot(db, line)
            line.calc_snapshot = snapshot
        invoice.total = totals.total
        settings = get_settings(db)
        logo = _copy_logo(data_dir, settings, number, written)
        invoice.company_snapshot = build_company_snapshot(
            settings, logo.relative_to(data_dir).as_posix() if logo else None
        )
        invoice.customer_snapshot = build_customer_snapshot(customer)
        db.flush()  # constraint errors surface before the PDF is written

        pdf = render(document_from_invoice(invoice), logo)
        _set_aside_orphan(data_dir / "invoices" / f"{number}.pdf")
        invoice.pdf_filename = store_pdf(data_dir, number, pdf)
        written.append(data_dir / "invoices" / invoice.pdf_filename)
        book_invoice(db, invoice, -1, now)
        invoice.status = "open"  # last: later flushes of this transaction would be refused
        db.commit()
    except BaseException:
        db.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return invoice
