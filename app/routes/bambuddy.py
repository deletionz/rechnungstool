"""Bambuddy archive browser, thumbnail proxy and the import of a print archive as a product.

Flow: `/bambuddy/archive` lists the archives as tiles. A tile posts to
`/rechnungen/{id}/bambuddy/{archive_id}`: a product with the same `content_hash` gets a new
invoice line right away (with an offer to update changed grams/minutes); otherwise the user
lands on `/bambuddy/import/{archive_id}` to create a new product (or assign the archive to an
existing one). Archive values travel in form/query fields: Bambuddy has no single-archive
endpoint in the verified API, and they are validated again on every step.
"""

import logging
import os
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import (
    IMAGE_TYPES,
    BambuddyClient,
    BambuddyError,
    get_bambuddy_client,
    thumbnail_cache_dir,
)
from app.db import get_db
from app.filaments import FilamentOption, default_local_filament, list_filaments, match_filament
from app.invoices import add_line_from_article
from app.models import Article, Invoice, User
from app.numbers import UNITS, format_decimal, format_eur, parse_decimal, parse_int, plain
from app.routes.articles import STR_FIELDS, _apply, _parse, _save_bom, article_form
from app.routes.invoices import Id, _get_draft
from app.templating import render

router = APIRouter()
log = logging.getLogger(__name__)

ArchiveId = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
PAGE_SIZE = 24
MAX_OFFSET = 100_000
MAX_GRAMS = Decimal("1000000")
MAX_MINUTES = 1_000_000
MAX_HASH_LENGTH = 200

PLACEHOLDER_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" viewBox="0 0 96 96">'
    b'<rect width="96" height="96" fill="#e5e7eb"/>'
    b'<path d="M22 70l17-22 12 15 9-11 14 18z" fill="#9ca3af"/></svg>'
)
PLACEHOLDER_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
}


# ---- helpers ------------------------------------------------------------------------------


def _minutes_int(minutes: Decimal | None) -> int | None:
    return None if minutes is None else int(minutes.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _duration(minutes: int | None) -> str:
    if minutes is None:
        return ""
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _archive_values(raw: dict, *, strict: bool) -> tuple[dict, bool]:
    """Validate the archive values of a form/query. Returns (values, all valid).

    Invalid parts become None (values are then simply not prefilled); `strict` callers refuse
    the request when anything was invalid.
    """
    valid = True
    values: dict = {}
    values["name"] = (raw.get("name") or "").strip()[:200]
    try:
        grams = parse_decimal(raw.get("grams"), allow_empty=True)
    except ValueError:
        grams, valid = None, False
    if grams is not None and not 0 <= grams <= MAX_GRAMS:
        grams, valid = None, False
    values["grams"] = grams
    text = (raw.get("print_minutes") or "").strip()
    minutes = parse_int(text, maximum=MAX_MINUTES)
    if text and minutes is None:
        valid = False
    values["print_minutes"] = minutes
    content_hash = (raw.get("content_hash") or "").strip()
    if len(content_hash) > MAX_HASH_LENGTH:
        content_hash, valid = "", False
    values["content_hash"] = content_hash or None
    values["filament_type"] = (raw.get("filament_type") or "").strip()[:50] or None
    values["filament_color"] = (raw.get("filament_color") or "").strip()[:50] or None
    return values, valid or not strict


def _optional_invoice(db: Session, raw: str | None) -> Invoice | None:
    """The draft named by `rechnung` (empty = none). 422 for junk, 404/409 via `_get_draft`."""
    text = (raw or "").strip()
    if not text:
        return None
    invoice_id = parse_int(text, maximum=2_147_483_647)
    if not invoice_id:
        raise HTTPException(status_code=422, detail="Ungültige Rechnung")
    return _get_draft(db, invoice_id)


def _differs(article: Article, grams: Decimal | None, minutes: int | None) -> bool:
    return (grams is not None and grams != article.grams) or (
        minutes is not None and minutes != article.print_minutes
    )


def _after_import(
    invoice: Invoice | None, article: Article, grams: Decimal | None, minutes: int | None
) -> Response:
    """Redirect after a line was added; offers to update the product if Bambuddy's values differ."""
    if invoice is None:
        return RedirectResponse("/artikel", status_code=303)
    target = f"/rechnungen/{invoice.id}"
    if _differs(article, grams, minutes):
        new_grams = grams if grams is not None else article.grams
        new_minutes = minutes if minutes is not None else article.print_minutes
        if new_grams is not None and new_minutes is not None:
            query = urlencode(
                {"abweichung": article.id, "grams": plain(new_grams), "minutes": new_minutes}
            )
            target += f"?{query}"
    return RedirectResponse(target, status_code=303)


# ---- archive overview ---------------------------------------------------------------------


def _tile(item) -> dict:
    minutes = _minutes_int(item.print_minutes)
    return {
        "id": item.id, "name": item.name, "grams": plain(item.grams),
        "minutes": "" if minutes is None else str(minutes), "duration": _duration(minutes),
        "content_hash": item.content_hash or "", "filament_type": item.filament_type or "",
        "filament_color": item.filament_color or "",
    }  # fmt: skip


@router.get("/bambuddy/archive")
def archive_page(
    request: Request,
    rechnung: str = "",
    offset: str = "0",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Archive tiles; htmx requests get only the tiles (for "mehr laden"), others the full page."""
    invoice = _optional_invoice(db, rechnung)
    start = parse_int(offset, maximum=MAX_OFFSET) or 0
    tiles: list[dict] = []
    error = None
    if client is None:
        error = "Bambuddy ist noch nicht eingerichtet."
    else:
        try:
            tiles = [_tile(i) for i in client.list_archives(limit=PAGE_SIZE, offset=start)]
        except BambuddyError as exc:
            error = str(exc)
    more = None
    if len(tiles) == PAGE_SIZE:
        query = {"rechnung": invoice.id} if invoice else {}
        more = urlencode({**query, "offset": start + PAGE_SIZE})
    template = (
        "partials/bambuddy_archives.html"
        if request.headers.get("HX-Request")
        else "pages/bambuddy_archive.html"
    )
    return render(
        request, template, user=user, tiles=tiles, error=error, more=more, invoice=invoice,
        not_configured=client is None, first_page=start == 0,
    )  # fmt: skip


# ---- thumbnails ---------------------------------------------------------------------------


def _placeholder(status_code: int) -> Response:
    return Response(
        PLACEHOLDER_SVG, status_code=status_code, media_type="image/svg+xml",
        headers=PLACEHOLDER_HEADERS,
    )  # fmt: skip


def _read_cached(directory: Path, archive_id: int) -> tuple[bytes, str] | None:
    data_path, type_path = directory / str(archive_id), directory / f"{archive_id}.type"
    try:
        ctype = type_path.read_text(encoding="ascii").strip()
        if ctype in IMAGE_TYPES:
            return data_path.read_bytes(), ctype
    except (OSError, ValueError):
        pass
    return None


def _write_cache(directory: Path, archive_id: int, data: bytes, ctype: str) -> None:
    """Best effort; the type file comes first so a readable image always has its type."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{archive_id}.type").write_text(ctype, encoding="ascii")
        tmp = directory / f"{archive_id}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, directory / str(archive_id))
    except OSError:
        log.warning("Vorschaubild %s konnte nicht zwischengespeichert werden", archive_id)


@router.get("/bambuddy/vorschau/{archive_id}")
def thumbnail(
    archive_id: ArchiveId,
    request: Request,
    user: User = Depends(require_user),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Preview picture of an archive: from the disk cache, else fetched from Bambuddy."""
    directory = thumbnail_cache_dir(request.app.state.config.data_dir)
    cached = _read_cached(directory, archive_id)
    if cached is None:
        if client is None:
            return _placeholder(404)
        try:
            data, ctype = client.get_thumbnail(archive_id)
        except BambuddyError:
            return _placeholder(502)
        _write_cache(directory, archive_id, data, ctype)
    else:
        data, ctype = cached
    return Response(
        data, media_type=ctype,
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )  # fmt: skip


# ---- import -------------------------------------------------------------------------------


@router.post("/rechnungen/{invoice_id}/bambuddy/{archive_id}")
def add_archive_to_invoice(
    invoice_id: Id,
    archive_id: ArchiveId,
    name: str = Form(""),
    grams: str = Form(""),
    print_minutes: str = Form(""),
    content_hash: str = Form(""),
    filament_type: str = Form(""),
    filament_color: str = Form(""),
    quantity: str = Form("1"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    invoice = _get_draft(db, invoice_id)
    values, valid = _archive_values(
        {"name": name, "grams": grams, "print_minutes": print_minutes, "content_hash": content_hash,
         "filament_type": filament_type, "filament_color": filament_color},
        strict=True,
    )  # fmt: skip
    qty = parse_int(quantity)
    if not valid or qty is None or qty < 1:
        raise HTTPException(status_code=422, detail="Ungültige Archivdaten")
    article = None
    if values["content_hash"]:
        article = db.scalars(
            select(Article)
            .where(Article.content_hash == values["content_hash"], Article.kind == "print")
            .order_by(Article.id)
        ).first()
    if article is not None:
        add_line_from_article(db, invoice, article, qty)
        return _after_import(invoice, article, values["grams"], values["print_minutes"])
    query = {
        "rechnung": invoice.id, "name": values["name"],
        "grams": plain(values["grams"]), "print_minutes": values["print_minutes"] or "",
        "content_hash": values["content_hash"] or "", "filament_type": values["filament_type"] or "",
        "filament_color": values["filament_color"] or "",
    }  # fmt: skip
    return RedirectResponse(
        f"/bambuddy/import/{archive_id}?{urlencode({k: v for k, v in query.items() if v != ''})}",
        status_code=303,
    )


def _import_page(
    request: Request,
    user: User,
    db: Session,
    client: BambuddyClient | None,
    archive_id: int,
    invoice: Invoice | None,
    raw: dict,
    meta: dict,
    *,
    errors: dict | None = None,
    assign_error: str | None = None,
    status_code: int = 200,
) -> Response:
    filaments, note = list_filaments(db, client)
    selected = raw["filament"]
    articles = db.scalars(
        select(Article).where(Article.kind == "print").order_by(func.lower(Article.name))
    ).all()
    return render(
        request, "pages/bambuddy_import.html", status_code, user=user, archive_id=archive_id,
        invoice=invoice, values={k: v for k, v in raw.items() if isinstance(v, str)},
        errors=errors or {}, meta=meta, filaments=filaments, filament_note=note,
        selected_filament=selected, articles=articles, assign_error=assign_error, units=UNITS,
        calc={"info": "Stück pro Platte eintragen, dann erscheint die Kalkulation."},
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


def _default_selection(
    db: Session, options: list[FilamentOption], filament_type: str | None, color: str | None
) -> str:
    """"source:ref" of the matching filament, else the default local one, else empty."""
    match = match_filament(options, filament_type, color)
    if match is not None:
        return f"{match.source}:{match.ref}"
    default = default_local_filament(db)
    return f"local:{default.id}" if default is not None else ""


@router.get("/bambuddy/import/{archive_id}")
def import_page(
    archive_id: ArchiveId,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    invoice = _optional_invoice(db, request.query_params.get("rechnung"))
    values, _ = _archive_values(dict(request.query_params), strict=False)
    options, _note = list_filaments(db, client)
    raw = {k: "" for k in STR_FIELDS}
    raw.update(
        kind="print", unit="Stück", name=values["name"], grams=plain(values["grams"]),
        print_minutes="" if values["print_minutes"] is None else str(values["print_minutes"]),
        labor_minutes="0",
        filament=_default_selection(db, options, values["filament_type"], values["filament_color"]),
    )  # fmt: skip
    meta = {k: values[k] or "" for k in ("content_hash", "filament_type", "filament_color")}
    return _import_page(request, user, db, client, archive_id, invoice, raw, meta)


@router.post("/bambuddy/import/{archive_id}/neu")
def import_new(
    archive_id: ArchiveId,
    request: Request,
    raw: dict = Depends(article_form),
    rechnung: str = Form(""),
    content_hash: str = Form(""),
    filament_type: str = Form(""),
    filament_color: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Create the product (with the archive's hash) and, with an invoice, its first line."""
    invoice = _optional_invoice(db, rechnung)
    values, valid = _archive_values({"content_hash": content_hash}, strict=True)
    if not valid:
        raise HTTPException(status_code=422, detail="Ungültige Archivdaten")
    raw["kind"] = "print"
    parsed, errors = _parse(db, raw, require_name=True, client=client)
    if errors:
        meta = {"content_hash": content_hash.strip(), "filament_type": filament_type.strip()[:50],
                "filament_color": filament_color.strip()[:50]}  # fmt: skip
        return _import_page(
            request, user, db, client, archive_id, invoice, raw, meta, errors=errors,
            status_code=422,
        )  # fmt: skip
    article = Article()
    _apply(article, parsed)
    article.content_hash = values["content_hash"]
    db.add(article)
    db.flush()
    _save_bom(db, article, parsed)
    db.commit()
    if invoice is not None:
        add_line_from_article(db, invoice, article, 1)
        return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)
    return RedirectResponse("/artikel", status_code=303)


@router.post("/bambuddy/import/{archive_id}/zuordnen")
def import_assign(
    archive_id: ArchiveId,
    request: Request,
    article_id: str = Form(""),
    rechnung: str = Form(""),
    content_hash: str = Form(""),
    name: str = Form(""),
    grams: str = Form(""),
    print_minutes: str = Form(""),
    filament_type: str = Form(""),
    filament_color: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Link the archive to an existing product by storing its hash there."""
    invoice = _optional_invoice(db, rechnung)
    values, valid = _archive_values(
        {"name": name, "grams": grams, "print_minutes": print_minutes, "content_hash": content_hash,
         "filament_type": filament_type, "filament_color": filament_color},
        strict=True,
    )  # fmt: skip
    if not valid or not values["content_hash"]:
        raise HTTPException(status_code=422, detail="Ungültige Archivdaten")
    aid = parse_int(article_id)
    article = db.get(Article, aid) if aid else None
    if article is None or article.kind != "print":
        raw = {k: "" for k in STR_FIELDS}
        raw.update(
            kind="print", unit="Stück", name=values["name"], grams=plain(values["grams"]),
            print_minutes="" if values["print_minutes"] is None else str(values["print_minutes"]),
            labor_minutes="0", filament=_default_selection(
                db, list_filaments(db, client)[0], values["filament_type"], values["filament_color"]
            ),
        )  # fmt: skip
        meta = {k: values[k] or "" for k in ("content_hash", "filament_type", "filament_color")}
        return _import_page(
            request, user, db, client, archive_id, invoice, raw, meta,
            assign_error="Bitte ein Druckprodukt aus der Liste wählen.", status_code=422,
        )  # fmt: skip
    article.content_hash = values["content_hash"]
    db.commit()
    if invoice is not None:
        add_line_from_article(db, invoice, article, 1)
    return _after_import(invoice, article, values["grams"], values["print_minutes"])


@router.post("/artikel/{article_id}/bambuddy-aktualisieren")
def update_article_from_bambuddy(
    article_id: Id,
    grams: str = Form(""),
    print_minutes: str = Form(""),
    rechnung: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Take over grams and print time Bambuddy reported (after the user confirmed the hint)."""
    article = db.get(Article, article_id)
    if article is None or article.kind != "print":
        raise HTTPException(status_code=404, detail="Druckprodukt nicht gefunden")
    values, valid = _archive_values({"grams": grams, "print_minutes": print_minutes}, strict=True)
    if not valid or values["grams"] is None or values["print_minutes"] is None:
        raise HTTPException(status_code=422, detail="Bitte Gramm und Minuten angeben")
    article.grams = values["grams"]
    article.print_minutes = values["print_minutes"]
    db.commit()
    invoice_id = parse_int(rechnung, maximum=2_147_483_647)
    target = f"/rechnungen/{invoice_id}" if invoice_id else "/artikel"
    return RedirectResponse(target, status_code=303)
