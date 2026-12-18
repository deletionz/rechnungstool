import re
from decimal import ROUND_HALF_UP, Decimal

_COMMA_FORM = re.compile(r"-?([0-9]{1,3}(\.[0-9]{3})+|[0-9]+)(,[0-9]+)?")
_DOT_FORM = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def parse_decimal(raw: str | None, *, allow_empty: bool = False) -> Decimal | None:
    """Parse German or plain number input (`0,41`, `1.234,50`, `0.41`).

    With a comma present it is the decimal separator and dots are thousands
    separators; otherwise a dot is the decimal separator.
    """
    text = (raw or "").strip()
    if not text:
        if allow_empty:
            return None
        raise ValueError("Ungültige Zahl")
    if "," in text:
        if not _COMMA_FORM.fullmatch(text):
            raise ValueError("Ungültige Zahl")
        text = text.replace(".", "").replace(",", ".")
    elif not _DOT_FORM.fullmatch(text):
        raise ValueError("Ungültige Zahl")
    return Decimal(text)


def format_decimal(value: Decimal, places: int = 2) -> str:
    """Format with German separators: `1.234,50`."""
    quantum = Decimal(1).scaleb(-places)
    rounded = Decimal(value).quantize(quantum, rounding=ROUND_HALF_UP)
    text = f"{rounded:,.{places}f}"
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def format_eur(value: Decimal) -> str:
    return f"{format_decimal(value, 2)} €"


INT_RE = re.compile(r"^\d+$")
MAX_INT = 1_000_000
MAX_DECIMAL = Decimal("1000000")


def parse_int(raw: str | None, *, maximum: int = MAX_INT) -> int | None:
    """Strict non-negative integer from form input (spaces ignored); None if invalid or too big."""
    text = (raw or "").strip().replace(" ", "")
    if len(text) > 9 or not INT_RE.match(text):
        return None
    value = int(text)
    return value if value <= maximum else None


def parse_amount(
    raw: str, errors: dict, key: str, msg: str, *, empty=None, upper: Decimal = MAX_DECIMAL
):
    """Parse a decimal >= 0 into `errors[key]` on failure; empty input -> `empty`."""
    try:
        value = parse_decimal(raw, allow_empty=True)
    except ValueError:
        errors[key] = msg
        return None
    if value is None:
        return empty
    if value < 0 or value > upper:
        errors[key] = msg
        return None
    return value


CENT = Decimal("0.01")
MSG_CENTS = "Bitte einen Betrag mit höchstens 2 Nachkommastellen angeben."


def has_cents_only(value: Decimal) -> bool:
    """True if `value` is a whole number of cents (`2,50` and `2,500` yes, `2,005` no)."""
    return value == value.quantize(CENT)


def parse_money(
    raw: str, errors: dict, key: str, msg: str, *, empty=None, upper: Decimal = MAX_DECIMAL
):
    """Like `parse_amount`, for euro amounts that end up on an invoice: at most two decimal
    places (otherwise `errors[key] = MSG_CENTS`); the result is quantized to cents."""
    value = parse_amount(raw, errors, key, msg, empty=empty, upper=upper)
    if value is None or key in errors:
        return value
    if not has_cents_only(value):
        errors[key] = MSG_CENTS
        return None
    return value.quantize(CENT)


UNITS = ("Stück", "Stunde", "pauschal")


def plain(value: Decimal | int | None) -> str:
    """Number as German input text without trailing zeros; None -> empty."""
    if value is None:
        return ""
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def percent(value: Decimal | None) -> str:
    """Factor (0.4) as percent input text ("40")."""
    return "" if value is None else plain(value * 100)
