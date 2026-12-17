# MailSync

Web-App zum Migrieren und Synchronisieren von IMAP-Postfächern, mit Jobs, die nach Zeitplan laufen.

## Modi
| Modus | Verhalten |
|---|---|
| **Migration** (A → B) | Kopiert fehlende Mails samt Markierungen und Datum. Löscht nie etwas. Mehrfach ausführbar, ohne Duplikate. |
| **Spiegeln** (A → B) | B wird eine exakte Kopie von A: kopieren, verschieben, Markierungen und **Löschen auf B**. |
| **Zwei-Wege-Sync** (A ↔ B) | Neue, gelöschte und verschobene Mails sowie Markierungen (gelesen, beantwortet, markiert, Entwurf) werden in beide Richtungen übertragen, egal auf welcher Seite die Änderung passiert. Auch Ordner werden angelegt und gelöscht. |

Mails werden über ihre `Message-ID` zugeordnet. Spezialordner (Gesendet, Papierkorb, Entwürfe, Spam, Archiv) werden über SPECIAL-USE bzw. über ihren Namen aufeinander abgebildet, also z. B. `Sent` ↔ `Gesendete Elemente`.

**Schutz vor Datenverlust:** Würde ein Lauf mehr als 50 % (und mehr als 20) der Mails löschen, bricht er ab und hat den Status „blockiert“. Das kann z. B. passieren, wenn ein Server leer antwortet oder ein falsches Konto eingetragen ist. Wenn die Löschung gewollt ist, „Löschungen einmalig erlauben“ klicken. Schlägt eine Aktion fehl, wird sie im nächsten Lauf wiederholt und nie als Löschung gewertet.

Beim ersten Zwei-Wege-Lauf werden beide Postfächer zusammengeführt, dabei wird nichts gelöscht. Gibt es einen Konflikt (dieselbe Mail ist auf beiden Seiten in verschiedenen Ordnern), gewinnt A.

## Installation
Fertiges Image von `ghcr.io/cliworks-dev/mailsync`. Updates kommen automatisch über den mitgelieferten Watchtower-Container (alle 5 Minuten geprüft, nie während eines laufenden Syncs).
```bash
mkdir mailsync && cd mailsync
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/cliworks-dev/mailsync/main/docker-compose.portainer.yml
echo "ADMIN_PASSWORD=$(openssl rand -base64 18)" > .env && cat .env
docker compose up -d
```
In Portainer stattdessen den Inhalt von [`docker-compose.portainer.yml`](docker-compose.portainer.yml) als Stack einfügen und `ADMIN_PASSWORD` unter „Environment variables“ setzen.

Dann http://localhost:8000 öffnen und als `admin` anmelden. Den Ordner bzw. das Volume `mailsync-data` sichern: Darin liegen die Datenbank und `secret.key`, ohne den die gespeicherten Passwörter nicht mehr lesbar sind.

Selbst bauen statt Image ziehen: Repo klonen, `cp .env.example .env`, `docker compose up -d --build`.

1. Unter **Konten** beide Postfächer anlegen (IMAP-Server, Port, SSL/STARTTLS, Benutzer, Passwort bzw. App-Passwort bei Gmail/Outlook) und „Testen“ klicken.
2. Unter **Jobs** einen Job anlegen. Zeitplan: manuell, alle N Minuten (für Zwei-Wege-Sync z. B. `1`) oder ein Cron-Ausdruck (`0 3 * * *` = täglich um 3 Uhr).
3. Unter **Verlauf** sieht man jeden Lauf mit Zählern und Log.

Ordnerfilter: kommagetrennte Muster, z. B. `INBOX, Projekte/*` oder Ausschlüsse wie `\Junk, \Trash`. Ein Muster, das auf den Ordnernamen einer Seite passt, gilt für beide Seiten (`Sent*` schließt also auch `Gesendete Elemente` aus).

Wird bei einem Konto Server, Port oder Benutzer geändert, wird der Sync-Status aller Jobs mit diesem Konto zurückgesetzt. Der nächste Lauf führt dann wieder zusammen, statt zu löschen.

## Import von Dateien
Unter **Import** lassen sich Mail-Dateien in ein Konto übernehmen, die Ordnerstruktur landet unterhalb eines Zielordners (Standard `Import`):
- **Outlook:** `.pst` (auch `.ost`) direkt hochladen. Umgewandelt wird mit `readpst` (im Image enthalten), nur Mails, keine Kontakte oder Termine.
- **Outlook für Mac:** `.olm` (*Datei → Exportieren…*) direkt hochladen. Mails samt Anhängen und Gelesen-Status, keine Kontakte oder Termine.
- **Apple Mail** (auch POP-Konten): Postfächer markieren, *Postfach → Postfach exportieren…*, den Export im Finder komprimieren und die `.zip` hochladen. Ein ZIP der Ordner aus `~/Library/Mail` (`.emlx`) geht auch, aber `.partial.emlx` (Anhänge getrennt gespeichert) werden übersprungen.
- **Sonstige:** `.mbox`, Thunderbird-Ordner, `.eml`, einzeln oder als `.zip`.

Der Import läuft wie ein Job im Verlauf (Fortschritt, Protokoll, Benachrichtigung) und wartet, falls gerade ein Sync auf dem Konto läuft. Mails, die im Zielordner schon liegen (gleiche Message-ID), werden übersprungen, ein erneuter Import ist also gefahrlos. Gelesen/beantwortet/markiert wird übernommen, wo die Datei es enthält (mbox-Status, Thunderbird, `.emlx`); sonst werden Mails als gelesen importiert. Die hochgeladenen Dateien werden danach gelöscht.

Achtung: Ist das Zielkonto Ziel eines **Spiegeln**-Jobs, löscht dessen nächster Lauf die importierten Mails wieder. Den Zielordner dort ausschließen oder ein anderes Konto wählen.

Jeder Lauf (Import und Sync) lässt sich auf seiner Seite im Verlauf **pausieren**, **fortsetzen** und **beenden**; das greift zwischen zwei Mails, Übertragenes bleibt erhalten. Ein fehlgeschlagener oder beendeter Lauf lässt sich mit **Neu starten** wiederholen, beim Import mit denselben Dateien und Einstellungen. Bereits Importiertes wird dabei übersprungen. Hochgeladene Dateien werden dafür aufgehoben, bis ein Import mit ihnen erfolgreich war (höchstens 7 Tage).

**Große Dateien** (z. B. eine 14-GB-`.olm`) nicht hochladen, sondern auf dem Host in den Import-Ordner legen (Standard `/srv/mailsync/import`, änderbar über `IMPORT_PATH` im Stack). Er ist schreibgeschützt nach `/import` eingebunden, die Dateien erscheinen auf der Import-Seite zur Auswahl und werden ohne Kopie gelesen; `.olm` auch ohne Entpacken. Ordner (z. B. ein entpackter Apple-Mail-Export) gehen ebenfalls. Danach kann die Datei aus dem Ordner gelöscht werden.

Für Browser-Uploads braucht ein Reverse Proxy ein passendes Upload-Limit (z. B. `client_max_body_size 0;` bei nginx).

## Konfiguration (Umgebungsvariablen)
| Variable | Bedeutung |
|---|---|
| `ADMIN_PASSWORD` | Pflicht. Passwort für die Weboberfläche. |
| `ADMIN_USER` | Benutzername, Standard `admin`. |
| `SECRET_KEY` | Verschlüsselt die gespeicherten IMAP-Passwörter und signiert die Session. Ohne Angabe wird `/data/secret.key` erzeugt. **Nicht verlieren**, sonst müssen alle Passwörter neu eingegeben werden. |
| `HTTPS_ONLY` | `1`, wenn die App nur über HTTPS (Reverse Proxy) erreichbar ist. Das Session-Cookie wird dann nur über HTTPS gesendet. |

| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | Optional. SMTP-Server für Benachrichtigungen. Port 587 = STARTTLS (Standard), 465 = SSL. |
| `NOTIFY_TO`, `NOTIFY_FROM` | Empfänger bzw. Absender (Standard: `SMTP_USER`). Ohne `SMTP_HOST` und `NOTIFY_TO` gibt es keine Mails. |

Benachrichtigt wird, wenn ein Lauf mit „warnung“, „blockiert“ oder „fehler“ endet und wenn der Job danach wieder „ok“ ist. Wer jede Minute läuft und dauerhaft fehlschlägt, bekommt also eine Mail, nicht eine pro Lauf. Mit „Testmail senden“ unter **Jobs** lässt sich die Konfiguration prüfen.

Alle Daten liegen im Volume `/data` (SQLite).

Die App gehört hinter einen Reverse Proxy mit HTTPS, wenn sie nicht nur im LAN erreichbar ist. Bitte nur einen Container bzw. Worker betreiben, weil der Scheduler im Webprozess läuft.

## Deployment mit Portainer
`docker-compose.portainer.yml` als Stack anlegen. Bei jedem Push auf `main` testet GitHub Actions, baut das Image und lädt es nach `ghcr.io/cliworks-dev/mailsync:latest`. Der Watchtower-Container im Stack holt die neue Version innerhalb von 5 Minuten und startet MailSync neu. Solange ein Lauf aktiv ist, wird das Update verschoben. Wird ein Lauf doch unterbrochen (z. B. durch einen Neustart des Hosts), steht er im Verlauf als „abgebrochen“ und wird beim nächsten Mal ohne Datenverlust fortgesetzt.

Während eines Laufs zeigt die Lauf-Ansicht Fortschritt in Prozent, Zähler und Protokoll live an.

## Entwicklung
```bash
pip install -r requirements.txt pytest
python -m pytest tests                                          # Sync-Engine gegen einen IMAP-Fake
DATA_DIR=./data ADMIN_PASSWORD=pw uvicorn app.main:app --reload
```

## Grenzen
- Nur IMAP mit Passwort bzw. App-Passwort, kein OAuth2.
- Polling statt IMAP IDLE: Änderungen kommen mit dem Job-Intervall an.
- Mails mit doppelter Message-ID werden nur einmal synchronisiert.
- Andere Keywords (z. B. `$Forwarded`, Labels) werden nicht synchronisiert.
- Gmail: „Markiert“ und „Wichtig“ werden übersprungen. Sie zeigen nur Mails an, die schon in anderen Ordnern liegen. „Alle Nachrichten“ bekommt nur Mails, die in keinem anderen Ordner liegen, also archivierte Mails.
- Ordner, deren Name das Trennzeichen der anderen Seite enthält (z. B. `Müller u. Co` mit Trennzeichen `.`), werden übersprungen und im Log vermerkt. Sonst würden auf der anderen Seite Unterordner daraus.
- Ebenso übersprungen wird ein Ordner, dessen Name auf der anderen Seite schon einem anderen Ordner gehört (z. B. A hat `Spam` als Spam-Ordner und zusätzlich `Junk`, auf B ist `Junk` der Spam-Ordner). Abhilfe: den Ordner umbenennen oder per Filter ausschließen.
