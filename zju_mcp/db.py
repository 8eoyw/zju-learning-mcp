import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .config import bounded, check_id, checked

STATUSES = ("delivered", "engaged", "verified", "skipped", "weakness")
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS oauth_clients(client_id TEXT PRIMARY KEY, metadata TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_pending_auth(
    req_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_codes(
    code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_tokens(
    token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL,
    scopes TEXT NOT NULL, resource TEXT, expires_at INTEGER NOT NULL, revoked INTEGER DEFAULT 0,
    family TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tokens_by_family ON oauth_tokens(family);
CREATE TABLE IF NOT EXISTS auth_failures(ip TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS materials(
    material_id TEXT PRIMARY KEY, course TEXT NOT NULL, rel_path TEXT UNIQUE NOT NULL,
    filename TEXT NOT NULL, ext TEXT NOT NULL, kind TEXT NOT NULL, size_bytes INTEGER NOT NULL,
    mtime REAL NOT NULL, pages INTEGER, converted_pdf_path TEXT, indexed_mtime REAL);
CREATE INDEX IF NOT EXISTS materials_course ON materials(course);
CREATE TABLE IF NOT EXISTS learning_events(
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, course TEXT NOT NULL, topic TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN {STATUSES}), evidence TEXT NOT NULL, weakness TEXT NOT NULL,
    material_ids_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_by_time ON learning_events(ts);
CREATE TABLE IF NOT EXISTS kv_cache(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
"""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            try:
                con.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS material_fts USING fts5(
                    material_id UNINDEXED, course, title, page UNINDEXED, content, tokenize='unicode61')""")
            except sqlite3.OperationalError as exc:
                if "no such module: fts5" not in str(exc):
                    raise
                con.execute("""CREATE TABLE IF NOT EXISTS material_fts(
                    material_id TEXT, course TEXT, title TEXT, page INTEGER, content TEXT)""")
            sql = con.execute("SELECT sql FROM sqlite_master WHERE name='material_fts'").fetchone()[0]
            self.fts = "using fts5" in sql.lower()

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=5000")
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con

    def log_learning_event(self, course, topic, status, evidence="", weakness="", material_ids=None):
        course, topic = checked(course, 200), checked(topic, 300)
        if status not in STATUSES:
            raise ValueError("Invalid status")
        evidence, weakness = checked(evidence, 1000, True), checked(weakness, 1000, True)
        if material_ids is not None and (not isinstance(material_ids, list) or len(material_ids) > 30):
            raise ValueError("Expected at most 30 material IDs")
        ids = [check_id(x) for x in material_ids or []]
        with self.connect(write=True) as con:
            now = time.time()
            key = (course, topic, status, evidence)
            row = con.execute(
                """SELECT id FROM learning_events WHERE ts>? AND
                course=? AND topic=? AND status=? AND evidence=?""",
                (now - 60, *key),
            ).fetchone()
            if row:
                return {"id": row["id"], "deduplicated": True}
            cur = con.execute(
                """INSERT INTO learning_events
                (ts,course,topic,status,evidence,weakness,material_ids_json) VALUES(?,?,?,?,?,?,?)""",
                (now, *key, weakness, json.dumps(ids)),
            )
            return {"id": cur.lastrowid, "deduplicated": False}

    def get_learning_state(self, course="", limit=30):
        course = checked(course, 200, True)
        bounded(limit, 1, 100)
        where = " WHERE (?='' OR course=?)"
        with self.connect() as con:
            counts = dict(
                con.execute(
                    "SELECT status,count(*) FROM learning_events" + where + " GROUP BY status", (course, course)
                )
            )
            rows = con.execute(
                "SELECT * FROM learning_events" + where + " ORDER BY id DESC LIMIT ?", (course, course, limit)
            )
            events = []
            for row in rows:
                event = dict(row)
                event["material_ids"] = json.loads(event.pop("material_ids_json"))
                events.append({k: v for k, v in event.items() if v})
        return {"counts": counts, "recent": events}
