"""Round 2 database groundwork: migration 0002 from a v1 database, no drift, cleanup."""

import importlib.util
import json
import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, select

from app.db import ALEMBIC_DIR, Base, SessionLocal, init_engine, run_migrations
from app.filament_sorts import sort_key
from app.maintenance import remove_empty_drafts
from app.models import (
    AppSettings,
    Article,
    Customer,
    FilamentSort,
    Invoice,
    InvoiceLine,
    allow_finalize,
)

D = Decimal


def _alembic_cfg(db_path) -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _rows(con: sqlite3.Connection, sql: str, *args) -> list[tuple]:
    return con.execute(sql, args).fetchall()


def _seed_v1(con: sqlite3.Connection) -> dict[str, int]:
    """v1 data written with plain SQL against the 0001 schema."""
    cur = con.cursor()
    cur.execute(
        "INSERT INTO app_settings (id, company_name, owner_name, street, zip_code, city, tax_number,"
        " vat_id, email, phone, bank_holder, iban, bic, bank_name, machine_cost,"
        " depreciation_years, hours_per_year, watts, kwh_price, hourly_rate, consumables, wear,"
        " profit, discount, rounding_mode, payment_days, start_seq, bambuddy_url,"
        " bambuddy_api_key, setup_complete) VALUES (1, 'Muster 3D', 'Erika', '.', '12345',"
        " 'Musterstadt', '.', '', 'e@example.com', '', 'Erika', 'DE00', '', 'Bank', '1000', '3',"
        " '2500', '300', '0.41', '15', '0.20', '0.40', '1.00', '0', '99', 14, 1, '', '', 1)"
    )
    cur.execute(
        "INSERT INTO local_filaments (name, price_per_kg, is_default) VALUES ('PLA', '20.00', 1)"
    )
    fil_id = cur.lastrowid
    art_cols = (
        "(kind, name, unit, grams, print_minutes, labor_minutes, pieces_per_plate,"
        " filament_source, filament_ref, filament_name, filament_price_per_kg, rounding_enabled)"
    )
    cur.execute(
        f"INSERT INTO articles {art_cols} VALUES ('print', 'Vase', 'Stück', '100', 120, 15, 4,"
        " 'local', ?, 'PLA', '20.00', 1)",
        (str(fil_id),),
    )
    local_art = cur.lastrowid
    cur.execute(
        f"INSERT INTO articles {art_cols} VALUES ('print', 'Schale', 'Stück', '50', 60, 5, 1,"
        " 'bambuddy', '42', 'Bambu PETG Schwarz', '25.50', 1)"
    )
    bambuddy_art = cur.lastrowid
    cur.execute(
        "INSERT INTO customers (company, name, street, zip_code, city, country)"
        " VALUES (NULL, 'Max Muster', 'Weg 1', '12345', 'Musterstadt', 'Deutschland')"
    )
    customer = cur.lastrowid
    inv_cols = (
        "(kind, status, year, seq, number, invoice_date, delivery_date, payment_days,"
        " customer_id, shipping_name, shipping_amount, total, company_snapshot,"
        " customer_snapshot, pdf_filename, created_at)"
    )
    cur.execute(
        f"INSERT INTO invoices {inv_cols} VALUES ('invoice', 'open', 2026, 1, '2026-001',"
        " '2026-12-17', '2026-12-17', 14, ?, 'Paket', '4.90', '34.80', ?, ?, '2026-001.pdf',"
        " '2026-12-17 10:00:00.000000')",
        (customer, json.dumps({"company_name": "Muster 3D"}), json.dumps({"name": "Max Muster"})),
    )
    final = cur.lastrowid
    cur.execute(
        "INSERT INTO invoice_lines (invoice_id, position, kind, article_id, description, unit,"
        " quantity, rounding_enabled, unit_price, line_total, calc_snapshot) VALUES"
        " (?, 1, 'print', ?, 'Vase', 'Stück', 2, 1, '14.95', '29.90', ?)",
        (final, local_art, json.dumps({"price": "14.95"})),
    )
    draft_cols = "(kind, status, payment_days, customer_id, shipping_name, shipping_amount, created_at)"
    cur.execute(
        f"INSERT INTO invoices {draft_cols} VALUES ('invoice', 'draft', 14, NULL, '', '0',"
        " '2026-12-18 09:00:00')"
    )
    empty_draft = cur.lastrowid
    cur.execute(
        f"INSERT INTO invoices {draft_cols} VALUES ('invoice', 'draft', 14, ?, '', '0',"
        " '2026-12-18 09:05:00')",
        (customer,),
    )
    customer_draft = cur.lastrowid
    con.commit()
    return {
        "fil": fil_id, "local_art": local_art, "bambuddy_art": bambuddy_art, "final": final,
        "empty_draft": empty_draft, "customer_draft": customer_draft,
    }  # fmt: skip


def test_upgrade_from_0001_with_v1_data(tmp_path):
    db_path = tmp_path / "v1.sqlite3"
    command.upgrade(_alembic_cfg(db_path), "0001")
    con = sqlite3.connect(db_path)
    ids = _seed_v1(con)
    final_before = _rows(con, "SELECT * FROM invoices WHERE id = ?", ids["final"])
    lines_before = _rows(con, "SELECT * FROM invoice_lines WHERE invoice_id = ?", ids["final"])
    bambuddy_before = _rows(con, "SELECT * FROM articles WHERE id = ?", ids["bambuddy_art"])
    con.close()

    run_migrations(db_path)

    con = sqlite3.connect(db_path)
    assert _rows(con, "SELECT * FROM invoices WHERE id = ?", ids["final"]) == final_before
    assert _rows(con, "SELECT * FROM invoice_lines WHERE invoice_id = ?", ids["final"]) == lines_before
    assert _rows(con, "SELECT * FROM articles WHERE id = ?", ids["bambuddy_art"]) == bambuddy_before
    assert _rows(con, "SELECT count(*) FROM local_filaments") == [(1,)]  # stays, unused
    con.close()

    engine = init_engine(db_path)
    try:
        with SessionLocal() as db:
            sort = db.scalars(select(FilamentSort)).one()
            assert sort.key == "|pla||" == sort_key("", "PLA", "", "")
            assert (sort.source, sort.brand, sort.material, sort.subtype, sort.color) == (
                "local", "", "PLA", "", ""
            )
            assert sort.price_per_kg == D("20.00")
            assert sort.remaining_g is None and sort.spool_count == 0
            assert sort.price_mismatch is False and sort.stale is False

            art = db.get(Article, ids["local_art"])
            assert (art.filament_source, art.filament_ref) == ("sort", sort.key)
            assert art.filament_price_per_kg == D("20.00")
            assert db.get(Article, ids["bambuddy_art"]).filament_source == "bambuddy"

            settings = db.get(AppSettings, 1)
            assert settings.filament_low_grams == 250
            assert settings.filament_sync_note is None
            assert settings.street == "."  # v1 company data untouched

            final = db.get(Invoice, ids["final"])
            assert final.total == D("34.80") and final.status == "open"

            assert remove_empty_drafts(db) == 1
            assert db.get(Invoice, ids["empty_draft"]) is None
            assert db.get(Invoice, ids["customer_draft"]) is not None
            assert db.get(Invoice, ids["final"]) is not None
    finally:
        engine.dispose()


def test_upgrade_merges_local_filaments_with_the_same_key(tmp_path):
    db_path = tmp_path / "dup.sqlite3"
    command.upgrade(_alembic_cfg(db_path), "0001")
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO local_filaments (name, price_per_kg, is_default) VALUES ('PLA', '20', 0)")
    con.execute("INSERT INTO local_filaments (name, price_per_kg, is_default)"
                " VALUES ('  pla ', '22', 0)")  # fmt: skip
    con.execute(
        "INSERT INTO articles (kind, name, unit, filament_source, filament_ref, filament_name,"
        " filament_price_per_kg, rounding_enabled) VALUES ('print', 'A', 'Stück', 'local', '2',"
        " 'pla', '22', 1), ('print', 'B', 'Stück', 'local', '999', 'weg', '18', 1)"
    )
    con.commit()
    con.close()

    run_migrations(db_path)

    con = sqlite3.connect(db_path)
    assert _rows(con, "SELECT key, material, price_per_kg FROM filament_sorts") == [
        ("|pla||", "PLA", "20")
    ]
    assert _rows(
        con, "SELECT name, filament_source, filament_ref, filament_price_per_kg FROM articles"
        " ORDER BY name"
    ) == [("A", "sort", "|pla||", "22"), ("B", "sort", None, "18")]  # fmt: skip
    con.close()


def test_alembic_has_no_drift(tmp_path):
    db_path = tmp_path / "drift.sqlite3"
    run_migrations(db_path)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"render_as_batch": True})
            assert compare_metadata(ctx, Base.metadata) == []
    finally:
        engine.dispose()


def test_naming_convention_is_set():
    assert Base.metadata.naming_convention == {
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }


def test_remove_empty_drafts_never_touches_finalized(db):
    cust = Customer(name="Max Muster")
    db.add(cust)
    db.commit()
    empty = Invoice(kind="invoice", status="draft")
    with_customer = Invoice(kind="invoice", status="draft", customer_id=cust.id)
    with_lines = Invoice(kind="invoice", status="draft")
    db.add_all([empty, with_customer, with_lines])
    db.commit()
    db.add(InvoiceLine(invoice_id=with_lines.id, position=1, kind="free", description="X"))
    db.commit()
    finals = []
    with allow_finalize(db):
        for seq, status in enumerate(["open", "paid", "cancelled", "closed"], start=1):
            inv = Invoice(kind="invoice", status=status, year=2026, seq=seq,
                          number=f"2026-{seq:03d}", invoice_date=date(2026, 12, 17),
                          total=D("0"), created_at=datetime(2026, 12, 17, 10))  # fmt: skip
            db.add(inv)
            finals.append(inv)
        db.commit()
    keep = [with_customer.id, with_lines.id] + [f.id for f in finals]
    empty_id = empty.id

    assert remove_empty_drafts(db) == 1
    assert remove_empty_drafts(db) == 0

    db.expire_all()
    remaining = set(db.scalars(select(Invoice.id)).all())
    assert remaining == set(keep)
    assert empty_id not in remaining
    for f in finals:
        assert db.get(Invoice, f.id).status in {"open", "paid", "cancelled", "closed"}


def test_lifespan_removes_empty_drafts(config):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(config)):
        with SessionLocal() as db:
            db.add(Invoice(kind="invoice", status="draft"))
            db.commit()
    with TestClient(create_app(config)):
        with SessionLocal() as db:
            assert db.scalars(select(Invoice)).all() == []


def _migration_0002():
    path = ALEMBIC_DIR / "versions" / "0002_filament_sorts.py"
    spec = importlib.util.spec_from_file_location("migration_0002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "parts",
    [
        ("  Bambu  Lab ", "PLA", "Basic", "Weiß"),
        ("", "PLA", "", ""),
        ("Prusament", " PETG\t", "", "Galaxy  Black"),
        ("Straße", "ÄÖÜ", "äöü", "ß"),
        ("", "", "", ""),
    ],
)
def test_migration_keeps_a_frozen_copy_of_sort_key(parts):
    assert _migration_0002()._sort_key(*parts) == sort_key(*parts)


def test_sort_key_normalizes():
    assert sort_key("  Bambu  Lab ", "PLA", "Basic", "Weiß") == "bambu lab|pla|basic|weiss"
    assert sort_key("", "ß", "", "") == "|ss||"
    assert sort_key("BAMBU LAB", "pla", "basic", "WEISS") == sort_key("bambu lab", "PLA", "Basic", "weiss")


def _filament_sorts_ddl(db_path) -> str:
    con = sqlite3.connect(db_path)
    try:
        return con.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'filament_sorts'"
        ).fetchone()[0]
    finally:
        con.close()


def test_check_constraint_name_matches_metadata(tmp_path):
    migrated = tmp_path / "migrated.sqlite3"
    run_migrations(migrated)
    created = tmp_path / "created.sqlite3"
    engine = create_engine(f"sqlite:///{created.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    for path in (migrated, created):
        ddl = _filament_sorts_ddl(path)
        assert "CONSTRAINT ck_filament_sorts_remaining_g_nonneg CHECK" in ddl, ddl
        assert "ck_filament_sorts_ck_" not in ddl


def test_same_key_may_exist_once_per_source(db):
    from sqlalchemy.exc import IntegrityError

    key = sort_key("", "PLA", "", "")
    db.add_all([FilamentSort(key=key, source="local", material="PLA"),
                FilamentSort(key=key, source="bambuddy", material="PLA")])  # fmt: skip
    db.commit()
    db.add(FilamentSort(key=key, source="bambuddy", material="pla"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    assert len(db.scalars(select(FilamentSort)).all()) == 2


def test_unique_constraint_on_source_and_key_in_migrated_ddl(tmp_path):
    db_path = tmp_path / "uq.sqlite3"
    run_migrations(db_path)
    ddl = _filament_sorts_ddl(db_path)
    assert 'CONSTRAINT uq_filament_sorts_source_key UNIQUE (source, "key")' in ddl, ddl
