"""Housekeeping run at startup."""

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.models import Invoice, InvoiceLine


def remove_empty_drafts(db: Session) -> int:
    """Delete drafts without customer and without lines (leftovers of v1's "Neue Rechnung").

    Goes through the ORM, so the immutability guard applies; only drafts are ever selected.
    Commits and returns the number of deleted drafts.
    """
    empty = db.scalars(
        select(Invoice).where(
            Invoice.status == "draft",
            Invoice.customer_id.is_(None),
            ~exists().where(InvoiceLine.invoice_id == Invoice.id),
        )
    ).all()
    for inv in empty:
        db.delete(inv)
    db.commit()
    return len(empty)
