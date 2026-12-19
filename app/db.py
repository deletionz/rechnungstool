from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, MetaData, create_engine, event
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import String, TypeDecorator

ALEMBIC_DIR = Path(__file__).resolve().parent.parent / "alembic"


# Names for constraints/indexes created from round 2 on. Objects from migration 0001 keep their
# names (SQLite reflects them unnamed or with explicit names; autogenerate sees no drift).
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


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

# Transaction control (SQLAlchemy recipe for pysqlite): the driver runs with
# `isolation_level=None` and we emit BEGIN ourselves. Like the driver's own legacy mode, a
# normal transaction emits a deferred BEGIN only before its first writing statement, so pure
# reads never hold a snapshot that could later fail to upgrade to a write lock. A transaction
# can instead take SQLite's write lock up front with BEGIN IMMEDIATE (see `lock_for_write`).
_PENDING_BEGIN = "rt_pending_begin"
BUSY_TIMEOUT_SECONDS = 30
_READ_PREFIXES = ("SELECT", "PRAGMA")


def init_engine(db_path: Path) -> Engine:
    # Busy timeout: a writer waits up to 30 s for the lock (finalizing renders a PDF under it).
    engine = create_engine(
        f"sqlite:///{Path(db_path).as_posix()}", connect_args={"timeout": BUSY_TIMEOUT_SECONDS}
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        dbapi_conn.isolation_level = None  # we emit BEGIN ourselves (see below)
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    @event.listens_for(engine, "begin")
    def _begin(conn) -> None:
        conn.info[_PENDING_BEGIN] = True  # BEGIN is emitted lazily or by lock_for_write()

    @event.listens_for(engine, "before_cursor_execute")
    def _lazy_begin(conn, cursor, statement, parameters, context, executemany) -> None:
        if conn.info.get(_PENDING_BEGIN) and not statement.lstrip().upper().startswith(_READ_PREFIXES):
            conn.info[_PENDING_BEGIN] = False
            cursor.execute("BEGIN")

    @event.listens_for(engine, "commit")
    @event.listens_for(engine, "rollback")
    def _end(conn) -> None:
        conn.info[_PENDING_BEGIN] = False

    SessionLocal.configure(bind=engine)
    return engine


def lock_for_write(session: Session) -> None:
    """Make sure the session's transaction holds SQLite's write lock (BEGIN IMMEDIATE).

    Waits (busy timeout) while another connection writes. Afterwards no other connection can
    commit until this transaction ends, and every read sees the latest committed data. If the
    transaction has already written, it holds the lock anyway.
    """
    conn = session.connection()
    if conn.info.get(_PENDING_BEGIN):
        conn.info[_PENDING_BEGIN] = False
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def holds_write_lock(session: Session) -> bool:
    """True when the session's transaction has written (or ran `lock_for_write`), i.e. holds
    SQLite's write lock: another connection that writes now would wait for it."""
    if not session.in_transaction():
        return False
    return session.connection().info.get(_PENDING_BEGIN) is False


def get_db() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def run_migrations(db_path: Path) -> None:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{Path(db_path).as_posix()}")
    command.upgrade(cfg, "head")
