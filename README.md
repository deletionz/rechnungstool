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
- Optional: Filamentliste und Preise aus Bambuddy; ohne Bambuddy funktioniert alles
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
- **API-Key:** In Bambuddy einen Key mit **ausschließlich der Berechtigung `can_read_status`**
  anlegen. Mehr braucht das Tool nicht. Der Key wird in der Oberfläche und in Logs maskiert.
- **Ohne Bambuddy** (nicht konfiguriert, nicht erreichbar, langsam oder falscher Key) lädt jede
  Seite trotzdem; es gelten die lokal hinterlegte Filamentliste bzw. der Rückfallpreis, und ein
  verständlicher Hinweis erscheint statt eines Fehlers.

## Passwort vergessen

```bash
docker exec -it <container> python -m app.cli reset-password <benutzername>
```

Das setzt das Passwort neu, hebt eine Login-Sperre auf und beendet alle Sitzungen.

## Backup und Aufbewahrung

- **Automatisch:** jede Nacht um **03:00** (Zeitzone aus `TZ`) wird die Datenbank nach
  `/data/backups` gesichert; die letzten **14** Sicherungen bleiben erhalten.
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
