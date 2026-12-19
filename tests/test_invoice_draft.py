from datetime import datetime
from decimal import Decimal

import pytest

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.filaments import article_price
from app.invoices import (
    add_free_line,
    add_line_from_article,
    compute_line,
    create_draft,
    delete_line,
    draft_totals,
    update_line,
)
from app.models import (
    AppSettings,
    Article,
    Customer,
    FilamentSort,
    Invoice,
    InvoiceLine,
    ShippingMethod,
    allow_finalize,
)

D = Decimal
NOW = datetime(2026, 12, 17, 10, 0)


def _print_article(db, **over) -> Article:
    fil = db.query(FilamentSort).filter_by(source="local").first()
    if fil is None:
        fil = FilamentSort(key=sort_key("", "PLA Weiß", "", ""), source="local",
                           material="PLA Weiß", price_per_kg=D("20"))  # fmt: skip
        db.add(fil)
        db.flush()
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


def _fixed_article(db, price="10") -> Article:
    art = Article(kind="fixed", name="Muster-Service", unit="pauschal", fixed_price=D(price))
    db.add(art)
    db.commit()
    return art


def test_draft_line_uses_live_settings(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        line = add_line_from_article(db, inv, art, 2)
        assert (line.unit_price, line.line_total) == (None, None)
        before = compute_line(db, line, None).unit_price
        db.get(AppSettings, 1).profit = D("3.00")
        db.commit()
        after = compute_line(db, line, None).unit_price
        assert after > before
        db.refresh(line)
        assert (line.unit_price, line.line_total) == (None, None)  # never stored


def test_line_override_beats_article(auth_client):
    with SessionLocal() as db:
        art = _print_article(db, profit=D("0.5"))
        inv = create_draft(db, NOW)
        line = add_line_from_article(db, inv, art, 1)
        assert line.profit is None  # inherits
        art_price = article_price(db, art, None).unit_price
        assert compute_line(db, line, None).unit_price == art_price
        update_line(db, line, profit=D("2.0"))
        other = _print_article(db, name="Zweite Vase", profit=D("2.0"))
        assert compute_line(db, line, None).unit_price == article_price(db, other, None).unit_price
        assert compute_line(db, line, None).unit_price > art_price


def test_manual_price_on_line(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        line = add_line_from_article(db, inv, art, 3)
        update_line(db, line, manual_price=D("12.50"))
        result = compute_line(db, line, None)
        assert result.manual and result.unit_price == D("12.50")
        totals = draft_totals(db, inv, None)
        assert totals.lines[0].unit_price == D("12.50")
        assert totals.lines[0].line_total == D("37.50")


def test_rounding_off_on_line(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        line = add_line_from_article(db, inv, art, 1)
        rounded = compute_line(db, line, None).unit_price
        assert str(rounded).endswith(".99")
        update_line(db, line, rounding_enabled=False)
        plain = compute_line(db, line, None)
        assert plain.unit_price == plain.unit_price.quantize(D("0.01"))
        assert plain.unit_price != rounded and plain.unit_price <= rounded


def test_shipping_default_and_override(auth_client):
    with SessionLocal() as db:
        db.add_all([
            ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True),
            ShippingMethod(name="Abholung", price=D("0")),
        ])  # fmt: skip
        db.commit()
        inv = create_draft(db, NOW)
        assert inv.status == "draft" and inv.payment_days == 14
        assert (inv.shipping_name, inv.shipping_amount) == ("Päckchen", D("4.19"))
        assert inv.number is None and inv.invoice_date is None


def test_draft_without_default_shipping(auth_client):
    with SessionLocal() as db:
        inv = create_draft(db, NOW)
        assert (inv.shipping_name, inv.shipping_amount) == ("", D("0"))


def test_totals_with_shipping(auth_client):
    with SessionLocal() as db:
        db.add(ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True))
        db.commit()
        fixed = _fixed_article(db, "10")
        inv = create_draft(db, NOW)
        add_line_from_article(db, inv, fixed, 1)
        add_free_line(db, inv, "Beratung", "Stunde", 2, D("5.50"))
        totals = draft_totals(db, inv, None)
        assert [x.line_total for x in totals.lines] == [D("10.00"), D("11.00")]
        assert totals.shipping == D("4.19")
        assert totals.total == D("25.19")
        assert totals.profit == D("0")
        assert not totals.has_problems


def test_totals_profit_for_print_line(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        add_line_from_article(db, inv, art, 2)
        totals = draft_totals(db, inv, None)
        assert totals.profit > 0
        assert totals.profit == totals.lines[0].profit


def test_delete_line_renumbers(auth_client):
    with SessionLocal() as db:
        inv = create_draft(db, NOW)
        lines = [add_free_line(db, inv, f"Pos {i}", "Stück", 1, D("1")) for i in range(3)]
        assert [ln.position for ln in lines] == [1, 2, 3]
        delete_line(db, lines[0])
        rest = db.query(InvoiceLine).order_by(InvoiceLine.position).all()
        assert [(ln.description, ln.position) for ln in rest] == [("Pos 1", 1), ("Pos 2", 2)]


def test_print_line_without_article_is_flagged(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        line = add_line_from_article(db, inv, art, 1)
        db.delete(art)
        db.commit()
        db.refresh(line)
        assert line.article_id is None and line.description == "Muster-Vase"
        assert compute_line(db, line, None) is None
        totals = draft_totals(db, inv, None)
        assert totals.has_problems and totals.total == D("0")
        assert "Artikel gelöscht" in totals.lines[0].problem
        update_line(db, line, manual_price=D("9.99"))
        totals = draft_totals(db, inv, None)
        assert not totals.has_problems and totals.total == D("9.99")


# ---------------------------------------------------------------- routes


def _new_draft(client) -> int:
    """A stored draft. Since v2 "Neue Rechnung" creates no row by itself (the first customer
    or line does, see test_invoice_editor_v2.py), so the draft is created directly."""
    with SessionLocal() as db:
        return create_draft(db, NOW).id


def test_requires_login(client):
    assert client.get("/rechnungen", follow_redirects=False).status_code == 303
    assert client.get("/rechnungen/1", follow_redirects=False).status_code == 303


def test_create_edit_page_and_list(auth_client):
    iid = _new_draft(auth_client)
    page = auth_client.get(f"/rechnungen/{iid}")
    assert page.status_code == 200 and "Rechnungsentwurf" in page.text
    assert "Entwurf" in auth_client.get("/rechnungen").text


def test_add_lines_update_and_totals_partial(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        art_id = art.id
    iid = _new_draft(auth_client)
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/artikel",
        data={"article_id": str(art_id), "quantity": "2"}, follow_redirects=False,
    )
    assert r.status_code == 303
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/frei",
        data={"description": "Beratung", "unit": "Stunde", "quantity": "1", "unit_price": "12,50"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        lines = db.query(InvoiceLine).order_by(InvoiceLine.position).all()
        assert [ln.kind for ln in lines] == ["print", "free"]
        assert lines[1].manual_price == D("12.50")
        pid = lines[0].id
    page = auth_client.get(f"/rechnungen/{iid}")
    assert page.status_code == 200 and "Position 2" in page.text and f"line-{pid}-status" in page.text
    # live update: handpreis 10,00 x 3
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/{pid}",
        data={"description": "Muster-Vase", "quantity": "3", "manual_price": "10,00",
              "rounding_enabled": "1"},
    )
    assert r.status_code == 200, r.text
    assert "<html" not in r.text
    assert "30,00 €" in r.text and "42,50 €" in r.text  # line total and OOB total
    with SessionLocal() as db:
        line = db.get(InvoiceLine, pid)
        assert line.quantity == 3 and line.manual_price == D("10.00")
        assert line.unit_price is None and line.line_total is None
    # percent -> factor
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/{pid}",
        data={"description": "Muster-Vase", "quantity": "1", "profit": "50", "manual_price": ""},
    )
    assert r.status_code == 200
    with SessionLocal() as db:
        line = db.get(InvoiceLine, pid)
        assert line.profit == D("0.5") and line.manual_price is None
        assert line.rounding_enabled is False  # checkbox absent
    # invalid input: not saved, error shown
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/{pid}",
        data={"description": "Muster-Vase", "quantity": "0", "profit": "abc"},
    )
    assert r.status_code == 422 and "<html" not in r.text and "error" in r.text
    with SessionLocal() as db:
        assert db.get(InvoiceLine, pid).quantity == 1
    # delete a line
    r = auth_client.post(f"/rechnungen/{iid}/positionen/{pid}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert [ln.position for ln in db.query(InvoiceLine).all()] == [1]


def test_header_form_and_shipping_select(auth_client):
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann", street="Musterstraße 1", zip_code="12345", city="Musterstadt")
        ship = ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True)
        other = ShippingMethod(name="Paket", price=D("6.99"))
        db.add_all([cust, ship, other])
        db.commit()
        cid, oid = cust.id, other.id
    iid = _new_draft(auth_client)
    data = {"customer_id": str(cid), "delivery_date": "2026-12-10", "payment_days": "21",
            "shipping_method_id": str(oid), "shipping_amount": ""}
    r = auth_client.post(f"/rechnungen/{iid}/kopf", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert inv.customer_id == cid and inv.payment_days == 21
        assert str(inv.delivery_date) == "2026-12-10"
        assert (inv.shipping_name, inv.shipping_amount) == ("Paket", D("6.99"))
    # amount override + empty delivery date -> NULL
    data.update(delivery_date="", shipping_amount="3,50")
    assert auth_client.post(f"/rechnungen/{iid}/kopf", data=data, follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert inv.delivery_date is None and inv.shipping_amount == D("3.50")
        assert inv.shipping_name == "Paket"


def test_delete_draft(auth_client):
    iid = _new_draft(auth_client)
    auth_client.post(
        f"/rechnungen/{iid}/positionen/frei",
        data={"description": "X", "unit": "Stück", "quantity": "1", "unit_price": "1"},
    )
    assert auth_client.get(f"/rechnungen/{iid}/loeschen").status_code == 200
    r = auth_client.post(f"/rechnungen/{iid}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Invoice).count() == 0 and db.query(InvoiceLine).count() == 0
    assert auth_client.get(f"/rechnungen/{iid}", follow_redirects=False).status_code == 404


def test_finalized_invoice_is_not_editable_here(auth_client):
    with SessionLocal() as db, allow_finalize(db):  # sanctioned like finalizing
        inv = Invoice(status="open", number="2026-001", year=2026, seq=1)
        db.add(inv)
        db.commit()
        iid = inv.id
    view = auth_client.get(f"/rechnungen/{iid}", follow_redirects=False)
    assert view.status_code == 200  # read-only view
    assert "/kopf" not in view.text and "/positionen" not in view.text
    r = auth_client.post(f"/rechnungen/{iid}/kopf", data={"payment_days": "5"}, follow_redirects=False)
    assert r.status_code in (404, 409)
    assert auth_client.post(f"/rechnungen/{iid}/loeschen", follow_redirects=False).status_code in (404, 409)


@pytest.mark.parametrize("bad", ["abc", "-1", "0", "99999999999999999999", "1e3", "", " "])
def test_nonsense_values_never_500(auth_client, bad):
    iid = _new_draft(auth_client)
    with SessionLocal() as db:
        art = _fixed_article(db)
        art_id = art.id
    add_free = auth_client.post(
        f"/rechnungen/{iid}/positionen/frei",
        data={"description": "X", "unit": "Stück", "quantity": bad, "unit_price": bad},
    )
    assert add_free.status_code in (303, 422)
    add_art = auth_client.post(
        f"/rechnungen/{iid}/positionen/artikel", data={"article_id": bad, "quantity": bad}
    )
    assert add_art.status_code in (303, 422)
    ok = auth_client.post(
        f"/rechnungen/{iid}/positionen/artikel", data={"article_id": str(art_id), "quantity": "1"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    with SessionLocal() as db:
        lid = db.query(InvoiceLine).order_by(InvoiceLine.id.desc()).first().id
    upd = auth_client.post(
        f"/rechnungen/{iid}/positionen/{lid}",
        data={"description": "X", "quantity": bad, "wear": bad, "profit": bad, "discount": bad,
              "consumables": bad, "manual_price": bad},
    )
    assert upd.status_code in (200, 422)
    head = auth_client.post(
        f"/rechnungen/{iid}/kopf",
        data={"customer_id": bad, "delivery_date": bad, "payment_days": bad,
              "shipping_method_id": bad, "shipping_amount": bad},
    )
    assert head.status_code in (303, 422)


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "99999999999999999999", "1.5"])
def test_nonsense_path_ids(auth_client, bad):
    for path in (
        f"/rechnungen/{bad}", f"/rechnungen/{bad}/kopf", f"/rechnungen/{bad}/loeschen",
        f"/rechnungen/{bad}/positionen/artikel", f"/rechnungen/{bad}/positionen/frei",
        f"/rechnungen/1/positionen/{bad}", f"/rechnungen/1/positionen/{bad}/loeschen",
    ):
        r = auth_client.post(path, data={}, follow_redirects=False)
        assert r.status_code in (404, 405, 422), (path, r.status_code)
    assert auth_client.get(f"/rechnungen/{bad}", follow_redirects=False).status_code in (404, 422)


def test_bad_customer_and_article_ids_rejected(auth_client):
    iid = _new_draft(auth_client)
    r = auth_client.post(f"/rechnungen/{iid}/kopf", data={"customer_id": "999", "payment_days": "14"})
    assert r.status_code == 422
    r = auth_client.post(
        f"/rechnungen/{iid}/positionen/artikel", data={"article_id": "999", "quantity": "1"}
    )
    assert r.status_code == 422


def test_switching_shipping_method_uses_new_price_despite_prefilled_amount(auth_client):
    with SessionLocal() as db:
        db.add_all([
            ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True),
            ShippingMethod(name="Paket", price=D("6.99")),
        ])  # fmt: skip
        db.commit()
        other = db.query(ShippingMethod).filter_by(name="Paket").one().id
    iid = _new_draft(auth_client)
    page = auth_client.get(f"/rechnungen/{iid}").text
    assert 'name="shipping_amount"' in page and 'value="4,19"' in page
    data = {"payment_days": "14", "shipping_method_id": str(other), "shipping_amount": "4,19"}
    assert auth_client.post(f"/rechnungen/{iid}/kopf", data=data, follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert (inv.shipping_name, inv.shipping_amount) == ("Paket", D("6.99"))
    # same method, changed amount = override
    data["shipping_amount"] = "5"
    auth_client.post(f"/rechnungen/{iid}/kopf", data=data, follow_redirects=False)
    with SessionLocal() as db:
        assert db.get(Invoice, iid).shipping_amount == D("5.00")


def test_no_literal_powershell_escape_in_pages(auth_client):
    for path in ("/rechnungen", f"/rechnungen/{_new_draft(auth_client)}"):
        text = auth_client.get(path).text
        assert "`n" not in text and "htmx-config" in text


def test_print_line_with_article_turned_fixed_has_accurate_hint(auth_client):
    with SessionLocal() as db:
        art = _print_article(db)
        inv = create_draft(db, NOW)
        add_line_from_article(db, inv, art, 1)
        art.kind = "fixed"
        db.commit()
        totals = draft_totals(db, inv, None)
        assert "kein Druckprodukt" in totals.lines[0].problem


def test_line_update_on_missing_or_final_gives_error_partial(auth_client):
    iid = _new_draft(auth_client)
    r = auth_client.post(f"/rechnungen/{iid}/positionen/999", data={"quantity": "1"})
    assert r.status_code == 404 and "<p class=\"error\"" in r.text and "<html" not in r.text
    with SessionLocal() as db:
        line = add_free_line(db, db.get(Invoice, iid), "X", "Stück", 1, D("1"))
        lid = line.id
        with allow_finalize(db):
            db.get(Invoice, iid).status = "open"
            db.commit()
    r = auth_client.post(f"/rechnungen/{iid}/positionen/{lid}", data={"description": "X", "quantity": "1"})
    assert r.status_code == 409 and "kein Entwurf" in r.text