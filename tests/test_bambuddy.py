import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from app import filaments as fil_mod
from app.bambuddy import (
    ArchiveItem,
    archive_minutes,
    BambuddyClient,
    BambuddyError,
    CatalogFilament,
    client_from_settings,
)
from app.db import SessionLocal
from app.filaments import (
    BAMBUDDY_DOWN_HINT,
    FilamentOption,
    list_filaments,
    match_filament,
    resolve_filament_price,
)
from app.models import AppSettings, Article, LocalFilament

D = Decimal
BASE = "http://bambuddy.test:8000"
KEY = "bb_secretkey_abcd1234"
FIXTURES = Path(__file__).parent / "fixtures" / "bambuddy"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_client(**kw) -> BambuddyClient:
    return BambuddyClient(BASE, KEY, **kw)


@pytest.fixture
def mock():
    with respx.mock(base_url=BASE, assert_all_called=False) as m:
        yield m


# ---- client -------------------------------------------------------------------------------


def test_list_archives_maps_fields(mock):
    mock.get("/api/v1/archives/").respond(json=fixture("archives.json"))
    items = make_client().list_archives()
    assert [i.id for i in items] == [101, 102, 103]
    vase, halter, dose = items
    assert isinstance(vase, ArchiveItem)
    assert vase.name == "Muster-Vase"
    assert vase.grams == D("42.5") and vase.print_minutes == D("120")
    assert vase.filament_type == "PLA" and vase.content_hash == "hash-vase-0001"
    assert vase.created_at is not None and vase.created_at.year == 2026
    assert halter.name == "halter_klein.gcode.3mf"  # print_name missing -> filename
    assert halter.print_minutes == D("30.5")
    assert dose.grams is None and dose.print_minutes is None and dose.content_hash is None
    assert dose.created_at is None


def test_list_archives_sends_limit_and_offset(mock):
    route = mock.get("/api/v1/archives/").respond(json=[])
    make_client().list_archives(limit=5, offset=10)
    params = dict(route.calls.last.request.url.params)
    assert params["limit"] == "5" and params["offset"] == "10"


def test_api_key_sent_as_header(mock):
    route = mock.get("/api/v1/archives/").respond(json=[])
    make_client().list_archives()
    assert route.calls.last.request.headers["X-API-Key"] == KEY
    assert KEY not in str(route.calls.last.request.url)


def test_base_url_trailing_slash_is_tolerated(mock):
    route = mock.get("/api/v1/archives/").respond(json=[])
    BambuddyClient(BASE + "/", KEY).list_archives()
    assert route.called


def test_timeout_raises_bambuddy_error(mock):
    mock.get("/api/v1/archives/").mock(side_effect=httpx.TimeoutException("zu langsam"))
    with pytest.raises(BambuddyError) as err:
        make_client().list_archives()
    assert "antwortet nicht" in str(err.value)


def test_connection_error_raises_bambuddy_error(mock):
    mock.get("/api/v1/archives/").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(BambuddyError, match="nicht erreichbar"):
        make_client().list_archives()


@pytest.mark.parametrize("status", [401, 403])
def test_401_raises_without_leaking_key(mock, status):
    mock.get("/api/v1/archives/").respond(status, json={"detail": f"bad key {KEY}"})
    client = make_client()
    with pytest.raises(BambuddyError) as err:
        client.list_archives()
    assert KEY not in str(err.value) and KEY not in repr(err.value)
    assert "API-Key" in str(err.value)
    assert KEY not in repr(client) and KEY not in str(client)


def test_server_error_and_bad_json(mock):
    mock.get("/api/v1/archives/").respond(500, text="boom")
    with pytest.raises(BambuddyError, match="500"):
        make_client().list_archives()
    mock.get("/api/v1/archives/").respond(200, text="<html>kein json</html>")
    with pytest.raises(BambuddyError, match="Antwort"):
        make_client().list_archives()
    mock.get("/api/v1/archives/").respond(200, json={"unerwartet": True})
    with pytest.raises(BambuddyError, match="Antwort"):
        make_client().list_archives()


def test_failure_is_remembered_for_the_lifetime_of_the_client(mock):
    route = mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.TimeoutException("x"))
    client = make_client()
    for _ in range(3):
        with pytest.raises(BambuddyError):
            client.list_filaments()
    assert route.call_count == 1  # one request per page, not one per article
    assert client.last_error is not None


def test_list_filaments_maps_catalog(mock):
    mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))
    items = make_client().list_filaments()
    assert [i.id for i in items] == [7, 8]  # entry without a price is skipped
    assert isinstance(items[0], CatalogFilament)
    assert items[0].cost_per_kg == D("22.9") and items[0].brand == "Musterfila"
    assert items[1].brand is None and items[1].cost_per_kg == D("26")


def test_thumbnail_uses_media_token(mock):
    token_route = mock.post("/api/v1/auth/media-token").respond(json={"token": "tok-1"})
    thumb = mock.get("/api/v1/archives/101/thumbnail").respond(
        content=PNG, headers={"content-type": "image/png"}
    )
    client = make_client()
    data, ctype = client.get_thumbnail(101)
    assert data == PNG and ctype == "image/png"
    assert token_route.calls.last.request.headers["X-API-Key"] == KEY
    assert thumb.calls.last.request.url.params["token"] == "tok-1"
    client.get_thumbnail(101)
    assert token_route.call_count == 1  # token is reused


def test_thumbnail_token_is_renewed_after_401(mock):
    tokens = iter(["tok-old", "tok-new"])
    token_route = mock.post("/api/v1/auth/media-token").mock(
        side_effect=lambda request: httpx.Response(200, json={"token": next(tokens)})
    )

    def thumb(request):
        if request.url.params.get("token") == "tok-new":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        return httpx.Response(401)

    mock.get("/api/v1/archives/101/thumbnail").mock(side_effect=thumb)
    data, _ = make_client().get_thumbnail(101)
    assert data == PNG and token_route.call_count == 2


def test_thumbnail_rejects_non_image(mock):
    mock.post("/api/v1/auth/media-token").respond(json={"token": "t"})
    mock.get("/api/v1/archives/101/thumbnail").respond(
        content=b"<script>alert(1)</script>", headers={"content-type": "text/html"}
    )
    with pytest.raises(BambuddyError, match="Bild"):
        make_client().get_thumbnail(101)


def test_media_token_with_unknown_shape_raises(mock):
    mock.post("/api/v1/auth/media-token").respond(json={"unbekannt": 1})
    with pytest.raises(BambuddyError, match="Token"):
        make_client().get_thumbnail(101)


def test_test_connection_ok_and_failure(mock):
    mock.get("/api/v1/archives/").respond(json=[])
    assert make_client().test_connection()  # non-empty text
    mock.get("/api/v1/archives/").respond(401)
    with pytest.raises(BambuddyError):
        make_client().test_connection()


def test_client_from_settings():
    assert client_from_settings(AppSettings(bambuddy_url="", bambuddy_api_key="k")) is None
    assert client_from_settings(AppSettings(bambuddy_url=BASE, bambuddy_api_key="")) is None
    client = client_from_settings(AppSettings(bambuddy_url=BASE + "/", bambuddy_api_key=KEY))
    assert isinstance(client, BambuddyClient) and client.base_url == BASE


def test_get_archive_maps_fields(mock):
    item = fixture("archives.json")[0]
    mock.get("/api/v1/archives/101").respond(json=item)
    archive = make_client().get_archive(101)
    assert archive.id == 101 and archive.name == "Muster-Vase" and archive.grams == D("42.5")
    assert archive.content_hash == "hash-vase-0001" and archive_minutes(archive) == 120
    mock.get("/api/v1/archives/999").respond(404)
    client = make_client()
    with pytest.raises(BambuddyError, match="nicht"):
        client.get_archive(999)
    assert client.last_error is None  # a missing archive is not a connection problem
    mock.get("/api/v1/archives/5").respond(json=["nope"])
    with pytest.raises(BambuddyError, match="Antwort"):
        make_client().get_archive(5)


def test_decoding_error_becomes_bambuddy_error(mock):
    mock.get("/api/v1/archives/").mock(side_effect=httpx.DecodingError("kaputt"))
    with pytest.raises(BambuddyError, match="nicht gelesen"):
        make_client().list_archives()


def test_non_ascii_key_becomes_bambuddy_error_without_leak(mock):
    key = "schlüssel-1234567890"
    mock.get("/api/v1/archives/").respond(json=[])
    with pytest.raises(BambuddyError) as err:
        BambuddyClient(BASE, key).list_archives()
    assert key not in str(err.value)


@pytest.mark.parametrize("kind", ["json", "shape", "http404", "http400"])
def test_other_failures_are_remembered_too(mock, kind):
    route = mock.get("/api/v1/filament-catalog/")
    if kind == "json":
        route.respond(200, text="<html>")
    elif kind == "shape":
        route.respond(200, json={"x": 1})
    else:
        route.respond(int(kind[4:]))
    client = make_client()
    for _ in range(3):
        with pytest.raises(BambuddyError):
            client.list_filaments()
    assert route.call_count == 1


# ---- filament list, cache, matching -------------------------------------------------------


def test_filaments_from_catalog_plus_local(client, mock):
    mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))
    with SessionLocal() as db:
        db.add(LocalFilament(name="PLA Lokal", price_per_kg=D("19"), is_default=True))
        db.commit()
        options, note = list_filaments(db, make_client())
    assert note is None
    assert [(o.source, o.ref) for o in options] == [("bambuddy", "7"), ("bambuddy", "8"), ("local", "1")]
    assert options[0].price_per_kg == D("22.9") and options[0].type == "PLA"
    assert "Musterfila" in options[0].name


def test_filaments_fallback_to_local_when_down(client, mock):
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.ConnectError("down"))
    with SessionLocal() as db:
        db.add(LocalFilament(name="PLA Lokal", price_per_kg=D("19")))
        db.commit()
        options, note = list_filaments(db, make_client())
    assert note == BAMBUDDY_DOWN_HINT
    assert "lokale Filamentliste" in note
    assert [o.source for o in options] == ["local"]


def test_catalog_is_cached_for_five_minutes(client, mock, monkeypatch):
    route = mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))
    clock = [1000.0]
    monkeypatch.setattr(fil_mod, "_now", lambda: clock[0])
    with SessionLocal() as db:
        list_filaments(db, make_client())
        list_filaments(db, make_client())  # another client object, same base_url
        assert route.call_count == 1
        clock[0] += 299
        list_filaments(db, make_client())
        assert route.call_count == 1
        clock[0] += 2
        list_filaments(db, make_client())
        assert route.call_count == 2


def test_resolve_price_uses_catalog_and_updates_fallback(client, mock):
    mock.get("/api/v1/filament-catalog/").respond(json=fixture("filament_catalog.json"))
    with SessionLocal() as db:
        art = Article(kind="print", name="X", filament_source="bambuddy", filament_ref="7",
                      filament_name="alt", filament_price_per_kg=D("18"))
        assert resolve_filament_price(db, art, make_client()) == D("22.9")
        assert art.filament_price_per_kg == D("22.9")
        gone = Article(kind="print", name="Y", filament_source="bambuddy", filament_ref="99",
                       filament_price_per_kg=D("18"))
        assert resolve_filament_price(db, gone, make_client()) == D("18")  # not in catalog


def test_resolve_price_falls_back_when_bambuddy_down(client, mock):
    mock.get("/api/v1/filament-catalog/").mock(side_effect=httpx.TimeoutException("x"))
    with SessionLocal() as db:
        art = Article(kind="print", name="X", filament_source="bambuddy", filament_ref="7",
                      filament_price_per_kg=D("18"))
        assert resolve_filament_price(db, art, make_client()) == D("18")


def test_match_filament_by_type_case_insensitive():
    opts = [
        FilamentOption("local", "1", "Irgendwas", D("1")),
        FilamentOption("bambuddy", "8", "PETG Grau", D("26"), "PETG"),
        FilamentOption("bambuddy", "7", "PLA Weiß", D("22"), "PLA"),
        FilamentOption("bambuddy", "9", "PLA Schwarz", D("21"), "PLA"),
    ]
    assert match_filament(opts, "pla", None).ref == "7"  # first hit
    assert match_filament(opts, "PETG", "#fff").ref == "8"
    assert match_filament(opts, "ABS", None) is None
    assert match_filament(opts, None, None) is None
    local_only = [FilamentOption("local", "1", "PLA Weiß", D("20"))]
    assert match_filament(local_only, "PLA", None).ref == "1"  # type found in the name
