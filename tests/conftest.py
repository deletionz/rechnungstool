import contextlib
import io
import os

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.csrf import session_csrf_token
from app.main import create_app

TEST_USERNAME = "erika"
TEST_PASSWORD = "geheimes-passwort-1"


@pytest.fixture(autouse=True)
def _fresh_bambuddy_caches():
    """The Bambuddy catalog and media-token caches live in the process: reset them per test."""
    from app.bambuddy import reset_runtime_state
    from app.filaments import clear_catalog_cache

    clear_catalog_cache()
    reset_runtime_state()
    yield
    clear_catalog_cache()
    reset_runtime_state()


@pytest.fixture
def config(tmp_path):
    return Config(data_dir=tmp_path, tz="Europe/Berlin")


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def get_csrf(client: TestClient, path: str = "/login") -> str:
    """Fetch a page so the CSRF cookie is set; return the token."""
    client.get(path)
    return client.cookies.get("rt_csrf")


@pytest.fixture
def setup_payload() -> dict[str, str]:
    """Valid form data for POST /setup (fictional data only)."""
    return {
        "username": TEST_USERNAME,
        "password": TEST_PASSWORD,
        "password2": TEST_PASSWORD,
        "company_name": "Muster 3D-Druck",
        "owner_name": "Erika Mustermann",
        "street": "MusterstraÃŸe 1",
        "zip_code": "12345",
        "city": "Musterstadt",
        "tax_number": "12/345/67890",
        "vat_id": "",
        "email": "erika@example.com",
        "phone": "",
        "bank_holder": "Erika Mustermann",
        "iban": "DE89 3704 0044 0532 0130 00",
        "bic": "",
        "bank_name": "Musterbank",
        "start_seq": "1",
        "hourly_rate": "15",
        "consumables": "0,20",
    }


@pytest.fixture
def file_db(tmp_path):
    """Migrated SQLite file under tmp_path with the settings row; returns the db path.

    `SessionLocal` is bound to it, so several sessions/threads can use the same file.
    """
    from app.db import SessionLocal, init_engine, run_migrations
    from app.models import AppSettings

    db_path = tmp_path / "test.sqlite3"
    run_migrations(db_path)
    engine = init_engine(db_path)
    with SessionLocal() as s:
        s.add(  # finalizing needs valid company data (invented values)
            AppSettings(
                id=1, company_name="Muster 3D-Druck", owner_name="Erika Mustermann",
                street="Musterstraße 1", zip_code="12345", city="Musterstadt",
                tax_number="12/345/67890", iban="DE89370400440532013000",
            )
        )
        s.commit()
    yield db_path
    engine.dispose()


@pytest.fixture
def db(file_db):
    """A session on the migrated test database (see `file_db`)."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        yield session


@pytest.fixture
def make_draft(client):
    """Factory creating a draft invoice directly through the models.

    Signature: ``make_draft(customer_id=None, **fields) -> int`` (the new invoice id).
    Defaults: kind="invoice", status="draft". Extra keyword args are set on the Invoice.
    Depends on `client` (app lifespan initialises the DB engine); use together with `auth_client`.
    """
    from app.db import SessionLocal
    from app.models import Invoice

    def _make(customer_id: int | None = None, **fields) -> int:
        with SessionLocal() as db:
            inv = Invoice(kind="invoice", status="draft", customer_id=customer_id, **fields)
            db.add(inv)
            db.commit()
            return inv.id

    return _make


@pytest.fixture
def auth_client(client, setup_payload):
    """TestClient with a completed first-time setup and a logged-in session.

    The session-derived CSRF token is preset as default header `X-CSRF-Token`, so later tests
    can POST without adding a token. Username/password: TEST_USERNAME /
    TEST_PASSWORD from this module.
    """
    token = get_csrf(client, "/setup")
    r = client.post("/setup", data={**setup_payload, "csrf_token": token},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    client.headers["X-CSRF-Token"] = session_csrf_token(client.cookies.get("rt_session"))
    return client


_WEASYPRINT_OK: bool | None = None


def _weasyprint_works() -> bool:
    """Detect once whether WeasyPrint (and its Pango libraries) can really render."""
    global _WEASYPRINT_OK
    if _WEASYPRINT_OK is None:
        try:
            with contextlib.redirect_stderr(io.StringIO()):  # WeasyPrint prints a long hint
                import weasyprint

                weasyprint.HTML(string="<p>x</p>").write_pdf()
            _WEASYPRINT_OK = True
        except Exception:
            _WEASYPRINT_OK = False
    return _WEASYPRINT_OK


def weasyprint_skip_allowed(environ=None) -> bool:
    """Skipping PDF tests is only OK locally; with CI set (GitHub Actions) they must run and fail."""
    environ = os.environ if environ is None else environ
    return not environ.get("CI")


def pytest_collection_modifyitems(config, items):
    """Skip tests marked `requires_weasyprint` where WeasyPrint cannot render."""
    marked = [i for i in items if i.get_closest_marker("requires_weasyprint")]
    if marked and weasyprint_skip_allowed() and not _weasyprint_works():
        skip = pytest.mark.skip(reason="WeasyPrint/Pango nicht verfügbar – läuft in Docker/CI")
        for item in marked:
            item.add_marker(skip)