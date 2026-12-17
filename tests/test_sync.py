"""Sync engine checks against an in-memory IMAP fake. Run: python -m pytest tests  (or python tests/test_sync.py)"""
import os
import sys
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import db, sync  # noqa: E402
from app.imap import message_key  # noqa: E402

db.init()


class FakeMailbox:
    def __init__(self, folders, delim="/", specials=None):
        self.delim, self.specials = delim, specials or {}
        self.f = {name: {} for name in folders}
        self.next_uid = 1

    # test helpers
    def add(self, folder, mid, flags=()):
        raw = f"Message-ID: <{mid}>\r\nSubject: {mid}\r\n\r\nbody".encode()
        self.f[folder][self.next_uid] = [raw, frozenset(flags)]
        self.next_uid += 1

    def where(self, mid):
        return {(name, frozenset(m[1])) for name, msgs in self.f.items() for m in msgs.values()
                if f"<{mid}>".encode() in m[0]}

    def uid_of(self, folder, mid):
        return next(u for u, m in self.f[folder].items() if f"<{mid}>".encode() in m[0])

    # Mailbox interface
    def list_folders(self):
        return [(n, self.delim, {self.specials[n].lower()} if n in self.specials else set()) for n in self.f]

    def create_folder(self, name):
        if name.lower() in (n.lower() for n in self.f):
            raise OSError(f"CREATE {name}: [ALREADYEXISTS]")
        self.f[name] = {}

    def delete_folder(self, name):
        del self.f[name]

    def get_uidvalidity(self, folder):
        return 1

    def fetch_flags(self, folder):
        return {u: m[1] for u, m in self.f[folder].items()}

    def fetch_keys(self, folder, uids):
        return {u: message_key(self.f[folder][u][0].split(b"\r\n\r\n")[0], str(len(self.f[folder][u][0]))) for u in uids}

    def fetch_raw(self, folder, uid):
        raw, flags = self.f[folder][uid]
        return raw, flags, None

    def append(self, folder, raw, flags, date):
        self.f[folder][self.next_uid] = [raw, frozenset(flags)]
        self.next_uid += 1

    def delete(self, folder, uids):
        for u in uids:
            del self.f[folder][u]

    def move(self, folder, uids, dest):
        for u in uids:
            self.f[dest][self.next_uid] = self.f[folder].pop(u)
            self.next_uid += 1

    def set_flags(self, folder, uid, add, remove):
        m = self.f[folder][uid]
        m[1] = (m[1] | add) - remove


_ids = iter(range(1, 10_000))


def new_job(mode, **kw):
    # unique account ids per job so the UID caches of different tests never mix
    a, b = next(_ids), next(_ids)
    for acc in (a, b):
        db.run("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)", acc, "x", "h", 993, "ssl", "u", "p")
    jid = db.run("INSERT INTO jobs (name, mode, account_a, account_b) VALUES (?,?,?,?)", "t", mode, a, b)
    job = dict(db.one("SELECT * FROM jobs WHERE id=?", jid))
    job.update(kw)
    return job


def sync_run(job, a, b):
    return sync.run(job, a, b, lambda m: None)


def test_bidirectional():
    a = FakeMailbox(["INBOX", "Sent", "Work"], specials={"Sent": r"\Sent"})
    b = FakeMailbox(["INBOX", "Gesendete Elemente"])  # no SPECIAL-USE -> guessed by name
    a.add("INBOX", "m1")
    a.add("Sent", "m2", [r"\Seen"])
    b.add("INBOX", "m3")
    job = new_job("bidirectional")

    # first run: union, folder created, special folders mapped
    sync_run(job, a, b)
    assert b.where("m1") == {("INBOX", frozenset())}
    assert b.where("m2") == {("Gesendete Elemente", frozenset({r"\Seen"}))}
    assert a.where("m3") == {("INBOX", frozenset())}
    assert "Work" in b.f
    assert sync_run(job, a, b) == {}  # stable: nothing to do

    # delete on B -> deleted on A; move on A -> moved on B; flag on B -> flag on A
    b.delete("INBOX", [b.uid_of("INBOX", "m3")])
    a.move("INBOX", [a.uid_of("INBOX", "m1")], "Work")
    b.set_flags("Gesendete Elemente", b.uid_of("Gesendete Elemente", "m2"), {r"\Flagged"}, set())
    sync_run(job, a, b)
    assert a.where("m3") == set()
    assert b.where("m1") == {("Work", frozenset())}
    assert a.where("m2") == {("Sent", frozenset({r"\Seen", r"\Flagged"}))}

    # move + flag on B in the same run -> both arrive on A (flags one run later)
    b.move("Work", [b.uid_of("Work", "m1")], "INBOX")
    b.set_flags("INBOX", b.uid_of("INBOX", "m1"), {r"\Seen"}, set())
    sync_run(job, a, b)
    sync_run(job, a, b)
    assert a.where("m1") == {("INBOX", frozenset({r"\Seen"}))}
    assert b.where("m1") == {("INBOX", frozenset({r"\Seen"}))}

    # new mail on B -> copied to A; unseen on A -> unseen on B
    b.add("INBOX", "m4")
    a.set_flags("Sent", a.uid_of("Sent", "m2"), set(), {r"\Seen"})
    sync_run(job, a, b)
    assert a.where("m4") == {("INBOX", frozenset())}
    assert b.where("m2") == {("Gesendete Elemente", frozenset({r"\Flagged"}))}

    # folder deleted on A (after mails moved out) -> folder deleted on B too
    a.add("Work", "m5")
    sync_run(job, a, b)
    a.move("Work", [a.uid_of("Work", "m5")], "INBOX")
    a.delete_folder("Work")
    sync_run(job, a, b)
    assert "Work" not in b.f and b.where("m5") == {("INBOX", frozenset())}
    sync_run(job, a, b)
    assert "Work" not in a.f  # not recreated


def test_safety_guard():
    a, b = FakeMailbox(["INBOX"]), FakeMailbox(["INBOX"])
    for i in range(30):
        a.add("INBOX", f"s{i}")
    job = new_job("bidirectional")
    sync_run(job, a, b)
    b.f["INBOX"].clear()  # e.g. broken server / wrong account
    try:
        sync_run(job, a, b)
        raise AssertionError("expected SafetyError")
    except sync.SafetyError:
        pass
    assert len(a.f["INBOX"]) == 30
    job["allow_deletes_once"] = 1
    sync_run(job, a, b)
    assert len(a.f["INBOX"]) == 0


def test_migrate_and_mirror():
    a = FakeMailbox(["INBOX", "INBOX.Archiv"], delim=".")
    b = FakeMailbox(["INBOX"])
    a.add("INBOX", "m1", [r"\Seen"])
    a.add("INBOX.Archiv", "m2")
    b.add("INBOX", "extra")
    sync_run(new_job("migrate"), a, b)
    assert b.where("m1") == {("INBOX", frozenset({r"\Seen"}))}
    assert b.where("m2") == {("Archiv", frozenset())}  # INBOX. namespace prefix mapped away
    assert b.where("extra")  # migrate never deletes
    sync_run(new_job("migrate"), a, b)
    assert len(b.f["INBOX"]) == 2  # no duplicates

    a.set_flags("INBOX", a.uid_of("INBOX", "m1"), {r"\Flagged"}, set())
    sync_run(new_job("mirror"), a, b)
    assert b.where("extra") == set()
    assert b.where("m1") == {("INBOX", frozenset({r"\Seen", r"\Flagged"}))}


def test_failed_copy_is_not_treated_as_delete():
    a, b = FakeMailbox(["INBOX"]), FakeMailbox(["INBOX"])
    a.add("INBOX", "m1")
    job = new_job("bidirectional")
    b.append = lambda *x: (_ for _ in ()).throw(OSError("boom"))
    assert sync_run(job, a, b)["errors"] == 1
    del b.append
    sync_run(job, a, b)
    assert a.where("m1") and b.where("m1")


def test_exclude_by_one_sides_name_applies_to_both():
    a = FakeMailbox(["INBOX", "Sent"], specials={"Sent": r"\Sent"})
    b = FakeMailbox(["INBOX", "Gesendete Elemente"], specials={"Gesendete Elemente": r"\Sent"})
    a.add("Sent", "m1")
    job = new_job("bidirectional")
    sync_run(job, a, b)
    assert b.where("m1")
    job["exclude"] = "Sent*"  # matches only A's real name
    sync_run(job, a, b)
    assert a.where("m1") and b.where("m1")  # not treated as deleted on A


def test_account_change_forgets_state():
    a, b = FakeMailbox(["INBOX"]), FakeMailbox(["INBOX"])
    a.add("INBOX", "m1")
    job = new_job("bidirectional")
    sync_run(job, a, b)
    db.forget_account(job["account_b"])
    b = FakeMailbox(["INBOX"])  # account B now points to another (empty) mailbox
    sync_run(job, a, b)
    assert a.where("m1") and b.where("m1")  # merged again instead of deleted on A


def test_gmail_virtual_and_all_mail():
    a = FakeMailbox(["INBOX", "[Gmail]/Alle Nachrichten", "[Gmail]/Gesendet", "[Gmail]/Markiert"],
                    specials={"[Gmail]/Alle Nachrichten": r"\All", "[Gmail]/Gesendet": r"\Sent",
                              "[Gmail]/Markiert": r"\Flagged"})
    b = FakeMailbox(["INBOX", "Sent"], specials={"Sent": r"\Sent"})
    for folder in ("[Gmail]/Gesendet", "[Gmail]/Alle Nachrichten", "[Gmail]/Markiert"):
        a.add(folder, "sent1")
    a.add("[Gmail]/Alle Nachrichten", "archived1")
    sync_run(new_job("migrate"), a, b)
    assert b.where("sent1") == {("Sent", frozenset())}  # not "Alle Nachrichten"
    assert b.where("archived1") == {("Alle Nachrichten", frozenset())}
    assert "Markiert" not in b.f and "[Gmail]/Markiert" not in b.f


def test_folder_with_target_delimiter_is_skipped():
    a = FakeMailbox(["INBOX", "Müller u. Co"])
    b = FakeMailbox(["INBOX"], delim=".")
    a.add("Müller u. Co", "m1")
    a.add("INBOX", "m2")
    assert sync_run(new_job("bidirectional"), a, b).get("copied") == 1
    assert list(b.f) == ["INBOX"]


def test_folder_name_taken_by_other_folder_is_skipped():
    # A: real spam folder "Spam" plus a plain "Junk"; B: "Junk" is its spam folder
    a = FakeMailbox(["INBOX", "Spam", "Junk"], specials={"Spam": r"\Junk"})
    b = FakeMailbox(["INBOX", "Junk"])
    a.add("Spam", "s1")
    a.add("Junk", "j1")
    for mode in ("bidirectional", "migrate"):
        sync_run(new_job(mode), a, b)  # used to fail: CREATE Junk -> ALREADYEXISTS
        assert b.where("s1") == {("Junk", frozenset())}
        assert b.where("j1") == set()  # not merged into B's spam folder


def test_imap_parsing():
    from app import imap
    assert imap.decode_mutf7("Entw&APw-rfe") == "Entwürfe" and imap.decode_mutf7("A&-B") == "A&B"
    mb = imap.Mailbox.__new__(imap.Mailbox)
    mb.c = type("C", (), {"list": lambda self: ("OK", [
        b'(\\HasNoChildren \\Sent) "/" "Gesendete Elemente"',
        b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
        (b'(\\HasNoChildren) "." {9}', b'INBOX.a"b'),
        b'(\\HasNoChildren) NIL INBOX'])})()
    assert mb.list_folders() == [("Gesendete Elemente", "/", {"\\hasnochildren", "\\sent"}),
                                 ('INBOX.a"b', ".", {"\\hasnochildren"}), ("INBOX", None, {"\\hasnochildren"})]
    data = [(b'1 (UID 7 RFC822.SIZE 99 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}', b"Message-ID: <x@y>\r\n\r\n"), b")",
            (b'2 (RFC822.SIZE 5 BODY[HEADER.FIELDS (MESSAGE-ID)] {4}', b"\r\n\r\n"), b" UID 9)",
            b'3 (UID 11 FLAGS (\\Seen \\Recent $Junk))']
    items = imap._items(data)
    assert [(b"UID 9" in m, lit) for m, lit in items][1] == (True, b"\r\n\r\n")
    assert imap._flags(items[2][0]) == {"\\Seen"}
    assert imap.message_key(items[0][1], "99") == "<x@y>"


def test_progress_reaches_total():
    a, b = FakeMailbox(["INBOX", "Work"]), FakeMailbox(["INBOX"])
    for i in range(5):
        a.add("INBOX", f"p{i}")
    a.add("Work", "w1")
    seen = []
    sync.run(new_job("mirror"), a, b, lambda m: None, lambda done, total, count: seen.append((done, total)))
    assert seen[0] == (0, 6) and seen[-1] == (6, 6)
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)


def test_watchtower_hook_postpones_during_run():
    import subprocess
    hook = lambda: subprocess.run([sys.executable, "-m", "app.db"], cwd=os.path.join(os.path.dirname(__file__), ".."),
                                  env=os.environ).returncode
    job = new_job("mirror")
    assert hook() == 0
    rid = db.run("INSERT INTO runs (job_id, started, status) VALUES (?,?,?)", job["id"], "x", "läuft")
    assert hook() == 75
    db.run("UPDATE runs SET status='ok' WHERE id=?", rid)


def _mail(mid, extra=""):
    return f"Message-ID: <{mid}>\nSubject: {mid}\nDate: Mon, 3 Mar 2025 10:00:00 +0100\n{extra}\nbody\n".encode()


def _emlx(raw, flags):
    import plistlib
    return f"{len(raw)}\n".encode() + raw + plistlib.dumps({"flags": flags})


def test_import_apple_mail_mbox_thunderbird_eml():
    import zipfile
    from app import importer
    d = tempfile.mkdtemp()
    z = os.path.join(d, "export.zip")
    with zipfile.ZipFile(z, "w") as zf:
        # Apple Mail export inside a wrapper folder; Projekte.mbox has a sub mailbox
        zf.writestr("Export/Projekte.mbox/mbox", b"From x\n" + _mail("ap1", "Status: RO") + b"From x\n" + _mail("ap2"))
        zf.writestr("Export/Projekte.mbox/Kunde.mbox/mbox", b"From x\n" + _mail("ap3", "X-Status: F"))
        zf.writestr("Export/Projekte.mbox/table_of_contents", b"\0\1binary")
        # raw Apple Mail library: emlx with flags (read + answered), a deleted one and a partial one
        zf.writestr("Export/INBOX.mbox/1A2B/Data/Messages/1.emlx", _emlx(_mail("ae1"), 1 | 4))
        zf.writestr("Export/INBOX.mbox/1A2B/Data/Messages/2.emlx", _emlx(_mail("ae2"), 2))
        zf.writestr("Export/INBOX.mbox/1A2B/Data/Messages/3.partial.emlx", _emlx(_mail("ae3"), 0))
    tb = os.path.join(d, "tb.zip")
    with zipfile.ZipFile(tb, "w") as zf:  # Thunderbird: folder files without extension, .sbd subfolders
        zf.writestr("Local Folders/Archiv", b"From - x\n" + _mail("tb1", "X-Mozilla-Status: 0005"))
        zf.writestr("Local Folders/Archiv.sbd/2024", b"From - x\n" + _mail("tb2", "X-Mozilla-Status: 0000"))
        zf.writestr("Local Folders/Archiv.msf", b"// index")
    eml = os.path.join(d, "single.eml")
    open(eml, "wb").write(_mail("e1"))

    job = new_job("migrate")
    b = FakeMailbox(["INBOX"])
    log = []
    c = importer.run(b, job["account_b"], "Import", [z, tb, eml], os.path.join(d, "w"), log.append)
    assert b.where("ap1") == {("Import/Projekte", frozenset({r"\Seen"}))}
    assert b.where("ap2") == {("Import/Projekte", frozenset({r"\Seen"}))}  # no Status header: read
    assert b.where("ap3") == {("Import/Projekte/Kunde", frozenset({r"\Flagged"}))}
    assert b.where("ae1") == {("Import/INBOX", frozenset({r"\Seen", r"\Answered"}))}
    assert not b.where("ae2") and not b.where("ae3")  # deleted / partial
    assert b.where("tb1") == {("Import/Archiv", frozenset({r"\Seen", r"\Flagged"}))}
    assert b.where("tb2") == {("Import/Archiv/2024", frozenset())}
    assert b.where("e1") == {("Import", frozenset({r"\Seen"}))}  # no flag info: imported as read
    assert c["copied"] == 7 and c["skipped"] == 1 and c["errors"] == 0
    assert any("partial" in line for line in log)

    c = importer.run(b, job["account_b"], "Import", [z, tb, eml], os.path.join(d, "w2"), lambda m: None)
    assert c["copied"] == 0 and c["duplicates"] == 7  # re-import adds nothing


def test_import_outlook_mac_olm():
    import email
    import email.policy
    import zipfile
    from app import importer
    d = tempfile.mkdtemp()
    open(os.path.join(d, "secret.txt"), "w").write("geheim")
    acc = "Accounts/me@example.com/"
    addr = '<emailAddress OPFContactEmailAddressAddress="{}" OPFContactEmailAddressName="{}"/>'
    olm = os.path.join(d, "export.olm")
    with zipfile.ZipFile(olm, "w") as zf:
        zf.writestr(acc + "com.microsoft.__Messages/Inbox/message_00000.xml", f"""<?xml version="1.0"?><emails><email>
            <OPFMessageCopyMessageID>olm1@example.com</OPFMessageCopyMessageID>
            <OPFMessageCopySubject>Rechnung &#228;</OPFMessageCopySubject>
            <OPFMessageCopySentTime>2022-05-26T17:55:40</OPFMessageCopySentTime>
            <OPFMessageCopyFromAddresses>{addr.format("anna@example.com", "Anna")}</OPFMessageCopyFromAddresses>
            <OPFMessageCopyToAddresses>{addr.format("me@example.com", "")}</OPFMessageCopyToAddresses>
            <OPFMessageCopyBody>Hallo</OPFMessageCopyBody>
            <OPFMessageCopyHTMLBody>&lt;p&gt;Hallo&lt;/p&gt;</OPFMessageCopyHTMLBody>
            <OPFMessageGetIsRead>1</OPFMessageGetIsRead>
            <OPFMessageCopyAttachmentList>
              <messageAttachment OPFAttachmentURL="{acc}com.microsoft.__Attachments/r.pdf" OPFAttachmentName="r.pdf" OPFAttachmentContentType="application/pdf"/>
              <messageAttachment OPFAttachmentURL="../secret.txt" OPFAttachmentName="x.txt" OPFAttachmentContentType="text/plain"/>
            </OPFMessageCopyAttachmentList></email></emails>""")
        zf.writestr(acc + "com.microsoft.__Attachments/r.pdf", b"%PDF-1.4 test")
        zf.writestr(acc + "com.microsoft.__Messages/Inbox/Projekte/message_00000.xml", """<emails><email>
            <OPFMessageCopySubject>ohne ID</OPFMessageCopySubject>
            <OPFMessageCopySentTime>2021-01-02T03:04:05</OPFMessageCopySentTime>
            <OPFMessageCopyHTMLBody>&lt;b&gt;nur html&lt;/b&gt;</OPFMessageCopyHTMLBody>
            <OPFMessageGetIsRead>0</OPFMessageGetIsRead></email></emails>""")
        zf.writestr(acc + "Categories.xml", "<categories/>")
        zf.writestr(acc + "com.microsoft.__Messages/Gelöschte Elemente/message_00000.xml", f"""<emails><email>
            <OPFMessageCopyMessageID>olm3@example.com</OPFMessageCopyMessageID>
            <OPFMessageCopyToAddresses>{addr.format("müller@bücher.de", "Jürgen, M.")}</OPFMessageCopyToAddresses>
            </email></emails>""")
        zf.writestr(acc + "com.microsoft.__Messages/Inbox/message_00001.xml", "<emails><email>kaputt")
        zf.writestr(acc + "com.microsoft.__Messages/Gel\u00e4ste/message_00000.xml",  # NFC here, NFD on the server
                    "<emails><email><OPFMessageCopyMessageID>olm4@x</OPFMessageCopyMessageID></email></emails>")

    job = new_job("migrate")
    b = FakeMailbox(["INBOX", "Import/Gela&Awg-ste"])  # "Geläste" in NFD, as written by a Mac client
    c = importer.run(b, job["account_b"], "Import", [olm], os.path.join(d, "w"), lambda m: None)
    assert b.where("olm4@x") == {("Import/Gela&Awg-ste", frozenset({r"\Seen"}))}  # existing folder, no CREATE
    assert c["copied"] == 4 and c["errors"] == 1  # the broken XML is one error, the rest goes on
    to = email.message_from_bytes(next(iter(b.f["Import/Gel&APY-schte Elemente"].values()))[0], policy=email.policy.default)["To"]
    assert to == '"Jürgen, M." <müller@bücher.de>' and to.addresses[0].display_name == "Jürgen, M."
    assert b.where("olm3@example.com") == {("Import/Gel&APY-schte Elemente", frozenset({r"\Seen"}))}  # IMAP UTF-7
    assert not os.path.exists(os.path.join(d, "w"))  # read in place, nothing extracted
    assert b.where("olm1@example.com") == {("Import/Inbox", frozenset({r"\Seen"}))}
    raw = next(iter(b.f["Import/Inbox"].values()))[0]
    m = email.message_from_bytes(raw, policy=email.policy.default)
    assert m["Subject"] == "Rechnung ä" and m["From"] == "Anna <anna@example.com>"
    assert m["Date"] == "Thu, 26 May 2022 17:55:40 +0000"
    assert [p.get_filename() for p in m.iter_attachments()] == ["r.pdf"]  # ../secret.txt not read
    assert m.get_body(("html",)).get_content().strip() == "<p>Hallo</p>"
    sub = next(iter(b.f["Import/Inbox/Projekte"].values()))
    assert sub[1] == set() and b"nur html" in sub[0]

    c = importer.run(b, job["account_b"], "Import", [olm], os.path.join(d, "w2"), lambda m: None)
    assert c["copied"] == 0 and c["errors"] == 1 and c["duplicates"] == 4  # also the one without Message-ID


def test_runs_table_upgrade_keeps_history():
    import sqlite3
    path = os.path.join(tempfile.mkdtemp(), "old.db")
    c = sqlite3.connect(path)
    c.executescript("""CREATE TABLE jobs (id INTEGER PRIMARY KEY);
        CREATE TABLE runs (id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL, copied INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0,
        moved INTEGER DEFAULT 0, flags INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, log TEXT DEFAULT '');
        INSERT INTO jobs VALUES (1); INSERT INTO runs (job_id, started, status, copied, log) VALUES (1, 'x', 'ok', 5, 'alt');""")
    c.commit()
    c.close()
    old = db.DB_PATH
    db.DB_PATH = path
    try:
        db.init()
        db.init()
        r = db.one("SELECT * FROM runs")
        assert (r["job_id"], r["copied"], r["log"], r["done"], r["title"]) == (1, 5, "alt", 0, None)
        db.run("INSERT INTO runs (job_id, title, started, status) VALUES (NULL, 'Import', 'y', 'ok')")
    finally:
        db.DB_PATH = old


def test_notify_only_on_change():
    from app.notify import should_notify
    assert should_notify(None, "fehler") and should_notify("ok", "blockiert")
    assert not should_notify("fehler", "fehler")  # still failing -> no second mail
    assert should_notify("fehler", "warnung")  # different problem
    assert should_notify("blockiert", "ok")  # recovered
    assert not should_notify("ok", "ok") and not should_notify(None, "ok")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_pause_resume_and_stop_a_run():
    import threading
    import time
    os.environ.setdefault("ADMIN_PASSWORD", "x")
    from app import main
    r = main.RunLog(None, "t", "Test")
    main.CONTROL[r.id] = "pause"
    t = threading.Thread(target=r.progress, args=(1, 10, {}))
    t.start()
    time.sleep(0.3)
    assert t.is_alive() and db.one("SELECT status FROM runs WHERE id=?", r.id)["status"] == "pausiert"
    main.CONTROL.pop(r.id)  # resume
    t.join(3)
    assert not t.is_alive()
    r.out("weiter")  # no exception: running again
    main.CONTROL[r.id] = "stop"
    try:
        r.progress(2, 10, {})
        assert False, "should have stopped"
    except main.Stopped:
        pass
    assert r.id not in main.CONTROL
    assert "Pausiert" in r.lines[0] and "Fortgesetzt" in r.lines[1] and "beendet" in r.lines[-1]
