"""Sync engine. Modes:
  migrate        A -> B, copy missing messages, never delete
  mirror         A -> B, B becomes an exact copy of A (copies, moves, flags, deletes)
  bidirectional  A <-> B, changes on either side (new/delete/move/flags) are applied to the other
Messages are matched by Message-ID (fallback: header hash), folders by logical name.
"""
import fnmatch
from collections import defaultdict, namedtuple

from . import db
from .imap import decode_mutf7

Msg = namedtuple("Msg", "folder uid flags")

SPECIALS = (r"\Sent", r"\Trash", r"\Drafts", r"\Junk", r"\Archive", r"\All")
# Virtual folders (Gmail "Markiert"/"Wichtig") only show mails that live elsewhere -> never synced
VIRTUAL = {r"\flagged", r"\important"}
# Fallback for servers without SPECIAL-USE (only top-level folders, compared lowercased + decoded)
GUESS = {
    r"\Sent": {"sent", "sent items", "sent messages", "sent mail", "gesendet", "gesendete elemente",
               "gesendete objekte", "gesendete nachrichten"},
    r"\Trash": {"trash", "deleted items", "deleted messages", "papierkorb", "gelöschte elemente",
                "gelöschte objekte", "gelöscht"},
    r"\Drafts": {"drafts", "entwürfe", "entwurf"},
    r"\Junk": {"junk", "spam", "junk e-mail", "junk-e-mail", "junk email"},
    r"\Archive": {"archive", "archiv"},
}
MIN_DELETES_FOR_GUARD = 20


class SafetyError(Exception):
    pass


class Folders:
    """Maps logical folder names (INBOX, \\Sent, Projekte/Kunde) to a server's real names."""

    def __init__(self, entries):
        entries = [e for e in entries if not e[2] & VIRTUAL]
        self.delim = next((d for _, d, _ in entries if d), "/")
        names = [n for n, _, _ in entries if n.upper() != "INBOX"]
        p = "INBOX" + self.delim
        self.prefix = p if names and all(n[:len(p)].upper() == p for n in names) else ""
        self.real = {}  # logical -> real
        taken = set()
        for special in SPECIALS:
            for name, _, flags in entries:
                if special.lower() in flags and name not in taken:
                    self.real[special] = name
                    taken.add(name)
                    break
        for name, delim, _ in entries:
            if name in taken:
                continue
            if name.upper() == "INBOX":
                lg = "INBOX"
            else:
                rel = name[len(self.prefix):] if self.prefix and name[:len(self.prefix)].upper() == self.prefix else name
                parts = rel.split(delim) if delim else [rel]
                guess = next((s for s, g in GUESS.items() if len(parts) == 1 and s not in self.real
                              and decode_mutf7(rel).lower() in g), None)
                lg = guess or "/".join(parts)
            self.real.setdefault(lg, name)

    def name_for(self, lg, src_name, src_delim):
        """Real name to create for logical folder lg (src_name is the other side's real name)."""
        if lg.startswith("\\"):
            path = [src_name.split(src_delim)[-1] if src_delim else src_name]
        else:
            path = lg.split("/")
        return self.prefix + self.delim.join(path)


def _patterns(s):
    return [p.strip().lower() for p in s.replace("\n", ",").split(",") if p.strip()]


def _wanted(fa, fb, include, exclude, log, both_ways):
    """-> (wanted logicals on A, on B). A filter matching a folder's name on either side applies to
    both sides, so e.g. excluding "Sent" also excludes "Gesendete Elemente" on the other side."""
    inc, exc = _patterns(include), _patterns(exclude)

    def match(lg, pats):
        names = {decode_mutf7(n).lower() for n in (lg, fa.real.get(lg), fb.real.get(lg)) if n}
        return any(fnmatch.fnmatchcase(n, p) for n in names for p in pats)

    def conflict(lg, f, src):
        """Why lg can't be created on f (None if it exists there or can be created)."""
        if lg in f.real:
            return None
        # a name part containing the target's delimiter would turn into a subfolder there
        if not lg.startswith("\\") and any(f.delim in p for p in lg.split("/")):
            return "enthält das Trennzeichen der anderen Seite"
        # e.g. A has "Spam" (\Junk) and a plain "Junk", B's "Junk" is its \Junk: merging both into
        # one real folder would make mails move back and forth
        name = f.name_for(lg, src.real[lg], src.delim)
        if any(n.lower() == name.lower() for n in f.real.values()):
            return f"{decode_mutf7(name)} gibt es auf der anderen Seite schon als anderen Ordner"
        return None

    ok = set()
    for lg in fa.real.keys() | fb.real.keys():
        if (inc and not match(lg, inc)) or match(lg, exc):
            continue
        why = conflict(lg, fb, fa) or (both_ways and conflict(lg, fa, fb))
        if why:
            log(f"Ordner übersprungen: {decode_mutf7(lg)} {why}")
            continue
        ok.add(lg)
    return ok & fa.real.keys(), ok & fb.real.keys()


def _ensure(mb, f, lg, src_f, log):
    if lg not in f.real:
        name = f.name_for(lg, src_f.real[lg], src_f.delim)
        log(f"Ordner anlegen: {decode_mutf7(name)}")
        mb.create_folder(name)
        f.real[lg] = name


def snapshot(mb, account_id, f, logicals, log=lambda m: None):
    """-> {key: Msg} for all messages in the given logical folders. Uses the UID cache so only
    headers of new messages are fetched."""
    out = {}
    # \All (Gmail "Alle Nachrichten") last, so a mail found in a real folder too is assigned there
    for lg in sorted(logicals, key=lambda lg: (lg == r"\All", lg)):
        real = f.real[lg]
        flags = mb.fetch_flags(real)
        uv = mb.get_uidvalidity(real)  # folder is selected already -> no second SELECT
        cache = db.cache_load(account_id, real, uv)
        new = [u for u in flags if u not in cache]
        if new:
            log(f"Ordner {decode_mutf7(real)}: {len(new)} Mails einlesen")
        added = mb.fetch_keys(real, new) if new else {}
        removed = [u for u in cache if u not in flags]
        db.cache_update(account_id, real, uv, added, removed)
        cache.update(added)
        for uid in sorted(flags):
            key = cache.get(uid)
            # ponytail: duplicates (same Message-ID twice) are synced once; first folder/uid wins
            if key and key not in out:
                out[key] = Msg(lg, uid, flags[uid])
    return out


# --- planning: pure functions returning (actions, new_state) ---
# actions: ("copy", side, key, msg)        copy msg from `side` to the other side, same folder
#          ("delete", side, key, msg)      delete msg on `side`
#          ("move", side, key, msg, dest)  move msg on `side` to logical folder dest
#          ("flags", side, key, msg, add, remove)

def _flag_actions(side, key, msg, target):
    if msg.flags != target:
        return [("flags", side, key, msg, target - msg.flags, msg.flags - target)]
    return []


def plan_bidirectional(sa, sb, state):
    actions, new_state = [], {}
    for key in sa.keys() | sb.keys():
        a, b, st = sa.get(key), sb.get(key), state.get(key)
        if a and b:
            folder = a.folder
            if a.folder != b.folder:
                b_moved = st is not None and b.folder != st[0] and a.folder == st[0]
                folder = b.folder if b_moved else a.folder  # on conflict / first run A wins
                if b_moved:
                    actions.append(("move", "a", key, a, folder))
                else:
                    actions.append(("move", "b", key, b, folder))
            if st is None:
                flags = a.flags | b.flags
            else:
                base = st[1]
                flags = (base | (a.flags - base) | (b.flags - base)) - (base - a.flags) - (base - b.flags)
            actions += _flag_actions("a", key, a, flags) + _flag_actions("b", key, b, flags)
            new_state[key] = (folder, flags)
        else:
            side, msg = ("a", a) if a else ("b", b)
            if st is not None:
                actions.append(("delete", side, key, msg))  # was synced before -> deleted on the other side
                new_state[key] = st                          # kept until the delete succeeded
            else:
                actions.append(("copy", side, key, msg))
                new_state[key] = (msg.folder, msg.flags)
    return actions, new_state


def plan_oneway(sa, sb, mirror):
    actions = []
    for key, a in sa.items():
        b = sb.get(key)
        if b is None:
            actions.append(("copy", "a", key, a))
        elif mirror:
            if a.folder != b.folder:
                actions.append(("move", "b", key, b, a.folder))
            actions += _flag_actions("b", key, b, a.flags)
    if mirror:
        actions += [("delete", "b", key, b) for key, b in sb.items() if key not in sa]
    return actions


# --- execution ---

def actions_keys(actions, kind):
    return {x[2] for x in actions if x[0] == kind}


def run(job, a, b, log, progress=lambda done, total, count: None):
    """Run one sync of `job` between connected Mailboxes a and b. Returns counters.
    progress(done, total, count) is called after every planned action."""
    mode = job["mode"]
    fa = Folders(a.list_folders())
    fb = Folders(b.list_folders())
    wa, wb = _wanted(fa, fb, job["include"], job["exclude"], log,
                     both_ways=(mode == "bidirectional"))
    count = defaultdict(int)
    folder_deletes = []

    if mode == "bidirectional":
        state, known_folders = db.state_load(job["id"])
        for lg in sorted(wa ^ wb):
            have, miss = ("a", "b") if lg in wa else ("b", "a")
            if lg in known_folders:  # synced before and now gone on one side -> folder was deleted
                if lg != "INBOX" and not lg.startswith("\\"):
                    folder_deletes.append((have, lg))
            elif miss == "b":
                _ensure(b, fb, lg, fa, log)
            else:
                _ensure(a, fa, lg, fb, log)
        sa = snapshot(a, job["account_a"], fa, wa, log)
        sb = snapshot(b, job["account_b"], fb, wb, log)
        actions, new_state = plan_bidirectional(sa, sb, state)
        guard_base = len(state)
    else:
        for lg in sorted(wa):
            _ensure(b, fb, lg, fa, log)
        sa = snapshot(a, job["account_a"], fa, wa, log)
        sb = snapshot(b, job["account_b"], fb, wb | wa, log)
        actions = plan_oneway(sa, sb, mirror=(mode == "mirror"))
        guard_base = len(sb)

    n_del = sum(1 for x in actions if x[0] == "delete")
    log(f"Plan: {len(sa)} Mails in A, {len(sb)} in B, {len(actions)} Aktionen ({n_del} Löschungen)")
    if n_del > MIN_DELETES_FOR_GUARD and n_del > guard_base / 2 and not job["allow_deletes_once"]:
        raise SafetyError(f"Abbruch: {n_del} von {guard_base} Mails würden gelöscht. Wenn das gewollt ist, "
                          f"„Löschungen einmalig erlauben“ klicken und erneut ausführen.")

    sides = {"a": (a, fa), "b": (b, fb)}
    other = {"a": "b", "b": "a"}
    failed = set()
    done = 0
    progress(done, len(actions), count)

    def tick(n):
        nonlocal done
        done += n
        progress(done, len(actions), count)

    def attempt(keys, what, fn):
        try:
            fn()
            count[what] += len(keys)
        except Exception as e:
            count["errors"] += 1
            failed.update(keys)
            log(f"FEHLER {what}: {e}")
        tick(len(keys))  # folder deletes have no keys and are not part of the plan

    # copies
    for act in actions:
        if act[0] != "copy":
            continue
        _, side, key, msg = act
        (src, sf), (dst, df) = sides[side], sides[other[side]]

        def copy(src=src, sf=sf, dst=dst, df=df, side=side, msg=msg):
            _ensure(dst, df, msg.folder, sf, log)
            raw, flags, date = src.fetch_raw(sf.real[msg.folder], msg.uid)
            dst.append(df.real[msg.folder], raw, flags, date)
        attempt([key], "copied", copy)

    # moves and deletes, grouped per folder
    groups = defaultdict(list)
    for act in actions:
        if act[0] == "move":
            groups[("move", act[1], act[3].folder, act[4])].append(act)
        elif act[0] == "delete":
            groups[("delete", act[1], act[3].folder, None)].append(act)
    for (kind, side, folder, dest), acts in groups.items():
        mb, f = sides[side]
        keys = [x[2] for x in acts]
        uids = [x[3].uid for x in acts]
        if kind == "move":
            def move(mb=mb, f=f, side=side, folder=folder, dest=dest, uids=uids):
                _ensure(mb, f, dest, sides[other[side]][1], log)
                mb.move(f.real[folder], uids, f.real[dest])
            attempt(keys, "moved", move)
        else:
            attempt(keys, "deleted", lambda mb=mb, f=f, folder=folder, uids=uids: mb.delete(f.real[folder], uids))

    # flags (after moves, uids may have changed -> skip messages that were moved this run)
    moved = actions_keys(actions, "move")
    for act in actions:
        if act[0] == "flags":
            _, side, key, msg, add, remove = act
            if key in moved:
                tick(1)
                continue  # next run applies the flags at the new location
            mb, f = sides[side]
            attempt([key], "flags", lambda mb=mb, f=f, msg=msg, add=add, remove=remove:
                    mb.set_flags(f.real[msg.folder], msg.uid, add, remove))

    if mode == "bidirectional":
        for key in actions_keys(actions, "delete") - failed:
            new_state.pop(key, None)
        for key in moved - failed:
            # flags were not applied yet -> keep the old flag baseline so the next run applies them
            if key in state:
                new_state[key] = (new_state[key][0], state[key][1])
            else:
                new_state.pop(key, None)
        for key in failed:  # retry next run from the old baseline
            if key in state:
                new_state[key] = state[key]
            else:
                new_state.pop(key, None)
        for side, lg in sorted(folder_deletes, key=lambda x: -x[1].count("/")):
            mb, f = sides[side]
            if mb.fetch_flags(f.real[lg]):  # never DELETE a non-empty folder (it would drop its mails)
                log(f"Ordner {decode_mutf7(f.real[lg])} nicht gelöscht: enthält noch Mails")
                continue
            log(f"Ordner löschen: {decode_mutf7(f.real[lg])}")
            attempt([], "folders_deleted", lambda mb=mb, f=f, lg=lg: (mb.delete_folder(f.real[lg]), f.real.pop(lg)))
        known = {lg for lg in fa.real.keys() & fb.real.keys() if lg in wa | wb}
        db.state_save(job["id"], new_state, known)

    log("Fertig: " + ", ".join(f"{k}={v}" for k, v in sorted(count.items())) if count else "Fertig: keine Änderungen")
    return count
