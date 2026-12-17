import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.db import SessionLocal
from app.invoices import cancel_invoice, is_overdue, mark_paid
from app.models import Invoice
from tests.test_finalize import NOW, Recorder, _draft, _finalize

D = Decimal


def test_overdue_flag():
    inv = Invoice(kind="invoice", status="open", invoice_date=date(2026, 12, 1), payment_days=14)
    assert not is_overdue(inv, date(2026, 12, 15))  # due date itself is not overdue
    assert is_overdue(inv, date(2026, 12, 16))
    inv.status = "paid"
    assert not is_overdue(inv, date(2027, 6, 1))
    for status in ("cancelled", "closed", "draft"):
        inv.status = status
        assert not is_overdue(inv, date(2027, 6, 1))
    assert not is_overdue(Invoice(kind="invoice", status="draft", payment_days=14), date(2027, 1, 1))


def _numbers(html: str) -> set[str]:
    return set(re.findall(r'data-number="([^"]+)"', html))


@pytest.fixture
def invoices(auth_client):
    """One invoice per status; real today so `ueberfaellig` is stable regardless of the date."""
    auth_client.app.state.pdf_renderer = Recorder()
    today = date.today()
    ago = today - timedelta(days=60)
    data_dir = auth_client.app.state.config.data_dir
    with SessionLocal() as db:
        ids = {}
        ids["draft"] = _draft(db, now=datetime(today.year, 1, 1, 9, 0)).id
        ids["old_draft"] = _draft(db, now=datetime(today.year - 1, 6, 1, 9, 0)).id
        prev = _finalize(db, _draft(db), data_dir, today=date(today.year - 1, 3, 1))
        ids["prev"] = prev.id
        if ago.year == today.year:
            overdue = _finalize(db, _draft(db), data_dir, today=ago)
        else:  # early January: keep it in this year by using a short payment term
            inv = _draft(db)
            inv.payment_days = 0
            db.commit()
            overdue = _finalize(db, inv, data_dir, today=date(today.year, 1, 1))
        ids["overdue"] = overdue.id
        ids["open"] = _finalize(db, _draft(db), data_dir, today=today).id
        paid = _finalize(db, _draft(db), data_dir, today=today)
        mark_paid(db, paid.id, today)
        ids["paid"] = paid.id
        cancelled = _finalize(db, _draft(db), data_dir, today=today)
        ids["cancelled"] = cancelled.id
        storno = cancel_invoice(db, cancelled.id, today, None, data_dir=data_dir,
                                render=Recorder(), now=NOW)  # fmt: skip
        ids["storno"] = storno.id
        numbers = {k: db.get(Invoice, v).number for k, v in ids.items()}
    return auth_client, today, ids, numbers


def test_list_filters_by_status_and_year(invoices):
    client, today, ids, n = invoices
    year = today.year
    page = client.get("/rechnungen")
    assert page.status_code == 200
    finalized = {n[k] for k in ("prev", "overdue", "open", "paid", "cancelled", "storno")}
    assert _numbers(page.text) == finalized
    assert page.text.count('data-number="') + page.text.count("data-draft=") == 8

    def numbers(query):
        r = client.get(f"/rechnungen?{query}")
        assert r.status_code == 200
        return _numbers(r.text), r.text

    assert numbers(f"jahr={year}")[0] == finalized - {n["prev"]}
    assert numbers(f"jahr={year - 1}")[0] == {n["prev"]}
    assert numbers(f"status=offen&jahr={year}")[0] == {n["overdue"], n["open"]}
    assert numbers("status=ueberfaellig")[0] == {n["overdue"], n["prev"]}
    assert numbers("status=bezahlt")[0] == {n["paid"]}
    assert numbers("status=storniert")[0] == {n["cancelled"], n["storno"]}
    drafts, text = numbers(f"status=entwurf&jahr={year}")
    assert drafts == set() and text.count("data-draft=") == 1
    assert numbers("status=entwurf")[1].count("data-draft=") == 2


def test_list_newest_first_and_badges(invoices):
    client, today, ids, n = invoices
    text = client.get(f"/rechnungen?jahr={today.year}").text
    order = re.findall(r'data-number="([^"]+)"', text)
    assert order == sorted(order, reverse=True)
    assert "überfällig" in text and "badge overdue" in text
    assert "bezahlt" in text and "storniert" in text


@pytest.mark.parametrize("query", ["status=kaputt", "jahr=abc", "jahr=99999999999999", "jahr=1900",
                                   "status=&jahr=", "status=offen&status=bezahlt"])  # fmt: skip
def test_list_ignores_bad_filters(invoices, query):
    client, today, ids, n = invoices
    r = client.get(f"/rechnungen?{query}")
    assert r.status_code == 200


def test_list_sum_uses_decimal(invoices):
    client, today, ids, n = invoices
    with SessionLocal() as db:
        expected = sum((db.get(Invoice, ids[k]).total for k in ("open", "overdue")), D("0"))
    from app.numbers import format_eur

    text = client.get(f"/rechnungen?status=offen&jahr={today.year}").text
    assert format_eur(expected) in text


def test_list_requires_login(client):
    r = client.get("/rechnungen", follow_redirects=False)
    assert r.status_code == 303
