from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.clock import local_today
from app.db import get_db
from app.filament_sorts import low_sorts
from app.invoices import is_overdue
from app.models import Invoice, User
from app.numbers import format_eur
from app.routes.invoices import badge
from app.settings_service import get_settings
from app.stock import low_stock
from app.templating import render

router = APIRouter()


def _today(request: Request):
    return local_today(request.app.state.config.tz)


@router.get("/")
def dashboard(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    today = _today(request)
    zero = Decimal("0")
    open_count = overdue_count = drafts = 0
    open_sum = overdue_sum = zero
    # Money is text in SQLite: sum in Python, never in SQL.
    for inv in db.scalars(select(Invoice).where(Invoice.status.in_(("draft", "open")))):
        if inv.status == "draft":
            drafts += 1
        elif inv.kind == "invoice":
            open_count += 1
            open_sum += inv.total or zero
            if is_overdue(inv, today):
                overdue_count += 1
                overdue_sum += inv.total or zero
    latest = [_latest_row(inv, today) for inv in db.scalars(
        select(Invoice).where(Invoice.status != "draft")
        .order_by(Invoice.invoice_date.desc(), Invoice.seq.desc(), Invoice.id.desc()).limit(5)
    )]  # fmt: skip
    return render(
        request, "pages/dashboard.html", user=user, open_count=open_count, open_sum=open_sum,
        overdue_count=overdue_count, overdue_sum=overdue_sum, drafts=drafts,
        low_stock=low_stock(db), low_sorts=low_sorts(db, get_settings(db).filament_low_grams),
        latest=latest, format_eur=format_eur,
    )


def _latest_row(inv: Invoice, today) -> dict:
    """One finished document for the "Letzte Rechnungen" table (drafts have their own tile)."""
    snap = inv.customer_snapshot or {}
    css, label = badge(inv, today)
    return {
        "id": inv.id, "number": inv.number, "date": inv.invoice_date.strftime("%d.%m.%Y"),
        "customer": snap.get("company") or snap.get("name") or "",
        "amount": format_eur(inv.total or Decimal("0")), "status": css, "label": label,
    }
