"""Thin imaplib wrapper. Folder names are kept in their raw (modified UTF-7) form."""
import base64
import email.parser
import hashlib
import imaplib
import re
import ssl

# Only these flags are synchronised; keywords/\Recent/\Deleted are left alone.
SYNC_FLAGS = {f.lower(): f for f in (r"\Seen", r"\Answered", r"\Flagged", r"\Draft")}

LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')


class ImapError(Exception):
    pass


def decode_mutf7(s):
    def dec(m):
        b = m.group(1)
        if not b:
            return "&"
        b = b.replace(",", "/") + "=" * (-len(b) % 4)
        return base64.b64decode(b).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", dec, s)


def encode_mutf7(s):
    """IMAP folder name encoding (RFC 3501 modified UTF-7)."""
    def enc(m):
        if m.group() == "&":
            return "&-"
        return "&" + base64.b64encode(m.group().encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-"
    return re.sub(r"&|[^\x20-\x7e]+", enc, s)


def quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(s):
    return re.sub(r"\\(.)", r"\1", s[1:-1]) if s.startswith('"') else s


def message_key(header_bytes, size):
    """Stable identity of a message across mailboxes: Message-ID, else a header hash."""
    h = email.parser.BytesHeaderParser().parsebytes(header_bytes)
    mid = "".join(str(h.get("Message-ID", "")).split())
    if mid:
        return mid
    raw = "|".join(str(h.get(k, "")) for k in ("Date", "From", "Subject")) + f"|{size}"
    return "h:" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _items(data):
    """Yield (meta_bytes, literal_or_None) per FETCH response; meta includes trailing parts."""
    out = []
    for item in data:
        if isinstance(item, tuple):
            out.append([item[0], item[1]])
        elif item and out and item.strip() and not re.match(rb"\d+ \(", item):
            out[-1][0] += item          # tail of previous response, e.g. b' UID 5)'
        elif item:
            out.append([item, None])
    return out


def _flags(meta):
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    names = m.group(1).decode().split() if m else []
    return frozenset(SYNC_FLAGS[f.lower()] for f in names if f.lower() in SYNC_FLAGS)


class Mailbox:
    def __init__(self, host, port, security, username, password, timeout=60):
        ctx = ssl.create_default_context()
        if security == "ssl":
            self.c = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=timeout)
        else:
            self.c = imaplib.IMAP4(host, port, timeout=timeout)
            if security == "starttls":
                self.c.starttls(ssl_context=ctx)
        self._ok(self.c.login(username, password), "LOGIN")
        self.caps = set(self._ok(self.c.capability(), "CAPABILITY")[0].decode().upper().split())
        self.selected = None

    @staticmethod
    def _ok(res, what):
        typ, data = res
        if typ != "OK":
            raise ImapError(f"{what} fehlgeschlagen: {data}")
        return data

    def _uid(self, *args):
        return self._ok(self.c.uid(*args), "UID " + args[0])

    def close(self):
        try:
            self.c.logout()
        except Exception:
            pass

    def select(self, folder, force=False):
        if force or self.selected != folder:
            self.selected = None
            data = self._ok(self.c.select(quote(folder)), f"SELECT {folder}")
            self.exists = int(data[0] or 0)
            self.uidvalidity = int(self.c.response("UIDVALIDITY")[1][0])
            self.selected = folder

    def list_folders(self):
        """-> [(name, delimiter, {lowercased flags})] of selectable folders."""
        out = []
        for item in self._ok(self.c.list(), "LIST"):
            line, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
            m = LIST_RE.match(line or b"")
            if not m:
                continue
            flags = set(m.group("flags").decode().lower().split())
            if flags & {"\\noselect", "\\nonexistent"}:
                continue
            delim = None if m.group("delim") == b"NIL" else _unquote(m.group("delim").decode())
            name = literal.decode() if literal is not None else _unquote(m.group("name").decode())
            out.append((name, delim, flags))
        return out

    def create_folder(self, name):
        self._ok(self.c.create(quote(name)), f"CREATE {name}")
        self.c.subscribe(quote(name))

    def delete_folder(self, name):
        if self.selected == name:
            self.c.close()
            self.selected = None
        self._ok(self.c.delete(quote(name)), f"DELETE {name}")

    def get_uidvalidity(self, folder):
        self.select(folder)
        return self.uidvalidity

    def fetch_flags(self, folder):
        """-> {uid: frozenset(flags)} for every message in the folder."""
        self.select(folder, force=True)
        if not self.exists:
            return {}
        out = {}
        for meta, _ in _items(self._uid("FETCH", "1:*", "(UID FLAGS)")):
            m = re.search(rb"UID (\d+)", meta)
            if m:
                out[int(m.group(1))] = _flags(meta)
        return out

    def fetch_keys(self, folder, uids):
        """-> {uid: message key}"""
        self.select(folder)
        out = {}
        for i in range(0, len(uids), 200):
            chunk = ",".join(map(str, uids[i:i + 200]))
            data = self._uid("FETCH", chunk,
                             "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)])")
            for meta, literal in _items(data):
                uid, size = re.search(rb"UID (\d+)", meta), re.search(rb"RFC822\.SIZE (\d+)", meta)
                if uid and literal is not None:
                    out[int(uid.group(1))] = message_key(literal, size.group(1).decode() if size else "")
        return out

    def fetch_raw(self, folder, uid):
        """-> (raw bytes, flags, internaldate string)"""
        self.select(folder)
        for meta, literal in _items(self._uid("FETCH", str(uid), "(UID FLAGS INTERNALDATE BODY.PEEK[])")):
            if literal is not None:
                date = re.search(rb'INTERNALDATE ("[^"]+")', meta)
                return literal, _flags(meta), date.group(1).decode() if date else None
        raise ImapError(f"Nachricht UID {uid} in {folder} nicht mehr vorhanden")

    def append(self, folder, raw, flags, date):
        self._ok(self.c.append(quote(folder), "(" + " ".join(sorted(flags)) + ")" if flags else None,
                               date, raw), f"APPEND {folder}")

    def delete(self, folder, uids):
        self.select(folder)
        uidset = ",".join(map(str, uids))
        self._uid("STORE", uidset, "+FLAGS.SILENT", r"(\Deleted)")
        if "UIDPLUS" in self.caps:
            self._uid("EXPUNGE", uidset)
        else:
            # ponytail: plain EXPUNGE also removes other \Deleted mails in this folder (servers without UIDPLUS)
            self._ok(self.c.expunge(), "EXPUNGE")

    def move(self, folder, uids, dest):
        self.select(folder)
        uidset = ",".join(map(str, uids))
        if "MOVE" in self.caps:
            self._uid("MOVE", uidset, quote(dest))
        else:
            self._uid("COPY", uidset, quote(dest))
            self.delete(folder, uids)

    def set_flags(self, folder, uid, add, remove):
        self.select(folder)
        if add:
            self._uid("STORE", str(uid), "+FLAGS.SILENT", "(" + " ".join(sorted(add)) + ")")
        if remove:
            self._uid("STORE", str(uid), "-FLAGS.SILENT", "(" + " ".join(sorted(remove)) + ")")
