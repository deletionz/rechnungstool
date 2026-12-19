# Rechnungstool Überarbeitung (Runde 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Das bestehende Rechnungstool bekommt ein neues Erscheinungsbild (Stil C, Seitenleiste, Dunkel/Hell, handytauglich), einen Filament-Reiter aus dem Bambuddy-Spuleninventar, einen zweispaltigen Rechnungsentwurf mit Live-Vorschau, strenge Pflichtfeld-Prüfungen und Live-Suche – ohne die geprüfte Fachlogik zu ändern.

**Architecture:** Gleiche Technik wie v1 (FastAPI, Jinja2, htmx 2.0.4, SQLite/Alembic). Neue Fachmodule `app/validation.py` und `app/filament_sorts.py`; `app/filaments.py` stellt die Preisermittlung von Bambuddy-Katalog auf Filament-Sorten um. Oberfläche: ein neues Grundlayout mit CSS-Variablen, alle Seiten darauf umgestellt; Live-Vorschau rendert die PDF-Vorlage in ein `iframe srcdoc`.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, htmx 2.0.4 (lokal), SQLAlchemy 2, Alembic, WeasyPrint, httpx, pytest, respx.

**Spec:** `docs/superpowers/specs/2026-12-19-ueberarbeitung-design.md` (baut auf `docs/superpowers/specs/2026-12-17-rechnungstool-design.md` auf)

## Global Constraints

- Nummernvergabe, Finalisieren, Storno, Unveränderbarkeit, Preisformel (v1 §5.7, §5.9) bleiben fachlich unverändert; alle bestehenden Tests bleiben grün (geänderte Tests nur, wo die Spec das Verhalten ändert – im Bericht begründen).
- Keine externen Ressourcen (CDN, Webfonts, Icon-Server); Icons als lokale SVG mit freier Lizenz (Lizenzhinweis im Repo).
- Verboten: violette Verläufe, Glas-/Blur-Effekte, Neon-Schatten.
- Farben Dunkel: Hintergrund `#131821`, Seitenleiste `#18202b`, Flächen `#1a2230`, Linien `#26303d`/`#1f2733`, Text `#dfe5ee`, gedämpft `#a9b4c3`, Akzent `#3f7fb5` (Buttons) / `#8fc1e8` (aktive Navigation, Links), Salbei `#9fd1b0`, Warnrot `#eda4a4`. Hell: Hintergrund `#f6f7f9`, Flächen `#ffffff`, Text `#1b2430`, gleiche Akzente; Kontrast mind. WCAG AA.
- Systemschrift, Grundgröße 15–16 px; Handy-Grenze 768 px; Tippziele ≥ 44 px; keine horizontale Scrollleiste der Seite.
- UI-Texte Deutsch, Code Englisch; deutsche URLs wie bisher.
- Bambuddy: nur lesen; Spuleninventar `GET /api/v1/inventory/spools?include_archived=true`; Header `X-API-Key`; 60-s-Ausfallpause wie v1; Key nie in Logs/Meldungen.
- Geld/Faktoren `Decimal`; Summen/Sortierung von Geld in Python.
- Commits auf Branch `ueberarbeitung` (vom aktuellen `main`); kein Push ohne OK des Nutzers.

## Review Focus

1. **Update einer bestehenden v1-Installation** (lokale Filamente, Artikel mit Katalog-Referenz, leere Entwürfe, Firmendaten mit „.“): Migration läuft, App startet, finalisierte Rechnungen unverändert, Artikel rechnen mit Rückfallpreis weiter und zeigen „Filament neu zuordnen“. → Tests in Task 1 und Task 4.
2. **Bambuddy aus / Key ohne Inventarrechte** beim Öffnen des Filament-Reiters oder beim Rechnen: letzte Kopie + verständlicher Hinweis mit Grund, kein 500, kein Warten pro Seite. → Tests in Task 3.
3. **Ungewöhnliche Spulendaten** (fehlender `color_name`, `cost_per_kg` null, `weight_used` > `label_weight`, Groß-/Kleinschreibung und Leerraum, unbekannte Felder): sinnvolle Sorten, Restmenge nie negativ, kein Absturz. → Tests in Task 3.
4. **Handy 375 px:** keine Seite scrollt horizontal (Tabellen werden Karten). → Prüfung in Task 9 per Skript (`document.documentElement.scrollWidth <= innerWidth`).
5. **Theme-Cookie mit Müllwert** (`theme=<script>`): fällt auf System zurück, wird nicht ins HTML gespiegelt. → Test in Task 6.

---

## Dateistruktur (neu/geändert)

```
app/validation.py              Prüfregeln (Steuernummer, USt-IdNr, IBAN, BIC, E-Mail, Telefon, Text, PLZ)
app/filament_sorts.py          Sorten bilden, Schlüssel, Abgleich mit Bambuddy, „knapp“
app/bambuddy.py                + Spool, list_spools()
app/filaments.py               Preisermittlung über Sorten statt Katalog
app/models.py                  + FilamentSort, naming_convention, AppSettings.filament_low_grams
alembic/versions/0002_filament_sorts.py
app/routes/filament.py         Reiter Filament
app/routes/invoices.py         Neue Rechnung ohne DB-Zeile, Vorschau-Route, Live-Suche
app/search.py                  Umlaut-sichere Textsuche
app/templates/base.html        neues Grundlayout (Seitenleiste, Kopfleiste Handy, Theme)
app/templates/macros.html      Tabellen/Karten, Pills, Formularfelder, Icons
app/static/app.css             neu geschrieben (Variablen dunkel/hell)
app/static/icons.svg           SVG-Sprite (Lucide, ISC/MIT) + LICENSE-ICONS
alle Seiten unter app/templates/pages/* umgestellt
```

---

### Task 1: Datenbank-Grundlage und Migration

**Files:**
- Modify: `app/db.py` (naming_convention), `app/models.py`
- Create: `alembic/versions/0002_filament_sorts.py`, `app/maintenance.py`
- Test: `tests/test_migration_v2.py`

**Interfaces:**
- Produces:
  - `Base.metadata` mit `naming_convention = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s", "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s", "pk": "pk_%(table_name)s"}`. Bestehende Constraints aus 0001 werden **nicht** umbenannt (nur neue Objekte folgen der Konvention).
  - Modell `FilamentSort` (Tabelle `filament_sorts`): `id`, `key: str` (unique), `source: str` ("bambuddy"|"local"), `brand: str`, `material: str`, `subtype: str`, `color: str`, `rgba: str|None`, `price_per_kg: Decimal|None`, `remaining_g: int` (≥0), `spool_count: int`, `price_mismatch: bool`, `stale: bool` (nicht mehr in Bambuddy), `synced_at: datetime|None`.
  - `AppSettings.filament_low_grams: int = 250`, `AppSettings.filament_sync_note: str|None` (letzter Fehlergrund).
  - Migration 0002: legt Tabelle/Spalten an; übernimmt jede Zeile aus `local_filaments` als `FilamentSort(source="local", brand="", material=<name>, subtype="", color="", price_per_kg=<price>, key=sort_key("", name, "", ""))`; setzt Artikel mit `filament_source="local"` auf `filament_source="sort"`, `filament_ref=<key>`. `local_filaments` bleibt (ungenutzt) bestehen.
  - `remove_empty_drafts(db) -> int` in `app/maintenance.py`: löscht Rechnungen mit `status="draft"`, `customer_id IS NULL` und ohne Positionen; Aufruf einmal im Lifespan nach den Migrationen.
  - `sort_key` wird in Task 3 definiert; Migration 0002 enthält eine eigene, eingefrorene Kopie der Normalisierung (Migrationen importieren keinen App-Code).

- [ ] **Step 1: Failing tests** `tests/test_migration_v2.py`:
  - `test_upgrade_from_0001_with_v1_data`: DB auf 0001 migrieren, v1-Daten anlegen (LocalFilament „PLA“ 20,00; Artikel mit `filament_source="local", filament_ref=<id>`; Artikel mit `filament_source="bambuddy"`; finalisierte Rechnung; leerer Entwurf; Entwurf mit Kunde), dann `upgrade head` → `FilamentSort` „pla“ mit 20,00 existiert, erster Artikel zeigt auf dessen Schlüssel, Bambuddy-Artikel unverändert, finalisierte Rechnung byte-gleich (Snapshot, Summen), leerer Entwurf nach `remove_empty_drafts` weg, Entwurf mit Kunde da.
  - `test_alembic_has_no_drift`: `compare_metadata` nach `upgrade head` liefert keine Unterschiede.
  - `test_remove_empty_drafts_never_touches_finalized`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_migration_v2.py -v` → FAIL.
- [ ] **Step 3: Implement** Modelle, Migration (`render_as_batch` für Spalten an `app_settings`/`articles`), `remove_empty_drafts`, Lifespan-Aufruf.
- [ ] **Step 4: Run** → PASS; ganze Suite grün.
- [ ] **Step 5: Commit** `feat: Datenbasis fuer Filament-Sorten, leere Entwuerfe aufraeumen`

### Task 2: Prüfregeln

**Files:**
- Create: `app/validation.py`, `tests/test_validation.py`
- Modify: `app/routes/setup.py`, `app/routes/settings.py`, `app/routes/customers.py`, `app/invoices.py` (Finalisieren)

**Interfaces:**
- Produces (jede Funktion gibt den normalisierten Wert zurück oder wirft `ValueError(<deutsche Meldung>)`):
  - `check_tax_number(raw) -> str` – ohne Leerzeichen/`/`/`-` 10–13 Ziffern; gespeichert wird die Eingabe getrimmt.
  - `check_vat_id(raw) -> str` – `DE` + 9 Ziffern, Leerzeichen entfernt, Großbuchstaben.
  - `check_iban(raw) -> str` – Ländercode, Länge je Land (mind. `DE`: 22; Tabelle der SEPA-Länder), mod-97-Prüfung; gespeichert ohne Leerzeichen, Großbuchstaben. `format_iban(iban) -> str` gruppiert in 4er-Blöcke.
  - `check_bic(raw) -> str` – `^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$`.
  - `check_email(raw) -> str`, `check_phone(raw) -> str` (≥ 6 Ziffern; erlaubt Ziffern, Leerzeichen, `+ / - ( )`), `check_text(raw, label) -> str` (mind. ein Buchstabe oder eine Ziffer), `check_zip(raw, country) -> str` (Deutschland: genau 5 Ziffern; sonst nicht leer).
  - `company_problems(s: AppSettings) -> list[str]` – Meldungen für ungültige/fehlende Firmendaten (Name, Straße, PLZ, Ort, Steuernummer-oder-USt-IdNr, IBAN, optional BIC/E-Mail/Telefon wenn gesetzt).
  - `customer_problems(c: Customer) -> list[str]`.
- Finalisieren: vor dem Lock `company_problems(settings)` → nicht leer ⇒ `InvoiceError("Firmendaten unvollständig: … – bitte in den Einstellungen korrigieren.")` mit Link; ersetzt den bisherigen IBAN-Einzelcheck (gleiche Wirkung für fehlende IBAN). Storno bleibt ohne IBAN-Prüfung.
- Kunden: strenge Prüfung beim Speichern; Entwurfs-/Detailseite zeigt bei alten ungültigen Kunden einen Hinweis (kein Block).

- [ ] **Step 1: Failing tests** – parametrisiert gültig/ungültig je Regel, u. a.:

```python
@pytest.mark.parametrize("raw", ["12/345/67890", "2181508150", "1121081508150"])
def test_tax_number_ok(raw): assert check_tax_number(raw)
@pytest.mark.parametrize("raw", [".", "123", "12/345/6789a", ""])
def test_tax_number_bad(raw):
    with pytest.raises(ValueError): check_tax_number(raw)
def test_iban_checksum():
    assert check_iban("de89 3704 0044 0532 0130 00") == "DE89370400440532013000"
    with pytest.raises(ValueError): check_iban("DE89370400440532013001")
def test_vat_id(): assert check_vat_id("de 123456789") == "DE123456789"
def test_text_rejects_dot(): ...  # "." und "  " → ValueError
def test_zip_de(): ...  # "1234" falsch, "12345" ok; Land "Österreich" + "1010" ok
```
  Routen: `test_setup_rejects_placeholder_dot` (422, Meldung am Feld), `test_settings_rejects_bad_iban`, `test_customer_rejects_dot_street`, `test_finalize_blocked_by_legacy_dot_company_data` (Settings direkt mit „.“ befüllt → InvoiceError, keine Nummer verbraucht), `test_storno_ignores_missing_iban` (bleibt grün).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS, ganze Suite grün (Test-Fixtures mit erfundenen, gültigen Werten anpassen: gültige Test-IBAN `DE89370400440532013000`).
- [ ] **Step 5: Commit** `feat: strenge Pruefung von Pflichtangaben`

### Task 3: Filament-Sorten aus dem Spuleninventar

**Files:**
- Create: `app/filament_sorts.py`, `tests/test_filament_sorts.py`, `tests/fixtures/bambuddy/spools.json` (erfunden)
- Modify: `app/bambuddy.py`

**Interfaces:**
- Produces:
  - `Spool` (dataclass in `app/bambuddy.py`): `id: int, brand: str, material: str, subtype: str, color_name: str, rgba: str|None, label_weight: int|None, weight_used: Decimal, cost_per_kg: Decimal|None, archived: bool`.
  - `BambuddyClient.list_spools(include_archived: bool = True) -> list[Spool]` – `GET /api/v1/inventory/spools?include_archived=true`; Fehlerbehandlung wie `list_archives` (BambuddyError, Pause, kein Key-Leak); 403 → Meldung „Der API-Key darf das Spuleninventar nicht lesen (Rechte in Bambuddy prüfen).“
  - `sort_key(brand, material, subtype, color) -> str` – je Teil: trimmen, Leerraum zusammenfassen, `casefold()`; verbunden mit `|`.
  - `SortSummary` (dataclass): `key, brand, material, subtype, color, rgba, price_per_kg: Decimal|None, price_mismatch: bool, remaining_g: int, spool_count: int`.
  - `build_sorts(spools: list[Spool]) -> list[SortSummary]` – Farbe = `color_name`, wenn leer `rgba`; Gruppierung über `sort_key`; Anzeige-Texte aus der ersten Spule; Preis = **höchster** `cost_per_kg` aller Spulen der Sorte (inkl. archivierter), `None` wenn keine einen Preis hat; `price_mismatch` = mehr als ein unterschiedlicher Preis; `remaining_g` = Σ max(0, label_weight − weight_used) über **nicht archivierte** Spulen (fehlendes `label_weight` → 0); `spool_count` = Anzahl nicht archivierter Spulen; sortiert nach Hersteller, Material, Farbe.
  - `sync_sorts(db, client, now) -> str | None` – holt Spulen, schreibt Sorten mit `source="bambuddy"` (anlegen/aktualisieren, `stale=False`, `synced_at=now`), setzt nicht mehr gelieferte Bambuddy-Sorten auf `stale=True` (Preis bleibt); speichert Fehlergrund in `AppSettings.filament_sync_note` und gibt ihn zurück (None bei Erfolg); committet. Bei Fehler bleiben alle Sorten unverändert.
  - `ensure_fresh_sorts(db, client, now, max_age_s: int = 300) -> str | None` – ruft `sync_sorts` nur, wenn der letzte erfolgreiche Abgleich älter als `max_age_s` ist und Bambuddy nicht in der Ausfallpause steckt; sonst gibt den gespeicherten Hinweis zurück.
  - `selectable_sorts(db) -> list[FilamentSort]` – Bambuddy-Sorten (auch `stale`) und lokale Sorten; lokale mit gleichem Schlüssel wie eine Bambuddy-Sorte werden ausgelassen (gelten als „überschrieben“).
  - `low_sorts(db, threshold_g) -> list[FilamentSort]` – Sorten mit `spool_count > 0 or source == "local"` und `remaining_g < threshold_g`, ohne `stale`.

- [ ] **Step 1: Failing tests** (Spulen aus Fixture bzw. direkt konstruiert):

```python
def test_sort_key_normalizes(): assert sort_key(" Bambu Lab ", "PLA", "Basic", "Schwarz") == sort_key("bambu  lab", "pla", "basic", "SCHWARZ")
def test_build_sorts_groups_and_takes_highest_price():
    # zwei Spulen gleiche Sorte, 19,99 und 15,00 → price 19.99, price_mismatch True, spool_count 2
def test_build_sorts_uses_rgba_when_no_color_name(): ...
def test_archived_spool_gives_price_but_no_stock(): ...  # nur archivierte Spule 19,99 → price 19.99, remaining 0, spool_count 0
def test_remaining_never_negative(): ...  # weight_used 1200 > label_weight 1000 → 0
def test_no_price_anywhere_gives_none(): ...
def test_list_spools_403_message_and_no_key_leak(respx_mock): ...
def test_sync_marks_vanished_stale_and_keeps_price(): ...
def test_sync_failure_keeps_sorts_and_stores_reason(): ...
def test_ensure_fresh_skips_within_max_age_and_during_pause(): ...  # Transport-Aufrufe zählen
def test_local_sort_overridden_by_bambuddy_sort_with_same_key(): ...
def test_low_sorts_threshold(): ...
```
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: Filament-Sorten aus Bambuddy-Spuleninventar`

### Task 4: Preisermittlung über Sorten

**Files:**
- Modify: `app/filaments.py`, `app/routes/articles.py`, `app/routes/bambuddy.py`, `app/invoices.py`, `app/routes/invoices.py`, `app/templates/pages/articles_form.html`
- Test: `tests/test_filaments.py`, `tests/test_articles.py`, `tests/test_bambuddy_routes.py`, `tests/test_finalize.py` (anpassen/ergänzen)

**Interfaces:**
- Consumes: Task 3 (`selectable_sorts`, `ensure_fresh_sorts`, `sort_key`), Task 1 (`FilamentSort`).
- Produces:
  - `FilamentOption(source="sort", ref=<key>, name=<"Hersteller Material Subtyp Farbe">, price_per_kg: Decimal|None, note: str|None)`; Formularwert `sort:<key>`.
  - `list_filaments(db, client) -> tuple[list[FilamentOption], str | None]` – ruft `ensure_fresh_sorts` (falls Client), liefert `selectable_sorts` als Optionen und den Hinweis.
  - `resolve_filament_price(db, article, client) -> Decimal` – Quelle `sort`: Preis der Sorte (über Schlüssel), aktualisiert Rückfallwert; Sorte fehlt/ohne Preis → Rückfallwert; keiner → `NoFilamentPrice`. Quellen `bambuddy`/`local` (Altbestand): nur Rückfallwert, `article.needs_filament_reassign` (Property) = True.
  - `match_filament(options, filament_type, filament_color)` – Vorauswahl: Material (casefold, enthält) **und** Farbe (casefold gleich gegen `color`), sonst nur Material wenn eindeutig, sonst None.
  - Finalisieren: vor dem Lock `ensure_fresh_sorts`; unter dem Lock nur DB-Werte (ersetzt `load_catalog_for_lock`/`LoadedCatalog`; Garantie „bestätigter Preis = eingefrorener Preis“ bleibt, `expected_total`-Prüfung bleibt).
  - Katalog-Code (`list_filaments` des Clients, `CatalogFilament`, Katalog-Cache) wird entfernt, sofern nichts anderes ihn nutzt.
  - Artikelformular: Auswahl „Filament-Sorte“ mit Live-Suche (Task 7 liefert die Such-Hilfe; hier einfache Auswahl mit Gruppen „Bambuddy“, „Lokal“, Hinweis bei `stale`/`price_mismatch`), Hinweis „Filament neu zuordnen“ bei Altbestand.

- [ ] **Step 1: Failing tests:** `test_article_price_from_sort`, `test_sort_price_change_reaches_draft_live`, `test_stale_sort_still_prices`, `test_sort_without_price_uses_fallback_then_problem`, `test_legacy_catalog_article_uses_fallback_and_shows_reassign_hint`, `test_import_preselects_sort_by_material_and_color`, `test_finalize_freezes_sort_price_without_http_under_lock` (Spy wie v1), `test_confirmed_total_equals_frozen_with_sorts`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS, ganze Suite grün (Katalog-Tests aus v1 durch Sorten-Tests ersetzen, Begründung im Bericht).
- [ ] **Step 5: Commit** `feat: Preise aus Filament-Sorten`

### Task 5: Reiter „Filament“

**Files:**
- Create: `app/routes/filament.py`, `app/templates/pages/filament.html`, `app/templates/pages/filament_form.html`, `tests/test_filament_routes.py`
- Modify: `app/main.py` (Router), `app/routes/settings.py` + Templates (lokale Filamentliste dort entfernen, Schwelle „Filament knapp“ in Kalkulation/Allgemein), Seitenleiste

**Interfaces:**
- Routen: `GET /filament` (Liste; ruft `ensure_fresh_sorts`), `POST /filament/abgleichen` (erzwingt `sync_sorts`), `GET/POST /filament/neu`, `GET/POST /filament/{id}` (nur lokale bearbeitbar), `GET/POST /filament/{id}/loeschen` (lokal oder `stale` Bambuddy-Sorte, nur wenn kein Artikel sie nutzt; sonst 409 mit Hinweis).
- Liste: Spalten Hersteller, Material, Farbe (Farbpunkt aus `rgba`), Spulen, Rest (g), €/kg; Kennzeichen „lokal“, „überschrieben“, „nicht mehr in Bambuddy“, „Preise weichen ab“, „knapp“; Kopf „Stand: <synced_at>“ und Hinweis aus `filament_sync_note`.
- Lokale Sorte: Hersteller (optional), Material (Pflicht, `check_text`), Subtyp, Farbe, Preis/kg (`parse_amount`, ≥ 0, bis 4 Nachkommastellen), Restmenge g (optional, ≥ 0).

- [ ] **Step 1: Failing tests:** `test_filament_page_lists_sorts_with_flags`, `test_sync_button_forces_sync`, `test_bambuddy_down_shows_last_copy_and_reason` (kein 500, < 6 s), `test_local_sort_crud_and_validation`, `test_cannot_delete_sort_used_by_article`, `test_bambuddy_sort_not_editable`.
- [ ] **Step 2–4:** Run FAIL → Implement → PASS, ganze Suite grün.
- [ ] **Step 5: Commit** `feat: Reiter Filament`

### Task 6: Neues Grundlayout und Design-System

**Files:**
- Rewrite: `app/static/app.css`, `app/templates/base.html`
- Create: `app/templates/macros.html`, `app/static/icons.svg`, `LICENSE-ICONS` (Lucide, ISC), `tests/test_layout.py`
- Modify: `app/templating.py` (Theme aus Cookie in den Kontext), `app/templates/pages/dashboard.html`, `app/routes/dashboard.py`, `app/templates/pages/login.html`, `app/templates/pages/setup.html`

**Interfaces:**
- Theme: Cookie `rt_theme` ∈ {`light`, `dark`, `system`}; anderer Wert → `system`. `base.html` setzt `<html data-theme="light|dark">` nur bei `light`/`dark`; CSS nutzt `@media (prefers-color-scheme: dark)` für `system`. Umschalter in der Seitenleiste (drei Knöpfe) setzt das Cookie per kleinem Inline-Skript (1 Jahr, `SameSite=Lax`, Pfad `/`) und das Attribut sofort.
- Layout: Seitenleiste (Start, Rechnungen, Kunden, Artikel, Filament, Zubehör, Einstellungen; unten Theme + Abmelden) mit Icons aus `icons.svg` (`<svg><use href="/static/icons.svg#name"/></svg>`), aktiver Punkt markiert. < 768 px: Kopfleiste mit Titel + Menü-Button, Seitenleiste als ausklappbares Panel.
- `macros.html`: `page_header(title, action=None)`, `pill(status)` (offen/überfällig/bezahlt/storniert/entwurf/lokal/knapp …), `data_table(columns, rows)` mit Karten-Darstellung < 768 px (jede Zeile = Karte, Spaltenname als Label), `field(...)` (bestehende Formular-Makros übernehmen und stylen), `icon(name)`.
- Startseite: Kacheln „Offen“ (Anzahl · Summe), „Überfällig“, „Entwürfe“, „Filament knapp“ (`low_sorts`), „Zubehör knapp“; darunter die letzten 5 Rechnungen; Button „+ Neue Rechnung“.

- [ ] **Step 1: Failing tests:** `test_theme_cookie_values` (light/dark → Attribut; `<script>` → kein Attribut, Wert nicht im HTML), `test_sidebar_contains_all_sections_and_marks_active`, `test_dashboard_tiles` (Werte aus Testdaten), `test_no_external_resources` (gerenderte Seiten enthalten keine `http(s)://` in `src`/`href` außer eigener Host), `test_css_has_no_forbidden_effects` (`app.css` ohne `backdrop-filter`, ohne `linear-gradient` mit Violett-Tönen).
- [ ] **Step 2–4:** Run FAIL → Implement → PASS.
- [ ] **Step 5: Commit** `feat: neues Grundlayout, Stil C, Dunkel/Hell`

### Task 7: Seiten umstellen und Live-Suche

**Files:**
- Create: `app/search.py`, `tests/test_search.py`
- Modify: alle übrigen Seiten unter `app/templates/pages/` (Kunden, Artikel, Zubehör, Rechnungsliste, Rechnungsansicht, Einstellungen, Storno/Löschen-Bestätigungen) und zugehörige Routen

**Interfaces:**
- `search.matches(query: str, *fields: str | None) -> bool` – alle Wörter der Suche müssen (casefold, Umlaute normal; zusätzlich `ä→ae`, `ö→oe`, `ü→ue`, `ß→ss` als Alternative) in einem der Felder vorkommen.
- Listen (`/kunden`, `/artikel`, `/zubehoer`, `/rechnungen`, `/filament`): Suchfeld mit `hx-get` auf dieselbe URL, `hx-trigger="input changed delay:250ms, search"`, `hx-target` = Ergebnisbereich, `hx-push-url="true"`; Server filtert in Python mit `matches`, liefert bei `HX-Request` nur den Ergebnis-Partial. Ohne JS funktioniert das Formular weiter per GET.
- Alle Seiten nutzen `page_header`, `data_table`, `pill`, `field`; keine Inline-Stile außer dynamischen Werten (Farbpunkt).

- [ ] **Step 1: Failing tests:** `test_matches_umlauts` (`"mül"` findet „Müller“, `"muel"` findet „Müller“, `"MÜLLER"` findet „müller“), `test_customer_live_search_partial` (HX-Request → nur Partial, Treffer gefiltert), `test_search_without_js_full_page`, je Liste ein Partial-Test.
- [ ] **Step 2–4:** Run FAIL → Implement → PASS, ganze Suite grün (Template-Assertions alter Tests nur anpassen, wenn sich Text/Markup ändert – Verhalten bleibt).
- [ ] **Step 5: Commit** `feat: Seiten im neuen Design, Live-Suche`

### Task 8: Rechnungsentwurf mit Live-Vorschau, neue Rechnung ohne Leer-Entwurf

**Files:**
- Modify: `app/routes/invoices.py`, `app/invoices.py`, `app/templates/pages/invoice_edit.html`, Partials `invoice_*.html`, `app/templates/pages/invoices.html`, `app/templates/pages/dashboard.html`
- Create: `app/templates/partials/invoice_preview.html`, `tests/test_invoice_editor_v2.py`

**Interfaces:**
- `GET /rechnungen/neu` – zeigt den Editor für einen **nicht gespeicherten** Entwurf (keine DB-Zeile; Kopf mit Standardwerten, Kundensuche, Artikelsuche). Buttons „Neue Rechnung“ werden Links (GET).
- `POST /rechnungen/neu/kunde` und `POST /rechnungen/neu/positionen/{artikel|frei}` – legen den Entwurf an (`create_draft`), wenden die Aktion an und antworten mit `HX-Redirect: /rechnungen/<id>` (ohne htmx: 303). Andere Kopffelder auf der ungespeicherten Seite lösen nichts aus. Der bisherige `POST /rechnungen/neu` bleibt als 303 auf `GET /rechnungen/neu` (Kompatibilität).
- `preview_document(db, invoice, client, today) -> InvoiceDocument` in `app/invoices.py` – baut aus dem Entwurf (live via `draft_totals`, Firmendaten aktuell, Kunde aktuell) ein Dokument mit `number=None` (Vorlage zeigt „wird beim Finalisieren vergeben“), Rechnungsdatum = heute; keine DB-Änderung.
- `GET /rechnungen/{id}/vorschau` – liefert `partials/invoice_preview.html`: `<iframe srcdoc="{{ html }}" ...>` mit `render_invoice_html(preview_document(...), logo_uri)`; Aktualisierung über `hx-trigger="load, invoice-saved from:body"`; Kopf-Autosave und Positions-Updates senden `HX-Trigger: invoice-saved`.
- Layout: zwei Spalten ≥ 1100 px (links Bearbeiten, rechts Vorschau als skaliertes A4-Blatt); darunter: Reiter „Bearbeiten“ / „Vorschau“ oben und feste Leiste unten mit Summe, Gewinn, „Finalisieren …“. Kein sichtbarer „Kopfdaten speichern“-Button (Fallback bleibt im `<noscript>`).
- Artikel hinzufügen mit Live-Suche (`GET /rechnungen/{id}/artikelsuche?q=` → Liste mit Hinzufügen-Buttons); Kundenauswahl mit Live-Suche (`GET /kunden/suche?q=` → Treffer, Klick setzt `customer_id`).
- Vorlage `pdf/invoice.html`: `number=None` → Text „Rechnungsnummer wird beim Finalisieren vergeben“ (nur Vorschau; Finalisieren setzt immer eine Nummer).

- [ ] **Step 1: Failing tests:** `test_new_invoice_get_creates_no_row`, `test_first_customer_choice_creates_draft_and_redirects`, `test_first_line_creates_draft`, `test_header_only_change_on_unsaved_creates_nothing`, `test_preview_uses_pdf_template_and_live_prices` (Vorschau-HTML enthält § 19-Satz, Positionen, Summe = `draft_totals.total`), `test_preview_changes_nothing_in_db`, `test_preview_number_placeholder`, `test_saves_emit_invoice_saved_trigger`, `test_article_live_search_in_draft`, `test_customer_live_search_sets_customer`.
- [ ] **Step 2–4:** Run FAIL → Implement → PASS, ganze Suite grün.
- [ ] **Step 5: Commit** `feat: Entwurf mit Live-Vorschau, keine leeren Entwuerfe`

### Task 9: Bambuddy-Import-Raster, Sichtprüfung Handy/PC

**Files:**
- Modify: `app/templates/pages/bambuddy_archive.html`, `app/templates/partials/bambuddy_archives.html`, `app/templates/pages/bambuddy_import.html`, `app/static/app.css`
- Create: `.claude/launch.json` (Dev-Server: `.venv/Scripts/python -m uvicorn app.main:app_factory --factory --port 8765` mit `DATA_DIR` auf einen Ordner im Scratchpad, `RECHNUNGSTOOL_DISABLE_SCHEDULER=1`), `scripts/demo_data.py` (legt erfundene Demo-Daten an: Firma „Muster 3D-Druck“, Kunden, Artikel, lokale Sorten, Entwurf, finalisierte Rechnung mit Fake-Renderer)

**Interfaces:**
- Import-Raster: CSS-Grid `repeat(auto-fill, minmax(180px, 1fr))`, feste Bildfläche 4:3 (`object-fit: contain`), Titel max. 2 Zeilen (`line-clamp`), Werte darunter, Button unten bündig; ohne Bild ein ruhiger Platzhalter (Icon + „Keine Vorschau“), kein kaputtes Bild (`onerror` tauscht auf Platzhalter).
- Sichtprüfung: Dev-Server starten, Demo-Daten laden, jede Hauptseite (Start, Rechnungen, Entwurf, Rechnungsansicht, Kunden, Artikel-Formular, Filament, Zubehör, Einstellungen, Einrichtung, Login, Bambuddy-Import mit gemockten Daten nicht möglich → nur Leerzustand) in **375×812** und **1280×800**, jeweils **dunkel** und **hell**, im eingebauten Browser ansehen; pro Seite per Skript prüfen `document.documentElement.scrollWidth <= window.innerWidth`; gefundene Mängel beheben; Screenshots dem Nutzer zeigen.

- [ ] **Step 1: Test** `test_import_grid_markup` (Kacheln mit fester Bildklasse, Platzhalter vorhanden).
- [ ] **Step 2–3:** Implement, Tests grün.
- [ ] **Step 4: Sichtprüfung** wie oben; Ergebnis: alle Seiten ohne horizontales Scrollen, keine abgeschnittenen Elemente; Mängel behoben und committet.
- [ ] **Step 5: Commit** `feat: Import-Raster, Feinschliff nach Sichtpruefung`

### Task 10: Prüfung mit echter Bambuddy-Instanz, Doku, Auslieferung

Manuell mit dem Nutzer.

- [ ] **Step 1:** README aktualisieren (Filament-Reiter, nötige Key-Rechte, Prüfregeln, Theme); `pytest` grün.
- [ ] **Step 2:** Nutzer-OK für Push einholen; `main` aktualisieren (Merge von `ueberarbeitung`), pushen; GitHub-Build (Tests inkl. echter PDFs, Image) abwarten und Ergebnis prüfen.
- [ ] **Step 3:** Nutzer aktualisiert die App auf TrueNAS; mit seinem Key (er trägt ihn selbst ein): Filament-Reiter (Spulen lesbar? Rechte?), Vorschaubilder (404 wegen Rechten oder Token?), Archivliste prüfen; echte Feldformen (`material`, `subtype`, `color_name`, `rgba`) ansehen und `build_sorts`/`match_filament` bei Bedarf anpassen (mit Test).
- [ ] **Step 4:** Nutzer finalisiert eine Testrechnung in einer Testinstallation und prüft das PDF.
- [ ] **Step 5: Commit/Push** der Anpassungen nach OK.
