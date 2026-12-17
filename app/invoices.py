"""Invoice drafts and their lines (finalizing, payment and cancellation come in later tasks).

Drafts never store prices: `InvoiceLine.unit_price` / `line_total` stay NULL and every display
computes them live from the current settings, article and line overrides.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.filaments import NoFilamentPrice, article_price
from app.models import Article, Invoice, InvoiceLine, ShippingMethod
from app.pricing import PriceResult, profit_eur
from app.settings_service import default_shipping, get_settings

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


class DraftLine(NamedTuple):
    line: InvoiceLine
    unit_price: Decimal | None  # None = cannot be priced (see `problem`)
    line_total: Decimal | None
    profit: Decimal | None  # None = unknown (fixed/free lines, unpriced lines)
    problem: str | None = None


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
    require_draft(invoice)
    db.execute(delete(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id))
    db.delete(invoice)
    db.commit()


def compute_line(db: Session, line: InvoiceLine, client: "BambuddyClient | None") -> PriceResult | None:
    """Live price of a print line, or None (fixed/free lines, article gone, no filament price).

    Same path as the article calculation: settings <- article overrides <- line overrides.
    """
    if line.kind != "print" or line.article_id is None:
        return None
    article = db.get(Article, line.article_id)
    if article is None or article.kind != "print":
        return None
    try:
        return article_price(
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
    if line.kind == "print":
        result = compute_line(db, line, client)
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
    return DraftLine(line, unit_price, total, profit, problem)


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
