from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.db import get_db
from app.models import Customer, User
from app.numbers import parse_int
from app.search import clean_query, matches
from app.templating import render, render_results
from app.validation import customer_errors, customer_problems

router = APIRouter()

FIELDS = ("company", "name", "street", "zip_code", "city", "country", "email", "phone")


def _get_customer(db: Session, customer_id: int) -> Customer:
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Kunde nicht gefunden")
    return customer


def _clean(raw: dict[str, str]) -> dict[str, str]:
    return {k: (raw.get(k) or "").strip() for k in FIELDS}


def _validate(values: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(normalized values, field -> message)."""
    return customer_errors(values)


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
    q = clean_query(q)
    query = select(Customer).order_by(func.lower(func.coalesce(Customer.company, Customer.name)))
    customers = [
        c for c in db.scalars(query)
        if matches(q, c.company, c.name, c.city, c.zip_code, c.email)
    ]  # fmt: skip
    flagged = {c.id for c in customers if customer_problems(c)}
    return render_results(
        request, "pages/customers.html", "partials/customers_results.html", user=user,
        customers=customers, q=q, flagged=flagged,
    )  # fmt: skip


MAX_HITS = 10


@router.get("/kunden/suche")
def customer_search(
    request: Request,
    q: str = "",
    rechnung: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Live search of the invoice editor: hits whose button sets the draft's customer.

    `rechnung` = id of the draft (its header auto-save is posted); empty/invalid = the unsaved
    "Neue Rechnung" page (the choice creates the draft). An empty query shows no hits.
    """
    q = clean_query(q)
    draft_id = parse_int(rechnung, maximum=2_147_483_647)
    query = select(Customer).order_by(func.lower(func.coalesce(Customer.company, Customer.name)))
    found = [c for c in db.scalars(query) if matches(q, c.company, c.name, c.city, c.zip_code)] if q else []
    return render(
        request, "partials/customer_hits.html", hits=found[:MAX_HITS], more=len(found) > MAX_HITS,
        q=q, target=f"/rechnungen/{draft_id}/kopf" if draft_id else "/rechnungen/neu/kunde",
    )  # fmt: skip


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
    values, errors = _validate(values)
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
    values, errors = _validate(values)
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
