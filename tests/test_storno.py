import threading
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.invoices import (
    InvoiceError,
    add_line_from_article,
    cancel_invoice,
    copy_as_draft,
    create_draft,
    draft_totals,
    mark_paid,
    mark_unpaid,
)
from app.models import (
    Accessory,
    Article,
    ArticleAccessory,
    Customer,
    ImmutableInvoiceError,
    Invoice,
    NumberCounter,
    ShippingMethod,
    StockMovement,
    allow_finalize,
)
from tests.test_finalize import (
    FAKE_PDF,
    NOW,
    TODAY,
    Recorder,
    _customer,
    _draft,
    _finalize,
    _lines,
    _print_article,
    _set_logo,
    failing_render,
)

D = Decimal


def _cancel(db, inv, data_dir, today=TODAY, render=None):
    return cancel_invoice(db, inv.id, today, None, data_dir=data_dir,
                          render=render or Recorder(), now=NOW)  # fmt: skip


@pytest.fixture
def final(db, tmp_path):
    return _finalize(db, _draft(db), tmp_path)


# ---- paid -------------------------------------------------------------------------------


def test_mark_paid_sets_date(db, final):
    mark_paid(db, final.id, date(2026, 12, 24))
    with SessionLocal() as other:
        again = other.get(Invoice, final.id)
        assert (again.status, again.paid_date) == ("paid", date(2026, 12, 24))
    mark_unpaid(db, final.id)
    with SessionLocal() as other:
        again = other.get(Invoice, final.id)
        assert (again.status, again.paid_date) == ("open", None)


def test_cannot_pay_draft(db):
    inv = _draft(db)
    with pytest.raises(InvoiceError):
        mark_paid(db, inv.id, TODAY)
    with SessionLocal() as other:
        assert other.get(Invoice, inv.id).status == "draft"


def test_paid_date_not_before_invoice_date(db, final):
    with pytest.raises(InvoiceError, match="Rechnungsdatum"):
        mark_paid(db, final.id, date(2026, 12, 16))
    assert db.get(Invoice, final.id).status == "open"


def test_cannot_pay_twice_or_unpay_open(db, final):
    mark_paid(db, final.id, TODAY)
    with pytest.raises(InvoiceError):
        mark_paid(db, final.id, TODAY)
    mark_unpaid(db, final.id)
    with pytest.raises(InvoiceError):
        mark_unpaid(db, final.id)


def test_cannot_pay_cancelled(db, final, tmp_path):
    _cancel(db, final, tmp_path)
    with pytest.raises(InvoiceError):
        mark_paid(db, final.id, TODAY)


# ---- cancel -----------------------------------------------------------------------------


def test_cancel_creates_negative_cancellation_with_next_number(db, tmp_path):
    jan5 = date(2027, 1, 5)
    for _ in range(2):
        _finalize(db, _draft(db), tmp_path, today=jan5)
    original = _finalize(db, _draft(db), tmp_path, today=jan5)
    assert original.number == "2027-003"
    orig_lines = [(x.quantity, x.unit_price, x.line_total) for x in _lines(db, original.id)]
    render = Recorder()

    storno = _cancel(db, original, tmp_path, today=date(2027, 1, 10), render=render)

    assert storno.number == "2027-004" and (storno.year, storno.seq) == (2027, 4)
    assert (storno.kind, storno.status, storno.cancels_invoice_id) == ("cancellation", "closed", original.id)
    assert storno.invoice_date == date(2027, 1, 10)
    assert storno.total == -original.total
    assert storno.shipping_amount == -original.shipping_amount
    assert storno.shipping_name == original.shipping_name
    assert storno.customer_snapshot == original.customer_snapshot
    assert storno.company_snapshot == original.company_snapshot
    lines = _lines(db, storno.id)
    assert [(x.quantity, x.unit_price, x.line_total) for x in lines] == [
        (q, -p, -t) for q, p, t in orig_lines
    ]
    assert [x.calc_snapshot for x in lines] == [x.calc_snapshot for x in _lines(db, original.id)]
    assert storno.total == sum(x.line_total for x in lines) + storno.shipping_amount
    assert storno.pdf_filename == "2027-004.pdf"
    assert (tmp_path / "invoices" / "2027-004.pdf").read_bytes() == FAKE_PDF
    doc, logo = render.calls[0]
    assert (doc.kind, doc.number, doc.cancels_number, doc.total) == (
        "cancellation", "2027-004", "2027-003", storno.total,
    )  # fmt: skip
    assert [x.line_total for x in doc.lines] == [x.line_total for x in lines]
    assert logo is None
    with SessionLocal() as other:
        assert other.get(Invoice, original.id).status == "cancelled"
        assert other.get(Invoice, storno.id).status == "closed"
        assert other.get(NumberCounter, 2027).last_seq == 4


def test_cancel_paid_invoice(db, final, tmp_path):
    mark_paid(db, final.id, TODAY)
    storno = _cancel(db, final, tmp_path)
    assert storno.number == "2026-002"
    with SessionLocal() as other:
        assert other.get(Invoice, final.id).status == "cancelled"


def test_cancel_restocks_accessories(db, tmp_path):
    acc = Accessory(name="Magnet", unit_cost=D("0.10"), stock=20)
    db.add(acc)
    db.commit()
    inv = create_draft(db, NOW)
    inv.customer_id = _customer(db).id
    art = _print_article(db)
    db.add(ArticleAccessory(article_id=art.id, accessory_id=acc.id, qty_per_piece=4))
    db.commit()
    add_line_from_article(db, inv, art, 3)
    _finalize(db, inv, tmp_path)
    db.refresh(acc)
    assert acc.stock == 8
    # changing the article afterwards must not matter: the snapshot is booked back
    db.query(ArticleAccessory).one().qty_per_piece = 99
    db.commit()

    storno = _cancel(db, inv, tmp_path)

    db.refresh(acc)
    assert acc.stock == 20
    last = db.scalars(select(StockMovement).order_by(StockMovement.id.desc())).first()
    assert (last.quantity, last.reason) == (12, f"Storno {storno.number}")


def test_cancel_prior_year_invoice_gets_new_year_number(db, tmp_path):
    original = _finalize(db, _draft(db), tmp_path)
    assert original.number == "2026-001"
    storno = _cancel(db, original, tmp_path, today=date(2027, 1, 10))
    assert storno.number == "2027-001"
    assert storno.year == 2027 and storno.invoice_date == date(2027, 1, 10)


def test_cannot_cancel_twice(db, final, tmp_path):
    _cancel(db, final, tmp_path)
    with pytest.raises(InvoiceError, match="bereits storniert"):
        _cancel(db, final, tmp_path)
    with SessionLocal() as other:
        assert other.get(NumberCounter, 2026).last_seq == 2
        assert other.scalars(select(Invoice).where(Invoice.kind == "cancellation")).all().__len__() == 1


def test_cannot_cancel_cancellation(db, final, tmp_path):
    storno = _cancel(db, final, tmp_path)
    with pytest.raises(InvoiceError, match="Stornorechnung"):
        _cancel(db, storno, tmp_path)
    with SessionLocal() as other:
        assert other.get(NumberCounter, 2026).last_seq == 2


def test_cannot_cancel_draft_or_unknown(db, tmp_path):
    inv = _draft(db)
    with pytest.raises(InvoiceError, match="Entwurf"):
        _cancel(db, inv, tmp_path)
    with pytest.raises(InvoiceError):
        cancel_invoice(db, 999, TODAY, None, data_dir=tmp_path, render=Recorder())
    assert db.get(NumberCounter, 2026) is None


def test_cancel_rolls_back_on_pdf_error(db, final, tmp_path):
    with pytest.raises(RuntimeError):
        _cancel(db, final, tmp_path, render=failing_render)
    with SessionLocal() as other:
        assert other.get(Invoice, final.id).status == "open"
        assert other.get(NumberCounter, 2026).last_seq == 1
        assert other.scalars(select(Invoice).where(Invoice.kind == "cancellation")).first() is None
    assert [p.name for p in (tmp_path / "invoices").glob("*.pdf")] == ["2026-001.pdf"]
    assert _cancel(db, final, tmp_path).number == "2026-002"  # no gap


def test_cancel_rolls_back_after_pdf_was_written(db, final, tmp_path, monkeypatch):
    import app.invoices as invoices

    def boom(*args, **kwargs):
        raise RuntimeError("Lager kaputt")

    monkeypatch.setattr(invoices, "book_invoice", boom)
    with pytest.raises(RuntimeError):
        _cancel(db, final, tmp_path)
    assert not (tmp_path / "invoices" / "2026-002.pdf").exists()
    with SessionLocal() as other:
        assert other.get(Invoice, final.id).status == "open"


def test_cancel_refuses_existing_file(db, final, tmp_path):
    (tmp_path / "invoices" / "2026-002.pdf").write_bytes(b"sent long ago")
    with pytest.raises(InvoiceError, match="Datenbestand"):
        _cancel(db, final, tmp_path)
    assert (tmp_path / "invoices" / "2026-002.pdf").read_bytes() == b"sent long ago"
    with SessionLocal() as other:
        assert other.get(Invoice, final.id).status == "open"


def test_cancel_reuses_frozen_logo(db, tmp_path):
    _set_logo(db, tmp_path)
    original = _finalize(db, _draft(db), tmp_path)
    (tmp_path / "uploads" / "logo.png").write_bytes(b"\x89PNG-new")
    render = Recorder()
    storno = _cancel(db, original, tmp_path, render=render)
    rel = original.company_snapshot["logo_path"]
    assert storno.company_snapshot["logo_path"] == rel
    assert render.calls[0][1] == tmp_path / rel
    assert not list((tmp_path / "invoices" / "assets").glob(f"{storno.number}-*"))


def test_guard_transitions(db, final):
    inv = db.get(Invoice, final.id)
    inv.status = "cancelled"  # only through cancel_invoice
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    inv = db.get(Invoice, final.id)
    inv.status = "closed"
    with allow_finalize(db), pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()


def test_guard_cancellation_status_fixed(db, final, tmp_path):
    storno = _cancel(db, final, tmp_path)
    for status in ("open", "paid", "cancelled"):
        db.get(Invoice, storno.id).status = status
        with allow_finalize(db), pytest.raises(ImmutableInvoiceError):
            db.flush()
        db.rollback()
    db.get(Invoice, final.id).status = "open"
    with allow_finalize(db), pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()


def test_concurrent_cancel_only_one_cancellation(file_db, tmp_path):
    with SessionLocal() as db:
        iid = _finalize(db, _draft(db), tmp_path).id
    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker():
        with SessionLocal() as session:
            session.get(Invoice, iid)  # both see the open invoice before racing
            barrier.wait()
            try:
                inv = cancel_invoice(session, iid, TODAY, None, data_dir=tmp_path,
                                     render=Recorder(delay=0.3), now=NOW)  # fmt: skip
                results.append(inv.number)
            except Exception as exc:  # noqa: BLE001 - collected for the assertion
                results.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    numbers = [r for r in results if isinstance(r, str)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert numbers == ["2026-002"], results
    assert len(errors) == 1 and isinstance(errors[0], InvoiceError), results
    with SessionLocal() as db:
        assert db.get(NumberCounter, 2026).last_seq == 2
        assert len(db.scalars(select(Invoice).where(Invoice.kind == "cancellation")).all()) == 1
    assert sorted(p.name for p in (tmp_path / "invoices").glob("*.pdf")) == ["2026-001.pdf", "2026-002.pdf"]


# ---- copy -------------------------------------------------------------------------------


def test_copy_as_draft(db, tmp_path):
    ship = ShippingMethod(name="Paket", price=D("4.90"))
    db.add(ship)
    db.commit()
    inv = _draft(db)
    inv.shipping_method_id = ship.id
    inv.payment_days = 30
    db.commit()
    line = _lines(db, inv.id)[0]
    line.profit, line.manual_price, line.rounding_enabled = D("2.00"), None, False
    db.commit()
    original = _finalize(db, inv, tmp_path)
    orig_lines = _lines(db, original.id)

    copy = copy_as_draft(db, original.id, datetime(2027, 1, 2, 8, 0))

    assert copy.id != original.id
    assert (copy.kind, copy.status, copy.number, copy.total) == ("invoice", "draft", None, None)
    assert copy.customer_id == original.customer_id
    assert (copy.shipping_method_id, copy.shipping_name, copy.shipping_amount) == (ship.id, "Paket", D("4.90"))
    assert copy.payment_days == 30 and copy.created_at == datetime(2027, 1, 2, 8, 0)
    assert copy.invoice_date is None and copy.cancels_invoice_id is None
    lines = _lines(db, copy.id)
    fields = ("position", "kind", "article_id", "description", "unit", "quantity", "wear", "profit",
              "discount", "consumables", "manual_price", "rounding_enabled")  # fmt: skip
    assert [tuple(getattr(x, f) for f in fields) for x in lines] == [
        tuple(getattr(x, f) for f in fields) for x in orig_lines
    ]
    assert all(x.unit_price is None and x.line_total is None and x.calc_snapshot is None for x in lines)
    assert lines[0].profit == D("2.00") and lines[0].rounding_enabled is False
    assert lines[1].manual_price == D("10.00")
    assert not draft_totals(db, copy, None).has_problems
    # the copy is an ordinary, editable draft
    copy.payment_days = 7
    db.commit()


def test_copy_as_draft_without_deleted_references(db, tmp_path):
    ship = ShippingMethod(name="Brief", price=D("1.80"))
    db.add(ship)
    db.commit()
    inv = _draft(db)
    inv.shipping_method_id = ship.id
    inv.shipping_name, inv.shipping_amount = "Brief", D("1.80")
    db.commit()
    original = _finalize(db, inv, tmp_path)
    art_id = _lines(db, original.id)[0].article_id
    db.delete(db.get(Article, art_id))
    db.delete(db.get(Customer, original.customer_id))
    db.delete(db.get(ShippingMethod, ship.id))
    db.commit()
    db.expire_all()

    copy = copy_as_draft(db, original.id, NOW)

    assert copy.customer_id is None
    assert (copy.shipping_method_id, copy.shipping_name, copy.shipping_amount) == (None, "Brief", D("1.80"))
    lines = _lines(db, copy.id)
    assert lines[0].article_id is None and lines[0].description == "Muster-Vase"
    assert draft_totals(db, copy, None).has_problems  # hand price needed


def test_cannot_copy_cancellation(db, final, tmp_path):
    storno = _cancel(db, final, tmp_path)
    with pytest.raises(InvoiceError):
        copy_as_draft(db, storno.id, NOW)
    copy = copy_as_draft(db, final.id, NOW)  # the cancelled original can be copied
    assert copy.status == "draft"


# ---- routes -----------------------------------------------------------------------------


@pytest.fixture
def web(auth_client):
    auth_client.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        iid = _draft(db).id
    r = auth_client.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    return auth_client, iid


def test_route_detail_page_actions(web):
    client, iid = web
    page = client.get(f"/rechnungen/{iid}")
    assert page.status_code == 200
    text = page.text
    assert f'href="/rechnungen/{iid}/pdf"' in text
    assert f'href="/rechnungen/{iid}/pdf?download=1"' in text
    assert f'action="/rechnungen/{iid}/bezahlt"' in text and 'type="date"' in text
    assert f'href="/rechnungen/{iid}/stornieren"' in text
    assert f'action="/rechnungen/{iid}/kopieren"' in text
    assert "Muster-Vase" in text and "Erika Mustermann" in text and "offen" in text
    dl = client.get(f"/rechnungen/{iid}/pdf?download=1")
    assert dl.status_code == 200 and dl.headers["content-disposition"].startswith("attachment;")


def test_route_mark_paid_and_unpaid(web):
    client, iid = web
    with SessionLocal() as db:
        inv_date = db.get(Invoice, iid).invoice_date
    r = client.post(f"/rechnungen/{iid}/bezahlt", data={"paid_date": inv_date.isoformat()},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        assert (db.get(Invoice, iid).status, db.get(Invoice, iid).paid_date) == ("paid", inv_date)
    page = client.get(f"/rechnungen/{iid}")
    assert "bezahlt" in page.text and f'action="/rechnungen/{iid}/unbezahlt"' in page.text
    r = client.post(f"/rechnungen/{iid}/unbezahlt", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "open"


@pytest.mark.parametrize("value", ["", "kaputt", "31.02.2026", "2000-01-01"])
def test_route_mark_paid_bad_date(web, value):
    client, iid = web
    r = client.post(f"/rechnungen/{iid}/bezahlt", data={"paid_date": value})
    assert r.status_code == 422 and 'class="error"' in r.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "open"


def test_route_mark_paid_draft_conflict(auth_client):
    with SessionLocal() as db:
        iid = _draft(db).id
    r = auth_client.post(f"/rechnungen/{iid}/bezahlt", data={"paid_date": "2026-12-17"})
    assert r.status_code == 409


def test_route_cancel_flow(web, config):
    client, iid = web
    confirm = client.get(f"/rechnungen/{iid}/stornieren")
    assert confirm.status_code == 200 and f'action="/rechnungen/{iid}/stornieren"' in confirm.text
    r = client.post(f"/rechnungen/{iid}/stornieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        storno = db.scalars(select(Invoice).where(Invoice.cancels_invoice_id == iid)).one()
        number, sid = storno.number, storno.id
        orig_number = db.get(Invoice, iid).number
    assert r.headers["location"] == f"/rechnungen/{sid}"
    assert (config.data_dir / "invoices" / f"{number}.pdf").read_bytes() == FAKE_PDF
    view = client.get(f"/rechnungen/{sid}")
    assert "Stornorechnung" in view.text and f'href="/rechnungen/{iid}"' in view.text
    assert orig_number in view.text and "/stornieren" not in view.text
    assert "/bezahlt" not in view.text and "/kopieren" not in view.text
    orig = client.get(f"/rechnungen/{iid}")
    assert f'href="/rechnungen/{sid}"' in orig.text and "storniert" in orig.text
    assert f"/rechnungen/{iid}/stornieren" not in orig.text and "/bezahlt" not in orig.text
    again = client.post(f"/rechnungen/{iid}/stornieren", follow_redirects=False)
    assert again.status_code == 409
    assert client.post(f"/rechnungen/{sid}/stornieren").status_code == 409


def test_route_cancel_draft_conflict(auth_client):
    with SessionLocal() as db:
        iid = _draft(db).id
    assert auth_client.post(f"/rechnungen/{iid}/stornieren").status_code == 409
    assert auth_client.get(f"/rechnungen/{iid}/stornieren", follow_redirects=False).status_code == 303


def test_route_cancel_render_error(web):
    client, iid = web
    client.app.state.pdf_renderer = failing_render
    r = client.post(f"/rechnungen/{iid}/stornieren")
    assert r.status_code == 500 and "nichts gespeichert" in r.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "open"


def test_route_cancel_database_busy(web, monkeypatch):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    import app.routes.invoices as routes

    def locked(*args, **kwargs):
        raise OperationalError("BEGIN IMMEDIATE", None, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(routes, "cancel_invoice", locked)
    client, iid = web
    r = client.post(f"/rechnungen/{iid}/stornieren")
    assert r.status_code == 503 and "beschäftigt" in r.text


def test_route_copy_as_draft(web):
    client, iid = web
    r = client.post(f"/rechnungen/{iid}/kopieren", follow_redirects=False)
    assert r.status_code == 303
    new_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert new_id != iid
    with SessionLocal() as db:
        assert db.get(Invoice, new_id).status == "draft"
    page = client.get(f"/rechnungen/{new_id}")
    assert "/kopf" in page.text  # the draft editor


def test_routes_require_csrf(web):
    client, iid = web
    token = client.headers.pop("X-CSRF-Token")
    for path in ("bezahlt", "stornieren", "kopieren"):
        r = client.post(f"/rechnungen/{iid}/{path}", data={"paid_date": "2026-12-17"},
                        follow_redirects=False)  # fmt: skip
        assert r.status_code in (400, 403)
    client.headers["X-CSRF-Token"] = token
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "open"
        assert db.scalars(select(Invoice)).all().__len__() == 1
