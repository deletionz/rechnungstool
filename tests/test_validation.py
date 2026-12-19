"""Mandatory-detail validation (fictional data only)."""

import pytest

from app.db import SessionLocal
from app.invoices import InvoiceError, cancel_invoice
from app.models import AppSettings, Customer, Invoice, NumberCounter
from app.settings_service import get_settings
from app.validation import (
    bank_errors,
    check_bic,
    check_email,
    check_iban,
    check_phone,
    check_tax_number,
    check_text,
    check_vat_id,
    check_zip,
    company_problems,
    customer_problems,
    format_iban,
)
from tests.conftest import get_csrf
from tests.test_finalize import NOW, TODAY, Recorder, _draft, _finalize

VALID_IBAN = "DE89370400440532013000"


@pytest.mark.parametrize("raw", ["12/345/67890", "2181508150", "1121081508150", " 21 815-08150 "])
def test_tax_number_ok(raw):
    assert check_tax_number(raw) == raw.strip()


@pytest.mark.parametrize("raw", [".", "123", "12/345/6789a", "", "12345678901234"])
def test_tax_number_bad(raw):
    with pytest.raises(ValueError):
        check_tax_number(raw)


def test_vat_id():
    assert check_vat_id("de 123456789") == "DE123456789"
    for bad in ("", "DE12345678", "AT123456789", "DE1234567890", "."):
        with pytest.raises(ValueError):
            check_vat_id(bad)


def test_iban_checksum_and_normalizing():
    assert check_iban("de89 3704 0044 0532 0130 00") == VALID_IBAN
    with pytest.raises(ValueError, match="Prüfziffer"):
        check_iban("DE89370400440532013001")


@pytest.mark.parametrize(
    "raw",
    ["", ".", "DE8937040044053201300", "DE893704004405320130000", "XX89370400440532013000",
     "1234", "DE00 0000 0000 0000 0000 00"],
)  # fmt: skip
def test_iban_bad(raw):
    with pytest.raises(ValueError):
        check_iban(raw)


def test_iban_unknown_country_message():
    with pytest.raises(ValueError, match="Unbekanntes Länderkürzel in der IBAN."):
        check_iban("XX89370400440532013000")


def test_iban_other_sepa_country():
    assert check_iban("AT61 1904 3002 3457 3201") == "AT611904300234573201"


def test_format_iban():
    assert format_iban(VALID_IBAN) == "DE89 3704 0044 0532 0130 00"
    assert format_iban("") == ""


def test_bic():
    assert check_bic("cobadeffxxx") == "COBADEFFXXX"
    assert check_bic("COBADEFF") == "COBADEFF"
    for bad in ("", ".", "COBADEF", "COBADEFFXX"):
        with pytest.raises(ValueError):
            check_bic(bad)


def test_email_and_phone():
    assert check_email(" erika@example.com ") == "erika@example.com"
    with pytest.raises(ValueError):
        check_email("erika@example")
    assert check_phone("+49 (30) 1234-567") == "+49 (30) 1234-567"
    for bad in ("12345", "abc 123456", "."):
        with pytest.raises(ValueError):
            check_phone(bad)


@pytest.mark.parametrize("raw", [".", "  ", "", "-/-"])
def test_text_rejects_dot(raw):
    with pytest.raises(ValueError):
        check_text(raw, "Straße")


def test_text_ok():
    assert check_text(" Musterstraße 1 ", "Straße") == "Musterstraße 1"


def test_zip_de():
    assert check_zip("12345", "Deutschland") == "12345"
    for bad in ("1234", "123456", "abcde", ""):
        with pytest.raises(ValueError):
            check_zip(bad, "Deutschland")
    assert check_zip("1010", "Österreich") == "1010"
    with pytest.raises(ValueError):
        check_zip("", "Österreich")


def _good_settings(**over) -> AppSettings:
    values = dict(
        company_name="Muster 3D-Druck", owner_name="Erika Mustermann", street="Musterstraße 1",
        zip_code="12345", city="Musterstadt", tax_number="12/345/67890", vat_id="",
        email="", phone="", iban=VALID_IBAN, bic="",
    )  # fmt: skip
    values.update(over)
    return AppSettings(id=1, **values)


def test_company_problems_ok_and_bad():
    assert company_problems(_good_settings()) == []
    bad = company_problems(_good_settings(street=".", tax_number=".", iban="", zip_code="1"))
    assert len(bad) == 4
    assert company_problems(_good_settings(tax_number="", vat_id=""))
    assert company_problems(_good_settings(email="kaputt"))


@pytest.mark.parametrize("field", ["owner_name", "bank_holder", "bank_name"])
def test_company_problems_flags_printed_placeholders(field):
    assert company_problems(_good_settings(**{field: ""})) == []  # empty is not printed
    assert company_problems(_good_settings(**{field: "Muster"})) == []
    for bad in (".", "-", " . "):
        assert len(company_problems(_good_settings(**{field: bad}))) == 1


@pytest.mark.parametrize("field", ["owner_name", "bank_holder", "bank_name"])
def test_finalize_blocked_by_dot_in_printed_field(db, tmp_path, field):
    setattr(db.get(AppSettings, 1), field, ".")
    db.commit()
    inv = _draft(db)
    with pytest.raises(InvoiceError, match="Firmendaten unvollständig"):
        _finalize(db, inv, tmp_path)
    db.expire_all()
    assert db.get(Invoice, inv.id).status == "draft"
    assert db.get(NumberCounter, 2026) is None


def test_bank_errors_rejects_dot_holder_and_name():
    _, errors = bank_errors({"iban": VALID_IBAN, "bic": "", "bank_holder": ".", "bank_name": "-"})
    assert set(errors) == {"bank_holder", "bank_name"}
    _, errors = bank_errors({"iban": VALID_IBAN, "bic": "", "bank_holder": "", "bank_name": ""})
    assert errors == {}


def test_customer_problems():
    ok = Customer(name="Erika", street="Weg 1", zip_code="12345", city="Stadt", country="Deutschland")
    assert customer_problems(ok) == []
    bad = Customer(name="Erika", street=".", zip_code="1", city="Stadt", country="Deutschland")
    assert len(customer_problems(bad)) == 2


# ---- routes -----------------------------------------------------------------------------------


def test_setup_rejects_placeholder_dot(client, setup_payload):
    token = get_csrf(client, "/setup")
    r = client.post(
        "/setup", data={**setup_payload, "street": ".", "csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 422
    assert "Straße richtig angeben" in r.text


def test_setup_rejects_bad_iban_and_zip(client, setup_payload):
    token = get_csrf(client, "/setup")
    r = client.post(
        "/setup",
        data={**setup_payload, "iban": "DE89370400440532013001", "zip_code": "12", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 422
    assert "Prüfziffer" in r.text and "5 Ziffern" in r.text


def test_setup_stores_iban_compact(client, setup_payload):
    token = get_csrf(client, "/setup")
    r = client.post(
        "/setup",
        data={**setup_payload, "iban": "de89 3704 0044 0532 0130 00", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        assert get_settings(db).iban == VALID_IBAN


def test_settings_rejects_bad_iban(auth_client):
    r = auth_client.post(
        "/einstellungen/bank",
        data={"bank_holder": "E", "iban": "DE89370400440532013001", "bic": "", "bank_name": "B"},
    )
    assert r.status_code == 422 and "Prüfziffer" in r.text
    with SessionLocal() as db:
        assert get_settings(db).iban == VALID_IBAN


def test_settings_bank_stores_compact_and_shows_grouped(auth_client):
    r = auth_client.post(
        "/einstellungen/bank",
        data={"bank_holder": "E", "iban": "at61 1904 3002 3457 3201", "bic": "gibaatwwxxx",
              "bank_name": "B"},
    )  # fmt: skip
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        s = get_settings(db)
        assert s.iban == "AT611904300234573201" and s.bic == "GIBAATWWXXX"
    assert 'value="AT61 1904 3002 3457 3201"' in auth_client.get("/einstellungen").text


def test_settings_company_rejects_dot(auth_client):
    r = auth_client.post(
        "/einstellungen/firma",
        data={"company_name": "Muster", "owner_name": "E", "street": ".", "zip_code": "12345",
              "city": "Stadt", "tax_number": "12/345/67890", "vat_id": "", "email": "",
              "phone": ""},
    )  # fmt: skip
    assert r.status_code == 422 and "Straße richtig angeben" in r.text


def test_customer_rejects_dot_street(auth_client):
    r = auth_client.post(
        "/kunden",
        data={"name": "Erika", "street": ".", "zip_code": "12345", "city": "Stadt",
              "country": "Deutschland"},
    )  # fmt: skip
    assert r.status_code == 422 and "Straße richtig angeben" in r.text


def test_customer_rejects_bad_zip_and_phone(auth_client):
    r = auth_client.post(
        "/kunden",
        data={"name": "Erika", "street": "Weg 1", "zip_code": "123", "city": "Stadt",
              "country": "", "phone": "abc"},
    )  # fmt: skip
    assert r.status_code == 422 and "5 Ziffern" in r.text and "Telefonnummer" in r.text


def test_legacy_invalid_customer_shows_hint_not_block(auth_client, make_draft):
    with SessionLocal() as db:
        cust = Customer(name="Altkunde", street=".", zip_code="1", city="Stadt")
        db.add(cust)
        db.commit()
        cid = cust.id
    assert "Angaben prüfen" in auth_client.get("/kunden").text
    iid = make_draft(customer_id=cid)
    r = auth_client.get(f"/rechnungen/{iid}")
    assert r.status_code == 200 and "Angaben prüfen" in r.text


# ---- finalizing -------------------------------------------------------------------------------


def test_finalize_blocked_by_legacy_dot_company_data(db, tmp_path):
    s = db.get(AppSettings, 1)
    s.street = "."
    db.commit()
    inv = _draft(db)
    with pytest.raises(InvoiceError, match="Firmendaten unvollständig"):
        _finalize(db, inv, tmp_path)
    db.expire_all()
    assert db.get(Invoice, inv.id).status == "draft"
    assert db.get(NumberCounter, 2026) is None


def test_storno_ignores_missing_iban(db, tmp_path):
    original = _finalize(db, _draft(db), tmp_path)
    s = db.get(AppSettings, 1)
    s.iban, s.street = "", "."
    db.commit()
    storno = cancel_invoice(db, original.id, TODAY, data_dir=tmp_path, render=Recorder(), now=NOW)
    assert storno.status == "closed"


def test_iban_more_sepa_countries():
    assert check_iban("GR16 0110 1250 0000 0001 2300 695") == "GR1601101250000000012300695"
    assert check_iban("HU42 1177 3016 1111 1018 0000 0000") == "HU42117730161111101800000000"


def test_pdf_prints_iban_grouped():
    from app.pdf import InvoiceDocument, render_invoice_html
    from decimal import Decimal

    doc = InvoiceDocument(
        kind="invoice", number="2026-001", invoice_date=TODAY, delivery_date=TODAY,
        due_date=TODAY, company={"company_name": "Muster", "iban": VALID_IBAN.lower()},
        customer={"name": "E"}, lines=[], shipping_name="", shipping_amount=Decimal("0"),
        total=Decimal("0"),
    )  # fmt: skip
    assert "IBAN: DE89 3704 0044 0532 0130 00" in render_invoice_html(doc, None)


def test_finalize_company_error_shows_settings_link_only_then(auth_client, make_draft):
    from tests.test_review_fixes import _customer_id
    from app.invoices import add_free_line

    auth_client.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer_id())
    with SessionLocal() as db:
        add_free_line(db, db.get(Invoice, iid), "Einrichtung", "pauschal", 1, __import__("decimal").Decimal("10"))
    ok_page = auth_client.get(f"/rechnungen/{iid}/finalisieren").text
    assert "Zu den Einstellungen" not in ok_page
    with SessionLocal() as db:
        get_settings(db).street = "."
        db.commit()
    r = auth_client.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": "10.00"})
    assert r.status_code == 422 and "Zu den Einstellungen" in r.text


def test_confirm_page_shows_company_problem_immediately(auth_client, make_draft):
    with SessionLocal() as db:
        get_settings(db).street = "."
        db.commit()
    iid = make_draft()
    r = auth_client.get(f"/rechnungen/{iid}/finalisieren")
    assert r.status_code == 200
    assert "Firmendaten unvollständig" in r.text and "Zu den Einstellungen" in r.text
    assert "Jetzt finalisieren" not in r.text


def test_confirm_page_with_good_company_data_offers_finalize(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.get(f"/rechnungen/{iid}/finalisieren")
    assert "Jetzt finalisieren" in r.text and "Zu den Einstellungen" not in r.text
