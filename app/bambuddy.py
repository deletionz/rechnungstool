"""Read-only client for the optional Bambuddy connection (API `<url>/api/v1`, header `X-API-Key`).

Every failure (timeout, connection, 401/403, bad JSON, unexpected shape) becomes a
`BambuddyError` with a German message that is safe to show: the API key never appears in
messages, logs or `repr`. A client object lives for one request; after the first transport or
authentication failure it refuses to try again (`last_error`), so a hanging Bambuddy costs at
most one timeout per page, not one per invoice line.
"""

import hashlib
import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AppSettings
from app.settings_service import get_settings

log = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
DEFAULT_TIMEOUT = 5.0
MAX_JSON_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
TOKEN_DEFAULT_SECONDS = 300.0
TOKEN_MAX_SECONDS = 3600.0
_MINUTE = Decimal(60)


class BambuddyError(Exception):
    """Bambuddy is unreachable, refuses us or answers nonsense. The message is user-facing."""


@dataclass(frozen=True)
class ArchiveItem:
    id: int
    name: str
    grams: Decimal | None
    print_minutes: Decimal | None
    filament_type: str | None
    filament_color: str | None
    content_hash: str | None
    created_at: datetime | None


@dataclass(frozen=True)
class CatalogFilament:
    id: int
    name: str
    type: str
    brand: str | None
    color: str | None
    cost_per_kg: Decimal


@dataclass(frozen=True)
class Spool:
    id: int
    brand: str
    material: str
    subtype: str
    color_name: str
    rgba: str | None
    label_weight: int | None
    weight_used: Decimal
    cost_per_kg: Decimal | None  # None = no price (missing, null or 0)
    archived: bool


@dataclass(frozen=True)
class _Reply:
    status: int
    content_type: str
    body: bytes


# Media tokens survive the (per request) client objects; keyed by URL and a hash of the key.
_MEDIA_TOKENS: dict[tuple[str, str], tuple[float, str | None]] = {}
# After a transport/auth failure thumbnails are not requested again for a while: one archive
# page asks for up to 24 images in separate requests and must not wait 24 times for a timeout.
_THUMBNAIL_DOWN: dict[str, tuple[float, str]] = {}  # base_url -> (until, message)
THUMBNAIL_PAUSE_SECONDS = 30.0
# Same for the filament catalog: every page that prices something asks for it, so a down
# Bambuddy would otherwise cost one timeout per request (draft, list, each htmx update).
_CATALOG_DOWN: dict[str, tuple[float, str]] = {}  # base_url -> (until, message)
CATALOG_PAUSE_SECONDS = 60.0
# Same for the spool inventory (filament page, pricing): one timeout per pause window.
_SPOOLS_DOWN: dict[str, tuple[float, str]] = {}  # base_url -> (until, message)
SPOOLS_PAUSE_SECONDS = 60.0


def _monotonic() -> float:
    return time.monotonic()


def thumbnail_cache_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "thumbnails"


def reset_runtime_state() -> None:
    """Forget media tokens and the circuit breakers (settings change, tests)."""
    _MEDIA_TOKENS.clear()
    _THUMBNAIL_DOWN.clear()
    _CATALOG_DOWN.clear()
    _SPOOLS_DOWN.clear()


def archive_minutes(item: ArchiveItem) -> int | None:
    """Print time of an archive in whole minutes (rounded half up)."""
    if item.print_minutes is None:
        return None
    return int(item.print_minutes.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _text(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def _number(value: object) -> Decimal | None:
    """A finite non-negative number from JSON (never via float arithmetic), else None."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _int_id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _archive_from_json(raw: object) -> ArchiveItem | None:
    if not isinstance(raw, dict) or (archive_id := _int_id(raw.get("id"))) is None:
        return None
    seconds = _number(raw.get("print_time_seconds"))
    return ArchiveItem(
        id=archive_id,
        name=_text(raw.get("print_name")) or _text(raw.get("filename")) or f"Archiv {archive_id}",
        grams=_number(raw.get("filament_used_grams")),
        print_minutes=None if seconds is None else seconds / _MINUTE,
        filament_type=_text(raw.get("filament_type"), 50),
        filament_color=_text(raw.get("filament_color"), 50),
        content_hash=_text(raw.get("content_hash")),
        created_at=_datetime(raw.get("created_at")),
    )  # fmt: skip


def _catalog_from_json(raw: object) -> CatalogFilament | None:
    if not isinstance(raw, dict) or (filament_id := _int_id(raw.get("id"))) is None:
        return None
    cost = _number(raw.get("cost_per_kg"))
    name = _text(raw.get("name"))
    if cost is None or name is None:  # without a price it cannot be used for a calculation
        return None
    return CatalogFilament(
        id=filament_id, name=name, type=_text(raw.get("type"), 50) or "",
        brand=_text(raw.get("brand"), 100), color=_text(raw.get("color"), 50), cost_per_kg=cost,
    )  # fmt: skip


def _spool_from_json(raw: object) -> Spool | None:
    """One spool; tolerant about missing/unknown fields and wrong types (None = unusable)."""
    if not isinstance(raw, dict) or (spool_id := _int_id(raw.get("id"))) is None:
        return None
    label = _number(raw.get("label_weight"))
    cost = _number(raw.get("cost_per_kg"))
    archived = raw.get("archived") is True or bool(_text(raw.get("archived_at")))
    return Spool(
        id=spool_id,
        brand=_text(raw.get("brand"), 100) or "",
        material=_text(raw.get("material"), 50) or "",
        subtype=_text(raw.get("subtype"), 50) or "",
        color_name=_text(raw.get("color_name"), 100) or "",
        rgba=_text(raw.get("rgba"), 20),
        label_weight=None if label is None else int(label),
        weight_used=_number(raw.get("weight_used")) or Decimal(0),
        cost_per_kg=cost if cost else None,
        archived=archived,
    )  # fmt: skip


class BambuddyClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._transport = transport
        self.last_error: BambuddyError | None = None

    def __repr__(self) -> str:  # never shows the key
        return f"BambuddyClient(base_url={self.base_url!r})"

    # ---- transport ------------------------------------------------------------------------

    def _fail(self, message: str, *, remember: bool = True) -> BambuddyError:
        error = BambuddyError(message)
        if remember:
            self.last_error = error
        log.warning("Bambuddy: %s", message)
        return error

    def _send(
        self, method: str, path: str, *, params: dict | None = None, max_bytes: int = MAX_JSON_BYTES
    ) -> _Reply:
        """One request; returns status, content type and body without judging the status."""
        if self.last_error is not None:
            raise self.last_error
        url = f"{self.base_url}{API_PREFIX}{path}"
        try:
            with httpx.Client(
                timeout=self._timeout, transport=self._transport, follow_redirects=False
            ) as http:
                with http.stream(
                    method, url, params=params, headers={"X-API-Key": self._api_key}
                ) as response:
                    body = bytearray()
                    if response.status_code < 300:
                        for chunk in response.iter_bytes():
                            body += chunk
                            if len(body) > max_bytes:
                                raise self._fail(
                                    "Die Antwort von Bambuddy ist zu groß.",
                                    remember=max_bytes == MAX_JSON_BYTES,
                                )
                    return _Reply(
                        response.status_code, response.headers.get("content-type", ""), bytes(body)
                    )
        except httpx.TimeoutException:
            raise self._fail(
                f"Bambuddy antwortet nicht (Zeitüberschreitung nach {self._timeout:g} s)."
            ) from None
        except (httpx.TransportError, httpx.InvalidURL):
            raise self._fail(
                "Bambuddy ist nicht erreichbar. Bitte Adresse und Netzwerk prüfen."
            ) from None
        except (httpx.HTTPError, UnicodeError, ValueError):  # e.g. broken gzip, odd header bytes
            raise self._fail("Die Antwort von Bambuddy konnte nicht gelesen werden.") from None

    def _check(self, reply: _Reply, *, remember: bool = True) -> _Reply:
        if reply.status in (401, 403):
            raise self._fail(
                f"Bambuddy hat den API-Key abgelehnt (HTTP {reply.status}). "
                "Bitte Key und Berechtigungen prüfen.",
                remember=remember,
            )
        if reply.status >= 300:
            raise self._fail(
                f"Bambuddy meldet einen Fehler (HTTP {reply.status}).", remember=remember
            )
        return reply

    def _json(self, path: str, params: dict | None = None) -> object:
        return self._parse_json(self._check(self._send("GET", path, params=params)))

    def _parse_json(self, reply: _Reply) -> object:
        try:
            return json.loads(reply.body)
        except ValueError:
            raise self._fail(
                "Ungültige Antwort von Bambuddy (kein JSON). Stimmt die Adresse?"
            ) from None

    def _json_list(self, path: str, params: dict | None = None) -> list:
        return self._json_rows(self._json(path, params))

    def _json_rows(self, data: object) -> list:
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data = data["items"]
        if not isinstance(data, list):
            raise self._fail("Unerwartete Antwort von Bambuddy (Liste erwartet).")
        return data

    # ---- API ------------------------------------------------------------------------------

    def list_archives(self, limit: int = 24, offset: int = 0) -> list[ArchiveItem]:
        rows = self._json_list("/archives/", {"limit": int(limit), "offset": int(offset)})
        return [item for raw in rows if (item := _archive_from_json(raw)) is not None]

    def get_archive(self, archive_id: int) -> ArchiveItem:
        """One archive with the same fields as in the list (name, grams, minutes, hash, ...)."""
        reply = self._send("GET", f"/archives/{int(archive_id)}")
        if reply.status == 404:
            raise self._fail("Dieses Archiv gibt es in Bambuddy nicht (mehr).", remember=False)
        data = self._parse_json(self._check(reply))
        item = _archive_from_json(data)
        if item is None:
            raise self._fail("Unerwartete Antwort von Bambuddy (Archiv erwartet).")
        return item

    def list_filaments(self) -> list[CatalogFilament]:
        """The filament catalog. After a transport/authentication failure the catalog is not
        requested again for `CATALOG_PAUSE_SECONDS` (every page prices with it)."""
        paused = _CATALOG_DOWN.get(self.base_url)
        if paused is not None and _monotonic() < paused[0]:
            error = BambuddyError(paused[1])
            if self.last_error is None:
                self.last_error = error  # pages show the hint as if they had asked
            raise error
        try:
            rows = self._json_list("/filament-catalog/")
        except BambuddyError as exc:
            if self.last_error is not None:  # transport or authentication problem
                _CATALOG_DOWN[self.base_url] = (_monotonic() + CATALOG_PAUSE_SECONDS, str(exc))
            raise
        _CATALOG_DOWN.pop(self.base_url, None)
        return [item for raw in rows if (item := _catalog_from_json(raw)) is not None]

    def spools_paused(self) -> str | None:
        """The failure message while spool requests are paused (after a transport/auth failure)."""
        paused = _SPOOLS_DOWN.get(self.base_url)
        if paused is not None and _monotonic() < paused[0]:
            return paused[1]
        return None

    def list_spools(self, include_archived: bool = True) -> list[Spool]:
        """The spool inventory. After a transport/authentication failure it is not requested
        again for `SPOOLS_PAUSE_SECONDS`. Malformed spools are skipped with a warning."""
        message = self.spools_paused()
        if message is not None:
            error = BambuddyError(message)
            if self.last_error is None:
                self.last_error = error
            raise error
        try:
            reply = self._send(
                "GET", "/inventory/spools", params={"include_archived": str(include_archived).lower()}
            )
            if reply.status == 403:
                raise self._fail(
                    "Der API-Key darf das Spuleninventar nicht lesen "
                    "(Rechte in Bambuddy prüfen)."
                )
            rows = self._json_rows(self._parse_json(self._check(reply)))
        except BambuddyError as exc:
            if self.last_error is not None:  # transport or authentication problem
                _SPOOLS_DOWN[self.base_url] = (_monotonic() + SPOOLS_PAUSE_SECONDS, str(exc))
            raise
        _SPOOLS_DOWN.pop(self.base_url, None)
        spools = []
        for raw in rows:
            spool = _spool_from_json(raw)
            if spool is None:
                log.warning("Bambuddy: Spule übersprungen (unbrauchbare Daten).")
            else:
                spools.append(spool)
        return spools

    def test_connection(self) -> str:
        """Raises BambuddyError if Bambuddy does not accept URL and key."""
        self._json_list("/archives/", {"limit": 1})
        return "Bambuddy erreichbar, API-Key gültig."

    # ---- thumbnails -----------------------------------------------------------------------

    def _token_key(self) -> tuple[str, str]:
        return self.base_url, hashlib.sha256(self._api_key.encode()).hexdigest()

    def _media_token(self, *, renew: bool = False) -> str | None:
        """Media token for image URLs; reused until it expires or Bambuddy answers 401.

        None means Bambuddy has no media tokens (login disabled): images need none then.
        """
        cached = _MEDIA_TOKENS.get(self._token_key())
        if cached is not None and not renew and time.monotonic() < cached[0]:
            return cached[1]
        reply = self._send("POST", "/auth/media-token")
        if reply.status == 404:
            token, ttl = None, TOKEN_DEFAULT_SECONDS
        else:
            self._check(reply)
            try:
                data = json.loads(reply.body)
            except ValueError:
                data = None
            token = data.get("token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token.strip():
                raise self._fail("Bambuddy hat kein gültiges Token für Bilder geliefert.")
            ttl = TOKEN_DEFAULT_SECONDS
            expires_in = _number(data.get("expires_in"))
            if expires_in is not None:
                ttl = min(max(float(expires_in) - 30, 0.0), TOKEN_MAX_SECONDS)
        _MEDIA_TOKENS[self._token_key()] = (time.monotonic() + ttl, token)
        return token

    def get_thumbnail(self, archive_id: int) -> tuple[bytes, str]:
        """(image bytes, content type) of an archive's preview picture (png, jpeg or webp)."""
        paused = _THUMBNAIL_DOWN.get(self.base_url)
        if paused is not None and time.monotonic() < paused[0]:
            raise BambuddyError(paused[1])
        try:
            return self._fetch_thumbnail(archive_id)
        except BambuddyError as exc:
            if self.last_error is not None:  # transport or authentication problem
                _THUMBNAIL_DOWN[self.base_url] = (
                    time.monotonic() + THUMBNAIL_PAUSE_SECONDS, str(exc)
                )
            raise

    def _fetch_thumbnail(self, archive_id: int) -> tuple[bytes, str]:
        path = f"/archives/{int(archive_id)}/thumbnail"
        reply = None
        for renew in (False, True):  # a 401 means the token expired: renew once and retry
            token = self._media_token(renew=renew)
            reply = self._send(
                "GET", path, params={"token": token} if token else None, max_bytes=MAX_IMAGE_BYTES
            )
            if reply.status != 401:
                break
        if reply.status == 404:
            raise self._fail("Bambuddy hat kein Vorschaubild dafür.", remember=False)
        self._check(reply, remember=False)
        ctype = reply.content_type.split(";")[0].strip().lower()
        if ctype not in IMAGE_TYPES:
            raise self._fail("Bambuddy hat kein Bild geliefert.", remember=False)
        return reply.body, ctype


MAX_URL_LENGTH = 200
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_PATH_RE = re.compile(r"[A-Za-z0-9._~/%-]*")


def normalize_base_url(raw: str) -> str:
    """Validate `http(s)://host[:port][/path]` and return it without a trailing slash.

    Raises ValueError (message for the user) for anything else: other schemes, user info,
    query, fragment, blanks, invalid ports or host names.
    """
    text = (raw or "").strip()
    bad = ValueError("Bitte eine Adresse wie http://192.168.1.50:8000 angeben.")
    if not text or len(text) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 32 for c in text):
        raise bad
    if "?" in text or "#" in text or "@" in text:
        raise bad
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        parts.port  # noqa: B018  (raises ValueError for an invalid port)
    except ValueError:
        raise bad from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise bad
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise bad from None
    elif not _HOST_RE.fullmatch(host):
        raise bad
    path = parts.path.rstrip("/")
    if not _PATH_RE.fullmatch(path):
        raise bad
    return f"{parts.scheme.lower()}://{parts.netloc}{path}"


def mask_api_key(key: str) -> str:
    """`••••` plus the last four characters (only the dots for short keys); "" for no key."""
    key = (key or "").strip()
    if not key:
        return ""
    return "••••" + (key[-4:] if len(key) >= 12 else "")


def client_from_settings(s: AppSettings) -> BambuddyClient | None:
    """A client for the saved connection, or None when URL or key is missing."""
    url = (s.bambuddy_url or "").strip()
    key = (s.bambuddy_api_key or "").strip()
    return BambuddyClient(url, key) if url and key else None


def bambuddy_note(client: BambuddyClient | None) -> str | None:
    """Hint for pages that priced something while Bambuddy failed (None = all fine)."""
    if client is None or client.last_error is None:
        return None
    return f"{client.last_error} Es gelten die gespeicherten Rückfallpreise."


def get_bambuddy_client(db: Session = Depends(get_db)) -> BambuddyClient | None:
    """FastAPI dependency: one client per request (shared by everything that prices)."""
    return client_from_settings(get_settings(db))
