from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.db import get_db
from app.invoices import is_overdue
from app.models import Invoice, User
from app.numbers import format_eur
from app.stock import low_stock
from app.templating import render

router = APIRouter()


def _today(request: Request):
    try:
        return datetime.now(ZoneInfo(request.app.state.config.tz)).date()
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now().astimezone().date()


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
    return render(
        request, "pages/dashboard.html", user=user, open_count=open_count, open_sum=open_sum,
        overdue_count=overdue_count, overdue_sum=overdue_sum, drafts=drafts,
        low_stock=low_stock(db), format_eur=format_eur,
    )
