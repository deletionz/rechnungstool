"""Validation of mandatory details (company, bank, customer).

Every `check_*` function returns the normalized value or raises `ValueError` with a German,
user-facing message. The `*_errors` helpers apply them to a whole form (field -> message), and
`company_problems` / `customer_problems` check stored data (finalizing, hints on old records).
"""

import re

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BIC_RE = re.compile(r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$")
_IBAN_SHAPE_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]+$")
_PHONE_RE = re.compile(r"^[0-9 +/\-()]+$")

# Total IBAN length per country (SEPA countries).
IBAN_LENGTHS = {
    "DE": 22, "AT": 20, "CH": 21, "NL": 18, "BE": 16, "FR": 27, "IT": 27, "ES": 24,
    "LU": 20, "PL": 28, "CZ": 24, "DK": 18, "SE": 24, "NO": 15, "FI": 18, "IE": 22,
    "PT": 25, "GB": 22, "LI": 21, "GR": 27, "HU": 28, "SK": 24, "SI": 19, "HR": 21,
    "BG": 22, "RO": 24, "LT": 20, "LV": 21, "EE": 20, "MT": 31, "CY": 28, "IS": 26,
    "MC": 27, "SM": 27, "AD": 24, "VA": 22, "GI": 23,
}  # fmt: skip

_GERMANY = {"", "deutschland", "germany", "de"}


def check_tax_number(raw: str) -> str:
    text = (raw or "").strip()
    digits = re.sub(r"[ /\-]", "", text)
    if not digits.isascii() or not digits.isdigit() or not 10 <= len(digits) <= 13:
        raise ValueError(
            "Die Steuernummer ist ungültig (10 bis 13 Ziffern, z. B. 12/345/67890)."
        )
    return text


def check_vat_id(raw: str) -> str:
    text = "".join((raw or "").split()).upper()
    if not re.fullmatch(r"DE[0-9]{9}", text):
        raise ValueError("Die USt-IdNr. ist ungültig (DE und 9 Ziffern, z. B. DE123456789).")
    return text


def check_iban(raw: str) -> str:
    text = "".join((raw or "").split()).upper()
    if not text:
        raise ValueError("Bitte die IBAN angeben.")
    if not _IBAN_SHAPE_RE.match(text) or not text.isascii():
        raise ValueError("Die IBAN ist ungültig (zwei Buchstaben, zwei Prüfziffern, dann Ziffern).")
    expected = IBAN_LENGTHS.get(text[:2])
    if expected is None:
        raise ValueError("Unbekanntes Länderkürzel in der IBAN.")
    if len(text) != expected:
        raise ValueError(
            f"Die IBAN hat die falsche Länge (für {text[:2]} sind es {expected} Zeichen)."
        )
    rearranged = text[4:] + text[:4]
    number = "".join(str(int(ch, 36)) for ch in rearranged)
    if int(number) % 97 != 1:
        raise ValueError("Die IBAN ist ungültig (Prüfziffer stimmt nicht) – bitte Tippfehler prüfen.")
    return text


def format_iban(iban: str) -> str:
    compact = "".join((iban or "").split())
    return " ".join(compact[i : i + 4] for i in range(0, len(compact), 4))


def check_bic(raw: str) -> str:
    text = "".join((raw or "").split()).upper()
    if not _BIC_RE.match(text):
        raise ValueError("Die BIC ist ungültig (8 oder 11 Zeichen, z. B. COBADEFFXXX).")
    return text


def check_email(raw: str) -> str:
    text = (raw or "").strip()
    if not EMAIL_RE.match(text):
        raise ValueError("Bitte eine gültige E-Mail-Adresse angeben.")
    return text


def check_phone(raw: str) -> str:
    text = (raw or "").strip()
    digits = sum(ch.isdigit() for ch in text)
    if not _PHONE_RE.match(text) or digits < 6:
        raise ValueError(
            "Bitte eine gültige Telefonnummer angeben (mindestens 6 Ziffern, "
            "erlaubt sind Ziffern, Leerzeichen und + / - ( ))."
        )
    return text


def check_text(raw: str, label: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"Bitte {label} angeben.")
    if not any(ch.isalnum() for ch in text):
        raise ValueError(f"Bitte {label} richtig angeben (mindestens ein Buchstabe oder eine Ziffer).")
    return text


def check_zip(raw: str, country: str = "Deutschland") -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Bitte die PLZ angeben.")
    if (country or "").strip().lower() in _GERMANY:
        if not (text.isascii() and text.isdigit() and len(text) == 5):
            raise ValueError("Die PLZ ist ungültig (in Deutschland genau 5 Ziffern).")
    elif not any(ch.isalnum() for ch in text):
        raise ValueError("Die PLZ ist ungültig.")
    return text


def _collect(errors: dict[str, str], clean: dict[str, str], field: str, check, *args) -> None:
    try:
        clean[field] = check(*args)
    except ValueError as exc:
        errors[field] = str(exc)


def company_errors(values: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(normalized values, field -> message) for the company fields of a form or settings row."""
    clean = dict(values)
    errors: dict[str, str] = {}
    for field, label in (
        ("company_name", "Firmenname"), ("owner_name", "Inhaber"),
        ("street", "Straße"), ("city", "Ort"),
    ):  # fmt: skip
        _collect(errors, clean, field, check_text, values.get(field, ""), label)
    _collect(errors, clean, "zip_code", check_zip, values.get("zip_code", ""), "Deutschland")
    tax, vat = (values.get("tax_number") or "").strip(), (values.get("vat_id") or "").strip()
    if not tax and not vat:
        errors["tax_number"] = "Bitte Steuernummer oder USt-IdNr. angeben."
    if tax:
        _collect(errors, clean, "tax_number", check_tax_number, tax)
    if vat:
        _collect(errors, clean, "vat_id", check_vat_id, vat)
    for field, check in (("email", check_email), ("phone", check_phone)):
        if (values.get(field) or "").strip():
            _collect(errors, clean, field, check, values[field])
    return clean, errors


def bank_errors(values: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(normalized values, field -> message) for the bank fields; IBAN and BIC are normalized."""
    clean = dict(values)
    errors: dict[str, str] = {}
    _collect(errors, clean, "iban", check_iban, values.get("iban", ""))
    if (values.get("bic") or "").strip():
        _collect(errors, clean, "bic", check_bic, values["bic"])
    for field, label in (("bank_holder", "den Kontoinhaber"), ("bank_name", "den Banknamen")):
        if (values.get(field) or "").strip():
            _collect(errors, clean, field, check_text, values[field], label)
    return clean, errors


def customer_errors(values: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    clean = dict(values)
    errors: dict[str, str] = {}
    _collect(errors, clean, "name", check_text, values.get("name", ""), "Name")
    _collect(errors, clean, "street", check_text, values.get("street", ""), "Straße")
    _collect(errors, clean, "city", check_text, values.get("city", ""), "Ort")
    _collect(
        errors, clean, "zip_code", check_zip,
        values.get("zip_code", ""), values.get("country") or "Deutschland",
    )  # fmt: skip
    if (values.get("company") or "").strip():
        _collect(errors, clean, "company", check_text, values["company"], "Firma")
    for field, check in (("email", check_email), ("phone", check_phone)):
        if (values.get(field) or "").strip():
            _collect(errors, clean, field, check, values[field])
    return clean, errors


_COMPANY_KEYS = (
    "company_name", "owner_name", "street", "zip_code", "city", "tax_number", "vat_id",
    "email", "phone",
)  # fmt: skip


def company_problems(s) -> list[str]:
    """Messages for missing or invalid company data (needed on every invoice)."""
    _, errors = company_errors({k: getattr(s, k, "") or "" for k in _COMPANY_KEYS})
    errors.pop("owner_name", None)  # optional on the invoice; checked below when it is set
    problems = list(errors.values())
    _, bank = bank_errors({"iban": s.iban or "", "bic": s.bic or ""})
    problems.extend(bank.values())
    # Printed in the footer when non-empty (empty is skipped by the template): no placeholders.
    for field, label in (
        ("owner_name", "Inhaber"), ("bank_holder", "Kontoinhaber"), ("bank_name", "Bankname"),
    ):
        value = getattr(s, field, "") or ""
        if value and not any(ch.isalnum() for ch in value):
            problems.append(
                f"Bitte {label} richtig angeben (mindestens ein Buchstabe oder eine Ziffer) "
                "oder das Feld leer lassen."
            )
    return problems


def customer_problems(c) -> list[str]:
    values = {
        k: getattr(c, k, "") or ""
        for k in ("company", "name", "street", "zip_code", "city", "country", "email", "phone")
    }
    return list(customer_errors(values)[1].values())
