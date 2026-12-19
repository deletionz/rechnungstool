"""Invoice PDF: document model, HTML template rendering, WeasyPrint and storage."""

import base64
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.numbers import format_eur, plain
from app.validation import format_iban

LOGO_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".svg": "image/svg+xml"}  # fmt: skip


@dataclass
class DocLine:
    quantity: Decimal
    unit: str
    description: str
    unit_price: Decimal
    line_total: Decimal


@dataclass
class InvoiceDocument:
    """Everything the PDF needs, taken only from frozen snapshot data."""

    kind: str  # "invoice" | "cancellation"
    number: str | None  # None only in the live preview of a draft
    invoice_date: date
    delivery_date: date
    due_date: date
    company: dict
    customer: dict
    lines: list[DocLine]
    shipping_name: str
    shipping_amount: Decimal
    total: Decimal
    cancels_number: str | None = None
    cancels_date: date | None = None


def document_from_invoice(invoice, cancels=None) -> InvoiceDocument:
    """Build the document from a finalized invoice (snapshots and frozen line values only)."""
    lines = sorted(invoice.lines, key=lambda line: line.position)
    return InvoiceDocument(
        kind=invoice.kind,
        number=invoice.number,
        invoice_date=invoice.invoice_date,
        delivery_date=invoice.delivery_date,
        due_date=invoice.invoice_date + timedelta(days=invoice.payment_days),
        company=dict(invoice.company_snapshot or {}),
        customer=dict(invoice.customer_snapshot or {}),
        lines=[
            DocLine(line.quantity, line.unit, line.description, line.unit_price, line.line_total)
            for line in lines
        ],
        shipping_name=invoice.shipping_name or "",
        shipping_amount=invoice.shipping_amount,
        total=invoice.total,
        cancels_number=cancels.number if cancels is not None else None,
        cancels_date=cancels.invoice_date if cancels is not None else None,
    )


def _date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(["html"]),
)
_env.filters["eur"] = format_eur
_env.filters["date_de"] = _date
_env.filters["qty"] = plain
_env.filters["iban"] = lambda v: format_iban((v or "").upper())


def logo_data_uri(logo_path: Path | None) -> str | None:
    """Embed the logo as data URI so WeasyPrint never has to open files or URLs."""
    if logo_path is None:
        return None
    path = Path(logo_path)
    mime = LOGO_MIME.get(path.suffix.lower())
    if mime is None or not path.is_file():
        return None
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def render_invoice_html(doc: InvoiceDocument, logo_uri: str | None) -> str:
    return _env.get_template("pdf/invoice.html").render(doc=doc, logo_uri=logo_uri)


def check_url_allowed(url: str) -> None:
    """Only inline data: URLs may be loaded while rendering (no network, no local files)."""
    if not url.lower().startswith("data:"):
        raise ValueError("Externe Ressourcen sind im PDF nicht erlaubt")


def _safe_url_fetcher(url: str):
    from weasyprint import default_url_fetcher

    check_url_allowed(url)
    return default_url_fetcher(url)


def render_invoice_pdf(doc: InvoiceDocument, logo_path: Path | None) -> bytes:
    from weasyprint import HTML  # lazy: needs Pango, absent on some dev machines

    html = render_invoice_html(doc, logo_data_uri(logo_path))
    return HTML(string=html, url_fetcher=_safe_url_fetcher).write_pdf()


NUMBER_RE = re.compile(r"[0-9]{4}-[0-9]{3,}")


def store_pdf(data_dir: Path, number: str, data: bytes) -> str:
    """Write `invoices/{number}.pdf` exclusively; an existing file is never overwritten.

    `number` must look like `JJJJ-NNN` (ValueError otherwise). A file that could not be written
    completely is removed again.
    """
    if not NUMBER_RE.fullmatch(number):
        raise ValueError(f"Ungültige Rechnungsnummer: {number!r}")
    directory = Path(data_dir) / "invoices"
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{number}.pdf"
    path = directory / filename
    f = open(path, "xb")  # FileExistsError: someone else's file, leave it alone
    try:
        with f:
            f.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return filename
