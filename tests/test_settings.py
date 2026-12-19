from decimal import Decimal

from app.db import SessionLocal
from app.models import AppSettings, LocalFilament, ShippingMethod
from app.settings_service import calc_params_from_settings, default_shipping, mask_iban

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'

CALC_OK = {
    "machine_cost": "1.000,00",
    "depreciation_years": "3",
    "hours_per_year": "2500",
    "watts": "300",
    "kwh_price": "0,41",
    "hourly_rate": "15",
    "consumables": "0,20",
    "wear": "40",
    "profit": "100",
    "discount": "0",
    "rounding_mode": "99",
    "payment_days": "14",
}


def _settings() -> AppSettings:
    with SessionLocal() as db:
        s = db.get(AppSettings, 1)
        db.expunge(s)
        return s


def _post_calc(client, **overrides):
    return client.post("/einstellungen/kalkulation", data={**CALC_OK, **overrides})


def test_settings_page_requires_login(client):
    r = client.get("/einstellungen", follow_redirects=False)
    assert r.status_code in (303, 307)


def test_settings_page_renders(auth_client):
    r = auth_client.get("/einstellungen")
    assert r.status_code == 200
    assert "Muster 3D-Druck" in r.text


def test_update_calc_settings_with_german_numbers(auth_client):
    r = _post_calc(auth_client, kwh_price="0,41", wear="40", machine_cost="1.234,50")
    assert r.status_code in (200, 303)
    s = _settings()
    assert s.kwh_price == Decimal("0.41")
    assert s.wear == Decimal("0.40")
    assert s.machine_cost == Decimal("1234.50")
    assert s.profit == Decimal("1")
    assert s.payment_days == 14


def test_calc_form_shows_percent_not_factor(auth_client):
    html = auth_client.get("/einstellungen").text
    assert 'name="wear" ' in html or 'name="wear"' in html
    assert 'value="40"' in html


def test_invalid_number_shows_form_error(auth_client):
    before = _settings().kwh_price
    r = _post_calc(auth_client, kwh_price="abc")
    assert r.status_code in (200, 422)
    assert "Bitte eine gültige Zahl" in r.text
    assert _settings().kwh_price == before


def test_zero_depreciation_years_rejected(auth_client):
    r = _post_calc(auth_client, depreciation_years="0")
    assert r.status_code in (200, 422)
    assert "größer als 0" in r.text
    assert _settings().depreciation_years == Decimal("3")


def test_zero_hours_per_year_rejected(auth_client):
    r = _post_calc(auth_client, hours_per_year="0")
    assert r.status_code in (200, 422)
    assert "größer als 0" in r.text


def test_discount_100_percent_rejected(auth_client):
    r = _post_calc(auth_client, discount="100")
    assert r.status_code in (200, 422)
    assert "unter 100" in r.text
    assert _settings().discount == Decimal("0")


def test_negative_values_and_bad_ints_rejected(auth_client):
    for field, value in (
        ("machine_cost", "-1"),
        ("kwh_price", "-0,1"),
        ("wear", "-5"),
        ("payment_days", "-1"),
        ("payment_days", "14,5"),
        ("rounding_mode", "bogus"),
    ):
        r = _post_calc(auth_client, **{field: value})
        assert r.status_code in (200, 422), (field, value)
        assert 'class="error"' in r.text, (field, value)


def test_calc_params_from_settings(auth_client):
    _post_calc(auth_client)
    params = calc_params_from_settings(_settings(), Decimal("25"))
    assert params.filament_price_per_kg == Decimal("25")
    assert params.wear == Decimal("0.40")
    assert params.kwh_price == Decimal("0.41")
    assert params.discount == Decimal("0")


def test_company_update_keeps_tax_rule(auth_client):
    data = {
        "company_name": "Muster Druck GmbH", "owner_name": "Erika Mustermann",
        "street": "Musterweg 2", "zip_code": "12345", "city": "Musterstadt",
        "tax_number": "", "vat_id": "", "email": "", "phone": "",
    }  # fmt: skip
    r = auth_client.post("/einstellungen/firma", data=data)
    assert r.status_code in (200, 422)
    assert "Steuernummer oder USt-IdNr." in r.text
    assert _settings().company_name == "Muster 3D-Druck"
    r = auth_client.post("/einstellungen/firma", data={**data, "vat_id": "DE123456789"})
    assert r.status_code in (200, 303)
    assert _settings().company_name == "Muster Druck GmbH"


def test_bank_update(auth_client):
    r = auth_client.post(
        "/einstellungen/bank",
        data={"bank_holder": "E. Mustermann", "iban": "AT61 1904 3002 3457 3201",
              "bic": "MUSTDEXX", "bank_name": "Musterbank"},
    )  # fmt: skip
    assert r.status_code in (200, 303)
    assert _settings().bank_holder == "E. Mustermann"
    assert _settings().iban == "AT611904300234573201"  # stored compact


def test_iban_masked_in_settings_page(auth_client):
    full = "DE89 3704 0044 0532 0130 00"
    html = auth_client.get("/einstellungen").text
    masked = mask_iban(full)
    assert masked == "DE89 **** **** **** **30 00"
    assert masked in html
    # the full IBAN only shows up as the edit field's value
    assert html.count(full) == 1
    assert f'value="{full}"' in html


def test_mask_iban_edge_cases():
    assert mask_iban("") == ""
    assert mask_iban("DE12") == "****"
    assert mask_iban("de02 1234 5678 9012 3456 78") == "DE02 **** **** **** **56 78"


def test_only_one_default_shipping_method(auth_client):
    for name, price in (("Päckchen", "4,99"), ("Paket", "6,99")):
        r = auth_client.post(
            "/einstellungen/versand", data={"name": name, "price": price, "is_default": "on"}
        )
        assert r.status_code in (200, 303)
    with SessionLocal() as db:
        methods = db.query(ShippingMethod).order_by(ShippingMethod.id).all()
        assert [m.name for m in methods] == ["Päckchen", "Paket"]
        assert [m.is_default for m in methods] == [False, True]
        assert methods[1].price == Decimal("6.99")
        assert default_shipping(db).name == "Paket"
        first_id = methods[0].id
    r = auth_client.post(f"/einstellungen/versand/{first_id}/standard")
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        assert [m.is_default for m in db.query(ShippingMethod).order_by(ShippingMethod.id)] == [
            True,
            False,
        ]
        assert default_shipping(db).id == first_id


def test_default_shipping_none_without_methods(auth_client):
    with SessionLocal() as db:
        assert default_shipping(db) is None


def test_edit_and_delete_shipping_method(auth_client):
    auth_client.post("/einstellungen/versand", data={"name": "Brief", "price": "1,60"})
    with SessionLocal() as db:
        mid = db.query(ShippingMethod).one().id
    r = auth_client.post(
        f"/einstellungen/versand/{mid}", data={"name": "Großbrief", "price": "2,75"}
    )
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        m = db.get(ShippingMethod, mid)
        assert (m.name, m.price) == ("Großbrief", Decimal("2.75"))
    r = auth_client.post(f"/einstellungen/versand/{mid}/loeschen")
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        assert db.query(ShippingMethod).count() == 0


def test_shipping_invalid_input_shows_error(auth_client):
    r = auth_client.post("/einstellungen/versand", data={"name": "", "price": "4,99"})
    assert r.status_code in (200, 422)
    assert 'class="error"' in r.text
    r = auth_client.post("/einstellungen/versand", data={"name": "X", "price": "-1"})
    assert r.status_code in (200, 422)
    assert 'class="error"' in r.text
    with SessionLocal() as db:
        assert db.query(ShippingMethod).count() == 0


def test_only_one_default_local_filament(auth_client):
    for name, price in (("PLA schwarz", "19,90"), ("PETG weiß", "24,00")):
        r = auth_client.post(
            "/einstellungen/filamente",
            data={"name": name, "price_per_kg": price, "is_default": "on"},
        )
        assert r.status_code in (200, 303)
    with SessionLocal() as db:
        fil = db.query(LocalFilament).order_by(LocalFilament.id).all()
        assert [f.is_default for f in fil] == [False, True]
        assert fil[0].price_per_kg == Decimal("19.90")
        first_id = fil[0].id
    # editing the first one with is_default moves the flag
    r = auth_client.post(
        f"/einstellungen/filamente/{first_id}",
        data={"name": "PLA schwarz", "price_per_kg": "21", "is_default": "on"},
    )
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        fil = db.query(LocalFilament).order_by(LocalFilament.id).all()
        assert [f.is_default for f in fil] == [True, False]
        assert fil[0].price_per_kg == Decimal("21")


def test_filament_invalid_and_delete(auth_client):
    r = auth_client.post("/einstellungen/filamente", data={"name": "PLA", "price_per_kg": "x"})
    assert r.status_code in (200, 422)
    assert 'class="error"' in r.text
    auth_client.post("/einstellungen/filamente", data={"name": "PLA", "price_per_kg": "20"})
    with SessionLocal() as db:
        fid = db.query(LocalFilament).one().id
    r = auth_client.post(f"/einstellungen/filamente/{fid}/loeschen")
    assert r.status_code in (200, 303)
    with SessionLocal() as db:
        assert db.query(LocalFilament).count() == 0


def test_unknown_item_id_is_404_not_500(auth_client):
    assert auth_client.post("/einstellungen/versand/999/loeschen").status_code == 404
    assert auth_client.post("/einstellungen/filamente/999/standard").status_code == 404


def _logo(client, name, content, ctype="application/octet-stream"):
    return client.post("/einstellungen/logo", files={"logo": (name, content, ctype)})


def test_logo_upload_and_serve(auth_client, config):
    r = _logo(auth_client, "mein.png", PNG, "image/png")
    assert r.status_code in (200, 303)
    assert (config.data_dir / "uploads" / "logo.png").read_bytes() == PNG
    assert _settings().logo_filename == "logo.png"
    r = auth_client.get("/settings/logo")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content == PNG


def test_logo_replace_removes_old_extension(auth_client, config):
    _logo(auth_client, "a.png", PNG)
    r = _logo(auth_client, "b.jpeg", JPEG)
    assert r.status_code in (200, 303)
    uploads = config.data_dir / "uploads"
    assert sorted(p.name for p in uploads.iterdir()) == ["logo.jpg"]
    assert _settings().logo_filename == "logo.jpg"
    r = auth_client.get("/settings/logo")
    assert r.headers["content-type"].startswith("image/jpeg")
    r = _logo(auth_client, "c.svg", SVG)
    assert sorted(p.name for p in uploads.iterdir()) == ["logo.svg"]
    r = auth_client.get("/settings/logo")
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_logo_rejects_wrong_type_and_size(auth_client, config):
    uploads = config.data_dir / "uploads"
    cases = [
        ("x.gif", b"GIF89a" + b"\x00" * 20),  # wrong extension
        ("x.png", JPEG),  # extension does not match content
        ("x.png", b"not an image at all"),
        ("x.svg", b"<html><body>no svg</body></html>"),
        ("x.svg", b"<svg><script>alert(1)</script></svg>"),
        ("x.png", PNG + b"\x00" * (2 * 1024 * 1024)),  # too large
        ("noext", PNG),
    ]
    for name, content in cases:
        r = _logo(auth_client, name, content)
        assert r.status_code in (200, 422), name
        assert 'class="error"' in r.text, name
    assert not uploads.exists() or list(uploads.iterdir()) == []
    assert _settings().logo_filename is None
    assert auth_client.get("/settings/logo").status_code == 404


def test_logo_requires_login(client):
    assert client.get("/settings/logo", follow_redirects=False).status_code in (303, 307)
