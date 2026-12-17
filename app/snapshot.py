from app.models import AppSettings, Customer

CUSTOMER_KEYS = ("company", "name", "street", "zip_code", "city", "country", "email", "phone")
COMPANY_KEYS = (
    "company_name", "owner_name", "street", "zip_code", "city", "tax_number", "vat_id",
    "email", "phone", "bank_holder", "iban", "bic", "bank_name",
)  # fmt: skip


def build_customer_snapshot(c: Customer) -> dict:
    return {key: getattr(c, key) for key in CUSTOMER_KEYS}


def build_company_snapshot(s: AppSettings, logo_path: str | None = None) -> dict:
    """Company and bank data as frozen into an invoice; `logo_path` is the copied logo file."""
    snapshot = {key: getattr(s, key) for key in COMPANY_KEYS}
    snapshot["logo_path"] = logo_path
    return snapshot
