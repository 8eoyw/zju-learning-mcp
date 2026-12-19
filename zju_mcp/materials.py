import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from PIL import Image

from .config import Settings, bounded, check_id, checked, course_allowed, truncate
from .db import Database
from .glossary import apply_glossary
from .knowledge import CJK_RUN, Knowledge

SHANGHAI = ZoneInfo("Asia/Shanghai")
DATE_RE = re.compile(r"(?<!\d)(20\d{2})[-_./]?([01]\d)[-_./]?([0-3]\d)(?!\d)")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ARCHIVES = {".zip", ".rar", ".7z", ".z01", ".tar", ".gz"}
OFFICE = {".ppt", ".pptx", ".doc", ".docx"}
TEXT = {".md", ".txt"}
SUPPORTED = TEXT | OFFICE | {".pdf"}
KINDS = {"all", "transcript", "ppt", "homework", "report", "archive", "lecture", "other"}
PAGE_SIZE = 3000
LARGE = 100 * 1024 * 1024


def safe_path(root: Path, rel: str | Path) -> Path:
    root = root.resolve()
    path = Path(rel)
    if ".." in path.parts or path.is_absolute():
        raise ValueError("Unsafe path")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("Unsafe path")
    return resolved


def material_id(rel: Path) -> str:
    return hashlib.sha256(rel.as_posix().encode()).hexdigest()[:12]


def classify(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in ARCHIVES:
        return "archive"
    if "轉錄" in path.parts[:-1]:
        return "transcript"
    if "智雲PPT" in path.parts[:-1]:
        return "ppt"
    if re.search("作业|作業|HW|Homework|习题|習題", path.name, re.IGNORECASE):
        return "homework"
    if re.search("报告|報告|Project", path.name, re.IGNORECASE):
        return "report"
    return "lecture" if ext in SUPPORTED else "other"


def extract_material_date(rel_path: str, mtime: float, published: str = "") -> tuple[str, str]:
    """Platform upload/publish time first, then YYYY-MM-DD in the filename/path, then mtime (Asia/Shanghai)."""
    if published:
        try:
            dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=SHANGHAI)
            return dt.astimezone(SHANGHAI).date().isoformat(), "platform"
        except ValueError:
            pass
    for candidate in (Path(rel_path).name, rel_path):
        for match in DATE_RE.finditer(candidate):
            try:
                parsed = date(int(match[1]), int(match[2]), int(match[3]))
                return parsed.isoformat(), "filename"
            except ValueError:
                continue
    return datetime.fromtimestamp(mtime, SHANGHAI).date().isoformat(), "mtime"


def detect_asr_warning(text: str) -> str | None:
    """Flag obviously garbled transcripts (e.g. Chinese ASR applied to English lecture audio)."""
    lines = [re.sub(r"^\[\d+:\d+(?::\d+)?\]\s*", "", ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    if len(lines) < 12:
        return None
    sample = "\n".join(lines[:120])
    # Mixed CJK + Latin in the same short line or lots of 1-2 char filler utterances.
    tiny = sum(1 for ln in lines[:120] if len(ln) <= 3)
    mixed = sum(1 for ln in lines[:120] if re.search(r"[A-Za-z]{2,}", ln) and re.search(r"[\u4e00-\u9fff]", ln))
    n = min(len(lines), 120)
    if tiny / n >= 0.65:
        return "Transcript has mostly 1-3 character lines; possible ASR language mismatch or poor audio."
    if mixed / n >= 0.25 and re.search(r"\b(the|and|we|is|this|that)\b", sample, re.I):
        return "Transcript mixes English words with fragmented Chinese; likely Chinese ASR on English speech."
    return None


def _check_date(value: str) -> str:
    value = checked(value, 10, True)
    if not value:
        return ""
    if not ISO_DATE_RE.match(value):
        raise ValueError("Expected date YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def _json(path):
    try:
        value = json.loads(path.read_text(encoding="utf8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def missing_files(status, course):
    steps = status.get("steps", {})
    if isinstance(steps, dict):
        sync = steps.get("sync", {})
        messages = [sync.get("message", sync.get("msg", "")) if isinstance(sync, dict) else sync]
    else:
        messages = [
            s.get("message", s.get("msg", ""))
            for s in steps or []
            if isinstance(s, dict) and s.get("name", s.get("step")) == "sync"
        ]
    missing = []
    for message in messages:
        # zju.py prints all course headings before parallel downloads start.
        # A failed basename cannot be assigned to the last course in a batch.
        headings = set(re.findall(r"==\s*(.+?)（\d+ 個檔）", str(message)))
        current = next(iter(headings)) if len(headings) == 1 else None
        for line in str(message).splitlines():
            match = re.search(r"\[失敗\]\s*(.+?)[:：].*?\b403\b", line)
            if match and (not current or current == course):
                item = {"filename": Path(match[1]).name, "error": 403}
                if not current:
                    item["course_unknown"] = True
                if item not in missing:
                    missing.append(item)
    return missing


def _run(argv, timeout=30):
    try:
        return subprocess.run(
            argv,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env={k: v for k, v in os.environ.items() if k not in ("ZJU_USER", "ZJU_PASS")}
            | {"LC_MESSAGES": "C"},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"{argv[0]} failed or timed out") from None


def pdf_text(path, start=None, end=None):
    pages = [] if start is None else ["-f", str(start), "-l", str(end)]
    for mode in (["-layout"], []):
        text = _run(["pdftotext", *pages, *mode, "-enc", "UTF-8", str(path), "-"]).decode("utf8", "replace")
        if text.strip():
            break
    return text.removesuffix("\f").split("\f")


def page_count(path):
    try:
        match = re.search(rb"^Pages:\s+(\d+)", _run(["pdfinfo", str(path)]), re.MULTILINE)
        if match:
            return int(match[1])
    except ValueError:
        pass
    return len(pdf_text(path))


def virtual_pages(path):
    with path.open(encoding="utf-8-sig", errors="replace") as source:
        yield source.read(PAGE_SIZE)
        while chunk := source.read(PAGE_SIZE):
            yield chunk


def published_times(root: Path) -> dict[str, str]:
    """rel_path -> platform publish/upload time, from the zju CLI's .zju_manifest.json ('published')."""
    data = _json(root / ".zju_manifest.json")
    out = {}
    for rec in data.values():
        if isinstance(rec, dict) and isinstance(rec.get("path"), str) and isinstance(rec.get("published"), str):
            out[Path(rec["path"]).as_posix()] = rec["published"]
    return out


def ngram_units(query: str) -> list[str]:
    """CJK bigrams plus ASCII words of the query, used for partial (OR) matching."""
    units = []
    for run in CJK_RUN.findall(query):
        units += [run] if len(run) == 1 else [run[i : i + 2] for i in range(len(run) - 1)]
    units += [w for w in re.findall(r"[A-Za-z0-9_]{2,}", query)]
    return list(dict.fromkeys(u.lower() for u in units))


def _like(term: str) -> str:
    escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return "%" + re.sub(r"\s+", "%", escaped.strip()) + "%"


class Materials:
    def __init__(self, settings: Settings, db: Database, knowledge: Knowledge | None = None):
        self.settings = settings
        self.db = db
        self.knowledge = knowledge or Knowledge(settings.data_dir)
        self.root = settings.courses_dir.resolve()
        self.cache = safe_path(settings.data_dir, "mcp_cache/pdf")
        self.lock = RLock()

    def _courses(self):
        config = _json(self.settings.sync_config)
        known = _json(self.settings.sync_courses)
        whitelist = set(map(str, config.get("courses") or []))
        ignore = set(map(str, config.get("ignore") or []))
        ids = {name: cid for cid, name in known.items() if isinstance(name, str)}
        for cid, name in known.items():
            if isinstance(name, str):
                ids[f"{name} ({cid})"] = cid
        local = (
            {
                p.name
                for p in self.root.iterdir()
                if not p.name.startswith(".") and not p.is_symlink() and p.is_dir()
            }
            if self.root.is_dir()
            else set()
        )
        result = []
        for name in sorted(local | {n for n in known.values() if isinstance(n, str)}):
            cid = ids.get(name, "")
            keys = {name, cid, known.get(cid, name)}
            if not course_allowed(keys, whitelist, ignore):
                continue
            result.append({"course": name, "course_id": cid, "local": name in local})
        return result

    def _scan(self, course):
        course = checked(course, 200, True)
        courses = self._courses()
        if course and not any(c["course"] == course for c in courses):
            raise ValueError("Unknown or excluded course")
        files = {}
        for item in courses:
            name = item["course"]
            if not item["local"] or (course and course != name):
                continue
            for base, dirs, names in os.walk(safe_path(self.root, name)):
                dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(base) / d).is_symlink()]
                for filename in names:
                    path = Path(base) / filename
                    if filename.startswith(".") or path.is_symlink() or not path.is_file():
                        continue
                    rel = path.relative_to(self.root)
                    try:
                        stat = safe_path(self.root, rel).stat()
                    except (OSError, ValueError):
                        continue
                    mid = material_id(rel)
                    files[mid] = (
                        mid,
                        name,
                        rel.as_posix(),
                        filename,
                        path.suffix.lower(),
                        classify(rel),
                        stat.st_size,
                        stat.st_mtime,
                    )
        with self.db.connect(write=True) as con:
            old = {
                r["material_id"]: r
                for r in con.execute("SELECT * FROM materials WHERE (?='' OR course=?)", (course, course))
            }
            stale = [
                mid
                for mid, r in old.items()
                if mid not in files or (r["size_bytes"], r["mtime"]) != files[mid][-2:]
            ]
            for mid in stale:
                con.execute("DELETE FROM material_fts WHERE material_id=?", (mid,))
                con.execute("DELETE FROM materials WHERE material_id=?", (mid,))
                old.pop(mid)
            con.executemany(
                """INSERT INTO materials
                (material_id,course,rel_path,filename,ext,kind,size_bytes,mtime) VALUES(?,?,?,?,?,?,?,?)""",
                (v for k, v in files.items() if k not in old),
            )
        return courses

    def list_courses(self):
        with self.lock:
            courses = self._scan("")
        with self.db.connect() as con:
            counts = dict(
                con.execute("SELECT course,count(*) FROM materials WHERE kind!='archive' GROUP BY course")
            )
        return [dict(c, materials=counts.get(c["course"], 0)) for c in courses]

    def list_materials(
        self,
        course="",
        kind="all",
        include_archives=False,
        limit=50,
        since="",
        until="",
        days=0,
    ):
        course = checked(course, 200, True)
        bounded(limit, 1, 200)
        bounded(days, 0, 365)
        since = _check_date(since)
        until = _check_date(until)
        if days > 0:
            cutoff = (datetime.now(SHANGHAI).date() - timedelta(days=days - 1)).isoformat()
            since = max(since, cutoff) if since else cutoff
        if since and until and since > until:
            raise ValueError("since must be <= until")
        if kind not in KINDS or type(include_archives) is not bool:
            raise ValueError("Invalid material filter")
        filtering_by_date = bool(since or until or days > 0)
        with self.lock:
            self._scan(course)
        with self.db.connect() as con:
            rows = con.execute(
                """SELECT material_id,course,rel_path,filename,kind,pages,size_bytes,mtime FROM materials
                WHERE (?='' OR course=?) AND (?='all' OR kind=?) AND (? OR kind!='archive')
                ORDER BY filename,rel_path""",
                (course, course, kind, kind, include_archives or kind == "archive"),
            ).fetchall()
        items = []
        published = published_times(self.root)
        for r in rows:
            item_date, date_source = extract_material_date(
                r["rel_path"], r["mtime"], published.get(r["rel_path"], "")
            )
            if since and item_date < since:
                continue
            if until and item_date > until:
                continue
            entry = {
                "material_id": r["material_id"],
                "filename": r["filename"],
                "kind": r["kind"],
                "pages": r["pages"],
                "size_bytes": r["size_bytes"],
                "date": item_date,
                "date_source": date_source,
            }
            if not course:
                entry["course"] = r["course"]
            items.append(entry)
        if filtering_by_date:
            items.sort(key=lambda x: (x["date"], x.get("course", ""), x["filename"]), reverse=True)
        missing = missing_files(_json(self.settings.sync_status), course) if course else []
        return {
            "materials": items[:limit],
            "missing": missing[:limit],
            "has_more": len(items) > limit or len(missing) > limit,
            **({"since": since} if since else {}),
            **({"until": until} if until else {}),
        }

    def _lookup(self, mid):
        check_id(mid)
        with self.db.connect() as con:
            row = con.execute("SELECT * FROM materials WHERE material_id=?", (mid,)).fetchone()
        if not row or row["course"] not in {c["course"] for c in self._courses()}:
            raise ValueError("Unknown material; list materials first")
        path = safe_path(self.root, row["rel_path"])
        if not path.is_file() or row["ext"] not in SUPPORTED:
            raise ValueError("Unavailable or unsupported material")
        return row, path

    def _cache_path(self, mid, mtime):
        return safe_path(self.cache, f"{mid}_{int(mtime)}.pdf")

    def convert_to_pdf(self, path):
        if ".." in path.parts:
            raise ValueError("Unsafe path")
        rel = path.relative_to(self.root) if path.is_absolute() else path
        path = safe_path(self.root, rel)
        if path.suffix.lower() == ".pdf":
            return path
        if path.suffix.lower() not in OFFICE:
            raise ValueError("PDF or office document required")
        mid = material_id(rel)
        with self.lock:
            self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = path.stat()
            mtime = source.st_mtime
            target = self._cache_path(mid, mtime)
            if not target.is_file() or target.stat().st_mtime_ns != source.st_mtime_ns:
                with tempfile.TemporaryDirectory(dir=self.cache) as tmp:
                    folder = Path(tmp)
                    _run(
                        [
                            "soffice",
                            "-env:UserInstallation=" + (folder / "profile").as_uri(),
                            "--headless",
                            "--convert-to",
                            "pdf",
                            "--outdir",
                            tmp,
                            str(path),
                        ],
                        90,
                    )
                    pdf = safe_path(folder, path.stem + ".pdf")
                    if not pdf.is_file() or not pdf.stat().st_size or path.stat().st_mtime != mtime:
                        raise ValueError("Office conversion failed or source changed")
                    os.utime(pdf, ns=(source.st_mtime_ns, source.st_mtime_ns))
                    pdf.replace(target)
            with self.db.connect(write=True) as con:
                con.execute(
                    "UPDATE materials SET converted_pdf_path=? WHERE material_id=? AND mtime=?",
                    (str(target), mid, mtime),
                )
            return target

    def _set_pages(self, mid, mtime, count):
        with self.db.connect(write=True) as con:
            con.execute("UPDATE materials SET pages=? WHERE material_id=? AND mtime=?", (count, mid, mtime))

    def page_times(self, path: Path, start: int, end: int) -> dict:
        """Slide timestamps from the '<pdf>.pages.json' sidecar written by `zju.py ppt --dedup`."""
        side = _json(path.with_name(path.name + ".pages.json"))
        pages = side.get("pages") if isinstance(side.get("pages"), list) else []
        out = {}
        for entry in pages:
            if isinstance(entry, dict) and isinstance(entry.get("page"), int) and start <= entry["page"] <= end:
                out[str(entry["page"])] = entry.get("times") or entry.get("time")
        return out

    def read_material(self, material_id, start_page=1, end_page=8, max_chars=12000, apply_glossary_fix=True):
        bounded(start_page, 1, 100000)
        bounded(end_page, start_page, min(start_page + 49, 100000))
        bounded(max_chars, 1, 50000)
        row, path = self._lookup(material_id)
        mtime = path.stat().st_mtime
        if row["ext"] in TEXT:
            pages = []
            for total, chunk in enumerate(virtual_pages(path), 1):
                if start_page <= total <= end_page:
                    pages.append(chunk)
        else:
            pdf = self.convert_to_pdf(path)
            total = page_count(pdf)
            pages = pdf_text(pdf, start_page, min(end_page, total)) if start_page <= total else []
        self._set_pages(material_id, mtime, total)
        if start_page > total:
            raise ValueError("Page out of range")
        end = min(end_page, total)
        text = "\n\f\n".join(pages)
        result = {
            "material_id": material_id,
            "filename": row["filename"],
            "course": row["course"],
            "kind": row["kind"],
            "total_pages": total,
            "start_page": start_page,
            "end_page": end,
            "has_more": end < total or len(text) > max_chars,
            "text": truncate(text, max_chars),
        }
        if row["kind"] == "transcript":
            warning = detect_asr_warning(text)
            if warning:
                result["asr_warning"] = warning
            if apply_glossary_fix:
                fixed, changes = apply_glossary(text, row["course"], self.knowledge, self.db)
                if changes["replaced"] or changes["marked"]:
                    result["text"] = truncate(fixed, max_chars)
                    result["glossary"] = changes
        if row["kind"] == "ppt":
            times = self.page_times(path, start_page, end)
            if times:
                result["page_times"] = times
        return result

    def render_material_pages(self, material_id, pages, dpi=110):
        bounded(dpi, 36, 300)
        if not isinstance(pages, list) or not 1 <= len(pages) <= 32:
            raise ValueError("Select 1–4 pages")
        unique = list(dict.fromkeys(bounded(p, 1, 100000) for p in pages))
        if len(unique) > 4:
            raise ValueError("Select at most four unique pages")
        _, path = self._lookup(material_id)
        mtime = path.stat().st_mtime
        pdf = self.convert_to_pdf(path)
        total = page_count(pdf)
        self._set_pages(material_id, mtime, total)
        if max(unique) > total:
            raise ValueError("Page out of range")
        images = []
        for p in unique:
            raw = _run(
                ["pdftoppm", "-png", "-singlefile", "-r", str(dpi), "-f", str(p), "-l", str(p), str(pdf)]
            )
            with Image.open(io.BytesIO(raw)) as image:
                image.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                image.convert("RGB").save(buf, "JPEG", quality=82)
                images.append((p, buf.getvalue(), "image/jpeg"))
        return images

    def ensure_indexed(self, course="", *, budget=20, convert=False):
        course = checked(course, 200, True)
        with self.lock:
            self._scan(course)
            with self.db.connect() as con:
                rows = con.execute(
                    """SELECT * FROM materials WHERE (?='' OR course=?)
                    AND (indexed_mtime IS NULL OR indexed_mtime!=mtime)
                    ORDER BY indexed_mtime IS NOT NULL,size_bytes,material_id""",
                    (course, course),
                ).fetchall()
            skipped, failed = [], []
            pending = indexed = attempts = 0
            for row in rows:
                mid, ext = row["material_id"], row["ext"]
                if ext not in SUPPORTED:
                    continue
                if row["size_bytes"] > LARGE:
                    skipped.append(mid)
                    continue
                pending += 1
                if budget is not None and attempts >= budget:
                    continue
                if ext in OFFICE and not convert and not row["converted_pdf_path"]:
                    continue
                attempts += 1
                try:
                    path = safe_path(self.root, row["rel_path"])
                    if ext in TEXT:
                        pages = list(virtual_pages(path))
                    else:
                        pdf = self.convert_to_pdf(path)
                        if pdf.stat().st_size > LARGE:
                            skipped.append(mid)
                            pending -= 1
                            continue
                        pages = pdf_text(pdf)
                    if path.stat().st_mtime != row["mtime"]:
                        continue
                except (OSError, ValueError):
                    failed.append(mid)
                    # Retry after fresh files; bad PDFs must not exhaust every search budget.
                    with self.db.connect(write=True) as con:
                        con.execute(
                            """UPDATE materials SET indexed_mtime=-1 WHERE material_id=?
                            AND mtime=? AND indexed_mtime IS NULL""",
                            (mid, row["mtime"]),
                        )
                    continue
                with self.db.connect(write=True) as con:
                    # _scan removes stale pages. Another process may have finished
                    # indexing the same file while text was being extracted.
                    changed = con.execute(
                        """UPDATE materials SET indexed_mtime=mtime,pages=?
                        WHERE material_id=? AND mtime=? AND indexed_mtime IS NOT mtime""",
                        (len(pages), mid, row["mtime"]),
                    )
                    if not changed.rowcount:
                        continue
                    con.executemany(
                        "INSERT INTO material_fts VALUES(?,?,?,?,?)",
                        ((mid, row["course"], row["filename"], n, text) for n, text in enumerate(pages, 1)),
                    )
                indexed += 1
                pending -= 1
        with self.db.connect() as con:
            total_indexed = con.execute(
                "SELECT count(*) FROM materials WHERE (?='' OR course=?) AND indexed_mtime>0",
                (course, course),
            ).fetchone()[0]
            total_pages = con.execute(
                "SELECT count(*) FROM material_fts WHERE (?='' OR course=?)",
                (course, course),
            ).fetchone()[0]
        return {
            "indexed": indexed,
            "newly_indexed": indexed,
            "indexed_total": total_indexed,
            "indexed_pages": total_pages,
            "unindexed_count": pending,
            "skipped_large": skipped[:20],
            "skipped_large_count": len(skipped),
            "failed": failed[:20],
        }

    def index_all(self):
        return self.ensure_indexed(budget=None, convert=True)

    def search_materials(self, query, course="", limit=12):
        query = checked(query, 160)
        course = checked(course, 200, True)
        bounded(limit, 1, 50)
        report = self.ensure_indexed(course)
        variants = self.knowledge.expand(query)[0]
        units = [u for u in ngram_units(query) if all(u != v.lower() for v in variants)]
        terms = variants + units
        results = []
        with self.db.connect() as con:
            base = """SELECT m.material_id,m.course,m.filename,m.kind,f.page,f.content
                FROM material_fts f JOIN materials m ON m.material_id=f.material_id
                WHERE (?='' OR m.course=?) AND ("""

            def fetch(group, cap):
                if not group:
                    return []
                where = " OR ".join("f.content LIKE ? ESCAPE '!'" for _ in group)
                return con.execute(base + where + ") LIMIT ?", (course, course, *map(_like, group), cap)).fetchall()

            rows = fetch(variants, 1000)
            if len(rows) < limit and units:
                rows += fetch(units, 3000)
            scored = []
            phrase_res = [re.compile(r"\s*".join(map(re.escape, v.split())), re.I) for v in variants]
            for row in rows:
                text = row["content"]
                lowered = text.lower()
                phrase_hits = [v for v, rx in zip(variants, phrase_res) if rx.search(text)]
                unit_hits = [u for u in units if u in lowered]
                # Each query concept counts once: the whole phrase (any spelling) or its pieces.
                coverage = len(unit_hits) / len(units) if units else 0.0
                score = (10.0 if phrase_hits else 0.0) + 5.0 * coverage
                if not phrase_hits and units and coverage < 0.5:
                    continue
                first = next((rx.search(text) for rx in phrase_res if rx.search(text)), None)
                pos = first.start() if first else min((lowered.find(u) for u in unit_hits), default=0)
                hit = {k: row[k] for k in ("material_id", "course", "filename", "kind", "page")}
                hit["score"] = round(score, 2)
                hit["matched"] = (phrase_hits or unit_hits)[:6]
                start = max(0, pos - 65)
                hit["snippet"] = " ".join(text[start : start + 230].split())
                scored.append(hit)
            scored.sort(key=lambda h: (-h["score"], h["filename"], h["page"]))
            seen = set()
            for hit in scored:
                key = hit["material_id"], hit["page"]
                if key in seen:
                    continue
                seen.add(key)
                results.append(hit)
                if len(results) == limit:
                    break
            names = con.execute(
                """SELECT material_id,course,filename,kind FROM materials
                WHERE (?='' OR course=?) AND kind!='archive' AND ("""
                + " OR ".join("filename LIKE ? ESCAPE '!'" for _ in variants)
                + ") ORDER BY filename LIMIT ?",
                (course, course, *map(_like, variants), limit),
            )
            matched = {r["material_id"] for r in results}
            extra = [dict(r, match="filename") for r in names if r["material_id"] not in matched]
        index = {
            "newly_indexed": report["newly_indexed"],
            "indexed_total": report["indexed_total"],
            "indexed_pages": report["indexed_pages"],
            "unindexed_count": report["unindexed_count"],
            "skipped_large": report["skipped_large"],
            "skipped_large_count": report["skipped_large_count"],
            "failed": report["failed"],
        }
        return {
            "hits": (extra + results)[:limit],
            "searched_terms": terms[:30],
            **index,
            "index_note": (
                "indexed_total = materials whose text is searchable; indexed_pages = searchable pages; "
                "newly_indexed = materials indexed during this call (0 means already up to date); "
                "unindexed_count = materials still waiting (office files convert in the background sync)."
            ),
        }
