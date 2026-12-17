"""Stock bookings for accessories.

`book` and `book_invoice` never commit: the caller owns the transaction.
"""

import logging
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Accessory, Invoice, InvoiceLine, StockMovement

log = logging.getLogger(__name__)


def book(
    db: Session,
    accessory_id: int,
    quantity: int,
    reason: str,
    invoice_id: int | None = None,
    *,
    now: datetime,
) -> StockMovement:
    """Change the stock by `quantity` (may be negative; stock may go below zero)."""
    accessory = db.get(Accessory, accessory_id)
    if accessory is None:
        raise ValueError(f"Zubehör {accessory_id} nicht gefunden")
    # Atomic increment in SQL: a read-modify-write in Python would lose concurrent bookings.
    db.execute(
        update(Accessory)
        .where(Accessory.id == accessory_id)
        .values(stock=Accessory.stock + quantity)
        .execution_options(synchronize_session=False)
    )
    db.refresh(accessory)
    movement = StockMovement(
        accessory_id=accessory_id, created_at=now, quantity=quantity,
        reason=reason, invoice_id=invoice_id,
    )  # fmt: skip
    db.add(movement)
    db.flush()
    return movement


def book_invoice(
    db: Session, invoice: Invoice, sign: int, now: datetime, reason: str | None = None
) -> None:
    """Book the accessories of all lines. `sign` -1 consumes (finalize), +1 returns (storno).

    Quantities come from each line's `calc_snapshot["accessories"]`, not from the current article.
    `reason` defaults to "Rechnung {number}" / "Storno {number}"; a cancellation passes
    "Storno {cancellation number}".
    """
    if reason is None:
        reason = f"{'Rechnung' if sign < 0 else 'Storno'} {invoice.number}"
    lines = db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id).order_by(InvoiceLine.position)
    ).all()
    for line in lines:
        items = (line.calc_snapshot or {}).get("accessories") or []
        for item in items:
            accessory_id = item["accessory_id"]
            if db.get(Accessory, accessory_id) is None:
                log.warning(
                    "Zubehör %s (%s) existiert nicht mehr, Buchung für Rechnung %s übersprungen",
                    accessory_id, item.get("name", "?"), invoice.number,
                )  # fmt: skip
                continue
            quantity = int(item["qty_per_piece"]) * line.quantity * sign
            if quantity == 0:
                continue
            book(db, accessory_id, quantity, reason, invoice.id, now=now)


def low_stock(db: Session) -> list[Accessory]:
    return list(
        db.scalars(
            select(Accessory).where(Accessory.stock < Accessory.min_stock).order_by(Accessory.name)
        )
    )
