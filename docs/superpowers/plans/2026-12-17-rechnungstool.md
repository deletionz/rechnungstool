# Rechnungstool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ein selbst gehostetes Rechnungstool für einen Kleinunternehmer (§ 19 UStG) mit 3D-Druck-Kalkulation, Zubehörlager, unveränderbaren PDF-Rechnungen und optionaler Bambuddy-Anbindung, als ein Docker-Container für TrueNAS.

**Architecture:** FastAPI-App mit serverseitig gerenderten Jinja2-Seiten; htmx lädt Teilbereiche (Live-Kalkulation) nach. Fachlogik liegt in reinen Modulen (`pricing`, `numbering`, `invoices`, `stock`, `bambuddy`), die Routen sind dünn. SQLite unter `/data`, Schema per Alembic, finalisierte Rechnungen als Snapshot (JSON) plus einmal erzeugtes PDF.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, htmx 2 (lokal ausgeliefert), SQLAlchemy 2, Alembic, argon2-cffi, httpx, WeasyPrint, uvicorn; Tests mit pytest, respx; Docker, GitHub Actions, ghcr.io.

**Spec:** `docs/superpowers/specs/2026-12-17-rechnungstool-design.md`

## Global Constraints

- Ein Container, SQLite, alle Daten unter `/data`; Container läuft als UID/GID `568`.
- Container-Port `8000`, Host-Port in Beispiel-YAML `30447`.
- Image `ghcr.io/deletionz/rechnungstool`, Repo `deletionz/rechnungstool`, MIT-Lizenz, Plattform `linux/amd64`.
- `.gitignore` enthält mindestens `data/`, `.env`, `*.xlsx`.
- Keine persönlichen Daten in Code, Beispielen, Tests, Logs. Testdaten sind erfunden („Muster 3D-Druck“, „Erika Mustermann“). API-Key und IBAN werden in Logs/UI maskiert.
- Geldbeträge und Faktoren immer `Decimal`, nie `float`. In der DB als Text (`DecimalText`).
- UI-Texte auf Deutsch, Code/Bezeichner auf Englisch, Handy zuerst (responsive).
- Eingabefelder akzeptieren deutsches Zahlenformat (`0,41`, `1.234,50`).
- Rechnungsnummer `JJJJ-NNN` (dreistellig, ab 1000 vierstellig), Neustart je Jahr, Jahr = Rechnungsdatum.
- Hinweistext auf jeder Rechnung wörtlich: `Gemäß § 19 UStG wird keine Umsatzsteuer berechnet.`
- Bambuddy: Basis `<url>/api/v1`, Header `X-API-Key`, Timeout 5 s; ohne Bambuddy funktioniert alles.
- Kein Push/Repo-Anlage auf GitHub ohne ausdrückliches OK des Nutzers.

## Review Focus

1. **Doppeltes Finalisieren** (Doppeltipp am Handy, zwei Tabs): genau eine Nummer wird vergeben, der zweite Versuch wird abgewiesen, keine Lücke. → Test in Task 11.
2. **Bambuddy nicht erreichbar, langsam oder falscher Key** während man eine Rechnung bearbeitet: Seite lädt trotzdem, Rückfallpreis gilt, verständlicher Hinweis statt 500. → Tests in Task 13.
3. **Deutsche Zahleneingaben** vom Handy (`0,41`, `1.234,50`, Leerzeichen, leer): korrekt geparst; Unsinn gibt Formularfehler, keinen 500. → Tests in Task 2.
4. **Löschen von Kunde/Artikel/Zubehör**, die in Entwürfen oder finalisierten Rechnungen stecken: Finalisierte bleiben unverändert, Entwürfe verlieren nur den Verweis. → Tests in Task 6 und Task 8.
5. **Jahreswechsel:** Entwurf vom Dezember wird im Januar finalisiert → Datum und Nummer des neuen Jahres; Storno einer Vorjahresrechnung → Nummer des neuen Jahres. → Tests in Task 11 und Task 12.

---

## Dateistruktur

```
pyproject.toml            Abhängigkeiten, pytest-Konfiguration
alembic.ini, alembic/     Migrationen (env.py, versions/0001_initial.py)
app/
  main.py                 create_app(), Lifespan (Migration-Check, Backup-Thread)
  config.py               Config aus Umgebung (DATA_DIR, TZ)
  db.py                   Engine, SessionLocal, Base, DecimalText, get_db
  models.py               alle ORM-Modelle
  numbers.py              parse_decimal(), format_eur(), format_decimal()
  pricing.py              reine Preisformel und Rundung
  auth.py                 Passwort-Hash, Login-Sperre, Sitzungen, require_user
  csrf.py                 CSRF-Token und Prüfung
  settings_service.py     get_settings(), Standardwerte
  stock.py                Lagerbuchungen
  filaments.py            Filamentliste (Bambuddy oder lokal), Preis-Auflösung
  bambuddy.py             BambuddyClient
  invoices.py             Entwurf, Positionen, Finalisieren, Bezahlt, Storno
  numbering.py            allocate_number()
  snapshot.py             build_company_snapshot(), build_customer_snapshot()
  pdf.py                  render_invoice_pdf(), store_pdf()
  backup.py               backup_database(), prune_backups(), export_zip(), Scheduler
  cli.py                  reset-password
  routes/                 setup.py, auth.py, dashboard.py, settings.py, customers.py,
                          accessories.py, articles.py, invoices.py, bambuddy.py, backup.py
  templates/              base.html, pages/*.html, partials/*.html, pdf/invoice.html
  static/                 htmx.min.js, app.css
tests/                    conftest.py und test_*.py je Modul
Dockerfile, docker/entrypoint.sh, deploy/truenas-app.yaml
.github/workflows/build.yml, .gitignore, LICENSE, README.md
```

---

### Task 1: Projektgerüst und Testumgebung

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `LICENSE` (MIT, Copyright `deletionz`), `app/__init__.py`, `app/config.py`, `app/main.py`, `tests/conftest.py`, `tests/test_health.py`

**Interfaces:**
- Produces: `Config(data_dir: Path, tz: str)` mit `Config.from_env()` (`DATA_DIR` Standard `/data`, `TZ` Standard `Europe/Berlin`); `create_app(config: Config) -> FastAPI`; `app_factory() -> FastAPI` (= `create_app(Config.from_env())`, für uvicorn `--factory`); Route `GET /healthz` → `{"status": "ok"}`; pytest-Fixtures `config` (tmp_path als data_dir) und `client` (TestClient).

- [ ] **Step 1: Write the failing test** `tests/test_health.py::test_healthz` – `client.get("/healthz")` liefert 200 und `{"status": "ok"}`.
- [ ] **Step 2: Run** `pytest tests/test_health.py -v` → FAIL (Modul fehlt).
- [ ] **Step 3: Implement** `pyproject.toml` (Abhängigkeiten aus Tech Stack, dev: pytest, respx), `Config`, `create_app` mit `/healthz`, Static-Mount `/static`. `.gitignore`: `data/`, `.env`, `*.xlsx`, `__pycache__/`, `.venv/`, `.pytest_cache/`.
- [ ] **Step 4: Run** `pytest -v` → PASS.
- [ ] **Step 5: Commit** `git commit -m "chore: Projektgerüst"`

### Task 2: Datenbank, Modelle, Zahlen-Parsing

**Files:**
- Create: `app/db.py`, `app/models.py`, `app/numbers.py`, `alembic.ini`, `alembic/env.py`, `alembic/versions/0001_initial.py`
- Test: `tests/test_numbers.py`, `tests/test_db.py`

**Interfaces:**
- Produces:
  - `DecimalText` (SQLAlchemy TypeDecorator, speichert `str(Decimal)`, liest `Decimal`).
  - `init_engine(db_path: Path) -> Engine` (SQLite, `PRAGMA foreign_keys=ON`, `journal_mode=WAL`), `SessionLocal`, `get_db()`-Dependency, `run_migrations(db_path)` (Alembic `upgrade head`).
  - `parse_decimal(raw: str | None, *, allow_empty=False) -> Decimal | None` – wirft `ValueError("Ungültige Zahl")`.
  - `format_eur(value: Decimal) -> str` → `"1.234,50 €"`; `format_decimal(value, places=2) -> str` → `"0,41"`.
  - Modelle (Tabellen, Felder; `id` überall Integer-PK):
    - `User`: `username`, `password_hash`, `failed_attempts:int`, `locked_until:datetime|None`
    - `LoginSession`: `token_hash` (unique), `user_id`, `expires_at`
    - `AppSettings` (genau eine Zeile, id=1): Firmendaten `company_name, owner_name, street, zip_code, city, tax_number, vat_id, email, phone, bank_holder, iban, bic, bank_name, logo_filename`; Kalkulation `machine_cost=1000, depreciation_years=3, hours_per_year=2500, watts=300, kwh_price=0.41, hourly_rate=15, consumables=0.20, wear=0.40, profit=1.00, discount=0`; `rounding_mode="99"`; `payment_days=14`; `start_year:int|None, start_seq:int=1`; `bambuddy_url, bambuddy_api_key`; `setup_complete:bool`
    - `LocalFilament`: `name, price_per_kg, is_default`
    - `ShippingMethod`: `name, price, is_default`
    - `Customer`: `company|None, name, street, zip_code, city, country="Deutschland", email|None, phone|None`
    - `Accessory`: `name, unit_cost, stock:int, min_stock:int`
    - `StockMovement`: `accessory_id, created_at, quantity:int (±), reason, invoice_id|None`
    - `Article`: `kind ("print"|"fixed"), name, unit ("Stück"|"Stunde"|"pauschal"), fixed_price|None, grams|None, print_minutes|None, labor_minutes|None, pieces_per_plate|None, filament_source ("bambuddy"|"local"|None), filament_ref|None, filament_name|None, filament_price_per_kg|None (Rückfallwert), content_hash|None (index), wear|None, profit|None, discount|None, consumables|None, manual_price|None, rounding_enabled:bool=True`
    - `ArticleAccessory`: `article_id, accessory_id, qty_per_piece:int`
    - `Invoice`: `kind ("invoice"|"cancellation"), status ("draft"|"open"|"paid"|"cancelled"|"closed"), year|None, seq|None, number|None (unique), invoice_date|None, delivery_date|None, payment_days, paid_date|None, customer_id|None (FK ondelete SET NULL), shipping_method_id|None (SET NULL), shipping_name, shipping_amount, total|None, cancels_invoice_id|None, company_snapshot JSON|None, customer_snapshot JSON|None, pdf_filename|None, created_at`; UniqueConstraint(`year`,`seq`)
    - `InvoiceLine`: `invoice_id, position:int, kind ("print"|"fixed"|"free"), article_id|None (SET NULL), description, unit, quantity:int, wear|None, profit|None, discount|None, consumables|None, manual_price|None, rounding_enabled:bool, unit_price|None, line_total|None, calc_snapshot JSON|None`
    - `NumberCounter`: `year` (PK), `last_seq:int`
  - Druckzeit wird in Minuten gespeichert (`print_minutes`), Stunden = Minuten/60 – vermeidet Rundung in der DB.

- [ ] **Step 1: Write failing tests** `tests/test_numbers.py`:

```python
@pytest.mark.parametrize("raw,expected", [
    ("0,41", Decimal("0.41")), ("1.234,50", Decimal("1234.50")), (" 15 ", Decimal("15")),
    ("0.41", Decimal("0.41")), ("1234.5", Decimal("1234.5")), ("-3", Decimal("-3")),
])
def test_parse_decimal(raw, expected): assert parse_decimal(raw) == expected

@pytest.mark.parametrize("raw", ["abc", "1,2,3", "1e5", "NaN", "Infinity"])
def test_parse_decimal_rejects(raw):
    with pytest.raises(ValueError): parse_decimal(raw)

def test_parse_decimal_empty():
    assert parse_decimal("", allow_empty=True) is None
    with pytest.raises(ValueError): parse_decimal("")

def test_format_eur(): assert format_eur(Decimal("1234.5")) == "1.234,50 €"
```

  `tests/test_db.py::test_migration_creates_schema_and_decimal_roundtrip` – `run_migrations` auf tmp-DB, `AppSettings(id=1)` speichern, wieder lesen: `kwh_price == Decimal("0.41")` und Typ `Decimal`.
- [ ] **Step 2: Run** `pytest tests/test_numbers.py tests/test_db.py -v` → FAIL.
- [ ] **Step 3: Implement** Regel für `parse_decimal`: Enthält der Text ein Komma, ist es das Dezimalzeichen und Punkte sind Tausendertrenner; sonst ist ein Punkt das Dezimalzeichen. Nur `^-?\d+([.,]\d+)?$` nach Entfernen der Tausendertrenner. Initiale Migration per `alembic revision --autogenerate`, danach von Hand geprüft.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Datenmodell, Migration, Zahlenformat"`

### Task 3: Preisformel

**Files:**
- Create: `app/pricing.py`
- Test: `tests/test_pricing.py`

**Interfaces:**
- Produces:

```python
class RoundingMode(StrEnum): CENT = "cent"; TEN_CENT = "10ct"; NINETY_NINE = "99"

@dataclass(frozen=True)
class CalcParams:
    filament_price_per_kg: Decimal; machine_cost: Decimal; depreciation_years: Decimal
    hours_per_year: Decimal; watts: Decimal; kwh_price: Decimal; hourly_rate: Decimal
    consumables: Decimal; wear: Decimal; profit: Decimal; discount: Decimal  # Faktoren: 0.40 = 40 %

@dataclass(frozen=True)
class PrintJob:
    grams: Decimal; print_minutes: Decimal; labor_minutes: Decimal
    pieces_per_plate: int; accessory_cost_per_piece: Decimal

@dataclass(frozen=True)
class PriceResult:
    material: Decimal; machine: Decimal; energy: Decimal; labor: Decimal
    consumables: Decimal; accessories: Decimal; cost_per_plate: Decimal
    price_per_plate: Decimal; cost_per_piece: Decimal
    unit_price_raw: Decimal; unit_price: Decimal; manual: bool

def round_price(value: Decimal, mode: RoundingMode) -> Decimal
def calculate(job: PrintJob, params: CalcParams, mode: RoundingMode, *,
              rounding_enabled: bool = True, manual_price: Decimal | None = None) -> PriceResult
def profit_eur(result: PriceResult, quantity: int) -> Decimal   # auf Cent gerundet (ROUND_HALF_UP)
def params_to_dict(p: CalcParams) -> dict[str, str]; def result_to_dict(r: PriceResult) -> dict[str, str]
```

Formel exakt nach Spec 5.7 (Zwischenwerte ungerundet; Druck- und Arbeitsstunden = Minuten/60; `accessories = accessory_cost_per_piece * pieces_per_plate`, addiert **nach** dem Verschleiß). Ohne Rundung (`rounding_enabled=False`) wird auf den Cent aufgerundet, damit der Betrag darstellbar bleibt. `manual_price` ersetzt `unit_price` ungerundet, `manual=True`.

- [ ] **Step 1: Write failing tests** (Referenzbeispiel: 100 g, 20 €/kg, 120 min Druck, 15 min Arbeit, 4 Stück/Platte, Zubehör 4 × 0,08 € pro Stück, Standardparameter):

```python
def test_reference_example():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE)
    assert r.material == Decimal("2.00")
    assert r.energy == Decimal("0.246")
    assert r.labor == Decimal("3.75")
    assert r.accessories == Decimal("1.28")
    assert r.unit_price_raw.quantize(Decimal("0.0001")) == Decimal("5.1639")
    assert r.unit_price == Decimal("5.99")
    assert profit_eur(r, 3) == Decimal("10.22")

@pytest.mark.parametrize("mode,expected", [
    (RoundingMode.CENT, "5.17"), (RoundingMode.TEN_CENT, "5.20"), (RoundingMode.NINETY_NINE, "5.99")])
def test_rounding_modes(mode, expected): assert calculate(JOB, PARAMS, mode).unit_price == Decimal(expected)

@pytest.mark.parametrize("value,expected", [
    ("3.48", "3.99"), ("4.02", "4.99"), ("3.99", "3.99"), ("3.991", "4.99"), ("0.35", "0.99"), ("0", "0")])
def test_round_99(value, expected): assert round_price(Decimal(value), RoundingMode.NINETY_NINE) == Decimal(expected)

def test_round_always_up(): assert round_price(Decimal("5.001"), RoundingMode.CENT) == Decimal("5.01")
def test_manual_price_not_rounded():
    r = calculate(JOB, PARAMS, RoundingMode.NINETY_NINE, manual_price=Decimal("4.20"))
    assert r.unit_price == Decimal("4.20") and r.manual
def test_rounding_disabled_uses_cent(): ... unit_price == Decimal("5.17")
def test_discount_applies_before_division(): discount=0.10 → unit_price_raw == 5.1638667 * 0.9 (auf 4 Stellen)
def test_pieces_per_plate_must_be_positive(): pieces_per_plate=0 → ValueError
```

- [ ] **Step 2: Run** `pytest tests/test_pricing.py -v` → FAIL.
- [ ] **Step 3: Implement** `app/pricing.py`. Rundung `"99"`: `0` bleibt `0`; sonst `n = floor(value)`; Ergebnis `n + 0.99`, falls `value <= n + 0.99`, sonst `n + 1.99`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Preisformel und Rundung"`

### Task 4: Login, Sitzungen, CSRF, Ersteinrichtung, Passwort-Reset

**Files:**
- Create: `app/auth.py`, `app/csrf.py`, `app/settings_service.py`, `app/cli.py`, `app/routes/setup.py`, `app/routes/auth.py`, `app/templates/base.html`, `app/templates/pages/setup.html`, `app/templates/pages/login.html`, `app/static/app.css`, `app/static/htmx.min.js` (htmx 2.x, Datei ins Repo)
- Modify: `app/main.py`
- Test: `tests/test_auth.py`, `tests/test_setup.py`

**Interfaces:**
- Consumes: Modelle `User`, `LoginSession`, `AppSettings` (Task 2), `parse_decimal`.
- Produces:
  - `hash_password(pw: str) -> str`, `verify_password(hash: str, pw: str) -> bool` (argon2).
  - `login(db, username, password, now) -> str | None` (gibt Klartext-Sitzungstoken zurück; nach 5 Fehlversuchen 5 Minuten Sperre, `LoginLocked` Exception).
  - `require_user` FastAPI-Dependency → `User`, sonst Redirect `/login`.
  - Middleware: solange `AppSettings.setup_complete` falsch ist, leitet jede Route außer `/setup`, `/static`, `/healthz` auf `/setup` um.
  - Cookie `rt_session`: httponly, SameSite=Lax, `max_age=30 Tage`, `secure=True` wenn `request.url.scheme == "https"` (uvicorn mit `--proxy-headers --forwarded-allow-ips "*"`).
  - CSRF: Token pro Sitzung (bei Setup/Login: Double-Submit-Cookie `rt_csrf`), Formulare senden `csrf_token`, htmx sendet Header `X-CSRF-Token` (in `base.html` per `hx-headers`). Fehlt/falsch → 403.
  - `get_settings(db) -> AppSettings` (legt Zeile 1 mit Standardwerten an).
  - CLI: `python -m app.cli reset-password <username>` fragt neues Passwort ab (getpass) und löscht alle Sitzungen; `python -m app.cli migrate` ruft `run_migrations` auf (für den Container-Start). Testbare Kernfunktion `reset_password(db, username, new_password)`.
  - Setup-Formular: Benutzername, Passwort (2×, mind. 10 Zeichen), Firmendaten (Spec 5.2; Steuernummer **oder** USt-IdNr. Pflicht), Startnummer (Standard 1) für das laufende Jahr, Stundensatz und Verbrauchsmaterial vorbelegt (15 / 0,20) zur Prüfung.

- [ ] **Step 1: Write failing tests:** `test_fresh_install_redirects_to_setup`, `test_setup_creates_user_and_locks_setup` (zweiter Aufruf `/setup` → Redirect `/`), `test_setup_requires_tax_number_or_vat_id`, `test_login_wrong_password_five_times_locks` (6. Versuch mit richtigem Passwort → abgewiesen, nach 5 Minuten (now injiziert) erlaubt), `test_session_cookie_secure_only_on_https` (Header `X-Forwarded-Proto: https` → `Secure` im Set-Cookie), `test_post_without_csrf_is_403`, `test_logout_invalidates_session`, `test_reset_password_cli` (Aufruf der Funktion `reset_password(db, "user", "neues-passwort-123")`, alte Sitzung ungültig).
- [ ] **Step 2: Run** `pytest tests/test_auth.py tests/test_setup.py -v` → FAIL.
- [ ] **Step 3: Implement** obige Schnittstellen. Token in DB nur als SHA-256-Hash. Basis-Layout mit Navigation (Rechnungen, Kunden, Artikel, Zubehör, Einstellungen, Abmelden), mobile Navigation als einklappbares Menü.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Login, Ersteinrichtung, CSRF"`

### Task 5: Einstellungen (Stammdaten, Kalkulation, Filamente, Versand, Logo)

**Files:**
- Create: `app/routes/settings.py`, `app/templates/pages/settings.html`, `app/templates/partials/settings_*.html`
- Test: `tests/test_settings.py`

**Interfaces:**
- Consumes: `get_settings`, `parse_decimal`, Modelle `LocalFilament`, `ShippingMethod`.
- Produces: `calc_params_from_settings(s: AppSettings, filament_price_per_kg: Decimal) -> CalcParams` (in `settings_service.py`); `default_shipping(db) -> ShippingMethod | None`; Logo unter `/data/uploads/logo.<ext>`, ausgeliefert unter `/settings/logo`.
- Prozentfelder werden in der UI als Prozent eingegeben (`40`) und als Faktor gespeichert (`0.40`).
- Logo: nur PNG, JPEG, SVG (per Dateiendung **und** Magic Bytes/`<svg`), max. 2 MB, sonst Formularfehler. Ein neues Logo ändert keine bestehenden PDFs (die liegen fertig vor).
- Bambuddy-Abschnitt (URL, API-Key) kommt in Task 13 dazu.

- [ ] **Step 1: Write failing tests:** `test_update_calc_settings_with_german_numbers` (`kwh_price="0,41"`, `wear="40"` → gespeichert `0.41` / `0.40`), `test_invalid_number_shows_form_error` (Status 200/422 mit Fehlertext, kein 500), `test_only_one_default_shipping_method`, `test_only_one_default_local_filament`, `test_logo_rejects_wrong_type_and_size`, `test_iban_masked_in_settings_page` (Seite zeigt `DE02 **** **** **** **20 51`-artig maskiert außer im Bearbeitungsfeld).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** Seite mit Abschnitten: Firma, Bank, Kalkulation (alle Parameter inkl. Rundungsregel, Zahlungsziel), Filamente (lokal), Versandarten. Jeder Abschnitt ein eigenes Formular.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Einstellungen"`

### Task 6: Kunden

**Files:**
- Create: `app/routes/customers.py`, `app/templates/pages/customers*.html`, `app/snapshot.py`
- Test: `tests/test_customers.py`

**Interfaces:**
- Produces: `build_customer_snapshot(c: Customer) -> dict` mit Schlüsseln `company, name, street, zip_code, city, country, email, phone`; `build_company_snapshot(s: AppSettings) -> dict` mit allen Firmen- und Bankfeldern aus Spec 5.2 plus `logo_path` (Pfad der zum Finalisierungszeitpunkt kopierten Logo-Datei, siehe Task 11).
- Liste mit Suche, Anlegen, Bearbeiten, Löschen (mit Rückfrage).

- [ ] **Step 1: Write failing tests:** `test_crud_customer`, `test_delete_customer_used_in_draft_clears_reference` (Entwurf hat danach `customer_id is None`, Entwurf existiert weiter), `test_customer_snapshot_keys`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Kundenverwaltung"`

(Der Test „finalisierte Rechnung bleibt nach Kundenlöschung unverändert“ gehört zu Task 11.)

Hinweis für Tasks 6–8: Die Service-Funktionen für Rechnungen entstehen erst in Task 9. Tests, die einen Entwurf oder eine Rechnung brauchen, legen `Invoice`/`InvoiceLine` direkt über die Modelle an (Fixture `make_draft` in `tests/conftest.py`).

### Task 7: Zubehör und Lagerbestand

**Files:**
- Create: `app/stock.py`, `app/routes/accessories.py`, `app/templates/pages/accessories*.html`
- Test: `tests/test_stock.py`

**Interfaces:**
- Produces:
  - `book(db, accessory_id: int, quantity: int, reason: str, invoice_id: int | None = None, now: datetime) -> StockMovement` (ändert `Accessory.stock`, Bestand darf negativ werden).
  - `book_invoice(db, invoice: Invoice, sign: int, now)` – bucht für alle Druckpositionen mit Artikel: `qty_per_piece * line.quantity * sign`, Grund `"Rechnung {number}"` bzw. `"Storno {number}"`. Benutzt die Stückliste aus `line.calc_snapshot["accessories"]` (Liste `{accessory_id, name, qty_per_piece, unit_cost}`), nicht den aktuellen Artikel.
  - `low_stock(db) -> list[Accessory]` (`stock < min_stock`).
- UI: Liste mit Bestand/Mindestbestand (unter Minimum markiert), Detailseite mit Buchungsliste, Formular „Wareneingang/Korrektur“ (Menge ±, Grund).
- Zubehör, das in einer Stückliste steckt, kann nicht gelöscht werden (Hinweis), nur wenn unbenutzt.

- [ ] **Step 1: Write failing tests:** `test_manual_booking_changes_stock`, `test_stock_may_go_negative`, `test_book_invoice_uses_snapshot_quantities` (Snapshot 4/Stück × 3 Stück → −12), `test_low_stock_list`, `test_cannot_delete_accessory_in_use`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Zubehör und Lager"`

### Task 8: Artikel mit Live-Kalkulation

**Files:**
- Create: `app/filaments.py` (lokaler Teil), `app/routes/articles.py`, `app/templates/pages/articles*.html`, `app/templates/partials/calc_result.html`
- Test: `tests/test_articles.py`, `tests/test_filaments.py`

**Interfaces:**
- Consumes: `calculate`, `profit_eur`, `calc_params_from_settings`, Modelle aus Task 2.
- Produces:
  - `FilamentOption(source: str, ref: str, name: str, price_per_kg: Decimal)`.
  - `list_filaments(db, client: BambuddyClient | None) -> tuple[list[FilamentOption], str | None]` – zweiter Wert ist ein Hinweistext, wenn Bambuddy nicht erreichbar war. In dieser Task nur der lokale Weg (`client=None`); Task 13 ergänzt Bambuddy.
  - `resolve_filament_price(db, article: Article, client) -> Decimal` – aktueller Preis (Bambuddy-Katalog per `filament_ref`), aktualisiert `article.filament_price_per_kg`; bei Fehler/ohne Client Rückfallwert; lokale Quelle → Preis aus `LocalFilament`.
  - `article_price(db, article, client, quantity=1) -> PriceResult` – setzt Parameter zusammen (Einstellungen, Artikel-Überschreibungen, Filamentpreis, Zubehörkosten pro Stück).
  - `POST /articles/calc` (htmx) – nimmt die Formularfelder, gibt `partials/calc_result.html` zurück: Selbstkosten/Platte, Selbstkosten/Stück, Stückpreis ungerundet und gerundet, Gewinn in € pro Stück. Ungültige Eingaben → Partial mit Fehlertext.
- Artikel-Formular: Art umschalten (Druckprodukt/Festpreis); Druckprodukt: Felder aus Spec 5.4, Filament-Dropdown, Stückliste (Zubehör + Menge pro Stück, Zeilen hinzufügen/entfernen per htmx), Überschreibungen leer = Standard.
- Löschen eines Artikels: Positionen behalten Beschreibung und Werte, `article_id` wird `NULL`.

- [ ] **Step 1: Write failing tests:** `test_create_print_article_and_live_calc` (Referenzbeispiel aus Task 3 über `/articles/calc` → enthält `5,99 €`), `test_article_overrides_beat_settings` (Artikel `profit=50` → anderer Preis als Standard), `test_fixed_price_article_has_no_calc`, `test_live_calc_invalid_input_returns_error_partial`, `test_delete_article_keeps_draft_line` (Entwurfsposition behält `description`, `article_id is None`), `test_resolve_price_local_source`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Artikel mit Live-Kalkulation"`

### Task 9: Rechnungsentwurf und Positionen

**Files:**
- Create: `app/invoices.py` (Entwurfsteil), `app/routes/invoices.py`, `app/templates/pages/invoice_edit.html`, `app/templates/partials/invoice_line.html`, `app/templates/partials/invoice_totals.html`
- Test: `tests/test_invoice_draft.py`

**Interfaces:**
- Consumes: `article_price`, `calculate`, `default_shipping`, `get_settings`.
- Produces:
  - `create_draft(db, now) -> Invoice` (Status `draft`, `payment_days` aus Einstellungen, Versand = Standard-Versandart).
  - `add_line_from_article(db, invoice, article, quantity) -> InvoiceLine`; `add_free_line(db, invoice, description, unit, quantity, unit_price) -> InvoiceLine`; `update_line(db, line, **fields)`; `delete_line(db, line)`.
  - `compute_line(db, line, client) -> PriceResult | None` – Druckposition: Parameter = Einstellungen ← Artikel-Überschreibungen ← Positions-Überschreibungen, Filamentpreis per `resolve_filament_price`, Rundung laut `line.rounding_enabled`; Festpreis/frei: `None`, Preis = Artikel- bzw. eingegebener Preis.
  - `draft_totals(db, invoice, client) -> DraftTotals(lines: list[(InvoiceLine, unit_price, line_total, profit)], shipping: Decimal, total: Decimal, profit: Decimal)`.
  - Entwürfe speichern **keine** Preise (`unit_price`, `line_total` bleiben `NULL`), sie werden bei jeder Anzeige live berechnet (Spec 5.6).
- UI (Handy zuerst): Kunde wählen, Lieferdatum (leer = Rechnungsdatum), Zahlungsziel in Tagen, Positionen hinzufügen (Artikel-Suche, frei, „Aus Bambuddy“ ab Task 13), pro Druckposition aufklappbar: Überschreibungen (Verschleiß, Gewinn, Rabatt, Verbrauchsmaterial in %/€), Handpreis, Rundung an/aus; Versandart-Dropdown + Betrag überschreibbar; Summen und Gewinn live (htmx `hx-trigger="input changed delay:300ms"`). Entwurf löschen möglich.
- Liste `/invoices` zeigt Entwürfe vorerst ohne Nummer („Entwurf“); volle Liste kommt in Task 12.

- [ ] **Step 1: Write failing tests:** `test_draft_line_uses_live_settings` (Einstellung `profit` ändern → Entwurfspreis ändert sich), `test_line_override_beats_article`, `test_manual_price_on_line`, `test_rounding_off_on_line`, `test_shipping_default_and_override`, `test_totals_with_shipping` (2 Positionen + Versand 4,19 → Summe korrekt), `test_delete_draft`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Rechnungsentwurf"`

### Task 10: PDF-Erzeugung

**Files:**
- Create: `app/pdf.py`, `app/templates/pdf/invoice.html`
- Test: `tests/test_pdf.py`

**Interfaces:**
- Produces:
  - `InvoiceDocument` (dataclass) – alles, was das PDF braucht, nur aus Snapshots: `kind, number, invoice_date, delivery_date, due_date, company: dict, customer: dict, lines: list[DocLine(quantity, unit, description, unit_price, line_total)], shipping_name, shipping_amount, total, cancels_number|None, cancels_date|None`.
  - `render_invoice_pdf(doc: InvoiceDocument, logo_path: Path | None) -> bytes` (WeasyPrint, A4).
  - `store_pdf(data_dir: Path, number: str, data: bytes) -> str` – schreibt `/data/invoices/{number}.pdf` mit Modus `"xb"` (überschreibt nie), gibt Dateinamen zurück.
- Inhalt exakt nach Spec 5.10. Lieferdatum gleich Rechnungsdatum → Zeile `Lieferdatum entspricht Rechnungsdatum`. Versand 0 → keine Zeile. Storno-Titel „Stornorechnung“ und Zeile `Stornorechnung zu Rechnung {nr} vom {datum}`. Fußzeile: Firma, Steuernummer/USt-IdNr., Bankverbindung. Datumsformat `TT.MM.JJJJ`, Beträge `format_eur`.

- [ ] **Step 1: Write failing tests** (Text per `pypdf`/WeasyPrint-Textextraktion – `pypdf` als dev-Abhängigkeit): `test_pdf_contains_required_fields` (Nummer, Datum, beide Adressen, Positionen, Summe, wörtlicher § 19-Hinweis, `zahlbar bis`, IBAN), `test_pdf_delivery_equals_invoice_date_text`, `test_pdf_no_shipping_line_when_zero`, `test_pdf_cancellation_reference`, `test_store_pdf_never_overwrites` (zweiter Aufruf → `FileExistsError`).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: PDF-Vorlage"`

### Task 11: Nummernvergabe und Finalisieren

**Files:**
- Create: `app/numbering.py`
- Modify: `app/invoices.py`, `app/routes/invoices.py`, `app/models.py` (Schutz-Event)
- Test: `tests/test_numbering.py`, `tests/test_finalize.py`

**Interfaces:**
- Consumes: `draft_totals`, `build_company_snapshot`, `build_customer_snapshot`, `render_invoice_pdf`, `store_pdf`, `book_invoice`, `get_settings`.
- Produces:
  - `allocate_number(db, year: int) -> tuple[int, str]` – innerhalb der laufenden Transaktion; erstes Jahr mit `AppSettings.start_year == year` beginnt bei `start_seq`, sonst bei 1; `NumberCounter.last_seq += 1`.
  - `finalize_invoice(db, invoice_id: int, today: date, client) -> Invoice` – in **einer** Transaktion mit `BEGIN IMMEDIATE` (SQLite-Schreibsperre): Status prüfen (`draft`, sonst `InvoiceError("Rechnung ist bereits finalisiert")`), Kunde und ≥1 Position Pflicht; `invoice_date = today`, `delivery_date` leer → `today`; Nummer; Preise je Position berechnen und mit `calc_snapshot` (`params_to_dict`, `result_to_dict`, Zubehör-Stückliste) speichern; Versand, Summe, Snapshots; Logo nach `/data/invoices/assets/{number}-logo.<ext>` kopieren; PDF erzeugen und speichern; Zubehör abbuchen; Status `open`. Schlägt irgendetwas fehl, Rollback und bereits geschriebene PDF-Datei löschen.
  - SQLAlchemy-`before_flush`-Schutz: Änderungen an Rechnungen mit Status ≠ `draft` sind nur für `status` und `paid_date` erlaubt; Positionen finalisierter Rechnungen sind unveränderbar; Löschen finalisierter Rechnungen wirft `ImmutableInvoiceError`.
  - Route `POST /invoices/{id}/finalize` (mit Bestätigungsdialog), danach `GET /invoices/{id}/pdf` liefert die gespeicherte Datei.

- [ ] **Step 1: Write failing tests:**

```python
def test_first_number_of_year(db): assert allocate_number(db, 2027) == (1, "2027-001")
def test_start_seq_from_setup(db):  # start_year=2026, start_seq=6
    assert allocate_number(db, 2026)[1] == "2026-006"; assert allocate_number(db, 2027)[1] == "2027-001"
def test_number_beyond_999(db): ... == "2027-1000"
def test_concurrent_finalize_only_one_number(file_db):
    # zwei Threads, eigene Sessions, gleicher Entwurf → genau einer erfolgreich, einer InvoiceError,
    # NumberCounter.last_seq == 1
def test_december_draft_finalized_in_january(): # Entwurf 2026-12-20 angelegt, today=2027-01-03 → "2027-001", invoice_date 2027-01-03
def test_finalize_freezes_prices(): # nach Finalisieren Einstellung profit ändern → line.unit_price unverändert, PDF-Datei-Bytes unverändert
def test_finalized_invoice_immutable(): # line.quantity ändern und flush → ImmutableInvoiceError; db.delete(invoice) → ImmutableInvoiceError
def test_customer_change_does_not_affect_finalized(): # Kunde umbenennen/löschen → customer_snapshot unverändert
def test_finalize_books_stock(): # Zubehör 4/Stück × 3 → Bestand −12
def test_finalize_requires_customer_and_lines()
def test_finalize_rolls_back_on_pdf_error(monkeypatch): # render wirft → Status draft, kein Counter-Inkrement, keine Datei
def test_finalize_uses_fallback_price_when_bambuddy_down() # Client wirft → Rückfallpreis, Finalisieren klappt
```

- [ ] **Step 2: Run** `pytest tests/test_numbering.py tests/test_finalize.py -v` → FAIL.
- [ ] **Step 3: Implement.** Für `BEGIN IMMEDIATE` den SQLite-Treiber auf `isolation_level=None` stellen und Transaktionen über SQLAlchemy-Events `begin` → `exec_driver_sql("BEGIN IMMEDIATE")` starten (bekanntes SQLAlchemy-Rezept für pysqlite).
- [ ] **Step 4: Run** → PASS (ganze Suite).
- [ ] **Step 5: Commit** `git commit -m "feat: Finalisieren mit Nummernvergabe"`

### Task 12: Bezahlt, Storno, Rechnungsliste

**Files:**
- Modify: `app/invoices.py`, `app/routes/invoices.py`
- Create: `app/templates/pages/invoices.html`, `app/templates/pages/invoice_view.html`
- Test: `tests/test_storno.py`, `tests/test_invoice_list.py`

**Interfaces:**
- Consumes: `allocate_number`, `render_invoice_pdf`, `store_pdf`, `book_invoice`.
- Produces:
  - `mark_paid(db, invoice_id, paid_date: date)` – nur `open` → `paid`; `mark_unpaid` zurück auf `open` (Tippfehler korrigieren).
  - `cancel_invoice(db, invoice_id, today: date) -> Invoice` – nur `open`/`paid` einer `kind="invoice"`; neue Rechnung `kind="cancellation"`, `status="closed"`, Nummer aus `allocate_number(db, today.year)`, Positionen/Versand/Summe negiert aus den Snapshots des Originals, gleiche Kunden-/Firmensnapshots wie das Original, `cancels_invoice_id`; PDF; Zubehör zurückbuchen (`sign=+1`); Original `status="cancelled"`. Gleiche Transaktions- und Rollback-Regeln wie Task 11.
  - `copy_as_draft(db, invoice_id, now) -> Invoice` – neuer Entwurf mit gleichen Positionen (Artikelbezug, Überschreibungen, Handpreise) und Kunde (falls noch vorhanden).
  - `is_overdue(invoice, today) -> bool` – `open` und `today > invoice_date + payment_days`.
  - Liste `/invoices`: Nummer (bzw. „Entwurf“), Datum, Kunde, Betrag, Status (Badge; überfällig farbig), Filter Status und Jahr, neueste zuerst.
  - Detailseite: PDF ansehen/herunterladen, Bezahlt (Datum vorbelegt heute), Stornieren (Bestätigung), Als Entwurf kopieren.

- [ ] **Step 1: Write failing tests:** `test_mark_paid_sets_date`, `test_cannot_pay_draft`, `test_cancel_creates_negative_cancellation_with_next_number` (Original 2027-003 → Storno 2027-004, Summe = −Original, Original `cancelled`), `test_cancel_restocks_accessories`, `test_cancel_prior_year_invoice_gets_new_year_number` (Original 2026-001, today 2027-01-10 → `2027-001`), `test_cannot_cancel_twice`, `test_cannot_cancel_cancellation`, `test_overdue_flag`, `test_list_filters_by_status_and_year`, `test_copy_as_draft`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Storno, Bezahlt, Rechnungsliste"`

### Task 13: Bambuddy-Anbindung

**Files:**
- Create: `app/bambuddy.py`, `app/routes/bambuddy.py`, `app/templates/partials/bambuddy_archives.html`, `app/templates/pages/bambuddy_import.html`
- Modify: `app/filaments.py`, `app/routes/settings.py`, `app/templates/pages/settings.html`, `app/templates/pages/invoice_edit.html`
- Test: `tests/test_bambuddy.py`, `tests/test_bambuddy_routes.py`, `tests/fixtures/bambuddy/*.json` (erfundene Beispieldaten nach Schema aus `openapi.json`)

**Interfaces:**
- Produces:

```python
class BambuddyError(Exception): ...
@dataclass(frozen=True)
class ArchiveItem: id: int; name: str; grams: Decimal | None; print_minutes: Decimal | None
                   filament_type: str | None; filament_color: str | None; content_hash: str | None; created_at: datetime | None
@dataclass(frozen=True)
class CatalogFilament: id: int; name: str; type: str; brand: str | None; color: str | None; cost_per_kg: Decimal

class BambuddyClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 5.0, transport: httpx.BaseTransport | None = None)
    def list_archives(self, limit: int = 24, offset: int = 0) -> list[ArchiveItem]   # GET /api/v1/archives/
    def list_filaments(self) -> list[CatalogFilament]                                  # GET /api/v1/filament-catalog/
    def get_thumbnail(self, archive_id: int) -> tuple[bytes, str]                      # GET /api/v1/archives/{id}/thumbnail?token=
    def test_connection(self) -> str                                                   # gibt Bambuddy-Version o. ä. zurück
def client_from_settings(s: AppSettings) -> BambuddyClient | None   # None, wenn URL oder Key fehlt
```

  - Feldzuordnung: `name = print_name or filename`, `grams = filament_used_grams`, `print_minutes = print_time_seconds / 60`.
  - Thumbnail: Medien-Token per `POST /api/v1/auth/media-token` holen und bis zum Ablauf bzw. 401 wiederverwenden. Antwortformat ist in `openapi.json` nicht beschrieben → Annahme `{"token": "..."}`, in Task 16 prüfen. Bilder cachen unter `/data/cache/thumbnails/{id}`.
  - Alle Fehler (Timeout, Verbindungsfehler, 401/403, ungültiges JSON) → `BambuddyError` mit deutscher Meldung; der API-Key erscheint nie in Meldungen oder Logs.
  - `list_filaments` in `filaments.py`: mit Client → Katalog (Quelle `bambuddy`, `ref = str(id)`), Ergebnis 5 Minuten im Speicher gecacht; bei Fehler → lokale Liste + Hinweis.
  - `match_filament(options, filament_type, filament_color) -> FilamentOption | None` – vorerst nur `type` (Groß-/Kleinschreibung egal), erster Treffer; sonst Standard-Filament.
- Routen:
  - Einstellungen: URL, API-Key (nach Speichern nur `••••` + letzte 4 Zeichen, leeres Feld behält alten Key), Button „Verbindung testen“, Hinweis zum Key mit nur `can_read_status`.
  - `GET /bambuddy/archives?offset=` (htmx-Partial, Kacheln mit Vorschaubild, Name, Gramm, Druckzeit; „mehr laden“).
  - `GET /bambuddy/thumbnail/{id}` (Proxy, benötigt Login).
  - `POST /invoices/{id}/bambuddy/{archive_id}` – Produkt mit gleichem `content_hash` vorhanden → Position anlegen; weichen Gramm/Druckzeit ab, Hinweis mit Button „am Produkt aktualisieren“. Sonst Weiterleitung auf `GET /bambuddy/import/{archive_id}?invoice={id}`: „Neues Produkt“, vorausgefüllt (Name, Gramm, Druckzeit, Filament per `match_filament`, `content_hash`), Pflichtfeld Stück pro Platte, Live-Kalkulation; daneben Auswahl „vorhandenem Produkt zuordnen“ (setzt dessen `content_hash`). Speichern legt Artikel und Position an.
  - Im Entwurf ist der Button „Aus Bambuddy“ nur sichtbar, wenn `client_from_settings` nicht `None` ist.

- [ ] **Step 1: Write failing tests** (respx mockt Bambuddy): `test_list_archives_maps_fields`, `test_api_key_sent_as_header`, `test_timeout_raises_bambuddy_error`, `test_401_raises_without_leaking_key` (`api_key not in str(err)`), `test_thumbnail_uses_media_token_and_caches`, `test_filaments_fallback_to_local_when_down` (Hinweis gesetzt), `test_draft_page_loads_when_bambuddy_down` (Antwort 200 in < 6 s, Rückfallpreis), `test_import_existing_hash_adds_line`, `test_import_new_creates_article_and_line`, `test_assign_to_existing_article_sets_hash`, `test_button_hidden_without_config`, `test_settings_key_masked_and_kept_when_blank`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Bambuddy-Anbindung"`

### Task 14: Startseite, Datensicherung, Export

**Files:**
- Create: `app/backup.py`, `app/routes/backup.py`, `app/routes/dashboard.py`, `app/templates/pages/dashboard.html`
- Modify: `app/main.py` (Backup-Thread im Lifespan)
- Test: `tests/test_backup.py`, `tests/test_dashboard.py`

**Interfaces:**
- Produces:
  - `backup_database(db_path: Path, backup_dir: Path, now: datetime) -> Path` – `sqlite3.Connection.backup` nach `backup_dir/rechnungstool-YYYYMMDD-HHMMSS.sqlite3`.
  - `prune_backups(backup_dir: Path, keep: int = 14) -> list[Path]` (löscht die ältesten, gibt gelöschte zurück).
  - `BackupScheduler(db_path, backup_dir, tz)` – Daemon-Thread, läuft täglich 03:00 Ortszeit, Fehler werden geloggt, nicht geworfen; `stop()` im Lifespan-Ende.
  - `export_zip(db_path, data_dir) -> Path` – temporäre ZIP-Datei mit frischer DB-Kopie, `uploads/`, `invoices/` (inkl. `assets/`); Route `GET /backup/export` liefert sie als Download `rechnungstool-export-YYYYMMDD.zip`.
  - Startseite `/`: offene/überfällige Rechnungen (Anzahl, Summe), Zubehör unter Mindestbestand, Buttons „Neue Rechnung“, „Neuer Artikel“.

- [ ] **Step 1: Write failing tests:** `test_backup_is_consistent_copy` (Backup öffnen, Tabelle lesbar), `test_prune_keeps_14`, `test_export_zip_contains_db_and_pdfs`, `test_dashboard_shows_low_stock_and_overdue`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: Startseite, Backup, Export"`

### Task 15: Container, TrueNAS-YAML, CI, Anleitung

**Files:**
- Create: `Dockerfile`, `docker/entrypoint.sh`, `.dockerignore`, `deploy/truenas-app.yaml`, `.github/workflows/build.yml`, `README.md`

**Interfaces:**
- Dockerfile: `python:3.12-slim`; apt: `libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b fonts-dejavu-core`; App nach `/app`; `USER 568:568`; `ENV DATA_DIR=/data TZ=Europe/Berlin`; `EXPOSE 8000`; `HEALTHCHECK` auf `/healthz`.
- `entrypoint.sh`: legt Unterordner in `/data` an, `python -m app.cli migrate` (Alembic `upgrade head`), dann `uvicorn app.main:app_factory --factory --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips "*"`. Ist `/data` nicht beschreibbar → klare Fehlermeldung mit Hinweis auf UID 568.
- `deploy/truenas-app.yaml`:

```yaml
services:
  rechnungstool:
    image: ghcr.io/deletionz/rechnungstool:latest
    user: "568:568"
    ports: ["30447:8000"]
    volumes: ["/mnt/POOL/apps/rechnungstool:/data"]
    environment: { TZ: Europe/Berlin }
    restart: unless-stopped
```

- Workflow `build.yml`: Trigger `push` auf `main`, Tags `v*`, `pull_request`. Job `test` (Python 3.12, `pip install -e .[dev]`, `pytest`). Job `image` (`needs: test`, nur bei `push`): `docker/login-action` mit `GITHUB_TOKEN` an `ghcr.io`, `docker/metadata-action` (Tags `latest` für main, Semver für `v*`), `docker/build-push-action`, `platforms: linux/amd64`, `permissions: packages: write`.
- README (Deutsch): Funktionen, Installation als TrueNAS Custom App (Dataset anlegen, Besitzer 568, YAML), Ersteinrichtung, Reverse Proxy mit Subdomain allgemein, Bambuddy-Key (nur `can_read_status`), Passwort-Reset (`docker exec -it <container> python -m app.cli reset-password <user>`), Backup/Snapshots, Hinweis „keine Steuerberatung“.

- [ ] **Step 1: Build** `docker build -t rechnungstool:dev .` → erfolgreich.
- [ ] **Step 2: Run** `docker run --rm -d -p 30447:8000 -v ${PWD}/data:/data --user 568:568 rechnungstool:dev` (Ordner `data` vorher für 568 beschreibbar machen; unter Windows/Docker Desktop ohne `--user`, falls Bind-Mount-Rechte nicht passen) → `GET http://localhost:30447/healthz` liefert `{"status":"ok"}`; Ersteinrichtung im Browser durchklicken, eine Testrechnung mit erfundenen Daten finalisieren, PDF öffnen.
- [ ] **Step 3: Check** `git status` zeigt kein `data/`; `git grep -nI -e "DE[0-9]\{20\}" -e "@gmail"` findet nur erfundene Beispielwerte.
- [ ] **Step 4: Commit** `git commit -m "build: Docker, TrueNAS-Beispiel, CI, Anleitung"`
- [ ] **Step 5: Nutzer fragen** ob das Repo `deletionz/rechnungstool` öffentlich auf GitHub angelegt und gepusht werden soll (Voraussetzung: `gh` installiert und angemeldet). Nur nach ausdrücklichem Ja: `gh repo create deletionz/rechnungstool --public --source . --push`; danach CI-Lauf ansehen und im Paket-Bereich die Sichtbarkeit des Images auf „public“ prüfen (macht der Nutzer in den GitHub-Einstellungen, falls nötig).

### Task 16: Prüfung mit der echten Bambuddy-Instanz

**Files:**
- Modify je nach Befund: `app/bambuddy.py`, `app/filaments.py`, `tests/fixtures/bambuddy/*.json`, `README.md`

Manueller Schritt gemeinsam mit dem Nutzer; das Tool läuft lokal oder auf TrueNAS.

- [ ] **Step 1:** Nutzer legt in Bambuddy einen API-Key mit nur `can_read_status` an und trägt ihn selbst unter Einstellungen → Bambuddy ein; „Verbindung testen“.
- [ ] **Step 2:** Prüfen: Archivliste lädt, Vorschaubilder laden (Medien-Token-Format bestätigen), Filament-Katalog lädt. Schlägt etwas mit 403 fehl → mit dem Nutzer klären, welches zusätzliche Recht nötig ist; README anpassen.
- [ ] **Step 3:** An echten Daten vergleichen, wie `filament_type`/`filament_color` im Archiv und `type`/`color`/`color_hex` im Katalog aussehen; falls eindeutig, `match_filament` auf Typ + Farbe erweitern (mit Test).
- [ ] **Step 4:** Fixtures an echte Antwortformen angleichen (Werte erfunden lassen), `pytest` → PASS.
- [ ] **Step 5: Commit** `git commit -m "fix: Bambuddy-Anbindung an echter Instanz geprüft"`
