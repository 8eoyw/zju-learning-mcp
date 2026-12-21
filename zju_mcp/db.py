import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

# v3 dropped learning tracking. Old learning_events / problem_sessions / learner_profile tables are left in
# existing databases untouched (export them with `zju-mcp-cli export-learning-history`) but never read or written.
SCHEMA_VERSION = 3
SCHEMA = """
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
    mtime REAL NOT NULL, pages INTEGER, converted_pdf_path TEXT, indexed_mtime REAL, ocr_mtime REAL);
CREATE INDEX IF NOT EXISTS materials_course ON materials(course);
CREATE TABLE IF NOT EXISTS page_ocr(
    material_id TEXT NOT NULL, mtime REAL NOT NULL, page INTEGER NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY(material_id, page));
CREATE TABLE IF NOT EXISTS problem_solutions(
    source TEXT NOT NULL, problem_id TEXT NOT NULL, statement TEXT NOT NULL, solution TEXT NOT NULL,
    solution_images_json TEXT NOT NULL, fetched_at REAL NOT NULL, course TEXT NOT NULL DEFAULT '',
    assignment TEXT NOT NULL DEFAULT '', PRIMARY KEY(source, problem_id));
CREATE TABLE IF NOT EXISTS kv_cache(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
"""
LEGACY_TABLES = ("learning_events", "problem_sessions", "learner_profile")


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
        self.migration_report = self._migrate()
        with self.connect() as con:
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

    def _migrate(self):
        """Add columns introduced after a database was created; legacy learning tables are left alone."""
        with self.connect(write=True) as con:
            if con.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                return None
            added = []
            for table, column, decl in (
                ("materials", "ocr_mtime", "REAL"),
                ("problem_solutions", "course", "TEXT NOT NULL DEFAULT ''"),
                ("problem_solutions", "assignment", "TEXT NOT NULL DEFAULT ''"),
            ):
                cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
                if column not in cols:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                    added.append(f"{table}.{column}")
            con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return {"added_columns": added}

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=5000")
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con

    def allow_ext_urls(self, urls: list[str]):
        if not urls:
            return
        now = time.time()
        cutoff = now - 30 * 86400
        with self.connect(write=True) as con:
            row = con.execute("SELECT value_json FROM kv_cache WHERE key='allowed_ext_urls'").fetchone()
            try:
                mapping = json.loads(row[0]) if row else {}
                if not isinstance(mapping, dict):
                    mapping = {}
            except ValueError:
                mapping = {}
            mapping = {u: ts for u, ts in mapping.items() if isinstance(ts, (int, float)) and ts > cutoff}
            for u in urls:
                if isinstance(u, str) and u.startswith("https://") and len(u) <= 2000:
                    mapping[u] = now
            # Cap stored allowlist to avoid unbounded growth.
            if len(mapping) > 500:
                mapping = dict(sorted(mapping.items(), key=lambda kv: kv[1], reverse=True)[:500])
            con.execute(
                "INSERT OR REPLACE INTO kv_cache VALUES('allowed_ext_urls',?,?)",
                (json.dumps(mapping), now),
            )

    def is_ext_url_allowed(self, url: str) -> bool:
        with self.connect() as con:
            row = con.execute("SELECT value_json FROM kv_cache WHERE key='allowed_ext_urls'").fetchone()
        if not row:
            return False
        try:
            mapping = json.loads(row[0])
        except ValueError:
            return False
        ts = mapping.get(url) if isinstance(mapping, dict) else None
        return isinstance(ts, (int, float)) and ts > time.time() - 30 * 86400

    # ---------- problem bank solutions ----------
    def store_solutions(self, source: str, sections: list[dict], course: str = "", assignment: str = ""):
        now = time.time()
        with self.connect(write=True) as con:
            for s in sections:
                con.execute(
                    """INSERT OR REPLACE INTO problem_solutions
                    (source,problem_id,statement,solution,solution_images_json,fetched_at,course,assignment)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (source, s["problem_id"], s["statement"], s["solution"], json.dumps(s["solution_images"]),
                     now, course, assignment),
                )

    def find_solutions(self, problem_id: str, course: str = "") -> list[dict]:
        """Stored problems whose ID equals problem_id or ends with '-<problem_id>' (KP3-03 -> CH10-KP3-03)."""
        pid = problem_id.strip().upper()
        with self.connect() as con:
            rows = con.execute(
                """SELECT * FROM problem_solutions WHERE (upper(problem_id)=? OR upper(problem_id) LIKE ? ESCAPE '!')
                AND (?='' OR course='' OR course=?) ORDER BY upper(problem_id)=? DESC, fetched_at DESC""",
                (pid, "%-" + pid.replace("!", "!!").replace("%", "!%").replace("_", "!_"), course, course, pid),
            ).fetchall()
        return [dict(r, solution_images=json.loads(r["solution_images_json"])) for r in rows]
