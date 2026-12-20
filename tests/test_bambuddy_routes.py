import json
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from markupsafe import escape
from sqlalchemy import select

from app.bambuddy import BambuddyClient
from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.filaments import article_price
from app.invoices import add_line_from_article, draft_totals
from app.models import (
    AppSettings,
    Article,
    Customer,
    Invoice,
    FilamentSort,
    InvoiceLine,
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


SPOOLS = "/api/v1/inventory/spools"
PLA_KEY = sort_key("Musterfila", "PLA", "", "Weiß")  # 22,90 in spools_pricing.json
PETG_KEY = sort_key("Musterfila", "PETG", "", "Grau")  # 26,00
TPU_KEY = sort_key("Musterfila", "TPU", "", "Rot")  # no price


@pytest.fixture
def spools(mock):
    return mock.get(SPOOLS).respond(json=fixture("spools_pricing.json"))


def _local_sort(price="20", material="PLA Lokal") -> str:
    """A local sort (as migrated from a v1 local filament); returns its key."""
    with SessionLocal() as db:
        key = sort_key("", material, "", "")
        db.add(FilamentSort(key=key, source="local", material=material, price_per_kg=D(price)))
        db.commit()
        return key


def _expire_sorts() -> None:
    """As if the last spool sync were longer ago than five minutes."""
    with SessionLocal() as db:
        get_settings(db).filament_synced_at = None
        db.commit()


def _article(**over) -> int:
    fields = dict(
        kind="print", name="Muster-Vase", unit="Stück", grams=D("42.5"), print_minutes=120,
        labor_minutes=0, pieces_per_plate=4, filament_source="sort", filament_ref=PLA_KEY,
        filament_name="Musterfila PLA Weiß", filament_price_per_kg=D("18"), rounding_enabled=True,
    )  # fmt: skip
    fields.update(over)
    with SessionLocal() as db:
        art = Article(**fields)
        db.add(art)
        db.commit()
        return art.id


def _pricey_article(**over) -> int:
    """A article whose price visibly depends on the filament price per kg."""
    return _article(**{"grams": D("500"), "pieces_per_plate": 1, **over})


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
        "filament": f"sort:{PLA_KEY}", "content_hash": HASH, "rechnung": str(iid),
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
    assert thumb.call_count == 1 and token.call_count == 0  # key alone suffices; 2nd hit from disk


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
    mock.get("/api/v1/archives/101/thumbnail").mock(side_effect=httpx.ConnectError("down"))
    r = configured.get("/bambuddy/vorschau/101")
    assert r.status_code == 502 and "Bambuddy nicht erreichbar" in r.text


def test_thumbnail_forbidden_placeholder_names_reason(configured, mock):
    mock.post("/api/v1/auth/media-token").respond(401)
    mock.get("/api/v1/archives/101/thumbnail").respond(403)
    r = configured.get("/bambuddy/vorschau/101")
    assert r.status_code == 502 and "Vorschau nicht verfügbar" in r.text
    assert "Key darf Bilder nicht lesen" in r.text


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
    assert "42,5 g" in r.text and "2 h" in r.text and "01.12.2026" in r.text
    assert f'action="/rechnungen/{iid}/bambuddy/101"' in r.text
    assert KEY not in r.text and 'name="q"' in r.text and "Alle anzeigen" in r.text
    assert route.calls.last.request.url.params["limit"] == "200"


def _arch(i, name, status="completed", day=1, **over):
    return dict(fixture("archives.json")[0], id=i, print_name=name, status=status,
                created_at=f"2026-12-{day:02d}T10:00:00", content_hash=f"h{i}", **over)


def test_archive_page_groups_by_model_and_hides_failed(configured, mock):
    mock.get("/api/v1/archives/").respond(json=[
        _arch(1, "Vase", day=1), _arch(2, "  vase ", day=5, run_count=3),  # same model
        _arch(3, "VASE", status="failed", day=9),  # newest, but failed
        _arch(4, "Halter", status="cancelled", day=2),  # only failed: hidden
        _arch(5, "Dose", day=3),
    ])
    r = configured.get("/bambuddy/archive")
    assert r.text.count('class="tile card"') == 2  # Vase, Dose
    assert 'action="/rechnungen' not in r.text and 'href="/bambuddy/import/2"' in r.text  # default: newest ok
    assert "4 Drucke" in r.text  # 1 + 3 runs
    assert "2 Varianten" in r.text and "Halter" not in r.text
    everything = configured.get("/bambuddy/archive?alle=1").text
    assert everything.count('class="tile card"') == 5 and "fehlgeschlagen" in everything


def test_archive_page_search_and_product_pill(configured, mock, make_draft):
    iid = make_draft()
    mock.get("/api/v1/archives/").respond(json=[
        _arch(1, "Vase", day=1), _arch(2, "Vase", day=5), _arch(5, "Dose", day=3)])
    _article(content_hash="h1")  # the OLDER variant is a product: the model counts as one
    r = configured.get(f"/bambuddy/archive?rechnung={iid}")
    assert r.text.count("Produkt vorhanden") == 1
    assert f'action="/rechnungen/{iid}/bambuddy/1"' in r.text  # direct add via the known variant
    found = configured.get("/bambuddy/archive?q=dos", headers={"HX-Request": "true"})
    assert "Dose" in found.text and "Vase" not in found.text and "<html" not in found.text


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
    _local_sort()
    iid = make_draft()
    for _ in range(3):  # several lines of the same Bambuddy filament
        _line(iid, _article())
    fallback = _total(iid, None)
    route = mock.get(SPOOLS).mock(side_effect=httpx.TimeoutException("hängt"))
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
    mock.get(SPOOLS).respond(401)
    r = configured.get(f"/rechnungen/{iid}")
    assert r.status_code == 200 and "API-Key" in r.text and KEY not in r.text


def test_draft_line_update_partial_uses_bambuddy_price(configured, spools, make_draft):
    iid = make_draft()
    _line(iid, _article())
    line_id = _lines(iid)[0].id
    r = configured.post(
        f"/rechnungen/{iid}/positionen/{line_id}",
        data={"description": "Muster-Vase", "quantity": "2"},
    )
    assert r.status_code == 200 and spools.called
    assert format_eur(_total(iid, None)) in r.text  # synced sort price, now in the database


def test_draft_uses_bambuddy_price_when_available(configured, spools, make_draft):
    iid = make_draft()
    _line(iid, _pricey_article())
    fallback = _total(iid, None)  # not synced yet: stored 18
    live = _total(iid, BambuddyClient(BASE, KEY))
    assert live != fallback  # sort price 22,90
    assert format_eur(live) in configured.get(f"/rechnungen/{iid}").text


def _customer() -> int:
    with SessionLocal() as db:
        cust = Customer(name="Erika Mustermann", street="Musterweg 1", zip_code="12345", city="Musterstadt")
        db.add(cust)
        db.commit()
        return cust.id


def test_confirmed_total_equals_frozen_with_sorts(configured, spools, make_draft):
    from tests.test_finalize import Recorder  # fake PDF renderer

    configured.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer())
    _line(iid, _pricey_article())
    fallback = _total(iid, None)  # nothing synced yet: stored 18
    confirm = configured.get(f"/rechnungen/{iid}/finalisieren")  # syncs the sorts (22,90)
    expected = _total(iid, None)
    assert expected != fallback
    assert confirm.status_code == 200 and format_eur(expected) in confirm.text
    assert f'name="expected_total" value="{expected}"' in confirm.text
    _expire_sorts()  # a later sync before the lock gives the same price: no PriceChanged
    r = configured.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": str(expected)},
                        follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and r.headers["location"] == f"/rechnungen/{iid}"
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        assert inv.status == "open" and inv.total == expected
        (line,) = inv.lines
        assert line.calc_snapshot["params"]["filament_price_per_kg"] == "22.9"
    # the frozen price keeps showing on the invoice, with Bambuddy gone
    spools.mock(side_effect=httpx.ConnectError("down"))
    assert format_eur(expected) in configured.get(f"/rechnungen/{iid}").text


def test_sort_price_change_between_confirm_and_click_is_caught(configured, mock, make_draft):
    from tests.test_finalize import Recorder

    configured.app.state.pdf_renderer = Recorder()
    route = mock.get(SPOOLS).respond(json=fixture("spools_pricing.json"))
    iid = make_draft(customer_id=_customer())
    _line(iid, _pricey_article())
    configured.get(f"/rechnungen/{iid}/finalisieren")
    shown = _total(iid, None)
    dearer = [{**sp, "cost_per_kg": 30} if sp["id"] == 7 else sp for sp in fixture("spools_pricing.json")]
    route.respond(json=dearer)
    _expire_sorts()
    r = configured.post(f"/rechnungen/{iid}/finalisieren", data={"expected_total": str(shown)},
                        follow_redirects=False)  # fmt: skip
    assert r.status_code != 303  # confirm page again with the new total, nothing finalized
    with SessionLocal() as db:
        assert db.get(Invoice, iid).status == "draft"
    assert format_eur(_total(iid, None)) in r.text and _total(iid, None) != shown


def test_sort_price_change_reaches_draft_live(configured, mock, make_draft):
    route = mock.get(SPOOLS).respond(json=fixture("spools_pricing.json"))
    iid = make_draft()
    _line(iid, _pricey_article())
    first = configured.get(f"/rechnungen/{iid}")
    old = _total(iid, None)
    assert format_eur(old) in first.text
    dearer = [{**sp, "cost_per_kg": 30} if sp["id"] == 7 else sp for sp in fixture("spools_pricing.json")]
    route.respond(json=dearer)
    configured.get(f"/rechnungen/{iid}")  # within five minutes: no new request
    assert route.call_count == 1 and _total(iid, None) == old
    _expire_sorts()
    page = configured.get(f"/rechnungen/{iid}")
    new = _total(iid, None)
    assert route.call_count == 2 and new != old and format_eur(new) in page.text
    with SessionLocal() as db:
        assert db.scalars(select(Article)).one().filament_price_per_kg == D("30")


def test_finalize_works_with_bambuddy_down(configured, mock, make_draft):
    from tests.test_finalize import Recorder

    configured.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer())
    _line(iid, _article())
    fallback = _total(iid, None)
    mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    r = configured.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).total == fallback


# ---- articles -----------------------------------------------------------------------------


def _val(key: str) -> str:
    """The option value as it appears in the HTML (escaped like Jinja does)."""
    return str(escape(f"sort:{key}"))


def test_article_list_and_form_use_sorts(configured, spools):
    local = _local_sort()
    aid = _pricey_article()
    with SessionLocal() as db:
        fallback = article_price(db, db.get(Article, aid), None).unit_price
        expected = article_price(db, db.get(Article, aid), BambuddyClient(BASE, KEY)).unit_price
        assert expected != fallback
    assert format_eur(expected) in configured.get("/artikel").text
    form = configured.get("/artikel/neu").text
    assert '<optgroup label="Bambuddy">' in form and '<optgroup label="Lokal">' in form
    assert f'value="{_val(PLA_KEY)}"' in form and f'value="{_val(PETG_KEY)}"' in form
    assert f'value="{_val(local)}"' in form
    assert "22,90 €/kg" in form
    tpu = form.split(f'value="{_val(TPU_KEY)}"')[1].split("</option>")[0]
    assert "disabled" in tpu and "ohne Preis" in tpu  # no price -> not selectable


def test_article_edit_keeps_sort_when_bambuddy_down(configured, mock):
    _local_sort()
    aid = _article()
    mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    r = configured.get(f"/artikel/{aid}/bearbeiten")
    assert r.status_code == 200
    assert "Bambuddy" in r.text and KEY not in r.text  # the sync failure is named
    assert f'value="{_val(PLA_KEY)}" selected' in r.text  # stored selection survives
    assert "Filament neu zuordnen" not in r.text


def test_article_calc_partial_with_sort(configured, spools):
    configured.get("/artikel/neu")  # syncs the sorts
    r = configured.post("/artikel/calc", data={
        "kind": "print", "name": "X", "unit": "Stück", "grams": "100", "print_minutes": "60",
        "labor_minutes": "0", "pieces_per_plate": "1", "filament": f"sort:{PLA_KEY}",
    })
    assert r.status_code == 200 and "Stückpreis (gerundet)" in r.text and "error" not in r.text


def test_legacy_catalog_article_uses_fallback_and_shows_reassign_hint(configured, spools):
    aid = _pricey_article(filament_source="bambuddy", filament_ref="7")  # v1 catalog reference
    with SessionLocal() as db:
        fallback = article_price(db, db.get(Article, aid), None).unit_price
    listing = configured.get("/artikel").text
    assert format_eur(fallback) in listing and "Filament neu zuordnen" in listing  # synced, still 18
    with SessionLocal() as db:
        art = db.get(Article, aid)
        assert art.filament_price_per_kg == D("18") and art.needs_filament_reassign
    page = configured.get(f"/artikel/{aid}/bearbeiten").text
    assert "Filament neu zuordnen" in page
    assert 'value="bambuddy:7" selected' in page  # kept selectable: saving unchanged works
    data = {"kind": "print", "name": "Vase", "unit": "Stück", "grams": "500", "print_minutes": "120",
            "labor_minutes": "0", "pieces_per_plate": "1", "filament": "bambuddy:7"}  # fmt: skip
    assert configured.post(f"/artikel/{aid}", data=data, follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        assert db.get(Article, aid).filament_price_per_kg == D("18")
    # a new article cannot pick a legacy reference
    assert configured.post("/artikel", data=data).status_code == 422
    # reassigning to a sort clears the hint and prices live
    r = configured.post(f"/artikel/{aid}", data={**data, "filament": f"sort:{PLA_KEY}"},
                        follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    with SessionLocal() as db:
        art = db.get(Article, aid)
        assert (art.filament_source, art.filament_ref) == ("sort", PLA_KEY)
        assert art.filament_price_per_kg == D("22.9") and not art.needs_filament_reassign
    assert "Filament neu zuordnen" not in configured.get(f"/artikel/{aid}/bearbeiten").text


# ---- import: existing product -------------------------------------------------------------


def _mock_archives(mock, over=None):
    """Single-archive endpoint for the fixture archives; `over` = {id: {field: value}}."""
    for item in fixture("archives.json"):
        mock.get(f"/api/v1/archives/{item['id']}/filament-requirements").respond(404)  # fallback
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


def test_import_preselects_sort_by_material_and_color(configured, mock, spools, make_draft):
    _mock_archives(mock, {102: {"filament_type": "pla", "filament_color": "schwarz"}})
    _local_sort()
    iid = make_draft()
    r = configured.get(f"/bambuddy/import/101?rechnung={iid}")
    assert r.status_code == 200
    assert 'value="Muster-Vase"' in r.text and 'value="42,5"' in r.text and 'value="120"' in r.text
    assert f'value="{_val(PLA_KEY)}" selected' in r.text  # PLA + #FFFFFF (the sort's rgba)
    black = configured.get(f"/bambuddy/import/102?rechnung={iid}").text  # by color name
    assert f'value="{_val(sort_key("Musterfila", "PLA", "", "Schwarz"))}" selected' in black
    assert 'hx-post="/artikel/calc"' in r.text
    assert 'action="/bambuddy/import/101/neu"' in r.text
    assert 'action="/bambuddy/import/101/zuordnen"' in r.text
    assert 'name="rounding_enabled" value="1" checked' in r.text  # like "Neuer Artikel"
    assert "hash-vase-0001" not in r.text  # the hash is never put into the page


def test_import_does_not_guess_by_material_alone(configured, mock, spools, make_draft):
    _mock_archives(mock, {101: {"filament_color": "#123456"}})  # PLA twice, no color hit
    _local_sort()
    iid = make_draft()
    for archive_id in (101, 102):  # 102: PETG #202020, the only PETG is Grau: still no guess
        page = configured.get(f"/bambuddy/import/{archive_id}?rechnung={iid}").text
        select_html = page.split('name="filament"')[1].split("</select>")[0]
        assert " selected" in select_html and select_html.count(" selected") == 1
        assert '<option value="" selected>' in select_html and "required" in page
        assert "nicht eindeutig erkannt" in page and "bitte wählen" in page
    r = configured.post(
        "/bambuddy/import/102/neu",
        data=_new_form(iid, filament="", name="X"),  # server rejects a missing choice
    )
    assert r.status_code == 422


def test_import_form_without_any_filament_does_not_crash(configured, mock, make_draft):
    _mock_archives(mock)
    mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    iid = make_draft()
    r = configured.get(f"/bambuddy/import/102?rechnung={iid}")
    assert r.status_code == 200
    assert " selected" not in r.text.split('name="filament"')[1].split("</select>")[0]


def test_import_form_rejects_bad_query(configured):
    assert configured.get("/bambuddy/import/0").status_code == 422
    assert configured.get("/bambuddy/import/101?rechnung=abc").status_code == 422


def test_import_new_creates_article_and_line(configured, mock, spools, make_draft):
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
        assert (art.filament_source, art.filament_ref) == ("sort", PLA_KEY)
        assert art.filament_price_per_kg == D("22.9") and "PLA" in art.filament_name
        assert art.rounding_enabled is True
    (line,) = _lines(iid)
    assert line.article_id == art.id and line.kind == "print"


def test_import_new_requires_pieces_per_plate(configured, mock, spools, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid, pieces_per_plate=""))
    assert r.status_code == 422 and "ab 1" in r.text
    assert 'value="Muster-Vase"' in r.text  # entered values are kept
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None
    assert _lines(iid) == []


def test_import_new_without_invoice_only_creates_article(configured, mock, spools):
    _mock_archives(mock)
    r = configured.post("/bambuddy/import/101/neu", data=_new_form("", rechnung=""),
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/artikel"
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first().content_hash == HASH


def test_import_new_with_finalized_invoice_is_refused(configured, mock, spools):
    _mock_archives(mock)
    iid = _open_invoice()
    r = configured.post("/bambuddy/import/101/neu", data=_new_form(iid))
    assert r.status_code == 409
    with SessionLocal() as db:
        assert db.scalars(select(Article)).first() is None


def test_import_new_refuses_a_hash_that_is_already_taken(configured, mock, spools, make_draft):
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
    mock.get("/api/v1/archives/101/thumbnail").mock(side_effect=broken)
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


def test_refreshed_fallback_price_survives_bambuddy_going_down(configured, mock, spools, make_draft):
    from tests.test_finalize import Recorder

    configured.app.state.pdf_renderer = Recorder()
    iid = make_draft(customer_id=_customer())
    aid = _pricey_article()
    _line(iid, aid)
    fallback = _total(iid, None)  # stored fallback 18, nothing synced yet
    confirm = configured.get(f"/rechnungen/{iid}/finalisieren")
    expected = _total(iid, None)  # sort price 22,90
    assert expected != fallback and format_eur(expected) in confirm.text
    with SessionLocal() as db:  # the page persisted the refreshed price
        assert db.get(Article, aid).filament_price_per_kg == D("22.9")
    spools.mock(side_effect=httpx.ConnectError("down"))
    _expire_sorts()  # as if the five minutes were over
    r = configured.post(f"/rechnungen/{iid}/finalisieren", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Invoice, iid).total == expected  # last known sort price


def test_article_list_persists_refreshed_fallback(configured, spools):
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


def test_settings_save_forces_a_new_spool_sync(configured, mock):
    route = mock.get(SPOOLS).respond(json=fixture("spools_pricing.json"))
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


# ---- import grid and the unsaved new invoice (Task 9) ---------------------------------------


def _invoice_count() -> int:
    with SessionLocal() as db:
        return len(db.scalars(select(Invoice)).all())


def test_import_grid_markup(configured, mock):
    mock.get("/api/v1/archives/").respond(json=fixture("archives.json"))
    r = configured.get("/bambuddy/archive")
    assert r.status_code == 200
    assert 'class="list tiles import-grid"' in r.text
    tiles = r.text.split('class="tile card"')[1:]
    assert len(tiles) == 3
    for tile in tiles:
        # fixed 4:3 picture area; a broken picture switches to the quiet placeholder
        assert 'class="tile-thumb"' in tile and 'class="tile-img"' in tile
        assert "onerror=" in tile and 'class="tile-placeholder"' in tile
        assert "Keine Vorschau" in tile
        assert 'class="tile-title"' in tile and 'class="tile-action"' in tile
    css = configured.get("/static/app.css").text
    assert "repeat(auto-fill, minmax(180px, 1fr))" in css
    assert "aspect-ratio: 4 / 3" in css and "object-fit: contain" in css
    assert "-webkit-line-clamp: 2" in css


def test_unsaved_invoice_shows_bambuddy_button(configured, spools):
    r = configured.get("/rechnungen/neu")
    assert 'href="/bambuddy/archive?rechnung=neu"' in r.text
    assert _invoice_count() == 0


def test_archive_page_for_unsaved_invoice(configured, mock):
    mock.get("/api/v1/archives/").respond(json=fixture("archives.json"))
    r = configured.get("/bambuddy/archive?rechnung=neu")
    assert r.status_code == 200
    assert 'action="/rechnungen/neu/bambuddy/101"' in r.text
    assert 'href="/rechnungen/neu"' in r.text  # back to the unsaved page
    assert _invoice_count() == 0


def test_import_into_unsaved_invoice_creates_draft_with_line(configured, mock):
    _mock_archives(mock)
    aid = _article(content_hash=HASH)
    r = configured.post("/rechnungen/neu/bambuddy/101", data={"quantity": "2"},
                        follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        (inv,) = db.scalars(select(Invoice)).all()
        assert inv.status == "draft" and inv.number is None
    assert r.headers["location"] == f"/rechnungen/{inv.id}"
    (line,) = _lines(inv.id)
    assert line.article_id == aid and line.quantity == 2


def test_import_into_unsaved_invoice_bad_input_creates_nothing(configured, mock):
    _mock_archives(mock)
    _article(content_hash=HASH)
    assert configured.post("/rechnungen/neu/bambuddy/101", data={"quantity": "0"}).status_code == 422
    mock.get("/api/v1/archives/102").respond(500)
    assert configured.post("/rechnungen/neu/bambuddy/102").status_code == 502
    assert _invoice_count() == 0


def test_import_unknown_hash_into_unsaved_invoice(configured, mock, spools):
    _mock_archives(mock)
    r = configured.post("/rechnungen/neu/bambuddy/101", data={"quantity": "3"},
                        follow_redirects=False)
    assert r.headers["location"] == "/bambuddy/import/101?rechnung=neu&menge=3"
    assert _invoice_count() == 0
    page = configured.get(r.headers["location"])
    assert page.status_code == 200
    assert 'name="rechnung" value="neu"' in page.text and 'value="3"' in page.text
    assert 'href="/bambuddy/archive?rechnung=neu"' in page.text
    assert _invoice_count() == 0
    # a form error creates neither product nor draft
    bad = configured.post("/bambuddy/import/101/neu", data=_new_form("neu", pieces_per_plate=""))
    assert bad.status_code == 422 and _invoice_count() == 0
    ok = configured.post("/bambuddy/import/101/neu", data=_new_form("neu", quantity="3"),
                         follow_redirects=False)
    assert ok.status_code == 303
    with SessionLocal() as db:
        (inv,) = db.scalars(select(Invoice)).all()
        (art,) = db.scalars(select(Article)).all()
    assert ok.headers["location"] == f"/rechnungen/{inv.id}"
    (line,) = _lines(inv.id)
    assert line.article_id == art.id and line.quantity == 3


def test_assign_into_unsaved_invoice(configured, mock, spools):
    _mock_archives(mock)
    aid = _article(name="Vorhandene Vase")
    bad = configured.post("/bambuddy/import/101/zuordnen", data={"article_id": "", "rechnung": "neu"})
    assert bad.status_code == 422 and _invoice_count() == 0
    r = configured.post("/bambuddy/import/101/zuordnen",
                        data={"article_id": str(aid), "rechnung": "neu", "quantity": "1"},
                        follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        (inv,) = db.scalars(select(Invoice)).all()
    assert r.headers["location"].startswith(f"/rechnungen/{inv.id}")
    (line,) = _lines(inv.id)
    assert line.article_id == aid


def test_import_buttons_guard_against_double_submit(configured, mock, spools, make_draft):
    iid = make_draft()
    mock.get("/api/v1/archives/").respond(json=fixture("archives.json"))
    _mock_archives(mock)
    for page in (configured.get(f"/bambuddy/archive?rechnung={iid}").text,
                 configured.get(f"/bambuddy/import/102?rechnung={iid}").text):
        forms = [f for f in page.split("<form")[1:] if 'method="post"' in f and "/logout" not in f]
        assert forms and all("data-submit-once" in f for f in forms)


def test_import_pages_mark_the_right_sidebar_section(auth_client, make_draft):
    iid = make_draft()
    for url, section in ((f"/bambuddy/archive?rechnung={iid}", "/rechnungen"),
                         ("/bambuddy/archive?rechnung=neu", "/rechnungen"),
                         ("/bambuddy/archive", "/artikel")):
        page = auth_client.get(url).text
        assert f'href="{section}" aria-current="page"' in page, url
