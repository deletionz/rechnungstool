"""Draft editor v2: unsaved new invoice, live preview, live search (Task 8)."""

import html
import re
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.invoices import add_free_line, add_line_from_article, create_draft, draft_totals, preview_document
from app.models import (
    AppSettings,
    Article,
    Customer,
    FilamentSort,
    Invoice,
    InvoiceLine,
    ShippingMethod,
)
from app.numbers import format_eur
from app.pdf import render_invoice_html

D = Decimal
HX = {"HX-Request": "true"}


def _counts() -> tuple[int, int]:
    with SessionLocal() as db:
        return (db.scalar(select(func.count()).select_from(Invoice)),
                db.scalar(select(func.count()).select_from(InvoiceLine)))  # fmt: skip


def _customer(company="Muster GmbH", name="Erika Mustermann", city="Musterstadt") -> int:
    with SessionLocal() as db:
        c = Customer(company=company, name=name, street="Musterstraße 1", zip_code="12345", city=city)
        db.add(c)
        db.commit()
        return c.id


def _fixed_article(name="Muster-Service", price="10") -> int:
    with SessionLocal() as db:
        a = Article(kind="fixed", name=name, unit="pauschal", fixed_price=D(price))
        db.add(a)
        db.commit()
        return a.id


def _print_article(db) -> Article:
    fil = FilamentSort(key=sort_key("", "PLA Weiß", "", ""), source="local", material="PLA Weiß",
                       price_per_kg=D("20"))  # fmt: skip
    db.add(fil)
    db.flush()
    art = Article(
        kind="print", name="Muster-Vase", unit="Stück", grams=D("100"), print_minutes=120,
        labor_minutes=15, pieces_per_plate=4, filament_source="sort", filament_ref=fil.key,
        filament_name=fil.material, filament_price_per_kg=fil.price_per_kg, rounding_enabled=True,
    )  # fmt: skip
    db.add(art)
    db.commit()
    return art


# ---- new invoice without an empty draft ---------------------------------------------------


def test_new_invoice_get_creates_no_row(auth_client):
    r = auth_client.get("/rechnungen/neu")
    assert r.status_code == 200
    assert "Rechnungsentwurf" in r.text and 'id="invoice-header"' in r.text
    assert _counts() == (0, 0)
    # the old POST is kept for compatibility: it only sends to the GET page
    old = auth_client.post("/rechnungen/neu", follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"] == "/rechnungen/neu"
    assert _counts() == (0, 0)


def test_new_invoice_buttons_are_links(auth_client):
    for path in ("/", "/rechnungen"):
        page = auth_client.get(path).text
        assert 'href="/rechnungen/neu"' in page
        assert 'action="/rechnungen/neu"' not in page


def test_first_customer_choice_creates_draft_and_redirects(auth_client):
    cid = _customer()
    r = auth_client.post("/rechnungen/neu/kunde", headers=HX, data={"customer_id": str(cid)})
    assert r.status_code == 200
    with SessionLocal() as db:
        inv = db.scalars(select(Invoice)).one()
        assert inv.status == "draft" and inv.customer_id == cid and inv.number is None
        assert inv.payment_days == db.get(AppSettings, 1).payment_days
    assert r.headers["HX-Redirect"] == f"/rechnungen/{inv.id}"
    # without htmx: 303
    plain = auth_client.post("/rechnungen/neu/kunde", data={"customer_id": str(cid)}, follow_redirects=False)
    assert plain.status_code == 303 and re.fullmatch(r"/rechnungen/\d+", plain.headers["location"])
    assert _counts() == (2, 0)


def test_first_customer_choice_rejects_unknown_customer(auth_client):
    for bad in ("", "999", "abc"):
        r = auth_client.post("/rechnungen/neu/kunde", headers=HX, data={"customer_id": bad})
        assert r.status_code == 422 and "Kunden" in r.text
    assert _counts() == (0, 0)


def test_first_line_creates_draft(auth_client):
    with SessionLocal() as db:
        ship = ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True)
        db.add(ship)
        db.commit()
    aid = _fixed_article()
    r = auth_client.post("/rechnungen/neu/positionen/artikel", headers=HX,
                         data={"article_id": str(aid), "quantity": "2"})
    assert r.status_code == 200
    with SessionLocal() as db:
        inv = db.scalars(select(Invoice)).one()
        line = db.scalars(select(InvoiceLine)).one()
        assert (line.invoice_id, line.article_id, line.quantity) == (inv.id, aid, 2)
        assert line.unit_price is None and line.line_total is None  # drafts store no prices
        assert inv.shipping_name == "Päckchen"  # defaults of a new draft
    assert r.headers["HX-Redirect"] == f"/rechnungen/{inv.id}"
    free = auth_client.post(
        "/rechnungen/neu/positionen/frei",
        data={"description": "Beratung", "unit": "Stunde", "quantity": "1", "unit_price": "12,50"},
        follow_redirects=False,
    )  # fmt: skip
    assert free.status_code == 303
    assert _counts() == (2, 2)


def test_first_line_with_bad_values_creates_nothing(auth_client):
    r = auth_client.post("/rechnungen/neu/positionen/artikel", data={"article_id": "999", "quantity": "1"})
    assert r.status_code == 422
    r = auth_client.post("/rechnungen/neu/positionen/frei",
                         data={"description": "", "unit": "Stück", "quantity": "0", "unit_price": "x"})
    assert r.status_code == 422 and "Beschreibung" in r.text
    assert _counts() == (0, 0)


def test_header_only_change_on_unsaved_creates_nothing(auth_client):
    page = auth_client.get("/rechnungen/neu").text
    form = page[page.index('id="invoice-header"'):page.index("</form>", page.index('id="invoice-header"'))]
    assert "/kopf" not in form  # no auto-save target on the unsaved page
    # only "Übernehmen" of the customer creates the draft (Task 9: no hx-post on the select)
    assert 'action="/rechnungen/neu/kunde"' in form and "Übernehmen" in form
    # the other header fields are shown with their defaults but send nothing
    for name in ("delivery_date", "payment_days", "shipping_method_id", "shipping_amount"):
        field = re.search(rf'<(input|select)[^>]*name="{name}"[^>]*>', form).group(0)
        assert "disabled" in field and "hx-" not in field
    r = auth_client.post("/rechnungen/neu/kunde", headers=HX,
                         data={"customer_id": "", "payment_days": "30", "shipping_amount": "3"})
    assert r.status_code == 422
    assert _counts() == (0, 0)


# ---- preview ---------------------------------------------------------------------------------


def _draft_with_lines(db) -> Invoice:
    art = _print_article(db)
    cust = Customer(company="Muster GmbH", name="Erika Mustermann", street="Musterweg 1",
                    zip_code="12345", city="Musterstadt")  # fmt: skip
    db.add(cust)
    db.commit()
    inv = create_draft(db, NOW)
    inv.customer_id = cust.id
    inv.shipping_name, inv.shipping_amount = "Päckchen", D("4.19")
    db.commit()
    add_line_from_article(db, inv, art, 2)
    add_free_line(db, inv, "Einrichtung <Spezial>", "pauschal", 1, D("12.50"))
    return inv


NOW = __import__("datetime").datetime(2026, 12, 17, 10, 0)


def test_preview_uses_pdf_template_and_live_prices(auth_client):
    with SessionLocal() as db:
        inv = _draft_with_lines(db)
        iid = inv.id
        totals = draft_totals(db, inv, None)
        doc = preview_document(db, inv, None, date(2026, 12, 19))
        assert doc.number is None and doc.invoice_date == date(2026, 12, 19)
        assert doc.total == totals.total
        assert [line.line_total for line in doc.lines] == [x.line_total for x in totals.lines]
        assert doc.customer["company"] == "Muster GmbH"
        assert doc.company["company_name"] == "Muster 3D-Druck"
    r = auth_client.get(f"/rechnungen/{iid}/vorschau")
    assert r.status_code == 200 and "<html" not in r.text.split("srcdoc", 1)[0]
    frame = re.search(r'<iframe[^>]*srcdoc="([^"]*)"', r.text)
    assert frame, r.text
    inner = html.unescape(frame.group(1))
    assert "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet." in inner
    assert "Muster-Vase" in inner and "Einrichtung &lt;Spezial&gt;" in inner  # escaped twice
    assert format_eur(totals.total) in inner
    assert "Muster GmbH" in inner
    assert "sandbox" in frame.group(0)


def test_preview_changes_nothing_in_db(auth_client):
    with SessionLocal() as db:
        inv = _draft_with_lines(db)
        iid = inv.id
        art = db.scalars(select(Article)).one()
        art.filament_price_per_kg = D("99")  # stale fallback: pricing would refresh it
        sort = db.scalars(select(FilamentSort)).one()
        sort.price_per_kg = D("25")
        db.commit()
    before = _counts()
    with SessionLocal() as db:
        inv = db.get(Invoice, iid)
        preview_document(db, inv, None, date(2026, 12, 19))
        assert not db.dirty and not db.new and not db.deleted
    assert auth_client.get(f"/rechnungen/{iid}/vorschau").status_code == 200
    assert _counts() == before
    with SessionLocal() as db:
        assert db.scalars(select(Article)).one().filament_price_per_kg == D("99")
        inv = db.get(Invoice, iid)
        assert inv.number is None and inv.invoice_date is None and inv.status == "draft"
        assert all(x.unit_price is None for x in db.scalars(select(InvoiceLine)))


def test_preview_number_placeholder(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.get(f"/rechnungen/{iid}/vorschau")
    inner = html.unescape(re.search(r'srcdoc="([^"]*)"', r.text).group(1))
    assert "Rechnungsnummer wird beim Finalisieren vergeben" in inner
    assert "Kunde noch nicht gewählt" in inner
    unsaved = auth_client.get("/rechnungen/neu/vorschau")
    assert unsaved.status_code == 200
    assert "Rechnungsnummer wird beim Finalisieren vergeben" in html.unescape(unsaved.text)
    assert _counts() == (1, 0)


def test_pdf_with_number_has_no_placeholder():
    from app.pdf import InvoiceDocument

    doc = InvoiceDocument(
        kind="invoice", number="2026-001", invoice_date=date(2026, 12, 19),
        delivery_date=date(2026, 12, 19), due_date=date(2027, 1, 2), company={}, customer={},
        lines=[], shipping_name="", shipping_amount=D("0"), total=D("0"),
    )  # fmt: skip
    out = render_invoice_html(doc, None)
    assert "2026-001" in out and "wird beim Finalisieren vergeben" not in out


def test_preview_of_finalized_invoice_is_refused(auth_client):
    from app.models import allow_finalize

    with SessionLocal() as db, allow_finalize(db):
        inv = Invoice(status="open", number="2026-001", year=2026, seq=1)
        db.add(inv)
        db.commit()
        iid = inv.id
    assert auth_client.get(f"/rechnungen/{iid}/vorschau").status_code in (404, 409)


def test_editor_page_loads_preview_and_listens_for_saves(auth_client, make_draft):
    iid = make_draft()
    page = auth_client.get(f"/rechnungen/{iid}").text
    assert f'hx-get="/rechnungen/{iid}/vorschau"' in page
    assert 'hx-trigger="load, invoice-saved from:body"' in page
    assert 'role="tablist"' in page and 'aria-controls="pane-preview"' in page
    assert 'id="editor-bar"' in page and "Finalisieren …" in page
    # the save button exists only as no-JS fallback
    assert re.search(r"<noscript>\s*<button[^>]*>Kopfdaten speichern</button>\s*</noscript>", page)


def test_saves_emit_invoice_saved_trigger(auth_client, make_draft):
    iid = make_draft()
    r = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX, data={"payment_days": "14"})
    assert r.status_code == 200 and r.headers.get("HX-Trigger") == "invoice-saved"
    bad = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX, data={"payment_days": "x"})
    assert bad.status_code == 422 and "HX-Trigger" not in bad.headers
    with SessionLocal() as db:
        line = add_free_line(db, db.get(Invoice, iid), "X", "Stück", 1, D("1"))
        lid = line.id
    ok = auth_client.post(f"/rechnungen/{iid}/positionen/{lid}", headers=HX,
                          data={"description": "X", "quantity": "2", "manual_price": "1", "unit": "Stück"})
    assert ok.status_code == 200 and ok.headers.get("HX-Trigger") == "invoice-saved"
    nok = auth_client.post(f"/rechnungen/{iid}/positionen/{lid}", headers=HX,
                           data={"description": "X", "quantity": "0", "manual_price": "1", "unit": "Stück"})
    assert nok.status_code == 422 and "HX-Trigger" not in nok.headers


# ---- live search ---------------------------------------------------------------------------


def test_article_live_search_in_draft(auth_client, make_draft):
    iid = make_draft()
    aid = _fixed_article("Kabelhalter")
    _fixed_article("Vase Welle")
    r = auth_client.get(f"/rechnungen/{iid}/artikelsuche", params={"q": "kabel"}, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert "Kabelhalter" in r.text and "Vase Welle" not in r.text
    assert f'action="/rechnungen/{iid}/positionen/artikel"' in r.text
    assert f'name="article_id" value="{aid}"' in r.text and "Hinzufügen" in r.text
    # unsaved page: the hit creates the draft
    r = auth_client.get("/rechnungen/neu/artikelsuche", params={"q": "kabel"}, headers=HX)
    assert 'action="/rechnungen/neu/positionen/artikel"' in r.text
    # output is escaped, the query bounded
    _fixed_article("<b>fett</b>")
    r = auth_client.get(f"/rechnungen/{iid}/artikelsuche", params={"q": "fett" + " " * 500 + "x" * 5000})
    assert r.status_code == 200 and "<b>fett" not in r.text
    r = auth_client.get(f"/rechnungen/{iid}/artikelsuche", params={"q": "<b>"})
    assert "&lt;b&gt;fett&lt;/b&gt;" in r.text and "<b>fett" not in r.text
    assert _counts() == (1, 0)


def test_customer_live_search_sets_customer(auth_client, make_draft):
    iid = make_draft()
    cid = _customer(company="Kabel & Co", name="Max Muster", city="Köln")
    _customer(company="Andere AG", name="Otto Normal", city="Berlin")
    for q in ("kabel", "max", "koeln"):
        r = auth_client.get("/kunden/suche", params={"q": q, "rechnung": str(iid)}, headers=HX)
        assert r.status_code == 200 and "<html" not in r.text
        assert "Kabel &amp; Co" in r.text and "Andere AG" not in r.text, q
    assert f'hx-post="/rechnungen/{iid}/kopf"' in r.text
    assert f'&#34;customer_id&#34;: &#34;{cid}&#34;' in r.text or f'"customer_id": "{cid}"' in html.unescape(r.text)
    # the hit posts the header with the new customer: saved and the select comes back out of band
    s = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX,
                         data={"customer_id": str(cid), "payment_days": "14", "shipping_amount": "0",
                               "from_search": "1"})  # the hit button sends from_search (Task 9)
    assert s.status_code == 200
    assert re.search(r'<select[^>]*id="header-customer_id"[^>]*hx-swap-oob="true"', s.text)
    assert f'<option value="{cid}" selected>' in s.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).customer_id == cid
    # unsaved page: hits create the draft
    r = auth_client.get("/kunden/suche", params={"q": "kabel"}, headers=HX)
    assert 'hx-post="/rechnungen/neu/kunde"' in r.text
    # empty and long queries never fail
    assert auth_client.get("/kunden/suche", params={"q": ""}).status_code == 200
    assert auth_client.get("/kunden/suche", params={"q": "x" * 5000, "rechnung": "abc"}).status_code == 200


def test_invoice_list_finds_drafts_by_customer_company(auth_client, make_draft):
    cid = _customer(company="Firma Sonnenschein", name="Erika Mustermann")
    make_draft(customer_id=cid)
    r = auth_client.get("/rechnungen", params={"q": "sonnenschein"}, headers=HX)
    assert "data-draft" in r.text
    r = auth_client.get("/rechnungen", params={"q": "erika"}, headers=HX)
    assert "data-draft" in r.text


# ---- review fixes (Task 9) -------------------------------------------------------------------


def test_unsaved_customer_select_needs_explicit_choice(auth_client):
    _customer()
    page = auth_client.get("/rechnungen/neu").text
    form = page[page.index('id="invoice-header"'):page.index("</form>", page.index('id="invoice-header"'))]
    select_tag = re.search(r'<select[^>]*name="customer_id"[^>]*>', form).group(0)
    assert "hx-post" not in select_tag and "hx-trigger" not in select_tag  # arrow keys do nothing
    assert re.search(r'<button type="submit"[^>]*>Übernehmen</button>', form)
    assert 'action="/rechnungen/neu/kunde"' in form and "data-submit-once" in form
    assert _counts() == (0, 0)


def test_saved_draft_select_keeps_autosave(auth_client, make_draft):
    iid = make_draft()
    page = auth_client.get(f"/rechnungen/{iid}").text
    form = page[page.index('id="invoice-header"'):page.index("</form>", page.index('id="invoice-header"'))]
    assert f'hx-post="/rechnungen/{iid}/kopf"' in form and 'hx-trigger="change"' in form
    assert "Übernehmen" not in form


def test_customer_select_is_swapped_only_after_live_search(auth_client, make_draft):
    first, second = _customer(), _customer(company="Beispiel AG", name="Max Muster")
    iid = make_draft(customer_id=first)
    base = {"delivery_date": "", "payment_days": "14", "shipping_method_id": "", "shipping_amount": "0"}
    by_select = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX,
                                 data={**base, "customer_id": str(second)})
    assert by_select.status_code == 200
    assert 'id="header-customer_id"' not in by_select.text  # keyboard focus stays in the select
    by_search = auth_client.post(f"/rechnungen/{iid}/kopf", headers=HX,
                                 data={**base, "customer_id": str(first), "from_search": "1"})
    assert 'id="header-customer_id"' in by_search.text and 'hx-swap-oob="true"' in by_search.text
    with SessionLocal() as db:
        assert db.get(Invoice, iid).customer_id == first


def test_hits_and_add_forms_guard_against_double_submit(auth_client, make_draft):
    _customer()
    _fixed_article()
    iid = make_draft()
    for rechnung in ("", str(iid)):
        hits = auth_client.get(f"/kunden/suche?q=Muster&rechnung={rechnung}").text
        assert 'hx-disabled-elt="this"' in hits and '"from_search": "1"' in hits
    for base in ("/rechnungen/neu", f"/rechnungen/{iid}"):
        hits = auth_client.get(f"{base}/artikelsuche?q=Muster").text
        assert "<form" in hits and all("data-submit-once" in f for f in hits.split("<form")[1:])
        page = auth_client.get(base).text
        free = page[page.index('class="free-line"') - 200:]
        assert "data-submit-once" in free[:400]
    script = auth_client.get("/rechnungen/neu").text
    assert "[data-submit-once]" in script and "pageshow" in script


def test_preview_shows_logo_without_warning(auth_client, config, caplog):
    uploads = config.data_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    with SessionLocal() as db:
        db.get(AppSettings, 1).logo_filename = "logo.png"
        db.commit()
    assert "data:image/png;base64" in html.unescape(auth_client.get("/rechnungen/neu/vorschau").text)
    with SessionLocal() as db:
        db.get(AppSettings, 1).logo_filename = "fehlt.png"
        db.commit()
    caplog.clear()
    r = auth_client.get("/rechnungen/neu/vorschau")
    assert r.status_code == 200 and "data:image" not in html.unescape(r.text)
    assert "Logo" not in caplog.text  # the preview is no invoice: no warning


def test_login_focuses_username(auth_client):
    auth_client.post("/logout")
    page = auth_client.get("/login").text
    assert "Anmelden" in page
    tag = re.search(r'<input[^>]*name="username"[^>]*>', page).group(0)
    assert "autofocus" in tag
    assert "autofocus" not in re.search(r'<input[^>]*name="password"[^>]*>', page).group(0)
