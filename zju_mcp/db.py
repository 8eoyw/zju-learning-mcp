import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .config import bounded, check_id, checked
from .repair import is_duplicate_weakness, means_correct, parse_weakness, repair_events

STATUSES = (
    "delivered",
    "engaged",
    "verified",
    "skipped",
    "weakness",
    "guided_done",
    "cold_rewrite_pass",
    "transfer_pass",
)
SCHEMA_VERSION = 2
EVENTS_TABLE = f"""CREATE TABLE IF NOT EXISTS learning_events(
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, course TEXT NOT NULL, topic TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN {STATUSES}), evidence TEXT NOT NULL, weakness TEXT NOT NULL,
    material_ids_json TEXT NOT NULL, weakness_cause TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '',
    hint_level INTEGER, session_id INTEGER);"""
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
{EVENTS_TABLE}
CREATE INDEX IF NOT EXISTS events_by_time ON learning_events(ts);
CREATE TABLE IF NOT EXISTS learner_profile(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS problem_sessions(
    id INTEGER PRIMARY KEY, course TEXT NOT NULL, problem_id TEXT NOT NULL, source TEXT NOT NULL,
    bank TEXT NOT NULL DEFAULT '', givens_json TEXT NOT NULL, method_steps_json TEXT NOT NULL,
    methods_json TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('guided','cold_rewrite','transfer')),
    current_step INTEGER NOT NULL DEFAULT 1, answer_sheet_json TEXT NOT NULL DEFAULT '[]',
    plans_json TEXT NOT NULL DEFAULT '[]', hint_log_json TEXT NOT NULL DEFAULT '[]',
    grades_json TEXT NOT NULL DEFAULT '[]', parent_session_id INTEGER,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','done')), solved INTEGER,
    revision INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_active ON problem_sessions(status, updated_at);
CREATE TABLE IF NOT EXISTS problem_solutions(
    source TEXT NOT NULL, problem_id TEXT NOT NULL, statement TEXT NOT NULL, solution TEXT NOT NULL,
    solution_images_json TEXT NOT NULL, fetched_at REAL NOT NULL, PRIMARY KEY(source, problem_id));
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
        """v1 -> v2: rebuild learning_events (new statuses/columns, ids kept) and repair imported rows."""
        with self.connect(write=True) as con:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version >= SCHEMA_VERSION:
                return None
            cols = [r[1] for r in con.execute("PRAGMA table_info(learning_events)")]
            sql = con.execute("SELECT sql FROM sqlite_master WHERE name='learning_events'").fetchone()[0]
            if "transfer_pass" not in sql or "weakness_cause" not in cols:
                old = ",".join(c for c in ("id", "ts", "course", "topic", "status", "evidence", "weakness",
                                           "material_ids_json") if c in cols)
                con.execute("ALTER TABLE learning_events RENAME TO learning_events_v1")
                con.execute("DROP INDEX IF EXISTS events_by_time")
                con.execute(EVENTS_TABLE)
                con.execute(f"INSERT INTO learning_events({old}) SELECT {old} FROM learning_events_v1")
                con.execute("DROP TABLE learning_events_v1")
                con.execute("CREATE INDEX IF NOT EXISTS events_by_time ON learning_events(ts)")
            report = repair_events(con)
            con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return report

    def repair(self):
        with self.connect(write=True) as con:
            return repair_events(con)

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=5000")
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con

    def log_learning_event(
        self,
        course,
        topic,
        status,
        evidence="",
        weakness="",
        material_ids=None,
        *,
        weakness_cause="",
        method="",
        hint_level=None,
        session_id=None,
        mastery_check=None,
    ):
        course, topic = checked(course, 200), checked(topic, 300)
        if status not in STATUSES:
            raise ValueError("Invalid status")
        evidence, weakness = checked(evidence, 1000, True), checked(weakness, 1000, True)
        weakness_cause, method = checked(weakness_cause, 1000, True), checked(method, 100, True)
        if hint_level is not None:
            bounded(hint_level, 0, 4)
        if material_ids is not None and (not isinstance(material_ids, list) or len(material_ids) > 30):
            raise ValueError("Expected at most 30 material IDs")
        ids = [check_id(x) for x in material_ids or []]
        with self.connect(write=True) as con:
            if mastery_check:
                mastery_check(con, course, method, status)
            now = time.time()
            key = (course, topic, status, evidence)
            row = con.execute(
                """SELECT id FROM learning_events WHERE ts>? AND
                course=? AND topic=? AND status=? AND evidence=? AND method=?""",
                (now - 60, *key, method),
            ).fetchone()
            if row:
                return {"id": row["id"], "deduplicated": True}
            cur = con.execute(
                """INSERT INTO learning_events
                (ts,course,topic,status,evidence,weakness,material_ids_json,weakness_cause,method,hint_level,session_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (now, *key, weakness, json.dumps(ids), weakness_cause, method, hint_level, session_id),
            )
            return {"id": cur.lastrowid, "deduplicated": False}

    def import_learning_events(self, events: list[dict]):
        if not isinstance(events, list) or len(events) > 200:
            raise ValueError("Expected at most 200 events")
        imported = skipped = merged = reclassified = 0
        now = time.time()
        with self.connect(write=True) as con:
            for item in events:
                course = checked(str(item.get("course") or ""), 200)
                status = str(item.get("status") or "")
                if status not in STATUSES:
                    raise ValueError("Invalid status")
                point, cause = parse_weakness(item.get("weakness"))
                if item.get("weakness_cause"):
                    cause = str(item["weakness_cause"]).strip()
                topic = str(item.get("topic") or "")
                if "{" in topic:
                    tp, _ = parse_weakness(topic)
                    if tp != topic.strip():
                        from .repair import replace_dict_text

                        topic = replace_dict_text(topic, tp)
                topic = checked(topic[:300], 300)
                evidence = checked(str(item.get("evidence") or "")[:1000], 1000, True)
                if status == "weakness" and means_correct(cause):
                    status, evidence = "verified", (evidence + "；" if evidence else "") + f"原紀錄註記：{cause}"
                    point = cause = ""
                    reclassified += 1
                if status != "weakness":
                    point, cause = ("", "") if status == "verified" else (point, cause)
                weakness = checked(point[:1000], 1000, True)
                cause = checked(cause[:1000], 1000, True)
                raw_ids = item.get("material_ids")
                if raw_ids is not None and (not isinstance(raw_ids, list) or len(raw_ids) > 30):
                    raise ValueError("Expected at most 30 material IDs")
                ids = [check_id(x) for x in raw_ids or []]
                exists = con.execute(
                    "SELECT id FROM learning_events WHERE course=? AND topic=? AND status=? AND evidence=?",
                    (course, topic, status, evidence),
                ).fetchone()
                if exists:
                    skipped += 1
                    continue
                if status == "weakness" and is_duplicate_weakness(con, course, weakness or topic, cause):
                    merged += 1
                    continue
                con.execute(
                    """INSERT INTO learning_events
                    (ts,course,topic,status,evidence,weakness,material_ids_json,weakness_cause)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (now, course, topic, status, evidence, weakness, json.dumps(ids), cause),
                )
                imported += 1
        return {
            "imported": imported,
            "skipped_duplicates": skipped,
            "merged_similar_weaknesses": merged,
            "reclassified_correct_as_verified": reclassified,
        }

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
