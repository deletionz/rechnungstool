"""Invoice drafts, their lines, finalizing, payment, cancellation (Storno) and copying.

Drafts never store prices: `InvoiceLine.unit_price` / `line_total` stay NULL and every display
computes them live from the current settings, article and line overrides. Finalizing freezes
them together with number, snapshots and PDF.
"""

import copy
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import local_now
from app.db import lock_for_write
from app.filaments import NoFilamentPrice, article_calc, refresh_sorts
from app.models import (
    Accessory,
    AppSettings,
    Article,
    ArticleAccessory,
    Customer,
    Invoice,
    InvoiceLine,
    ShippingMethod,
    allow_finalize,
)
from app.numbering import allocate_number
from app.numbers import format_eur
from app.pdf import DocLine, InvoiceDocument, document_from_invoice, render_invoice_pdf, store_pdf
from app.pricing import CalcParams, PriceResult, params_to_dict, profit_eur, result_to_dict
from app.settings_service import default_shipping, get_settings
from app.snapshot import build_company_snapshot, build_customer_snapshot
from app.stock import book_invoice
from app.validation import company_problems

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


class CompanyDataError(InvoiceError):
    """Company data missing or invalid; the user must fix it in the settings."""


class AlreadyFinalized(InvoiceError):
    def __init__(self) -> None:
        super().__init__("Rechnung ist bereits finalisiert")


class PriceChanged(InvoiceError):
    """The total computed at finalizing differs from the one the user confirmed."""

    def __init__(self, confirmed: Decimal, current: Decimal) -> None:
        super().__init__(
            f"Preis hat sich geändert: {format_eur(confirmed)} → {format_eur(current)}. "
            "Bitte erneut prüfen."
        )
        self.confirmed, self.current = confirmed, current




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


def new_draft(db: Session, now: datetime) -> Invoice:
    """A draft with the defaults of a new invoice, NOT added to the session (no row yet).

    Used for the unsaved "Neue Rechnung" page; `create_draft` stores it. Only plain columns are
    set (no relationships), so nothing is cascaded into the session.
    """
    shipping = default_shipping(db)
    return Invoice(
        kind="invoice",
        status="draft",
        payment_days=get_settings(db).payment_days,
        shipping_method_id=shipping.id if shipping else None,
        shipping_name=shipping.name if shipping else "",
        shipping_amount=_cent(shipping.price) if shipping else _ZERO,
        created_at=now,
    )


def create_draft(db: Session, now: datetime, *, commit: bool = True) -> Invoice:
    """New draft: payment term from the settings, shipping = default shipping method.

    With `commit=False` the draft is only flushed (it gets its id), so a first action can be
    committed together with it: no empty draft is left behind if that action fails.
    """
    invoice = new_draft(db, now)
    db.add(invoice)
    if commit:
        db.commit()
    else:
        db.flush()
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
        invoice.shipping_amount = _cent(method.price)  # old data may hold more places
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
    # Unit price in whole cents first (old data may hold more places): the invoice shows the
    # unit price, so the line total must be exactly unit price × quantity.
    unit_price = None if unit_price is None else _cent(unit_price)
    total = None if unit_price is None else unit_price * line.quantity
    return DraftLine(line, unit_price, total, profit, problem, calc)


def draft_totals(db: Session, invoice: Invoice, client: "BambuddyClient | None") -> DraftTotals:
    """Live prices, shipping, total and profit of a draft (unpriced lines count as 0)."""
    lines = db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id).order_by(InvoiceLine.position)
    ).all()
    priced = [_price_line(db, line, client) for line in lines]
    sum_lines = sum((x.line_total or _ZERO for x in priced), _ZERO)
    shipping = _cent(invoice.shipping_amount or _ZERO)  # whole cents, like the lines
    return DraftTotals(
        lines=priced,
        shipping=shipping,
        total=sum_lines + shipping,
        profit=sum((x.profit or _ZERO for x in priced), _ZERO),
    )


# ---- preview ----------------------------------------------------------------------------

NO_CUSTOMER = "Kunde noch nicht gewählt"


def preview_document(
    db: Session, invoice: Invoice, client: "BambuddyClient | None", today: date
) -> InvoiceDocument:
    """The invoice document of a draft as it would look if finalized `today`.

    Built only in memory: live prices (`draft_totals`), the current company data and customer,
    no number (the template says it is given at finalizing). Nothing is flushed or committed:
    autoflush is off while pricing, and fallback prices the pricing refreshed on articles are
    discarded again, so the database and the session stay unchanged. Unpriced lines show 0.
    """
    with db.no_autoflush:
        totals = draft_totals(db, invoice, client)
        settings = db.get(AppSettings, 1) or AppSettings()
        company = build_company_snapshot(settings)
        customer = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
    for obj in list(db.dirty):
        db.expire(obj)  # e.g. refreshed article fallback prices: not this page's business
    if customer is not None:
        customer_data = build_customer_snapshot(customer)
    else:
        customer_data = dict.fromkeys(("company", "street", "zip_code", "city", "country"), "")
        customer_data["name"] = NO_CUSTOMER
    return InvoiceDocument(
        kind="invoice",
        number=None,
        invoice_date=today,
        delivery_date=invoice.delivery_date or today,
        due_date=today + timedelta(days=invoice.payment_days or 0),
        company=company,
        customer=customer_data,
        lines=[
            DocLine(x.line.quantity, x.line.unit, x.line.description, x.unit_price or _ZERO,
                    x.line_total or _ZERO)
            for x in totals.lines
        ],  # fmt: skip
        shipping_name=invoice.shipping_name or "",
        shipping_amount=totals.shipping,
        total=totals.total,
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


def _current_logo(
    data_dir: Path, settings: AppSettings, number: str, *, warn: bool = True
) -> Path | None:
    """The uploaded logo file, or None (no logo or file missing; logged unless `warn=False`,
    e.g. for the live preview, which is no invoice)."""
    name = settings.logo_filename
    if not name:
        return None
    source = data_dir / "uploads" / name
    if Path(name).name != name or not source.is_file():
        if warn:
            log.warning("Logo-Datei fehlt, Rechnung %s wird ohne Logo erstellt", number)
        return None
    return source


def _logo_target(data_dir: Path, number: str, source: Path) -> Path:
    return data_dir / "invoices" / "assets" / f"{number}-logo{source.suffix.lower()}"


def _ensure_no_files_for(data_dir: Path, number: str) -> None:
    """Refuse a number whose PDF or logo copy already exists: the data is behind the files.

    Happens only if the database lost finalized invoices (e.g. an old backup was restored) or
    after a crash between writing and committing. Existing files are never touched; the user
    has to check the data instead of silently reusing a number that may have been sent.
    """
    pdf = data_dir / "invoices" / f"{number}.pdf"
    assets = data_dir / "invoices" / "assets"
    if pdf.exists() or (assets.is_dir() and any(assets.glob(f"{number}-logo.*"))):
        raise InvoiceError(
            f"Datei für Nummer {number} existiert bereits – Datenbestand prüfen (Backup?)"
        )


def _write_new(path: Path, data: bytes, written: list[Path]) -> None:
    """Create `path` exclusively; remember it for cleanup, remove it if writing fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "xb")
    written.append(path)
    with f:
        f.write(data)


def finalize_invoice(
    db: Session,
    invoice_id: int,
    today: date,
    client: "BambuddyClient | None",
    *,
    data_dir: Path,
    render: Renderer = render_invoice_pdf,
    now: datetime | None = None,
    expected_total: Decimal | None = None,
) -> Invoice:
    """Turn a draft into a numbered, immutable invoice with PDF, in one transaction.

    Takes SQLite's write lock first (BEGIN IMMEDIATE), so a second, concurrent attempt waits and
    then sees the finalized status (`AlreadyFinalized`). Freezes dates, number, line prices with
    their calculation, shipping, total, company/customer snapshots and logo; renders and stores
    the PDF; books the accessories; sets status "open". On any error everything is rolled back
    and files written so far are removed. Files are written only after a successful render, and
    never over existing ones: a number already taken in the DB or on disk raises `InvoiceError`
    ("Datenbestand prüfen"). Pending changes of the session are flushed into (and
    committed or rolled back with) this transaction.

    The Bambuddy filament sorts are refreshed before the lock (if due); under the lock prices
    come only from the database (sorts, else the stored fallback prices), never from the
    network: the client is not passed on below the lock. `expected_total` is the
    total the user confirmed: if the price computed under the lock differs, `PriceChanged` is
    raised and nothing is finalized (no number used).
    """
    data_dir = Path(data_dir)
    now = now or local_now()
    if client is not None:
        refresh_sorts(db, client)  # network (if any) before the write lock
    problems = company_problems(get_settings(db))  # also makes sure the settings row exists
    if problems:  # refused before the lock: no number is used
        raise CompanyDataError(
            "Firmendaten unvollständig: " + " ".join(problems)
            + " – bitte in den Einstellungen korrigieren."
        )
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
        totals = draft_totals(db, invoice, None)  # database values only (no client)
        if not totals.lines:
            raise InvoiceError("Bitte mindestens eine Position anlegen.")
        if totals.has_problems:
            details = "; ".join(
                f"Position {x.line.position}: {x.problem}" for x in totals.lines if x.problem
            )
            raise InvoiceError(f"Bitte zuerst alle Positionen mit einem Preis versehen ({details}).")
        if expected_total is not None and totals.total != expected_total:
            raise PriceChanged(expected_total, totals.total)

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
        invoice.shipping_amount = totals.shipping  # frozen as counted in the total
        invoice.total = totals.total
        settings = get_settings(db)
        logo_source = _current_logo(data_dir, settings, number)
        logo_bytes = logo_source.read_bytes() if logo_source else None
        logo_target = _logo_target(data_dir, number, logo_source) if logo_source else None
        invoice.company_snapshot = build_company_snapshot(
            settings, logo_target.relative_to(data_dir).as_posix() if logo_target else None
        )
        invoice.customer_snapshot = build_customer_snapshot(customer)
        try:  # the unique number is checked by the database before any file is looked at
            db.flush()
        except IntegrityError as exc:  # counter behind the invoices (e.g. restored backup)
            raise InvoiceError(
                f"Nummer {number} ist bereits vergeben – Datenbestand prüfen (Backup?)"
            ) from exc
        _ensure_no_files_for(data_dir, number)

        pdf = render(document_from_invoice(invoice), logo_source)
        # Files only after a successful render; both are created exclusively (never overwritten).
        invoice.pdf_filename = store_pdf(data_dir, number, pdf)
        written.append(data_dir / "invoices" / invoice.pdf_filename)
        if logo_target is not None:
            _write_new(logo_target, logo_bytes, written)
        book_invoice(db, invoice, -1, now)
        invoice.status = "open"  # last: later flushes of this transaction would be refused
        with allow_finalize(db):
            db.commit()
    except BaseException:
        db.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return invoice


# ---- payment ----------------------------------------------------------------------------


def due_date(invoice: Invoice) -> date | None:
    if invoice.invoice_date is None:
        return None
    return invoice.invoice_date + timedelta(days=invoice.payment_days or 0)


def is_overdue(invoice: Invoice, today: date) -> bool:
    """Open and the payment term is over (the due date itself is not overdue yet)."""
    due = due_date(invoice)
    return invoice.status == "open" and due is not None and today > due


STATUS_LABELS = {
    "draft": "Entwurf", "open": "offen", "paid": "bezahlt", "cancelled": "storniert",
    "closed": "abgeschlossen",
}  # fmt: skip


def badge(invoice: Invoice, today: date) -> tuple[str, str]:
    """(status key for `pill`, German label) of an invoice."""
    if invoice.status == "open" and is_overdue(invoice, today):
        return "overdue", "überfällig"
    if invoice.kind == "cancellation":
        return "storno", "Storno"
    return invoice.status, STATUS_LABELS.get(invoice.status, invoice.status)


def _locked_invoice(db: Session, invoice_id: int) -> Invoice:
    """Take the write lock and read the invoice fresh under it."""
    db.flush()
    lock_for_write(db)
    db.expire_all()
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise InvoiceError("Rechnung nicht gefunden")
    return invoice


def mark_paid(db: Session, invoice_id: int, paid_date: date) -> Invoice:
    """open -> paid with the payment date (not before the invoice date)."""
    try:
        invoice = _locked_invoice(db, invoice_id)
        if invoice.status == "draft":
            raise InvoiceError("Ein Entwurf kann nicht als bezahlt markiert werden.")
        if invoice.status == "paid":
            raise InvoiceError("Die Rechnung ist bereits als bezahlt markiert.")
        if invoice.status != "open":
            raise InvoiceError("Nur offene Rechnungen können als bezahlt markiert werden.")
        if paid_date < invoice.invoice_date:
            raise InvoiceError("Das Zahlungsdatum darf nicht vor dem Rechnungsdatum liegen.")
        invoice.status, invoice.paid_date = "paid", paid_date
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return invoice


def mark_unpaid(db: Session, invoice_id: int) -> Invoice:
    """paid -> open again (corrects a mistaken payment); clears the payment date."""
    try:
        invoice = _locked_invoice(db, invoice_id)
        if invoice.status != "paid":
            raise InvoiceError("Nur bezahlte Rechnungen können als unbezahlt markiert werden.")
        invoice.status, invoice.paid_date = "open", None
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return invoice


# ---- cancellation (Storno) --------------------------------------------------------------


def _negate(value: Decimal | None) -> Decimal | None:
    return -value if value else value  # keeps 0 as 0 (no "-0,00 €")


def _check_cancellable(db: Session, invoice: Invoice) -> None:
    if invoice.kind != "invoice":
        raise InvoiceError("Eine Stornorechnung kann nicht storniert werden.")
    if invoice.status == "draft":
        raise InvoiceError("Ein Entwurf kann nicht storniert werden – bitte stattdessen löschen.")
    existing = db.scalar(select(Invoice.id).where(Invoice.cancels_invoice_id == invoice.id))
    if invoice.status == "cancelled" or existing is not None:
        raise InvoiceError("Die Rechnung ist bereits storniert.")
    if invoice.status not in ("open", "paid"):
        raise InvoiceError("Diese Rechnung kann nicht storniert werden.")


def _frozen_logo(data_dir: Path, invoice: Invoice) -> Path | None:
    """The logo copy frozen with `invoice` (never the current upload), or None."""
    rel = (invoice.company_snapshot or {}).get("logo_path")
    if not rel:
        return None
    path = data_dir / rel
    if data_dir.resolve() not in path.resolve().parents or not path.is_file():
        log.warning("Logo-Kopie von Rechnung %s fehlt, Storno ohne Logo", invoice.number)
        return None
    return path


def cancel_invoice(
    db: Session,
    invoice_id: int,
    today: date,
    client: "BambuddyClient | None" = None,
    *,
    data_dir: Path,
    render: Renderer = render_invoice_pdf,
    now: datetime | None = None,
) -> Invoice:
    """Cancel an open or paid invoice with a cancellation invoice (Stornorechnung).

    Same transaction rules as `finalize_invoice`: write lock first, everything re-read under
    it, number of `today`'s year, PDF only after a successful render and never over existing
    files, rollback plus file cleanup on any error. The cancellation copies the original's
    frozen lines (quantity kept, prices negated), shipping and total negated, the same
    company/customer snapshots (and frozen logo); its status is "closed". The accessories of
    the original go back to stock, the original becomes "cancelled". `client` is unused (the
    values are frozen); it is accepted for symmetry with finalizing.
    """
    data_dir = Path(data_dir)
    now = now or local_now()
    get_settings(db)  # make sure the settings row exists (would commit on its own otherwise)
    written: list[Path] = []
    try:
        original = _locked_invoice(db, invoice_id)
        _check_cancellable(db, original)
        seq, number = allocate_number(db, today.year)
        # Inserted as draft so its lines can be added; leaves the draft state only at commit.
        storno = Invoice(
            kind="cancellation", status="draft", year=today.year, seq=seq, number=number,
            invoice_date=today, delivery_date=original.delivery_date,
            payment_days=original.payment_days, customer_id=original.customer_id,
            shipping_method_id=original.shipping_method_id, shipping_name=original.shipping_name,
            shipping_amount=_negate(original.shipping_amount), total=_negate(original.total),
            cancels_invoice_id=original.id,
            company_snapshot=copy.deepcopy(original.company_snapshot),
            customer_snapshot=copy.deepcopy(original.customer_snapshot),
            created_at=now,
        )  # fmt: skip
        db.add(storno)
        try:  # the unique number is checked by the database before any file is looked at
            db.flush()
        except IntegrityError as exc:
            raise InvoiceError(
                f"Nummer {number} ist bereits vergeben – Datenbestand prüfen (Backup?)"
            ) from exc
        lines = db.scalars(
            select(InvoiceLine).where(InvoiceLine.invoice_id == original.id).order_by(InvoiceLine.position)
        ).all()
        for line in lines:
            db.add(
                InvoiceLine(
                    invoice_id=storno.id, position=line.position, kind=line.kind,
                    article_id=line.article_id, description=line.description, unit=line.unit,
                    quantity=line.quantity, wear=line.wear, profit=line.profit,
                    discount=line.discount, consumables=line.consumables,
                    manual_price=line.manual_price, rounding_enabled=line.rounding_enabled,
                    unit_price=_negate(line.unit_price), line_total=_negate(line.line_total),
                    calc_snapshot=copy.deepcopy(line.calc_snapshot),
                )  # fmt: skip
            )
        db.flush()
        _ensure_no_files_for(data_dir, number)

        pdf = render(document_from_invoice(storno, cancels=original), _frozen_logo(data_dir, original))
        storno.pdf_filename = store_pdf(data_dir, number, pdf)
        written.append(data_dir / "invoices" / storno.pdf_filename)
        book_invoice(db, original, +1, now, reason=f"Storno {number}")
        storno.status = "closed"  # last: later flushes of this transaction would be refused
        original.status = "cancelled"
        with allow_finalize(db):
            db.commit()
    except BaseException:
        db.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return storno


# ---- copy -------------------------------------------------------------------------------


def copy_as_draft(db: Session, invoice_id: int, now: datetime) -> Invoice:
    """New draft with the lines (article link, overrides, hand prices) of an invoice.

    Customer, shipping method and articles are linked only if they still exist; the shipping
    name and amount are copied as they were. Prices are computed live again (it is a draft).
    """
    try:
        source = db.get(Invoice, invoice_id)
        if source is None:
            raise InvoiceError("Rechnung nicht gefunden")
        if source.kind != "invoice":
            raise InvoiceError("Stornorechnungen können nicht kopiert werden.")
        customer = db.get(Customer, source.customer_id) if source.customer_id else None
        method = db.get(ShippingMethod, source.shipping_method_id) if source.shipping_method_id else None
        draft = Invoice(
            kind="invoice", status="draft", payment_days=source.payment_days,
            customer_id=customer.id if customer else None,
            shipping_method_id=method.id if method else None,
            shipping_name=source.shipping_name, shipping_amount=source.shipping_amount,
            created_at=now,
        )  # fmt: skip
        db.add(draft)
        db.flush()
        lines = db.scalars(
            select(InvoiceLine).where(InvoiceLine.invoice_id == source.id).order_by(InvoiceLine.position)
        ).all()
        for line in lines:
            article = db.get(Article, line.article_id) if line.article_id else None
            db.add(
                InvoiceLine(
                    invoice_id=draft.id, position=line.position, kind=line.kind,
                    article_id=article.id if article else None, description=line.description,
                    unit=line.unit, quantity=line.quantity, wear=line.wear, profit=line.profit,
                    discount=line.discount, consumables=line.consumables,
                    manual_price=line.manual_price, rounding_enabled=line.rounding_enabled,
                )  # fmt: skip
            )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return draft

