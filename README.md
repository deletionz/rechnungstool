# Rechnungstool

Selbst gehostetes Rechnungstool für Kleinunternehmer nach **§ 19 UStG** (keine Umsatzsteuer) mit
3D-Druck-Kalkulation, Zubehörlager, unveränderbaren PDF-Rechnungen und optionaler
Bambuddy-Anbindung. Ein Docker-Container, SQLite, alle Daten unter `/data`.

> **Hinweis:** Das Tool ist ausschließlich für Kleinunternehmer nach § 19 UStG gedacht und ersetzt
> **keine Steuerberatung**. Prüfe Rechnungsinhalte und Aufbewahrung bei Bedarf mit deiner
> Steuerberatung bzw. dem Finanzamt.

## Funktionen

- Kunden, Artikel und Zubehör (mit Lagerbestand) verwalten
- Preiskalkulation für 3D-Druck (Filament, Druckzeit, Stundensatz, Verbrauchsmaterial)
- Rechnungen als Entwurf anlegen, finalisieren, als bezahlt markieren, stornieren
- Nummernkreis `JJJJ-NNN`, Neustart je Jahr; Hinweistext nach § 19 UStG auf jeder Rechnung
- Beim Finalisieren wird einmalig ein PDF erzeugt; die Rechnung ist danach unveränderbar
- Reiter **Filament**: Spuleninventar aus Bambuddy (Spulen, Rest in Gramm, Füllstandsbalken) plus
  eigene lokale Sorten. Der Preis je Sorte (UVP) ist der **höchste Spulenpreis** der Sorte; „knapp“
  markiert Sorten mit weniger Rest als die Schwelle unter *Einstellungen > Kalkulation*
- Strengere Prüfungen von Firmen-, Bank- und Kundendaten (IBAN-Prüfziffer, Steuernummer/USt-IdNr.,
  Platzhalter wie „.“ werden abgelehnt); beim Finalisieren werden die Firmendaten erneut geprüft
- Live-Vorschau des Rechnungspreises beim Bearbeiten, Farbschema-Umschalter (hell/dunkel/System)
- Optional: Bambuddy-Anbindung (Druckarchiv, Spuleninventar); ohne Bambuddy funktioniert alles
- Handy zuerst (responsive), deutsche Zahleneingaben (`0,41`, `1.234,50`)
- Nächtliche Datenbanksicherung, Export als ZIP

## Installation als TrueNAS Custom App

1. **Dataset anlegen**, z. B. `POOL/apps/rechnungstool`.
2. **Besitzer setzen:** Dataset > Permissions > Benutzer **568**, Gruppe **568** (Rechte
   lesen/schreiben/ausführen für den Besitzer). Der Container läuft als UID/GID 568 und beendet
   sich mit einer Fehlermeldung, wenn `/data` nicht beschreibbar ist.
3. **Custom App per YAML** (Apps > Discover Apps > Custom App > Install via YAML), den Pfad
   anpassen. Die Vorlage liegt in [`deploy/truenas-app.yaml`](deploy/truenas-app.yaml):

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

4. App starten und `http://<truenas-ip>:30447` öffnen.

Das Image wird für `linux/amd64` gebaut. Falls TrueNAS das Image nicht laden darf, muss das Paket
auf GitHub (Package settings) auf „public“ stehen.

## Ersteinrichtung

Beim ersten Aufruf öffnet sich der Einrichtungsassistent: Benutzername und Passwort (mindestens
10 Zeichen), Firmen- und Bankdaten, Startnummer, Stundensatz und Verbrauchsmaterial. Danach kann
alles unter *Einstellungen* geändert werden. Rechnungen, die bereits finalisiert sind, behalten
ihre damaligen Firmen- und Kundendaten (Snapshot).

## Reverse Proxy (Subdomain)

Für Zugriff von außen einen Reverse Proxy mit TLS davorstellen (z. B. Nginx Proxy Manager,
Traefik, Caddy) und die App **per Subdomain** betreiben, z. B. `rechnung.example.org`
(**kein Unterpfad** wie `/rechnung`, das wird nicht unterstützt).

- Der Reverse Proxy muss `X-Forwarded-For` und `X-Forwarded-Proto` setzen. Die App vertraut diesen
  Headern.
- **Den Container nicht direkt ins Internet stellen** (kein Portforwarding auf 30447): Ohne
  Proxy könnten Clients diese Header fälschen. Nur der Reverse Proxy darf den Port erreichen.
- Für Zugriff nur im Heimnetz reicht `http://<truenas-ip>:30447`.

## Bambuddy (optional)

Unter *Einstellungen > Bambuddy* die URL und einen API-Key eintragen.

- **URL-Format:** Basisadresse deiner Bambuddy-Instanz, z. B. `http://192.168.1.50:8000`
  (ohne `/api/v1`, das hängt das Tool selbst an). Zeitlimit je Anfrage: 5 Sekunden.
- **API-Key:** In Bambuddy einen **nur lesenden** Key anlegen (keine Schreib- oder Steuerrechte).
  Das Tool liest Druckarchiv und Spuleninventar. Die Berechtigung `can_read_status` reicht für das
  Spuleninventar eventuell **nicht**: Zeigt der Reiter *Filament* „Der API-Key darf das
  Spuleninventar nicht lesen“, in Bambuddy dem Key zusätzlich Leserechte für das Inventar geben.
  Die genau nötigen Rechte werden noch mit einem echten Key bestätigt. Der Key wird in der
  Oberfläche und in Logs maskiert.
- **Ohne Bambuddy** (nicht konfiguriert, nicht erreichbar, langsam oder falscher Key) lädt jede
  Seite trotzdem; es gelten die zuletzt gespeicherten bzw. lokalen Filament-Sorten und der
  Rückfallpreis, und ein verständlicher Hinweis erscheint statt eines Fehlers.

## Filament

Der Reiter **Filament** zeigt die Sorten aus dem Bambuddy-Spuleninventar (nicht editierbar, Bambuddy
ist die Quelle; Abgleich automatisch und per Knopf) und **lokale Sorten**, die du selbst anlegst
(Hersteller, Material, Farbe, Preis je kg, Rest in Gramm). Artikel verweisen auf eine Sorte und
übernehmen deren Preis. Ist eine Sorte in Bambuddy und lokal vorhanden, gewinnt Bambuddy. Sorten, die
in Artikeln benutzt werden, lassen sich nicht löschen. Die Schwelle für „knapp“ stellst du unter
*Einstellungen > Kalkulation* ein. Der Füllstandsbalken ist nur eine Näherung bei 1-kg-Spulen.

## Update von Version 1

1. **Vorher einen TrueNAS-Snapshot des Datasets anlegen.** Zusätzlich legt das Tool beim Start
   automatisch eine Kopie der Datenbank unter `/data/backups/vor-update-<Zeitstempel>-<Revision>.sqlite3`
   an, bevor es migriert (die nächtliche Bereinigung löscht diese Dateien nicht).
2. Neues Image starten; die Migration läuft automatisch. Danach prüfen:
   - Lokale Filamente, deren Namen sich nur in Groß-/Kleinschreibung oder Leerzeichen
     unterscheiden, werden zu **einer** Sorte zusammengeführt, mit dem **ältesten** Preis. Bitte die
     Preise der betroffenen Artikel prüfen.
   - Artikel, die den Bambuddy-Katalog benutzt haben, zeigen **„Filament neu zuordnen“** und behalten
     ihren alten Preis, bis ein Filament neu zugeordnet wird.
   - Platzhalter-Firmendaten wie „.“ (auch bei Inhaber, Kontoinhaber, Bankname) **blockieren das
     Finalisieren**, bis sie unter *Einstellungen* korrigiert sind. Die Bestätigungsseite weist
     sofort darauf hin.
   - Leere Entwürfe (ohne Kunde und Positionen) werden einmalig beim Start entfernt.

## Update auf Runde 3

- **Datenbank:** Die Migration (0004) läuft beim Start automatisch, vorher wird wie bei Runde 2 eine Sicherung (`vor-update-*.sqlite3`) angelegt. Jeder bestehende Druckartikel bekommt eine Filamentzeile mit seinem bisherigen Filament und Gewicht; fertige Rechnungen bleiben unberührt.
- **Mehrfarbdruck:** Ein Artikel kann mehrere Filament-Sorten mit je eigenem Gewicht haben („Weitere Farbe hinzufügen“). Die Materialkosten sind die Summe aus Gramm/1000 × Preis je kg jeder Sorte.
- **Bambuddy-Import:** Die Filamente werden aus dem 3MF-Archiv gelesen. Eine Sorte wird nur vorgewählt, wenn genau eine Lagersorte zu Material, Farbe (und Hersteller, falls bekannt) passt – sonst steht dort „bitte wählen“.
- **Vorschaubilder:** Zuerst wird der API-Key allein verwendet, nur bei 401/403 ein Media-Token. Fehlt das Bild, steht der Grund im Platzhalter (z. B. „Key darf Bilder nicht lesen“: dann dem Key in Bambuddy das Lesen von Archiven erlauben).
- **Archivseite:** Archive sind nach Modell (gleicher Name) gruppiert; fehlgeschlagene und doppelte werden ausgeblendet, „Alle anzeigen“ zeigt alles.

## Passwort vergessen

```bash
docker exec -it <container> python -m app.cli reset-password <benutzername>
```

Das setzt das Passwort neu, hebt eine Login-Sperre auf und beendet alle Sitzungen.

## Backup und Aufbewahrung

- **Automatisch:** jede Nacht um **03:00** (Zeitzone aus `TZ`) wird die Datenbank nach
  `/data/backups` gesichert; die letzten **14** Sicherungen bleiben erhalten. Dateien
  `vor-update-*.sqlite3` (vor einer Migration) werden nie automatisch gelöscht.
- **Zusätzlich empfohlen:** regelmäßige **TrueNAS-Snapshots** des Datasets (enthalten auch die
  PDFs unter `/data/invoices`) und eine Replikation auf ein zweites System. Ein Backup im selben
  Dataset schützt nicht vor Plattendefekt.
- **Export:** In den Einstellungen gibt es einen **Export als ZIP** (Datenbank und PDFs).
- **Aufbewahrungspflicht:** Rechnungen müssen **8 Jahre** aufbewahrt werden. Lösche
  `/data/invoices` und die Datenbank nicht vorher.

### Absturz beim Finalisieren

Das PDF wird geschrieben, bevor die Rechnung gespeichert wird. Stürzt der Container genau dazwischen
ab, bleibt eine verwaiste PDF-Datei unter `/data/invoices` liegen und die zugehörige Nummer ist
**blockiert**, bis diese Datei geprüft und entfernt wird. Das ist bewusst so, damit nie eine
Rechnungsnummer doppelt vergeben wird. Datei ansehen, ggf. löschen, dann erneut finalisieren.

## Entwicklung

```bash
python -m venv .venv
.venv/Scripts/pip install -c requirements.lock -e ".[dev]"   # Linux/macOS: .venv/bin/pip
.venv/Scripts/python -m pytest
```

- Für die PDF-Tests braucht WeasyPrint Pango (unter Linux: `libpango-1.0-0 libpangoft2-1.0-0
  libharfbuzz0b fonts-dejavu-core`). Lokal werden sie übersprungen, wenn Pango fehlt; in CI
  (`CI` gesetzt) schlagen sie dann fehl.
- `requirements.lock` pinnt die Laufzeit-Abhängigkeiten für reproduzierbare Image-Builds;
  `pyproject.toml` behält die losen Bereiche.
- Image lokal bauen: `docker build -t rechnungstool:dev .`
- Konfiguration über Umgebungsvariablen: `DATA_DIR` (Standard `/data`), `TZ`
  (Standard `Europe/Berlin`), `RECHNUNGSTOOL_DISABLE_SCHEDULER=1` schaltet das nächtliche Backup ab.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
