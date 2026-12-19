"""Reiter Filament (round 2, Task 5)."""

import time
from datetime import datetime
from decimal import Decimal

import httpx
import pytest
import respx

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.models import AppSettings, Article, FilamentSort
from app.settings_service import get_settings

D = Decimal
BASE = "http://bambuddy.test:8000"
KEY = "bb_secretkey_abcd1234"
SPOOLS = f"{BASE}/api/v1/inventory/spools"
NOW = datetime(2026, 12, 19, 12, 0)


@pytest.fixture
def mock():
    with respx.mock(assert_all_called=False) as m:
        yield m


@pytest.fixture
def configured(auth_client):
    with SessionLocal() as db:
        s = get_settings(db)
        s.bambuddy_url, s.bambuddy_api_key = BASE, KEY
        db.commit()
    return auth_client


def spool(id=1, brand="Musterfila", material="PLA", color="Weiß", cost=22.9, used=0, **over):
    return {"id": id, "brand": brand, "material": material, "subtype": "", "color_name": color,
            "rgba": "FFFFFFFF", "label_weight": 1000, "weight_used": used, "cost_per_kg": cost,
            **over}  # fmt: skip


def add_sort(source="local", brand="", material="PLA", subtype="", color="Rot", price="20",
             remaining=None, **over):
    with SessionLocal() as db:
        row = FilamentSort(
            key=sort_key(brand, material, subtype, color), source=source, brand=brand,
            material=material, subtype=subtype, color=color,
            price_per_kg=None if price is None else D(price), remaining_g=remaining, **over,
        )  # fmt: skip
        db.add(row)
        db.commit()
        return row.id, row.key


def add_article(key, name="Vase"):
    with SessionLocal() as db:
        db.add(Article(kind="print", name=name, grams=D("10"), print_minutes=10, labor_minutes=0,
                       pieces_per_plate=1, filament_source="sort", filament_ref=key,
                       filament_name="x", filament_price_per_kg=D("20")))  # fmt: skip
        db.commit()


def local_form(**over):
    data = {"brand": "Muster", "material": "PLA", "subtype": "Basic", "color": "Rot",
            "price_per_kg": "19,90", "remaining_g": "800"}  # fmt: skip
    data.update(over)
    return data


def test_filament_page_lists_sorts_with_flags(configured, mock):
    mock.get(SPOOLS).respond(json=[
        spool(1, color="Weiß"),
        spool(2, color="Weiß", cost=25.0),  # price mismatch
        spool(3, color="Schwarz", used=900),  # 100 g left: knapp
    ])  # fmt: skip
    add_sort(material="PETG", color="Grau", remaining=5000)  # local, plain
    add_sort(brand="Musterfila", material="PLA", color="Weiß", remaining=10)  # overridden
    add_sort(source="bambuddy", brand="Weg", material="ABS", color="Blau", stale=True,
             remaining=0, spool_count=0)  # fmt: skip
    r = configured.get("/filament")
    assert r.status_code == 200
    text = r.text
    for flag in ("lokal", "überschrieben", "nicht mehr in Bambuddy", "Preise weichen ab", "knapp"):
        assert flag in text, flag
    assert "Stand:" in text and "Mit Bambuddy abgleichen" in text
    assert "<thead>" in text and "<tbody>" in text
    assert "Musterfila" in text and "Schwarz" in text


def test_filament_page_unknown_stock_shows_dash_without_knapp(auth_client):
    add_sort(material="PLA", color="Rot", remaining=None)
    r = auth_client.get("/filament")
    assert r.status_code == 200
    assert ">knapp</span>" not in r.text and "abgleichen" not in r.text  # no Bambuddy: no sync button
    assert "–" in r.text


def test_sync_button_forces_sync(configured, mock):
    route = mock.get(SPOOLS).respond(json=[spool(1)])
    configured.get("/filament")  # fresh sync (first page open)
    assert route.call_count == 1
    configured.get("/filament")  # still fresh: no new call
    assert route.call_count == 1
    r = configured.post("/filament/abgleichen", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/filament"
    assert route.call_count == 2


def test_bambuddy_down_shows_last_copy_and_reason(configured, mock):
    add_sort(source="bambuddy", brand="Musterfila", material="PLA", color="Weiß",
             remaining=700, spool_count=1)  # fmt: skip
    mock.get(SPOOLS).mock(side_effect=httpx.ConnectError("down"))
    started = time.monotonic()
    r = configured.get("/filament")
    r2 = configured.get("/filament")
    assert time.monotonic() - started < 6
    assert r.status_code == 200 and r2.status_code == 200
    assert "Musterfila" in r.text  # last copy
    with SessionLocal() as db:
        note = get_settings(db).filament_sync_note
    assert note and note in r.text
    assert KEY not in r.text
    assert configured.post("/filament/abgleichen", follow_redirects=False).status_code == 303


def test_local_sort_crud_and_validation(auth_client):
    r = auth_client.get("/filament/neu")
    assert r.status_code == 200 and 'name="csrf_token"' in r.text
    r = auth_client.post("/filament/neu", data=local_form(), follow_redirects=False)
    assert r.status_code == 303
    key = sort_key("Muster", "PLA", "Basic", "Rot")
    with SessionLocal() as db:
        row = db.query(FilamentSort).one()
        assert (row.source, row.key, row.price_per_kg, row.remaining_g) == (
            "local", key, D("19.90"), 800)  # fmt: skip
        sid = row.id
    # duplicate local key refused
    r = auth_client.post("/filament/neu", data=local_form())
    assert r.status_code == 422 and 'role="alert"' in r.text
    # validation
    for bad in (
        {"material": ""}, {"material": "--"}, {"price_per_kg": ""}, {"price_per_kg": "-1"},
        {"price_per_kg": "x"}, {"price_per_kg": "1,23456"}, {"remaining_g": "-5"},
        {"remaining_g": "1,5"}, {"brand": "x" * 101},
    ):  # fmt: skip
        r = auth_client.post("/filament/neu", data=local_form(color="Blau", **bad))
        assert r.status_code == 422, bad
    with SessionLocal() as db:
        assert db.query(FilamentSort).count() == 1
    # empty remaining stays unknown; 4 decimals ok
    r = auth_client.post("/filament/neu", follow_redirects=False,
                         data=local_form(color="Grün", price_per_kg="12,3456", remaining_g=""))
    assert r.status_code == 303
    with SessionLocal() as db:
        gruen = db.query(FilamentSort).filter_by(color="Grün").one()
        assert gruen.remaining_g is None and gruen.price_per_kg == D("12.3456")
    # edit page shows the values; update changes key and moves article references
    r = auth_client.get(f"/filament/{sid}")
    assert r.status_code == 200 and "19,9" in r.text
    add_article(key)
    r = auth_client.post(f"/filament/{sid}", data=local_form(color="Dunkelrot"),
                         follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    new_key = sort_key("Muster", "PLA", "Basic", "Dunkelrot")
    with SessionLocal() as db:
        assert db.get(FilamentSort, sid).key == new_key
        assert db.query(Article).one().filament_ref == new_key
    # renaming onto another local sort's key is refused
    r = auth_client.post(f"/filament/{sid}", data=local_form(color="Grün"))
    assert r.status_code == 422
    with SessionLocal() as db:
        assert db.get(FilamentSort, sid).key == new_key
    # delete: confirm page, then POST (article uses it -> 409, afterwards free -> gone)
    assert auth_client.get(f"/filament/{sid}/loeschen").status_code == 409
    assert auth_client.post(f"/filament/{sid}/loeschen").status_code == 409
    with SessionLocal() as db:
        db.query(Article).delete()
        db.commit()
    assert auth_client.get(f"/filament/{sid}/loeschen").status_code == 200
    r = auth_client.post(f"/filament/{sid}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(FilamentSort, sid) is None
    assert auth_client.get(f"/filament/{sid}").status_code == 404


def test_cannot_delete_sort_used_by_article(auth_client):
    sid, key = add_sort(material="PETG", color="Grau")
    add_article(key, "Vase")
    add_article(key, "Schale")
    r = auth_client.post(f"/filament/{sid}/loeschen")
    assert r.status_code == 409 and "2 Artikel" in r.text
    # stale Bambuddy sort: same rule
    bid, bkey = add_sort(source="bambuddy", material="ABS", color="Blau", stale=True,
                         remaining=0)  # fmt: skip
    add_article(bkey)
    assert auth_client.post(f"/filament/{bid}/loeschen").status_code == 409
    with SessionLocal() as db:
        db.query(Article).filter_by(filament_ref=bkey).delete()
        db.commit()
    assert auth_client.post(f"/filament/{bid}/loeschen", follow_redirects=False).status_code == 303
    # a local sort shadowed by a Bambuddy sort of the same key is not what articles use
    lid, lkey = add_sort(brand="Musterfila", material="PLA", color="Weiß")
    add_sort(source="bambuddy", brand="Musterfila", material="PLA", color="Weiß", remaining=0)
    add_article(lkey)
    assert auth_client.post(f"/filament/{lid}/loeschen", follow_redirects=False).status_code == 303


def test_bambuddy_sort_not_editable(auth_client):
    bid, _ = add_sort(source="bambuddy", brand="Musterfila", material="PLA", color="Weiß",
                      remaining=100)  # fmt: skip
    assert auth_client.get(f"/filament/{bid}").status_code == 409
    r = auth_client.post(f"/filament/{bid}", data=local_form())
    assert r.status_code == 409
    with SessionLocal() as db:
        assert db.get(FilamentSort, bid).brand == "Musterfila"
    # a live (not stale) Bambuddy sort cannot be deleted either
    assert auth_client.post(f"/filament/{bid}/loeschen").status_code == 409
    assert auth_client.get("/filament/99999").status_code == 404


def test_filament_requires_login(client):
    assert client.get("/filament", follow_redirects=False).status_code in (303, 307)


def test_settings_has_low_threshold_and_no_local_filament_list(auth_client):
    r = auth_client.get("/einstellungen")
    assert "Filament knapp ab" in r.text
    assert "Filamente (lokal)" not in r.text
    assert auth_client.post("/einstellungen/filamente", data={"name": "x", "price_per_kg": "1"}
                            ).status_code in (404, 405)  # fmt: skip


def test_changing_bambuddy_connection_clears_stale_sync_note(configured, mock):
    with SessionLocal() as db:
        get_settings(db).filament_sync_note = "Alter Grund XYZ"
        db.commit()
    r = configured.post("/einstellungen/bambuddy",
                        data={"bambuddy_url": "http://bambuddy2.test:8000", "bambuddy_api_key": ""})
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        assert get_settings(db).filament_sync_note is None


def test_removing_key_clears_note_and_page_hides_stored_note_without_client(configured):
    with SessionLocal() as db:
        get_settings(db).filament_sync_note = "Alter Grund XYZ"
        db.commit()
    r = configured.post("/einstellungen/bambuddy/key-entfernen")
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        assert get_settings(db).filament_sync_note is None
        get_settings(db).filament_sync_note = "Alter Grund XYZ"  # stored note, but no client
        db.commit()
    assert "Alter Grund XYZ" not in configured.get("/filament").text


def test_level_bar_only_for_inventory_sorts_with_spools_and_is_clamped(configured):
    add_sort(source="bambuddy", brand="Musterfila", material="PLA", color="Weiß",
             remaining=700, spool_count=1)  # fmt: skip
    add_sort(source="bambuddy", brand="Musterfila", material="PETG", color="Blau",
             remaining=5000, spool_count=1)  # more than 1 kg per spool: clamp  # fmt: skip
    add_sort(source="local", material="ABS", color="Grau", remaining=800)
    html = configured.get("/filament").text
    assert html.count('class="meter') == 2  # not for the local sort
    assert "ca. Füllstand bei 1-kg-Spulen" in html
    assert "width: 70%" in html and "width: 100%" in html
    assert "width: 500%" not in html


def test_filament_search_placeholder_is_short(auth_client):
    assert 'placeholder="Sorte suchen …"' in auth_client.get("/filament").text
