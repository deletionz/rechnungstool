from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, Integer, String, UniqueConstraint, event, select
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship
from sqlalchemy.orm import attributes as orm_attributes

from app.clock import local_now
from app.db import Base, DecimalText, lock_for_write

D = Decimal


def _now() -> datetime:
    return local_now()  # naive wall time in the configured zone


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    failed_attempts: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None]


class LoginSession(Base):
    __tablename__ = "login_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime]


class AppSettings(Base):
    """Exactly one row (id=1)."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)

    company_name: Mapped[str] = mapped_column(default="")
    owner_name: Mapped[str] = mapped_column(default="")
    street: Mapped[str] = mapped_column(default="")
    zip_code: Mapped[str] = mapped_column(default="")
    city: Mapped[str] = mapped_column(default="")
    tax_number: Mapped[str] = mapped_column(default="")
    vat_id: Mapped[str] = mapped_column(default="")
    email: Mapped[str] = mapped_column(default="")
    phone: Mapped[str] = mapped_column(default="")
    bank_holder: Mapped[str] = mapped_column(default="")
    iban: Mapped[str] = mapped_column(default="")
    bic: Mapped[str] = mapped_column(default="")
    bank_name: Mapped[str] = mapped_column(default="")
    logo_filename: Mapped[str | None]

    machine_cost: Mapped[Decimal] = mapped_column(DecimalText, default=D("1000"))
    depreciation_years: Mapped[Decimal] = mapped_column(DecimalText, default=D("3"))
    hours_per_year: Mapped[Decimal] = mapped_column(DecimalText, default=D("2500"))
    watts: Mapped[Decimal] = mapped_column(DecimalText, default=D("300"))
    kwh_price: Mapped[Decimal] = mapped_column(DecimalText, default=D("0.41"))
    hourly_rate: Mapped[Decimal] = mapped_column(DecimalText, default=D("15"))
    consumables: Mapped[Decimal] = mapped_column(DecimalText, default=D("0.20"))
    wear: Mapped[Decimal] = mapped_column(DecimalText, default=D("0.40"))
    profit: Mapped[Decimal] = mapped_column(DecimalText, default=D("1.00"))
    discount: Mapped[Decimal] = mapped_column(DecimalText, default=D("0"))

    rounding_mode: Mapped[str] = mapped_column(default="99")
    payment_days: Mapped[int] = mapped_column(default=14)
    start_year: Mapped[int | None]
    start_seq: Mapped[int] = mapped_column(default=1)

    bambuddy_url: Mapped[str] = mapped_column(default="")
    bambuddy_api_key: Mapped[str] = mapped_column(default="")
    setup_complete: Mapped[bool] = mapped_column(default=False)

    filament_low_grams: Mapped[int] = mapped_column(default=250)  # "knapp" below this
    filament_sync_note: Mapped[str | None]  # reason of the last failed Bambuddy sync
    filament_synced_at: Mapped[datetime | None]  # last successful spool sync (even with 0 spools)


class LocalFilament(Base):
    __tablename__ = "local_filaments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str]
    price_per_kg: Mapped[Decimal] = mapped_column(DecimalText)
    is_default: Mapped[bool] = mapped_column(default=False)


class FilamentSort(Base):
    """A filament sort (brand/material/subtype/color), from Bambuddy spools or a v1 filament."""

    __tablename__ = "filament_sorts"
    __table_args__ = (
        CheckConstraint("remaining_g >= 0", name="remaining_g_nonneg"),
        # A local sort and a Bambuddy sort may share a key (Bambuddy wins, local "überschrieben").
        UniqueConstraint("source", "key", name="uq_filament_sorts_source_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str]  # app.filament_sorts.sort_key(...)
    source: Mapped[str]  # "bambuddy" | "local"
    brand: Mapped[str] = mapped_column(default="")
    material: Mapped[str] = mapped_column(default="")
    subtype: Mapped[str] = mapped_column(default="")
    color: Mapped[str] = mapped_column(default="")
    rgba: Mapped[str | None]
    price_per_kg: Mapped[Decimal | None] = mapped_column(DecimalText)
    remaining_g: Mapped[int | None] = mapped_column(default=None)  # None = stock unknown
    spool_count: Mapped[int] = mapped_column(default=0)
    price_mismatch: Mapped[bool] = mapped_column(default=False)
    stale: Mapped[bool] = mapped_column(default=False)  # no longer in Bambuddy
    synced_at: Mapped[datetime | None]


class ShippingMethod(Base):
    __tablename__ = "shipping_methods"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str]
    price: Mapped[Decimal] = mapped_column(DecimalText)
    is_default: Mapped[bool] = mapped_column(default=False)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company: Mapped[str | None]
    name: Mapped[str]
    street: Mapped[str] = mapped_column(default="")
    zip_code: Mapped[str] = mapped_column(default="")
    city: Mapped[str] = mapped_column(default="")
    country: Mapped[str] = mapped_column(default="Deutschland")
    email: Mapped[str | None]
    phone: Mapped[str | None]


class Accessory(Base):
    __tablename__ = "accessories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str]
    unit_cost: Mapped[Decimal] = mapped_column(DecimalText, default=D("0"))
    stock: Mapped[int] = mapped_column(default=0)
    min_stock: Mapped[int] = mapped_column(default=0)


class StockMovement(Base):
    __tablename__ = "stock_movements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    accessory_id: Mapped[int] = mapped_column(ForeignKey("accessories.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(default=_now)
    quantity: Mapped[int]
    reason: Mapped[str] = mapped_column(default="")
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id", ondelete="SET NULL"))


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (Index("ix_articles_content_hash", "content_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str]  # "print" | "fixed"
    name: Mapped[str]
    unit: Mapped[str] = mapped_column(default="Stück")  # "Stück" | "Stunde" | "pauschal"
    fixed_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    grams: Mapped[Decimal | None] = mapped_column(DecimalText)
    print_minutes: Mapped[int | None]
    labor_minutes: Mapped[int | None]
    pieces_per_plate: Mapped[int | None]
    filament_source: Mapped[str | None]  # "bambuddy" | "sort" | "local" (v1) | None
    filament_ref: Mapped[str | None]
    filament_name: Mapped[str | None]
    filament_price_per_kg: Mapped[Decimal | None] = mapped_column(DecimalText)  # fallback
    content_hash: Mapped[str | None]
    wear: Mapped[Decimal | None] = mapped_column(DecimalText)
    profit: Mapped[Decimal | None] = mapped_column(DecimalText)
    discount: Mapped[Decimal | None] = mapped_column(DecimalText)
    consumables: Mapped[Decimal | None] = mapped_column(DecimalText)
    manual_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    rounding_enabled: Mapped[bool] = mapped_column(default=True)

    @property
    def needs_filament_reassign(self) -> bool:
        """A print article without a filament sort (v1 catalog/local reference, or a migrated
        one whose filament was gone): it prices with its stored fallback only."""
        if self.kind != "print":
            return False
        return self.filament_source != "sort" or not self.filament_ref


class ArticleFilament(Base):
    """One filament sort of a print article with its own weight (multi-color prints).

    The article's `grams` is the sum of its rows and `filament_*` mirrors the first row.
    Articles without rows (legacy data written before migration 0004) price from those columns.
    """

    __tablename__ = "article_filaments"
    __table_args__ = (Index("ix_article_filaments_article_id", "article_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(default=0)
    grams: Mapped[Decimal] = mapped_column(DecimalText)
    filament_source: Mapped[str | None]
    filament_ref: Mapped[str | None]
    filament_name: Mapped[str | None]
    filament_price_per_kg: Mapped[Decimal | None] = mapped_column(DecimalText)  # fallback


class ArticleAccessory(Base):
    __tablename__ = "article_accessories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    accessory_id: Mapped[int] = mapped_column(ForeignKey("accessories.id", ondelete="CASCADE"))
    qty_per_piece: Mapped[int] = mapped_column(default=1)


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (UniqueConstraint("year", "seq", name="uq_invoices_year_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(default="invoice")  # "invoice" | "cancellation"
    # "draft" | "open" | "paid" | "cancelled" | "closed"
    status: Mapped[str] = mapped_column(default="draft")
    year: Mapped[int | None]
    seq: Mapped[int | None]
    number: Mapped[str | None] = mapped_column(unique=True)
    invoice_date: Mapped[date | None]
    delivery_date: Mapped[date | None]
    payment_days: Mapped[int] = mapped_column(default=14)
    paid_date: Mapped[date | None]
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id", ondelete="SET NULL"))
    shipping_method_id: Mapped[int | None] = mapped_column(
        ForeignKey("shipping_methods.id", ondelete="SET NULL")
    )
    shipping_name: Mapped[str] = mapped_column(default="")
    shipping_amount: Mapped[Decimal] = mapped_column(DecimalText, default=D("0"))
    total: Mapped[Decimal | None] = mapped_column(DecimalText)
    cancels_invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"))
    company_snapshot: Mapped[dict | None] = mapped_column(JSON)
    customer_snapshot: Mapped[dict | None] = mapped_column(JSON)
    pdf_filename: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=_now)

    # Read-only view of the lines (sorted); lines are added/removed through InvoiceLine itself.
    lines: Mapped[list["InvoiceLine"]] = relationship(
        order_by="InvoiceLine.position", viewonly=True
    )


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    position: Mapped[int]
    kind: Mapped[str]  # "print" | "fixed" | "free"
    article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="SET NULL"))
    description: Mapped[str] = mapped_column(default="")
    unit: Mapped[str] = mapped_column(default="Stück")
    quantity: Mapped[int] = mapped_column(default=1)
    wear: Mapped[Decimal | None] = mapped_column(DecimalText)
    profit: Mapped[Decimal | None] = mapped_column(DecimalText)
    discount: Mapped[Decimal | None] = mapped_column(DecimalText)
    consumables: Mapped[Decimal | None] = mapped_column(DecimalText)
    manual_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    rounding_enabled: Mapped[bool] = mapped_column(default=True)
    unit_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    line_total: Mapped[Decimal | None] = mapped_column(DecimalText)
    calc_snapshot: Mapped[dict | None] = mapped_column(JSON)


class NumberCounter(Base):
    __tablename__ = "number_counters"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_seq: Mapped[int] = mapped_column(default=0)


# ---- protection of finalized invoices ---------------------------------------------------

MUTABLE_AFTER_FINALIZE = frozenset({"status", "paid_date"})
# Status changes of finalized invoices: payment (and its correction) is free; cancelling only
# through `cancel_invoice` (sanctioned by `allow_finalize`) and only for kind "invoice".
STATUS_TRANSITIONS = frozenset({("open", "paid"), ("paid", "open")})
SANCTIONED_STATUS_TRANSITIONS = frozenset({("open", "cancelled"), ("paid", "cancelled")})
_PROTECTED_TABLES = frozenset({Invoice.__tablename__, InvoiceLine.__tablename__})


class ImmutableInvoiceError(Exception):
    """Attempt to change or delete a finalized invoice or its lines."""

    def __init__(self, message: str = "Finalisierte Rechnungen können nicht geändert werden") -> None:
        super().__init__(message)


def _changed_keys(obj: object) -> set[str]:
    state = orm_attributes.instance_state(obj)
    return {
        attr.key for attr in state.attrs
        if attr.key in state.mapper.column_attrs and attr.history.has_changes()
    }  # fmt: skip


ALLOW_FINALIZE = "allow_finalize"


@contextmanager
def allow_finalize(session: Session) -> Iterator[None]:
    """Sanction leaving the draft state (or inserting a non-draft invoice) for this block.

    Only the finalize path (number, snapshots, PDF) and later the cancellation use it; any other
    ORM code that tries to make an invoice non-draft is refused by the flush guard.
    """
    previous = session.info.get(ALLOW_FINALIZE, False)
    session.info[ALLOW_FINALIZE] = True
    try:
        yield
    finally:
        session.info[ALLOW_FINALIZE] = previous


def _old_value(obj: object, key: str) -> object:
    history = orm_attributes.instance_state(obj).attrs[key].history
    return history.deleted[0] if history.deleted else getattr(obj, key)


@event.listens_for(Session, "before_flush")
def _protect_finalized_invoices(session: Session, flush_context, instances) -> None:
    """Only `status` and `paid_date` of a non-draft invoice may change; its lines never.

    Status changes follow `STATUS_TRANSITIONS` (and, sanctioned, `SANCTIONED_STATUS_TRANSITIONS`).

    The status is read from the database (under the write lock), not from the session, so a
    session that still holds a stale "draft" cannot change an invoice that was finalized
    meanwhile. Finalizing itself (draft -> open together with all frozen values in one flush)
    passes, because the stored status is still "draft".
    """
    invoices: list[tuple[Invoice, set[str] | None]] = []  # (invoice, changed keys | None=delete)
    line_invoice_ids: set[int] = set()
    for obj in session.dirty:
        if isinstance(obj, Invoice):
            keys = _changed_keys(obj)
            if keys:
                invoices.append((obj, keys))
        elif isinstance(obj, InvoiceLine) and _changed_keys(obj):
            line_invoice_ids.update({obj.invoice_id, _old_value(obj, "invoice_id")})
    for obj in session.deleted:
        if isinstance(obj, Invoice):
            invoices.append((obj, None))
        elif isinstance(obj, InvoiceLine):
            line_invoice_ids.update({obj.invoice_id, _old_value(obj, "invoice_id")})
    sanctioned = bool(session.info.get(ALLOW_FINALIZE))
    for obj in session.new:
        if isinstance(obj, InvoiceLine):
            line_invoice_ids.add(obj.invoice_id)
        elif isinstance(obj, Invoice) and obj.status != "draft" and not sanctioned:
            raise ImmutableInvoiceError("Rechnungen entstehen nur als Entwurf und per Finalisieren")
    ids = {inv.id for inv, _ in invoices if inv.id is not None} | line_invoice_ids
    ids.discard(None)
    if not ids:
        return
    lock_for_write(session)
    stored = dict(
        session.connection().execute(
            select(Invoice.__table__.c.id, Invoice.__table__.c.status).where(
                Invoice.__table__.c.id.in_(ids)
            )
        ).all()
    )

    def is_final(invoice_id: int | None) -> bool:
        return invoice_id is not None and stored.get(invoice_id, "draft") != "draft"

    for inv, keys in invoices:
        if not is_final(inv.id):
            if keys is not None and inv.status != "draft" and not sanctioned:
                raise ImmutableInvoiceError("Entwürfe werden nur über „Finalisieren“ zur Rechnung")
            continue
        if keys is None:
            raise ImmutableInvoiceError("Finalisierte Rechnungen können nicht gelöscht werden")
        if keys - MUTABLE_AFTER_FINALIZE or inv.status == "draft":
            raise ImmutableInvoiceError()
        transition = (stored[inv.id], inv.status)
        if transition[0] != transition[1] and not (
            transition in STATUS_TRANSITIONS
            or (sanctioned and inv.kind == "invoice" and transition in SANCTIONED_STATUS_TRANSITIONS)
        ):
            raise ImmutableInvoiceError(
                f"Statuswechsel {transition[0]} → {transition[1]} ist nicht erlaubt"
            )
    if any(is_final(i) for i in line_invoice_ids):
        raise ImmutableInvoiceError("Positionen finalisierter Rechnungen sind unveränderbar")


@event.listens_for(Session, "do_orm_execute")
def _no_bulk_invoice_changes(state) -> None:
    """Bulk UPDATE/DELETE would bypass the flush guard: not allowed on invoices and lines."""
    if state.is_update or state.is_delete:
        table = getattr(state.statement, "table", None)
        if getattr(table, "name", None) in _PROTECTED_TABLES:
            raise ImmutableInvoiceError(
                "Rechnungen und Positionen nur einzeln über die Anwendung ändern"
            )
