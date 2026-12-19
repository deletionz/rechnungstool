"""Fill an EMPTY data directory with invented demo data (for looking at the pages).

    DATA_DIR=<ordner> .venv/Scripts/python scripts/demo_data.py

Creates: company "Muster 3D-Druck" (setup done), login `demo` / `demo-passwort-1`, customers,
local filament sorts (one "knapp"), articles, accessories, a shipping method, a draft and a
finalized invoice. The finalized invoice gets a tiny fake PDF (WeasyPrint is not needed), so
it is only for looking at the pages, never for real use. All names, addresses and numbers are
made up. Refuses to run on a data directory that already has a user.
"""

import os
import sqlite3
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.auth import hash_password  # noqa: E402
from app.config import DB_FILENAME  # noqa: E402
from app.db import SessionLocal, init_engine, run_migrations  # noqa: E402
from app.filament_sorts import sort_key  # noqa: E402
from app.invoices import add_free_line, add_line_from_article, create_draft, finalize_invoice  # noqa: E402
from app.models import Accessory, Article, Customer, FilamentSort, ShippingMethod, User  # noqa: E402
from app.settings_service import get_settings  # noqa: E402

D = Decimal
DEMO_USER = "demo"
DEMO_PASSWORD = "demo-passwort-1"  # invented, local demo only
FAKE_PDF = b"%PDF-1.4\n% Demo - kein echtes Rechnungs-PDF\n%%EOF\n"


def fake_render(doc, logo_path) -> bytes:
    """Stands in for WeasyPrint: the demo only needs some PDF bytes on disk."""
    return FAKE_PDF


def _has_users(db_path: Path) -> bool:
    """True if the database file already has a users table with at least one row (read-only)."""
    if not db_path.exists():
        return False
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
            return False
        return con.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    finally:
        con.close()


def main() -> None:
    data_dir = Path(os.environ.get("DATA_DIR", "")).resolve()
    if not os.environ.get("DATA_DIR"):
        sys.exit("DATA_DIR fehlt")
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / DB_FILENAME
    if _has_users(db_path):  # check BEFORE migrating, so a real database is never touched
        sys.exit("Datenordner hat schon Daten – Demo-Daten nur in einen leeren Ordner.")
    run_migrations(db_path)
    engine = init_engine(db_path)
    now = datetime(2026, 12, 18, 10, 0)
    with SessionLocal() as db:
        if db.query(User).count():
            sys.exit("Datenordner hat schon Daten – Demo-Daten nur in einen leeren Ordner.")
        s = get_settings(db)
        s.company_name, s.owner_name = "Muster 3D-Druck", "Erika Mustermann"
        s.street, s.zip_code, s.city = "Musterstraße 1", "12345", "Musterstadt"
        s.tax_number, s.email, s.phone = "12/345/67890", "erika@example.com", "0123 456789"
        s.bank_holder, s.iban, s.bank_name = "Erika Mustermann", "DE89370400440532013000", "Musterbank"
        s.start_year, s.start_seq, s.setup_complete = 2026, 1, True
        db.add(User(username=DEMO_USER, password_hash=hash_password(DEMO_PASSWORD)))

        db.add(ShippingMethod(name="Päckchen", price=D("4.19"), is_default=True))
        customers = [
            Customer(company="Beispiel GmbH", name="Max Mustermann", street="Beispielweg 7",
                     zip_code="54321", city="Beispielstadt", email="max@example.com"),
            Customer(company=None, name="Erika Musterfrau", street="Lindenallee 12",
                     zip_code="10115", city="Berlin"),
            Customer(company="Werkstatt Sonnenschein e. V. mit sehr langem Vereinsnamen",
                     name="Otto Normalverbraucher", street="Am Markt 3", zip_code="80331",
                     city="München"),
        ]
        db.add_all(customers)
        sorts = [
            FilamentSort(key=sort_key("Musterfila", "PLA", "", "Weiß"), source="local",
                         brand="Musterfila", material="PLA", color="Weiß", rgba="FFFFFFFF",
                         price_per_kg=D("22.90"), remaining_g=1800),
            FilamentSort(key=sort_key("Musterfila", "PETG", "", "Grau"), source="local",
                         brand="Musterfila", material="PETG", color="Grau", rgba="808080FF",
                         price_per_kg=D("26.00"), remaining_g=120),
        ]
        db.add_all(sorts)
        db.add_all([
            Accessory(name="Magnet 10 × 3 mm", unit_cost=D("0.12"), stock=240, min_stock=50),
            Accessory(name="Gewindeeinsatz M3", unit_cost=D("0.05"), stock=12, min_stock=100),
        ])
        db.flush()
        vase = Article(
            kind="print", name="Muster-Vase", unit="Stück", grams=D("85"), print_minutes=150,
            labor_minutes=10, pieces_per_plate=1, filament_source="sort",
            filament_ref=sorts[0].key, filament_name="Musterfila PLA Weiß",
            filament_price_per_kg=sorts[0].price_per_kg, rounding_enabled=True,
        )  # fmt: skip
        holder = Article(
            kind="print", name="Kabelhalter (4er-Set)", unit="Stück", grams=D("24"),
            print_minutes=45, labor_minutes=5, pieces_per_plate=4, filament_source="sort",
            filament_ref=sorts[1].key, filament_name="Musterfila PETG Grau",
            filament_price_per_kg=sorts[1].price_per_kg, rounding_enabled=True,
        )  # fmt: skip
        service = Article(kind="fixed", name="Konstruktion je Stunde", unit="Stunde",
                          fixed_price=D("45"))  # fmt: skip
        db.add_all([vase, holder, service])
        db.commit()

        final = create_draft(db, now, commit=False)
        final.customer_id = customers[0].id
        add_line_from_article(db, final, vase, 2)
        add_line_from_article(db, final, holder, 3)
        add_free_line(db, final, "Express-Zuschlag", "pauschal", 1, D("10"))
        finalize_invoice(db, final.id, date(2026, 12, 18), None, data_dir=data_dir,
                         render=fake_render, now=now)  # fmt: skip

        draft = create_draft(db, now, commit=False)
        draft.customer_id = customers[2].id
        add_line_from_article(db, draft, holder, 2)
        add_line_from_article(db, draft, service, 1)
    engine.dispose()
    print(f"Demo-Daten angelegt in {data_dir} (Anmeldung: siehe DEMO_USER/DEMO_PASSWORD im Skript)")


if __name__ == "__main__":
    main()
