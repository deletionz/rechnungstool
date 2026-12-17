from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import String, TypeDecorator

ALEMBIC_DIR = Path(__file__).resolve().parent.parent / "alembic"


class Base(DeclarativeBase):
    pass


class DecimalText(TypeDecorator):
    """Stores a Decimal as its text form; never goes through float."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: object, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if isinstance(value, float):
            raise TypeError("float is not allowed for money/factor fields")
        return str(Decimal(str(value)))

    def process_result_value(self, value: str | None, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value)


SessionLocal = sessionmaker(autoflush=False, expire_on_commit=False)


def init_engine(db_path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{Path(db_path).as_posix()}")

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    SessionLocal.configure(bind=engine)
    return engine


def get_db() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def run_migrations(db_path: Path) -> None:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{Path(db_path).as_posix()}")
    command.upgrade(cfg, "head")
