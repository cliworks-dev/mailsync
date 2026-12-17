import os
import sqlite3

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "mailsync.db")

# job_id is NULL for imports, which have a title instead
RUNS = """CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE, title TEXT,
    started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL,
    copied INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, moved INTEGER DEFAULT 0,
    flags INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, log TEXT DEFAULT '',
    done INTEGER DEFAULT 0, total INTEGER DEFAULT 0, params TEXT);"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL,
    security TEXT NOT NULL, username TEXT NOT NULL, password_enc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL,
    account_a INTEGER NOT NULL REFERENCES accounts(id), account_b INTEGER NOT NULL REFERENCES accounts(id),
    include TEXT NOT NULL DEFAULT '', exclude TEXT NOT NULL DEFAULT '',
    schedule_type TEXT NOT NULL DEFAULT 'manual', schedule_value TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1, allow_deletes_once INTEGER NOT NULL DEFAULT 0);
{RUNS}
CREATE TABLE IF NOT EXISTS sync_state (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, key TEXT NOT NULL,
    folder TEXT NOT NULL, flags TEXT NOT NULL, PRIMARY KEY (job_id, key));
CREATE TABLE IF NOT EXISTS sync_folders (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, folder TEXT NOT NULL,
    PRIMARY KEY (job_id, folder));
CREATE TABLE IF NOT EXISTS uid_cache (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, folder TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL, key TEXT NOT NULL,
    PRIMARY KEY (account_id, folder, uid));
CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id, id);
""".replace("{RUNS}", RUNS)


def connect():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        cols = {r["name"]: r for r in c.execute("PRAGMA table_info(runs)")}
        if "title" not in cols or cols["job_id"]["notnull"]:
            # runs of older versions: job_id NOT NULL, no title/done/total -> rebuild (SQLite can't alter that)
            keep = ", ".join(cols)  # every old column still exists in the new table
            c.executescript(f"""PRAGMA foreign_keys = OFF; BEGIN;
                ALTER TABLE runs RENAME TO runs_old; {RUNS}
                INSERT INTO runs ({keep}) SELECT {keep} FROM runs_old; DROP TABLE runs_old;
                CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id, id); COMMIT; PRAGMA foreign_keys = ON;""")
        elif "params" not in cols:
            c.execute("ALTER TABLE runs ADD COLUMN params TEXT")  # import settings, for "Neu starten"


def rows(sql, *args):
    with connect() as c:
        return c.execute(sql, args).fetchall()


def one(sql, *args):
    with connect() as c:
        return c.execute(sql, args).fetchone()


def run(sql, *args):
    with connect() as c:
        return c.execute(sql, args).lastrowid


# --- UID cache: (account, folder, uidvalidity) -> {uid: message key} ---

def cache_load(account_id, folder, uidvalidity):
    with connect() as c:
        c.execute("DELETE FROM uid_cache WHERE account_id=? AND folder=? AND uidvalidity<>?",
                  (account_id, folder, uidvalidity))
        rows = c.execute("SELECT uid, key FROM uid_cache WHERE account_id=? AND folder=?",
                         (account_id, folder)).fetchall()
    return {r["uid"]: r["key"] for r in rows}


def cache_update(account_id, folder, uidvalidity, added, removed):
    with connect() as c:
        c.executemany("INSERT OR REPLACE INTO uid_cache VALUES (?,?,?,?,?)",
                      [(account_id, folder, uidvalidity, u, k) for u, k in added.items()])
        c.executemany("DELETE FROM uid_cache WHERE account_id=? AND folder=? AND uid=?",
                      [(account_id, folder, u) for u in removed])


def forget_account(account_id):
    """Account now points to another mailbox: its UID cache and every job's sync state are stale
    (an old state would make the new mailbox look like everything was deleted)."""
    with connect() as c:
        c.execute("DELETE FROM uid_cache WHERE account_id=?", (account_id,))
        for t in ("sync_state", "sync_folders"):
            c.execute(f"DELETE FROM {t} WHERE job_id IN "
                      "(SELECT id FROM jobs WHERE account_a=? OR account_b=?)", (account_id, account_id))


# --- bidirectional state: what both sides looked like after the last run ---

def state_load(job_id):
    state = {r["key"]: (r["folder"], frozenset(r["flags"].split()))
             for r in rows("SELECT key, folder, flags FROM sync_state WHERE job_id=?", job_id)}
    folders = {r["folder"] for r in rows("SELECT folder FROM sync_folders WHERE job_id=?", job_id)}
    return state, folders


def state_save(job_id, state, folders):
    with connect() as c:
        c.execute("DELETE FROM sync_state WHERE job_id=?", (job_id,))
        c.execute("DELETE FROM sync_folders WHERE job_id=?", (job_id,))
        c.executemany("INSERT INTO sync_state VALUES (?,?,?,?)",
                      [(job_id, k, f, " ".join(sorted(fl))) for k, (f, fl) in state.items()])
        c.executemany("INSERT INTO sync_folders VALUES (?,?)", [(job_id, f) for f in folders])


if __name__ == "__main__":
    # Watchtower pre-update hook (python -m app.db): exit 75 postpones the update while a run is active
    import sys
    sys.exit(75 if one("SELECT 1 FROM runs WHERE status IN ('läuft', 'pausiert')") else 0)
