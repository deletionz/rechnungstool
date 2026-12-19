from datetime import date, datetime, timedelta
from decimal import Decimal

from app.db import SessionLocal
from app.invoices import mark_paid
from app.models import Accessory
from tests.test_finalize import Recorder, _draft, _finalize

D = Decimal


def _stat(html: str, key: str) -> str:
    marker = f'data-stat="{key}"'
    start = html.index(marker)
    return html[start: html.index("</", html.index(">", start))]


def test_dashboard_requires_login(client):
    client.get("/login")
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (303,)


def test_dashboard_empty(auth_client):
    r = auth_client.get("/")
    assert r.status_code == 200
    assert "Neue Rechnung" in r.text and "Neuer Artikel" in r.text
    assert 'href="/rechnungen/neu"' in r.text  # a link since v2: GET shows the unsaved editor
    assert 'href="/artikel/neu"' in r.text


def test_dashboard_shows_low_stock_and_overdue(auth_client):
    auth_client.app.state.pdf_renderer = Recorder()
    data_dir = auth_client.app.state.config.data_dir
    today = date.today()
    long_ago = today - timedelta(days=400)
    with SessionLocal() as db:
        overdue = _finalize(db, _draft(db), data_dir, today=long_ago)  # 14 days term, long over
        fresh = _finalize(db, _draft(db), data_dir, today=today)
        paid = _finalize(db, _draft(db), data_dir, today=today)
        mark_paid(db, paid.id, today)
        _draft(db)  # one draft
        overdue_total, fresh_total = overdue.total, fresh.total
        low = Accessory(name="Schraube M3", stock=2, min_stock=10)
        ok = Accessory(name="Magnet 5mm", stock=20, min_stock=10)
        db.add_all([low, ok])
        db.commit()
        low_id = low.id

    html = auth_client.get("/").text
    assert "Schraube M3" in html and f'href="/zubehoer/{low_id}"' in html
    assert "Magnet 5mm" not in html
    from app.numbers import format_eur

    assert format_eur(overdue_total + fresh_total) in _stat(html, "open-sum")
    assert _stat(html, "open-count").endswith(">2")
    assert _stat(html, "overdue-count").endswith(">1")
    assert format_eur(overdue_total) in _stat(html, "overdue-sum")
    assert _stat(html, "draft-count").endswith(">1")


def test_dashboard_uses_configured_today(auth_client):
    """An invoice due today is not overdue."""
    auth_client.app.state.pdf_renderer = Recorder()
    data_dir = auth_client.app.state.config.data_dir
    with SessionLocal() as db:
        inv = _draft(db)
        inv.payment_days = 0
        db.commit()
        _finalize(db, inv, data_dir, today=datetime.now().date() + timedelta(days=1))
    html = auth_client.get("/").text
    assert _stat(html, "overdue-count").endswith(">0")
