# Rechnungstool – Design

Stand: 2026-12-17 · Status: Entwurf zur Freigabe (Builder-Check durchgeführt, Rückfragen eingearbeitet)

## 1. Absicht und Warum

Ein kleines, selbst gehostetes Rechnungstool für einen Einzelunternehmer in Deutschland, der als
Kleinunternehmer (§ 19 UStG) 3D-Drucke verkauft und dabei bleiben will („Taschengeld“). Es ersetzt
Excel-Kalkulation und handgeschriebene Rechnungen durch ein Werkzeug, das

- Preise nach einer festen, einstellbaren Kalkulation berechnet,
- Druckdaten optional aus Bambuddy übernimmt,
- rechtssichere PDF-Rechnungen erzeugt, deren Nummern und Inhalte nicht falsch oder doppelt sein können.

Es läuft als einzelner Docker-Container auf TrueNAS 25.10 (Custom App per YAML), nur im Heimnetz
(optional hinter dem vorhandenen Reverse Proxy), und ist am Handy bedienbar. Das Repo ist öffentlich
und allgemein nutzbar.

## 2. Ziele, Nicht-Ziele, Anti-Ziele

**Ziele**
- Rechnung in wenigen Klicks erstellen, auch am Handy.
- Kalkulation mit Live-Anzeige von Preis und Gewinn in €.
- Lückenlose, eindeutige Rechnungsnummern; finalisierte Rechnungen unveränderbar.
- Funktioniert vollständig ohne Bambuddy; mit Bambuddy weniger Tipparbeit.
- Einfacher Zubehör-Lagerbestand (Magnete etc.).

**Nicht-Ziele (bewusst weggelassen)**
- Umsatzsteuer / Regelbesteuerung (Nutzer bleibt Kleinunternehmer).
- E-Rechnung (ZUGFeRD/XRechnung) – Kleinunternehmer sind ausgenommen, PDF genügt.
- Mahnwesen, Teilzahlungen, Angebote, E-Mail-Versand aus dem Tool.
- Mehrere Benutzer / Rollen.
- Import alter Rechnungen (es gibt keine).
- Leistungszeiträume (nur ein Lieferdatum).
- Filament-Lagerbestand (macht Bambuddy).
- Mehrere Filamente pro Produkt (vorerst ein Filament + Gesamtgramm).

**Anti-Ziele (wäre ein Fehlschlag, selbst wenn es technisch läuft)**
- Eine Rechnungsnummer wird doppelt vergeben oder es entsteht eine Lücke.
- Eine finalisierte Rechnung ändert sich nachträglich – auch indirekt (Stammdaten, Logo, Vorlage, Kundendaten).
- Persönliche Daten (Steuernummer, IBAN, API-Key, Kunden) landen im Repo, in Beispielen, Tests oder Logs.
- Das Tool ist ohne erreichbares Bambuddy unbenutzbar oder langsam.
- Live-Preis und Rechnungspreis weichen voneinander ab.

## 3. Rahmenbedingungen

- Ein Container, SQLite, alle Daten unter `/data` (TrueNAS-Dataset, läuft als User/Gruppe 568).
- Image wird per GitHub Actions gebaut und nach `ghcr.io/deletionz/rechnungstool` gepusht; öffentliches Repo `deletionz/rechnungstool`, MIT-Lizenz.
- Der Plan umfasst den GitHub-Teil (Workflow, `.gitignore`, Beispiel-YAML mit diesem Image-Namen). Bis Git/`gh` installiert sind und der Nutzer Repo-Anlage und ersten Push ausdrücklich freigibt, endet alles bei „läuft lokal im Docker-Container“.
- Host-Port 30447 (in der YAML änderbar).
- `.gitignore` enthält mindestens `data/`, `.env`, `*.xlsx`.
- Bambuddy v1.4.0, API unter `/api/v1`, Auth per Header `X-API-Key` (verifiziert an `openapi.json` der Instanz).
- Auf dem Entwicklungsrechner sind Git und `gh` noch nicht installiert; Repo-Anlage und Push erst nach Installation und Freigabe durch den Nutzer.
- Datensicherung des Datasets per TrueNAS-Snapshots (richtet der Nutzer ein); das Tool liefert konsistente DB-Kopien dafür.

## 4. Ansätze

| | Ansatz | Abwägung |
|---|---|---|
| **A (gewählt)** | Python/FastAPI, serverseitig gerenderte Seiten (Jinja2) + htmx für Live-Berechnung, SQLite, PDF via WeasyPrint | Formel existiert nur auf dem Server → Live-Anzeige = Rechnungspreis. PDF-Layout als HTML-Vorlage leicht anpassbar. Image ~150–200 MB, ein Prozess. |
| B | TypeScript-Framework (z. B. SvelteKit), PDF via Headless-Chrome | App-artigere UI, aber Image 500 MB+, Formel müsste in Client und Server synchron bleiben. |
| C | Go, einzelne Binärdatei | Kleinstes Image, aber PDF-Layout mühsam, für Mitwirkende schwerer zugänglich. |

Der Nutzer hat **A** gewählt.

## 5. Funktionen im Detail

### 5.1 Ersteinrichtung und Login
- Beim ersten Start (leere DB) ist nur die Einrichtungsseite erreichbar: Benutzername + Passwort, Stammdaten, Startnummer für das laufende Jahr (Standard 001; danach nicht mehr änderbar).
- Genau ein Benutzer. Passwort nur als Hash (argon2 oder bcrypt). Kurze Sperre nach mehreren Fehlversuchen.
- Sitzung bleibt 30 Tage bestehen. CSRF-Schutz für alle schreibenden Formulare.
- Passwort-Reset über einen CLI-Befehl im Container (z. B. `docker exec … reset-password`), kein E-Mail-Versand.
- Läuft per HTTP direkt und hinter Reverse Proxy (Nutzer verwendet „Corvus“): `X-Forwarded-Proto/For` werden ausgewertet; bei HTTPS wird das Cookie als `Secure` gesetzt.
- Der Proxy stellt das Tool unter einer **eigenen Subdomain** bereit (bestätigt). Betrieb unter einem Unterpfad wird nicht unterstützt.

### 5.2 Stammdaten (Einstellungen)
Firmenname, Name, Anschrift, Steuernummer und/oder USt-IdNr. (mindestens eins), E-Mail, Telefon, Bankverbindung (Kontoinhaber, IBAN, BIC, Bank), Logo (Upload, PNG/JPG/SVG). Alles nur in der DB bzw. `/data`.

### 5.3 Kunden
- Anlegen, ändern, löschen. Felder: Firma (optional), Name, Anschrift, E-Mail (optional), Telefon (optional).
- Rechnungen speichern beim Finalisieren eine Kopie der Kundendaten; spätere Änderung oder Löschung des Kunden ändert keine Rechnung.

### 5.4 Artikel

Zwei Arten in einer gemeinsamen Liste:

**Druckprodukt** – Name, Gramm pro Platte, Druckzeit pro Platte, Arbeitszeit pro Platte (Eingabe in Minuten), Stück pro Platte, Filament (aus der Filamentliste), optional Bambuddy-Datei-Prüfsumme (`content_hash`), optional Überschreibungen für Verschleiß, Gewinn, Rabatt, Verbrauchsmaterial, optional Stückliste mit Zubehör (Zubehörartikel + Menge **pro Stück**), optional fester Verkaufspreis von Hand.

**Festpreis-Artikel** – Name, Einheit (Stück / Stunde / pauschal), Preis. Keine Kalkulation, kein Lagerbezug.

Zusätzlich kann auf jeder Rechnung eine freie Position angelegt werden, ohne Artikel.

### 5.5 Zubehör und Lagerbestand
- Zubehörartikel: Name, Einkaufspreis pro Stück, Bestand, Mindestbestand.
- Buchungen (mit Datum, Menge ±, Grund): Wareneingang und Korrektur von Hand; automatische Abbuchung beim **Finalisieren** einer Rechnung (Menge pro Stück × verkaufte Stückzahl); Storno bucht zurück. Entwürfe buchen nichts.
- Jeder Zubehörartikel zeigt seine Buchungsliste. Unter dem Mindestbestand erscheint ein Hinweis auf der Startseite.
- Bestand darf negativ werden (Warnung, keine Sperre) – Verkauf hat Vorrang vor Lagerpflege.

### 5.6 Filamente
- **Mit Bambuddy:** Liste wird aus dem Bambuddy-Filament-Katalog gelesen (`GET /api/v1/filament-catalog/`: `id`, `name`, `type`, `brand`, `color`, `cost_per_kg`, `currency`). Im Tool nur lesbar; Pflege in Bambuddy. Spulenpreise (`/inventory/spools`) werden nicht verwendet.
- **Ohne Bambuddy oder bei Fehler:** lokale Liste in den Einstellungen (Name, Preis/kg), ein Eintrag ist Standard.
- Am Produkt wird das gewählte Filament (Bambuddy-Katalog-`id` bzw. lokaler Eintrag) gespeichert, dazu der **zuletzt bekannte Preis/kg** als Rückfallwert.
- *Entscheidung des Planers:* Solange eine Rechnung **Entwurf** ist, rechnen ihre Positionen live mit den aktuellen Einstellungen und dem aktuellen Filamentpreis (Bambuddy-Katalog, kurz gecacht). Ist Bambuddy erreichbar, wird der Rückfallwert am Produkt dabei aktualisiert; ist es nicht erreichbar, gilt der Rückfallwert. Preisänderungen in Bambuddy wirken also auf alle Entwürfe. Erst beim **Finalisieren** werden alle Parameter und Ergebnisse eingefroren (siehe 5.9). Positionsweise Überschreibungen (★, Handpreis) bleiben im Entwurf erhalten.

### 5.7 Preisformel

Alle Werte pro **Platte** (ein Druckjob). Alle Parameter in den Einstellungen änderbar; markierte Parameter (★) zusätzlich pro Produkt und pro Rechnungsposition überschreibbar.

```
material      = gramm * filamentpreis_pro_kg / 1000
maschine      = druckstunden * anschaffung / abschreibung_jahre / betriebsstunden_pro_jahr
strom         = druckstunden * watt / 1000 * preis_pro_kwh
arbeit        = arbeitsstunden * stundensatz
zubehoer      = Σ (zubehoer_menge_pro_stueck * einkaufspreis) * stueck_pro_platte
selbstkosten  = (material + maschine + strom + verbrauchsmaterial★ + arbeit) * (1 + verschleiss★) + zubehoer
preis_platte  = selbstkosten * (1 + gewinn★) * (1 - rabatt★)
preis_stueck  = rundung(preis_platte / stueck_pro_platte)
gewinn_eur    = (preis_stueck - selbstkosten / stueck_pro_platte) * menge
```

Standardwerte: Anschaffung 1000 €, Abschreibung 3 Jahre, Betriebsstunden/Jahr 2500, 300 W, 0,41 €/kWh,
Verschleiß 40 %, Gewinn 100 %, Rabatt 0 %, Verbrauchsmaterial 0,20 €/Platte, Stundensatz 15 €/h
(Stundensatz und Verbrauchsmaterial: Vorschlag des Planers, vom Nutzer in der Einrichtung zu prüfen).

- **Zubehör wird nach dem Verschleiß addiert** (Verschleiß auf Magnete ergibt keinen Sinn) – Entscheidung des Planers.
- **Rundung** (Einstellung, Standard „auf ,99“): Optionen „auf den Cent“, „auf 10 Cent“, „auf ,99“; es wird immer **aufwärts** gerundet (3,48 → 3,99; 4,02 → 4,99; 3,99 → 3,99). An der Position abschaltbar.
- **Handpreis** am Produkt oder an der Position ersetzt `preis_stueck` und wird nie gerundet; Gewinn wird gegen die Selbstkosten gerechnet.
- **Rabatt** ist im Preis eingerechnet und auf der Rechnung unsichtbar.
- Bestellt der Kunde weniger Stück als auf eine Platte passen, wird trotzdem nur Stückpreis × Menge berechnet (bestätigt).
- **Live-Anzeige**: Bei jeder Eingabe rechnet der Server per htmx neu und zeigt Selbstkosten, ungerundeten und gerundeten Stückpreis sowie Gewinn in €. Gewinn und Kalkulationsdetails erscheinen nie auf dem PDF.
- Geldbeträge intern als `Decimal` bzw. Cent-Integer, nie als Float.

### 5.8 Versand
- In den Einstellungen eine Liste von Versandarten (Name, Preis), eine davon Standard (z. B. „Abholung 0 €“, „Päckchen …“).
- Auf der Rechnung Auswahl per Dropdown, Betrag im Einzelfall überschreibbar. Auf dem PDF eigene Zeile über der Summe; bei 0 € entfällt die Zeile.

### 5.9 Rechnungen

**Status**: Entwurf → offen → bezahlt; storniert (automatisch, wenn eine Stornorechnung existiert). „Überfällig“ ist nur eine farbige Anzeige in der Liste (offen und Zahlungsziel überschritten).

**Entwurf**: frei bearbeitbar und löschbar, ohne Nummer. Rechnungsdatum = heute (beim Finalisieren gesetzt), Lieferdatum vorbelegt mit Rechnungsdatum und änderbar, Zahlungsziel in Tagen (Standard 14, Einstellung, pro Rechnung änderbar).

**Finalisieren** (eine Transaktion):
1. Nummer vergeben: `JJJJ-NNN`, Jahr = Rechnungsdatum, fortlaufend, Neustart je Jahr bei 001; atomar, eindeutig per DB-Constraint.
2. Kopie aller Daten speichern: Stammdaten, Logo, Kunde, Positionen inkl. aller Kalkulationsparameter und Ergebnisse, Versand, Summen.
3. PDF einmal erzeugen und unter `/data/invoices/` ablegen; danach wird nur diese Datei ausgeliefert, nie neu gerendert.
4. Zubehör abbuchen.

Finalisierte Rechnungen lassen sich in der UI weder ändern noch löschen.

**Bezahlt**: per Klick, Zahlungsdatum vorbelegt mit heute, änderbar.

**Storno**: erzeugt eine Stornorechnung mit der nächsten Nummer derselben Folge (Jahr = Datum der Stornorechnung; wird eine Rechnung aus dem Vorjahr im Januar storniert, bekommt das Storno die nächste Nummer des neuen Jahres – Entscheidung des Planers), Verweis „Stornorechnung zu Rechnung JJJJ-NNN vom TT.MM.JJJJ“, gleiche Positionen und Versand mit negativen Beträgen, bucht Zubehör zurück, setzt Original auf „storniert“. Danach kann eine neue Rechnung erstellt werden (optional „als Entwurf kopieren“).

**Liste**: alle Rechnungen mit Nummer, Datum, Kunde, Betrag, Status; Filter nach Status und Jahr.

### 5.10 PDF-Inhalt
A4, deutsch. Logo, eigene Firmendaten (Name, Anschrift, Kontakt), Empfänger, Rechnungsnummer, Rechnungsdatum, Lieferdatum (bzw. „Lieferdatum entspricht Rechnungsdatum“), Steuernummer bzw. USt-IdNr., Positionen (Menge, Einheit, Bezeichnung, Einzelpreis, Gesamt), Versand, Gesamtbetrag, Hinweis „Gemäß § 19 UStG wird keine Umsatzsteuer berechnet.“, Zahlungsziel („zahlbar bis TT.MM.JJJJ“), Bankverbindung. Deckt die Pflichtangaben nach § 34a UStDV ab und darüber hinaus die üblichen Angaben (Nummer, Steuernummer).

### 5.11 Bambuddy-Anbindung

Einstellungen: URL, API-Key (nach dem Speichern nur maskiert angezeigt), Verbindungstest. Empfohlen wird ein Key, bei dem alle Rechte aus sind außer `can_read_status`; ob das für Archive und Katalog genügt, ist beim Bauen mit einem echten Key zu prüfen und in der Anleitung zu dokumentieren.

Verifizierte Endpunkte (Bambuddy 1.4.0):
- `GET /api/v1/archives/?limit=&offset=` → `ArchiveResponse[]`; verwendete Felder: `id`, `print_name` (Fallback `filename`), `filament_used_grams`, `print_time_seconds` (Slicer-Zeit), `filament_type`, `filament_color`, `content_hash`, `created_at`.
- `GET /api/v1/archives/{id}/thumbnail` → Bild; bei aktivem Bambuddy-Login zusätzlich `?token=` aus `POST /api/v1/auth/media-token`. Auf der Instanz des Nutzers ist der Login **aktiv** (`GET /api/v1/auth/status` → `auth_enabled: true`), der Token-Weg ist also Pflicht. Ob `media-token` mit `X-API-Key` funktioniert, ist beim Bauen zu prüfen.
- Wie `filament_type`/`filament_color` eines Archivs zu `type`/`color` bzw. `color_hex` des Katalogs passen (Name vs. Hex-Code), ist beim Bauen an echten Daten zu prüfen; bis dahin wird nur nach `type` gematcht.
- **Vorgehen beim Bauen (bestätigt):** Bambuddy-Teil zuerst gegen nachgestellte Antworten aus `openapi.json` bauen und testen. Danach ein eigener Prüfschritt mit der echten Instanz: Nutzer legt einen Key nur mit `can_read_status` an und trägt ihn selbst in die Einstellungen des laufenden Tools ein; anschließend werden Rechte, Media-Token und Farbzuordnung geprüft und angepasst.
- `GET /api/v1/filament-catalog/` → Filamentliste mit Preisen.

Ablauf:
- In einer Rechnung „Aus Bambuddy“: Liste der archivierten Drucke mit Vorschaubild (neueste zuerst, nachladbar). Bilder werden über das Tool geholt (Proxy mit Cache in `/data`), Handy und API-Key haben nie direkten Kontakt.
- Klick auf Druck: Gibt es ein Produkt mit gleichem `content_hash`, wird es vorgeschlagen und als Position übernommen. Sonst öffnet sich „Neues Produkt“, vorausgefüllt mit Name, Gramm, Druckzeit, passendem Filament (Typ+Farbe → Katalogeintrag, sonst Standard); Nutzer ergänzt Stück pro Platte und bestätigt den Preis.
- Manuelle Zuordnung eines Drucks zu bestehendem Produkt ist immer möglich (z. B. nach neuem Slicen).
- Weichen Gramm/Druckzeit vom Produkt ab, fragt das Tool, ob aktualisiert werden soll.
- Bambuddys eigene Kostenfelder (`cost`, `energy_cost`, `wear_cost`) werden ignoriert.
- Timeouts kurz (wenige Sekunden); ist Bambuddy nicht erreichbar oder nicht konfiguriert, ist der Button ausgeblendet bzw. zeigt einen Hinweis – alles andere funktioniert unverändert.

### 5.12 Datensicherung
- Nächtliche konsistente SQLite-Kopie (Backup-API) nach `/data/backups`, die letzten 14 werden behalten.
- In den Einstellungen „Alles herunterladen“: ZIP mit DB-Kopie, Logo und allen Rechnungs-PDFs.

## 6. Technik (entschieden)

- Python, FastAPI, Jinja2-Templates, htmx; SQLite; WeasyPrint für PDF; ein uvicorn-Prozess.
- UI auf Deutsch, responsiv (Handy zuerst).
- Container läuft als UID/GID 568, schreibt nur nach `/data`; Port im Container frei wählbar, Host-Port 30447.
- GitHub Actions: Tests, dann Build und Push nach `ghcr.io` (`latest` und Versions-Tags).
- Im Repo: Beispiel-YAML für TrueNAS Custom App, Anleitung (Installation, Bambuddy-Key, Reverse Proxy allgemein, Passwort-Reset, Backup). Alle Beispiel- und Testdaten sind erfunden.
- Keine Secrets in Logs (API-Key, IBAN maskieren).

## 7. Dem Builder überlassen

- Konkretes DB-Schema und Migrationsmechanismus.
- CSS-Ansatz und Seitenaufbau im Detail.
- Gestaltung der PDF-Vorlage im Rahmen von 5.10.
- Paging/Caching-Details der Bambuddy-Liste.
- Name und Form des Passwort-Reset-Befehls.
- Testaufbau; Pflicht sind Tests für Preisformel und Rundung, Nummernvergabe (inkl. Jahreswechsel und Parallelität), Unveränderbarkeit finalisierter Rechnungen, Storno inkl. Lagerrückbuchung, Betrieb ohne Bambuddy.
