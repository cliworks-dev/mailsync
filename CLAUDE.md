# MailSync – Hinweise für Claude

Web-App (FastAPI) zum Migrieren, Spiegeln und Zwei-Wege-Synchronisieren von IMAP-Postfächern, plus Import von Mail-Dateien (.pst, .olm, Apple Mail, mbox/Thunderbird, .eml). Öffentliches Repo: https://github.com/cliworks-dev/mailsync. Nutzer-Doku steht in `README.md`.

## Arbeitsweise
- Mit dem Nutzer **Deutsch** sprechen. UI-Texte, Logs und README sind Deutsch; Code, Kommentare und Commit-Messages Englisch.
- Fertige Änderungen **ohne Nachfrage committen und auf `main` pushen** (Remote `cliworks`, nicht `origin` – der zeigt auf ein altes, nicht erreichbares Repo). Danach den CI-Lauf abwarten: `gh run watch <id> -R cliworks-dev/mailsync --exit-status`.
- Jeder Push auf `main` (außer reine `*.md`-Änderungen) baut ein neues Image; **Watchtower** auf der Instanz des Nutzers holt es innerhalb von 5 Minuten und startet den Container neu. Ein Pre-Update-Hook verschiebt das, solange ein Lauf läuft oder pausiert ist – aber nur, wenn der Stack die aktuelle `docker-compose.portainer.yml` nutzt.
- Fehler kommen meist als eingefügtes Log/Traceback von der Live-Instanz. Ursache finden, Test dafür ergänzen, fixen, pushen.
- Keine echten Mailbox-Zugangsdaten verwenden; lokale Tests nur mit Test-Konten auf 127.0.0.1.

## Befehle
```bash
pip install -r requirements.txt pytest
python -m pytest -q                       # alle Tests (tests/test_sync.py), ohne IMAP-Server
DATA_DIR=./data ADMIN_PASSWORD=pw uvicorn app.main:app --reload   # lokal; Port 8000 ggf. belegt -> --port 5179
docker build -t mailsync .                # Image enthält pst-utils (readpst)
ADMIN_PASSWORD=x docker compose -f docker-compose.portainer.yml config   # Compose prüfen
```
Unter Windows/Git-Bash: Shell-Pfade wie `/tmp` werden nicht übersetzt; für Edits mit Umlauten Python-Skripte mit `encoding='utf-8'` verwenden. `app/db.py` beginnt mit einem BOM.

## Aufbau
| Datei | Inhalt |
|---|---|
| `app/main.py` | FastAPI-Routen, Login (Session), Fernet-Verschlüsselung der IMAP-Passwörter, APScheduler (läuft im Web-Prozess, **ein Worker**), `RunLog`, `run_job`, `run_import`, Pause/Stop/Neustart |
| `app/sync.py` | Sync-Logik: `Folders` (Ordner-Mapping), `_wanted` (Filter, Kollisionen), `snapshot`, Planung (`plan_bidirectional`, `plan_oneway`), `run` |
| `app/imap.py` | `Mailbox` (imaplib-Wrapper), `message_key`, `encode_mutf7`/`decode_mutf7` |
| `app/importer.py` | Datei-Import: `collect` → `messages` → `run` |
| `app/db.py` | SQLite (WAL), Schema + Migrationen in `init()`, Watchtower-Hook (`python -m app.db`, Exit 75 = Lauf aktiv) |
| `app/notify.py` | Mail-Benachrichtigung per SMTP (nur bei Statuswechsel eines Jobs, bei Importen immer) |
| `app/templates/` | Jinja2, Apple-artiges CSS in `base.html` |
| `tests/test_sync.py` | `FakeMailbox` + Tests für Sync, Import, Migration, Hook, Pause/Stop |

## Wichtige Konzepte
- **Mail-Identität:** `message_key` = Message-ID, sonst SHA1 aus Date/From/Subject + Größe. Größen immer mit CRLF zählen (IMAP `RFC822.SIZE`).
- **Logische Ordnernamen** (`Folders.real`: logisch → echt) sind in der **Server-Kodierung (modified UTF-7)**, z. B. `Gel&APY-schte Elemente`. Alles, was Namen selbst baut (Importer), muss `encode_mutf7` nutzen und vorher **Unicode-NFC** normalisieren (macOS liefert NFD). Für Anzeige/Log `decode_mutf7`.
- Spezialordner per SPECIAL-USE oder Namensraten (`\Sent`, `\Trash`, `\Junk`, …), INBOX-Präfix/Trennzeichen pro Server.
- **Ordnerkollisionen:** Existiert der Zielname schon als anderer Ordner (z. B. `Junk` vs. `\Junk`=„Spam“), wird der Ordner übersprungen und geloggt, nicht zusammengeführt (sonst Ping-Pong).
- **Sicherheitsbremse:** >50 % und >20 Löschungen → `SafetyError`, Status „blockiert“, Freigabe per „Löschungen einmalig erlauben“.
- **Locks pro Konto** (`_account_locks`): Jobs auf belegten Konten werden übersprungen, Importe warten.
- **Läufe** (`runs`): `job_id` NULL bei Importen, dann `title` + `params` (JSON: account, base, files, names) für „Neu starten“. Status: `läuft`, `pausiert`, `ok`, `warnung`, `blockiert`, `fehler`, `abgebrochen`. Beim Start werden laufende/pausierte Läufe auf `abgebrochen` gesetzt.
- **`RunLog`:** speichert Log/Zähler/Fortschritt (`done`/`total`) höchstens alle 2 s. `out()`/`progress()` rufen `check()`: Pause (wartet, NOOP alle 60 s an `r.boxes`) und Stop (`Stopped`, eine `BaseException`, damit die `except Exception` pro Mail sie nicht schlucken). Steuerung über das In-Memory-Dict `CONTROL`.
- **Schema-Änderungen** in `db.init()`: neue Spalten per `ALTER TABLE … ADD COLUMN`, NOT-NULL-Änderungen per Tabellen-Neuaufbau. Mit Test für alte Datenbanken absichern.

## Import
- Formate: `.pst/.ost` (via `readpst -e -8 -b -t e` → .eml), `.olm` (ZIP mit XML, **direkt aus dem Archiv gelesen**, nicht entpackt; Mails werden aus `OPFMessageCopy*`-Feldern neu zusammengesetzt, Anhänge per `OPFAttachmentURL` aus demselben ZIP, Multipart-Boundaries deterministisch), Apple-Mail-Export (`X.mbox/mbox`) und `.emlx` (Flag-Bits im Plist, `.partial.emlx` übersprungen), mbox/Thunderbird (`Status`/`X-Mozilla-Status`, `.sbd`), `.eml`, `.zip` davon.
- Ohne Flag-Info → als gelesen (`\Seen`) importieren. Duplikate (gleicher Key im Zielordner) werden übersprungen, Neu-Import ist also gefahrlos.
- Fehler beim Lesen einer Datei/Mail zählen als ein Fehler, der Import läuft weiter (Status „warnung“).
- Quellen: Browser-Upload (`/data/imports/uploads/<token>`, bleibt bis zu einem erfolgreichen Import, max. 7 Tage) oder **Import-Ordner** `/import` (Host: `IMPORT_PATH`, Standard `/srv/mailsync/import`, read-only gemountet) für große Dateien. Aus dem Formular nur Namen annehmen, die `import_sources()` listet. Entpacktes liegt in `/data/imports/work/<run>` und wird immer gelöscht.
- Warnung auf der Import-Seite, wenn das Zielkonto Ziel eines Spiegeln-Jobs ist (der würde importierte Mails löschen).

## Deployment
- GitHub Actions (`.github/workflows/docker.yml`): Tests → Image `ghcr.io/cliworks-dev/mailsync:latest` + `:<sha>`. Repo und Package sind **öffentlich**; `paths-ignore: **.md`.
- `docker-compose.portainer.yml`: fertiges Image, Watchtower (`nickfedor/watchtower`, nur Container mit Label, Hook `python -m app.db`), SMTP-Variablen, Import-Ordner. `docker-compose.yml`: lokal bauen.
- Env: `ADMIN_USER`, `ADMIN_PASSWORD` (Pflicht), `SECRET_KEY` (sonst `/data/secret.key` – geht er verloren, sind gespeicherte Passwörter unlesbar), `HTTPS_ONLY`, `TZ`, `SMTP_HOST/PORT/USER/PASSWORD`, `NOTIFY_TO/FROM`, `IMPORT_SOURCE`, `DATA_DIR`.
- Die Instanz des Nutzers läuft in Portainer. Änderungen an der Compose-Datei muss er selbst im Stack übernehmen (Watchtower aktualisiert nur das Image) – darauf hinweisen.

## Offene Punkte / Ideen
- Pause/Stop noch nicht gegen einen echten IMAP-Server getestet; OLM-Format nur nach einem Open-Source-Parser umgesetzt (Flags „beantwortet/markiert“ fehlen).
- Mögliche nächste Schritte: OAuth2 für M365/Gmail, Keyword/Label-Sync, IMAP IDLE, Healthcheck, Ordner-Ausschluss beim Import, Actions-Versionen (Node-20-Warnung).
