# Rechnungstool – Überarbeitung (Runde 2) – Design

Stand: 2026-12-19 · Status: Entwurf zur Freigabe · Baut auf `2026-12-17-rechnungstool-design.md` auf (gilt weiter, wo hier nichts anderes steht).

## 1. Absicht und Warum

Version 1 läuft auf TrueNAS und rechnet korrekt, wirkt im Test aber wie ein Rohbau: schmale Spalte mitten auf breitem Bildschirm, kleine Schrift, keine Hierarchie, horizontale Scrollleiste, umständliche Bedienung. Zudem fehlt ein Filament-Lager, Platzhalter wie „.“ gehen als Steuernummer durch, Bambuddy-Vorschaubilder bleiben grau und ein Klick auf „Neue Rechnung“ erzeugt leere Entwürfe.

Diese Runde macht das Tool **alltagstauglich und ansehnlich** – am PC und am Handy –, ohne die geprüfte Fachlogik (Nummernvergabe, Festschreiben, Preisformel, Storno) anzufassen.

## 2. Ziele, Nicht-Ziele, Anti-Ziele

**Ziele**
- Neues Erscheinungsbild „Stil C“ mit Seitenleiste, Dunkelmodus, Startseiten-Kacheln, sauberen Tabellen; auf Handy und PC gut nutzbar.
- Neuer Reiter **Filament** als Lager aus dem Bambuddy-Spuleninventar, mit lokaler Pflege als Ersatz.
- Rechnungsentwurf zweispaltig mit **Live-Vorschau**; alles speichert sofort.
- Strenge Prüfung der Pflichtangaben (Steuernummer, USt-IdNr., IBAN u. a.).
- Live-Suche statt Such-Buttons.
- Bambuddy-Import mit echten Vorschaubildern und gleichmäßigem Raster.
- Keine ungewollten leeren Entwürfe mehr.

**Nicht-Ziele**
- Keine Änderung an Nummernvergabe, Finalisieren, Storno, Unveränderbarkeit, Preisformel (Spec v1 §5.7, §5.9).
- Kein Schreiben nach Bambuddy (das Tool liest nur).
- Kein Abbuchen von Filament-Bestand durch das Tool (Bambuddy zählt den Verbrauch selbst).
- Keine SPA / kein Frontend-Framework, kein Node-Build-Schritt.

**Anti-Ziele**
- Violette Verläufe, Glas-/Blur-Effekte, „typisch KI“-Optik.
- Live-Vorschau zeigt etwas anderes als das spätere PDF.
- Eine bestehende Garantie aus v1 (keine doppelte Nummer, unveränderbare Rechnung, Live-Preis = Rechnungspreis, ohne Bambuddy nutzbar und schnell) wird schwächer.
- Externe Ressourcen (CDN, Webfonts, Icon-Server) – das Tool muss ohne Internet laufen.
- Horizontales Scrollen der ganzen Seite auf Handy oder PC.

## 3. Rahmenbedingungen

- Alles aus Spec v1 §3 gilt weiter (ein Container, SQLite unter `/data`, UID 568, Port 8000/30447, Image `ghcr.io/deletionz/rechnungstool`, keine persönlichen Daten im Repo).
- Bestehende Daten in `/data` müssen nach dem Update weiter funktionieren (Alembic-Migration für neue Tabellen/Spalten; vorher `naming_convention` für Constraints einführen, siehe v1-Review).
- Bambuddy 1.4.0, API wie verifiziert; Spuleninventar: `GET /api/v1/inventory/spools` (Felder u. a. `id, material, subtype, brand, color_name, rgba, label_weight, weight_used, cost_per_kg, archived_at`; `include_archived=true` für archivierte Spulen). Welche Key-Rechte das Inventar braucht, ist offen → beim Bauen mit dem echten Key prüfen (siehe §8).
- Medien-Token laut Doku: `POST /api/v1/auth/media-token` → `{"token": "..."}`, 60 Minuten gültig; Thumbnail-Route gibt 404 für Archive, die der Key nicht lesen darf.
- `.superpowers/` gehört in `.gitignore`.

## 4. Ansätze

| | Ansatz | Abwägung |
|---|---|---|
| **A (gewählt)** | Bestehende Technik behalten (Jinja2 + htmx), eigenes kleines CSS mit Farbvariablen (dunkel/hell), neues Grundlayout, Seiten umstellen; Live-Vorschau rendert dieselbe Vorlage wie das PDF | Kein neuer Build-Schritt, Fachlogik und 450 Tests bleiben; Vorschau = PDF per Konstruktion |
| B | CSS-Framework (Tailwind/Bootstrap) | Tailwind braucht Node-Build, Bootstrap sieht nach Baukasten aus; für ~12 Seiten nicht lohnend |
| C | Oberfläche als SPA neu (z. B. React) | Verwirft erprobte Seitenlogik, zweite Technik, öffnet Risiko für Rechnungsfehler |

Gewählt: **A** (Entscheidung des Planers; der Nutzer hat die Technik überlassen und nicht widersprochen).

## 5. Entscheidungen im Detail

### 5.1 Erscheinungsbild (Nutzer: Stil C)
- **Farben Dunkel** (aus dem gewählten Entwurf): Hintergrund `#131821`, Seitenleiste `#18202b`, Flächen/Kacheln `#1a2230`, Linien `#26303d`/`#1f2733`, Text `#dfe5ee`, gedämpfter Text `#a9b4c3`, Akzent Blau `#3f7fb5` (Buttons) / `#8fc1e8` (aktive Navigation, Links), Salbei `#9fd1b0` (positiv/Gewinn/offen), Warnrot gedämpft `#eda4a4` (überfällig/Fehler).
- **Hell** (Vorschlag): gleiche Akzente auf hellem Grund (z. B. `#f6f7f9` Hintergrund, `#ffffff` Flächen, `#1b2430` Text); Kontraste mindestens WCAG AA.
- **Modus:** folgt `prefers-color-scheme`, Umschalter in der Seitenleiste (Hell/Dunkel/System), Wahl im Browser gespeichert (Cookie, damit die Seite ohne Flackern rendert).
- **Layout:** Seitenleiste links (Start, Rechnungen, Kunden, Artikel, Filament, Zubehör, Einstellungen, Abmelden) mit Strich-Icons; Inhalt nutzt die verfügbare Breite (sinnvolle Maximalbreite für Text/Formulare, Tabellen breit). Seitentitel mit Hauptaktion rechts oben.
- **Startseite:** Kacheln „Offen“ (Anzahl · Summe), „Überfällig“, „Entwürfe“, „Filament knapp“, „Zubehör knapp“; darunter letzte Rechnungen als Tabelle.
- **Tabellen:** Kopfzeile gedämpft, Zahlen rechtsbündig mit Ziffern gleicher Breite, Status als Pillen (offen = Salbei, überfällig = Rot, bezahlt = grau, storniert = durchgestrichen/grau, Entwurf = Blau).
- **Typografie:** Systemschrift (keine Webfonts), Grundgröße 15–16 px, klare Größenstufen für Titel/Abschnitte.
- **Icons:** einfache Strich-Icons als Inline-SVG bzw. lokale SVG-Datei im Repo (freie Lizenz, z. B. Lucide/MIT – Lizenzhinweis im Repo), kein Icon-Font, kein CDN.
- **Handy (< 768 px):** Seitenleiste klappt zu Menü-Button in einer Kopfleiste; Tabellen werden zu Karten (eine Karte pro Zeile); Eingaben in voller Breite; Tippziele ≥ 44 px; keine horizontale Scrollleiste.
- **Verboten:** violette Verläufe, Glas/Blur, Neon-Schatten.

**Nachtrag: Farbwelt Bambuddy (Nutzerwunsch nach Runde 2, ersetzt die Stil-C-Farben oben)**
- Dunkel (Hauptdesign): Hintergrund `#181c20`, Seitenleiste/innere Flächen `#1e2328`, Karten `#262c32`, Linien/Zweitbuttons `#363e46`, Eingabe-Rand `#434c56`, Text `#f0f4f8`, gedämpft `#9aa5b1` (5,6:1 auf Karte).
- Akzente: Bambu-Grün `#00ae42` (Marke, aktive Navigation, Füllstand), Buttons Blau `#2f6fdb` (Bambuddy-Blau `#3b82f6` abgedunkelt: Weiß 4,75:1), Links `#60a5fa`, Rot `#f87171` (Text) / `#dc2626` (Fläche), Bernstein `#facc15`.
- Chips/Pillen: Statusfarbe als Text auf ca. 12–20 % getönter Fläche (offen = Blau, überfällig = Rot, bezahlt = Grün, knapp/Preise weichen ab = Bernstein, Entwurf/lokal/storniert = neutral, storniert durchgestrichen); alle Paare ≥ 4,5:1.
- Hell: Hintergrund `#f4f6f8`, Flächen `#ffffff`, Linien `#d6dce2`, Text `#1a1f24`, gedämpft `#5b6670`; Grün `#00752c`, Blau `#1d4ed8`, Rot `#b91c1c`, Bernstein `#854d0e` (für AA abgedunkelt), Buttons `#2f6fdb`.
- Formen: Eingaben/Buttons 7 px Radius, Karten 11 px, Pillen rund; Abschnittslabels in Karten klein, gesperrt, Großbuchstaben, mit dünner Linie; innere Felder (Kennzahlen, Positionen, Vorschau) als dunklere Fläche. Weiterhin Systemschrift, keine Verläufe, kein Glas, Schatten nur neutral schwarz.

### 5.2 Filament-Lager (Nutzer)
- Neuer Reiter **Filament** ersetzt die lokale Filamentliste in den Einstellungen.
- **Mit Bambuddy:** Quelle ist das **Spuleninventar** (`/inventory/spools`, inkl. archivierter Spulen für Preise). Der Filament-Katalog von Bambuddy wird nicht mehr verwendet.
- **Sorte** = Hersteller + Material (+ Subtyp, z. B. „PLA Basic“) + Farbe (Farbname, sonst RGBA). Spulen werden je Sorte zusammengefasst. Anzeige je Sorte: Hersteller, Material, Farbe (mit Farbpunkt aus RGBA), Anzahl Spulen (nicht archiviert), Restmenge in g (Σ `label_weight − weight_used` der aktiven Spulen), **Preis pro kg**.
- **Preis einer Sorte = UVP** (Nutzer). Der Nutzer trägt den UVP an jeder Spule ein. Weichen die Preise der Spulen einer Sorte ab → **höchster Preis** gilt, Hinweis „Preise der Spulen weichen ab“ an der Sorte (Entscheidung des Planers, vom Nutzer bestätigt). Spulen ohne Preis werden für den Preis ignoriert; hat keine Spule einen Preis → Sorte ohne Preis (nicht wählbar für Druckprodukte, Hinweis).
- **Leere/archivierte Spulen** liefern weiter den Preis; eine aufgebrauchte Sorte bleibt wählbar (Restmenge 0).
- **„Filament knapp“:** Sorte mit Restmenge unter einer Schwelle (Einstellung, Standard 250 g) → Kachel auf der Startseite und Markierung im Reiter (Vorschlag des Planers).
- **Abgleich:** beim Öffnen des Reiters und bei Bedarf (Button „Mit Bambuddy abgleichen“); das Tool speichert die zusammengefasste Liste (Sorten mit Preis, Bestand, Stand-Zeitpunkt) in der eigenen DB. Fällt Bambuddy aus, gilt die letzte Kopie (mit Hinweis „Stand: …“). Die 60-s-Ausfallpause aus v1 gilt auch hier.
- **Ohne Bambuddy:** Im selben Reiter Sorten von Hand anlegen/ändern/löschen (Hersteller, Material, Farbe, Preis/kg, optional Restmenge). Bestehende lokale Filamente aus v1 werden per Migration übernommen.
- **Artikel** wählen eine **Sorte** (nicht eine Spule). Der Preis kommt live aus der Sorte (wie bisher: Entwürfe rechnen live, Finalisieren friert ein; Rückfallwert am Artikel bleibt).
- **Bambuddy-Import:** Vorauswahl der Sorte über Material/Typ und Farbe des Drucks (`filament_type`, `filament_color`) gegen Sorten; sonst keine Vorauswahl.
- Bestehende Artikel, die auf Bambuddy-Katalogeinträge verweisen, behalten ihren Rückfallpreis; beim nächsten Bearbeiten wählt der Nutzer eine Sorte (Hinweis am Artikel „Filament neu zuordnen“).

### 5.3 Rechnungsentwurf (Nutzer: zwei Spalten, Live-Vorschau)
- Links: Kopf (Kunde mit Live-Suche, Lieferdatum, Zahlungsziel, Versandart + Betrag), Positionen (bearbeiten wie bisher, Überschreibungen aufklappbar), Hinzufügen (Artikel mit Live-Suche, „Aus Bambuddy“, freie Position), Summe, Gewinn (nur UI), „Finalisieren …“.
- Rechts: **Live-Vorschau** des Rechnungsblatts; erzeugt mit **derselben Vorlage** wie das PDF (`pdf/invoice.html` über `render_invoice_html`) aus einem vorläufigen Dokument (Nummer „wird beim Finalisieren vergeben“, Rechnungsdatum = heute). Darstellung als skaliertes A4-Blatt (z. B. `iframe srcdoc` oder eingebettetes HTML mit Scope); aktualisiert sich nach jeder Speicherung.
- Alles speichert sofort (Autospeichern aus v1 bleibt, ohne Formular-Austausch). Kein „Kopfdaten speichern“-Button mehr sichtbar (Fallback ohne JavaScript bleibt technisch erhalten).
- **Handy:** Reiter „Bearbeiten“ / „Vorschau“ oben; Summe + „Finalisieren“ als feste Leiste unten.
- **Neue Rechnung:** Klick öffnet einen leeren Entwurf **ohne** DB-Eintrag (`/rechnungen/neu` als GET-Seite). Der Entwurf wird beim ersten Speichern angelegt (Kunde gewählt oder erste Position). Bestehende leere Entwürfe (ohne Kunde, ohne Positionen) werden einmalig per Migration bzw. beim Start entfernt (nur Entwürfe, nie finalisierte Rechnungen).

### 5.4 Prüfungen (Vorschläge des Planers, vom Nutzer angenommen)
Gelten in Ersteinrichtung und Einstellungen; vor dem Finalisieren werden die gespeicherten Firmendaten erneut geprüft (Finalisieren verweigert mit Hinweis auf die Einstellungen).
- **Steuernummer:** nach Entfernen von Leerzeichen, `/` und `-` 10–13 Ziffern.
- **USt-IdNr.:** `DE` + 9 Ziffern (Leerzeichen erlaubt).
- Mindestens eins von beiden (wie v1).
- **IBAN:** Ländercode + Prüfziffern + Länge passend zum Land (mind. DE 22), **Prüfsumme mod 97**; Anzeige gruppiert.
- **BIC:** optional; wenn angegeben, 8 oder 11 Zeichen im BIC-Format.
- **E-Mail:** echtes Format (`name@domain.tld`); Telefon optional, wenn angegeben mindestens 6 Ziffern (Leerzeichen, `+`, `/`, `-` erlaubt).
- **Pflicht-Textfelder** (Firmenname/Name, Straße, Ort): müssen mindestens einen Buchstaben oder eine Ziffer enthalten, „.“ allein ist ungültig. **PLZ:** bei Land Deutschland 5 Ziffern.
- Dieselben Regeln (Adresse, PLZ, E-Mail) für Kunden.

### 5.5 Suche
- Kunden-, Artikel-, Rechnungs-, Zubehör- und Filamentliste filtern **live beim Tippen** (htmx, Verzögerung ~250 ms), ohne Button. Suche ignoriert Groß-/Kleinschreibung inkl. Umlaute (Filtern in Python oder eigene SQLite-Funktion; v1 nutzte ASCII-only `lower()`).
- Im Entwurf: Live-Suche beim Hinzufügen von Artikeln und bei der Kundenauswahl.

### 5.6 Bambuddy-Import
- Kacheln in gleichmäßigem Raster (feste Bildfläche, Titel max. 2 Zeilen, Werte Gramm/Druckzeit darunter, Button unten bündig).
- Vorschaubilder: Ursache der grauen Platzhalter mit echtem Key klären (Key-Rechte vs. Token-Weg) und beheben; solange kein Bild kommt, ein neutraler Platzhalter im Stil (kein kaputtes Bild-Icon).

### 5.7 Klarstellungen nach Builder-Check (Entscheidungen des Planers)
1. **Schlüssel einer Sorte:** normalisierter Text `hersteller|material|subtyp|farbe` (klein geschrieben, Leerraum zusammengefasst; Farbe = `color_name`, nur wenn leer `rgba`). Artikel speichern diesen Schlüssel. Verschwindet eine Sorte aus Bambuddy, bleibt sie mit letztem Preis erhalten, markiert „nicht mehr in Bambuddy“, weiter wählbar; Nutzer kann sie im Reiter entfernen, wenn kein Artikel sie nutzt.
2. **Lokal + Bambuddy gleichzeitig:** Lokale Sorten sind immer erlaubt und erscheinen neben den Bambuddy-Sorten (Kennzeichen „lokal“). Gleicher Schlüssel → die Bambuddy-Sorte gilt, die lokale wird als „überschrieben“ angezeigt. Migrierte v1-Filamente werden lokale Sorten (Hersteller leer, Material = bisheriger Name).
3. **Preis beim Finalisieren:** wie v1 — Live-Preis der Sorte, Rückfallwert am Artikel wird bei jeder Preisermittlung aktualisiert; Sorte ohne Preis und kein Rückfallwert → Position hat ein Problem, Finalisieren blockiert (bestehender Mechanismus).
4. **Neue Rechnung:** `GET /rechnungen/neu` zeigt leeren Entwurf ohne DB-Zeile. Erstes Speichern = Kunde gewählt **oder** erste Position hinzugefügt → Entwurf wird angelegt, Antwort leitet auf `/rechnungen/<id>` (HX-Redirect bzw. 303). Andere Kopffelder allein legen nichts an. Einmaliges Aufräumen: Entwürfe **ohne Kunde und ohne Positionen** werden gelöscht (nur Status `draft`).
5. **Strenge Prüfung vs. Altdaten:** Firmendaten werden beim Finalisieren geprüft → bei ungültigen Altdaten (z. B. „.“) blockiert das Finalisieren mit Link zu den Einstellungen; der Nutzer korrigiert einmal. Kundendaten werden beim Speichern streng geprüft; alte ungültige Kunden bleiben nutzbar, zeigen aber einen Hinweis (kein Block). PLZ-Regel nur für Land Deutschland; andere Länder: nur „nicht leer“.
6. **Live-Vorschau:** vorläufiges Dokument im Speicher (nicht gespeichert), Preise über den normalen Live-Pfad (`draft_totals`, kein Lock), gerendert mit `render_invoice_html`, angezeigt in `iframe srcdoc` (PDF-Optik bleibt hell, App-Theme dringt nicht ein).
7. **Theme-Umschalter:** kleines Inline-Skript setzt ein Cookie; Server rendert `data-theme` am `<html>` (kein Flackern). Es gibt derzeit keine CSP, die Inline-Skripte blockiert.
8. **Spuleninventar nicht lesbar** (Key-Rechte o. ä.): Hinweis im Filament-Reiter mit konkretem Grund, letzte gespeicherte Kopie und lokale Sorten gelten weiter. Kein Rückgriff auf den Bambuddy-Katalog.

## 6. Technik (entschieden)
- Jinja2 + htmx 2.0.4 wie bisher; ein CSS-File mit Variablen (dunkel/hell), keine externen Ressourcen.
- Neue Tabelle(n) für Filament-Sorten (Quelle bambuddy/lokal, Schlüssel der Sorte, Anzeige-Felder, Preis/kg, Restmenge, Stand-Zeitpunkt, Hinweis-Flag) – Schema dem Builder überlassen; Migration übernimmt `local_filaments`.
- `BambuddyClient` erhält `list_spools(include_archived=True)`; Katalog-Funktionen entfallen oder bleiben ungenutzt.
- Tests: bestehende Suite bleibt grün; neue Tests für Sorten-Bildung (Gruppierung, höchster Preis, Hinweis, Restmenge, archivierte Spulen), Prüfregeln (gültig/ungültig je Feld inkl. „.“ und IBAN-Prüfsumme), „Neue Rechnung“ ohne DB-Eintrag, Vorschau = PDF-HTML, Live-Suche mit Umlauten, Migration.
- Visuelle Prüfung: Screenshots jeder Hauptseite in 375 px und 1280 px Breite, dunkel und hell, im eingebauten Browser; Ergebnis dem Nutzer zeigen.

## 7. Dem Builder überlassen
- Konkretes DB-Schema der Sorten, Name der Routen (deutsche URLs wie bisher, z. B. `/filament`).
- CSS-Aufbau, genaue Abstände, Icon-Auswahl (freie Lizenz).
- Wie die Vorschau skaliert wird (iframe srcdoc oder Scoped-HTML), solange sie dieselbe Vorlage nutzt.
- Reihenfolge der Umstellung der Seiten.

## 8. Mit dem Nutzer beim Bauen zu prüfen
- Echter Bambuddy-Key (Nutzer trägt ihn selbst ein): Darf er `/inventory/spools`, Archive und Thumbnails lesen? Welche Rechte sind nötig? Ergebnis in README.
- Wie sehen `material`/`subtype`/`color_name`/`rgba` an echten Spulen aus (für die Sorten-Bildung und den Import-Abgleich)?
