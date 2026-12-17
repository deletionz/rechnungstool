from datetime import datetime, timedelta

import pytest

from app.auth import LoginLocked, hash_password, login, verify_password
from app.cli import reset_password
from app.csrf import session_csrf_token
from app.db import SessionLocal
from app.models import LoginSession, User
from tests.conftest import TEST_PASSWORD, TEST_USERNAME, get_csrf


def test_hash_and_verify_password():
    h = hash_password("geheimes-passwort-1")
    assert h != "geheimes-passwort-1"
    assert verify_password(h, "geheimes-passwort-1")
    assert not verify_password(h, "falsch")
    assert not verify_password("kein-hash", "x")


def test_login_returns_token_and_stores_only_hash(auth_client):
    now = datetime(2027, 1, 1, 12, 0)
    with SessionLocal() as db:
        token = login(db, TEST_USERNAME, TEST_PASSWORD, now)
        assert token
        hashes = [s.token_hash for s in db.query(LoginSession).all()]
        assert token not in hashes
        assert len(hashes) == 2  # one from setup, one from this login


def test_login_wrong_password_five_times_locks(auth_client):
    now = datetime(2027, 1, 1, 12, 0)
    with SessionLocal() as db:
        for _ in range(5):
            assert login(db, TEST_USERNAME, "falsch-falsch-1", now) is None
        with pytest.raises(LoginLocked):
            login(db, TEST_USERNAME, TEST_PASSWORD, now)
        with pytest.raises(LoginLocked):
            login(db, TEST_USERNAME, TEST_PASSWORD, now + timedelta(minutes=4, seconds=59))
        assert login(db, TEST_USERNAME, TEST_PASSWORD, now + timedelta(minutes=5)) is not None
        assert db.query(User).one().failed_attempts == 0


def test_login_unknown_user_returns_none(auth_client):
    with SessionLocal() as db:
        assert login(db, "gibtsnicht", "irgendwas-12345", datetime(2027, 1, 1)) is None


def test_login_form_flow(auth_client):
    auth_client.post("/logout", follow_redirects=False)
    del auth_client.headers["X-CSRF-Token"]  # session token is gone with the session
    assert auth_client.get("/", follow_redirects=False).headers["location"] == "/login"
    token = get_csrf(auth_client)
    r = auth_client.post("/login", data={"username": TEST_USERNAME, "password": "falsch-falsch-1",
                                         "csrf_token": token})
    assert r.status_code == 200 and "falsch" in r.text.lower()
    r = auth_client.post("/login", data={"username": TEST_USERNAME, "password": TEST_PASSWORD,
                                         "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=2592000" in cookie
    assert auth_client.get("/", follow_redirects=False).status_code == 200


def test_session_cookie_secure_only_on_https(auth_client):
    auth_client.post("/logout", follow_redirects=False)
    del auth_client.headers["X-CSRF-Token"]
    token = get_csrf(auth_client)
    data = {"username": TEST_USERNAME, "password": TEST_PASSWORD, "csrf_token": token}
    r = auth_client.post("/login", data=data, follow_redirects=False)
    assert "secure" not in r.headers["set-cookie"].lower()
    auth_client.cookies.delete("rt_session")
    r = auth_client.post("/login", data=data, follow_redirects=False,
                         headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_post_without_csrf_is_403(client):
    client.get("/setup")  # a cookie exists, but no token is submitted
    assert client.post("/setup", data={"username": "x"}).status_code == 403


def test_login_post_without_csrf_is_403(auth_client):
    client = auth_client
    del client.headers["X-CSRF-Token"]
    assert client.post("/login", data={"username": "x", "password": "y"}).status_code == 403
    r = client.post("/login", data={"username": "x", "password": "y", "csrf_token": "falsch"})
    assert r.status_code == 403
    # a matching rt_csrf cookie + header is NOT enough while a session exists
    r = client.post("/login", data={"username": "x", "password": "y"},
                    headers={"X-CSRF-Token": client.cookies.get("rt_csrf")})
    assert r.status_code == 403
    token = session_csrf_token(client.cookies.get("rt_session"))
    r = client.post("/login", data={"username": "x", "password": "y"},
                    headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert r.status_code != 403


def test_post_without_csrf_cookie_is_403(auth_client):
    auth_client.cookies.delete("rt_csrf")
    auth_client.headers["X-CSRF-Token"] = "egal"
    assert auth_client.post("/logout").status_code == 403


def test_logout_invalidates_session(auth_client):
    session_cookie = auth_client.cookies.get("rt_session")
    assert auth_client.get("/", follow_redirects=False).status_code == 200
    r = auth_client.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    with SessionLocal() as db:
        assert db.query(LoginSession).count() == 0
    # replaying the old cookie no longer works
    auth_client.cookies.set("rt_session", session_cookie)
    assert auth_client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_expired_session_is_rejected(auth_client):
    with SessionLocal() as db:
        s = db.query(LoginSession).one()
        s.expires_at = datetime(2000, 1, 1)
        db.commit()
    assert auth_client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_reset_password_cli(auth_client):
    old_cookie = auth_client.cookies.get("rt_session")
    with SessionLocal() as db:
        reset_password(db, TEST_USERNAME, "neues-passwort-123")
        assert db.query(LoginSession).count() == 0
        assert login(db, TEST_USERNAME, TEST_PASSWORD, datetime(2027, 1, 1)) is None
        assert login(db, TEST_USERNAME, "neues-passwort-123", datetime(2027, 1, 1)) is not None
        with pytest.raises(ValueError):
            reset_password(db, TEST_USERNAME, "kurz")
        with pytest.raises(ValueError):
            reset_password(db, "gibtsnicht", "neues-passwort-123")
    auth_client.cookies.set("rt_session", old_cookie)
    assert auth_client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_csrf_token_is_bound_to_session(auth_client):
    c = auth_client
    cookie_token = c.cookies.get("rt_csrf")
    good = session_csrf_token(c.cookies.get("rt_session"))
    assert good != cookie_token
    # forged double-submit (cookie tossed by a sibling subdomain): 403
    r = c.post("/logout", headers={"X-CSRF-Token": cookie_token}, follow_redirects=False)
    assert r.status_code == 403
    c.cookies.set("rt_csrf", "A" * 43, domain="testserver.local")
    r = c.post("/logout", headers={"X-CSRF-Token": "A" * 43}, follow_redirects=False)
    assert r.status_code == 403
    # a form token from the page matches the session token
    assert good in c.get("/").text
    # token from the old session is useless after re-login
    r = c.post("/logout", headers={"X-CSRF-Token": good}, follow_redirects=False)
    assert r.status_code == 303
    del c.headers["X-CSRF-Token"]
    token = get_csrf(c)
    c.post("/login", data={"username": TEST_USERNAME, "password": TEST_PASSWORD,
                           "csrf_token": token}, follow_redirects=False)
    new = session_csrf_token(c.cookies.get("rt_session"))
    assert new != good
    assert c.post("/logout", headers={"X-CSRF-Token": good}).status_code == 403
    assert c.post("/logout", headers={"X-CSRF-Token": new}, follow_redirects=False).status_code == 303


def test_login_works_with_stale_session_cookie(auth_client):
    c = auth_client
    with SessionLocal() as db:
        db.query(LoginSession).delete()
        db.commit()
    token = get_csrf(c)
    r = c.post("/login", data={"username": TEST_USERNAME, "password": TEST_PASSWORD,
                               "csrf_token": token}, headers={"X-CSRF-Token": ""},
               follow_redirects=False)
    assert r.status_code == 303


def test_malformed_csrf_cookie_is_replaced_and_not_reflected(client):
    evil = "x'onload=alert(1) y"
    r = client.get("/setup", headers={"Cookie": f"rt_csrf={evil}"})
    assert evil not in r.text and "onload" not in r.text
    assert "rt_csrf=" in r.headers["set-cookie"]
    import re
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", client.cookies.get("rt_csrf"))
    assert f'"X-CSRF-Token": "{client.cookies.get("rt_csrf")}"' in r.text


def test_parallel_failed_logins_all_count(auth_client):
    import threading

    barrier = threading.Barrier(4)
    now = datetime(2027, 1, 1, 12, 0)

    def attempt():
        with SessionLocal() as db:
            barrier.wait()
            login(db, TEST_USERNAME, "falsch-falsch-1", now)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with SessionLocal() as db:
        assert db.query(User).one().failed_attempts == 4
