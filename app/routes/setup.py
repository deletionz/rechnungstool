from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import MIN_PASSWORD_LENGTH, create_session, hash_password, set_session_cookie, utcnow
from app.db import get_db
from app.models import AppSettings, User
from app.numbers import parse_decimal
from app.settings_service import get_settings
from app.templating import render

router = APIRouter()

TEXT_FIELDS = (
    "username", "company_name", "owner_name", "street", "zip_code", "city", "tax_number",
    "vat_id", "email", "phone", "bank_holder", "iban", "bic", "bank_name",
)  # fmt: skip


def _current_year(tz: str) -> int:
    try:
        return datetime.now(ZoneInfo(tz)).year
    except ZoneInfoNotFoundError:
        return datetime.now().year


def claim_setup(db: Session) -> bool:
    """Flip setup_complete False -> True in one statement; True only for the winner."""
    result = db.execute(
        update(AppSettings)
        .where(AppSettings.id == 1, AppSettings.setup_complete.is_(False))
        .values(setup_complete=True)
    )
    return result.rowcount == 1


def _form_defaults() -> dict[str, str]:
    return {"start_seq": "1", "hourly_rate": "15", "consumables": "0,20"}


@router.get("/setup")
def setup_form(request: Request, db: Session = Depends(get_db)) -> Response:
    if get_settings(db).setup_complete:
        return RedirectResponse("/", status_code=303)
    return render(request, "pages/setup.html", values=_form_defaults(), errors={})


@router.post("/setup")
def setup_submit(
    request: Request,
    db: Session = Depends(get_db),
    password: str = Form(""),
    password2: str = Form(""),
    username: str = Form(""),
    company_name: str = Form(""),
    owner_name: str = Form(""),
    street: str = Form(""),
    zip_code: str = Form(""),
    city: str = Form(""),
    tax_number: str = Form(""),
    vat_id: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    bank_holder: str = Form(""),
    iban: str = Form(""),
    bic: str = Form(""),
    bank_name: str = Form(""),
    start_seq: str = Form(""),
    hourly_rate: str = Form(""),
    consumables: str = Form(""),
) -> Response:
    settings = get_settings(db)
    if settings.setup_complete:
        return RedirectResponse("/", status_code=303)

    raw = {
        "username": username, "company_name": company_name, "owner_name": owner_name,
        "street": street, "zip_code": zip_code, "city": city, "tax_number": tax_number,
        "vat_id": vat_id, "email": email, "phone": phone, "bank_holder": bank_holder,
        "iban": iban, "bic": bic, "bank_name": bank_name,
    }  # fmt: skip
    values = {k: v.strip() for k, v in raw.items()}
    values.update(start_seq=start_seq, hourly_rate=hourly_rate, consumables=consumables)
    errors: dict[str, str] = {}

    if not values["username"]:
        errors["username"] = "Bitte einen Benutzernamen angeben."
    if len(password) < MIN_PASSWORD_LENGTH:
        errors["password"] = f"Das Passwort muss mindestens {MIN_PASSWORD_LENGTH} Zeichen lang sein."
    elif password != password2:
        errors["password2"] = "Die Passwörter stimmen nicht überein."
    for field, label in (
        ("company_name", "Firmenname"),
        ("owner_name", "Inhaber"),
        ("street", "Straße"),
        ("zip_code", "PLZ"),
        ("city", "Ort"),
    ):
        if not values[field]:
            errors[field] = f"Bitte {label} angeben."
    if not values["tax_number"] and not values["vat_id"]:
        errors["tax_number"] = "Bitte Steuernummer oder USt-IdNr. angeben."

    seq: int | None = None
    try:
        parsed = parse_decimal(start_seq)
        if parsed != parsed.to_integral_value() or parsed < 1:
            raise ValueError
        seq = int(parsed)
    except ValueError:
        errors["start_seq"] = "Bitte eine ganze Zahl ab 1 angeben."
    rates: dict[str, Decimal] = {}
    for field, raw_value in (("hourly_rate", hourly_rate), ("consumables", consumables)):
        try:
            number = parse_decimal(raw_value)
            if number < 0:
                raise ValueError
            rates[field] = number
        except ValueError:
            errors[field] = "Bitte eine gültige Zahl (0 oder größer) angeben."

    if errors:
        return render(request, "pages/setup.html", 422, values=values, errors=errors)

    # Atomically claim the setup; a parallel request that lost the race is sent home.
    if not claim_setup(db):
        db.rollback()
        return RedirectResponse("/", status_code=303)
    db.refresh(settings)
    for field in TEXT_FIELDS:
        if field != "username":
            setattr(settings, field, values[field])
    settings.start_year = _current_year(request.app.state.config.tz)
    settings.start_seq = seq
    settings.hourly_rate = rates["hourly_rate"]
    settings.consumables = rates["consumables"]
    user = User(username=values["username"], password_hash=hash_password(password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return RedirectResponse("/", status_code=303)
    request.app.state.setup_complete = True

    token = create_session(db, user, utcnow())
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, request, token)
    return response
