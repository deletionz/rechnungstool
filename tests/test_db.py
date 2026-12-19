from decimal import Decimal

from sqlalchemy import inspect

from app.db import SessionLocal, init_engine, run_migrations
from app.models import AppSettings, Invoice


def test_migration_creates_schema_and_decimal_roundtrip(tmp_path):
    db_path = tmp_path / "t.sqlite3"
    run_migrations(db_path)
    run_migrations(db_path)  # idempotent
    engine = init_engine(db_path)
    assert "invoices" in inspect(engine).get_table_names()
    with SessionLocal() as s:
        s.add(AppSettings(id=1))
        s.commit()
    with SessionLocal() as s:
        row = s.get(AppSettings, 1)
        assert isinstance(row.kwh_price, Decimal)
        assert row.kwh_price == Decimal("0.41")
        assert row.rounding_mode == "99"
        assert row.setup_complete is False


def test_pragmas(tmp_path):
    engine = init_engine(tmp_path / "p.sqlite3")
    with engine.connect() as c:
        assert c.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert c.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30000


def test_invoice_number_unique(tmp_path):
    import pytest
    from sqlalchemy.exc import IntegrityError

    db_path = tmp_path / "u.sqlite3"
    run_migrations(db_path)
    init_engine(db_path)
    from app.models import allow_finalize

    with SessionLocal() as s, allow_finalize(s):
        s.add(Invoice(kind="invoice", status="open", number="2026-001", year=2026, seq=1,
                      payment_days=14, shipping_name="", shipping_amount=Decimal("0")))
        s.commit()
        s.add(Invoice(kind="invoice", status="open", number="2026-001", year=2026, seq=2,
                      payment_days=14, shipping_name="", shipping_amount=Decimal("0")))
        with pytest.raises(IntegrityError):
            s.commit()


def test_create_app_runs_migrations(client, config):
    assert (config.data_dir / "rechnungstool.sqlite3").exists()


def _backups(tmp_path):
    d = tmp_path / "backups"
    return sorted(d.iterdir()) if d.is_dir() else []


def test_migration_of_old_database_makes_backup_first(tmp_path):
    import sqlite3

    from alembic.config import Config
    from alembic import command

    from app.db import ALEMBIC_DIR

    db_path = tmp_path / "old.sqlite3"
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0001")
    with sqlite3.connect(db_path) as c:
        c.execute("CREATE TABLE marker (x TEXT)")
        c.execute("INSERT INTO marker VALUES ('Alt GmbH')")
    assert _backups(tmp_path) == []

    run_migrations(db_path)

    files = _backups(tmp_path)
    assert len(files) == 1
    name = files[0].name
    assert name.startswith("vor-update-") and name.endswith("-0001.sqlite3")
    from app.backup import BACKUP_PATTERN

    assert not BACKUP_PATTERN.match(name)  # the nightly prune never touches it
    with sqlite3.connect(files[0]) as c:
        assert c.execute("SELECT x FROM marker").fetchone() == ("Alt GmbH",)
        assert c.execute("SELECT version_num FROM alembic_version").fetchone() == ("0001",)

    run_migrations(db_path)  # already at head: no further copy
    assert len(_backups(tmp_path)) == 1


def test_fresh_database_gets_no_backup(tmp_path):
    run_migrations(tmp_path / "new.sqlite3")
    assert _backups(tmp_path) == []
    (tmp_path / "empty.sqlite3").touch()  # an empty file is still a fresh database
    run_migrations(tmp_path / "empty.sqlite3")
    assert _backups(tmp_path) == []
