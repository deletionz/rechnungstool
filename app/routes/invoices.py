import logging
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.auth import require_user
from app.db import get_db
from app.invoices import (
    AlreadyFinalized,
    DraftError,
    InvoiceError,
    add_free_line,
    add_line_from_article,
    create_draft,
    delete_draft,
    delete_line,
    draft_totals,
    finalize_invoice,
    set_shipping,
    update_line,
)
from app.pdf import render_invoice_pdf
from app.models import Article, Customer, Invoice, InvoiceLine, ShippingMethod, User
from app.numbers import (
    UNITS,
    format_decimal,
    format_eur,
    parse_amount,
    parse_int,
    percent,
    plain,
)
from app.templating import render

router = APIRouter()
log = logging.getLogger(__name__)

# Ids are bounded so absurd values give 422 instead of an SQLite overflow.
Id = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
MSG_DB_BUSY = ("Die Datenbank ist gerade beschäftigt – bitte Seite neu laden und prüfen, "
               "ob die Rechnung bereits finalisiert wurde.")  # fmt: skip
STATUS_LABELS = {"open": "offen", "paid": "bezahlt", "cancelled": "storniert", "closed": "abgeschlossen"}
_CENT = Decimal("0.01")
MAX_PAYMENT_DAYS = 3650
MSG_AMOUNT = "Bitte einen Betrag (0 oder mehr) angeben."
MSG_PERCENT = "Bitte Prozent (0 oder mehr) angeben."


def _get_invoice(db: Session, invoice_id: int) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(status_code=404, detail="Rechnung nicht gefunden")
    return invoice


def _get_draft(db: Session, invoice_id: int) -> Invoice:
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "draft":
        raise HTTPException(status_code=409, detail="Nur Entwürfe können bearbeitet werden")
    return invoice


def _cent(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _parse_date(raw: str) -> date | None:
    """`JJJJ-MM-TT` (date input) or `TT.MM.JJJJ`; empty -> None; raises ValueError."""
    text = (raw or "").strip()
    if not text:
        return None
    if "." in text:
        day, month, year = text.split(".")
        value = date(int(year), int(month), int(day))
    else:
        value = date.fromisoformat(text)
    if not 2000 <= value.year <= 2100:
        raise ValueError("year out of range")
    return value


def _line_values(line: InvoiceLine) -> dict:
    return {
        "description": line.description, "unit": line.unit, "quantity": str(line.quantity),
        "wear": percent(line.wear), "profit": percent(line.profit),
        "discount": percent(line.discount), "consumables": plain(line.consumables),
        "manual_price": plain(line.manual_price),
        "rounding_enabled": line.rounding_enabled,
    }  # fmt: skip


def _header_values(invoice: Invoice) -> dict:
    return {
        "customer_id": "" if invoice.customer_id is None else str(invoice.customer_id),
        "delivery_date": invoice.delivery_date.isoformat() if invoice.delivery_date else "",
        "payment_days": str(invoice.payment_days),
        "shipping_method_id": "" if invoice.shipping_method_id is None else str(invoice.shipping_method_id),
        "shipping_amount": plain(invoice.shipping_amount),
    }  # fmt: skip


def _page(
    request: Request, user: User, db: Session, invoice: Invoice, *, errors: dict | None = None,
    header: dict | None = None, add_values: dict | None = None, status_code: int = 200,
) -> Response:
    articles = db.scalars(select(Article).order_by(func.lower(Article.name))).all()
    customers = db.scalars(select(Customer).order_by(func.lower(Customer.name))).all()
    shipping = db.scalars(select(ShippingMethod).order_by(ShippingMethod.id)).all()
    totals = draft_totals(db, invoice, None)
    return render(
        request, "pages/invoice_edit.html", status_code,
        user=user, invoice=invoice, totals=totals, errors=errors or {},
        header=header if header is not None else _header_values(invoice),
        add_values=add_values or {}, articles=articles, customers=customers,
        shipping_methods=shipping, units=UNITS, line_values=_line_values,
        format_eur=format_eur, format_decimal=format_decimal, oob=False,
    )  # fmt: skip


@router.get("/rechnungen")
def invoice_list(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    rows = db.execute(
        select(Invoice, Customer.name)
        .outerjoin(Customer, Invoice.customer_id == Customer.id)
        .order_by(Invoice.id.desc())
    ).all()
    return render(request, "pages/invoices.html", user=user, rows=rows)


@router.post("/rechnungen/neu")
def invoice_new(user: User = Depends(require_user), db: Session = Depends(get_db)) -> Response:
    invoice = create_draft(db, datetime.now())
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


@router.get("/rechnungen/{invoice_id}")
def invoice_edit(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "draft":  # read-only view (full detail page: Task 12)
        return render(
            request, "pages/invoice_view.html", user=user, invoice=invoice,
            status_label=STATUS_LABELS.get(invoice.status, invoice.status), format_eur=format_eur,
        )  # fmt: skip
    return _page(request, user, db, invoice)


def _confirm_page(
    request: Request, user: User, db: Session, invoice: Invoice, error: str | None = None,
    status_code: int = 200,
) -> Response:  # fmt: skip
    customer = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
    return render(
        request, "pages/invoice_finalize.html", status_code, user=user, invoice=invoice,
        customer=customer, totals=draft_totals(db, invoice, None), error=error,
        format_eur=format_eur,
    )  # fmt: skip


@router.get("/rechnungen/{invoice_id}/finalisieren")
def invoice_finalize_confirm(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "draft":
        return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)
    return _confirm_page(request, user, db, invoice)


@router.post("/rechnungen/{invoice_id}/finalisieren")
def invoice_finalize(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    _get_invoice(db, invoice_id)
    config = request.app.state.config
    try:
        now = datetime.now(ZoneInfo(config.tz))
    except (ZoneInfoNotFoundError, ValueError):
        now = datetime.now().astimezone()
    render_pdf = getattr(request.app.state, "pdf_renderer", None) or render_invoice_pdf
    try:
        finalize_invoice(
            db, invoice_id, now.date(), None, data_dir=config.data_dir, render=render_pdf,
            now=now.replace(tzinfo=None),
        )  # fmt: skip
    except AlreadyFinalized:  # double tap / second tab: show the result of the first one
        return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)
    except InvoiceError as exc:
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(request, user, db, invoice, error=str(exc), status_code=422)
    except OperationalError as exc:
        if "database is locked" not in str(exc):
            raise
        log.warning("Finalisieren von Rechnung %s: Datenbank gesperrt", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(request, user, db, invoice, status_code=503, error=MSG_DB_BUSY)
    except Exception:
        log.exception("Finalisieren von Rechnung %s fehlgeschlagen", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(
            request, user, db, invoice, status_code=500,
            error="Das Finalisieren ist fehlgeschlagen (z. B. beim Erzeugen des PDFs). "
                  "Es wurde nichts gespeichert – bitte später erneut versuchen.",
        )  # fmt: skip
    return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)


@router.get("/rechnungen/{invoice_id}/pdf")
def invoice_pdf(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    name = invoice.pdf_filename
    if invoice.status == "draft" or not name or Path(name).name != name:
        raise HTTPException(status_code=404, detail="Kein PDF vorhanden")
    path = request.app.state.config.data_dir / "invoices" / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="PDF-Datei fehlt")
    return FileResponse(
        path, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="Rechnung-{invoice.number}.pdf"'},
    )  # fmt: skip


@router.post("/rechnungen/{invoice_id}/kopf")
def invoice_header(
    invoice_id: Id, request: Request,
    customer_id: str = Form(""), delivery_date: str = Form(""), payment_days: str = Form(""),
    shipping_method_id: str = Form(""), shipping_amount: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    header = {
        "customer_id": customer_id.strip(), "delivery_date": delivery_date.strip(),
        "payment_days": payment_days.strip(), "shipping_method_id": shipping_method_id.strip(),
        "shipping_amount": shipping_amount.strip(),
    }  # fmt: skip
    errors: dict[str, str] = {}

    customer = None
    if header["customer_id"]:
        cid = parse_int(header["customer_id"])
        customer = db.get(Customer, cid) if cid else None
        if customer is None:
            errors["customer_id"] = "Bitte einen Kunden aus der Liste wählen."
    try:
        delivery = _parse_date(header["delivery_date"])
    except (ValueError, OverflowError):
        delivery = None
        errors["delivery_date"] = "Bitte ein gültiges Datum angeben (z. B. 24.12.2026)."
    days = parse_int(header["payment_days"], maximum=MAX_PAYMENT_DAYS)
    if days is None:
        errors["payment_days"] = "Bitte ganze Tage (0 oder mehr) angeben."
    method = None
    if header["shipping_method_id"]:
        mid = parse_int(header["shipping_method_id"])
        method = db.get(ShippingMethod, mid) if mid else None
        if method is None:
            errors["shipping_method_id"] = "Bitte eine Versandart aus der Liste wählen."
    amount = _cent(parse_amount(header["shipping_amount"], errors, "shipping_amount", MSG_AMOUNT))
    if errors:
        return _page(request, user, db, invoice, errors=errors, header=header, status_code=422)

    invoice.customer_id = customer.id if customer else None
    invoice.delivery_date = delivery
    invoice.payment_days = days
    set_shipping(db, invoice, method, amount)  # commits
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


@router.post("/rechnungen/{invoice_id}/positionen/artikel")
def line_add_article(
    invoice_id: Id, request: Request, article_id: str = Form(""), quantity: str = Form("1"),
    user: User = Depends(require_user), db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    errors: dict[str, str] = {}
    aid = parse_int(article_id)
    article = db.get(Article, aid) if aid else None
    if article is None:
        errors["article_id"] = "Bitte einen Artikel aus der Liste wählen."
    qty = parse_int(quantity)
    if qty is None or qty < 1:
        errors["article_quantity"] = "Bitte eine ganze Menge ab 1 angeben."
    if errors:
        return _page(request, user, db, invoice, errors=errors, status_code=422)
    add_line_from_article(db, invoice, article, qty)
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


@router.post("/rechnungen/{invoice_id}/positionen/frei")
def line_add_free(
    invoice_id: Id, request: Request,
    description: str = Form(""), unit: str = Form("Stück"), quantity: str = Form("1"),
    unit_price: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    errors: dict[str, str] = {}
    add_values = {
        "description": description.strip(), "unit": unit, "quantity": quantity.strip(),
        "unit_price": unit_price.strip(),
    }  # fmt: skip
    if not add_values["description"] or len(add_values["description"]) > 200:
        errors["description"] = "Bitte eine Beschreibung (bis 200 Zeichen) angeben."
    if unit not in UNITS:
        errors["unit"] = "Bitte eine Einheit auswählen."
    qty = parse_int(quantity)
    if qty is None or qty < 1:
        errors["quantity"] = "Bitte eine ganze Menge ab 1 angeben."
    price = _cent(parse_amount(unit_price, errors, "unit_price", MSG_AMOUNT))
    if price is None and "unit_price" not in errors:
        errors["unit_price"] = "Bitte einen Preis angeben."
    if errors:
        return _page(
            request, user, db, invoice, errors={"free": errors}, add_values=add_values, status_code=422
        )
    add_free_line(db, invoice, add_values["description"], unit, qty, price)
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


def _parse_line(line: InvoiceLine, form: dict[str, str]) -> tuple[dict, dict[str, str]]:
    errors: dict[str, str] = {}
    values: dict = {}
    description = form["description"].strip()
    if not description or len(description) > 200:
        errors["description"] = "Bitte eine Beschreibung (bis 200 Zeichen) angeben."
    values["description"] = description
    qty = parse_int(form["quantity"])
    if qty is None or qty < 1:
        errors["quantity"] = "Bitte eine ganze Menge ab 1 angeben."
    values["quantity"] = qty
    if line.kind == "free":
        if form["unit"] not in UNITS:
            errors["unit"] = "Bitte eine Einheit auswählen."
        values["unit"] = form["unit"]
    price = _cent(parse_amount(form["manual_price"], errors, "manual_price", MSG_AMOUNT))
    if line.kind == "free" and price is None and "manual_price" not in errors:
        errors["manual_price"] = "Bitte einen Preis angeben."
    values["manual_price"] = price
    if line.kind == "print":
        for key in ("wear", "profit", "discount"):
            pct = parse_amount(form[key], errors, key, MSG_PERCENT, upper=Decimal("10000"))
            if key == "discount" and pct is not None and pct >= 100:
                errors[key] = "Der Rabatt muss unter 100 % liegen."
            values[key] = None if pct is None else pct / 100
        values["consumables"] = parse_amount(form["consumables"], errors, "consumables", MSG_AMOUNT)
        values["rounding_enabled"] = bool(form["rounding_enabled"])
    return values, errors


@router.post("/rechnungen/{invoice_id}/positionen/{line_id}")
def line_update(
    invoice_id: Id, line_id: Id, request: Request,
    description: str = Form(""), unit: str = Form(""), quantity: str = Form(""),
    wear: str = Form(""), profit: str = Form(""), discount: str = Form(""),
    consumables: str = Form(""), manual_price: str = Form(""), rounding_enabled: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = db.get(Invoice, invoice_id)
    line = db.get(InvoiceLine, line_id)
    problem = None
    if invoice is None or line is None or line.invoice_id != invoice.id:
        problem = (404, "Position nicht gefunden – bitte die Seite neu laden.")
    elif invoice.status != "draft":
        problem = (409, "Diese Rechnung ist kein Entwurf mehr – bitte die Seite neu laden.")
    if problem is not None:  # small partial so htmx shows the message in place
        return HTMLResponse(
            f'<div id="line-{line_id}-status" class="line-status">'
            f'<p class="error" role="alert">{problem[1]}</p></div>',
            status_code=problem[0],
        )
    form = {k: v.strip() for k, v in locals().items() if k in (
        "description", "unit", "quantity", "wear", "profit", "discount", "consumables",
        "manual_price", "rounding_enabled",
    )}  # fmt: skip
    values, errors = _parse_line(line, form)
    status_code = 422 if errors else 200
    if not errors:
        update_line(db, line, **values)
    totals = draft_totals(db, invoice, None)
    row = next(x for x in totals.lines if x.line.id == line.id)
    return render(
        request, "partials/invoice_line_status.html", status_code,
        user=user, invoice=invoice, row=row, totals=totals, errors=errors, oob=True,
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


@router.post("/rechnungen/{invoice_id}/positionen/{line_id}/loeschen")
def line_delete(
    invoice_id: Id, line_id: Id, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    invoice = _get_draft(db, invoice_id)
    line = db.get(InvoiceLine, line_id)
    if line is None or line.invoice_id != invoice.id:
        raise HTTPException(status_code=404, detail="Position nicht gefunden")
    delete_line(db, line)
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


@router.get("/rechnungen/{invoice_id}/loeschen")
def invoice_delete_confirm(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    invoice = _get_draft(db, invoice_id)
    return render(request, "pages/invoice_delete.html", user=user, invoice=invoice)


@router.post("/rechnungen/{invoice_id}/loeschen")
def invoice_delete(
    invoice_id: Id, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    invoice = _get_draft(db, invoice_id)
    try:
        delete_draft(db, invoice)
    except DraftError as exc:  # raced with finalizing
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse("/rechnungen", status_code=303)
