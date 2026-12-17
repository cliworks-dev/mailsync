import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import urlencode

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import db, importer, notify, sync
from .imap import Mailbox

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mailsync")

db.init()
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise SystemExit("ADMIN_PASSWORD muss gesetzt sein")


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(db.DATA_DIR, "secret.key")  # persisted so stored passwords stay decryptable
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_urlsafe(48))
    with open(path) as f:
        return f.read().strip()


SECRET_KEY = _secret_key()
fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest()))
MODES = {
    "migrate": "Migration (A → B, nur kopieren)",
    "mirror": "Spiegeln (A → B, B wird exakte Kopie inkl. Löschungen)",
    "bidirectional": "Zwei-Wege-Sync (A ↔ B)",
}
KEEP_RUNS = 500
IMPORT_DIR = os.path.join(db.DATA_DIR, "imports")  # work/<run id>: extracted files, removed after each run
UPLOAD_DIR = os.path.join(IMPORT_DIR, "uploads")  # uploads/<run id>: kept until an import of them succeeds
KEEP_UPLOADS_DAYS = 7
SOURCE_DIR = os.environ.get("IMPORT_SOURCE", "/import")  # files placed on the host, read-only mount


def import_sources():
    """Files and folders in SOURCE_DIR: {name: size text}."""
    if not os.path.isdir(SOURCE_DIR):
        return {}
    out = {}
    for n in sorted(os.listdir(SOURCE_DIR), key=str.lower):
        path = os.path.join(SOURCE_DIR, n)
        if not n.startswith("."):
            size = os.path.getsize(path) if os.path.isfile(path) else None
            out[n] = "Ordner" if size is None else f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"
    return out

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))
templates.env.globals["MODES"] = MODES
scheduler = BackgroundScheduler(job_defaults={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300})


@asynccontextmanager
async def lifespan(app):
    db.run("UPDATE runs SET status='abgebrochen', finished=? WHERE status IN ('läuft', 'pausiert')", now())
    shutil.rmtree(os.path.join(IMPORT_DIR, "work"), ignore_errors=True)  # left by imports cut off by a restart
    if os.path.isdir(UPLOAD_DIR):  # uploads of failed imports stay for "Neu starten", but not forever
        for d in os.listdir(UPLOAD_DIR):
            if time.time() - os.path.getmtime(os.path.join(UPLOAD_DIR, d)) > KEEP_UPLOADS_DAYS * 86400:
                shutil.rmtree(os.path.join(UPLOAD_DIR, d), ignore_errors=True)
    scheduler.start()
    for j in db.rows("SELECT id FROM jobs"):
        schedule(j["id"])
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def require_login(request: Request, call_next):
    if request.url.path != "/login" and not request.session.get("user"):
        return RedirectResponse("/login", 303)
    return await call_next(request)


app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, same_site="strict",
                   https_only=os.environ.get("HTTPS_ONLY") == "1", max_age=7 * 24 * 3600)


def page(request, name, **ctx):
    return templates.TemplateResponse(request, name, ctx)


def back(url, **params):
    return RedirectResponse(url + ("?" + urlencode(params) if params else ""), 303)


# ---------------- job execution ----------------

_locks = {}
_locks_guard = threading.Lock()


def _account_locks(ids):
    with _locks_guard:
        return [_locks.setdefault(i, threading.Lock()) for i in sorted(set(ids))]


def connect(account_id):
    a = db.one("SELECT * FROM accounts WHERE id=?", account_id)
    try:
        password = fernet.decrypt(a["password_enc"].encode()).decode()
    except InvalidToken:
        raise RuntimeError(f"Passwort von Konto „{a['name']}“ lässt sich nicht entschlüsseln (SECRET_KEY bzw. "
                           "/data/secret.key geändert?). Bitte im Konto neu eingeben.") from None
    return Mailbox(a["host"], a["port"], a["security"], a["username"], password)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Stopped(BaseException):
    """Raised inside a run when the user ends it. BaseException: the per-mail `except Exception`
    handlers in sync and importer must not swallow it."""


CONTROL = {}  # run id -> "pause" / "stop", set from the web, read by the run's thread


class RunLog:
    """A row in runs whose log, counters and progress are saved while the work is going (at most every 2 s).
    Pausing and ending take effect at the next log line or progress step, i.e. between two mails."""

    def __init__(self, job_id, name, title=None, params=None):
        self.name, self.job_id = name, job_id
        self.id = db.run("INSERT INTO runs (job_id, title, started, status, params) VALUES (?,?,?,?,?)",
                         job_id, title, now(), "läuft", json.dumps(params) if params else None)
        self.lines, self.count, self.done, self.total, self.saved = [], {}, 0, 0, 0.0
        self.boxes = []  # open mailboxes, kept alive while paused

    def _line(self, msg):
        self.lines.append(f"{datetime.now():%H:%M:%S} {msg}")
        log.info("[%s] %s", self.name, msg)

    def check(self):
        if CONTROL.get(self.id) == "pause":
            self._line("Pausiert")
            self.save(force=True, status="pausiert")
            idle = time.monotonic()
            while CONTROL.get(self.id) == "pause":
                time.sleep(1)
                if time.monotonic() - idle > 60:  # servers drop idle connections after ~30 min
                    idle = time.monotonic()
                    for b in self.boxes:
                        try:
                            b.c.noop()
                        except Exception:
                            pass
            if CONTROL.get(self.id) != "stop":
                self._line("Fortgesetzt")
                self.save(force=True)
        if CONTROL.pop(self.id, None) == "stop":
            self._line("Vom Benutzer beendet")
            raise Stopped()

    def out(self, msg):
        self._line(msg)
        self.save()
        self.check()

    def progress(self, done, total, count):
        self.done, self.total, self.count = done, total, count
        self.save(done == total)
        self.check()

    def save(self, force=False, finished=None, status="läuft"):
        if not force and time.monotonic() - self.saved < 2:
            return
        self.saved = time.monotonic()
        c = self.count
        db.run("UPDATE runs SET finished=?, status=?, copied=?, deleted=?, moved=?, flags=?, errors=?, done=?, "
               "total=?, log=? WHERE id=?", finished, status, c.get("copied", 0), c.get("deleted", 0),
               c.get("moved", 0), c.get("flags", 0), c.get("errors", 0), self.done, self.total,
               "\n".join(self.lines[-5000:]), self.id)

    def fail(self, e):
        self.out(f"FEHLER: {str(e) or type(e).__name__}")
        self.lines.append(traceback.format_exc())

    def finish(self, status, count=None):
        CONTROL.pop(self.id, None)
        if count:  # else keep the live counters: a run that failed midway still reports what it did
            self.count = count
        self.save(force=True, finished=now(), status=status)
        notify_run(self, status)


def run_job(job_id):
    job = db.one("SELECT * FROM jobs WHERE id=?", job_id)
    if not job:
        return
    locks = _account_locks([job["account_a"], job["account_b"]])
    taken = [l for l in locks if l.acquire(blocking=False)]
    if len(taken) < len(locks):  # a job on one of these accounts is still running
        for l in taken:
            l.release()
        log.info("Job %s übersprungen: Konto belegt", job["name"])
        return
    r = RunLog(job_id, job["name"])
    status, count, boxes = "ok", {}, []
    try:
        r.boxes = boxes
        boxes.append(connect(job["account_a"]))
        boxes.append(connect(job["account_b"]))
        count = sync.run(dict(job), boxes[0], boxes[1], r.out, r.progress)
        if count.get("errors"):
            status = "warnung"
        if job["allow_deletes_once"]:
            db.run("UPDATE jobs SET allow_deletes_once=0 WHERE id=?", job_id)
    except Stopped:
        status = "abgebrochen"
    except sync.SafetyError as e:
        status = "blockiert"
        r.out(str(e))
    except Exception as e:
        status = "fehler"
        r.fail(e)
    finally:
        for b in boxes:
            b.close()
        for l in locks:
            l.release()
        r.finish(status, count)
        db.run("DELETE FROM runs WHERE job_id=? AND id NOT IN "
               "(SELECT id FROM runs WHERE job_id=? ORDER BY id DESC LIMIT ?)", job_id, job_id, KEEP_RUNS)


def run_import(r, account_id, base, uploads):
    work = os.path.join(IMPORT_DIR, "work", str(r.id))
    lock = _account_locks([account_id])[0]
    if not lock.acquire(blocking=False):  # never write into an account while a sync job works on it
        r.out("Warte, bis der laufende Sync dieses Kontos fertig ist …")
        lock.acquire()
    status, count, mb = "ok", {}, None
    try:
        mb = connect(account_id)
        r.boxes = [mb]
        count = importer.run(mb, account_id, base, uploads, work, r.out, r.progress)
        if count.get("errors") or count.get("skipped"):
            status = "warnung"
    except Stopped:
        status = "abgebrochen"
    except Exception as e:
        status = "fehler"
        r.fail(e)
    finally:
        if mb:
            mb.close()
        lock.release()
        shutil.rmtree(work, ignore_errors=True)  # extracted files can be gigabytes
        if status == "ok":  # uploads are only needed to try again
            for d in {os.path.dirname(os.path.dirname(p)) for p in uploads if p.startswith(UPLOAD_DIR + os.sep)}:
                shutil.rmtree(d, ignore_errors=True)
        r.finish(status, count)


def start_import(account, base, uploads, names):
    r = RunLog(None, f"Import {names[:60]}", f"Import: {names[:80]} → {account['name']}/{base}",
               {"account": account["id"], "base": base, "files": uploads, "names": names})
    r.out(f"{len(uploads)} Datei(en), Ziel: {account['name']} / {base or '(oberste Ebene)'}")
    scheduler.add_job(run_import, args=[r, account["id"], base, uploads])
    return r.id


def notify_run(r, status):
    if not notify.enabled():
        return
    if r.job_id is not None:  # imports run once: always report how they ended
        # 'abgebrochen' = interrupted by a restart, says nothing about the job
        prev = db.one("SELECT status FROM runs WHERE job_id=? AND id<? AND status<>'abgebrochen' "
                      "ORDER BY id DESC LIMIT 1", r.job_id, r.id)
        if not notify.should_notify(prev and prev["status"], status):
            return
    head = "wieder OK" if status == "ok" and r.job_id is not None else status.upper()
    body = (f"{r.name}\nStatus: {status}\nLauf: #{r.id}\n"
            + ", ".join(f"{k}={v}" for k, v in sorted(r.count.items()))
            + "\n\nLetzte Log-Zeilen:\n" + "\n".join(r.lines[-40:]))
    try:
        notify.send(f"MailSync: {r.name} {head}", body)
    except Exception as e:
        log.warning("Benachrichtigung fehlgeschlagen: %s", e)


def trigger_for(job):
    if job["schedule_type"] == "interval":
        return IntervalTrigger(minutes=int(job["schedule_value"]))
    if job["schedule_type"] == "cron":
        return CronTrigger.from_crontab(job["schedule_value"])
    return None


def schedule(job_id):
    if scheduler.get_job(str(job_id)):
        scheduler.remove_job(str(job_id))
    job = db.one("SELECT * FROM jobs WHERE id=?", job_id)
    if job and job["enabled"] and (trig := trigger_for(job)):
        scheduler.add_job(run_job, trig, args=[job_id], id=str(job_id))




# ---------------- auth ----------------

@app.get("/login")
def login_form(request: Request):
    return page(request, "login.html")


@app.post("/login")
async def login(request: Request):
    f = await request.form()
    if hmac.compare_digest(f.get("username", "").encode(), ADMIN_USER.encode()) & hmac.compare_digest(
            f.get("password", "").encode(), ADMIN_PASSWORD.encode()):
        request.session["user"] = ADMIN_USER
        return back("/")
    await asyncio.sleep(1)
    return page(request, "login.html", error="Login fehlgeschlagen")


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return back("/login")


# ---------------- accounts ----------------

@app.get("/")
def index():
    return back("/jobs")


@app.get("/accounts")
def accounts(request: Request, msg: str = "", err: str = ""):
    return page(request, "accounts.html", accounts=db.rows("SELECT * FROM accounts ORDER BY name"),
                msg=msg, err=err)


@app.get("/accounts/{aid}")
def account_form(request: Request, aid: int):
    acc = db.one("SELECT * FROM accounts WHERE id=?", aid) if aid else None
    return page(request, "account_edit.html", acc=acc)


@app.post("/accounts/{aid}")
async def account_save(request: Request, aid: int):
    f = await request.form()
    if f["security"] not in ("ssl", "starttls", "none"):
        return back("/accounts", err="Ungültige Verschlüsselung")
    try:
        port = int(f["port"])
    except ValueError:
        return back("/accounts", err="Ungültiger Port")
    vals = (f["name"].strip(), f["host"].strip(), port, f["security"], f["username"].strip())
    pw = f.get("password", "")
    if aid:
        old = db.one("SELECT host, port, username FROM accounts WHERE id=?", aid)
        if old and (old["host"].lower(), old["port"], old["username"]) != (vals[1].lower(), port, vals[4]):
            db.forget_account(aid)
        db.run("UPDATE accounts SET name=?, host=?, port=?, security=?, username=? WHERE id=?", *vals, aid)
        if pw:
            db.run("UPDATE accounts SET password_enc=? WHERE id=?", fernet.encrypt(pw.encode()).decode(), aid)
    else:
        db.run("INSERT INTO accounts (name, host, port, security, username, password_enc) VALUES (?,?,?,?,?,?)",
               *vals, fernet.encrypt(pw.encode()).decode())
    return back("/accounts", msg="Gespeichert")


@app.post("/accounts/{aid}/delete")
def account_delete(aid: int):
    if db.one("SELECT 1 FROM jobs WHERE account_a=? OR account_b=?", aid, aid):
        return back("/accounts", err="Konto wird noch von Jobs verwendet")
    db.run("DELETE FROM accounts WHERE id=?", aid)
    return back("/accounts", msg="Gelöscht")


@app.post("/accounts/{aid}/test")
async def account_test(aid: int):
    def test():
        mb = connect(aid)
        try:
            return len(mb.list_folders())
        finally:
            mb.close()
    try:
        n = await asyncio.to_thread(test)
        return back("/accounts", msg=f"Verbindung OK, {n} Ordner gefunden")
    except Exception as e:
        return back("/accounts", err=f"Verbindung fehlgeschlagen: {e}")


# ---------------- jobs ----------------

@app.get("/jobs")
def jobs(request: Request, msg: str = "", err: str = ""):
    rows = db.rows("""SELECT j.*, a.name AS a_name, b.name AS b_name,
        (SELECT status || ' · ' || started FROM runs r WHERE r.job_id=j.id ORDER BY id DESC LIMIT 1) AS last
        FROM jobs j JOIN accounts a ON a.id=j.account_a JOIN accounts b ON b.id=j.account_b ORDER BY j.name""")
    nxt = {j.id: j.next_run_time for j in scheduler.get_jobs()}
    return page(request, "jobs.html", jobs=rows, next=nxt, msg=msg, err=err)


@app.get("/jobs/{jid}")
def job_form(request: Request, jid: int, err: str = ""):
    job = db.one("SELECT * FROM jobs WHERE id=?", jid) if jid else None
    return page(request, "job_edit.html", job=job, err=err,
                accounts=db.rows("SELECT id, name FROM accounts ORDER BY name"))


@app.post("/jobs/{jid}")
async def job_save(request: Request, jid: int):
    f = await request.form()
    st, sv = f["schedule_type"], f.get("schedule_value", "").strip()
    try:
        if f["mode"] not in MODES or st not in ("manual", "interval", "cron"):
            raise ValueError("Ungültige Auswahl")
        if f["account_a"] == f["account_b"]:
            raise ValueError("Quelle und Ziel müssen verschiedene Konten sein")
        if st == "interval" and int(sv) < 1:
            raise ValueError("Intervall muss ≥ 1 Minute sein")
        trigger_for({"schedule_type": st, "schedule_value": sv})
        int(f["account_a"]), int(f["account_b"])
    except ValueError as e:
        return back(f"/jobs/{jid}", err=f"Ungültige Eingabe: {e}")
    vals = (f["name"].strip(), f["mode"], int(f["account_a"]), int(f["account_b"]), f.get("include", ""),
            f.get("exclude", ""), st, sv, 1 if f.get("enabled") else 0)
    if jid:
        old = db.one("SELECT mode, account_a, account_b FROM jobs WHERE id=?", jid)
        db.run("UPDATE jobs SET name=?, mode=?, account_a=?, account_b=?, include=?, exclude=?, "
               "schedule_type=?, schedule_value=? , enabled=? WHERE id=?", *vals, jid)
        if old and tuple(old) != vals[1:4]:  # different pairing -> old sync state is meaningless
            db.run("DELETE FROM sync_state WHERE job_id=?", jid)
            db.run("DELETE FROM sync_folders WHERE job_id=?", jid)
    else:
        jid = db.run("INSERT INTO jobs (name, mode, account_a, account_b, include, exclude, schedule_type, "
                     "schedule_value, enabled) VALUES (?,?,?,?,?,?,?,?,?)", *vals)
    schedule(jid)
    return back("/jobs", msg="Gespeichert")


@app.post("/jobs/{jid}/delete")
def job_delete(jid: int):
    db.run("DELETE FROM jobs WHERE id=?", jid)
    schedule(jid)
    return back("/jobs", msg="Gelöscht")


@app.post("/jobs/{jid}/run")
def job_run(jid: int):
    scheduler.add_job(run_job, args=[jid])
    return back("/jobs", msg="Job gestartet")


@app.post("/notify-test")
async def notify_test():
    if not notify.enabled():
        return back("/jobs", err="Benachrichtigung nicht eingerichtet (SMTP_HOST und NOTIFY_TO setzen)")
    try:
        await asyncio.to_thread(notify.send, "MailSync: Testmail", "Benachrichtigungen funktionieren.")
        return back("/jobs", msg="Testmail gesendet")
    except Exception as e:
        return back("/jobs", err=f"Testmail fehlgeschlagen: {e}")


@app.post("/jobs/{jid}/allow-deletes")
def job_allow_deletes(jid: int):
    db.run("UPDATE jobs SET allow_deletes_once=1 WHERE id=?", jid)
    return back("/jobs", msg="Löschungen für den nächsten Lauf erlaubt")


@app.post("/jobs/{jid}/reset")
def job_reset(jid: int):
    db.run("DELETE FROM sync_state WHERE job_id=?", jid)
    db.run("DELETE FROM sync_folders WHERE job_id=?", jid)
    return back("/jobs", msg="Sync-Status zurückgesetzt (nächster Lauf führt beide Seiten zusammen)")


# ---------------- runs ----------------

@app.get("/runs")
def runs(request: Request, job: int = 0):
    rows = db.rows("SELECT r.id, r.job_id, r.started, r.finished, r.status, r.copied, r.deleted, r.moved, "
                   "r.flags, r.errors, r.done, r.total, COALESCE(j.name, r.title) AS name FROM runs r "
                   "LEFT JOIN jobs j ON j.id=r.job_id "
                   "WHERE ?=0 OR r.job_id=? ORDER BY r.id DESC LIMIT 200", job, job)
    return page(request, "runs.html", runs=rows, job=job)


@app.get("/runs/{rid}")
def run_detail(request: Request, rid: int):
    r = db.one("SELECT r.*, COALESCE(j.name, r.title) AS name FROM runs r LEFT JOIN jobs j ON j.id=r.job_id "
               "WHERE r.id=?", rid)
    return page(request, "run.html", run=r, restart=r and restart_problem(r))


def restart_problem(r):
    """None if the run can be started again, else why not ('' = nothing to say, e.g. still running)."""
    if r["status"] in ("läuft", "pausiert"):
        return ""
    if r["job_id"] is not None:
        return None
    p = json.loads(r["params"] or "null")
    if not p:
        return ""  # import from an older version
    if not db.one("SELECT 1 FROM accounts WHERE id=?", p["account"]):
        return "Das Zielkonto gibt es nicht mehr."
    if not all(os.path.exists(f) for f in p["files"]):
        return "Die Dateien sind nicht mehr da (hochgeladene werden nach einem erfolgreichen Import bzw. nach " \
               f"{KEEP_UPLOADS_DAYS} Tagen gelöscht). Bitte neu hochladen."
    return None


@app.post("/runs/{rid}/restart")
def run_restart(rid: int):
    r = db.one("SELECT * FROM runs WHERE id=?", rid)
    if not r or restart_problem(r) is not None:
        return back(f"/runs/{rid}", err="Dieser Lauf kann nicht neu gestartet werden")
    if r["job_id"] is not None:
        scheduler.add_job(run_job, args=[r["job_id"]])
        return back(f"/runs?job={r['job_id']}", msg="Job gestartet")
    p = json.loads(r["params"])
    acc = db.one("SELECT id, name FROM accounts WHERE id=?", p["account"])
    return back(f"/runs/{start_import(acc, p['base'], p['files'], p['names'])}")


@app.post("/runs/{rid}/{action}")
def run_control(rid: int, action: str):
    r = db.one("SELECT status FROM runs WHERE id=?", rid)
    if r and r["status"] in ("läuft", "pausiert") and action in ("pause", "resume", "stop"):
        if action == "resume":
            CONTROL.pop(rid, None)
        else:
            CONTROL[rid] = action
    return back(f"/runs/{rid}")


# ---------------- import ----------------

@app.get("/import")
def import_form(request: Request, err: str = ""):
    mirrored = db.rows("SELECT DISTINCT a.name FROM jobs j JOIN accounts a ON a.id=j.account_b "
                       "WHERE j.mode='mirror'")
    return page(request, "import.html", err=err, mirrored=[m["name"] for m in mirrored],
                sources=import_sources(), source_dir=SOURCE_DIR,
                accounts=db.rows("SELECT id, name FROM accounts ORDER BY name"))


@app.post("/import")
async def import_upload(request: Request):
    f = await request.form()
    files = [x for x in f.getlist("files") if getattr(x, "filename", "")]
    available = import_sources()  # only names listed there: no paths from the form
    picked = [n for n in f.getlist("source") if n in available]
    acc = db.one("SELECT id, name FROM accounts WHERE id=?", int(f.get("account") or 0))
    if not acc or not (files or picked):
        return back("/import", err="Bitte Zielkonto und mindestens eine Datei wählen")
    base = "/".join(p.strip() for p in f.get("folder", "").split("/") if p.strip())
    names = ", ".join(picked + [x.filename for x in files])
    uploads = [os.path.join(SOURCE_DIR, n) for n in picked]  # used in place, never changed
    up = os.path.join(UPLOAD_DIR, secrets.token_hex(8))
    for i, x in enumerate(files):  # own directory per file: same names must not overwrite each other
        d = os.path.join(up, str(i))
        os.makedirs(d)
        path = os.path.join(d, os.path.basename(x.filename.replace("\\", "/")) or "upload")
        with open(path, "wb") as out:
            await asyncio.to_thread(shutil.copyfileobj, x.file, out, 1 << 20)
        uploads.append(path)
    return back(f"/runs/{start_import(acc, base, uploads, names)}")
