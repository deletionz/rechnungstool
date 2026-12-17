import json
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from sqlalchemy import select

from app.bambuddy import BambuddyClient
from app.db import SessionLocal
from app.filaments import article_price
from app.invoices import add_line_from_article, draft_totals
from app.models import (
    AppSettings,
    Article,
    Customer,
    Invoice,
    InvoiceLine,
    LocalFilament,
    allow_finalize,
)
from app.numbers import format_eur
from app.settings_service import get_settings

D = Decimal
BASE = "http://bambuddy.test:8000"
KEY = "bb_secretkey_abcd1234"
FIXTURES = Path(__file__).parent / "fixtures" / "bambuddy"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
HASH = "hash-vase-0001"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def mock():
    with respx.mock(base_url=BASE, assert_all_called=False) as m:
        yield m


@pytest.fixture
def configured(auth_client):
    with SessionLocal() as db:
        s = get_settings(db)
        s.bambuddy_url, s.bambuddy_api_key = BASE, KEY
        db.commit()
    return auth_client


@pytest.fixture
def catalog(mock):
    return mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))


def _local_filament(price="20") -> int:
    with SessionLocal() as db:
        fil = LocalFilament(name="PLA Lokal", price_per_kg=D(price), is_default=True)
        db.add(fil)
        db.commit()
        return fil.id


def _article(**over) -> int:
    fields = dict(
        kind="print", name="Muster-Vase", unit="Stück", grams=D("42.5"), print_minutes=120,
        labor_minutes=0, pieces_per_plate=4, filament_source="bambuddy", filament_ref="7",
        filament_name="Muster PLA Weiß", filament_price_per_kg=D("18"), rounding_enabled=True,
    )  # fmt: skip
    fields.update(over)
    with SessionLocal() as db:
        art = Article(**fields)
        db.add(art)
        db.commit()
        return art.id


def _pricey_article() -> int:
    """A article whose price visibly depends on the filament price per kg."""
    return _article(grams=D("500"), pieces_per_plate=1)


def _open_invoice() -> int:
    with SessionLocal() as db:
        with allow_finalize(db):
            inv = Invoice(kind="invoice", status="open", year=2026, seq=1, number="2026-001",
                          invoice_date=date(2026, 12, 1))
            db.add(inv)
            db.commit()
        return inv.id


def _line(invoice_id: int, article_id: int, quantity: int = 1) -> None:
    with SessionLocal() as db:
        add_line_from_article(db, db.get(Invoice, invoice_id), db.get(Article, article_id), quantity)


def _lines(invoice_id: int) -> list[InvoiceLine]:
    with SessionLocal() as db:
        return list(db.scalars(select(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id)))


def _total(invoice_id: int, client) -> Decimal:
    with SessionLocal() as db:
        return draft_totals(db, db.get(Invoice, invoice_id), client).total


def _archive_form(**over) -> dict:
    data = {
        "name": "Muster-Vase", "grams": "42,5", "print_minutes": "120", "content_hash": HASH,
        "filament_type": "PLA", "filament_color": "#FFFFFF", "quantity": "1",
    }
    data.update(over)
    return data


def _new_form(iid, **over) -> dict:
    data = {
        "kind": "print", "name": "Muster-Vase", "unit": "Stück", "grams": "42,5",
        "print_minutes": "120", "labor_minutes": "0", "pieces_per_plate": "4",
        "filament": "bambuddy:7", "content_hash": HASH, "rechnung": str(iid),
    }
    data.update(over)
    return data


# ---- thumbnail proxy ----------------------------------------------------------------------


def test_thumbnail_requires_login(client):
    r = client.get("/bambuddy/vorschau/101", follow_redirects=False)
    assert r.status_code in (303, 307)


def test_thumbnail_proxy_and_disk_cache(configured, mock, config):
    token = mock.post("/api/v1/auth/media-token").respond(json={"token": "tok"})
    thumb = mock.get("/api/v1/archives/101/thumbnail").respond(
        content=PNG, headers={"content-type": "image/png"}
    )
    r = configured.get("/bambuddy/vorschau/101")
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "private, max-age=86400"
    assert (config.data_dir / "cache" / "thumbnails" / "101").read_bytes() == PNG
    again = configured.get("/bambuddy/vorschau/101")
    assert again.content == PNG and again.headers["content-type"] == "image/png"
    assert thumb.call_count == 1 and token.call_count == 1  # second hit served from disk


def test_thumbnail_non_image_gives_502_placeholder(configured, mock, config):
    mock.post("/api/v1/auth/media-token").respond(json={"token": "tok"})
    mock.get("/api/v1/archives/101/thumbnail").respond(
        content=b"<html>x</html>", headers={"content-type": "text/html"}
    )
    r = configured.get("/bambuddy/vorschau/101")
    assert r.status_code == 502
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert not (config.data_dir / "cache" / "thumbnails" / "101").exists()


def test_thumbnail_bambuddy_down_gives_502(configured, mock):
    mock.post("/api/v1/auth/media-token").mock(side_effect=httpx.ConnectError("down"))
    assert configured.get("/bambuddy/vorschau/101").status_code == 502


def test_thumbnail_without_config_is_404(auth_client):
    assert auth_client.get("/bambuddy/vorschau/101").status_code == 404


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "99999999999"])
def test_thumbnail_rejects_bad_ids(configured, bad):
    assert configured.get(f"/bambuddy/vorschau/{bad}").status_code == 422


# ---- archive overview ---------------------------------------------------------------------


def test_archive_page_lists_tiles(configured, mock, make_draft):
    iid = make_draft()
    route = mock.get("/api/v1/archives/").respond(json=fixture("archives.json"))
    r = configured.get(f"/bambuddy/archive?rechnung={iid}")
    assert r.status_code == 200 and "<html" in r.text
    assert "Muster-Vase" in r.text and "halter_klein.gcode.3mf" in r.text
    assert "/bambuddy/vorschau/101" in r.text
    assert "42,5 g" in r.text and "2 h" in r.text
    assert f'action="/rechnungen/{iid}/bambuddy/101"' in r.text
    assert KEY not in r.text
    assert route.calls.last.request.url.params["limit"] == "24"


def test_archive_page_htmx_partial_and_load_more(configured, mock, make_draft):
    iid = make_draft()
    page = [dict(fixture("archives.json")[0], id=i) for i in range(1, 25)]  # a full page
    route = mock.get("/api/v1/archives/").respond(json=page)
    r = configured.get(f"/bambuddy/archive?rechnung={iid}&offset=24", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "<html" not in r.text
    assert route.calls.last.request.url.params["offset"] == "24"
    assert f"/bambuddy/archive?rechnung={iid}&amp;offset=48" in r.text  # "mehr laden"
    short = mock.get("/api/v1/archives/").respond(json=page[:3])
    r = configured.get(f"/bambuddy/archive?rechnung={iid}", headers={"HX-Request": "true"})
    assert "mehr laden" not in r.text.lower() and short.called


def test_archive_page_renders_when_bambuddy_hangs(configured, mock, make_draft):
    iid = make_draft()
    mock.get("/api/v1/archives/").mock(side_effect=httpx.TimeoutException("hängt"))
    started = time.monotonic()
    r = configured.get(f"/bambuddy/archive?rechnung={iid}")
    assert time.monotonic() - started < 6
    assert r.status_code == 200
    assert "antwortet nicht" in r.text and KEY not in r.text


def test_archive_page_wrong_key_is_readable_message(configured, mock):
    mock.get("/api/v1/archives/").respond(401)
    r = configured.get("/bambuddy/archive")
    assert r.status_code == 200 and "API-Key" in r.text and KEY not in r.text


def test_archive_page_without_config(auth_client):
    r = auth_client.get("/bambuddy/archive")
    assert r.status_code == 200 and "Einstellungen" in r.text


# ---- draft page ---------------------------------------------------------------------------


def test_button_hidden_without_config(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.get(f"/rechnungen/{iid}")
    assert r.status_code == 200 and "Aus Bambuddy" not in r.text


def test_button_shown_with_config(configured, make_draft):
    iid = make_draft()
    r = configured.get(f"/rechnungen/{iid}")
    assert "Aus Bambuddy" in r.text and f"/bambuddy/archive?rechnung={iid}" in r.text


def test_draft_page_loads_when_bambuddy_down(configured, mock, make_draft):
    _local_filament()
    iid = make_draft()
    for _ in range(3):  # several lines of the same Bambuddy filament
        _line(iid, _article())
    fallback = _total(iid, None)
    route = mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.TimeoutException("hängt"))
    started = time.monotonic()
    r = configured.get(f"/rechnungen/{iid}")
    assert time.monotonic() - started < 6
    assert r.status_code == 200
    assert format_eur(fallback) in r.text  # fallback price applies
    assert "Bambuddy" in r.text and "Rückfallpreis" in r.text
    assert route.call_count == 1  # one failed attempt per page, not one per line
    assert KEY not in r.text


def test_draft_page_wrong_key_shows_hint_not_500(configured, mock, make_draft):
    iid = make_draft()
    _line(iid, _article())
    mock.get("/api/v1/filament-catalog/").respond(401)
    r = configured.get(f"/rechnungen/{iid}")
    assert r.status_code == 200 and "API-Key" in r.text and KEY not in r.text


def test_draft_line_update_partial_uses_bambuddy_price(configured, catalog, make_draft):
    iid = make_draft()
    _line(iid, _article())
    line_id = _lines(iid)[0].id
    r = configured.post(
        f"/rechnungen/{iid}/positionen/{line_id}",
        data={"description": "Muster-Vase", "quantity": "2"},
    )
    assert r.status_code == 200 and catalog.called


def test_draft_uses_bambuddy_price_when_available(configured, catalog, make_draft):
    iid = make_draft()
    _line(iid, _pricey_article())
    live = _total(iid, BambuddyClient(BASE, KEY))
    assert live != _total(iid, None)  # catalog price 22,90 vs stored 18
    assert format_eur(live) in configured.get(f"/rechnungen/{iid}").text


def test_confirm_price_equals_frozen_price(auth_client, configured, catalog, make_draft):
    from tests.test_finalize import Recorder  # fake PDF renderer

    configured.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann", street="Musterweg 1", zip_code="12345", city="Musterstadt")
        db.add(cust)
        db.commit()
        cid = cust.id
    iid = make_draft(customer_id=cid)
    _line(iid, _pricey_article())
    expected = _total(iid, BambuddyClient(BASE, KEY))
    assert expected != _total(iid, None)
    confirm = configured.get(f"/rechnungen/{iid}/finalisieren")
    assert confirm.status_code == 200 and format_eur(expected) in confirm.text
    r = configured.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert inv.status == "open" and inv.total == expected
    # the frozen price keeps showing on the invoice, with Bambuddy gone
    catalog.mock(side_effect=httpx.ConnectError("down"))
    assert format_eur(expected) in configured.get(f"/rechnungen/{iid}").text


def test_finalize_works_with_bambuddy_down(configured, mock, make_draft):
    from tests.test_finalize import Recorder

    configured.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann")
        db.add(cust)
        db.commit()
        cid = cust.id
    iid = make_draft(customer_id=cid)
    _line(iid, _article())
    fallback = _total(iid, None)
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.ConnectError("down"))
    r = configured.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).total == fallback


# ---- articles -----------------------------------------------------------------------------


def test_article_list_and_form_use_catalog(configured, catalog):
    _local_filament()
    aid = _pricey_article()
    with SessionLocal() as db:
        fallback = article_price(db, db.get(Article, aid), None).unit_price
        expected = article_price(db, db.get(Article, aid), BambuddyClient(BASE, KEY)).unit_price
        assert expected != fallback
    assert format_eur(expected) in configured.get("/artikel").text
    form = configured.get("/artikel/neu")
    assert 'value="bambuddy:7"' in form.text and 'value="bambuddy:8"' in form.text
    assert 'value="bambuddy:9"' not in form.text  # no price -> not selectable


def test_article_edit_keeps_bambuddy_filament_when_down(configured, mock):
    _local_filament()
    aid = _article()
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.ConnectError("down"))
    r = configured.get(f"/artikel/{aid}/bearbeiten")
    assert r.status_code == 200
    assert "lokale Filamentliste wird verwendet" in r.text
    assert 'value="bambuddy:7" selected' in r.text  # stored selection survives


def test_article_calc_partial_with_bambuddy_filament(configured, catalog):
    r = configured.post("/artikel/calc", data={
        "kind": "print", "name": "X", "unit": "Stück", "grams": "100", "print_minutes": "60",
        "labor_minutes": "0", "pieces_per_plate": "1", "filament": "bambuddy:7",
    })
    assert r.status_code == 200 and "Stückpreis (gerundet)" in r.text and "error" not in r.text


# ---- import: existing product -------------------------------------------------------------


def _mock_archives(mock, over=None):
    """Single-archive endpoint for the fixture archives; `over` = {id: {field: value}}."""
    for item in fixture("archives.json"):
        mock.get(f"/api/v1/archives/{item['id']}").respond(
            json={**item, **(over or {}).get(item["id"], {})}
        )


CHANGED = {101: {"filament_used_grams": 50, "print_time_seconds": 9000}}


def test_import_existing_hash_adds_line(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    aid = _article(content_hash=HASH)
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101", data={"quantity": "3"},
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    (line,) = _lines(iid)
    assert line.article_id == aid and line.quantity == 3


def test_import_values_come_from_bambuddy_not_from_the_form(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    _article(content_hash=HASH)
    r = configured.post(f"/rechnungen/{iid}/bambuddy/102",
                        data={"content_hash": HASH, "grams": "1", "name": "böse"},
                        follow_redirects=False)
    assert r.headers["location"] == f"/bambuddy/import/102?rechnung={iid}"  # hash of 102 is unknown
    assert _lines(iid) == []


def test_import_existing_hash_with_changed_values_offers_update(configured, mock, make_draft):
    _mock_archives(mock, CHANGED)
    iid = make_draft()
    aid = _article(content_hash=HASH)
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101", follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert f"abweichung={aid}" in location and "archiv=101" in location and "grams" not in location
    assert len(_lines(iid)) == 1  # the line is created anyway
    page = configured.get(location)
    assert "am Produkt aktualisieren" in page.text
    assert f'action="/artikel/{aid}/bambuddy-aktualisieren"' in page.text
    assert "50 g" in page.text and "42,5 g" in page.text
    with SessionLocal() as db:  # nothing changed yet
        assert db.get(Article, aid).grams == D("42.5")
    upd = configured.post(f"/artikel/{aid}/bambuddy-aktualisieren",
                          data={"archiv": "101", "rechnung": str(iid)}, follow_redirects=False)
    assert upd.status_code == 303 and upd.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        art = db.get(Article, aid)
        assert art.grams == D("50") and art.print_minutes == 150
    assert "am Produkt aktualisieren" not in configured.get(f"/rechnungen/{iid}").text


def test_update_ignores_posted_values(configured, mock, make_draft):
    _mock_archives(mock, CHANGED)
    aid = _article(content_hash=HASH)
    configured.post(f"/artikel/{aid}/bambuddy-aktualisieren",
                    data={"archiv": "101", "grams": "9999", "print_minutes": "1"})
    with SessionLocal() as db:
        assert db.get(Article, aid).grams == D("50")


def test_update_hint_ignores_unknown_article_and_junk(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    for query in ("abweichung=999&archiv=101", "abweichung=1&archiv=x", "abweichung=x"):
        r = configured.get(f"/rechnungen/{iid}?{query}")
        assert r.status_code == 200 and "am Produkt aktualisieren" not in r.text


def test_import_requires_draft(configured, mock):
    _mock_archives(mock)
    iid = _open_invoice()
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101")
    assert r.status_code == 409


def test_import_bad_quantity(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    assert configured.post(f"/rechnungen/{iid}/bambuddy/101", data={"quantity": "0"}).status_code == 422
    assert _lines(iid) == []


@pytest.mark.parametrize("failure", ["timeout", "401", "500", "gzip", "json"])
def test_import_with_bambuddy_failing_gives_message_not_500(configured, mock, make_draft, failure):
    iid = make_draft()
    route = mock.get("/api/v1/archives/101")
    if failure == "timeout":
        route.mock(side_effect=httpx.TimeoutException("x"))
    elif failure == "gzip":
        route.mock(side_effect=httpx.DecodingError("kaputt"))
    elif failure == "json":
        route.respond(200, text="<html>")
    else:
        route.respond(int(failure))
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101")
    assert r.status_code == 502 and "Bambuddy" in r.text and KEY not in r.text
    assert _lines(iid) == []
    assert configured.get(f"/bambuddy/import/101?rechnung={iid}").status_code == 502


def test_import_without_bambuddy_config(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.post(f"/rechnungen/{iid}/bambuddy/101")
    assert r.status_code == 409 and "noch nicht eingerichtet" in r.text


# ---- import: new product ------------------------------------------------------------------


def test_import_unknown_hash_redirects_to_import_form(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    r = configured.post(f"/rechnungen/{iid}/bambuddy/101", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/bambuddy/import/101?rechnung={iid}"  # ids only
    assert _lines(iid) == []
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None  # nothing created yet


def test_import_form_is_prefilled_with_matched_filament(configured, mock, catalog, make_draft):
    _mock_archives(mock)
    _local_filament()
    iid = make_draft()
    r = configured.get(f"/bambuddy/import/101?rechnung={iid}")
    assert r.status_code == 200
    assert 'value="Muster-Vase"' in r.text and 'value="42,5"' in r.text and 'value="120"' in r.text
    assert 'value="bambuddy:7" selected' in r.text  # matched by type PLA
    assert 'hx-post="/artikel/calc"' in r.text
    assert 'action="/bambuddy/import/101/neu"' in r.text
    assert 'action="/bambuddy/import/101/zuordnen"' in r.text
    assert 'name="rounding_enabled" value="1" checked' in r.text  # like "Neuer Artikel"
    assert "hash-vase-0001" not in r.text  # the hash is never put into the page


def test_import_form_falls_back_to_default_filament(configured, mock, catalog, make_draft):
    _mock_archives(mock, {102: {"filament_type": "ABS"}})
    fid = _local_filament()
    iid = make_draft()
    r = configured.get(f"/bambuddy/import/102?rechnung={iid}")
    assert f'value="local:{fid}" selected' in r.text


def test_import_form_without_any_filament_does_not_crash(configured, mock, make_draft):
    _mock_archives(mock)
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.ConnectError("down"))
    iid = make_draft()
    r = configured.get(f"/bambuddy/import/102?rechnung={iid}")
    assert r.status_code == 200
    assert " selected" not in r.text.split('name="filament"')[1].split("</select>")[0]


def test_import_form_rejects_bad_query(configured):
    assert configured.get("/bambuddy/import/0").status_code == 422
    assert configured.get("/bambuddy/import/101?rechnung=abc").status_code == 422


def test_import_new_creates_article_and_line(configured, mock, catalog, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    r = configured.post("/bambuddy/import/101/neu",
                        data=_new_form(iid, content_hash="böse", rounding_enabled="1"),
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        (art,) = db.scalars(select(Article)).all()
        assert art.content_hash == HASH and art.name == "Muster-Vase"  # hash from Bambuddy
        assert art.grams == D("42.5") and art.print_minutes == 120 and art.pieces_per_plate == 4
        assert (art.filament_source, art.filament_ref) == ("bambuddy", "7")
        assert art.filament_price_per_kg == D("22.9") and "PLA" in art.filament_name
        assert art.rounding_enabled is True
    (line,) = _lines(iid)
    assert line.article_id == art.id and line.kind == "print"


def test_import_new_requires_pieces_per_plate(configured, mock, catalog, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid, pieces_per_plate=""))
    assert r.status_code == 422 and "ab 1" in r.text
    assert 'value="Muster-Vase"' in r.text  # entered values are kept
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None
    assert _lines(iid) == []


def test_import_new_without_invoice_only_creates_article(configured, mock, catalog):
    _mock_archives(mock)
    r = configured.post("/bambuddy/import/101/neu", data=_new_form("", rechnung=""),
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/artikel"
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first().content_hash == HASH


def test_import_new_with_finalized_invoice_is_refused(configured, mock, catalog):
    _mock_archives(mock)
    iid = _open_invoice()
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid))
    assert r.status_code == 409
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None


def test_import_new_refuses_a_hash_that_is_already_taken(configured, mock, catalog, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    _article(name="Vorhandene Vase", content_hash=HASH)
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid))
    assert r.status_code == 422 and "Vorhandene Vase" in r.text
    with SessionLocal() as db:
        assert len(db.scalars(select(Article)).all()) == 1
    assert _lines(iid) == []


def test_assign_to_existing_article_sets_hash(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    aid = _article(filament_source=None, filament_ref=None, filament_price_per_kg=D("20"))
    r = configured.post("/bambuddy/import/101/zuordnen",
                        data={"article_id": str(aid), "rechnung": str(iid), "content_hash": "böse"},
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        assert db.get(Article, aid).content_hash == HASH
    (line,) = _lines(iid)
    assert line.article_id == aid
    # a later import of the same archive now finds the product
    again = configured.post(f"/rechnungen/{iid}/bambuddy/101", follow_redirects=False)
    assert again.headers["location"] == f"/rechnungen/{iid}" and len(_lines(iid)) == 2


def test_assign_needs_a_print_article_and_a_hash(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    with SessionLocal() as db:
        fixed = Article(kind="fixed", name="Service", unit="pauschal", fixed_price=D("10"))
        db.add(fixed)
        db.commit()
        fid = fixed.id
    base = {"rechnung": str(iid)}
    assert configured.post("/bambuddy/import/101/zuordnen", data={**base, "article_id": str(fid)}).status_code == 422
    assert configured.post("/bambuddy/import/101/zuordnen", data={**base, "article_id": ""}).status_code == 422
    aid = _article()
    # archive 103 has no hash
    assert configured.post("/bambuddy/import/103/zuordnen", data={**base, "article_id": str(aid)}).status_code == 422
    with SessionLocal() as db:
        assert db.get(Article, aid).content_hash is None
    assert _lines(iid) == []


def test_assign_refuses_a_hash_that_belongs_to_another_article(configured, mock, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    owner = _article(name="Besitzer", content_hash=HASH)
    other = _article(name="Anderes")
    r = configured.post("/bambuddy/import/101/zuordnen",
                        data={"article_id": str(other), "rechnung": str(iid)})
    assert r.status_code == 422 and "Besitzer" in r.text
    with SessionLocal() as db:
        assert db.get(Article, other).content_hash is None
    # assigning to the owner again is fine
    ok = configured.post("/bambuddy/import/101/zuordnen",
                         data={"article_id": str(owner), "rechnung": str(iid)}, follow_redirects=False)
    assert ok.status_code == 303


# ---- robustness and persisted fallback prices -----------------------------------------------


def test_decoding_error_gives_message_not_500(configured, mock, make_draft):
    iid = make_draft()
    broken = httpx.DecodingError("kaputt")
    mock.get("/api/v1/archives/").mock(side_effect=broken)
    r = configured.get(f"/bambuddy/archive?rechnung={iid}")
    assert r.status_code == 200 and "konnte nicht gelesen werden" in r.text
    mock.post("/api/v1/auth/media-token").mock(side_effect=broken)
    assert configured.get("/bambuddy/vorschau/101").status_code == 502
    mock.get("/api/v1/archives/").mock(side_effect=broken)
    r = configured.post("/einstellungen/bambuddy/test", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    assert r.status_code == 200 and "konnte nicht gelesen werden" in r.text


def test_non_ascii_key_is_rejected_in_settings(auth_client):
    key = "schlüssel-1234567890"
    r = auth_client.post("/einstellungen/bambuddy", data={"bambuddy_url": BASE, "bambuddy_api_key": key})
    assert r.status_code == 422 and key not in r.text
    r = auth_client.post("/einstellungen/bambuddy/test", data={"bambuddy_url": BASE, "bambuddy_api_key": key})
    assert r.status_code == 422 and key not in r.text
    assert _bambuddy_settings() == ("", "")


def test_non_ascii_stored_key_gives_message_not_500(configured, make_draft):
    with SessionLocal() as db:
        get_settings(db).bambuddy_api_key = "schlüssel-1234567890"
        db.commit()
    iid = make_draft()
    r = configured.get(f"/bambuddy/archive?rechnung={iid}")
    assert r.status_code == 200 and "schlüssel" not in r.text


def test_refreshed_fallback_price_survives_bambuddy_going_down(configured, mock, catalog, make_draft):
    from app.filaments import clear_catalog_cache
    from tests.test_finalize import Recorder

    configured.app.state.pdf_renderer = Recorder()
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann")
        db.add(cust)
        db.commit()
        cid = cust.id
    iid = make_draft(customer_id=cid)
    aid = _pricey_article()
    _line(iid, aid)
    expected = _total(iid, BambuddyClient(BASE, KEY))  # price with the catalog's 22,90
    assert expected != _total(iid, None)  # stored fallback is still 18
    confirm = configured.get(f"/rechnungen/{iid}/finalisieren")
    assert format_eur(expected) in confirm.text
    with SessionLocal() as db:  # the page persisted the refreshed price
        assert db.get(Article, aid).filament_price_per_kg == D("22.9")
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.ConnectError("down"))
    clear_catalog_cache()  # as if the five minutes were over
    r = configured.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).total == expected


def test_article_list_persists_refreshed_fallback(configured, catalog):
    aid = _pricey_article()
    configured.get("/artikel")
    with SessionLocal() as db:
        assert db.get(Article, aid).filament_price_per_kg == D("22.9")

# ---- settings -----------------------------------------------------------------------------


def _bambuddy_settings() -> tuple[str, str]:
    with SessionLocal() as db:
        s = db.get(AppSettings, 1)
        return s.bambuddy_url, s.bambuddy_api_key


def test_settings_key_masked_and_kept_when_blank(auth_client):
    r = auth_client.post("/einstellungen/bambuddy",
                         data={"bambuddy_url": BASE + "/", "bambuddy_api_key": KEY},
                         follow_redirects=False)
    assert r.status_code == 303
    assert _bambuddy_settings() == (BASE, KEY)  # stored without trailing slash
    page = auth_client.get("/einstellungen")
    assert "••••1234" in page.text and KEY not in page.text
    assert BASE in page.text
    # blank key field keeps the old key while the URL changes
    r = auth_client.post("/einstellungen/bambuddy",
                         data={"bambuddy_url": "https://drucker.example.test/bb//", "bambuddy_api_key": ""},
                         follow_redirects=False)
    assert r.status_code == 303
    assert _bambuddy_settings() == ("https://drucker.example.test/bb", KEY)


def test_settings_remove_key(auth_client):
    auth_client.post("/einstellungen/bambuddy", data={"bambuddy_url": BASE, "bambuddy_api_key": KEY})
    r = auth_client.post("/einstellungen/bambuddy/key-entfernen", follow_redirects=False)
    assert r.status_code == 303
    assert _bambuddy_settings() == (BASE, "")
    assert "••••" not in auth_client.get("/einstellungen").text.split('id="bambuddy"')[1].split("</section>")[0]


@pytest.mark.parametrize("bad", [
    "ftp://bambuddy.test", "javascript:alert(1)", "bambuddy.test:8000", "http://", "http:///pfad",
    "http://user:pw@bambuddy.test", "http://bambuddy.test?x=1", "http://bambuddy.test#a",
    "http://bam buddy.test", "http://bambuddy.test:99999", "http://" + "a" * 300 + ".test",
])
def test_settings_rejects_bad_urls(auth_client, bad):
    r = auth_client.post("/einstellungen/bambuddy", data={"bambuddy_url": bad, "bambuddy_api_key": KEY})
    assert r.status_code == 422
    assert "Adresse" in r.text and KEY not in r.text
    assert _bambuddy_settings() == ("", "")


@pytest.mark.parametrize("good", [
    "http://bambuddy.test", "https://bambuddy.test:8443", "http://192.168.1.50:8000/",
    "http://nas.local:8000/bambuddy",
])
def test_settings_accepts_good_urls(auth_client, good):
    r = auth_client.post("/einstellungen/bambuddy", data={"bambuddy_url": good, "bambuddy_api_key": ""},
                         follow_redirects=False)
    assert r.status_code == 303
    assert _bambuddy_settings()[0] == good.rstrip("/")


def test_settings_blank_url_disables_bambuddy(configured):
    configured.post("/einstellungen/bambuddy", data={"bambuddy_url": "", "bambuddy_api_key": ""})
    assert _bambuddy_settings()[0] == ""
    assert "Aus Bambuddy" not in configured.get("/rechnungen/neu", follow_redirects=True).text


def test_settings_page_has_permission_hint(auth_client):
    assert "can_read_status" in auth_client.get("/einstellungen").text


def test_settings_save_clears_catalog_cache(configured, mock):
    route = mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))
    from app.filaments import list_filaments

    with SessionLocal() as db:
        list_filaments(db, BambuddyClient(BASE, KEY))
        list_filaments(db, BambuddyClient(BASE, KEY))
    assert route.call_count == 1
    configured.post("/einstellungen/bambuddy", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    with SessionLocal() as db:
        list_filaments(db, BambuddyClient(BASE, KEY))
    assert route.call_count == 2


def test_connection_test_ok_uses_stored_key_when_blank(configured, mock):
    route = mock.get("/api/v1/archives/").respond(json=[])
    r = configured.post("/einstellungen/bambuddy/test", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    assert r.status_code == 200 and "gültig" in r.text
    assert route.calls.last.request.headers["X-API-Key"] == KEY
    assert KEY not in r.text


def test_connection_test_uses_form_values_without_saving(auth_client, mock):
    route = mock.get("/api/v1/archives/").respond(json=[])
    r = auth_client.post("/einstellungen/bambuddy/test",
                         data={"bambuddy_url": BASE, "bambuddy_api_key": "anderer-key-9999"})
    assert r.status_code == 200
    assert route.calls.last.request.headers["X-API-Key"] == "anderer-key-9999"
    assert "anderer-key-9999" not in r.text
    assert _bambuddy_settings() == ("", "")


def test_connection_test_failure_is_readable(configured, mock):
    mock.get("/api/v1/archives/").respond(401)
    r = configured.post("/einstellungen/bambuddy/test", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    assert r.status_code == 200 and "API-Key" in r.text and KEY not in r.text
    mock.get("/api/v1/archives/").mock(side_effect=httpx.TimeoutException("x"))
    r = configured.post("/einstellungen/bambuddy/test", data={"bambuddy_url": BASE, "bambuddy_api_key": ""})
    assert r.status_code == 200 and "antwortet nicht" in r.text


def test_connection_test_without_url_or_key(auth_client):
    r = auth_client.post("/einstellungen/bambuddy/test", data={"bambuddy_url": "", "bambuddy_api_key": ""})
    assert r.status_code == 422 and "Adresse" in r.text


def test_bambuddy_routes_require_login(client):
    for method, path in [
        ("get", "/bambuddy/archive"), ("get", "/bambuddy/import/1"),
        ("post", "/bambuddy/import/1/neu"), ("post", "/bambuddy/import/1/zuordnen"),
        ("post", "/rechnungen/1/bambuddy/1"), ("post", "/artikel/1/bambuddy-aktualisieren"),
        ("post", "/einstellungen/bambuddy"), ("post", "/einstellungen/bambuddy/test"),
        ("post", "/einstellungen/bambuddy/key-entfernen"),
    ]:
        r = getattr(client, method)(path, follow_redirects=False)
        assert r.status_code in (303, 307, 403), (path, r.status_code)
