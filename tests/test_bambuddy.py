import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from app.bambuddy import (
    ArchiveItem,
    archive_minutes,
    BambuddyClient,
    BambuddyError,
    client_from_settings,
)
from app.models import AppSettings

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
    route = mock.get("/api/v1/inventory/spools").mock(side_effect=httpx.TimeoutException("x"))
    client = make_client()
    for _ in range(3):
        with pytest.raises(BambuddyError):
            client.list_spools()
    assert route.call_count == 1  # one request per page, not one per article
    assert client.last_error is not None


def _needs_token(request):
    if request.url.params.get("token") == "tok-1":
        return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
    return httpx.Response(401)


def test_thumbnail_api_key_alone_is_tried_first(mock):
    token_route = mock.post("/api/v1/auth/media-token").respond(json={"token": "tok-1"})
    thumb = mock.get("/api/v1/archives/101/thumbnail").respond(
        content=PNG, headers={"content-type": "image/png"}
    )
    data, _ = make_client().get_thumbnail(101)
    assert data == PNG and token_route.call_count == 0
    assert thumb.calls.last.request.headers["X-API-Key"] == KEY
    assert "token" not in thumb.calls.last.request.url.params


def test_thumbnail_forbidden_everywhere_gives_reason(mock):
    mock.post("/api/v1/auth/media-token").respond(401)
    mock.get("/api/v1/archives/101/thumbnail").respond(403)
    with pytest.raises(BambuddyError) as exc:
        make_client().get_thumbnail(101)
    assert exc.value.reason == "Key darf Bilder nicht lesen"


def test_thumbnail_down_gives_reason(mock):
    mock.get("/api/v1/archives/101/thumbnail").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(BambuddyError) as exc:
        make_client().get_thumbnail(101)
    assert exc.value.reason == "Bambuddy nicht erreichbar"


def test_thumbnail_uses_media_token(mock):
    token_route = mock.post("/api/v1/auth/media-token").respond(json={"token": "tok-1"})
    thumb = mock.get("/api/v1/archives/101/thumbnail").mock(side_effect=_needs_token)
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
    mock.get("/api/v1/archives/101/thumbnail").respond(401)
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
    route = mock.get("/api/v1/inventory/spools")
    if kind == "json":
        route.respond(200, text="<html>")
    elif kind == "shape":
        route.respond(200, json={"x": 1})
    else:
        route.respond(int(kind[4:]))
    client = make_client()
    for _ in range(3):
        with pytest.raises(BambuddyError):
            client.list_spools()
    assert route.call_count == 1
