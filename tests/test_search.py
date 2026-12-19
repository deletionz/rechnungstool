"""Umlaut-safe search (round 2, Task 7) and the live-search partials of every list."""

from decimal import Decimal

import pytest

from app.db import SessionLocal
from app.models import Accessory, Article, Customer, FilamentSort
from app.search import matches

HX = {"HX-Request": "true"}


def test_matches_umlauts():
    assert matches("mül", "Müller")
    assert matches("muel", "Müller")
    assert matches("MÜLLER", "müller")
    assert matches("mueller", "Müller")
    assert matches("strasse", "Hauptstraße")
    assert matches("straße", "Hauptstrasse")
    assert not matches("meier", "Müller")


def test_matches_all_words_in_any_field_and_empty_query():
    assert matches("anna berlin", "Anna Schmidt", None, "Berlin")
    assert not matches("anna hamburg", "Anna Schmidt", None, "Berlin")
    assert matches("", "x") and matches("   ", None)
    assert not matches("x", None, "")


# ---- helpers -------------------------------------------------------------------------


def _customers():
    with SessionLocal() as db:
        db.add_all([
            Customer(company="Müller GmbH", name="Anna Müller", street="a", zip_code="1", city="Köln"),
            Customer(company=None, name="Bernd Schmidt", street="b", zip_code="2", city="Ulm"),
        ])
        db.commit()


def _is_partial(text: str) -> bool:
    return "<html" not in text and "<body" not in text


# ---- customers -----------------------------------------------------------------------


def test_customer_live_search_partial(auth_client):
    _customers()
    r = auth_client.get("/kunden?q=muel", headers=HX)
    assert r.status_code == 200 and _is_partial(r.text)
    assert "Müller GmbH" in r.text and "Bernd Schmidt" not in r.text
    assert "HX-Request" in r.headers.get("vary", "")


def test_search_without_js_full_page(auth_client):
    _customers()
    r = auth_client.get("/kunden?q=muel")
    assert "<html" in r.text and "Müller GmbH" in r.text and "Bernd Schmidt" not in r.text
    # the search field carries the live-search attributes and a working GET fallback
    assert 'hx-get="/kunden"' in r.text and 'hx-push-url="true"' in r.text
    assert 'hx-trigger="input changed delay:250ms, search"' in r.text
    assert 'method="get" action="/kunden"' in r.text


def test_history_restore_request_gets_full_page(auth_client):
    _customers()
    r = auth_client.get("/kunden?q=muel", headers={**HX, "HX-History-Restore-Request": "true"})
    assert "<html" in r.text


def test_search_query_is_bounded(auth_client):
    _customers()
    r = auth_client.get("/kunden?q=" + "a" * 5000)
    assert r.status_code == 200
    assert 'value="' + "a" * 100 + '"' in r.text and "a" * 101 not in r.text


def test_customer_search_by_umlaut_city(auth_client):
    _customers()
    assert "Anna Müller" in auth_client.get("/kunden?q=koeln", headers=HX).text


# ---- articles / accessories / filament / invoices -----------------------------------


def test_article_live_search_partial(auth_client):
    with SessionLocal() as db:
        db.add_all([
            Article(name="Schlüsselanhänger", kind="fixed", unit="Stück", fixed_price=Decimal("3.50")),
            Article(name="Vase", kind="fixed", unit="Stück", fixed_price=Decimal("9.00")),
        ])
        db.commit()
    r = auth_client.get("/artikel?q=schluessel", headers=HX)
    assert _is_partial(r.text) and "Schlüsselanhänger" in r.text and "Vase" not in r.text
    full = auth_client.get("/artikel?q=vase").text
    assert "<html" in full and "Vase" in full and "Schlüsselanhänger" not in full
    assert 'hx-get="/artikel"' in full


def test_accessory_live_search_partial(auth_client):
    with SessionLocal() as db:
        db.add_all([
            Accessory(name="Schraube M3", unit_cost=Decimal("0.05"), min_stock=0, stock=5),
            Accessory(name="Magnet", unit_cost=Decimal("0.10"), min_stock=0, stock=5),
        ])
        db.commit()
    r = auth_client.get("/zubehoer?q=magn", headers=HX)
    assert _is_partial(r.text) and "Magnet" in r.text and "Schraube" not in r.text
    assert 'hx-get="/zubehoer"' in auth_client.get("/zubehoer").text


def test_filament_live_search_partial(auth_client):
    with SessionLocal() as db:
        for brand, color in (("Musterfila", "Weiß"), ("Beispielplast", "Rot")):
            db.add(FilamentSort(key=f"local|{brand}", source="local", brand=brand, material="PLA",
                                subtype="", color=color, price_per_kg=Decimal("20")))
        db.commit()
    r = auth_client.get("/filament?q=weiss", headers=HX)
    assert _is_partial(r.text) and "Musterfila" in r.text and "Beispielplast" not in r.text
    assert 'hx-get="/filament"' in auth_client.get("/filament").text


@pytest.fixture
def two_invoices(auth_client, make_draft):
    _customers()
    with SessionLocal() as db:
        ids = [c.id for c in db.query(Customer).order_by(Customer.id)]
    make_draft(ids[0])
    make_draft(ids[1])


def test_invoice_live_search_partial_and_filters(auth_client, two_invoices):
    r = auth_client.get("/rechnungen?q=muel", headers=HX)
    assert _is_partial(r.text) and "Müller" in r.text and "Schmidt" not in r.text
    # combines with the status filter; a non-matching status leaves nothing
    assert "Müller" in auth_client.get("/rechnungen?q=muel&status=entwurf", headers=HX).text
    assert "Müller" not in auth_client.get("/rechnungen?q=muel&status=offen", headers=HX).text
    full = auth_client.get("/rechnungen?q=muel&status=entwurf").text
    assert "<html" in full and 'hx-get="/rechnungen"' in full and 'hx-push-url="true"' in full


def test_draft_status_is_labelled_entwurf_not_raw(auth_client, two_invoices):
    text = auth_client.get("/rechnungen").text
    assert "pill-draft" in text and ">Entwurf<" in text and ">draft<" not in text
