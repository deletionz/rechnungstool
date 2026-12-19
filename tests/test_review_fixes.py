"""Fixes from the final whole-branch review (one section per finding)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.invoices import (
    InvoiceError,
    add_free_line,
    add_line_from_article,
    cancel_invoice,
    draft_totals,
    finalize_invoice,
)
from app.models import (
    Accessory,
    AppSettings,
    Article,
    Customer,
    Invoice,
    InvoiceLine,
    LocalFilament,
    NumberCounter,
    ShippingMethod,
)
from app.numbers import format_eur
from app.settings_service import get_settings
from tests.conftest import TEST_USERNAME
from tests.test_bambuddy_routes import (  # noqa: F401  (fixtures)
    BASE,
    KEY,
    PLA_KEY,
    SPOOLS,
    _article,
    _expire_sorts,
    _line,
    _lines,
    _local_sort,
    _mock_archives,
    _new_form,
    configured,
    fixture,
    mock,
    spools,
)
from tests.test_finalize import NOW, TODAY, Recorder, _draft, _finalize, _print_article

D = Decimal
ROOT = Path(__file__).resolve().parent.parent


def _customer_id() -> int:
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann")
        db.add(cust)
        db.commit()
        return cust.id


# ---- 1: a failing Bambuddy spool sync is remembered across requests -------------------------


def test_spool_failure_is_remembered_across_requests(configured, mock, make_draft):
    route = mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    iid = make_draft()
    _line(iid, _article())
    first = configured.get(f"/rechnungen/{iid}")
    second = configured.get(f"/rechnungen/{iid}")
    assert first.status_code == second.status_code == 200
    assert route.call_count == 1
    assert "Rückfallpreise" in second.text  # the note is still shown from the remembered error


def test_spool_failure_memory_cleared_on_settings_save(configured, mock, make_draft):
    route = mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    iid = make_draft()
    _line(iid, _article())
    configured.get(f"/rechnungen/{iid}")
    configured.post("/einstellungen/bambuddy", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    configured.get(f"/rechnungen/{iid}")
    assert route.call_count == 2


def test_spool_failure_memory_expires(configured, mock, make_draft, monkeypatch):
    import app.bambuddy as bb

    route = mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    iid = make_draft()
    _line(iid, _article())
    configured.get(f"/rechnungen/{iid}")
    later = bb.time.monotonic() + bb.SPOOLS_PAUSE_SECONDS + 1
    monkeypatch.setattr(bb, "_monotonic", lambda: later)
    configured.get(f"/rechnungen/{iid}")
    assert route.call_count == 2


# ---- 2: money has at most two decimal places ------------------------------------------------


def test_parse_money():
    from app.numbers import parse_money

    errors: dict = {}
    assert parse_money("2,50", errors, "p", "msg") == D("2.50")
    assert parse_money("2,500", errors, "p", "msg") == D("2.50")
    assert parse_money("1.234,5", errors, "p", "msg") == D("1234.50")
    assert parse_money("", errors, "p", "msg") is None
    assert errors == {}
    assert parse_money("2,005", errors, "p", "msg") is None
    assert "Nachkommastellen" in errors["p"]


def test_article_prices_reject_more_than_two_decimals(auth_client):
    key = _local_sort(material="PLA")
    r = auth_client.post("/artikel", data={"kind": "fixed", "name": "Service", "unit": "pauschal",
                                           "fixed_price": "2,005"})
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    r = auth_client.post("/artikel", data={
        "kind": "print", "name": "Vase", "unit": "Stück", "grams": "10", "pieces_per_plate": "1",
        "manual_price": "3,333", "filament": f"sort:{key}",
    })  # fmt: skip
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    ok = auth_client.post("/artikel", data={"kind": "fixed", "name": "Service", "unit": "pauschal",
                                            "fixed_price": "2,01"}, follow_redirects=False)
    assert ok.status_code == 303
    with SessionLocal() as db:
        assert db.scalars(select(Article)).one().fixed_price == D("2.01")


def test_invoice_money_inputs_reject_more_than_two_decimals(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.post(f"/rechnungen/{iid}/positionen/frei",
                         data={"description": "Einrichtung", "unit": "pauschal", "quantity": "1",
                               "unit_price": "2,005"})  # fmt: skip
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    r = auth_client.post(f"/rechnungen/{iid}/kopf", data={"payment_days": "14", "shipping_amount": "4,905"})
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        add_free_line(db, inv, "Einrichtung", "pauschal", 1, D("10"))
        line_id = db.scalars(select(InvoiceLine.id).where(InvoiceLine.invoice_id == iid)).one()
    r = auth_client.post(f"/rechnungen/{iid}/positionen/{line_id}",
                         data={"description": "Einrichtung", "unit": "pauschal", "quantity": "3",
                               "manual_price": "2,005"})  # fmt: skip
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    with SessionLocal() as db:
        assert db.get(InvoiceLine, line_id).manual_price == D("10")


def test_shipping_method_price_has_cents_but_filament_and_accessory_may_have_more(auth_client):
    r = auth_client.post("/einstellungen/versand", data={"name": "Paket", "price": "4,905"})
    assert r.status_code == 422 and "Nachkommastellen" in r.text
    assert auth_client.post("/einstellungen/versand", data={"name": "Paket", "price": "4,90"},
                            follow_redirects=False).status_code == 303
    assert auth_client.post("/einstellungen/filamente", data={"name": "PLA", "price_per_kg": "19,999"},
                            follow_redirects=False).status_code == 303
    assert auth_client.post("/zubehoer", data={"name": "Magnet", "unit_cost": "0,083", "min_stock": "0",
                                               "stock": "0"}, follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        assert db.scalars(select(ShippingMethod.price)).one() == D("4.90")
        assert db.scalars(select(LocalFilament.price_per_kg)).one() == D("19.999")
        assert db.scalars(select(Accessory.unit_cost)).one() == D("0.083")


def test_unit_price_rounded_to_cents_before_multiplying(db):
    """Legacy values with three decimals: the line total is always unit price × quantity."""
    inv = _draft(db, qty=0)
    fixed = Article(kind="fixed", name="Service", unit="Stück", fixed_price=D("2.005"))
    db.add(fixed)
    db.commit()
    add_line_from_article(db, inv, fixed, 3)
    row = draft_totals(db, inv, None).lines[0]
    assert (row.unit_price, row.line_total) == (D("2.01"), D("6.03"))


def test_finalize_invariant_line_total_is_unit_price_times_quantity(db, tmp_path):
    inv = _draft(db, qty=0, shipping=D("4.90"))
    fixed = Article(kind="fixed", name="Service", unit="Stück", fixed_price=D("2.005"))
    db.add(fixed)
    db.commit()
    add_line_from_article(db, inv, fixed, 3)
    add_line_from_article(db, inv, _print_article(db, manual_price=D("3.333")), 3)
    add_line_from_article(db, inv, _print_article(db, name="Ungerundet", rounding_enabled=False), 7)
    add_free_line(db, inv, "Einrichtung", "pauschal", 1, D("10.00"))
    result = _finalize(db, inv, tmp_path)
    lines = db.scalars(select(InvoiceLine).where(InvoiceLine.invoice_id == inv.id)).all()
    assert len(lines) == 4
    for line in lines:
        assert line.unit_price == line.unit_price.quantize(D("0.01"))
        assert line.line_total == line.unit_price * line.quantity
    assert result.total == sum(x.line_total for x in lines) + D("4.90")


# ---- 3: no invoice without bank details -----------------------------------------------------


def test_finalize_refuses_without_iban(db, tmp_path):
    db.get(AppSettings, 1).iban = "  "
    db.commit()
    inv = _draft(db)
    with pytest.raises(InvoiceError, match="IBAN"):
        _finalize(db, inv, tmp_path)
    db.expire_all()
    assert db.get(Invoice, inv.id).status == "draft"
    assert db.get(NumberCounter, 2026) is None
    assert not (tmp_path / "invoices").exists() or not any((tmp_path / "invoices").iterdir())


def test_finalize_route_shows_iban_message(auth_client, make_draft):
    with SessionLocal() as db:
        get_settings(db).iban = ""
        db.commit()
    auth_client.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer_id())
    with SessionLocal() as db:
        add_free_line(db, db.get(Invoice, iid), "Einrichtung", "pauschal", 1, D("10"))
    r = auth_client.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": "10.00"})
    assert r.status_code == 422 and "Firmendaten unvollständig" in r.text
    assert "IBAN" in r.text and "/einstellungen" in r.text


def test_storno_works_without_iban(db, tmp_path):
    original = _finalize(db, _draft(db), tmp_path)
    db.get(AppSettings, 1).iban = ""
    db.commit()
    storno = cancel_invoice(db, original.id, TODAY, data_dir=tmp_path, render=Recorder(), now=NOW)
    assert storno.status == "closed"


def test_pdf_template_without_iban_has_no_empty_label():
    from app.pdf import InvoiceDocument, render_invoice_html

    doc = InvoiceDocument(
        kind="invoice", number="2026-001", invoice_date=TODAY, delivery_date=TODAY,
        due_date=TODAY, company={"company_name": "Muster", "iban": ""}, customer={"name": "E"},
        lines=[], shipping_name="", shipping_amount=D("0"), total=D("0"),
    )  # fmt: skip
    html = render_invoice_html(doc, None)
    assert "IBAN" not in html and "unten genannte Konto" not in html
    doc.company["iban"] = "DE00 1234"
    html = render_invoice_html(doc, None)
    assert "IBAN: DE00 1234" in html and "unten genannte Konto" in html


# ---- 4: the header is saved automatically ---------------------------------------------------

HX = {"HX-Request": "true"}


def _oob(text: str, element_id: str) -> bool:
    """`element_id` is in the answer as an out-of-band swap."""
    import re

    return re.search(rf'<[^>]*id="{element_id}"[^>]*hx-swap-oob="true"', text) is not None


def test_header_autosave_answers_out_of_band_only(auth_client, make_draft):
    iid = make_draft()
    cid = _customer_id()
    r = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX,
                         data={"customer_id": str(cid), "payment_days": "14", "shipping_amount": "3,50"})
    assert r.status_code == 200 and "<html" not in r.text
    assert 'id="invoice-header"' not in r.text and "<form" not in r.text  # the form is never replaced
    assert _oob(r.text, "totals") and "3,50 €" in r.text
    assert _oob(r.text, "header-status") and "Gespeichert" in r.text
    assert _oob(r.text, "header-err-payment_days")  # clears errors of an earlier attempt
    assert 'id="header-shipping_amount"' not in r.text  # method unchanged: the field is left alone
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert (inv.customer_id, inv.shipping_amount) == (cid, D("3.50"))


def test_header_autosave_error_is_shown_out_of_band(auth_client, make_draft):
    iid = make_draft()
    bad = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX,
                           data={"payment_days": "x", "shipping_amount": ""})
    assert bad.status_code == 422 and "<form" not in bad.text
    assert _oob(bad.text, "header-err-payment_days") and "ganze Tage" in bad.text
    assert _oob(bad.text, "header-status") and "Nicht gespeichert" in bad.text
    assert "Gespeichert." not in bad.text


def test_header_autosave_sends_shipping_amount_only_when_method_changed(auth_client, make_draft):
    with SessionLocal() as db:
        method = ShippingMethod(name="Brief", price=D("1.80"))
        db.add(method)
        db.commit()
        mid = method.id
    iid = make_draft()
    data = {"payment_days": "14", "shipping_method_id": str(mid), "shipping_amount": "0"}
    r = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX, data=data)
    assert r.status_code == 200
    assert _oob(r.text, "header-shipping_amount") and 'value="1,8"' in r.text
    data["shipping_amount"] = "1,80"
    again = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX, data={**data, "payment_days": "20"})
    assert again.status_code == 200 and 'id="header-shipping_amount"' not in again.text


def test_header_form_posts_via_htmx_on_change(auth_client, make_draft):
    iid = make_draft()
    page = auth_client.get(f"/rechnungen/{iid}").text
    assert f'hx-post="/rechnungen/{iid}/kopf"' in page and 'hx-trigger="change"' in page
    assert 'hx-swap="none"' in page and 'hx-sync="this:queue all"' in page
    assert 'id="header-status"' in page and 'id="header-err-customer_id"' in page
    assert "Kopfdaten speichern" in page  # the no-JS fallback stays


def test_header_without_htmx_still_redirects_or_shows_page(auth_client, make_draft):
    iid = make_draft()
    ok = auth_client.post(f"/rechnungen/{iid}/kopf", data={"payment_days": "14"}, follow_redirects=False)
    assert ok.status_code == 303
    bad = auth_client.post(f"/rechnungen/{iid}/kopf", data={"payment_days": "x"})
    assert bad.status_code == 422 and 'id="invoice-header"' in bad.text and "ganze Tage" in bad.text


def test_adding_a_line_keeps_the_autosaved_customer(auth_client, make_draft):
    iid = make_draft()
    cid = _customer_id()
    auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX, data={"customer_id": str(cid), "payment_days": "14"})
    auth_client.post(f"/rechnungen/{iid}/positionen/frei",
                     data={"description": "Einrichtung", "unit": "pauschal", "quantity": "1",
                           "unit_price": "10"})  # fmt: skip
    page = auth_client.get(f"/rechnungen/{iid}").text
    assert f'<option value="{cid}" selected>' in page


# ---- 5: the confirmed total is checked at finalizing ----------------------------------------


def test_finalize_refuses_changed_total(db, tmp_path):
    inv = _draft(db)
    shown = draft_totals(db, inv, None).total
    db.get(AppSettings, 1).profit = D("3.00")  # the price changes after the confirm page
    db.commit()
    with pytest.raises(InvoiceError, match="Preis hat sich geändert") as info:
        finalize_invoice(db, inv.id, TODAY, None, data_dir=tmp_path, render=Recorder(), now=NOW,
                         expected_total=shown)  # fmt: skip
    assert format_eur(shown) in str(info.value)
    db.expire_all()
    assert db.get(Invoice, inv.id).status == "draft"
    assert db.get(NumberCounter, 2026) is None
    new = draft_totals(db, inv, None).total
    result = finalize_invoice(db, inv.id, TODAY, None, data_dir=tmp_path, render=Recorder(), now=NOW,
                              expected_total=new)  # fmt: skip
    assert result.total == new and result.number == "2026-001"


def test_finalize_route_rerenders_confirm_page_on_changed_total(auth_client, make_draft):
    auth_client.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer_id())
    with SessionLocal() as db:
        add_free_line(db, db.get(Invoice, iid), "Einrichtung", "pauschal", 1, D("10"))
    confirm = auth_client.get(f"/rechnungen/{iid}/finalisieren").text
    assert 'name="expected_total" value="10.00"' in confirm
    r = auth_client.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": "9.00"})
    assert r.status_code == 422 and "Preis hat sich geändert" in r.text
    assert 'name="expected_total" value="10.00"' in r.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "draft"
    ok = auth_client.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": "10.00"},
                          follow_redirects=False)
    assert ok.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "open"


# ---- 6/7: one clock in the configured time zone ---------------------------------------------


def test_local_now_uses_configured_zone():
    from app.clock import local_now, local_today

    utc = datetime.now(timezone.utc).replace(tzinfo=None)
    kiribati = local_now("Etc/GMT-14")  # UTC+14
    assert kiribati.tzinfo is None
    assert abs((kiribati - utc) - timedelta(hours=14)) < timedelta(minutes=1)
    assert local_today("Etc/GMT-14") == kiribati.date()
    assert local_now("Kein/Gueltig").tzinfo is None  # unknown zone: system time, no error
    assert local_now("../boese").tzinfo is None  # ValueError from ZoneInfo: same fallback


def test_model_default_and_new_draft_use_configured_zone(tmp_path):
    from fastapi.testclient import TestClient

    from app.clock import local_now
    from app.config import Config
    from app.main import create_app

    config = Config(data_dir=tmp_path, tz="Etc/GMT-14")
    with TestClient(create_app(config)):
        expected = local_now("Etc/GMT-14")
        with SessionLocal() as s:
            inv = Invoice(kind="invoice", status="draft")  # created_at from the model default
            s.add(inv)
            s.commit()
            assert abs(inv.created_at - expected) < timedelta(minutes=1)
    from app import clock

    clock.set_default_tz("Europe/Berlin")


def test_setup_with_invalid_tz_does_not_crash(tmp_path, setup_payload):
    from fastapi.testclient import TestClient

    from app.config import Config
    from app.main import create_app
    from tests.conftest import get_csrf

    with TestClient(create_app(Config(data_dir=tmp_path, tz="../boese"))) as c:
        token = get_csrf(c, "/setup")
        r = c.post("/setup", data={**setup_payload, "csrf_token": token}, follow_redirects=False)
        assert r.status_code == 303
    from app import clock

    clock.set_default_tz("Europe/Berlin")


# ---- 8: a print article needs a filament ----------------------------------------------------

PRINT_FORM = {"kind": "print", "name": "Vase", "unit": "Stück", "grams": "10", "pieces_per_plate": "1"}


def test_print_article_without_any_filament_links_to_filament_page(auth_client):
    r = auth_client.post("/artikel", data=PRINT_FORM)
    assert r.status_code == 422
    assert "Noch keine Filament-Sorte vorhanden" in r.text and 'href="/filament"' in r.text
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None


def test_print_article_with_filament_is_saved(auth_client):
    key = _local_sort(material="PLA")
    r = auth_client.post("/artikel", data=PRINT_FORM)  # sorts have no default: must choose
    assert r.status_code == 422 and "Filament-Sorte aus der Liste" in r.text
    r = auth_client.post("/artikel", data={**PRINT_FORM, "filament": f"sort:{key}"},
                         follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.scalars(select(Article)).one().filament_price_per_kg == D("20")


# ---- 9: Bambuddy import keeps the quantity --------------------------------------------------


def test_import_new_honours_quantity(configured, mock, spools, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101", data={"quantity": "3"}, follow_redirects=False)
    assert r.headers["location"] == f"/bambuddy/import/101?rechnung={iid}&menge=3"
    page = configured.get(r.headers["location"]).text
    assert 'name="quantity" inputmode="numeric" value="3"' in page
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid, quantity="3"), follow_redirects=False)
    assert r.status_code == 303
    (line,) = _lines(iid)
    assert line.quantity == 3


def test_import_assign_honours_quantity(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    aid = _article()
    r = configured.post("/bambuddy/import/101/zuordnen",
                        data={"article_id": str(aid), "rechnung": str(iid), "quantity": "2"},
                        follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    (line,) = _lines(iid)
    assert line.quantity == 2


def test_import_rejects_bad_quantity(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    aid = _article()
    r = configured.post("/bambuddy/import/101/zuordnen",
                        data={"article_id": str(aid), "rechnung": str(iid), "quantity": "0"})
    assert r.status_code == 422
    assert _lines(iid) == []


# ---- 10: no network under the write lock ----------------------------------------------------


def test_finalize_never_calls_bambuddy_under_the_write_lock(configured, mock, make_draft, monkeypatch):
    import app.invoices as invoices
    from app.bambuddy import BambuddyClient

    locked = {"now": False}
    real_lock = invoices.lock_for_write

    def spy(session):
        real_lock(session)
        locked["now"] = True

    def answer(request):
        assert not locked["now"], "Bambuddy wurde unter der Schreibsperre gefragt"
        return httpx.Response(200, json=fixture("spools_pricing.json"))

    monkeypatch.setattr(invoices, "lock_for_write", spy)
    route = mock.get(SPOOLS).mock(side_effect=answer)
    iid = make_draft(customer_id=_customer_id())
    aid = _article(grams=D("500"), pieces_per_plate=1)
    _line(iid, aid)
    client = BambuddyClient(BASE, KEY)
    with SessionLocal() as db:
        live = draft_totals(db, db.get(Invoice, iid), BambuddyClient(BASE, KEY)).total
    _expire_sorts()  # the sync is due again between the confirm page and the click
    with SessionLocal() as db:
        result = finalize_invoice(db, iid, TODAY, client, data_dir=configured.app.state.config.data_dir,
                                  render=Recorder(), now=NOW, expected_total=live)  # fmt: skip
        assert result.total == live
    assert route.call_count == 2  # both syncs happened before the lock


# ---- 11: reset-password names the user ------------------------------------------------------


@pytest.mark.parametrize("argv", [["reset-password"], ["reset-password", "falscher-name"]])
def test_reset_password_without_valid_username_lists_users(auth_client, config, monkeypatch, capsys, argv):
    from app import cli

    monkeypatch.setenv("DATA_DIR", str(config.data_dir))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": pytest.fail("no password prompt"))
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert TEST_USERNAME in err


def test_reset_password_with_correct_username_still_works(auth_client, config, monkeypatch, capsys):
    from app import cli

    monkeypatch.setenv("DATA_DIR", str(config.data_dir))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "ganz-neues-passwort-1")
    assert cli.main(["reset-password", TEST_USERNAME]) == 0
    assert "Passwort geändert" in capsys.readouterr().out


# ---- 12/13: repository and image hygiene ----------------------------------------------------


def test_gitignore_has_start_prompt():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "Rechnungstool Start-Prompt.md" in lines


def test_dockerfile_hygiene():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "\\n#" not in text
    assert "tzdata" in text
    assert "XDG_CACHE_HOME=/tmp/.cache" in text


# ---- re-review: legacy shipping prices and the Bambuddy filament message -------------------


def test_legacy_shipping_price_is_rounded_to_cents(db, tmp_path):
    method = ShippingMethod(name="Alt", price=D("4.905"), is_default=True)  # stored before #2
    db.add(method)
    db.commit()
    from app.invoices import create_draft, set_shipping

    draft = create_draft(db, NOW)
    assert draft.shipping_amount == D("4.91")
    other = _draft(db, shipping=D("0"))
    set_shipping(db, other, None, None)  # _draft picked the default method already
    set_shipping(db, other, method, None)
    assert other.shipping_amount == D("4.91")
    inv = _draft(db, shipping=D("4.905"))  # an amount stored unrounded before the fix
    totals = draft_totals(db, inv, None)
    assert totals.shipping == D("4.91")
    result = _finalize(db, inv, tmp_path)
    lines = db.scalars(select(InvoiceLine).where(InvoiceLine.invoice_id == inv.id)).all()
    assert result.shipping_amount == D("4.91")
    assert result.total == sum(x.line_total for x in lines) + D("4.91") == totals.total


def test_sort_while_bambuddy_down_and_never_synced_says_so(configured, mock):
    mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    _local_sort(material="PLA")
    r = configured.post("/artikel", data={**PRINT_FORM, "filament": f"sort:{PLA_KEY}"})
    assert r.status_code == 422
    assert "Bambuddy ist gerade nicht erreichbar" in r.text and "lokale Filament-Sorte" in r.text


def test_legacy_reference_on_a_new_article_is_refused(auth_client):
    _local_sort(material="PLA")
    r = auth_client.post("/artikel", data={**PRINT_FORM, "filament": "bambuddy:7"})
    assert r.status_code == 422 and "Filament-Sorte aus der Liste" in r.text
    r = auth_client.post("/artikel", data={**PRINT_FORM, "filament": "local:1"})
    assert r.status_code == 422 and "Filament-Sorte aus der Liste" in r.text


def test_sort_gone_or_without_price_says_so(configured, spools):
    r = configured.post("/artikel", data={**PRINT_FORM, "filament": "sort:gibt|es|nicht|"})
    assert r.status_code == 422 and "gibt es nicht (mehr)" in r.text
    from tests.test_bambuddy_routes import TPU_KEY

    r = configured.post("/artikel", data={**PRINT_FORM, "filament": f"sort:{TPU_KEY}"})
    assert r.status_code == 422 and "keinen Preis" in r.text
    r = configured.post("/artikel", data={**PRINT_FORM, "filament": "sort:" + "x" * 501})
    assert r.status_code == 422 and "Filament-Sorte aus der Liste" in r.text
