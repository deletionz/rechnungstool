import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from app.bambuddy import BambuddyClient, BambuddyError, Spool, reset_runtime_state
from app.db import SessionLocal
from app.filament_sorts import (
    build_sorts,
    ensure_fresh_sorts,
    find_sort,
    low_sorts,
    selectable_sorts,
    sort_key,
    sync_sorts,
)
from app.models import FilamentSort
from app.settings_service import get_settings

D = Decimal
BASE = "http://bambuddy.test:8000"
KEY = "bb_secretkey_abcd1234"
URL = f"{BASE}/api/v1/inventory/spools"
FIXTURES = Path(__file__).parent / "fixtures" / "bambuddy"
NOW = datetime(2026, 12, 19, 12, 0)


def spools_json():
    return json.loads((FIXTURES / "spools.json").read_text(encoding="utf-8"))


def spool(id=1, brand="Muster", material="PLA", subtype="Basic", color_name="Rot", rgba=None,
          label_weight=1000, weight_used="0", cost=None, archived=False) -> Spool:
    return Spool(id=id, brand=brand, material=material, subtype=subtype, color_name=color_name,
                 rgba=rgba, label_weight=label_weight, weight_used=D(weight_used),
                 cost_per_kg=None if cost is None else D(cost), archived=archived)


@pytest.fixture
def mock():
    with respx.mock(base_url=BASE, assert_all_called=False) as m:
        yield m


def make_client() -> BambuddyClient:
    return BambuddyClient(BASE, KEY)


def sorts_by_key(db, source="bambuddy"):
    return {r.key: r for r in db.query(FilamentSort).filter_by(source=source)}


# ---- pure ------------------------------------------------------------------------------

def test_sort_key_normalizes():
    assert sort_key(" Bambu Lab ", "PLA", "Basic", "Schwarz") == sort_key(
        "bambu  lab", "pla", "basic", "SCHWARZ")


def test_build_sorts_groups_and_takes_highest_price():
    out = build_sorts([spool(1, cost="19.99"), spool(2, brand=" muster ", cost="15.00")])
    assert len(out) == 1
    s = out[0]
    assert s.price_per_kg == D("19.99") and s.price_mismatch is True and s.spool_count == 2
    assert s.brand == "Muster" and s.remaining_g == 2000


def test_equal_prices_are_no_mismatch():
    out = build_sorts([spool(1, cost="19.99"), spool(2, cost="19.990")])
    assert out[0].price_mismatch is False


def test_build_sorts_uses_rgba_when_no_color_name():
    out = build_sorts([spool(color_name="", rgba="808080FF")])
    assert out[0].color == "808080FF"


def test_archived_spool_gives_price_but_no_stock():
    out = build_sorts([spool(cost="19.99", archived=True)])
    assert out[0].price_per_kg == D("19.99")
    assert out[0].remaining_g == 0 and out[0].spool_count == 0


def test_remaining_never_negative():
    out = build_sorts([spool(label_weight=1000, weight_used="1200")])
    assert out[0].remaining_g == 0


def test_remaining_rounds_down_and_missing_label_weight_is_zero():
    out = build_sorts([spool(1, weight_used="250.9"), spool(2, label_weight=None)])
    assert out[0].remaining_g == 749 and out[0].spool_count == 2


def test_no_price_anywhere_gives_none():
    assert build_sorts([spool(cost=None)])[0].price_per_kg is None


def test_build_sorts_ordered_by_brand_material_color():
    out = build_sorts([spool(1, brand="b"), spool(2, brand="A", color_name="z"),
                       spool(3, brand="A", color_name="Y")])
    assert [s.color for s in out] == ["Y", "z", "Rot"]


# ---- client ----------------------------------------------------------------------------

def test_list_spools_parses_fixture_and_skips_malformed(mock):
    route = mock.get("/api/v1/inventory/spools").respond(200, json=spools_json())
    out = make_client().list_spools()
    assert [s.id for s in out] == [1, 2, 3, 4]
    assert route.calls[0].request.url.params["include_archived"] == "true"
    assert route.calls[0].request.headers["X-API-Key"] == KEY
    assert out[0].cost_per_kg == D("19.99") and out[2].cost_per_kg is None
    assert out[3].archived is True and out[0].archived is False


def test_list_spools_tolerates_wrong_types(mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=[
        {"id": 1, "brand": 5, "material": None, "label_weight": "abc", "weight_used": -3,
         "cost_per_kg": 0, "archived": True}])
    (s,) = make_client().list_spools()
    assert s.brand == "" and s.material == "" and s.label_weight is None
    assert s.weight_used == 0 and s.cost_per_kg is None and s.archived is True


def test_list_spools_403_message_and_no_key_leak(mock, caplog):
    mock.get("/api/v1/inventory/spools").respond(403)
    with pytest.raises(BambuddyError) as exc:
        make_client().list_spools()
    assert "Spuleninventar nicht lesen" in str(exc.value)
    assert KEY not in str(exc.value) and KEY not in caplog.text


# ---- sync ------------------------------------------------------------------------------

def test_sync_creates_updates_and_marks_vanished_stale_keeping_price(client, mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=spools_json())
    with SessionLocal() as db:
        assert sync_sorts(db, make_client(), NOW) is None
        rows = sorts_by_key(db)
        assert len(rows) == 3
        black = rows[sort_key("Musterfila", "PLA", "Basic", "Schwarz")]
        assert black.price_per_kg == D("19.99") and black.price_mismatch is True
        assert black.remaining_g == 1749 and black.spool_count == 2 and black.synced_at == NOW
        assert rows[sort_key("Musterfila", "PETG", "", "808080FF")].remaining_g == 0
        assert get_settings(db).filament_synced_at == NOW

    mock.get("/api/v1/inventory/spools").respond(200, json=spools_json()[:1])
    later = NOW + timedelta(hours=1)
    with SessionLocal() as db:
        assert sync_sorts(db, make_client(), later) is None
        rows = sorts_by_key(db)
        assert rows[sort_key("Musterfila", "PLA", "Basic", "Schwarz")].stale is False
        gone = rows[sort_key("Musterfila", "TPU", "", "Rot")]
        assert gone.stale is True and gone.price_per_kg == D("29.5")


def test_sync_with_zero_spools_counts_as_success(client, mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=[])
    with SessionLocal() as db:
        assert sync_sorts(db, make_client(), NOW) is None
        assert get_settings(db).filament_synced_at == NOW


def test_sync_never_touches_local_rows(client, mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=spools_json()[:1])
    key = sort_key("Musterfila", "PLA", "Basic", "Schwarz")
    with SessionLocal() as db:
        db.add(FilamentSort(key=key, source="local", price_per_kg=D("9"), remaining_g=7))
        db.add(FilamentSort(key="x", source="local"))
        db.commit()
        sync_sorts(db, make_client(), NOW)
        loc = sorts_by_key(db, "local")
        assert loc[key].price_per_kg == D("9") and loc[key].remaining_g == 7
        assert loc["x"].stale is False and loc["x"].synced_at is None
        assert len(sorts_by_key(db)) == 1


def test_sync_failure_keeps_sorts_and_stores_reason(client, mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=spools_json()[:1])
    with SessionLocal() as db:
        sync_sorts(db, make_client(), NOW)
    mock.get("/api/v1/inventory/spools").respond(403)
    with SessionLocal() as db:
        note = sync_sorts(db, make_client(), NOW + timedelta(hours=1))
        assert note and "Spuleninventar nicht lesen" in note
        assert get_settings(db).filament_sync_note == note
        assert get_settings(db).filament_synced_at == NOW
        (row,) = sorts_by_key(db).values()
        assert row.stale is False and row.synced_at == NOW
    reset_runtime_state()  # the 403 paused Bambuddy for 60 s
    mock.get("/api/v1/inventory/spools").respond(200, json=[])
    with SessionLocal() as db:
        assert sync_sorts(db, make_client(), NOW + timedelta(hours=2)) is None
        assert get_settings(db).filament_sync_note is None


def test_sync_accepts_tz_aware_now(client, mock):
    mock.get("/api/v1/inventory/spools").respond(200, json=[])
    aware = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)  # 12:00 in Europe/Berlin (winter)
    with SessionLocal() as db:
        sync_sorts(db, make_client(), aware)
        assert get_settings(db).filament_synced_at == NOW


def test_ensure_fresh_skips_within_max_age_and_during_pause(client, mock):
    route = mock.get("/api/v1/inventory/spools").respond(200, json=spools_json()[:1])
    with SessionLocal() as db:
        assert ensure_fresh_sorts(db, make_client(), NOW) is None
        assert route.call_count == 1
        assert ensure_fresh_sorts(db, make_client(), NOW + timedelta(seconds=299)) is None
        assert route.call_count == 1
        assert ensure_fresh_sorts(db, make_client(), NOW + timedelta(seconds=301)) is None
        assert route.call_count == 2

    route.mock(side_effect=httpx.ConnectError("x"))
    before = route.call_count
    later = NOW + timedelta(hours=1)
    with SessionLocal() as db:
        note = ensure_fresh_sorts(db, make_client(), later)
        assert note and "nicht erreichbar" in note and route.call_count == before + 1
        # new client object (next request), still inside the pause: no transport call
        assert ensure_fresh_sorts(db, make_client(), later + timedelta(seconds=10)) == note
        assert route.call_count == before + 1


def test_ensure_fresh_zero_spools_not_resynced_every_time(client, mock):
    route = mock.get("/api/v1/inventory/spools").respond(200, json=[])
    with SessionLocal() as db:
        ensure_fresh_sorts(db, make_client(), NOW)
        ensure_fresh_sorts(db, make_client(), NOW + timedelta(seconds=5))
    assert route.call_count == 1


def test_ensure_fresh_without_client_returns_stored_note(client):
    with SessionLocal() as db:
        assert ensure_fresh_sorts(db, None, NOW) is None


# ---- selection -------------------------------------------------------------------------

def test_local_sort_overridden_by_bambuddy_sort_with_same_key(client):
    with SessionLocal() as db:
        db.add_all([
            FilamentSort(key="a", source="bambuddy", brand="B", material="PLA", price_per_kg=D("1"),
                         stale=True),
            FilamentSort(key="a", source="local", brand="B", material="PLA", price_per_kg=D("2")),
            FilamentSort(key="c", source="local", brand="A", material="PLA", color="x"),
        ])
        db.commit()
        got = selectable_sorts(db)
        assert [(r.key, r.source) for r in got] == [("c", "local"), ("a", "bambuddy")]
        assert find_sort(db, "a").source == "bambuddy" and find_sort(db, "a").price_per_kg == D("1")
        assert find_sort(db, "c").source == "local"
        assert find_sort(db, "zzz") is None


def test_low_sorts_threshold(client):
    with SessionLocal() as db:
        db.add_all([
            FilamentSort(key="low", source="bambuddy", spool_count=1, remaining_g=100),
            FilamentSort(key="ok", source="bambuddy", spool_count=1, remaining_g=250),
            FilamentSort(key="empty", source="bambuddy", spool_count=0, remaining_g=0),
            FilamentSort(key="stale", source="bambuddy", spool_count=1, remaining_g=1, stale=True),
            FilamentSort(key="loc", source="local", remaining_g=100),
            FilamentSort(key="loc_unknown", source="local"),
        ])
        db.commit()
        assert {r.key for r in low_sorts(db, 250)} == {"low", "loc"}


def test_stale_sort_becomes_fresh_when_it_reappears(client, mock):
    route = mock.get("/api/v1/inventory/spools").respond(200, json=[])
    key = sort_key("Musterfila", "PLA", "Basic", "Schwarz")
    with SessionLocal() as db:
        db.add(FilamentSort(key=key, source="bambuddy", stale=True, remaining_g=0))
        db.commit()
        route.respond(200, json=spools_json()[:1])
        assert sync_sorts(db, make_client(), NOW) is None
        row = sorts_by_key(db)[key]
        assert row.stale is False and row.remaining_g == 749 and row.synced_at == NOW
