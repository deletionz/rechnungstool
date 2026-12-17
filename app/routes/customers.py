import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.db import get_db
from app.models import Customer, User
from app.templating import render

router = APIRouter()

FIELDS = ("company", "name", "street", "zip_code", "city", "country", "email", "phone")
REQUIRED = (("name", "Name"), ("street", "Straße"), ("zip_code", "PLZ"), ("city", "Ort"))
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _get_customer(db: Session, customer_id: int) -> Customer:
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Kunde nicht gefunden")
    return customer


def _clean(raw: dict[str, str]) -> dict[str, str]:
    return {k: (raw.get(k) or "").strip() for k in FIELDS}


def _validate(values: dict[str, str]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for field, label in REQUIRED:
        if not values[field]:
            errors[field] = f"Bitte {label} angeben."
    if values["email"] and not EMAIL_RE.match(values["email"]):
        errors["email"] = "Bitte eine gültige E-Mail-Adresse angeben."
    return errors


def _form_page(
    request: Request,
    user: User,
    values: dict[str, str],
    errors: dict[str, str],
    customer: Customer | None,
    status_code: int = 200,
) -> Response:
    return render(
        request, "pages/customers_form.html", status_code,
        user=user, values=values, errors=errors, customer=customer,
    )  # fmt: skip


def _apply(customer: Customer, values: dict[str, str]) -> None:
    customer.company = values["company"] or None
    customer.name = values["name"]
    customer.street = values["street"]
    customer.zip_code = values["zip_code"]
    customer.city = values["city"]
    customer.country = values["country"] or "Deutschland"
    customer.email = values["email"] or None
    customer.phone = values["phone"] or None


def _values_of(customer: Customer) -> dict[str, str]:
    return {k: getattr(customer, k) or "" for k in FIELDS}


@router.get("/kunden")
def customer_list(
    request: Request,
    q: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    query = select(Customer).order_by(func.lower(func.coalesce(Customer.company, Customer.name)))
    term = q.strip().lower()
    if term:
        like = f"%{term.replace('%', '').replace('_', '')}%"
        query = query.where(
            or_(
                func.lower(func.coalesce(Customer.company, "")).like(like),
                func.lower(Customer.name).like(like),
                func.lower(Customer.city).like(like),
            )
        )
    customers = db.scalars(query).all()
    return render(request, "pages/customers.html", user=user, customers=customers, q=q.strip())


@router.get("/kunden/neu")
def customer_new(request: Request, user: User = Depends(require_user)) -> Response:
    return _form_page(request, user, {**dict.fromkeys(FIELDS, ""), "country": "Deutschland"}, {}, None)


@router.post("/kunden")
def customer_create(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    company: str = Form(""),
    name: str = Form(""),
    street: str = Form(""),
    zip_code: str = Form(""),
    city: str = Form(""),
    country: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
) -> Response:
    values = _clean(locals())
    errors = _validate(values)
    if errors:
        return _form_page(request, user, values, errors, None, 422)
    customer = Customer()
    _apply(customer, values)
    db.add(customer)
    db.commit()
    return RedirectResponse("/kunden", status_code=303)


@router.get("/kunden/{customer_id}")
def customer_edit_page(
    customer_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    customer = _get_customer(db, customer_id)
    return _form_page(request, user, _values_of(customer), {}, customer)


@router.post("/kunden/{customer_id}")
def customer_update(
    customer_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    company: str = Form(""),
    name: str = Form(""),
    street: str = Form(""),
    zip_code: str = Form(""),
    city: str = Form(""),
    country: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
) -> Response:
    customer = _get_customer(db, customer_id)
    values = _clean(locals())
    errors = _validate(values)
    if errors:
        return _form_page(request, user, values, errors, customer, 422)
    _apply(customer, values)
    db.commit()
    return RedirectResponse("/kunden", status_code=303)


@router.get("/kunden/{customer_id}/loeschen")
def customer_delete_confirm(
    customer_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    customer = _get_customer(db, customer_id)
    return render(request, "pages/customers_delete.html", user=user, customer=customer)


@router.post("/kunden/{customer_id}/loeschen")
def customer_delete(
    customer_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    # Drafts keep existing: invoices.customer_id is ON DELETE SET NULL (foreign_keys=ON).
    db.delete(_get_customer(db, customer_id))
    db.commit()
    return RedirectResponse("/kunden", status_code=303)
