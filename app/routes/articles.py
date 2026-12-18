from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import BambuddyClient, bambuddy_note, get_bambuddy_client
from app.db import get_db
from app.filaments import (
    FilamentOption,
    NoFilamentPrice,
    article_price,
    commit_fallbacks,
    default_local_filament,
    list_filaments,
)
from app.models import Accessory, Article, ArticleAccessory, LocalFilament, User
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
from app.templating import render

router = APIRouter()

_int = parse_int
_dec = parse_amount
MSG_NO_FILAMENT = "Noch kein Filament angelegt – bitte zuerst unter Einstellungen → Filamente eines anlegen."
MSG_BAMBUDDY_DOWN = ("Bambuddy ist gerade nicht erreichbar – bitte ein lokales Filament wählen "
                     "oder später erneut versuchen.")  # fmt: skip
MSG_BAMBUDDY_OFF = "Bambuddy ist nicht eingerichtet – bitte ein lokales Filament wählen."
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

    # Filament: "local:<id>" / "bambuddy:<ref>"; empty = default local filament. An unchanged
    # selection keeps the article's stored fallback name/price (e.g. deleted filament, Bambuddy down).
    source = ref = fname = price = None
    sel = raw["filament"]
    if sel.startswith("local:") or sel.startswith("bambuddy:"):
        source, _, ref = sel.partition(":")
        if source == "local" and (_int(ref) is None):
            errors["filament"] = "Bitte ein Filament aus der Liste wählen."
        elif not ref or len(ref) > 200:
            errors["filament"] = "Bitte ein Filament aus der Liste wählen."
        else:
            if source == "local":
                ref = str(_int(ref))
                fil = db.get(LocalFilament, int(ref))
                if fil is not None:
                    fname, price = fil.name, fil.price_per_kg
            if source == "bambuddy" and client is not None:
                for option in list_filaments(db, client)[0]:
                    if (option.source, option.ref) == (source, ref):
                        fname, price = option.name, option.price_per_kg
            if (
                price is None
                and article is not None
                and (article.filament_source, article.filament_ref) == (source, ref)
            ):
                fname, price = article.filament_name, article.filament_price_per_kg
            if source == "local" and price is None:
                errors["filament"] = "Dieses Filament gibt es nicht mehr."
    elif not sel:
        fil = default_local_filament(db)
        if fil is not None:
            source, ref, fname, price = "local", str(fil.id), fil.name, fil.price_per_kg
    else:
        errors["filament"] = "Bitte ein Filament aus der Liste wählen."
    if price is None and "filament" not in errors:  # a print article cannot be priced without
        if not sel and default_local_filament(db) is None:
            errors["filament"] = MSG_NO_FILAMENT
        elif source == "bambuddy" and client is None:
            errors["filament"] = MSG_BAMBUDDY_OFF
        elif source == "bambuddy" and client.last_error is not None:
            errors["filament"] = MSG_BAMBUDDY_DOWN
        elif source == "bambuddy":
            errors["filament"] = "Dieses Filament gibt es in Bambuddy nicht (mehr)."
        else:
            errors["filament"] = "Bitte ein Filament aus der Liste wählen."
    if "filament" in errors:
        source = ref = fname = price = None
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
    filament = f"{a.filament_source}:{a.filament_ref}" if a.filament_source and a.filament_ref else ""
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
    selected = raw["filament"]
    if selected.startswith("bambuddy:") and all(
        f"{f.source}:{f.ref}" != selected for f in filaments
    ):  # keep a stored Bambuddy filament selectable while Bambuddy is away
        name = article.filament_name if article is not None else None
        price = article.filament_price_per_kg if article is not None else None
        if (
            article is not None
            and f"{article.filament_source}:{article.filament_ref}" == selected
            and price is not None
        ):
            filaments = [
                FilamentOption("bambuddy", selected.partition(":")[2], f"{name or 'Bambuddy-Filament'} (gespeichert)", price),
                *filaments,
            ]  # fmt: skip
    if (
        not selected
        and article is None
        and (fil := default_local_filament(db)) is not None
    ):
        selected = f"local:{fil.id}"
    accessories = db.scalars(select(Accessory).order_by(func.lower(Accessory.name))).all()
    rows = list(raw["bom"])
    values = {k: v for k, v in raw.items() if k not in ("bom", "rounding_enabled")}
    return render(
        request, "pages/articles_form.html", status_code,
        user=user, values=values, errors=errors, article=article, filaments=filaments,
        filament_note=note, selected_filament=selected, accessories=accessories, bom_rows=rows,
        rounding_enabled=raw["rounding_enabled"], units=UNITS,
        calc=calc if calc is not None else _calc_context(db, raw, article, client),
        format_eur=format_eur, format_decimal=format_decimal,
    )  # fmt: skip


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
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    client: BambuddyClient | None = Depends(get_bambuddy_client),
) -> Response:
    articles = db.scalars(select(Article).order_by(func.lower(Article.name))).all()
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
    return render(
        request, "pages/articles.html", user=user, articles=articles, prices=prices,
        bambuddy_note=bambuddy_note(client),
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

