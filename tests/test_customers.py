from app.db import SessionLocal
from app.models import Customer, Invoice
from app.settings_service import get_settings
from app.snapshot import build_company_snapshot, build_customer_snapshot

VALID = {
    "company": "Beispiel GmbH",
    "name": "Erika Mustermann",
    "street": "Musterweg 2",
    "zip_code": "54321",
    "city": "Beispielstadt",
    "country": "Deutschland",
    "email": "kunde@example.com",
    "phone": "0123 456",
}


def _create(client, **over):
    return client.post("/kunden", data={**VALID, **over}, follow_redirects=False)


def _first_customer() -> Customer | None:
    with SessionLocal() as db:
        return db.query(Customer).order_by(Customer.id).first()


def test_requires_login(client):
    assert client.get("/kunden", follow_redirects=False).status_code == 303


def test_crud_customer(auth_client):
    r = _create(auth_client)
    assert r.status_code == 303
    c = _first_customer()
    assert c.name == "Erika Mustermann" and c.company == "Beispiel GmbH"
    assert "Beispielstadt" in auth_client.get("/kunden").text

    r = auth_client.post(f"/kunden/{c.id}", data={**VALID, "city": "Neustadt"},
                         follow_redirects=False)
    assert r.status_code == 303
    assert _first_customer().city == "Neustadt"
    assert auth_client.get(f"/kunden/{c.id}").status_code == 200

    assert "Wirklich löschen" in auth_client.get(f"/kunden/{c.id}/loeschen").text
    r = auth_client.post(f"/kunden/{c.id}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    assert _first_customer() is None


def test_search(auth_client):
    _create(auth_client)
    _create(auth_client, company="", name="Max Muster", city="Anderswo")
    text = auth_client.get("/kunden?q=beispielSTADT").text
    assert "Beispielstadt" in text and "Anderswo" not in text
    text = auth_client.get("/kunden?q=max").text
    assert "Anderswo" in text and "Beispielstadt" not in text


def test_validation_422_keeps_values(auth_client):
    r = _create(auth_client, name="", email="kein-email", city="Ortsname")
    assert r.status_code == 422
    assert "Ortsname" in r.text and "kein-email" in r.text
    assert _first_customer() is None
    r = auth_client.post("/kunden/999", data=VALID)
    assert r.status_code == 404


def test_edit_invalid_422(auth_client):
    _create(auth_client)
    c = _first_customer()
    r = auth_client.post(f"/kunden/{c.id}", data={**VALID, "street": ""})
    assert r.status_code == 422
    assert _first_customer().street == "Musterweg 2"


def test_delete_customer_used_in_draft_clears_reference(auth_client, make_draft):
    _create(auth_client)
    c = _first_customer()
    draft_id = make_draft(customer_id=c.id)
    r = auth_client.post(f"/kunden/{c.id}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        inv = db.get(Invoice, draft_id)
        assert inv is not None and inv.customer_id is None
        assert db.get(Customer, c.id) is None


def test_customer_snapshot_keys():
    c = Customer(company=None, name="Erika Mustermann", street="Musterweg 2",
                 zip_code="54321", city="Beispielstadt", country="Deutschland",
                 email=None, phone=None)
    snap = build_customer_snapshot(c)
    assert set(snap) == {"company", "name", "street", "zip_code", "city", "country",
                         "email", "phone"}
    assert snap["name"] == "Erika Mustermann" and snap["company"] is None


def test_company_snapshot(auth_client):
    with SessionLocal() as db:
        snap = build_company_snapshot(get_settings(db), "/data/x/logo.png")
        snap_none = build_company_snapshot(get_settings(db))
    expected = {"company_name", "owner_name", "street", "zip_code", "city", "tax_number",
                "vat_id", "email", "phone", "bank_holder", "iban", "bic", "bank_name",
                "logo_path"}
    assert set(snap) == expected
    assert snap["company_name"] == "Muster 3D-Druck" and snap["logo_path"] == "/data/x/logo.png"
    assert snap_none["logo_path"] is None
