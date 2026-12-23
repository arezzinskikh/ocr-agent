"""SQLite-backed document library + OCR result cache.

Replaces the old layout (one JSON file per document under .library/, one JSON file per
cached result under .cache/). That worked for a handful of documents but doesn't scale:
every /api/docs call had to open and parse every file in .library/, and nothing protected
concurrent writers from stepping on each other. WAL mode lets several processes (multiple
API containers and worker containers sharing one volume) read and write the same file
concurrently without corrupting it.
"""
import json, os, re, sqlite3, threading, time
from pathlib import Path

DB_PATH = Path(os.environ.get("OCR_DB_PATH", Path(__file__).resolve().parent.parent / ".data" / "app.db"))
LEGACY_LIBRARY = Path(__file__).resolve().parent.parent / ".library"
_ID = re.compile(r"[0-9a-f]{8,64}")
_local = threading.local()
_schema_lock = threading.Lock()  # see _ensure_schema()
_schema_ready_for = None  # the DB_PATH that schema has already been created for, in THIS process


def _ensure_schema(c):
    """Runs the CREATE TABLE statements, serialized within this process (a Python lock, not a
    SQLite one) and only once per DB_PATH. Several threads opening their first connection at the
    same instant (e.g. a burst of 20 concurrent requests on a fresh container) were observed to
    raise 'database is locked' from concurrent schema DDL even with busy_timeout set — SQLite's
    busy handler does not reliably cover that specific case. Only the first connection in this
    process needs to run these statements at all; every connection after that (here and in every
    other process sharing the same WAL-mode file) sees the schema already exists."""
    global _schema_ready_for
    if _schema_ready_for == DB_PATH:
        return
    with _schema_lock:
        if _schema_ready_for == DB_PATH:
            return
        c.execute("""CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, added INTEGER NOT NULL, pages_json TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS cache (
            key TEXT PRIMARY KEY, result_json TEXT NOT NULL, created INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS api_keys (
            key_hash TEXT PRIMARY KEY, name TEXT NOT NULL, created INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1)""")
        _schema_ready_for = DB_PATH


def _conn():
    c = getattr(_local, "conn", None)
    if c is None or c is True:  # True is a sentinel set by close_all() in tests
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        # PRAGMA journal_mode=WAL needs a brief exclusive lock to switch modes, and that lock
        # does not reliably honor busy_timeout the way ordinary reads/writes do — under a burst
        # of threads/processes opening their first-ever connection to a fresh DB at the same
        # instant, this was observed to raise "database is locked" immediately rather than wait.
        # Retry it directly rather than relying on busy_timeout (set right after, too late for
        # this specific statement on a first connection).
        for attempt in range(20):
            try:
                c.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 19:
                    raise
                time.sleep(0.05 * (attempt + 1))
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=30000")
        _ensure_schema(c)
        _local.conn = c
    return c


def close_all():
    """Test-only: drop this thread's connection so a later call reopens (e.g. after OCR_DB_PATH changes)."""
    c = getattr(_local, "conn", None)
    if c:
        c.close()
    _local.conn = None


# ---------- document library ----------
def save_doc(doc_id, filename, pages):
    """pages: [{"page": int, "text": str}]"""
    added = int(time.time())
    pages = [{"page": p["page"], "text": p["text"]} for p in pages]
    _conn().execute(
        "INSERT INTO documents (id, filename, added, pages_json) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET filename=excluded.filename, pages_json=excluded.pages_json",
        (doc_id, filename, added, json.dumps(pages, ensure_ascii=False)),
    )
    return {"id": doc_id, "filename": filename, "added": added, "pages": pages}


def list_docs():
    rows = _conn().execute("SELECT id, filename, added, pages_json FROM documents ORDER BY added DESC").fetchall()
    out = []
    for doc_id, filename, added, pages_json in rows:
        pages = json.loads(pages_json)
        out.append({"id": doc_id, "filename": filename, "pages": len(pages),
                    "chars": sum(len(p["text"]) for p in pages), "added": added})
    return out


def load_docs(ids=None):
    if ids is not None:
        ids = [i for i in ids if _ID.fullmatch(i)]
        if not ids:
            return []
        qmarks = ",".join("?" * len(ids))
        rows = _conn().execute(
            f"SELECT id, filename, added, pages_json FROM documents WHERE id IN ({qmarks})", ids
        ).fetchall()
    else:
        rows = _conn().execute("SELECT id, filename, added, pages_json FROM documents").fetchall()
    docs = [{"id": i, "filename": f, "added": a, "pages": json.loads(pj)} for i, f, a, pj in rows]
    return sorted(docs, key=lambda d: d.get("added", 0))


def delete_doc(doc_id):
    if not doc_id or not _ID.fullmatch(doc_id):
        return False
    return _conn().execute("DELETE FROM documents WHERE id = ?", (doc_id,)).rowcount > 0


# ---------- OCR result cache ----------
def get_cache(key):
    row = _conn().execute("SELECT result_json FROM cache WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def set_cache(key, result):
    _conn().execute(
        "INSERT INTO cache (key, result_json, created) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET result_json=excluded.result_json",
        (key, json.dumps(result, ensure_ascii=False), int(time.time())),
    )


# ---------- API keys (public REST API auth — see ocr_app/auth.py) ----------
def save_api_key(key_hash, name):
    _conn().execute("INSERT INTO api_keys (key_hash, name, created, active) VALUES (?, ?, ?, 1)",
                     (key_hash, name, int(time.time())))


def get_api_key(key_hash):
    row = _conn().execute("SELECT name, created, active FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
    if not row or not row[2]:
        return None
    return {"name": row[0], "created": row[1]}


def list_api_keys():
    rows = _conn().execute("SELECT key_hash, name, created, active FROM api_keys ORDER BY created DESC").fetchall()
    return [{"key_hash_prefix": h[:12], "name": n, "created": c, "active": bool(a)} for h, n, c, a in rows]


def revoke_api_key(name):
    return _conn().execute("UPDATE api_keys SET active = 0 WHERE name = ? AND active = 1", (name,)).rowcount > 0


# ---------- one-time migration from the old flat-file library ----------
def migrate_legacy_library():
    """Import any .library/<id>.json docs that aren't in the DB yet. Idempotent: safe to call
    on every startup. Does not touch or delete the old files."""
    if not LEGACY_LIBRARY.exists():
        return 0
    n = 0
    for f in LEGACY_LIBRARY.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            doc_id = d["id"]
        except Exception:
            continue
        if _conn().execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone():
            continue
        _conn().execute(
            "INSERT INTO documents (id, filename, added, pages_json) VALUES (?, ?, ?, ?)",
            (doc_id, d["filename"], d.get("added", int(time.time())), json.dumps(d["pages"], ensure_ascii=False)),
        )
        n += 1
    return n
