import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from markupsafe import Markup
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import (
    BambuddyClient,
    BambuddyError,
    archive_minutes,
    get_bambuddy_client,
)
from app.clock import local_now
from app.db import get_db
from app.filaments import commit_fallbacks, pricing_note
from app.invoices import (
    badge,
    AlreadyFinalized,
    DraftError,
    CompanyDataError,
    InvoiceError,
    add_free_line,
    add_line_from_article,
    cancel_invoice,
    _current_logo,
    copy_as_draft,
    create_draft,
    delete_draft,
    delete_line,
    draft_totals,
    due_date,
    finalize_invoice,
    is_overdue,
    mark_paid,
    mark_unpaid,
    new_draft,
    preview_document,
    set_shipping,
    update_line,
)
from app.pdf import logo_data_uri, render_invoice_html, render_invoice_pdf
from app.models import AppSettings, Article, Customer, Invoice, InvoiceLine, ShippingMethod, User
from app.numbers import (
    UNITS,
    format_decimal,
    format_eur,
    parse_amount,
    parse_int,
    parse_money,
    percent,
    plain,
)
from app.search import clean_query, matches
from app.templating import render, render_results
from app.settings_service import get_settings
from app.validation import company_problems, customer_problems

router = APIRouter()
log = logging.getLogger(__name__)

# Ids are bounded so absurd values give 422 instead of an SQLite overflow.
Id = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
MSG_DB_BUSY = ("Die Datenbank ist gerade beschäftigt – bitte Seite neu laden und prüfen, "
               "ob die Rechnung bereits finalisiert wurde.")  # fmt: skip
MAX_PAYMENT_DAYS = 3650
MSG_AMOUNT = "Bitte einen Betrag (0 oder mehr) angeben."
MSG_PERCENT = "Bitte Prozent (0 oder mehr) angeben."
MSG_CUSTOMER = "Bitte einen Kunden aus der Liste wählen."
NEW_URL = "/rechnungen/neu"
MAX_HITS = 10
SAVED_TRIGGER = {"HX-Trigger": "invoice-saved"}  # the live preview reloads on this event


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


def _update_hint(request: Request, db: Session, client: BambuddyClient | None) -> dict | None:
    """Offer to copy Bambuddy's grams/minutes into a product after importing a changed archive.

    The redirect after the import carries only ids (`abweichung` = product, `archiv` = archive);
    the values are read from Bambuddy again. Anything invalid, unknown or unreachable is ignored.
    """
    article_id = parse_int(request.query_params.get("abweichung"))
    archive_id = parse_int(request.query_params.get("archiv"), maximum=2_147_483_647)
    article = db.get(Article, article_id) if article_id else None
    if client is None or not archive_id or article is None or article.kind != "print":
        return None
    try:
        archive = client.get_archive(archive_id)
    except BambuddyError:
        return None
    minutes = archive_minutes(archive)
    if archive.grams is None or minutes is None:
        return None
    if archive.grams == article.grams and minutes == article.print_minutes:
        return None  # already up to date (e.g. page reloaded after updating)
    return {
        "article": article, "archive_id": archive_id, "grams": plain(archive.grams),
        "minutes": minutes, "old_grams": plain(article.grams) or "–",
        "old_minutes": article.print_minutes,
    }  # fmt: skip


def _customers(db: Session) -> list[Customer]:
    return list(db.scalars(select(Customer).order_by(func.lower(Customer.name))))


def _customer_hint(db: Session, invoice: Invoice) -> list[str]:
    chosen = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
    return customer_problems(chosen) if chosen else []


def _page(
    request: Request, user: User, db: Session, invoice: Invoice, client: BambuddyClient | None, *,
    errors: dict | None = None, header: dict | None = None, add_values: dict | None = None,
    status_code: int = 200,
) -> Response:  # fmt: skip
    """The draft editor. A draft without id (`new_draft`) is the unsaved "Neue Rechnung" page:
    its actions go to `/rechnungen/neu/...` and create the draft first."""
    unsaved = invoice.id is None
    articles = db.scalars(select(Article).order_by(func.lower(Article.name))).all()
    shipping = db.scalars(select(ShippingMethod).order_by(ShippingMethod.id)).all()
    totals = draft_totals(db, invoice, client)
    commit_fallbacks(db)
    return render(
        request, "pages/invoice_edit.html", status_code,
        customer_hint=_customer_hint(db, invoice), unsaved=unsaved,
        base_url=NEW_URL if unsaved else f"/rechnungen/{invoice.id}",
        user=user, invoice=invoice, totals=totals, errors=errors or {},
        header=header if header is not None else _header_values(invoice),
        add_values=add_values or {}, articles=articles, customers=_customers(db),
        shipping_methods=shipping, units=UNITS, line_values=_line_values,
        format_eur=format_eur, format_decimal=format_decimal, oob=False,
        bambuddy_enabled=client is not None, bambuddy_note=pricing_note(db, client),
        update_hint=None if unsaved else _update_hint(request, db, client),
    )  # fmt: skip


def _created(request: Request, invoice: Invoice) -> Response:
    """Answer after the unsaved page created its draft: go to the draft's own page."""
    target = f"/rechnungen/{invoice.id}"
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _now(request: Request) -> datetime:
    """Now as naive wall time of the configured zone (see `app.clock`)."""
    return local_now(request.app.state.config.tz)


def _is_busy(exc: OperationalError) -> bool:
    return "database is locked" in str(exc)


# Filter value -> test on (invoice, overdue)
STATUS_FILTERS = {
    "entwurf": lambda inv, overdue: inv.status == "draft",
    "offen": lambda inv, overdue: inv.status == "open",
    "ueberfaellig": lambda inv, overdue: overdue,
    "bezahlt": lambda inv, overdue: inv.status == "paid",
    "storniert": lambda inv, overdue: inv.status in ("cancelled", "closed"),
}
STATUS_FILTER_LABELS = {"entwurf": "Entwurf", "offen": "offen", "ueberfaellig": "überfällig",
                        "bezahlt": "bezahlt", "storniert": "storniert"}  # fmt: skip


@dataclass
class ListRow:
    invoice: Invoice
    day: date
    customer: str
    amount: Decimal
    badge: tuple[str, str]
    overdue: bool
    customer_search: str = ""  # company and name (the column shows only one of them)

    @property
    def attrs(self) -> Markup:
        """Marker attributes of the table row (drafts have no number yet)."""
        if self.invoice.status == "draft":
            return Markup('data-draft="1"')
        return Markup('data-number="{}"').format(self.invoice.number)


def _list_row(
    db: Session, invoice: Invoice, today: date, customers: dict[int, tuple[str | None, str]],
    client: BambuddyClient | None,
) -> ListRow:  # fmt: skip
    if invoice.status == "draft":
        day = invoice.created_at.date()
        company, name = customers.get(invoice.customer_id, (None, "")) if invoice.customer_id else (None, "")
        amount = draft_totals(db, invoice, client).total
    else:
        day = invoice.invoice_date
        snap = invoice.customer_snapshot or {}
        company, name = snap.get("company"), snap.get("name") or ""
        amount = invoice.total or Decimal("0")
    customer = company or name or ""
    overdue = is_overdue(invoice, today)
    return ListRow(invoice, day, customer, amount, badge(invoice, today), overdue,
                   customer_search=" ".join(x for x in (company, name) if x))  # fmt: skip


@router.get("/rechnungen")
def invoice_list(
    request: Request, status: str = "", jahr: str = "", q: str = "",
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """All invoices, newest first; filters and sums in Python (money is text in SQLite)."""
    today = _now(request).date()
    customers = {cid: (company, name) for cid, company, name
                 in db.execute(select(Customer.id, Customer.company, Customer.name))}  # fmt: skip
    rows = [_list_row(db, inv, today, customers, client) for inv in db.scalars(select(Invoice))]
    commit_fallbacks(db)
    rows.sort(key=lambda r: (r.day, r.invoice.seq or 0, r.invoice.id), reverse=True)
    years = sorted({r.day.year for r in rows}, reverse=True)

    status = status if status in STATUS_FILTERS else ""
    year = parse_int(jahr, maximum=9999)
    year = year if year is not None and 2000 <= year <= 2100 else None
    q = clean_query(q)
    shown = [
        r for r in rows
        if (year is None or r.day.year == year)
        and (not status or STATUS_FILTERS[status](r.invoice, r.overdue))
        and matches(q, r.invoice.number, r.customer_search, r.badge[1], r.day.strftime("%d.%m.%Y"))
    ]  # fmt: skip
    total = sum((r.amount for r in shown if r.invoice.status != "draft"), Decimal("0"))
    return render_results(
        request, "pages/invoices.html", "partials/invoices_results.html", user=user, rows=shown,
        years=years, status=status, q=q, year=year, total=total, status_labels=STATUS_FILTER_LABELS, format_eur=format_eur,
        has_final=any(r.invoice.status != "draft" for r in shown), any_invoices=bool(rows),
    )  # fmt: skip


@router.get("/rechnungen/neu")
def invoice_new_page(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """Editor of a new, not yet saved invoice: no row until a customer or a line is chosen."""
    return _page(request, user, db, new_draft(db, _now(request)), client)


@router.post("/rechnungen/neu")
def invoice_new(user: User = Depends(require_user)) -> Response:
    """Kept for old links/forms: a new invoice is no longer created here (see the GET page)."""
    return RedirectResponse(NEW_URL, status_code=303)


@router.post("/rechnungen/neu/kunde")
def invoice_new_customer(
    request: Request, customer_id: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """First customer choice on the unsaved page: creates the draft with this customer."""
    cid = parse_int(customer_id.strip())
    customer = db.get(Customer, cid) if cid else None
    if customer is None:
        draft = new_draft(db, _now(request))
        errors = {"customer_id": MSG_CUSTOMER}
        header = {**_header_values(draft), "customer_id": customer_id.strip()}
        if request.headers.get("HX-Request"):
            return _header_partial(request, user, db, draft, client, errors, header, 422)
        return _page(request, user, db, draft, client, errors=errors, header=header, status_code=422)
    invoice = create_draft(db, _now(request), commit=False)
    invoice.customer_id = customer.id
    db.commit()
    return _created(request, invoice)


@router.post("/rechnungen/neu/positionen/artikel")
def invoice_new_line_article(
    request: Request, article_id: str = Form(""), quantity: str = Form("1"),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """First line on the unsaved page: creates the draft together with the line."""
    article, qty, errors = _article_line(db, article_id, quantity)
    if errors:
        return _page(request, user, db, new_draft(db, _now(request)), client, errors=errors,
                     status_code=422)  # fmt: skip
    invoice = create_draft(db, _now(request), commit=False)
    add_line_from_article(db, invoice, article, qty)  # commits draft and line together
    return _created(request, invoice)


@router.post("/rechnungen/neu/positionen/frei")
def invoice_new_line_free(
    request: Request,
    description: str = Form(""), unit: str = Form("Stück"), quantity: str = Form("1"),
    unit_price: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    add_values, qty, price, errors = _free_line(description, unit, quantity, unit_price)
    if errors:
        return _page(
            request, user, db, new_draft(db, _now(request)), client, errors={"free": errors},
            add_values=add_values, status_code=422,
        )  # fmt: skip
    invoice = create_draft(db, _now(request), commit=False)
    add_free_line(db, invoice, add_values["description"], unit, qty, price)
    return _created(request, invoice)


def _preview(request: Request, db: Session, invoice: Invoice) -> Response:
    """The PDF template filled with the draft's live values, in a sandboxed `iframe srcdoc`.

    Prices come from the database only (no Bambuddy call; the editor page refreshed the sorts),
    exactly like finalizing computes them. Nothing is written.
    """
    settings = db.get(AppSettings, 1)  # never get_settings: it would create the row
    data_dir = request.app.state.config.data_dir
    logo_path = _current_logo(data_dir, settings, "", warn=False) if settings else None
    doc = preview_document(db, invoice, None, _now(request).date())
    html = render_invoice_html(doc, logo_data_uri(logo_path))
    response = render(request, "partials/invoice_preview.html", html=html)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/rechnungen/neu/vorschau")
def invoice_new_preview(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    return _preview(request, db, new_draft(db, _now(request)))


def _article_hits(request: Request, db: Session, q: str, base_url: str) -> Response:
    q = clean_query(q)
    found = [
        a for a in db.scalars(select(Article).order_by(func.lower(Article.name)))
        if matches(q, a.name)
    ]  # fmt: skip
    return render(
        request, "partials/invoice_article_hits.html", hits=found[:MAX_HITS],
        more=len(found) > MAX_HITS, q=q, add_url=f"{base_url}/positionen/artikel",
        format_eur=format_eur,
    )  # fmt: skip


@router.get("/rechnungen/neu/artikelsuche")
def invoice_new_article_search(
    request: Request, q: str = "", user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    return _article_hits(request, db, q, NEW_URL)


@router.get("/rechnungen/{invoice_id}/artikelsuche")
def invoice_article_search(
    invoice_id: Id, request: Request, q: str = "", user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    return _article_hits(request, db, q, f"/rechnungen/{invoice.id}")


@router.get("/rechnungen/{invoice_id}/vorschau")
def invoice_preview(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    return _preview(request, db, _get_draft(db, invoice_id))


@router.get("/rechnungen/{invoice_id}")
def invoice_edit(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "draft":
        return _view_page(request, user, db, invoice)
    return _page(request, user, db, invoice, client)


def _view_page(
    request: Request, user: User, db: Session, invoice: Invoice, *, error: str | None = None,
    paid_value: str | None = None, status_code: int = 200,
) -> Response:  # fmt: skip
    """Detail page of a finalized invoice or cancellation (frozen values only)."""
    today = _now(request).date()
    cancels = db.get(Invoice, invoice.cancels_invoice_id) if invoice.cancels_invoice_id else None
    cancelled_by = db.scalars(select(Invoice).where(Invoice.cancels_invoice_id == invoice.id)).first()
    return render(
        request, "pages/invoice_view.html", status_code, user=user, invoice=invoice,
        badge=badge(invoice, today), due=due_date(invoice), cancels=cancels,
        cancelled_by=cancelled_by, error=error,
        paid_value=paid_value if paid_value is not None else today.isoformat(),
        can_cancel=invoice.kind == "invoice" and invoice.status in ("open", "paid"),
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


@router.post("/rechnungen/{invoice_id}/bezahlt")
def invoice_mark_paid(
    invoice_id: Id, request: Request, paid_date: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "open":
        raise HTTPException(status_code=409, detail="Nur offene Rechnungen können bezahlt werden")
    try:
        day = _parse_date(paid_date)
    except (ValueError, OverflowError):
        day = None
    if day is None:
        return _view_page(
            request, user, db, invoice, paid_value=paid_date, status_code=422,
            error="Bitte ein gültiges Zahlungsdatum angeben (z. B. 24.12.2026).",
        )  # fmt: skip
    try:
        mark_paid(db, invoice_id, day)
    except InvoiceError as exc:
        invoice = _get_invoice(db, invoice_id)
        code = 422 if invoice.status == "open" else 409
        return _view_page(request, user, db, invoice, error=str(exc), paid_value=paid_date,
                          status_code=code)  # fmt: skip
    except OperationalError as exc:
        if not _is_busy(exc):
            raise
        invoice = _get_invoice(db, invoice_id)
        return _view_page(request, user, db, invoice, status_code=503, paid_value=paid_date,
                          error="Die Datenbank ist gerade beschäftigt – bitte erneut versuchen.")  # fmt: skip
    return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)


@router.post("/rechnungen/{invoice_id}/unbezahlt")
def invoice_mark_unpaid(
    invoice_id: Id, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    _get_invoice(db, invoice_id)
    try:
        mark_unpaid(db, invoice_id)
    except InvoiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)


def _cancel_page(
    request: Request, user: User, invoice: Invoice, error: str | None = None,
    status_code: int = 200,
) -> Response:  # fmt: skip
    return render(
        request, "pages/invoice_cancel.html", status_code, user=user, invoice=invoice,
        error=error, format_eur=format_eur,
    )  # fmt: skip


@router.get("/rechnungen/{invoice_id}/stornieren")
def invoice_cancel_confirm(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    if invoice.kind != "invoice" or invoice.status not in ("open", "paid"):
        return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)
    return _cancel_page(request, user, invoice)


@router.post("/rechnungen/{invoice_id}/stornieren")
def invoice_cancel(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    _get_invoice(db, invoice_id)
    config = request.app.state.config
    now = _now(request)
    render_pdf = getattr(request.app.state, "pdf_renderer", None) or render_invoice_pdf
    try:
        storno = cancel_invoice(
            db, invoice_id, now.date(), client, data_dir=config.data_dir, render=render_pdf,
            now=now,
        )  # fmt: skip
    except InvoiceError as exc:  # already cancelled, a cancellation, a draft, number/file conflict
        invoice = _get_invoice(db, invoice_id)
        return _cancel_page(request, user, invoice, error=str(exc), status_code=409)
    except OperationalError as exc:
        if not _is_busy(exc):
            raise
        log.warning("Storno von Rechnung %s: Datenbank gesperrt", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _cancel_page(
            request, user, invoice, status_code=503,
            error="Die Datenbank ist gerade beschäftigt – bitte Seite neu laden und prüfen, "
                  "ob die Rechnung bereits storniert wurde.",
        )  # fmt: skip
    except Exception:
        log.exception("Storno von Rechnung %s fehlgeschlagen", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _cancel_page(
            request, user, invoice, status_code=500,
            error="Das Stornieren ist fehlgeschlagen (z. B. beim Erzeugen des PDFs). "
                  "Es wurde nichts gespeichert – bitte später erneut versuchen.",
        )  # fmt: skip
    return RedirectResponse(f"/rechnungen/{storno.id}", status_code=303)


@router.post("/rechnungen/{invoice_id}/kopieren")
def invoice_copy(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    _get_invoice(db, invoice_id)
    try:
        draft = copy_as_draft(db, invoice_id, _now(request))
    except InvoiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse(f"/rechnungen/{draft.id}", status_code=303)


def _confirm_page(
    request: Request, user: User, db: Session, invoice: Invoice, client: BambuddyClient | None,
    error: str | None = None, status_code: int = 200, company_error: bool = False,
) -> Response:  # fmt: skip
    customer = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
    totals = draft_totals(db, invoice, client)
    commit_fallbacks(db)
    return render(
        request, "pages/invoice_finalize.html", status_code, user=user, invoice=invoice,
        customer=customer, totals=totals, error=error, company_error=company_error, format_eur=format_eur,
        bambuddy_note=pricing_note(db, client),
    )  # fmt: skip


@router.get("/rechnungen/{invoice_id}/finalisieren")
def invoice_finalize_confirm(
    invoice_id: Id, request: Request, user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    invoice = _get_invoice(db, invoice_id)
    if invoice.status != "draft":
        return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)
    problems = company_problems(get_settings(db))
    if problems:  # tell right away instead of after the click
        return _confirm_page(
            request, user, db, invoice, client, company_error=True,
            error="Firmendaten unvollständig: " + " ".join(problems)
            + " – bitte in den Einstellungen korrigieren.",
        )  # fmt: skip
    return _confirm_page(request, user, db, invoice, client)


@router.post("/rechnungen/{invoice_id}/finalisieren")
def invoice_finalize(
    invoice_id: Id, request: Request, expected_total: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """`expected_total` is the total shown on the confirm page (canonical Decimal text); if the
    price changed meanwhile the confirm page comes back with the new total."""
    invoice = _get_invoice(db, invoice_id)
    expected = None
    if expected_total.strip():
        try:
            expected = Decimal(expected_total.strip())
            if not expected.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            if invoice.status != "draft":
                return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)
            return _confirm_page(request, user, db, invoice, client, status_code=422,
                                 error="Bitte die Summe erneut prüfen und dann finalisieren.")  # fmt: skip
    config = request.app.state.config
    now = _now(request)
    render_pdf = getattr(request.app.state, "pdf_renderer", None) or render_invoice_pdf
    try:
        finalize_invoice(
            db, invoice_id, now.date(), client, data_dir=config.data_dir, render=render_pdf,
            now=now, expected_total=expected,
        )  # fmt: skip
    except AlreadyFinalized:  # double tap / second tab: show the result of the first one
        return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)
    except InvoiceError as exc:
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(
            request, user, db, invoice, client, error=str(exc), status_code=422,
            company_error=isinstance(exc, CompanyDataError),
        )  # fmt: skip
    except OperationalError as exc:
        if not _is_busy(exc):
            raise
        log.warning("Finalisieren von Rechnung %s: Datenbank gesperrt", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(request, user, db, invoice, client, status_code=503, error=MSG_DB_BUSY)
    except Exception:
        log.exception("Finalisieren von Rechnung %s fehlgeschlagen", invoice_id)
        invoice = _get_invoice(db, invoice_id)
        return _confirm_page(
            request, user, db, invoice, client, status_code=500,
            error="Das Finalisieren ist fehlgeschlagen (z. B. beim Erzeugen des PDFs). "
                  "Es wurde nichts gespeichert – bitte später erneut versuchen.",
        )  # fmt: skip
    return RedirectResponse(f"/rechnungen/{invoice_id}", status_code=303)


@router.get("/rechnungen/{invoice_id}/pdf")
def invoice_pdf(
    invoice_id: Id, request: Request, download: str = "", user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:  # fmt: skip
    """The stored PDF, inline (view) or with `?download=1` as attachment."""
    invoice = _get_invoice(db, invoice_id)
    name = invoice.pdf_filename
    if invoice.status == "draft" or not name or Path(name).name != name:
        raise HTTPException(status_code=404, detail="Kein PDF vorhanden")
    path = request.app.state.config.data_dir / "invoices" / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="PDF-Datei fehlt")
    disposition = "attachment" if download else "inline"
    prefix = "Storno" if invoice.kind == "cancellation" else "Rechnung"
    return FileResponse(
        path, media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{prefix}-{invoice.number}.pdf"'},
    )  # fmt: skip


@router.post("/rechnungen/{invoice_id}/kopf")
def invoice_header(
    invoice_id: Id, request: Request,
    customer_id: str = Form(""), delivery_date: str = Form(""), payment_days: str = Form(""),
    shipping_method_id: str = Form(""), shipping_amount: str = Form(""),
    from_search: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    """Auto-save of the draft header. `from_search=1` = the customer came from a live-search hit
    (only then the customer select is sent back, see `_header_partial`)."""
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
    amount = parse_money(header["shipping_amount"], errors, "shipping_amount", MSG_AMOUNT)
    htmx = bool(request.headers.get("HX-Request"))
    if errors:
        if htmx:
            return _header_partial(request, user, db, invoice, client, errors, header, 422)
        return _page(request, user, db, invoice, client, errors=errors, header=header, status_code=422)

    old_customer_id = invoice.customer_id
    invoice.customer_id = customer.id if customer else None
    invoice.delivery_date = delivery
    invoice.payment_days = days
    old_method_id = invoice.shipping_method_id
    set_shipping(db, invoice, method, amount)  # commits
    if htmx:  # auto-save: only what changed on the server goes back (see `_header_partial`)
        response = _header_partial(
            request, user, db, invoice, client, {}, _header_values(invoice), 200,
            shipping_changed=invoice.shipping_method_id != old_method_id,
            customer_changed=invoice.customer_id != old_customer_id and from_search == "1",
        )  # fmt: skip
        response.headers.update(SAVED_TRIGGER)
        return response
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


def _header_partial(
    request: Request, user: User, db: Session, invoice: Invoice, client: BambuddyClient | None,
    errors: dict, header: dict, status_code: int, *, shipping_changed: bool = False,
    customer_changed: bool = False,
) -> Response:  # fmt: skip
    """Answer of the header auto-save: status, field errors and totals out of band; the shipping
    amount field only when the method changed (the only value the server sets itself), the
    customer select, hint and cleared hit list only when `customer_changed` (the caller sets it
    only for a new customer chosen from the live search: a choice made in the select itself
    keeps the select and its keyboard focus). The form is never replaced, so input in other
    fields made during the request survives."""
    totals = draft_totals(db, invoice, client)
    commit_fallbacks(db)
    return render(
        request, "partials/invoice_header_saved.html", status_code, user=user, invoice=invoice,
        totals=totals, errors=errors, header=header, header_saved=not errors, oob=True,
        shipping_changed=shipping_changed, customer_changed=customer_changed,
        customers=_customers(db) if customer_changed else [],
        customer_hint=_customer_hint(db, invoice), unsaved=invoice.id is None,
        format_eur=format_eur,
    )  # fmt: skip


def _article_line(
    db: Session, article_id: str, quantity: str
) -> tuple[Article | None, int | None, dict[str, str]]:
    """(article, quantity, errors) of the "add article" form."""
    errors: dict[str, str] = {}
    aid = parse_int(article_id)
    article = db.get(Article, aid) if aid else None
    if article is None:
        errors["article_id"] = "Bitte einen Artikel aus der Liste wählen."
    qty = parse_int(quantity)
    if qty is None or qty < 1:
        errors["article_quantity"] = "Bitte eine ganze Menge ab 1 angeben."
    return article, qty, errors


def _free_line(
    description: str, unit: str, quantity: str, unit_price: str
) -> tuple[dict, int | None, Decimal | None, dict[str, str]]:
    """(form values, quantity, price, errors) of the "add free line" form."""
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
    price = parse_money(unit_price, errors, "unit_price", MSG_AMOUNT)
    if price is None and "unit_price" not in errors:
        errors["unit_price"] = "Bitte einen Preis angeben."
    return add_values, qty, price, errors


@router.post("/rechnungen/{invoice_id}/positionen/artikel")
def line_add_article(
    invoice_id: Id, request: Request, article_id: str = Form(""), quantity: str = Form("1"),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    article, qty, errors = _article_line(db, article_id, quantity)
    if errors:
        return _page(request, user, db, invoice, client, errors=errors, status_code=422)
    add_line_from_article(db, invoice, article, qty)
    return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)


@router.post("/rechnungen/{invoice_id}/positionen/frei")
def line_add_free(
    invoice_id: Id, request: Request,
    description: str = Form(""), unit: str = Form("Stück"), quantity: str = Form("1"),
    unit_price: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:  # fmt: skip
    invoice = _get_draft(db, invoice_id)
    add_values, qty, price, errors = _free_line(description, unit, quantity, unit_price)
    if errors:
        return _page(
            request, user, db, invoice, client, errors={"free": errors}, add_values=add_values,
            status_code=422,
        )  # fmt: skip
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
    price = parse_money(form["manual_price"], errors, "manual_price", MSG_AMOUNT)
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
    client: BambuddyClient | None = Depends(get_bambuddy_client),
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
    totals = draft_totals(db, invoice, client)
    commit_fallbacks(db)
    row = next(x for x in totals.lines if x.line.id == line.id)
    response = render(
        request, "partials/invoice_line_status.html", status_code,
        user=user, invoice=invoice, row=row, totals=totals, errors=errors, oob=True,
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip
    if not errors:
        response.headers.update(SAVED_TRIGGER)
    return response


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
