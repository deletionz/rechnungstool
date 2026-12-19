import threading
import time
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.invoices import (
    InvoiceError,
    add_free_line,
    add_line_from_article,
    create_draft,
    draft_totals,
    finalize_invoice,
    update_line,
)
from app.models import (
    Accessory,
    AppSettings,
    Article,
    ArticleAccessory,
    Customer,
    ImmutableInvoiceError,
    Invoice,
    allow_finalize,
    FilamentSort,
    InvoiceLine,
    NumberCounter,
    StockMovement,
)

D = Decimal
NOW = datetime(2026, 12, 17, 10, 0)
TODAY = date(2026, 12, 17)
FAKE_PDF = b"%PDF-fake"


class Recorder:
    """Fake PDF renderer: records its calls and returns fixed bytes."""

    def __init__(self, data: bytes = FAKE_PDF, delay: float = 0.0):
        self.calls = []
        self.data = data
        self.delay = delay

    def __call__(self, doc, logo_path):
        self.calls.append((doc, logo_path))
        if self.delay:
            time.sleep(self.delay)
        return self.data


def failing_render(doc, logo_path):
    raise RuntimeError("Renderer kaputt")


def _customer(db, name="Erika Mustermann") -> Customer:
    c = Customer(name=name, company="Muster GmbH", street="Musterweg 1", zip_code="12345",
                 city="Musterstadt")  # fmt: skip
    db.add(c)
    db.commit()
    return c


def _local_sort(db) -> FilamentSort:
    """The local sort "PLA Weiß" at 20 €/kg (as migrated from a v1 local filament)."""
    fil = db.query(FilamentSort).filter_by(source="local").first()
    if fil is None:
        fil = FilamentSort(key=sort_key("", "PLA Weiß", "", ""), source="local",
                           material="PLA Weiß", price_per_kg=D("20"))  # fmt: skip
        db.add(fil)
        db.flush()
    return fil


def _print_article(db, **over) -> Article:
    fil = _local_sort(db)
    fields = dict(
        kind="print", name="Muster-Vase", unit="Stück", grams=D("100"), print_minutes=120,
        labor_minutes=15, pieces_per_plate=4, filament_source="sort", filament_ref=fil.key,
        filament_name=fil.material, filament_price_per_kg=fil.price_per_kg, rounding_enabled=True,
    )  # fmt: skip
    fields.update(over)
    art = Article(**fields)
    db.add(art)
    db.commit()
    return art


def _draft(db, *, customer=True, qty=2, shipping=D("4.90"), now=NOW) -> Invoice:
    inv = create_draft(db, now)
    if customer:
        inv.customer_id = _customer(db).id
    inv.shipping_name, inv.shipping_amount = "Paket", shipping
    db.commit()
    if qty:
        add_line_from_article(db, inv, _print_article(db), qty)
        add_free_line(db, inv, "Einrichtung", "pauschal", 1, D("10.00"))
    return inv


def _finalize(db, inv, data_dir, today=TODAY, render=None, client=None):
    return finalize_invoice(db, inv.id, today, client, data_dir=data_dir,
                            render=render or Recorder(), now=NOW)  # fmt: skip


def _lines(db, invoice_id):
    return db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id).order_by(InvoiceLine.position)
    ).all()


# ---- core -------------------------------------------------------------------------------


def test_finalize_freezes_everything(db, tmp_path):
    inv = _draft(db)
    expected = draft_totals(db, inv, None)
    render = Recorder()
    result = _finalize(db, inv, tmp_path, render=render)

    assert result.id == inv.id
    assert (result.status, result.number, result.year, result.seq) == ("open", "2026-001", 2026, 1)
    assert result.invoice_date == TODAY and result.delivery_date == TODAY
    lines = _lines(db, inv.id)
    assert [x.unit_price for x in lines] == [x.unit_price for x in expected.lines]
    assert [x.line_total for x in lines] == [x.line_total for x in expected.lines]
    assert lines[0].line_total == lines[0].unit_price * 2
    assert result.total == sum(x.line_total for x in lines) + D("4.90") == expected.total
    snap = lines[0].calc_snapshot
    assert set(snap) >= {"params", "result", "accessories"}
    assert snap["result"]["unit_price"] == str(lines[0].unit_price)
    assert snap["params"]["profit"] == "1.00"
    assert lines[1].calc_snapshot == {"accessories": []}
    assert result.customer_snapshot["name"] == "Erika Mustermann"
    assert result.company_snapshot["logo_path"] is None
    assert result.pdf_filename == "2026-001.pdf"
    assert (tmp_path / "invoices" / "2026-001.pdf").read_bytes() == FAKE_PDF
    doc, logo = render.calls[0]
    assert (doc.number, doc.total, logo) == ("2026-001", result.total, None)
    assert [x.line_total for x in doc.lines] == [x.line_total for x in lines]
    with SessionLocal() as other:  # committed
        assert other.get(Invoice, inv.id).status == "open"
        assert other.get(NumberCounter, 2026).last_seq == 1


def test_delivery_date_kept_when_set(db, tmp_path):
    inv = _draft(db)
    inv.delivery_date = date(2026, 12, 1)
    db.commit()
    result = _finalize(db, inv, tmp_path)
    assert (result.invoice_date, result.delivery_date) == (TODAY, date(2026, 12, 1))


def test_numbers_are_consecutive(db, tmp_path):
    numbers = [_finalize(db, _draft(db), tmp_path).number for _ in range(3)]
    assert numbers == ["2026-001", "2026-002", "2026-003"]


def test_start_seq_used_for_first_invoice(db, tmp_path):
    s = db.get(AppSettings, 1)
    s.start_year, s.start_seq = 2026, 6
    db.commit()
    assert _finalize(db, _draft(db), tmp_path).number == "2026-006"


def test_december_draft_finalized_in_january(db, tmp_path):
    inv = _draft(db, now=datetime(2026, 12, 20, 9, 0))
    _finalize(db, _draft(db), tmp_path)  # 2026-001 exists already
    result = _finalize(db, inv, tmp_path, today=date(2027, 1, 3))
    assert result.number == "2027-001"
    assert result.invoice_date == date(2027, 1, 3) and result.year == 2027


def test_finalize_freezes_prices(db, tmp_path):
    inv = _draft(db)
    result = _finalize(db, inv, tmp_path)
    before = [x.unit_price for x in _lines(db, inv.id)]
    total = result.total
    pdf = (tmp_path / "invoices" / "2026-001.pdf").read_bytes()
    db.get(AppSettings, 1).profit = D("3.00")
    db.query(FilamentSort).one().price_per_kg = D("99")
    db.commit()
    with SessionLocal() as other:
        assert [x.unit_price for x in _lines(other, inv.id)] == before
        assert other.get(Invoice, inv.id).total == total
    assert (tmp_path / "invoices" / "2026-001.pdf").read_bytes() == pdf


def test_customer_change_does_not_affect_finalized(db, tmp_path):
    inv = _draft(db)
    result = _finalize(db, inv, tmp_path)
    snapshot = dict(result.customer_snapshot)
    customer = db.get(Customer, result.customer_id)
    customer.name = "Max Beispiel"
    db.commit()
    db.delete(customer)
    db.commit()
    with SessionLocal() as other:
        again = other.get(Invoice, inv.id)
        assert again.customer_snapshot == snapshot
        assert again.customer_snapshot["name"] == "Erika Mustermann"


def test_finalize_books_stock(db, tmp_path):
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
    move = db.scalars(select(StockMovement)).one()
    assert (move.quantity, move.reason, move.invoice_id) == (-12, "Rechnung 2026-001", inv.id)
    snap = _lines(db, inv.id)[0].calc_snapshot["accessories"]
    assert snap == [{"accessory_id": acc.id, "name": "Magnet", "qty_per_piece": 4, "unit_cost": "0.10"}]


def test_finalize_requires_customer_and_lines(db, tmp_path):
    no_customer = _draft(db, customer=False)
    with pytest.raises(InvoiceError, match="Kunde"):
        _finalize(db, no_customer, tmp_path)
    no_lines = _draft(db, qty=0)
    with pytest.raises(InvoiceError, match="Position"):
        _finalize(db, no_lines, tmp_path)
    with SessionLocal() as other:
        assert other.get(NumberCounter, 2026) is None
        assert {x.status for x in other.scalars(select(Invoice))} == {"draft"}
    assert not (tmp_path / "invoices").exists() or not any((tmp_path / "invoices").rglob("*.*"))


def test_finalize_blocked_by_unpriced_line(db, tmp_path):
    inv = _draft(db)
    art_id = _lines(db, inv.id)[0].article_id
    db.delete(db.get(Article, art_id))
    db.commit()
    with pytest.raises(InvoiceError, match="Preis"):
        _finalize(db, inv, tmp_path)
    with SessionLocal() as other:
        assert other.get(Invoice, inv.id).status == "draft"
        assert other.get(NumberCounter, 2026) is None
    # a hand price repairs it
    update_line(db, _lines(db, inv.id)[0], manual_price=D("7.50"))
    result = _finalize(db, inv, tmp_path)
    assert _lines(db, inv.id)[0].unit_price == D("7.50") and result.status == "open"


def test_finalize_twice_rejected(db, tmp_path):
    inv = _draft(db)
    _finalize(db, inv, tmp_path)
    with pytest.raises(InvoiceError, match="bereits finalisiert"):
        _finalize(db, inv, tmp_path)
    assert db.get(NumberCounter, 2026).last_seq == 1


def test_finalize_unknown_invoice(db, tmp_path):
    with pytest.raises(InvoiceError):
        finalize_invoice(db, 999, TODAY, None, data_dir=tmp_path, render=Recorder())


def test_finalize_rolls_back_on_pdf_error(db, tmp_path):
    _set_logo(db, tmp_path)
    inv = _draft(db)
    with pytest.raises(RuntimeError):
        _finalize(db, inv, tmp_path, render=failing_render)
    with SessionLocal() as other:
        again = other.get(Invoice, inv.id)
        assert (again.status, again.number, again.total) == ("draft", None, None)
        assert all(x.unit_price is None for x in _lines(other, inv.id))
        assert other.get(NumberCounter, 2026) is None
    assert list((tmp_path / "invoices").rglob("*.*")) == []
    assert _finalize(db, inv, tmp_path).number == "2026-001"  # no gap


def test_finalize_rolls_back_after_pdf_was_written(db, tmp_path, monkeypatch):
    import app.invoices as invoices

    acc = Accessory(name="Magnet", unit_cost=D("0.10"), stock=20)
    db.add(acc)
    db.commit()
    inv = _draft(db)

    def boom(*args, **kwargs):
        raise RuntimeError("Lager kaputt")

    monkeypatch.setattr(invoices, "book_invoice", boom)
    with pytest.raises(RuntimeError):
        _finalize(db, inv, tmp_path)
    assert not (tmp_path / "invoices" / "2026-001.pdf").exists()
    with SessionLocal() as other:
        assert other.get(Invoice, inv.id).status == "draft"
        assert other.get(NumberCounter, 2026) is None


def test_finalize_uses_fallback_price_when_bambuddy_down(db, tmp_path):
    class DownClient:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ConnectionError("Bambuddy nicht erreichbar")

            return fail

    inv = create_draft(db, NOW)
    inv.customer_id = _customer(db).id
    art = _print_article(db, filament_source="bambuddy", filament_ref="7",
                         filament_price_per_kg=D("25"))  # fmt: skip
    add_line_from_article(db, inv, art, 1)
    expected = draft_totals(db, inv, None).lines[0].unit_price
    result = _finalize(db, inv, tmp_path, client=DownClient())
    assert result.status == "open"
    line = _lines(db, inv.id)[0]
    assert line.unit_price == expected
    assert line.calc_snapshot["params"]["filament_price_per_kg"] == "25"


def test_finalize_freezes_sort_price_without_http_under_lock(db, tmp_path, monkeypatch):
    import httpx
    import respx

    import app.bambuddy as bambuddy
    import app.invoices as invoices
    from app.bambuddy import BambuddyClient

    base = "http://bambuddy.test:8000"
    spool = {"id": 1, "brand": "Musterfila", "material": "PLA", "subtype": "", "color_name": "Weiß",
             "rgba": None, "label_weight": 1000, "weight_used": 0, "cost_per_kg": 31.5,
             "archived_at": None}  # fmt: skip
    locked = {"now": False}
    sent = []
    real_lock, real_send = invoices.lock_for_write, BambuddyClient._send

    def spy_lock(session):
        real_lock(session)
        locked["now"] = True

    def spy_send(self, *args, **kwargs):  # every Bambuddy request goes through _send
        sent.append(locked["now"])
        assert not locked["now"], "Bambuddy wurde unter der Schreibsperre gefragt"
        return real_send(self, *args, **kwargs)

    monkeypatch.setattr(invoices, "lock_for_write", spy_lock)
    monkeypatch.setattr(bambuddy.BambuddyClient, "_send", spy_send)
    inv = create_draft(db, NOW)
    inv.customer_id = _customer(db).id
    art = _print_article(db, filament_ref=sort_key("Musterfila", "PLA", "", "Weiß"),
                         filament_price_per_kg=D("18"))  # fmt: skip
    add_line_from_article(db, inv, art, 1)
    with respx.mock(base_url=base) as mock:
        route = mock.get("/api/v1/inventory/spools").respond(json=[spool])
        result = _finalize(db, inv, tmp_path, client=BambuddyClient(base, "bb_testkey_0000"))
    assert route.call_count == 1 and sent == [False]  # synced before the lock, never under it
    line = _lines(db, inv.id)[0]
    assert line.calc_snapshot["params"]["filament_price_per_kg"] == "31.5"
    assert result.status == "open" and line.unit_price is not None


def _set_logo(db, data_dir, ext="png"):
    uploads = data_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / f"logo.{ext}").write_bytes(b"\x89PNG-logo")
    db.get(AppSettings, 1).logo_filename = f"logo.{ext}"
    db.commit()


def test_logo_copied_into_snapshot(db, tmp_path):
    _set_logo(db, tmp_path)
    render = Recorder()
    result = _finalize(db, _draft(db), tmp_path, render=render)
    rel = result.company_snapshot["logo_path"]
    assert rel == "invoices/assets/2026-001-logo.png"
    assert (tmp_path / rel).read_bytes() == b"\x89PNG-logo"
    assert render.calls[0][1] == tmp_path / "uploads" / "logo.png"  # same bytes as the copy
    # replacing the logo later does not change the frozen copy
    (tmp_path / "uploads" / "logo.png").write_bytes(b"\x89PNG-new")
    assert (tmp_path / rel).read_bytes() == b"\x89PNG-logo"


def test_no_logo_file_written_when_render_fails(db, tmp_path):
    _set_logo(db, tmp_path)
    with pytest.raises(RuntimeError):
        _finalize(db, _draft(db), tmp_path, render=failing_render)
    assert not (tmp_path / "invoices").exists()


def _snapshot_files(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_counter_reset_does_not_reissue_number(db, tmp_path):
    """DB counter behind the invoices (e.g. restored settings): refuse, touch nothing."""
    _set_logo(db, tmp_path)
    first = _finalize(db, _draft(db), tmp_path)
    files_before = _snapshot_files(tmp_path / "invoices")
    db.get(NumberCounter, 2026).last_seq = 0
    db.commit()
    other = _draft(db)
    with pytest.raises(InvoiceError, match="2026-001.*Datenbestand prüfen"):
        _finalize(db, other, tmp_path)
    assert _snapshot_files(tmp_path / "invoices") == files_before
    with SessionLocal() as s:
        assert s.get(NumberCounter, 2026).last_seq == 0
        assert s.get(Invoice, other.id).status == "draft"
        kept = s.get(Invoice, first.id)
        assert (kept.number, kept.company_snapshot) == ("2026-001", first.company_snapshot)
    assert (tmp_path / first.company_snapshot["logo_path"]).read_bytes() == b"\x89PNG-logo"


@pytest.mark.parametrize("existing", ["2026-001.pdf", "assets/2026-001-logo.svg"])
def test_existing_file_without_invoice_row_blocks_number(db, tmp_path, existing):
    """Files from invoices the DB does not know (older backup restored): refuse, keep files."""
    path = tmp_path / "invoices" / existing
    path.parent.mkdir(parents=True)
    path.write_bytes(b"sent long ago")
    inv = _draft(db)
    with pytest.raises(InvoiceError, match="Datei für Nummer 2026-001 existiert bereits"):
        _finalize(db, inv, tmp_path)
    assert path.read_bytes() == b"sent long ago"
    assert _snapshot_files(tmp_path / "invoices") == {existing: b"sent long ago"}
    with SessionLocal() as s:
        assert s.get(NumberCounter, 2026) is None
        assert s.get(Invoice, inv.id).status == "draft"


@pytest.mark.requires_weasyprint
def test_finalize_with_real_renderer(db, tmp_path):
    from app.pdf import render_invoice_pdf

    result = finalize_invoice(db, _draft(db).id, TODAY, None, data_dir=tmp_path,
                              render=render_invoice_pdf, now=NOW)  # fmt: skip
    assert (tmp_path / "invoices" / result.pdf_filename).read_bytes().startswith(b"%PDF")


# ---- concurrency ------------------------------------------------------------------------


def test_concurrent_finalize_only_one_number(file_db, tmp_path):
    with SessionLocal() as db:
        iid = _draft(db).id
    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker():
        with SessionLocal() as session:
            session.get(Invoice, iid)  # both see the draft before racing
            barrier.wait()
            try:
                inv = finalize_invoice(session, iid, TODAY, None, data_dir=tmp_path,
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
    assert numbers == ["2026-001"], results
    assert len(errors) == 1 and isinstance(errors[0], InvoiceError), results
    with SessionLocal() as db:
        assert db.get(NumberCounter, 2026).last_seq == 1
        assert db.get(Invoice, iid).number == "2026-001"
    assert [p.name for p in (tmp_path / "invoices").glob("*.pdf")] == ["2026-001.pdf"]


# ---- immutability -----------------------------------------------------------------------


@pytest.fixture
def final(db, tmp_path):
    inv = _draft(db)
    _finalize(db, inv, tmp_path)
    return inv


def test_finalized_line_immutable(db, final):
    line = _lines(db, final.id)[0]
    line.quantity = 5
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    db.delete(_lines(db, final.id)[0])
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    db.add(InvoiceLine(invoice_id=final.id, position=9, kind="free", description="X",
                       manual_price=D("1")))  # fmt: skip
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()


def test_finalized_invoice_immutable(db, final):
    final.total = D("1.00")
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    db.delete(db.get(Invoice, final.id))
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    db.get(Invoice, final.id).status = "draft"
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    with SessionLocal() as other:
        again = other.get(Invoice, final.id)
        assert (again.status, again.total) != ("draft", D("1.00"))


def test_finalized_invoice_status_and_paid_date_may_change(db, final):
    inv = db.get(Invoice, final.id)
    inv.status, inv.paid_date = "paid", date(2026, 12, 24)
    db.commit()
    with SessionLocal() as other:
        assert other.get(Invoice, final.id).status == "paid"


def test_guard_uses_database_state_not_stale_session(file_db, tmp_path):
    """A session that loaded the draft before another one finalized it cannot change it."""
    with SessionLocal() as db:
        iid = _draft(db).id
    with SessionLocal() as stale:
        line = _lines(stale, iid)[0]
        inv = stale.get(Invoice, iid)
        assert inv.status == "draft"
        with SessionLocal() as db:
            finalize_invoice(db, iid, TODAY, None, data_dir=tmp_path, render=Recorder(), now=NOW)
        stale.rollback()  # end the read; identity map still says "draft"
        line.quantity = 7
        with pytest.raises(ImmutableInvoiceError):
            stale.flush()


def test_bulk_changes_on_invoices_rejected(db, final):
    with pytest.raises(ImmutableInvoiceError):
        db.execute(update(Invoice).where(Invoice.id == final.id).values(total=D("1")))
    db.rollback()
    with pytest.raises(ImmutableInvoiceError):
        db.execute(delete(InvoiceLine).where(InvoiceLine.invoice_id == final.id))
    db.rollback()
    with SessionLocal() as other:
        assert len(_lines(other, final.id)) == 2


def test_draft_cannot_leave_draft_state_outside_finalize(db):
    inv = _draft(db)
    inv.status = "open"
    with pytest.raises(ImmutableInvoiceError, match="Finalisieren"):
        db.flush()
    db.rollback()
    db.add(Invoice(kind="invoice", status="open", number="2026-050", year=2026, seq=50))
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()
    with SessionLocal() as s:
        assert {x.status for x in s.scalars(select(Invoice))} == {"draft"}


def test_allow_finalize_sanctions_the_transition(db):
    inv = _draft(db)
    with allow_finalize(db):
        inv.status = "open"
        db.commit()
    assert "allow_finalize" not in db.info or db.info["allow_finalize"] is False
    inv2 = _draft(db)
    inv2.status = "open"  # flag is gone again
    with pytest.raises(ImmutableInvoiceError):
        db.flush()
    db.rollback()


def test_drafts_stay_editable(db):
    inv = _draft(db)
    line = _lines(db, inv.id)[1]
    update_line(db, line, quantity=3)
    inv.payment_days = 30
    db.commit()
    db.delete(line)
    db.commit()
    assert len(_lines(db, inv.id)) == 1


# ---- routes -----------------------------------------------------------------------------


@pytest.fixture
def web(auth_client):
    auth_client.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        iid = _draft(db).id
    return auth_client, iid


def test_route_confirm_and_finalize(web, config):
    client, iid = web
    page = client.get(f"/rechnungen/{iid}")
    assert f'href="/rechnungen/{iid}/finalisieren"' in page.text
    confirm = client.get(f"/rechnungen/{iid}/finalisieren")
    assert confirm.status_code == 200
    assert "nicht mehr" in confirm.text and f'action="/rechnungen/{iid}/finalisieren"' in confirm.text
    r = client.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    year = datetime.now().year
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert inv.status == "open" and inv.number.startswith(f"{inv.invoice_date.year}-")
        number = inv.number
    assert abs(year - int(number[:4])) <= 1
    assert (config.data_dir / "invoices" / f"{number}.pdf").read_bytes() == FAKE_PDF

    view = client.get(f"/rechnungen/{iid}")
    assert view.status_code == 200
    assert number in view.text and f'href="/rechnungen/{iid}/pdf"' in view.text
    assert "/kopf" not in view.text and "/positionen" not in view.text

    pdf = client.get(f"/rechnungen/{iid}/pdf")
    assert pdf.status_code == 200 and pdf.content == FAKE_PDF
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"] == f'inline; filename="Rechnung-{number}.pdf"'


def test_route_double_submit_gives_one_number(web):
    client, iid = web
    first = client.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    second = client.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert first.status_code == 303 and second.status_code == 303
    assert second.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        assert db.scalars(select(NumberCounter)).one().last_seq == 1
    assert client.get(f"/rechnungen/{iid}/finalisieren", follow_redirects=False).status_code == 303


def test_route_finalize_error_shown(auth_client):
    auth_client.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        iid = _draft(db, customer=False).id
    r = auth_client.post(f"/rechnungen/{iid}/finalisieren")
    assert r.status_code == 422 and "Kunde" in r.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "draft"


def test_route_pdf_404_for_draft_and_login_required(web, client):
    c, iid = web
    assert c.get(f"/rechnungen/{iid}/pdf").status_code == 404
    assert c.get("/rechnungen/999/pdf").status_code == 404
    c.post(f"/rechnungen/{iid}/finalisieren")
    c.post("/logout")
    r = c.get(f"/rechnungen/{iid}/pdf", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_route_finalize_requires_csrf(web):
    client, iid = web
    token = client.headers.pop("X-CSRF-Token")
    r = client.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    client.headers["X-CSRF-Token"] = token
    assert r.status_code in (400, 403)
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "draft"


def test_route_database_busy_gives_clear_message(web, monkeypatch):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    import app.routes.invoices as routes

    def locked(*args, **kwargs):
        raise OperationalError("BEGIN IMMEDIATE", None, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(routes, "finalize_invoice", locked)
    client, iid = web
    r = client.post(f"/rechnungen/{iid}/finalisieren")
    assert r.status_code == 503
    assert "Datenbank ist gerade beschäftigt" in r.text and "nichts gespeichert" not in r.text