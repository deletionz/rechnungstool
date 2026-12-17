from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, DecimalText

D = Decimal


def _now() -> datetime:
    return datetime.now()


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


class LocalFilament(Base):
    __tablename__ = "local_filaments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str]
    price_per_kg: Mapped[Decimal] = mapped_column(DecimalText)
    is_default: Mapped[bool] = mapped_column(default=False)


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
    filament_source: Mapped[str | None]  # "bambuddy" | "local" | None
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
