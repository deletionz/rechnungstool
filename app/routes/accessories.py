import re
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.clock import local_now
from app.db import get_db
from app.models import Accessory, ArticleAccessory, StockMovement, User
from app.numbers import format_eur, parse_decimal
from app.stock import book
from app.search import clean_query, matches
from app.templating import render, render_results

router = APIRouter()

MAX_INT = 1_000_000
INT_RE =re.compile(r"^[+-]?\d+$")


def _get_accessory(db: Session, accessory_id: int) -> Accessory:
    accessory = db.get(Accessory, accessory_id)
    if accessory is None:
        raise HTTPException(status_code=404, detail="Zubehör nicht gefunden")
    return accessory


def _parse_int(raw: str) -> int | None:
    text = (raw or "").strip().replace(" ", "")
    if len(text) > 9 or not INT_RE.match(text):
        return None
    value = int(text)
    return value if abs(value) <= MAX_INT else None


def _in_use(db: Session, accessory_id: int) -> bool:
    return (
        db.scalar(
            select(func.count()).select_from(ArticleAccessory).where(
                ArticleAccessory.accessory_id == accessory_id
            )
        )
        > 0
    )


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f").replace(".", ",")


def _validate(values: dict[str, str], with_stock: bool) -> tuple[dict, dict[str, str]]:
    """Returns (parsed values, errors)."""
    errors: dict[str, str] = {}
    parsed: dict = {"name": values["name"]}
    if not values["name"]:
        errors["name"] = "Bitte Name angeben."
    try:
        cost = parse_decimal(values["unit_cost"], allow_empty=True)
        cost = Decimal("0") if cost is None else cost
        if cost < 0:
            raise ValueError
        parsed["unit_cost"] = cost
    except ValueError:
        errors["unit_cost"] = "Bitte einen gültigen Preis (0 oder größer) angeben."
    min_stock = _parse_int(values["min_stock"] or "0")
    if min_stock is None or min_stock < 0:
        errors["min_stock"] = "Bitte eine ganze Zahl (0 oder größer) angeben."
    parsed["min_stock"] = min_stock
    if with_stock:
        stock = _parse_int(values["stock"] or "0")
        if stock is None:
            errors["stock"] = "Bitte eine ganze Zahl angeben."
        parsed["stock"] = stock
    return parsed, errors


def _form_page(request, user, values, errors, accessory, status_code=200) -> Response:
    return render(
        request, "pages/accessories_form.html", status_code,
        user=user, values=values, errors=errors, accessory=accessory,
    )  # fmt: skip


def _clean(raw: dict) -> dict[str, str]:
    return {k: (raw.get(k) or "").strip() for k in ("name", "unit_cost", "min_stock", "stock")}


@router.get("/zubehoer")
def accessory_list(
    request: Request, q: str = "", user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    q = clean_query(q)
    accessories = [
        a for a in db.scalars(select(Accessory).order_by(func.lower(Accessory.name)))
        if matches(q, a.name)
    ]  # fmt: skip
    return render_results(
        request, "pages/accessories.html", "partials/accessories_results.html", user=user,
        accessories=accessories, q=q, format_eur=format_eur,
    )  # fmt: skip


@router.get("/zubehoer/neu")
def accessory_new(request: Request, user: User = Depends(require_user)) -> Response:
    values = {"name": "", "unit_cost": "", "min_stock": "0", "stock": "0"}
    return _form_page(request, user, values, {}, None)


@router.post("/zubehoer")
def accessory_create(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    unit_cost: str = Form(""),
    min_stock: str = Form(""),
    stock: str = Form(""),
) -> Response:
    values = _clean(locals())
    parsed, errors = _validate(values, with_stock=True)
    if errors:
        return _form_page(request, user, values, errors, None, 422)
    accessory = Accessory(
        name=parsed["name"], unit_cost=parsed["unit_cost"], min_stock=parsed["min_stock"], stock=0
    )
    db.add(accessory)
    db.flush()
    if parsed["stock"]:
        now = local_now(request.app.state.config.tz)
        book(db, accessory.id, parsed["stock"], "Anfangsbestand", now=now)
    db.commit()
    return RedirectResponse("/zubehoer", status_code=303)


def _detail_page(request, user, db, accessory, values=None, errors=None, status_code=200) -> Response:
    movements = db.scalars(
        select(StockMovement)
        .where(StockMovement.accessory_id == accessory.id)
        .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
    ).all()
    return render(
        request, "pages/accessories_detail.html", status_code,
        user=user, accessory=accessory, movements=movements, format_eur=format_eur,
        plain_cost=_plain(accessory.unit_cost),
        values=values or {"quantity": "", "reason": ""}, errors=errors or {},
        in_use=_in_use(db, accessory.id),
    )  # fmt: skip


@router.get("/zubehoer/{accessory_id}")
def accessory_detail(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    return _detail_page(request, user, db, _get_accessory(db, accessory_id))


@router.post("/zubehoer/{accessory_id}")
def accessory_update(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    unit_cost: str = Form(""),
    min_stock: str = Form(""),
) -> Response:
    accessory = _get_accessory(db, accessory_id)
    values = _clean(locals())
    parsed, errors = _validate(values, with_stock=False)
    if errors:
        return _form_page(request, user, values, errors, accessory, 422)
    accessory.name = parsed["name"]
    accessory.unit_cost = parsed["unit_cost"]
    accessory.min_stock = parsed["min_stock"]
    db.commit()
    return RedirectResponse(f"/zubehoer/{accessory_id}", status_code=303)


@router.get("/zubehoer/{accessory_id}/bearbeiten")
def accessory_edit_page(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    accessory = _get_accessory(db, accessory_id)
    values = {
        "name": accessory.name,
        "unit_cost": _plain(accessory.unit_cost),
        "min_stock": str(accessory.min_stock),
    }
    return _form_page(request, user, values, {}, accessory)


@router.post("/zubehoer/{accessory_id}/buchung")
def accessory_booking(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    quantity: str = Form(""),
    reason: str = Form(""),
) -> Response:
    accessory = _get_accessory(db, accessory_id)
    values = {"quantity": quantity.strip(), "reason": reason.strip()}
    errors: dict[str, str] = {}
    amount = _parse_int(quantity)
    if amount is None or amount == 0:
        errors["quantity"] = "Bitte eine ganze Zahl ungleich 0 angeben (z. B. 100 oder -3)."
    if not values["reason"]:
        errors["reason"] = "Bitte einen Grund angeben."
    if errors:
        return _detail_page(request, user, db, accessory, values, errors, 422)
    book(db, accessory_id, amount, values["reason"], now=local_now(request.app.state.config.tz))
    db.commit()
    return RedirectResponse(f"/zubehoer/{accessory_id}", status_code=303)


@router.get("/zubehoer/{accessory_id}/loeschen")
def accessory_delete_confirm(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    accessory = _get_accessory(db, accessory_id)
    return render(
        request, "pages/accessories_delete.html", user=user, accessory=accessory,
        in_use=_in_use(db, accessory_id),
    )  # fmt: skip


@router.post("/zubehoer/{accessory_id}/loeschen")
def accessory_delete(
    accessory_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    accessory = _get_accessory(db, accessory_id)
    if _in_use(db, accessory_id):
        return render(
            request, "pages/accessories_delete.html", 409, user=user, accessory=accessory, in_use=True
        )
    db.delete(accessory)  # movements go with it (ON DELETE CASCADE)
    db.commit()
    return RedirectResponse("/zubehoer", status_code=303)
