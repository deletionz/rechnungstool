"""Bambuddy archive browser, thumbnail proxy and the import of a print archive as a product.

Flow: `/bambuddy/archive` lists the archives as tiles. A tile posts to
`/rechnungen/{id}/bambuddy/{archive_id}`: a product with the same `content_hash` gets a new
invoice line right away (with an offer to update changed grams/minutes); otherwise the user
lands on `/bambuddy/import/{archive_id}` to create a new product (or assign the archive to an
existing one). Only the archive id travels between the steps: name, grams, print time, filament
type and hash are fetched from Bambuddy (`GET /archives/{id}`) again on every step, never taken
from form fields or query strings.

`rechnung=neu` stands for the unsaved "Neue Rechnung" page: there is no draft yet. It is created
together with the imported line (`/rechnungen/neu/bambuddy/{archive_id}`, import form, assign),
so leaving the flow halfway never leaves an empty draft behind.
"""

import logging
import os
from dataclasses import replace
from decimal import Decimal
import textwrap
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse, Response
from markupsafe import escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import (
    IMAGE_TYPES,
    ArchiveItem,
    BambuddyClient,
    FilamentRequirement,
    BambuddyError,
    archive_minutes,
    get_bambuddy_client,
    thumbnail_cache_dir,
)
from app.archive_groups import BAD_STATUS, group_archives, newest, search_fields
from app.clock import local_now
from app.db import get_db
from app.filaments import filament_rows, list_filaments, match_filament
from app.invoices import add_line_from_article, create_draft, new_draft
from app.models import Article, ArticleFilament, Invoice, User
from app.numbers import UNITS, format_decimal, format_eur, parse_int, plain
from app.routes.articles import (
    STR_FIELDS, _apply, _parse, _save_bom, _save_filaments, article_form, filament_view,
)
from app.routes.invoices import Id, _get_draft
from app.search import clean_query, matches
from app.templating import render, render_results

router = APIRouter()
log = logging.getLogger(__name__)

ArchiveId = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
ARCHIVE_LIMIT = 200  # archives read per visit; the page groups them (no paging)
NEW = "neu"  # `rechnung` value of the unsaved "Neue Rechnung" page

PLACEHOLDER_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
}
MSG_HASH_TAKEN = "Dieses Archiv gehört schon zum Produkt „{name}“."
MSG_QUANTITY = "Bitte eine ganze Menge ab 1 angeben."


# ---- helpers ------------------------------------------------------------------------------


def _duration(minutes: int | None) -> str:
    if minutes is None:
        return ""
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _quantity(raw: str | None) -> int | None:
    """Quantity of the invoice line (whole number from 1), else None."""
    qty = parse_int(raw)
    return qty if qty is not None and qty >= 1 else None


def _optional_invoice(request: Request, db: Session, raw: str | None) -> Invoice | None:
    """The draft named by `rechnung` (empty = none). 422 for junk, 404/409 via `_get_draft`.

    `neu` gives an unsaved draft (`new_draft`, id None): see `_add_line`.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text == NEW:
        return new_draft(db, local_now(request.app.state.config.tz))
    invoice_id = parse_int(text, maximum=2_147_483_647)
    if not invoice_id:
        raise HTTPException(status_code=422, detail="Ungültige Rechnung")
    return _get_draft(db, invoice_id)


def _ref(invoice: Invoice | None) -> str:
    """How the invoice is named in URLs and the `rechnung` field: its id, `neu` if unsaved."""
    if invoice is None:
        return ""
    return NEW if invoice.id is None else str(invoice.id)


def _nav(invoice: Invoice | None) -> str:
    """Sidebar section: the import for an invoice belongs to "Rechnungen", else to "Artikel"."""
    return "rechnungen" if invoice is not None else "artikel"


def _add_line(request: Request, db: Session, invoice: Invoice, article: Article, qty: int) -> Invoice:
    """Add the line; an unsaved draft is created first and committed together with it."""
    if invoice.id is None:
        invoice = create_draft(db, local_now(request.app.state.config.tz), commit=False)
    add_line_from_article(db, invoice, article, qty)  # commits
    return invoice


def _with_hash(db: Session, content_hash: str, *, other_than: int | None = None) -> Article | None:
    """The first article carrying this hash (optionally not the one with id `other_than`)."""
    query = select(Article).where(Article.content_hash == content_hash).order_by(Article.id)
    if other_than is not None:
        query = query.where(Article.id != other_than)
    return db.scalars(query).first()


def _differs(article: Article, archive: ArchiveItem) -> bool:
    minutes = archive_minutes(archive)
    return (archive.grams is not None and archive.grams != article.grams) or (
        minutes is not None and minutes != article.print_minutes
    )


def _after_import(invoice: Invoice | None, article: Article, archive: ArchiveItem) -> Response:
    """Redirect after a line was added; offers to update the product if Bambuddy's values differ."""
    if invoice is None:
        return RedirectResponse("/artikel", status_code=303)
    target = f"/rechnungen/{invoice.id}"
    if _differs(article, archive):
        target += "?" + urlencode({"abweichung": article.id, "archiv": archive.id})
    return RedirectResponse(target, status_code=303)


def _archive_error_page(
    request: Request, user: User, invoice: Invoice | None, client: BambuddyClient | None,
    message: str | None = None,
) -> Response:  # fmt: skip
    """The archive page with an error message instead of tiles (Bambuddy missing or failing)."""
    if client is None:
        message, status = "Bambuddy ist noch nicht eingerichtet.", 409
    else:
        status = 502
    return render(
        request, "pages/bambuddy_archive.html", status, user=user, tiles=[], error=message,
        more=None, invoice=invoice, invoice_ref=_ref(invoice), nav_active=_nav(invoice),
        not_configured=client is None, first_page=True,
    )  # fmt: skip


def _load_archive(
    request: Request, user: User, client: BambuddyClient | None, archive_id: int,
    invoice: Invoice | None,
) -> tuple[ArchiveItem | None, Response | None]:  # fmt: skip
    """The archive from Bambuddy, or an error page to return instead."""
    if client is None:
        return None, _archive_error_page(request, user, invoice, client)
    try:
        return client.get_archive(archive_id), None
    except BambuddyError as exc:
        return None, _archive_error_page(request, user, invoice, client, str(exc))


# ---- archive overview ---------------------------------------------------------------------


def _date(item: ArchiveItem) -> str:
    return item.created_at.strftime("%d.%m.%Y") if item.created_at else ""


def _tile(item: ArchiveItem, products: dict[str, Article]) -> dict:
    return {
        "id": item.id, "name": item.name, "grams": plain(item.grams),
        "duration": _duration(archive_minutes(item)), "date": _date(item),
        "status": item.status if item.status in BAD_STATUS else None,
        "product": products.get(item.content_hash or ""),
    }  # fmt: skip


def _cards(items: list[ArchiveItem], products: dict[str, Article], show_all: bool) -> list[dict]:
    """One card per model (default variant + the others), or every archive with `show_all`."""
    if show_all:
        ordered = sorted(items, key=newest, reverse=True)
        return [{**_tile(i, products), "variants": [], "prints": None, "action_id": i.id}
                for i in ordered]  # fmt: skip
    cards = []
    for group in group_archives(items):
        tile = _tile(group.default, products)
        known = next((v for v in group.variants if v.content_hash in products), None)
        cards.append({
            **tile, "prints": group.prints, "product": products.get(known.content_hash) if known else None,
            "action_id": (known or group.default).id,
            "variants": [_tile(v, products) for v in group.variants] if len(group.variants) > 1 else [],
        })  # fmt: skip
    return cards


@router.get("/bambuddy/archive")
def archive_page(
    request: Request,
    rechnung: str = "",
    q: str = "",
    alle: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Archive cards grouped by model (live search); `alle=1` shows every archive ungrouped,
    failed ones included. htmx requests get only the result region."""
    invoice = _optional_invoice(request, db, rechnung)
    q, show_all = clean_query(q), bool(alle)
    tiles: list[dict] = []
    error = None
    if client is None:
        error = "Bambuddy ist noch nicht eingerichtet."
    else:
        try:
            items = client.list_archives(limit=ARCHIVE_LIMIT)
            items = [i for i in items if matches(q, *search_fields(i))]
            products = {
                a.content_hash: a for a in db.scalars(
                    select(Article).where(Article.kind == "print", Article.content_hash.is_not(None))
                    .order_by(Article.id.desc())
                )
            }  # fmt: skip
            tiles = _cards(items, products, show_all)
        except BambuddyError as exc:
            error = str(exc)
    return render_results(
        request, "pages/bambuddy_archive.html", "partials/bambuddy_archives.html", user=user,
        tiles=tiles, error=error, invoice=invoice, invoice_ref=_ref(invoice),
        nav_active=_nav(invoice), not_configured=client is None, first_page=True, q=q,
        show_all=show_all,
    )  # fmt: skip


# ---- thumbnails ---------------------------------------------------------------------------


def _placeholder(status_code: int, reason: str | None = None) -> Response:
    """Grey picture; with a reason it says "Vorschau nicht verfügbar: <reason>" (wrapped)."""
    text = ""
    if reason:
        lines = ["Vorschau nicht verfügbar:", *textwrap.wrap(reason, 28)]
        text = "".join(
            f'<text x="80" y="{22 + 14 * i}" font-size="10" text-anchor="middle" '
            f'font-family="sans-serif" fill="#374151">{escape(line)}</text>'
            for i, line in enumerate(lines[:6])
        )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="120" viewBox="0 0 160 120">'
        f'<rect width="160" height="120" fill="#e5e7eb"/>'
        + (text or '<path d="M52 62l17-22 12 15 9-11 14 18z" fill="#9ca3af"/>')
        + "</svg>"
    )
    return Response(
        svg.encode(), status_code=status_code, media_type="image/svg+xml",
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
        except BambuddyError as exc:
            return _placeholder(502, exc.reason)
        _write_cache(directory, archive_id, data, ctype)
    else:
        data, ctype = cached
    return Response(
        data, media_type=ctype,
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )  # fmt: skip


# ---- import -------------------------------------------------------------------------------


def _import_into(
    request: Request, user: User, db: Session, client: BambuddyClient | None, invoice: Invoice,
    archive_id: int, quantity: str,
) -> Response:  # fmt: skip
    """A tile's "Zur Rechnung hinzufügen": a known product gets its line, else the import form."""
    qty = parse_int(quantity)
    if qty is None or qty < 1:
        raise HTTPException(status_code=422, detail=MSG_QUANTITY)
    archive, problem = _load_archive(request, user, client, archive_id, invoice)
    if problem is not None:
        return problem
    article = _with_hash(db, archive.content_hash) if archive.content_hash else None
    if article is not None and article.kind == "print":
        invoice = _add_line(request, db, invoice, article, qty)
        return _after_import(invoice, article, archive)
    query = {"rechnung": _ref(invoice), **({"menge": qty} if qty != 1 else {})}
    return RedirectResponse(f"/bambuddy/import/{archive_id}?{urlencode(query)}", status_code=303)


@router.post("/rechnungen/neu/bambuddy/{archive_id}")
def add_archive_to_new_invoice(
    archive_id: ArchiveId,
    request: Request,
    quantity: str = Form("1"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Import from the unsaved page: the draft is only created together with its line."""
    invoice = new_draft(db, local_now(request.app.state.config.tz))
    return _import_into(request, user, db, client, invoice, archive_id, quantity)


@router.post("/rechnungen/{invoice_id}/bambuddy/{archive_id}")
def add_archive_to_invoice(
    invoice_id: Id,
    archive_id: ArchiveId,
    request: Request,
    quantity: str = Form("1"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    invoice = _get_draft(db, invoice_id)
    return _import_into(request, user, db, client, invoice, archive_id, quantity)


def _raw_from_archive(db: Session, client: BambuddyClient | None, archive: ArchiveItem) -> dict:
    """Prefilled values of the "new product" form (article form field names).

    One filament row per filament of the 3MF (`filament-requirements`), else one row from the
    archive's own fields. A sort is preselected only when exactly one stock sort fits.
    """
    options, _ = list_filaments(db, client)
    minutes = archive_minutes(archive)
    requirements = client.get_filament_requirements(archive.id) if client else []
    if not requirements:
        requirements = [FilamentRequirement(
            type=archive.filament_type or "", color=archive.filament_color or "",
            grams=archive.grams,
        )]  # fmt: skip
    elif len(requirements) == 1 and archive.grams is not None:
        requirements = [replace(requirements[0], grams=archive.grams)]  # exact total
    rows, notes = [], []
    for req in requirements:
        found = match_filament(options, req.type, req.color, req.brand)
        rows.append((found.value if found else "", plain(req.grams)))
        if found:
            notes.append(f"aus Bambuddy erkannt: {found.name}")
        else:
            seen = ", ".join(p for p in (req.brand, req.type, req.color) if p)
            notes.append(
                f"nicht eindeutig erkannt: {seen} – bitte wählen" if seen
                else "keine Filamentdaten im Archiv – bitte wählen"
            )
    raw = {k: "" for k in STR_FIELDS}
    raw.update(
        kind="print", unit="Stück", name=archive.name, grams=rows[0][1], filament=rows[0][0],
        print_minutes="" if minutes is None else str(minutes), labor_minutes="0",
        fil_rows=rows, fil_notes=notes, rounding_enabled=True,
    )  # fmt: skip
    return raw


def _import_page(
    request: Request,
    user: User,
    db: Session,
    client: BambuddyClient | None,
    archive: ArchiveItem,
    invoice: Invoice | None,
    raw: dict,
    *,
    errors: dict | None = None,
    assign_error: str | None = None,
    quantity: str = "1",
    status_code: int = 200,
) -> Response:
    fil_rows, note = filament_view(db, raw, None, client)
    articles = db.scalars(
        select(Article).where(Article.kind == "print").order_by(func.lower(Article.name))
    ).all()
    return render(
        request, "pages/bambuddy_import.html", status_code, user=user, archive_id=archive.id,
        has_hash=bool(archive.content_hash), invoice=invoice,
        invoice_ref=_ref(invoice), nav_active=_nav(invoice),
        values={k: v for k, v in raw.items() if isinstance(v, str)}, errors=errors or {},
        fil_rows=fil_rows, filament_note=note,
        rounding_enabled=raw.get("rounding_enabled", True), articles=articles,
        assign_error=assign_error, units=UNITS, quantity=quantity,
        calc={"info": "Stück pro Platte eintragen, dann erscheint die Kalkulation."},
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


@router.get("/bambuddy/import/{archive_id}")
def import_page(
    archive_id: ArchiveId,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    invoice = _optional_invoice(request, db, request.query_params.get("rechnung"))
    archive, problem = _load_archive(request, user, client, archive_id, invoice)
    if problem is not None:
        return problem
    raw = _raw_from_archive(db, client, archive)
    quantity = request.query_params.get("menge", "1")
    quantity = quantity if _quantity(quantity) is not None else "1"
    return _import_page(request, user, db, client, archive, invoice, raw, quantity=quantity)


@router.post("/bambuddy/import/{archive_id}/neu")
def import_new(
    archive_id: ArchiveId,
    request: Request,
    raw: dict = Depends(article_form),
    rechnung: str = Form(""),
    quantity: str = Form("1"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Create the product (with the archive's hash) and, with an invoice, its first line."""
    invoice = _optional_invoice(request, db, rechnung)
    archive, problem = _load_archive(request, user, client, archive_id, invoice)
    if problem is not None:
        return problem
    raw["kind"] = "print"
    parsed, errors = _parse(db, raw, require_name=True, client=client)
    taken = _with_hash(db, archive.content_hash) if archive.content_hash else None
    if taken is not None:
        errors["_hash"] = MSG_HASH_TAKEN.format(name=taken.name)
    qty = _quantity(quantity)
    if qty is None:
        errors["quantity"] = MSG_QUANTITY
    if errors:
        return _import_page(
            request, user, db, client, archive, invoice, raw, errors=errors, quantity=quantity,
            status_code=422,
        )  # fmt: skip
    article = Article()
    _apply(article, parsed)
    article.content_hash = archive.content_hash
    db.add(article)
    db.flush()
    _save_bom(db, article, parsed)
    _save_filaments(db, article, parsed)
    db.commit()
    if invoice is not None:
        invoice = _add_line(request, db, invoice, article, qty)
        return RedirectResponse(f"/rechnungen/{invoice.id}", status_code=303)
    return RedirectResponse("/artikel", status_code=303)


@router.post("/bambuddy/import/{archive_id}/zuordnen")
def import_assign(
    archive_id: ArchiveId,
    request: Request,
    article_id: str = Form(""),
    rechnung: str = Form(""),
    quantity: str = Form("1"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Link the archive to an existing product by storing its hash there."""
    invoice = _optional_invoice(request, db, rechnung)
    archive, problem = _load_archive(request, user, client, archive_id, invoice)
    if problem is not None:
        return problem
    aid = parse_int(article_id)
    article = db.get(Article, aid) if aid else None
    error = None
    if not archive.content_hash:
        error = "Dieses Archiv hat keine Kennung (Hash) und lässt sich nicht zuordnen."
    elif article is None or article.kind != "print":
        error = "Bitte ein Druckprodukt aus der Liste wählen."
    elif (other := _with_hash(db, archive.content_hash, other_than=article.id)) is not None:
        error = MSG_HASH_TAKEN.format(name=other.name)
    qty = _quantity(quantity)
    if error is None and qty is None:
        error = MSG_QUANTITY
    if error is not None:
        return _import_page(
            request, user, db, client, archive, invoice, _raw_from_archive(db, client, archive),
            assign_error=error, quantity=quantity, status_code=422,
        )  # fmt: skip
    article.content_hash = archive.content_hash
    db.commit()
    if invoice is not None:
        invoice = _add_line(request, db, invoice, article, qty)
    return _after_import(invoice, article, archive)


@router.post("/artikel/{article_id}/bambuddy-aktualisieren")
def update_article_from_bambuddy(
    article_id: Id,
    request: Request,
    archiv: str = Form(""),
    rechnung: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    """Take over grams and print time from the archive (re-read from Bambuddy now)."""
    article = db.get(Article, article_id)
    if article is None or article.kind != "print":
        raise HTTPException(status_code=404, detail="Druckprodukt nicht gefunden")
    archive_id = parse_int(archiv, maximum=2_147_483_647)
    if not archive_id:
        raise HTTPException(status_code=422, detail="Ungültiges Archiv")
    archive, problem = _load_archive(request, user, client, archive_id, None)
    if problem is not None:
        return problem
    minutes = archive_minutes(archive)
    if archive.grams is None or minutes is None:
        raise HTTPException(status_code=422, detail="Bambuddy hat kein Gewicht oder keine Druckzeit")
    rows = filament_rows(db, article)
    old_total = sum((r.grams for r in rows), Decimal("0"))
    for r in rows:  # keep the rows' sum equal to the weight: scale them to the new total
        if r is not article:
            r.grams = archive.grams * r.grams / old_total if old_total else archive.grams / len(rows)
    article.grams = archive.grams
    article.print_minutes = minutes
    db.commit()
    invoice_id = parse_int(rechnung, maximum=2_147_483_647)
    target = f"/rechnungen/{invoice_id}" if invoice_id else "/artikel"
    return RedirectResponse(target, status_code=303)
