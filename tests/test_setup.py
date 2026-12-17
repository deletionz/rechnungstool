from app.csrf import session_csrf_token
from app.db import SessionLocal
from app.models import AppSettings, User
from app.settings_service import get_settings
from tests.conftest import get_csrf


def test_fresh_install_redirects_to_setup(client):
    for path in ("/", "/login", "/rechnungen"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code in (302, 303, 307)
        assert r.headers["location"] == "/setup"
    assert client.get("/healthz").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/setup").status_code == 200


def test_setup_creates_user_and_locks_setup(client, setup_payload):
    token = get_csrf(client, "/setup")
    r = client.post("/setup", data={**setup_payload, "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    assert "rt_session" in r.headers["set-cookie"]

    with SessionLocal() as db:
        user = db.query(User).one()
        assert user.username == "erika"
        assert user.password_hash.startswith("$argon2")
        s = db.get(AppSettings, 1)
        assert s.setup_complete is True
        assert s.company_name == "Muster 3D-Druck"
        assert s.start_seq == 1 and s.start_year is not None
        assert str(s.hourly_rate) == "15" and str(s.consumables) == "0.20"

    r = client.get("/setup", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == "/"
    # logged in right after setup
    assert client.get("/", follow_redirects=False).status_code == 200
    # a second setup attempt must not create another user
    token = client.headers.get("X-CSRF-Token") or session_csrf_token(client.cookies.get("rt_session"))
    r = client.post("/setup", data={**setup_payload, "username": "zweiter", "csrf_token": token},
                    follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(User).count() == 1


def test_setup_requires_tax_number_or_vat_id(client, setup_payload):
    token = get_csrf(client, "/setup")
    data = {**setup_payload, "tax_number": "", "vat_id": "", "csrf_token": token}
    r = client.post("/setup", data=data, follow_redirects=False)
    assert r.status_code == 422
    assert "Steuernummer" in r.text
    with SessionLocal() as db:
        assert db.query(User).count() == 0
    # VAT id alone is enough
    data["vat_id"] = "DE123456789"
    assert client.post("/setup", data=data, follow_redirects=False).status_code == 303


def test_setup_validation_errors_never_500(client, setup_payload):
    token = get_csrf(client, "/setup")
    bad_cases = [
        {"password2": "anders-anders-1"},
        {"password": "kurz", "password2": "kurz"},
        {"hourly_rate": "abc"},
        {"consumables": ""},
        {"start_seq": "0"},
        {"start_seq": "1,5"},
        {"start_seq": "x"},
        {"company_name": " "},
        {"username": ""},
    ]
    for override in bad_cases:
        r = client.post("/setup", data={**setup_payload, **override, "csrf_token": token},
                        follow_redirects=False)
        assert r.status_code == 422, override
    with SessionLocal() as db:
        assert db.query(User).count() == 0


def test_get_settings_creates_row_with_defaults(client):
    with SessionLocal() as db:
        s = get_settings(db)
        assert s.id == 1
        assert s.setup_complete is False
        assert str(s.kwh_price) == "0.41"
        assert get_settings(db).id == 1
        assert db.query(AppSettings).count() == 1


def test_claim_setup_is_atomic(client):
    from app.routes.setup import claim_setup

    with SessionLocal() as db1, SessionLocal() as db2:
        get_settings(db1)
        assert claim_setup(db1) is True
        db1.commit()
        assert claim_setup(db2) is False


def test_parallel_setup_creates_one_user(client, setup_payload):
    import threading

    from fastapi.testclient import TestClient

    clients = [TestClient(client.app) for _ in range(3)]
    tokens = [get_csrf(c, "/setup") for c in clients]
    barrier = threading.Barrier(3)
    results = []

    def go(c, token, name):
        barrier.wait()
        r = c.post("/setup", data={**setup_payload, "username": name, "csrf_token": token},
                   follow_redirects=False)
        results.append(r.status_code)

    threads = [threading.Thread(target=go, args=(c, t, f"user{i}"))
               for i, (c, t) in enumerate(zip(clients, tokens))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [303, 303, 303]
    with SessionLocal() as db:
        assert db.query(User).count() == 1
