"""Import mail files into an IMAP account: Outlook .pst, Outlook for Mac .olm, Apple Mail (.mbox export or .emlx),
.mbox / Thunderbird folders, .eml, and .zip archives of those. Folder structure is kept below `base`.
Messages already in the target folder (same Message-ID) are skipped, so re-importing is safe."""
import datetime
import email.message
import email.parser
import email.utils
import hashlib
import mailbox
import os
import plistlib
import re
import subprocess
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

from .imap import decode_mutf7, encode_mutf7, message_key
from .sync import Folders, snapshot

# Apple Mail .emlx flag bits
EMLX_FLAGS = {1 << 0: r"\Seen", 1 << 2: r"\Answered", 1 << 4: r"\Flagged", 1 << 6: r"\Draft"}
EMLX_DELETED = 1 << 1
# Thunderbird X-Mozilla-Status bits
MOZ_FLAGS = {0x1: r"\Seen", 0x2: r"\Answered", 0x4: r"\Flagged"}
MOZ_DELETED = 0x8


def _unwrap(d):
    """An archive often holds one wrapper folder ("Export/..."): don't turn it into a mail folder."""
    entries = os.listdir(d)
    while len(entries) == 1 and os.path.isdir(os.path.join(d, entries[0])) and not entries[0].endswith(".mbox"):
        d = os.path.join(d, entries[0])
        entries = os.listdir(d)
    return d


def _expand(upload, work, log):
    """-> directory or file to scan for this upload."""
    name = os.path.basename(upload).lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(upload) as z:
            z.extractall(work)  # strips absolute paths and ".." from member names
        return _unwrap(work)
    if name.endswith(".pst") or name.endswith(".ost"):
        log(f"{os.path.basename(upload)}: PST wird umgewandelt …")
        os.makedirs(work, exist_ok=True)  # readpst does not create it
        try:
            # -e: one .eml per message in the PST's folder structure, -t e: only mails (no contacts/calendar)
            subprocess.run(["readpst", "-q", "-e", "-8", "-b", "-t", "e", "-o", work, upload],
                           check=True, capture_output=True)
        except FileNotFoundError:
            raise RuntimeError("readpst ist nicht installiert (Paket pst-utils)")
        except subprocess.CalledProcessError as e:
            detail = (e.stderr + e.stdout).decode(errors="replace").strip()[-300:] or f"Exit-Code {e.returncode}"
            raise RuntimeError(f"{os.path.basename(upload)} ließ sich nicht lesen. Ist es eine gültige, "
                               f"nicht passwortgeschützte PST-Datei? ({detail})")
        return _unwrap(work)
    return upload


def _is_mbox(path):
    with open(path, "rb") as f:
        return f.read(5) == b"From "


def _folder(rel_dir, filename=None):
    """Folder parts for a file: Apple "A.mbox/B.mbox/<uuid>/Data/..." -> [A, B]; Thunderbird
    "Inbox.sbd/Sub" -> [Inbox, Sub]; otherwise the directory names."""
    parts = [p for p in rel_dir.replace("\\", "/").split("/") if p and p != "."]
    if filename:
        parts.append(filename)
    apple = [p[:-5] for p in parts if p.endswith(".mbox")]
    return apple or [p[:-4] if p.endswith(".sbd") else p for p in parts]


def collect(upload, work, log):
    """-> [(folder parts, kind, path)] with kind eml / emlx / mbox; partial .emlx are counted as skipped."""
    root = _expand(upload, work, log)
    if os.path.isfile(root):
        name = os.path.basename(root)
        if name.lower().endswith(".olm"):  # Outlook for Mac: a zip of XML files, read in place (can be huge)
            z = zipfile.ZipFile(root)
            items = []
            for m in z.namelist():
                parts = m.split("/")
                if "com.microsoft.__Messages" in parts and re.fullmatch(r"message_\d+\.xml", parts[-1]):
                    items.append((parts[parts.index("com.microsoft.__Messages") + 1:-1], "olm", (z, m)))
            return sorted(items, key=lambda i: i[2][1]), 0
        if name.lower().endswith((".eml", ".emlx")):
            return [([], "emlx" if name.lower().endswith(".emlx") else "eml", root)], 0
        if _is_mbox(root):
            return [(_folder("", re.sub(r"\.mbox$", "", name, flags=re.I) + ".mbox"), "mbox", root)], 0
        raise RuntimeError(f"{name}: unbekanntes Format")
    items, partial = [], 0
    for d, dirs, files in os.walk(root):
        dirs.sort()
        rel = os.path.relpath(d, root)
        for name in sorted(files):
            path, low = os.path.join(d, name), name.lower()
            if low.endswith(".partial.emlx"):
                partial += 1
            elif low.endswith(".emlx"):
                items.append((_folder(rel), "emlx", path))
            elif low.endswith(".eml"):
                items.append((_folder(rel), "eml", path))
            elif low == "mbox" and _is_mbox(path):  # Apple Mail export: X.mbox/mbox
                items.append((_folder(rel), "mbox", path))
            elif "." not in name or low.endswith(".mbox"):
                if os.path.getsize(path) and _is_mbox(path):  # Thunderbird folder file / plain mbox
                    items.append((_folder(rel, name), "mbox", path))
    return items, partial


def _header_flags(raw):
    """Flags from Status/X-Status or X-Mozilla-Status; None if the file says nothing."""
    h = email.parser.BytesHeaderParser().parsebytes(raw)
    if h.get("X-Mozilla-Status"):
        try:
            bits = int(h["X-Mozilla-Status"].strip(), 16)
        except ValueError:
            return None
        return None if bits & MOZ_DELETED else {f for b, f in MOZ_FLAGS.items() if bits & b}
    if h.get("Status") is None and h.get("X-Status") is None:
        return None
    s = (h.get("Status") or "") + (h.get("X-Status") or "")
    if "D" in s:
        return None
    return {f for c, f in (("R", r"\Seen"), ("A", r"\Answered"), ("F", r"\Flagged")) if c in s}


def _olm_addresses(e, tag):
    out = []
    for a in e.findall(f"{tag}/emailAddress"):
        name, addr = a.get("OPFContactEmailAddressName") or "", (a.get("OPFContactEmailAddressAddress") or "").strip()
        if addr:
            # not formataddr: it rejects non-ASCII addresses (müller@…); the header parser encodes them
            out.append(f'"{email.utils.quote(name)}" <{addr}>' if name and name != addr else addr)
    return ", ".join(out)


def _olm_message(e, z):
    """Rebuild a MIME message from one Outlook for Mac <email> element."""
    text = lambda tag: (e.findtext(tag) or "").strip()
    m = email.message.EmailMessage()
    for header, tag in (("From", "OPFMessageCopyFromAddresses"), ("To", "OPFMessageCopyToAddresses"),
                        ("Cc", "OPFMessageCopyCCAddresses"), ("Bcc", "OPFMessageCopyBCCAddresses")):
        if v := _olm_addresses(e, tag):
            m[header] = v
    if v := text("OPFMessageCopySubject"):
        m["Subject"] = v
    if v := text("OPFMessageCopySentTime") or text("OPFMessageCopyReceivedTime"):
        try:  # stored without zone, in UTC
            m["Date"] = email.utils.format_datetime(
                datetime.datetime.fromisoformat(v[:19]).replace(tzinfo=datetime.timezone.utc))
        except ValueError:
            pass
    if v := text("OPFMessageCopyMessageID"):
        m["Message-ID"] = v if v.startswith("<") else f"<{v}>"
    body, html = e.findtext("OPFMessageCopyBody") or "", e.findtext("OPFMessageCopyHTMLBody") or ""
    m.set_content(body or ("" if html else " "))
    if html:
        if body:
            m.add_alternative(html, subtype="html")
        else:
            m.set_content(html, subtype="html")
    for a in e.findall("OPFMessageCopyAttachmentList/messageAttachment"):
        url = a.get("OPFAttachmentURL") or ""  # member of the same archive
        try:
            data = z.read(url)
        except KeyError:
            continue
        maintype, _, subtype = (a.get("OPFAttachmentContentType") or "application/octet-stream").partition("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream",
                         filename=a.get("OPFAttachmentName") or url.rsplit("/", 1)[-1],
                         cid=f"<{a.get('OPFAttachmentContentID')}>" if a.get("OPFAttachmentContentID") else None)
    # fixed boundaries: same bytes on every import, so mails without Message-ID are still recognised
    seed = hashlib.sha1(ET.tostring(e)).hexdigest()[:16]
    for i, part in enumerate(p for p in m.walk() if p.is_multipart()):
        part.set_boundary(f"olm-{seed}-{i}")
    read = text("OPFMessageGetIsRead")
    return bytes(m), (None if not read else {r"\Seen"} if read in ("1", "true") else set())


def messages(kind, path):
    """Yield (raw bytes, flags or None, deleted)."""
    if kind == "olm":
        z, member = path
        for e in ET.fromstring(z.read(member)).iter("email"):
            raw, flags = _olm_message(e, z)
            yield raw, flags, False
        return
    if kind == "mbox":
        box = mailbox.mbox(path, create=False)
        try:
            for key in box.keys():
                raw = box.get_bytes(key)
                yield raw, _header_flags(raw), False
        finally:
            box.close()
        return
    with open(path, "rb") as f:
        data = f.read()
    if kind == "emlx":
        first, _, rest = data.partition(b"\n")
        n = int(first.strip())
        raw, meta = rest[:n], rest[n:]
        try:
            bits = int(plistlib.loads(meta).get("flags", 0))
        except Exception:
            yield raw, None, False
            return
        yield raw, {f for b, f in EMLX_FLAGS.items() if bits & b}, bool(bits & EMLX_DELETED)
        return
    yield data, _header_flags(data), False


def count(kind, path):
    if kind != "mbox":
        return 1
    box = mailbox.mbox(path, create=False)
    try:
        return len(box)
    finally:
        box.close()


def run(mb, account_id, base, uploads, work, log, progress=lambda done, total, count: None):
    """Import the uploaded files into folders below `base` on Mailbox mb. Returns counters."""
    items, skipped = [], 0
    for i, up in enumerate(uploads):
        found, partial = collect(up, os.path.join(work, f"x{i}"), log)
        items += found
        skipped += partial
    if skipped:
        log(f"{skipped} Apple-Mail-Dateien (.partial.emlx) übersprungen: ihre Anhänge liegen getrennt. "
            "In Apple Mail stattdessen „Postfach > Postfach exportieren…“ verwenden.")
    total = sum(count(kind, path) for _, kind, path in items)
    log(f"{total} Mails in {len({tuple(p) for p, _, _ in items})} Ordnern gefunden")
    c = {"copied": 0, "errors": 0}
    if skipped:
        c["skipped"] = skipped
    done = 0
    progress(done, total, c)

    f = Folders(mb.list_folders())
    # logical names are in the server's encoding (modified UTF-7), like those from list_folders
    # macOS writes "ü" as "u" + "¨" (NFD); servers and other clients mostly use one character (NFC)
    nfc = lambda s: unicodedata.normalize("NFC", s)
    base_parts = [encode_mutf7(nfc(p.replace(f.delim, "_"))) for p in base.split("/") if p.strip()]
    existing = {nfc(decode_mutf7(lg)): lg for lg in f.real}  # so an existing folder is found either way
    known = {}  # logical folder -> keys already there
    for parts, kind, path in items:
        lg = "/".join(base_parts + [encode_mutf7(nfc(p.replace(f.delim, "_").replace("/", "_"))) for p in parts]) or "INBOX"
        lg = existing.get(nfc(decode_mutf7(lg)), lg)
        if lg not in known:
            if lg not in f.real:
                name = f.name_for(lg, None, None)
                log(f"Ordner anlegen: {decode_mutf7(name)}")
                mb.create_folder(name)
                f.real[lg] = name
            known[lg] = set(snapshot(mb, account_id, f, {lg}))
        try:  # an unreadable file (or OLM message) is one error, not the end of the import
            for raw, flags, deleted in messages(kind, path):
                done += 1
                if deleted:
                    continue
                raw = re.sub(rb"\r?\n", b"\r\n", raw)  # IMAP sizes count CRLF; also keeps keys stable
                key = message_key(raw.split(b"\r\n\r\n", 1)[0], str(len(raw)))
                if key in known[lg]:
                    c["duplicates"] = c.get("duplicates", 0) + 1
                else:
                    try:
                        h = email.parser.BytesHeaderParser().parsebytes(raw)
                        try:
                            date = email.utils.parsedate_to_datetime(h["Date"]) if h["Date"] else None
                        except (TypeError, ValueError):
                            date = None
                        # no flag info (e.g. PST): an archive is read mail, not thousands of new ones
                        mb.append(f.real[lg], raw, {r"\Seen"} if flags is None else flags, date)
                        known[lg].add(key)
                        c["copied"] += 1
                    except Exception as e:
                        c["errors"] += 1
                        if c["errors"] <= 20:
                            log(f"FEHLER {decode_mutf7(f.real[lg])}: {e}")
                progress(done, total, c)
        except Exception as e:
            c["errors"] += 1
            if c["errors"] <= 20:
                log(f"FEHLER beim Lesen von {path[1] if kind == 'olm' else os.path.basename(path)}: {e}")
    progress(total, total, c)
    for z in {path[0] for _, kind, path in items if kind == "olm"}:
        z.close()
    log(f"Fertig: {c['copied']} importiert, {c.get('duplicates', 0)} schon vorhanden, {c['errors']} Fehler")
    return c
