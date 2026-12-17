import os
import shutil
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth import require_user
from app.bambuddy import (
    BambuddyClient,
    BambuddyError,
    mask_api_key,
    normalize_base_url,
    reset_runtime_state,
    thumbnail_cache_dir,
)
from app.backup import list_backups
from app.db import get_db
from app.filaments import clear_catalog_cache
from app.models import LocalFilament, ShippingMethod, User
from app.numbers import CENT, MSG_CENTS, has_cents_only, parse_decimal
from app.pricing import RoundingMode
from app.settings_service import get_settings, mask_iban
from app.templating import render

router = APIRouter()

COMPANY_FIELDS = (
    "company_name", "owner_name", "street", "zip_code", "city", "tax_number", "vat_id",
    "email", "phone",
)  # fmt: skip
COMPANY_REQUIRED = (
    ("company_name", "Firmenname"), ("owner_name", "Inhaber"), ("street", "Straße"),
    ("zip_code", "PLZ"), ("city", "Ort"),
)  # fmt: skip
BANK_FIELDS = ("bank_holder", "iban", "bic", "bank_name")

# (field, is_percent, minimum rule)  rule: "ge0" >= 0, "gt0" > 0, "pct_lt100" 0 <= x < 100
CALC_FIELDS = (
    ("machine_cost", False, "ge0"),
    ("depreciation_years", False, "gt0"),
    ("hours_per_year", False, "gt0"),
    ("watts", False, "ge0"),
    ("kwh_price", False, "ge0"),
    ("hourly_rate", False, "ge0"),
    ("consumables", False, "ge0"),
    ("wear", True, "ge0"),
    ("profit", True, "ge0"),
    ("discount", True, "pct_lt100"),
)  # fmt: skip
RULE_MESSAGES = {
    "ge0": "Bitte eine gültige Zahl (0 oder größer) angeben.",
    "gt0": "Der Wert muss eine Zahl größer als 0 sein.",
    "pct_lt100": "Bitte einen Prozentwert von 0 bis unter 100 angeben.",
}
INVALID_NUMBER = "Bitte eine gültige Zahl (0 oder größer) angeben."

LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_TYPES = {  # extension -> (stored extension, content type)
    "png": ("png", "image/png"),
    "jpg": ("jpg", "image/jpeg"),
    "jpeg": ("jpg", "image/jpeg"),
    "svg": ("svg", "image/svg+xml"),
}
LOGO_CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml"}
LOGO_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB".replace(".", ",")
    return f"{size / (1024 * 1024):.1f} MB".replace(".", ",")


def _plain(value: Decimal) -> str:
    """Decimal as German input text without trailing zeros (`0,41`, `1000`)."""
    text = format(value.normalize(), "f")
    return text.replace(".", ",")


def _display_values(s) -> dict[str, str]:
    values = {f: getattr(s, f) for f in COMPANY_FIELDS + BANK_FIELDS}
    for field, is_percent, _ in CALC_FIELDS:
        number: Decimal = getattr(s, field)
        values[field] = _plain(number * 100 if is_percent else number)
    values["rounding_mode"] = s.rounding_mode
    values["payment_days"] = str(s.payment_days)
    values["bambuddy_url"] = s.bambuddy_url
    return values


def _page(
    request: Request,
    db: Session,
    user: User,
    status_code: int = 200,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    bambuddy_test: tuple[bool, str] | None = None,
) -> Response:
    s = get_settings(db)
    merged = _display_values(s)
    merged.update(values or {})
    return render(
        request,
        "pages/settings.html",
        status_code,
        user=user,
        values=merged,
        errors=errors or {},
        saved=request.query_params.get("saved"),
        iban_masked=mask_iban(s.iban),
        bambuddy_key_masked=mask_api_key(s.bambuddy_api_key),
        bambuddy_test=bambuddy_test,
        backups=list_backups(request.app.state.config.data_dir / "backups"),
        backup_size=_human_size,
        has_logo=bool(s.logo_filename),
        logo_version=s.logo_filename or "",
        filaments=db.scalars(select(LocalFilament).order_by(LocalFilament.id)).all(),
        shipping_methods=db.scalars(select(ShippingMethod).order_by(ShippingMethod.id)).all(),
        rounding_modes=[
            (RoundingMode.NINETY_NINE.value, "auf x,99 €"),
            (RoundingMode.TEN_CENT.value, "auf 10 Cent"),
            (RoundingMode.CENT.value, "auf den Cent"),
        ],
    )


def _saved(section: str) -> Response:
    return RedirectResponse(f"/einstellungen?saved={section}#{section}", status_code=303)


@router.get("/einstellungen")
def settings_page(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    return _page(request, db, user)


@router.post("/einstellungen/firma")
def update_company(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    company_name: str = Form(""),
    owner_name: str = Form(""),
    street: str = Form(""),
    zip_code: str = Form(""),
    city: str = Form(""),
    tax_number: str = Form(""),
    vat_id: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
) -> Response:
    submitted = {
        "company_name": company_name, "owner_name": owner_name, "street": street,
        "zip_code": zip_code, "city": city, "tax_number": tax_number, "vat_id": vat_id,
        "email": email, "phone": phone,
    }  # fmt: skip
    values = {k: v.strip() for k, v in submitted.items()}
    errors: dict[str, str] = {}
    for field, label in COMPANY_REQUIRED:
        if not values[field]:
            errors[field] = f"Bitte {label} angeben."
    if not values["tax_number"] and not values["vat_id"]:
        errors["tax_number"] = "Bitte Steuernummer oder USt-IdNr. angeben."
    if errors:
        return _page(request, db, user, 422, values, errors)
    s = get_settings(db)
    for field, value in values.items():
        setattr(s, field, value)
    db.commit()
    return _saved("firma")


@router.post("/einstellungen/bank")
def update_bank(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    bank_holder: str = Form(""),
    iban: str = Form(""),
    bic: str = Form(""),
    bank_name: str = Form(""),
) -> Response:
    s = get_settings(db)
    s.bank_holder, s.iban = bank_holder.strip(), iban.strip()
    s.bic, s.bank_name = bic.strip(), bank_name.strip()
    db.commit()
    return _saved("bank")


MAX_KEY_LENGTH = 200


def _check_bambuddy_form(url_raw: str, key_raw: str) -> tuple[str, str, dict[str, str]]:
    """(normalized URL, new key or "", errors). A blank URL is valid (= Bambuddy off)."""
    errors: dict[str, str] = {}
    url = ""
    if url_raw.strip():
        try:
            url = normalize_base_url(url_raw)
        except ValueError as exc:
            errors["bambuddy_url"] = str(exc)
    key = key_raw.strip()
    if key and (
        len(key) > MAX_KEY_LENGTH or not key.isascii() or not key.isprintable() or " " in key
    ):  # HTTP header values must be plain ASCII
        errors["bambuddy_api_key"] = (
            "Bitte den Key unverändert einfügen (nur Buchstaben, Ziffern und Zeichen ohne "
            "Leerzeichen, keine Umlaute)."
        )
    return url, key, errors


@router.post("/einstellungen/bambuddy")
def update_bambuddy(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    bambuddy_url: str = Form(""),
    bambuddy_api_key: str = Form(""),
) -> Response:
    url, key, errors = _check_bambuddy_form(bambuddy_url, bambuddy_api_key)
    if errors:  # the key is never sent back to the page
        return _page(request, db, user, 422, {"bambuddy_url": bambuddy_url.strip()}, errors)
    s = get_settings(db)
    if url != s.bambuddy_url:  # another Bambuddy: its archive ids are different pictures
        shutil.rmtree(thumbnail_cache_dir(request.app.state.config.data_dir), ignore_errors=True)
    s.bambuddy_url = url
    if key:  # an empty field keeps the saved key
        s.bambuddy_api_key = key
    db.commit()
    clear_catalog_cache()
    reset_runtime_state()
    return _saved("bambuddy")


@router.post("/einstellungen/bambuddy/key-entfernen")
def remove_bambuddy_key(
    user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    get_settings(db).bambuddy_api_key = ""
    db.commit()
    clear_catalog_cache()
    reset_runtime_state()
    return _saved("bambuddy")


@router.post("/einstellungen/bambuddy/test")
def check_bambuddy(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    bambuddy_url: str = Form(""),
    bambuddy_api_key: str = Form(""),
) -> Response:
    """Try the form values (a blank key field means the saved key); nothing is saved."""
    url, key, errors = _check_bambuddy_form(bambuddy_url, bambuddy_api_key)
    if not url and "bambuddy_url" not in errors:
        errors["bambuddy_url"] = "Bitte zuerst die Adresse von Bambuddy angeben."
    key = key or get_settings(db).bambuddy_api_key.strip()
    if not key and "bambuddy_api_key" not in errors:
        errors["bambuddy_api_key"] = "Bitte einen API-Key angeben."
    values = {"bambuddy_url": bambuddy_url.strip()}
    if errors:
        return _page(request, db, user, 422, values, errors)
    try:
        result = (True, BambuddyClient(url, key).test_connection())
    except BambuddyError as exc:
        result = (False, str(exc))
    return _page(request, db, user, 200, values, bambuddy_test=result)


@router.post("/einstellungen/kalkulation")
def update_calc(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    machine_cost: str = Form(""),
    depreciation_years: str = Form(""),
    hours_per_year: str = Form(""),
    watts: str = Form(""),
    kwh_price: str = Form(""),
    hourly_rate: str = Form(""),
    consumables: str = Form(""),
    wear: str = Form(""),
    profit: str = Form(""),
    discount: str = Form(""),
    rounding_mode: str = Form(""),
    payment_days: str = Form(""),
) -> Response:
    raw = {
        "machine_cost": machine_cost, "depreciation_years": depreciation_years,
        "hours_per_year": hours_per_year, "watts": watts, "kwh_price": kwh_price,
        "hourly_rate": hourly_rate, "consumables": consumables, "wear": wear,
        "profit": profit, "discount": discount,
    }  # fmt: skip
    values = {**raw, "rounding_mode": rounding_mode, "payment_days": payment_days}
    errors: dict[str, str] = {}
    parsed: dict[str, Decimal] = {}
    for field, is_percent, rule in CALC_FIELDS:
        try:
            number = parse_decimal(raw[field])
        except ValueError:
            errors[field] = INVALID_NUMBER
            continue
        if number < 0 or (rule == "gt0" and number == 0) or (rule == "pct_lt100" and number >= 100):
            errors[field] = RULE_MESSAGES[rule]
            continue
        parsed[field] = number / 100 if is_percent else number
    if rounding_mode not in {m.value for m in RoundingMode}:
        errors["rounding_mode"] = "Bitte eine Rundungsregel auswählen."
    days = 0
    try:
        days_number = parse_decimal(payment_days)
        if days_number != days_number.to_integral_value() or days_number < 0:
            raise ValueError
        days = int(days_number)
    except ValueError:
        errors["payment_days"] = "Bitte eine ganze Zahl (0 oder größer) angeben."
    if errors:
        return _page(request, db, user, 422, values, errors)
    s = get_settings(db)
    for field, number in parsed.items():
        setattr(s, field, number)
    s.rounding_mode = rounding_mode
    s.payment_days = days
    db.commit()
    return _saved("kalkulation")


# ---- list sections (local filaments, shipping methods) ----------------------------------


def _parse_item(
    name: str, price_raw: str, *, cents: bool = False
) -> tuple[str, Decimal | None, str | None]:
    """Name and price of a list item; cents = euro amount for invoices (at most 2 places)."""
    name = name.strip()
    if not name:
        return name, None, "Bitte einen Namen angeben."
    try:
        price = parse_decimal(price_raw)
    except ValueError:
        return name, None, INVALID_NUMBER
    if price < 0:
        return name, None, INVALID_NUMBER
    if cents:
        if not has_cents_only(price):
            return name, None, MSG_CENTS
        price = price.quantize(CENT)
    return name, price, None


def _make_default(db: Session, model, item_id: int) -> None:
    db.execute(update(model).where(model.id != item_id).values(is_default=False))
    db.execute(update(model).where(model.id == item_id).values(is_default=True))


def _get_item(db: Session, model, item_id: int):
    item = db.get(model, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    return item


def _add_item(request, db, user, model, section, name, price_raw, is_default, price_attr, keys):
    name, price, error = _parse_item(name, price_raw, cents=model is ShippingMethod)
    if error:
        values = {keys[0]: name, keys[1]: price_raw}
        return _page(request, db, user, 422, values, {f"_{section}": error})
    item = model(name=name, is_default=False, **{price_attr: price})
    db.add(item)
    db.flush()
    if is_default:
        _make_default(db, model, item.id)
    db.commit()
    return _saved(section)


def _edit_item(request, db, user, model, section, item_id, name, price_raw, is_default, price_attr):
    item = _get_item(db, model, item_id)
    name, price, error = _parse_item(name, price_raw, cents=model is ShippingMethod)
    if error:
        return _page(request, db, user, 422, errors={f"_{section}": error})
    item.name = name
    setattr(item, price_attr, price)
    db.flush()
    if is_default:
        _make_default(db, model, item.id)
    else:
        item.is_default = False
    db.commit()
    return _saved(section)


@router.post("/einstellungen/filamente")
def add_filament(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    price_per_kg: str = Form(""),
    is_default: str = Form(""),
) -> Response:
    return _add_item(
        request, db, user, LocalFilament, "filamente", name, price_per_kg, bool(is_default),
        "price_per_kg", ("fil_name", "fil_price"),
    )  # fmt: skip


@router.post("/einstellungen/filamente/{item_id}")
def edit_filament(
    item_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    price_per_kg: str = Form(""),
    is_default: str = Form(""),
) -> Response:
    return _edit_item(
        request, db, user, LocalFilament, "filamente", item_id, name, price_per_kg,
        bool(is_default), "price_per_kg",
    )  # fmt: skip


@router.post("/einstellungen/filamente/{item_id}/standard")
def default_filament(
    item_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    _get_item(db, LocalFilament, item_id)
    _make_default(db, LocalFilament, item_id)
    db.commit()
    return _saved("filamente")


@router.post("/einstellungen/filamente/{item_id}/loeschen")
def delete_filament(
    item_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    db.delete(_get_item(db, LocalFilament, item_id))
    db.commit()
    return _saved("filamente")


@router.post("/einstellungen/versand")
def add_shipping(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    price: str = Form(""),
    is_default: str = Form(""),
) -> Response:
    return _add_item(
        request, db, user, ShippingMethod, "versand", name, price, bool(is_default),
        "price", ("ship_name", "ship_price"),
    )  # fmt: skip


@router.post("/einstellungen/versand/{item_id}")
def edit_shipping(
    item_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    name: str = Form(""),
    price: str = Form(""),
    is_default: str = Form(""),
) -> Response:
    return _edit_item(
        request, db, user, ShippingMethod, "versand", item_id, name, price, bool(is_default),
        "price",
    )  # fmt: skip


@router.post("/einstellungen/versand/{item_id}/standard")
def default_shipping_method(
    item_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    _get_item(db, ShippingMethod, item_id)
    _make_default(db, ShippingMethod, item_id)
    db.commit()
    return _saved("versand")


@router.post("/einstellungen/versand/{item_id}/loeschen")
def delete_shipping(
    item_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    db.delete(_get_item(db, ShippingMethod, item_id))
    db.commit()
    return _saved("versand")


# ---- logo -----------------------------------------------------------------------------


def _logo_matches(ext: str, content: bytes) -> bool:
    if ext == "png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "jpg":
        return content.startswith(b"\xff\xd8\xff")
    text = content.decode("utf-8", errors="ignore").lower()
    return "<svg" in text and "<script" not in text and "javascript:" not in text


def _uploads_dir(request: Request) -> Path:
    return request.app.state.config.data_dir / "uploads"


@router.post("/einstellungen/logo")
def upload_logo(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    logo: UploadFile | None = File(None),
) -> Response:
    def fail(message: str) -> Response:
        return _page(request, db, user, 422, errors={"_logo": message})

    if logo is None or not logo.filename:
        return fail("Bitte eine Datei auswählen.")
    suffix = Path(logo.filename).suffix.lower().lstrip(".")
    if suffix not in LOGO_TYPES:
        return fail("Nur PNG, JPEG oder SVG sind erlaubt.")
    ext = LOGO_TYPES[suffix][0]
    content = logo.file.read(LOGO_MAX_BYTES + 1)
    if len(content) > LOGO_MAX_BYTES:
        return fail("Die Datei ist größer als 2 MB.")
    if not _logo_matches(ext, content):
        return fail("Der Dateiinhalt passt nicht zu einem PNG, JPEG oder SVG.")

    uploads = _uploads_dir(request)
    uploads.mkdir(parents=True, exist_ok=True)
    target = uploads / f"logo.{ext}"
    temp = uploads / f"logo.{ext}.new"
    temp.write_bytes(content)
    os.replace(temp, target)
    for old in uploads.glob("logo.*"):
        if old != target:
            old.unlink(missing_ok=True)
    get_settings(db).logo_filename = target.name
    db.commit()
    return _saved("logo")


@router.get("/settings/logo")
def logo_file(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
) -> Response:
    filename = get_settings(db).logo_filename
    ext = Path(filename).suffix.lstrip(".") if filename else ""
    path = _uploads_dir(request) / f"logo.{ext}"
    if ext not in LOGO_CONTENT_TYPES or not path.is_file():
        raise HTTPException(status_code=404, detail="Kein Logo vorhanden")
    return FileResponse(
        path,
        media_type=LOGO_CONTENT_TYPES[ext],
        headers={
            "Content-Security-Policy": LOGO_CSP,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache",
        },
    )
