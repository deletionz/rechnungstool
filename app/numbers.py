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
