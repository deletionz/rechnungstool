import io
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.pdf import (
    DocLine,
    InvoiceDocument,
    check_url_allowed,
    document_from_invoice,
    logo_data_uri,
    render_invoice_html,
    render_invoice_pdf,
    store_pdf,
)

PARA19 = "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet."

COMPANY = {
    "company_name": "Muster 3D-Druck", "owner_name": "Erika Mustermann",
    "street": "Musterstraße 1", "zip_code": "12345", "city": "Musterstadt",
    "tax_number": "12/345/67890", "vat_id": "", "email": "erika@example.com", "phone": "",
    "bank_holder": "Erika Mustermann", "iban": "DE00 0000 0000 0000 0000 00", "bic": "",
    "bank_name": "Musterbank", "logo_path": None,
}  # fmt: skip
CUSTOMER = {
    "company": "Beispiel GmbH", "name": "Max Beispiel", "street": "Beispielweg 5",
    "zip_code": "54321", "city": "Beispielstadt", "country": "", "email": "", "phone": "",
}  # fmt: skip


def make_doc(**over) -> InvoiceDocument:
    base = dict(
        kind="invoice", number="2026-001", invoice_date=date(2026, 12, 17),
        delivery_date=date(2026, 12, 10), due_date=date(2026, 12, 31),
        company=COMPANY, customer=CUSTOMER,
        lines=[DocLine(D("2"), "Stk.", "Halterung <b>PLA</b>", D("12.50"), D("25.00"))],
        shipping_name="Paket", shipping_amount=D("4.90"), total=D("29.90"),
        cancels_number=None, cancels_date=None,
    )  # fmt: skip
    base.update(over)
    return InvoiceDocument(**base)


def test_html_contains_required_fields():
    html = render_invoice_html(make_doc(), None)
    for text in [
        "Rechnung", "2026-001", "17.12.2026", "Beispiel GmbH", "Max Beispiel", "Beispielweg 5",
        "54321 Beispielstadt", "Muster 3D-Druck", "Halterung", "25,00 €", "29,90 €",
        PARA19, "zahlbar bis 31.12.2026", "DE00 0000 0000 0000 0000 00", "12/345/67890",
        "10.12.2026", "Paket", "4,90 €",
    ]:  # fmt: skip
        assert text in html, text


def test_html_escapes_user_text():
    html = render_invoice_html(make_doc(), None)
    assert "<b>PLA</b>" not in html
    assert "&lt;b&gt;PLA&lt;/b&gt;" in html


def test_html_delivery_equals_invoice_date_text():
    html = render_invoice_html(make_doc(delivery_date=date(2026, 12, 17)), None)
    assert "Lieferdatum entspricht Rechnungsdatum" in html


def test_html_delivery_date_shown_when_different():
    html = render_invoice_html(make_doc(), None)
    assert "Lieferdatum entspricht Rechnungsdatum" not in html
    assert "Lieferdatum" in html


def test_html_no_shipping_line_when_zero():
    html = render_invoice_html(make_doc(shipping_name="Paket", shipping_amount=D("0"),
                                        total=D("25.00")), None)
    assert "Paket" not in html
    assert "Versand" not in html


def test_html_cancellation_reference():
    doc = make_doc(kind="cancellation", number="2026-002", cancels_number="2025-014",
                   cancels_date=date(2025, 12, 30), total=D("-29.90"),
                   lines=[DocLine(D("2"), "Stk.", "Halterung", D("12.50"), D("-25.00"))])
    html = render_invoice_html(doc, None)
    assert "Stornorechnung" in html
    assert "Stornorechnung zu Rechnung 2025-014 vom 30.12.2025" in html
    assert PARA19 in html


def test_html_invoice_has_no_cancellation_reference():
    assert "Stornorechnung" not in render_invoice_html(make_doc(), None)


def test_html_embeds_logo_as_data_uri():
    html = render_invoice_html(make_doc(), "data:image/png;base64,AAAA")
    assert 'src="data:image/png;base64,AAAA"' in html


def test_logo_data_uri(tmp_path):
    png = tmp_path / "logo.png"
    png.write_bytes(b"\x89PNG")
    assert logo_data_uri(png) == "data:image/png;base64,iVBORw=="
    svg = tmp_path / "logo.svg"
    svg.write_text("<svg/>")
    assert logo_data_uri(svg).startswith("data:image/svg+xml;base64,")
    assert logo_data_uri(None) is None
    assert logo_data_uri(tmp_path / "missing.png") is None


def test_url_fetcher_allows_only_data_urls():
    check_url_allowed("data:image/png;base64,AAAA")
    for bad in [
        "http://example.com/x.png", "https://example.com/x.png",
        "file:///etc/passwd", "file:///C:/Windows/win.ini", "/etc/passwd", "logo.png",
    ]:  # fmt: skip
        with pytest.raises(ValueError):
            check_url_allowed(bad)


def test_document_from_invoice_uses_snapshots_and_frozen_values():
    lines = [
        SimpleNamespace(position=2, description="B", unit="Std.", quantity=D("1"),
                        unit_price=D("3.00"), line_total=D("3.00")),
        SimpleNamespace(position=1, description="A", unit="Stk.", quantity=D("2"),
                        unit_price=D("5.00"), line_total=D("10.00")),
    ]
    inv = SimpleNamespace(
        kind="invoice", number="2026-005", invoice_date=date(2026, 1, 30),
        delivery_date=date(2026, 1, 30), payment_days=14, shipping_name="",
        shipping_amount=D("0"), total=D("13.00"), company_snapshot=COMPANY,
        customer_snapshot=CUSTOMER, lines=lines,
    )  # fmt: skip
    doc = document_from_invoice(inv)
    assert doc.due_date == date(2026, 2, 13)
    assert [line.description for line in doc.lines] == ["A", "B"]
    assert doc.lines[0].line_total == D("10.00")
    assert doc.company == COMPANY and doc.customer == CUSTOMER
    assert doc.cancels_number is None

    storno = SimpleNamespace(**{**inv.__dict__, "kind": "cancellation", "number": "2026-006"})
    doc2 = document_from_invoice(storno, cancels=inv)
    assert doc2.cancels_number == "2026-005"
    assert doc2.cancels_date == date(2026, 1, 30)


def test_store_pdf_writes_and_returns_filename(tmp_path):
    name = store_pdf(tmp_path, "2026-001", b"%PDF-data")
    assert name == "2026-001.pdf"
    assert (tmp_path / "invoices" / name).read_bytes() == b"%PDF-data"


def test_store_pdf_never_overwrites(tmp_path):
    store_pdf(tmp_path, "2026-001", b"first")
    with pytest.raises(FileExistsError):
        store_pdf(tmp_path, "2026-001", b"second")
    assert (tmp_path / "invoices" / "2026-001.pdf").read_bytes() == b"first"


@pytest.mark.parametrize("bad", ["../2026-001", "2026-01", "abc", "2026-001/x", "2026-001.pdf",
                                 "", "20261-001", "2026-001\n"])  # fmt: skip
def test_store_pdf_rejects_bad_numbers(tmp_path, bad):
    with pytest.raises(ValueError):
        store_pdf(tmp_path, bad, b"%PDF")
    assert not (tmp_path / "invoices").exists() or list((tmp_path / "invoices").iterdir()) == []


def test_store_pdf_accepts_four_digit_seq(tmp_path):
    assert store_pdf(tmp_path, "2027-1000", b"%PDF") == "2027-1000.pdf"


def test_store_pdf_removes_partial_file(tmp_path):
    with pytest.raises(TypeError):
        store_pdf(tmp_path, "2026-001", "kein bytes-Objekt")  # write() fails after open
    assert not (tmp_path / "invoices" / "2026-001.pdf").exists()


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)


@pytest.mark.requires_weasyprint
def test_pdf_contains_required_fields():
    data = render_invoice_pdf(make_doc(), None)
    assert data.startswith(b"%PDF")
    text = " ".join(_pdf_text(data).split())
    for needle in ["2026-001", "17.12.2026", "Beispiel GmbH", "Halterung", "29,90 €",
                   PARA19, "zahlbar bis 31.12.2026", "DE00 0000 0000 0000 0000 00"]:  # fmt: skip
        assert needle in text, needle


@pytest.mark.requires_weasyprint
def test_pdf_cancellation_reference():
    doc = make_doc(kind="cancellation", cancels_number="2025-014",
                   cancels_date=date(2025, 12, 30))
    text = " ".join(_pdf_text(render_invoice_pdf(doc, None)).split())
    assert "Stornorechnung zu Rechnung 2025-014 vom 30.12.2025" in text


def test_html_renders_from_invoice_with_integer_quantities():
    # InvoiceLine.quantity is an int column; the real finalize path must render it.
    lines = [
        SimpleNamespace(position=1, description="Halter", unit="Stück", quantity=2,
                        unit_price=D("5.00"), line_total=D("10.00")),
    ]
    inv = SimpleNamespace(
        kind="invoice", number="2026-007", invoice_date=date(2026, 1, 30),
        delivery_date=date(2026, 1, 30), payment_days=14, shipping_name="",
        shipping_amount=D("0"), total=D("10.00"), company_snapshot=COMPANY,
        customer_snapshot=CUSTOMER, lines=lines,
    )  # fmt: skip
    html = render_invoice_html(document_from_invoice(inv), None)
    assert ">2<" in html.replace(" ", "")
