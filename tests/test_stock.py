from datetime import datetime
from decimal import Decimal

from app.db import SessionLocal
from app.models import (
    Accessory,
    Article,
    ArticleAccessory,
    Invoice,
    InvoiceLine,
    StockMovement,
    allow_finalize,
)
from app.stock import book, book_invoice, low_stock

NOW = datetime(2026, 12, 17, 10, 0)


def _accessory(db, name="Magnet 6x2", stock=0, min_stock=0, unit_cost="0.08") -> Accessory:
    acc = Accessory(name=name, unit_cost=Decimal(unit_cost), stock=stock, min_stock=min_stock)
    db.add(acc)
    db.commit()
    return acc


def _invoice_with_line(db, accessories, quantity=3, kind="print", number="2026-001",
                       finalize=True) -> Invoice:
    # Lines can only be added while the invoice is a draft (finalize guard), so open it last,
    # through the sanctioned path (`allow_finalize`) the finalize code uses.
    inv = Invoice(kind="invoice", status="draft")
    db.add(inv)
    db.flush()
    snapshot = None if accessories is None else {"accessories": accessories}
    db.add(
        InvoiceLine(
            invoice_id=inv.id, position=1, kind=kind, description="Halter",
            quantity=quantity, calc_snapshot=snapshot,
        )  # fmt: skip
    )
    if finalize:
        _open(db, inv, number)
    db.commit()
    return inv


def _open(db, inv, number="2026-001") -> None:
    with allow_finalize(db):
        inv.status, inv.number = "open", number
        db.commit()


def test_manual_booking_changes_stock(client):
    with SessionLocal() as db:
        acc = _accessory(db, stock=10)
        movement = book(db, acc.id, 5, "Wareneingang", now=NOW)
        db.commit()
        assert acc.stock == 15
        assert movement.quantity == 5
        assert movement.reason == "Wareneingang"
        assert movement.created_at == NOW
        assert movement.invoice_id is None


def test_stock_may_go_negative(client):
    with SessionLocal() as db:
        acc = _accessory(db, stock=2)
        book(db, acc.id, -5, "Korrektur", now=NOW)
        db.commit()
        assert acc.stock == -3


def test_book_invoice_uses_snapshot_quantities(client):
    with SessionLocal() as db:
        acc = _accessory(db, stock=20)
        # The current article would say 99 per piece; the snapshot (4) must win.
        art = Article(kind="print", name="Halter")
        db.add(art)
        db.flush()
        db.add(ArticleAccessory(article_id=art.id, accessory_id=acc.id, qty_per_piece=99))
        inv = _invoice_with_line(
            db,
            [{"accessory_id": acc.id, "name": "Magnet 6x2", "qty_per_piece": 4, "unit_cost": "0.08"}],
            quantity=3,
        )
        book_invoice(db, inv, -1, NOW)
        db.commit()
        assert acc.stock == 8
        mv = db.query(StockMovement).one()
        assert mv.quantity == -12
        assert mv.reason == "Rechnung 2026-001"
        assert mv.invoice_id == inv.id

        book_invoice(db, inv, 1, NOW)
        db.commit()
        assert acc.stock == 20
        last = db.query(StockMovement).order_by(StockMovement.id.desc()).first()
        assert last.quantity == 12
        assert last.reason == "Storno 2026-001"


def test_book_invoice_skips_lines_without_accessories_and_missing_accessories(client):
    with SessionLocal() as db:
        acc = _accessory(db, stock=5)
        inv = _invoice_with_line(db, None, kind="fixed", finalize=False)
        db.add(InvoiceLine(invoice_id=inv.id, position=2, kind="print", quantity=1, calc_snapshot={"accessories": []}))
        db.add(
            InvoiceLine(
                invoice_id=inv.id, position=3, kind="print", quantity=2,
                calc_snapshot={"accessories": [
                    {"accessory_id": 9999, "name": "Weg", "qty_per_piece": 1, "unit_cost": "1"},
                    {"accessory_id": acc.id, "name": "Magnet", "qty_per_piece": 1, "unit_cost": "0.08"},
                ]},
            )  # fmt: skip
        )
        _open(db, inv)
        book_invoice(db, inv, -1, NOW)
        db.commit()
        assert acc.stock == 3
        assert db.query(StockMovement).count() == 1


def test_interleaved_bookings_do_not_lose_updates(client):
    with SessionLocal() as setup:
        acc_id = _accessory(setup, stock=10).id
    with SessionLocal() as a, SessionLocal() as b:
        acc_a = a.get(Accessory, acc_id)
        acc_b = b.get(Accessory, acc_id)  # both hold stock == 10
        assert acc_a.stock == acc_b.stock == 10
        book(a, acc_id, 5, "A", now=NOW)
        a.commit()
        book(b, acc_id, 3, "B", now=NOW)
        b.commit()
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id).stock == 18
        assert sum(m.quantity for m in db.query(StockMovement)) == 8


def test_book_invoice_skips_zero_quantity_items(client):
    with SessionLocal() as db:
        acc = _accessory(db, stock=5)
        inv = _invoice_with_line(
            db, [{"accessory_id": acc.id, "name": "x", "qty_per_piece": 0, "unit_cost": "0.08"}]
        )
        book_invoice(db, inv, -1, NOW)
        db.commit()
        assert acc.stock == 5
        assert db.query(StockMovement).count() == 0


def test_booking_rejects_oversized_numbers(auth_client):
    with SessionLocal() as db:
        acc_id = _accessory(db, stock=1).id
    for qty in ("1000001", "9" * 40):
        r = auth_client.post(f"/zubehoer/{acc_id}/buchung", data={"quantity": qty, "reason": "x"})
        assert r.status_code == 422
    r = auth_client.post("/zubehoer", data=_form(stock="9" * 40, min_stock="9" * 40))
    assert r.status_code == 422
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id).stock == 1


def test_low_stock_list(client):
    with SessionLocal() as db:
        low = _accessory(db, name="Knapp", stock=2, min_stock=5)
        _accessory(db, name="Genau", stock=5, min_stock=5)
        _accessory(db, name="Viel", stock=50, min_stock=5)
        assert [a.id for a in low_stock(db)] == [low.id]


def _form(**over):
    return {"name": "Magnet 6x2", "unit_cost": "0,08", "min_stock": "10", "stock": "0", **over}


def test_requires_login(client):
    assert client.get("/zubehoer", follow_redirects=False).status_code == 303


def test_create_with_initial_stock_records_movement(auth_client):
    r = auth_client.post("/zubehoer", data=_form(stock="+100"), follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        acc = db.query(Accessory).one()
        assert acc.stock == 100
        assert acc.unit_cost == Decimal("0.08")
        mv = db.query(StockMovement).one()
        assert (mv.quantity, mv.reason) == (100, "Anfangsbestand")


def test_create_validation_keeps_typed_values(auth_client):
    r = auth_client.post("/zubehoer", data=_form(name="", unit_cost="abc", min_stock="-1", stock="x"))
    assert r.status_code == 422
    assert "Bitte Name angeben." in r.text
    assert 'value="abc"' in r.text
    with SessionLocal() as db:
        assert db.query(Accessory).count() == 0


def test_list_marks_low_stock(auth_client):
    with SessionLocal() as db:
        _accessory(db, name="Knapp", stock=1, min_stock=5)
    r = auth_client.get("/zubehoer")
    assert r.status_code == 200
    assert "Knapp" in r.text
    assert "Unter Mindestbestand" in r.text


def test_manual_booking_via_form(auth_client):
    with SessionLocal() as db:
        acc_id = _accessory(db, stock=1).id
    r = auth_client.post(
        f"/zubehoer/{acc_id}/buchung", data={"quantity": "-3", "reason": "Korrektur"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id).stock == -2
    page = auth_client.get(f"/zubehoer/{acc_id}")
    assert "Korrektur" in page.text


def test_manual_booking_rejects_zero_and_missing_reason(auth_client):
    with SessionLocal() as db:
        acc_id = _accessory(db, stock=1).id
    for data in ({"quantity": "0", "reason": "x"}, {"quantity": "2", "reason": " "}, {"quantity": "1,5", "reason": "x"}):
        r = auth_client.post(f"/zubehoer/{acc_id}/buchung", data=data)
        assert r.status_code == 422
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id).stock == 1
        assert db.query(StockMovement).count() == 0


def test_update_accessory(auth_client):
    with SessionLocal() as db:
        acc_id = _accessory(db, stock=7).id
    r = auth_client.post(
        f"/zubehoer/{acc_id}", data={"name": "Neu", "unit_cost": "1.234,50", "min_stock": "3"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303
    with SessionLocal() as db:
        acc = db.get(Accessory, acc_id)
        assert (acc.name, acc.unit_cost, acc.min_stock, acc.stock) == ("Neu", Decimal("1234.50"), 3, 7)


def test_cannot_delete_accessory_in_use(auth_client):
    with SessionLocal() as db:
        acc = _accessory(db)
        art = Article(kind="print", name="Halter")
        db.add(art)
        db.flush()
        db.add(ArticleAccessory(article_id=art.id, accessory_id=acc.id, qty_per_piece=2))
        db.commit()
        acc_id = acc.id
    page = auth_client.get(f"/zubehoer/{acc_id}/loeschen")
    assert "Stückliste" in page.text
    r = auth_client.post(f"/zubehoer/{acc_id}/loeschen")
    assert r.status_code == 409
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id) is not None


def test_delete_unused_accessory(auth_client):
    with SessionLocal() as db:
        acc_id = _accessory(db, stock=3).id
        book(db, acc_id, 1, "Wareneingang", now=NOW)
        db.commit()
    r = auth_client.post(f"/zubehoer/{acc_id}/loeschen", follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Accessory, acc_id) is None
        assert db.query(StockMovement).count() == 0
