from decimal import Decimal

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.models import Accessory, Article, ArticleAccessory, FilamentSort, Invoice, InvoiceLine

D = Decimal


def _setup_refs() -> tuple[str, int]:
    """Local sort "PLA Weiß" at 20 EUR/kg and an accessory costing 0.08; returns (sort key, accessory_id)."""
    with SessionLocal() as db:
        fil = FilamentSort(key=sort_key("", "PLA Weiß", "", ""), source="local",
                           material="PLA Weiß", price_per_kg=D("20"))  # fmt: skip
        acc = Accessory(name="Magnet 8 mm", unit_cost=D("0.08"))
        db.add_all([fil, acc])
        db.commit()
        return fil.key, acc.id


def _form(filament_key, accessory_id, **over):
    data = {
        "kind": "print", "name": "Muster-Vase", "unit": "Stück",
        "grams": "100", "print_minutes": "120", "labor_minutes": "15", "pieces_per_plate": "4",
        "filament": f"sort:{filament_key}",
        "acc_id": [str(accessory_id)], "acc_qty": ["4"],
        "wear": "", "profit": "", "discount": "", "consumables": "", "manual_price": "",
        "rounding_enabled": "1",
    }
    data.update(over)
    return data


def _create(client, data):
    return client.post("/artikel", data=data, follow_redirects=False)


def test_requires_login(client):
    assert client.get("/artikel", follow_redirects=False).status_code == 303


def test_create_print_article_and_live_calc(auth_client):
    fil, acc = _setup_refs()
    data = _form(fil, acc)
    r = _create(auth_client, data)
    assert r.status_code == 303, r.text
    with SessionLocal() as db:
        art = db.query(Article).one()
        assert art.name == "Muster-Vase" and art.filament_source == "sort"
        assert art.filament_ref == fil and art.filament_name == "PLA Weiß"
        assert art.filament_price_per_kg == D("20")
        assert art.profit is None
        link = db.query(ArticleAccessory).one()
        assert link.qty_per_piece == 4
    assert "Muster-Vase" in auth_client.get("/artikel").text
    r = auth_client.post("/artikel/calc", data=data)
    assert r.status_code == 200
    assert "5,99 €" in r.text
    assert "<html" not in r.text


def test_article_overrides_beat_settings(auth_client):
    fil, acc = _setup_refs()
    base = auth_client.post("/artikel/calc", data=_form(fil, acc)).text
    over = auth_client.post("/artikel/calc", data=_form(fil, acc, profit="50")).text
    assert base != over
    assert "5,99 €" in base and "5,99 €" not in over
    _create(auth_client, _form(fil, acc, profit="50"))
    with SessionLocal() as db:
        assert db.query(Article).one().profit == D("0.5")
    page = auth_client.get("/artikel/1/bearbeiten").text
    assert 'name="profit"' in page and 'value="50"' in page


def test_fixed_price_article_has_no_calc(auth_client):
    r = _create(auth_client, {"kind": "fixed", "name": "Beratung", "unit": "Stunde",
                              "fixed_price": "45,50"})
    assert r.status_code == 303
    with SessionLocal() as db:
        art = db.query(Article).one()
        assert art.fixed_price == D("45.50") and art.grams is None and art.unit == "Stunde"
    page = auth_client.get("/artikel/1/bearbeiten").text
    assert 'id="print-part" hidden' in page
    assert "45,5" in page
    r = auth_client.post("/artikel/calc", data={"kind": "fixed", "fixed_price": "45,50"})
    assert "Keine Kalkulation" in r.text


def test_live_calc_invalid_input_returns_error_partial(auth_client):
    fil, acc = _setup_refs()
    for bad in ({"grams": "abc"}, {"pieces_per_plate": "0"}, {"print_minutes": "-5"},
                {"discount": "100"}):
        r = auth_client.post("/artikel/calc", data=_form(fil, acc, **bad))
        assert r.status_code == 200
        assert 'role="alert"' in r.text
        assert "Stückpreis" not in r.text


def test_live_calc_without_filament_is_clear_error(auth_client):
    r = auth_client.post("/artikel/calc", data={
        "kind": "print", "grams": "10", "print_minutes": "30", "labor_minutes": "0",
        "pieces_per_plate": "1", "filament": ""})
    assert r.status_code == 200
    assert "Noch keine Filament-Sorte vorhanden" in r.text  # validation names the way out


def test_create_validation_errors_rerender_422(auth_client):
    fil, acc = _setup_refs()
    r = _create(auth_client, _form(fil, acc, name="", grams="1,5x", acc_qty=["0"]))
    assert r.status_code == 422
    assert "1,5x" in r.text
    with SessionLocal() as db:
        assert db.query(Article).count() == 0


def test_edit_replaces_bill_of_materials(auth_client):
    fil, acc = _setup_refs()
    _create(auth_client, _form(fil, acc))
    r = auth_client.post("/artikel/1", data=_form(fil, acc, name="Neu", acc_id=[""], acc_qty=[""]),
                         follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Article, 1).name == "Neu"
        assert db.query(ArticleAccessory).count() == 0


def test_delete_article_keeps_draft_line(auth_client, make_draft):
    fil, acc = _setup_refs()
    _create(auth_client, _form(fil, acc))
    inv = make_draft()
    with SessionLocal() as db:
        db.add(InvoiceLine(invoice_id=inv, position=1, kind="print", article_id=1,
                           description="Muster-Vase", quantity=2, unit_price=D("5.99"),
                           line_total=D("11.98")))
        db.commit()
    assert "Muster-Vase" in auth_client.get("/artikel/1/loeschen").text
    r = auth_client.post("/artikel/1/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Article).count() == 0
        assert db.query(ArticleAccessory).count() == 0
        line = db.query(InvoiceLine).one()
        assert line.article_id is None
        assert line.description == "Muster-Vase" and line.line_total == D("11.98")
        assert db.get(Invoice, inv) is not None


def test_nonsense_filament_and_accessory_ids_give_errors_not_500(auth_client):
    fil, acc = _setup_refs()
    cases = (
        {"filament": "local:²"},
        {"filament": "local:99999999999999999999"},
        {"filament": "bambuddy:"},
        {"filament": "sort:"},
        {"filament": "sort:nicht|da||"},
        {"filament": "sort:" + "x" * 600},
        {"filament": "irgendwas"},
        {"acc_id": ["²"]},
        {"acc_id": ["99999999999999999999"]},
    )
    for bad in cases:
        r = auth_client.post("/artikel/calc", data=_form(fil, acc, **bad))
        assert r.status_code == 200 and 'role="alert"' in r.text, bad
        assert "Stückpreis" not in r.text
        r = _create(auth_client, _form(fil, acc, **bad))
        assert r.status_code == 422, bad
    with SessionLocal() as db:
        assert db.query(Article).count() == 0


def test_deleted_local_sort_uses_same_fallback_in_calc_and_article_price(auth_client):
    from app.filaments import article_price

    fil, acc = _setup_refs()
    _create(auth_client, _form(fil, acc))
    with SessionLocal() as db:
        db.query(FilamentSort).filter_by(key=fil).delete()
        db.commit()
        expected = article_price(db, db.get(Article, 1), None).unit_price
    assert expected == D("5.99")
    page = auth_client.get("/artikel/1/bearbeiten").text
    assert "5,99 €" in page
    calc = auth_client.post("/artikel/calc", data={**_form(fil, acc), "article_id": "1"})
    assert "5,99 €" in calc.text
    # a new article cannot pick the vanished sort; the edit page keeps it as stored selection
    assert _create(auth_client, _form(fil, acc)).status_code == 422
    assert "PLA Weiß (gespeichert)" in page
    assert auth_client.post("/artikel/1", data=_form(fil, acc), follow_redirects=False).status_code == 303


def test_bom_row_partial_endpoint(auth_client):
    _, acc = _setup_refs()
    r = auth_client.get("/artikel/stueckliste/zeile")
    assert r.status_code == 200
    assert 'name="acc_id"' in r.text and f'value="{acc}"' in r.text and 'name="acc_qty"' in r.text
    assert "<html" not in r.text
    form = auth_client.get("/artikel/neu").text
    assert 'hx-get="/artikel/stueckliste/zeile"' in form


def test_bambuddy_fallback_survives_save(auth_client):
    with SessionLocal() as db:
        db.add(Article(kind="print", name="B", grams=D("10"), print_minutes=30, labor_minutes=0,
                       pieces_per_plate=1, filament_source="bambuddy", filament_ref="42",
                       filament_name="PLA Rot", filament_price_per_kg=D("18")))
        db.commit()
    data = _form(0, 0, name="B2", filament="bambuddy:42", acc_id=[], acc_qty=[])
    # a new article has no fallback price for an unreachable Bambuddy filament: refused
    assert _create(auth_client, data).status_code == 422
    r = auth_client.post("/artikel/1", data=data, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        a = db.get(Article, 1)
        assert a.filament_price_per_kg == D("18") and a.filament_name == "PLA Rot"
        assert db.get(Article, 2) is None


def test_sort_key_with_special_characters_round_trips_through_the_form(auth_client):
    from markupsafe import escape

    material = 'PLA "Spezial" <&> | Rot'
    key = sort_key("Marke & Co", material, "", "")
    with SessionLocal() as db:
        db.add(FilamentSort(key=key, source="local", brand="Marke & Co", material=material,
                            price_per_kg=D("21")))  # fmt: skip
        db.commit()
    form = auth_client.get("/artikel/neu").text
    assert f'value="{escape("sort:" + key)}"' in form and "<&>" not in form
    data = _form(key, 0, acc_id=[], acc_qty=[])
    assert _create(auth_client, data).status_code == 303
    with SessionLocal() as db:
        art = db.query(Article).one()
        assert art.filament_ref == key and art.filament_price_per_kg == D("21")
    page = auth_client.get(f"/artikel/{art.id}/bearbeiten").text
    assert f'value="{escape("sort:" + key)}" selected' in page
