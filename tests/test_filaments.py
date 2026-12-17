from decimal import Decimal

from app.db import SessionLocal
from app.filaments import (
    FilamentOption,
    NoFilamentPrice,
    default_local_filament,
    list_filaments,
    resolve_filament_price,
)
from app.models import Article, LocalFilament

D = Decimal


def test_list_filaments_local_only(client):
    with SessionLocal() as db:
        db.add_all([LocalFilament(name="PLA Weiß", price_per_kg=D("19.90"), is_default=True),
                    LocalFilament(name="PETG Grau", price_per_kg=D("24"))])
        db.commit()
        options, note = list_filaments(db, None)
    assert note is None
    assert [o.name for o in options] == ["PLA Weiß", "PETG Grau"]
    assert all(isinstance(o, FilamentOption) and o.source == "local" for o in options)
    assert options[0].price_per_kg == D("19.90")


def test_default_local_filament_fallbacks(client):
    with SessionLocal() as db:
        assert default_local_filament(db) is None
        db.add_all([LocalFilament(name="A", price_per_kg=D("20")),
                    LocalFilament(name="B", price_per_kg=D("21"), is_default=True)])
        db.commit()
        assert default_local_filament(db).name == "B"
        db.query(LocalFilament).update({"is_default": False})
        db.commit()
        assert default_local_filament(db).name == "A"


def test_resolve_price_local_source(client):
    with SessionLocal() as db:
        fil = LocalFilament(name="PLA", price_per_kg=D("22.50"))
        db.add(fil)
        db.flush()
        art = Article(kind="print", name="X", filament_source="local", filament_ref=str(fil.id),
                      filament_price_per_kg=D("10"))
        db.add(art)
        db.commit()
        assert resolve_filament_price(db, art, None) == D("22.50")
        assert art.filament_price_per_kg == D("22.50")


def test_resolve_price_fallback_and_missing(client):
    with SessionLocal() as db:
        art = Article(kind="print", name="X", filament_source="bambuddy", filament_ref="7",
                      filament_price_per_kg=D("18"))
        assert resolve_filament_price(db, art, None) == D("18")
        art2 = Article(kind="print", name="Y", filament_source=None)
        try:
            resolve_filament_price(db, art2, None)
        except NoFilamentPrice:
            pass
        else:
            raise AssertionError("expected NoFilamentPrice")
