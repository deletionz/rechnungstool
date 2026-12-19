from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import BambuddyClient, get_bambuddy_client
from app.db import get_db
from app.filament_sorts import find_sort, selectable_sorts
from app.filaments import (
    MAX_SORT_KEY_LENGTH,
    SORT_PREFIX,
    FilamentOption,
    NoFilamentPrice,
    article_price,
    commit_fallbacks,
    list_filaments,
    pricing_note,
    refresh_sorts,
    sort_name,
)
from app.models import Accessory, Article, ArticleAccessory, User
from app.numbers import (
    UNITS,
    format_decimal,
    format_eur,
    parse_amount,
    parse_int,
    parse_money,
    percent,
    plain,
)
from app.pricing import profit_eur
from app.search import clean_query, matches
from app.templating import render, render_results

router = APIRouter()

_int = parse_int
_dec = parse_amount
MSG_NO_FILAMENT = ("Noch keine Filament-Sorte vorhanden – bitte zuerst unter Filament eine "
                   "anlegen oder Bambuddy verbinden.")  # fmt: skip
MSG_CHOOSE_SORT = "Bitte eine Filament-Sorte aus der Liste wählen."
MSG_SORT_GONE = "Diese Filament-Sorte gibt es nicht (mehr) – bitte eine andere wählen."
MSG_SORT_NO_PRICE = ("Diese Filament-Sorte hat keinen Preis – bitte in Bambuddy oder unter "
                     "Filament einen Preis hinterlegen oder eine andere Sorte wählen.")  # fmt: skip
MSG_BAMBUDDY_DOWN = ("Bambuddy ist gerade nicht erreichbar – bitte eine lokale Filament-Sorte "
                     "wählen oder später erneut versuchen.")  # fmt: skip
OVERRIDES = (("wear", "Verschleiß"), ("profit", "Gewinn"), ("discount", "Rabatt"))
STR_FIELDS = (
    "kind", "name", "unit", "fixed_price", "grams", "print_minutes", "labor_minutes",
    "pieces_per_plate", "filament", "wear", "profit", "discount", "consumables", "manual_price",
)  # fmt: skip


def article_form(
    kind: str = Form("print"), name: str = Form(""), unit: str = Form("Stück"),
    fixed_price: str = Form(""), grams: str = Form(""), print_minutes: str = Form(""),
    labor_minutes: str = Form(""), pieces_per_plate: str = Form(""), filament: str = Form(""),
    wear: str = Form(""), profit: str = Form(""), discount: str = Form(""),
    consumables: str = Form(""), manual_price: str = Form(""), rounding_enabled: str = Form(""),
    acc_id: list[str] = Form([]), acc_qty: list[str] = Form([]),
) -> dict:  # fmt: skip
    raw = {k: v.strip() for k, v in locals().items() if k in STR_FIELDS}
    raw["rounding_enabled"] = bool(rounding_enabled)
    raw["bom"] = [
        (a.strip(), (acc_qty[i] if i < len(acc_qty) else "").strip()) for i, a in enumerate(acc_id)
    ]
    return raw


def _parse(
    db: Session,
    raw: dict,
    *,
    require_name: bool,
    article: Article | None = None,
    client: BambuddyClient | None = None,
) -> tuple[dict, dict[str, str]]:
    """Validate form input. Returns (parsed values for the model/calculation, errors)."""
    errors: dict[str, str] = {}
    kind = raw["kind"]
    if kind not in ("print", "fixed"):
        errors["kind"] = "Bitte eine Art auswählen."
    if require_name and not raw["name"]:
        errors["name"] = "Bitte Namen angeben."
    if raw["unit"] not in UNITS:
        errors["unit"] = "Bitte eine Einheit auswählen."
    parsed: dict = {"kind": kind, "name": raw["name"], "unit": raw["unit"]}
    if kind == "fixed":
        price = parse_money(raw["fixed_price"], errors, "fixed_price", "Bitte einen gültigen Preis (0 oder mehr) angeben.")
        if price is None and "fixed_price" not in errors:
            errors["fixed_price"] = "Bitte einen Preis angeben."
        parsed["fixed_price"] = price
        return parsed, errors

    msg = "Bitte eine Zahl (0 oder größer) angeben."
    parsed["grams"] = _dec(raw["grams"], errors, "grams", msg)
    if parsed["grams"] is None and "grams" not in errors:
        errors["grams"] = "Bitte das Gewicht angeben."
    for key, label in (("print_minutes", "Druckzeit"), ("labor_minutes", "Arbeitszeit")):
        value = _int(raw[key] or "0")
        if value is None:
            errors[key] = "Bitte ganze Minuten (0 oder mehr) angeben."
        parsed[key] = value
    pieces = _int(raw["pieces_per_plate"])
    if pieces is None or pieces < 1:
        errors["pieces_per_plate"] = "Bitte eine ganze Zahl ab 1 angeben."
    parsed["pieces_per_plate"] = pieces

    for key, _ in OVERRIDES:
        pct = _dec(raw[key], errors, key, "Bitte Prozent (0 oder mehr) angeben.", upper=Decimal("10000"))
        if key == "discount" and pct is not None and pct >= 100:
            errors[key] = "Der Rabatt muss unter 100 % liegen."
        parsed[key] = None if pct is None else pct / 100
    parsed["consumables"] = _dec(raw["consumables"], errors, "consumables", msg)
    parsed["manual_price"] = parse_money(raw["manual_price"], errors, "manual_price", msg)
    parsed["rounding_enabled"] = raw["rounding_enabled"]

    source, ref, fname, price, error = _parse_filament(db, raw["filament"], article, client)
    if error is not None:
        errors["filament"] = error
    parsed.update(
        filament_source=source, filament_ref=ref, filament_name=fname, filament_price_per_kg=price
    )
    # Bill of materials
    bom: dict[int, int] = {}
    for acc_raw, qty_raw in raw["bom"]:
        if not acc_raw:
            continue
        qty = _int(qty_raw or "1")
        acc_id = _int(acc_raw)
        if qty is None or qty < 1:
            errors["bom"] = "Menge je Stück: bitte eine ganze Zahl ab 1 angeben."
        elif acc_id is None or db.get(Accessory, acc_id) is None:
            errors["bom"] = "Dieses Zubehör gibt es nicht."
        else:
            bom[acc_id] = bom.get(acc_id, 0) + qty
    parsed["bom"] = bom
    return parsed, errors


def _parse_filament(
    db: Session, sel: str, article: Article | None, client: BambuddyClient | None
) -> tuple[str | None, str | None, str | None, Decimal | None, str | None]:
    """Form value "sort:<key>" -> (source, ref, name, fallback price, error).

    The sort must exist and have a price. An unchanged selection of an existing article (also a
    v1 "bambuddy:<id>"/"local:<id>" reference, or a sort that vanished or lost its price) keeps
    the article's stored fallback name/price, so saving other fields never fails on it.
    """
    unchanged = (
        article is not None
        and article.filament_source is not None
        and article.filament_price_per_kg is not None
        and sel == f"{article.filament_source}:{article.filament_ref or ''}"
    )
    kept = (article.filament_source, article.filament_ref, article.filament_name,
            article.filament_price_per_kg, None) if unchanged else None  # fmt: skip
    if not sel:
        if not selectable_sorts(db):
            return None, None, None, None, MSG_NO_FILAMENT
        return None, None, None, None, MSG_CHOOSE_SORT
    if not sel.startswith(SORT_PREFIX):
        return kept or (None, None, None, None, MSG_CHOOSE_SORT)
    key = sel[len(SORT_PREFIX):]
    if not key or len(key) > MAX_SORT_KEY_LENGTH:
        return kept or (None, None, None, None, MSG_CHOOSE_SORT)
    if client is not None:
        refresh_sorts(db, client)
    row = find_sort(db, key)
    if row is not None and row.price_per_kg is not None:
        return "sort", key, sort_name(row) or key, row.price_per_kg, None
    if kept is not None:
        return kept
    if row is not None:
        return None, None, None, None, MSG_SORT_NO_PRICE
    if client is not None and client.last_error is not None:
        return None, None, None, None, MSG_BAMBUDDY_DOWN
    return None, None, None, None, MSG_SORT_GONE


def _calc_context(
    db: Session, raw: dict, article: Article | None = None, client: BambuddyClient | None = None
) -> dict:
    """Context for partials/calc_result.html. Uses the same resolver as saved articles."""
    if raw["kind"] == "fixed":
        return {"info": "Keine Kalkulation bei Festpreis-Artikeln."}
    parsed, errors = _parse(db, raw, require_name=False, article=article, client=client)
    if errors:
        return {"errors": sorted(set(errors.values()))}
    transient = Article()  # never added to the session
    _apply(transient, parsed)
    try:
        result = article_price(db, transient, client, bom=parsed["bom"])
    except NoFilamentPrice as exc:
        return {"errors": [str(exc)]}
    return {"result": result, "profit_eur": profit_eur(result, 1)}

def _get_article(db: Session, article_id: int) -> Article:
    article = db.get(Article, article_id)
    if article is None:
        raise HTTPException(status_code=404, detail="Artikel nicht gefunden")
    return article


def _raw_from_article(db: Session, a: Article) -> dict:
    bom = db.execute(
        select(ArticleAccessory.accessory_id, ArticleAccessory.qty_per_piece)
        .where(ArticleAccessory.article_id == a.id)
        .order_by(ArticleAccessory.id)
    ).all()
    filament = f"{a.filament_source}:{a.filament_ref or ''}" if a.filament_source else ""
    return {
        "kind": a.kind, "name": a.name, "unit": a.unit,
        "fixed_price": plain(a.fixed_price), "grams": plain(a.grams),
        "print_minutes": "" if a.print_minutes is None else str(a.print_minutes),
        "labor_minutes": "" if a.labor_minutes is None else str(a.labor_minutes),
        "pieces_per_plate": "" if a.pieces_per_plate is None else str(a.pieces_per_plate),
        "filament": filament,
        "wear": percent(a.wear), "profit": percent(a.profit), "discount": percent(a.discount),
        "consumables": plain(a.consumables), "manual_price": plain(a.manual_price),
        "rounding_enabled": a.rounding_enabled,
        "bom": [(str(i), str(q)) for i, q in bom],
    }  # fmt: skip


def _form_page(
    request, user, db, raw, errors, article, client, status_code=200, calc=None
) -> Response:
    filaments, note = list_filaments(db, client)
    filaments = with_stored_filament(filaments, raw["filament"], article)
    accessories = db.scalars(select(Accessory).order_by(func.lower(Accessory.name))).all()
    rows = list(raw["bom"])
    values = {k: v for k, v in raw.items() if k not in ("bom", "rounding_enabled")}
    return render(
        request, "pages/articles_form.html", status_code,
        user=user, values=values, errors=errors, article=article, filaments=filaments,
        filament_note=note, selected_filament=raw["filament"], accessories=accessories, bom_rows=rows,
        rounding_enabled=raw["rounding_enabled"], units=UNITS,
        calc=calc if calc is not None else _calc_context(db, raw, article, client),
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


def with_stored_filament(
    options: list[FilamentOption], selected: str, article: Article | None
) -> list[FilamentOption]:
    """Keep an article's stored filament selectable when it is no sort option (v1 reference,
    vanished sort): it shows the stored name and fallback price."""
    if (
        not selected
        or article is None
        or article.filament_price_per_kg is None
        or selected != f"{article.filament_source}:{article.filament_ref or ''}"
        or any(o.value == selected and o.selectable for o in options)
    ):
        return options
    source, _, ref = selected.partition(":")
    stored = FilamentOption(
        source=source, ref=ref, name=f"{article.filament_name or 'Filament'} (gespeichert)",
        price_per_kg=article.filament_price_per_kg, group="Gespeichert",
    )  # fmt: skip
    return [stored, *[o for o in options if o.value != selected]]


def _apply(article: Article, parsed: dict) -> None:
    article.kind = parsed["kind"]
    article.name = parsed["name"]
    article.unit = parsed["unit"]
    print_cols = (
        "grams", "print_minutes", "labor_minutes", "pieces_per_plate", "filament_source",
        "filament_ref", "filament_name", "filament_price_per_kg", "wear", "profit", "discount",
        "consumables", "manual_price",
    )  # fmt: skip
    if parsed["kind"] == "fixed":
        article.fixed_price = parsed["fixed_price"]
        for col in print_cols:
            setattr(article, col, None)
        article.rounding_enabled = True
    else:
        article.fixed_price = None
        for col in print_cols:
            setattr(article, col, parsed[col])
        article.rounding_enabled = parsed["rounding_enabled"]


def _save_bom(db: Session, article: Article, parsed: dict) -> None:
    db.execute(delete(ArticleAccessory).where(ArticleAccessory.article_id == article.id))
    if parsed["kind"] == "print":
        for acc_id, qty in parsed["bom"].items():
            db.add(ArticleAccessory(article_id=article.id, accessory_id=acc_id, qty_per_piece=qty))


@router.get("/artikel")
def article_list(
    request: Request,
    q: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    q = clean_query(q)
    articles = [
        a for a in db.scalars(select(Article).order_by(func.lower(Article.name)))
        if matches(q, a.name, "Druckprodukt" if a.kind == "print" else "Festpreis", a.unit)
    ]  # fmt: skip
    prices: dict[int, str] = {}
    for a in articles:
        if a.kind == "fixed":
            prices[a.id] = format_eur(a.fixed_price or Decimal("0"))
            continue
        try:
            prices[a.id] = format_eur(article_price(db, a, client).unit_price)
        except ValueError:
            prices[a.id] = "–"
    commit_fallbacks(db)
    return render_results(
        request, "pages/articles.html", "partials/articles_results.html", user=user,
        articles=articles, prices=prices, q=q, bambuddy_note=pricing_note(db, client),
    )  # fmt: skip


@router.get("/artikel/neu")
def article_new(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    raw = {k: "" for k in STR_FIELDS}
    raw.update(kind="print", unit="Stück", pieces_per_plate="1", rounding_enabled=True, bom=[])
    return _form_page(
        request, user, db, raw, {}, None, client,
        calc={"info": "Werte eingeben, dann erscheint die Kalkulation."},
    )  # fmt: skip


@router.get("/artikel/stueckliste/zeile")
def bom_row(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    accessories = db.scalars(select(Accessory).order_by(func.lower(Accessory.name))).all()
    return render(
        request, "partials/bom_row.html", user=user, accessories=accessories,
        acc_id="", qty="1", format_eur=format_eur,
    )  # fmt: skip


@router.post("/artikel/calc")
def article_calc(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    raw: dict = Depends(article_form),
    article_id: str = Form(""),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    aid = _int(article_id)
    article = db.get(Article, aid) if aid else None
    return render(request, "partials/calc_result.html", user=user, format_eur=format_eur,
                  format_decimal=format_decimal, **_calc_context(db, raw, article, client))  # fmt: skip


@router.post("/artikel")
def article_create(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    raw: dict = Depends(article_form),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    parsed, errors = _parse(db, raw, require_name=True, client=client)
    if errors:
        return _form_page(request, user, db, raw, errors, None, client, 422)
    article = Article()
    _apply(article, parsed)
    db.add(article)
    db.flush()
    _save_bom(db, article, parsed)
    db.commit()
    return RedirectResponse("/artikel", status_code=303)


@router.get("/artikel/{article_id}/bearbeiten")
def article_edit_page(
    article_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    article = _get_article(db, article_id)
    return _form_page(request, user, db, _raw_from_article(db, article), {}, article, client)


@router.post("/artikel/{article_id}")
def article_update(
    article_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    raw: dict = Depends(article_form),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    article = _get_article(db, article_id)
    parsed, errors = _parse(db, raw, require_name=True, article=article, client=client)
    if errors:
        return _form_page(request, user, db, raw, errors, article, client, 422)
    _apply(article, parsed)
    _save_bom(db, article, parsed)
    db.commit()
    return RedirectResponse("/artikel", status_code=303)


@router.get("/artikel/{article_id}/loeschen")
def article_delete_confirm(
    article_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    return render(request, "pages/articles_delete.html", user=user, article=_get_article(db, article_id))


@router.post("/artikel/{article_id}/loeschen")
def article_delete(
    article_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    article = _get_article(db, article_id)
    db.delete(article)  # lines keep their data (article_id -> NULL); BOM rows cascade
    db.commit()
    return RedirectResponse("/artikel", status_code=303)

