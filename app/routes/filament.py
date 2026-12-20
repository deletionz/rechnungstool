"""Reiter Filament: filament sorts from the Bambuddy spool inventory plus local sorts."""

import re
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import BambuddyClient, get_bambuddy_client
from app.clock import local_now
from app.db import get_db
from app.filament_sorts import low_sorts, sort_key, sync_sorts
from app.filaments import refresh_sorts
from app.models import Article, ArticleFilament, FilamentSort, User
from app.numbers import format_decimal, parse_amount, parse_int, plain
from app.settings_service import get_settings
from app.search import clean_query, matches
from app.templating import render, render_results
from app.validation import check_text

router = APIRouter()

MAX_PART = 100  # longest brand/material/subtype/color (keeps the sort key within its limit)
PRICE_PLACES = Decimal("0.0001")
MAX_STOCK_G = 1_000_000
MSG_PRICE = "Bitte einen Preis je kg (0 oder größer, höchstens 4 Nachkommastellen) angeben."
MSG_STOCK = "Bitte eine ganze Zahl in Gramm (0 oder größer) angeben."
_COLOR = re.compile(r"#?([0-9a-fA-F]{6})([0-9a-fA-F]{2})?")


def _dot(rgba: str | None) -> str | None:
    """`#rrggbb` for the color dot, or None (only a strict hex value ever reaches the style)."""
    m = _COLOR.fullmatch((rgba or "").strip())
    return f"#{m.group(1).lower()}" if m else None


def _price(value: Decimal | None) -> str:
    if value is None:
        return "–"
    places = 2 if value == value.quantize(Decimal("0.01")) else 4
    return f"{format_decimal(value, places)} €"


def _stamp(value: datetime | None) -> str:
    return value.strftime("%d.%m.%Y %H:%M") if value else "noch nie"


def _get_sort(db: Session, sort_id: int) -> FilamentSort:
    row = db.get(FilamentSort, sort_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Filament-Sorte nicht gefunden")
    return row


def _require_local(row: FilamentSort) -> None:
    if row.source != "local":
        raise HTTPException(
            status_code=409,
            detail="Sorten aus Bambuddy können hier nicht bearbeitet werden (Bambuddy ist die Quelle).",
        )


def _articles_using(db: Session, row: FilamentSort) -> int:
    """Articles that price from this row: sort references of its key, with Bambuddy before local
    (a local sort shadowed by a Bambuddy sort of the same key is not what articles use)."""
    if row.source == "local" and _bambuddy_has(db, row.key):
        return 0
    return db.scalar(
        select(func.count(func.distinct(Article.id)))
        .select_from(Article)
        .outerjoin(ArticleFilament, ArticleFilament.article_id == Article.id)
        .where(
            or_(
                (ArticleFilament.filament_source == "sort") & (ArticleFilament.filament_ref == row.key),
                (Article.filament_source == "sort") & (Article.filament_ref == row.key),
            )
        )
    )


def _bambuddy_has(db: Session, key: str) -> bool:
    return db.scalar(
        select(func.count()).select_from(FilamentSort).where(
            FilamentSort.source == "bambuddy", FilamentSort.key == key
        )
    ) > 0


def _blocked_reason(db: Session, row: FilamentSort) -> str | None:
    """Why the row cannot be deleted (None = it can)."""
    if row.source == "bambuddy" and not row.stale:
        return "Diese Sorte ist noch in Bambuddy vorhanden und kann nur dort entfernt werden."
    used = _articles_using(db, row)
    if used:
        noun = "Artikel nutzt" if used == 1 else "Artikel nutzen"
        return f"{used} {noun} diese Sorte. Ordnen Sie dort zuerst ein anderes Filament zu."
    return None


# ---- list ----------------------------------------------------------------------------


@router.get("/filament")
def filament_list(
    request: Request,
    q: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    note = refresh_sorts(db, client) if client is not None else None
    settings = get_settings(db)
    q = clean_query(q)
    all_rows = list(db.scalars(select(FilamentSort)))
    all_rows.sort(key=lambda r: (r.brand.casefold(), r.material.casefold(), r.color.casefold(), r.source))
    bambuddy_keys = {r.key for r in all_rows if r.source == "bambuddy"}
    rows = [r for r in all_rows if matches(q, r.brand, r.material, r.subtype, r.color)]
    low_ids = {r.id for r in low_sorts(db, settings.filament_low_grams)}
    return render_results(
        request, "pages/filament.html", "partials/filament_results.html", user=user, rows=rows,
        q=q, any_sorts=bool(all_rows), has_client=client is not None, note=(note or settings.filament_sync_note) if client is not None else None,
        bambuddy_keys=bambuddy_keys, low_ids=low_ids,
        synced_at=_stamp(settings.filament_synced_at), low_grams=settings.filament_low_grams,
        dot=_dot, price=_price,
    )  # fmt: skip


@router.post("/filament/abgleichen")
def filament_sync(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    if client is not None:
        sync_sorts(db, client, local_now())  # failure reason lands in the sync note
    return RedirectResponse("/filament", status_code=303)


# ---- local sorts ---------------------------------------------------------------------


def _form_page(request, user, values, errors, row, status_code=200) -> Response:
    return render(
        request, "pages/filament_form.html", status_code,
        user=user, values=values, errors=errors, sort=row,
    )  # fmt: skip


def _clean(raw: dict) -> dict[str, str]:
    keys = ("brand", "material", "subtype", "color", "price_per_kg", "remaining_g")
    return {k: " ".join((raw.get(k) or "").split()) for k in keys}


def _validate(values: dict[str, str]) -> tuple[dict, dict[str, str]]:
    errors: dict[str, str] = {}
    parsed: dict = {}
    for field, label in (("brand", "Hersteller"), ("subtype", "Subtyp"), ("color", "Farbe")):
        parsed[field] = values[field]
        if len(values[field]) > MAX_PART:
            errors[field] = f"{label}: höchstens {MAX_PART} Zeichen."
    try:
        parsed["material"] = check_text(values["material"], "das Material")
        if len(parsed["material"]) > MAX_PART:
            errors["material"] = f"Material: höchstens {MAX_PART} Zeichen."
    except ValueError as exc:
        errors["material"] = str(exc)
    if not values["price_per_kg"]:
        errors["price_per_kg"] = MSG_PRICE
    else:
        price = parse_amount(values["price_per_kg"], errors, "price_per_kg", MSG_PRICE)
        if price is not None and price != price.quantize(PRICE_PLACES):
            errors["price_per_kg"] = MSG_PRICE
        parsed["price_per_kg"] = price
    if values["remaining_g"]:
        stock = parse_int(values["remaining_g"], maximum=MAX_STOCK_G)
        if stock is None:
            errors["remaining_g"] = MSG_STOCK
        parsed["remaining_g"] = stock
    else:
        parsed["remaining_g"] = None  # unknown
    if not errors:
        parsed["key"] = sort_key(parsed["brand"], parsed["material"], parsed["subtype"], parsed["color"])
    return parsed, errors


def _key_taken(db: Session, key: str, except_id: int | None = None) -> bool:
    stmt = select(FilamentSort.id).where(FilamentSort.source == "local", FilamentSort.key == key)
    if except_id is not None:
        stmt = stmt.where(FilamentSort.id != except_id)
    return db.scalar(stmt) is not None


MSG_DUPLICATE = "Eine lokale Sorte mit diesen Angaben gibt es schon."


@router.get("/filament/neu")
def sort_new(request: Request, user: User = Depends(require_user)) -> Response:
    values = {k: "" for k in ("brand", "material", "subtype", "color", "price_per_kg", "remaining_g")}
    return _form_page(request, user, values, {}, None)


@router.post("/filament/neu")
def sort_create(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    brand: str = Form(""),
    material: str = Form(""),
    subtype: str = Form(""),
    color: str = Form(""),
    price_per_kg: str = Form(""),
    remaining_g: str = Form(""),
) -> Response:
    values = _clean(locals())
    parsed, errors = _validate(values)
    if not errors and _key_taken(db, parsed["key"]):
        errors["material"] = MSG_DUPLICATE
    if errors:
        return _form_page(request, user, values, errors, None, 422)
    db.add(FilamentSort(source="local", **parsed))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _form_page(request, user, values, {"material": MSG_DUPLICATE}, None, 422)
    return RedirectResponse("/filament", status_code=303)


@router.get("/filament/{sort_id}")
def sort_edit_page(
    sort_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    row = _get_sort(db, sort_id)
    _require_local(row)
    values = {
        "brand": row.brand, "material": row.material, "subtype": row.subtype, "color": row.color,
        "price_per_kg": plain(row.price_per_kg),
        "remaining_g": "" if row.remaining_g is None else str(row.remaining_g),
    }  # fmt: skip
    return _form_page(request, user, values, {}, row)


@router.post("/filament/{sort_id}")
def sort_update(
    sort_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    brand: str = Form(""),
    material: str = Form(""),
    subtype: str = Form(""),
    color: str = Form(""),
    price_per_kg: str = Form(""),
    remaining_g: str = Form(""),
) -> Response:
    row = _get_sort(db, sort_id)
    _require_local(row)
    values = _clean(locals())
    parsed, errors = _validate(values)
    if not errors and _key_taken(db, parsed["key"], except_id=row.id):
        errors["material"] = MSG_DUPLICATE
    if errors:
        return _form_page(request, user, values, errors, row, 422)
    old_key = row.key
    if parsed["key"] != old_key and not _bambuddy_has(db, old_key):
        # articles pointing at the old key follow the sort (a Bambuddy sort with the old key
        # would keep serving them, so they stay)
        for model in (Article, ArticleFilament):
            db.execute(
                update(model)
                .where(model.filament_source == "sort", model.filament_ref == old_key)
                .values(filament_ref=parsed["key"])
            )
    for field, value in parsed.items():
        setattr(row, field, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _form_page(request, user, values, {"material": MSG_DUPLICATE}, row, 422)
    return RedirectResponse("/filament", status_code=303)


# ---- delete --------------------------------------------------------------------------


@router.get("/filament/{sort_id}/loeschen")
def sort_delete_confirm(
    sort_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    row = _get_sort(db, sort_id)
    reason = _blocked_reason(db, row)
    return render(
        request, "pages/filament_delete.html", 409 if reason else 200,
        user=user, sort=row, reason=reason,
    )  # fmt: skip


@router.post("/filament/{sort_id}/loeschen")
def sort_delete(
    sort_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    row = _get_sort(db, sort_id)
    reason = _blocked_reason(db, row)
    if reason:
        return render(request, "pages/filament_delete.html", 409, user=user, sort=row, reason=reason)
    db.delete(row)
    db.commit()
    return RedirectResponse("/filament", status_code=303)
