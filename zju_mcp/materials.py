import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from threading import RLock

from PIL import Image

from .config import Settings, bounded, check_id, checked, course_allowed, truncate
from .db import Database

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


class Materials:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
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

    def list_materials(self, course, kind="all", include_archives=False, limit=50):
        course = checked(course, 200)
        bounded(limit, 1, 200)
        if kind not in KINDS or type(include_archives) is not bool:
            raise ValueError("Invalid material filter")
        with self.lock:
            self._scan(course)
        with self.db.connect() as con:
            rows = con.execute(
                """SELECT material_id,filename,kind,pages,size_bytes FROM materials
                WHERE course=? AND (?='all' OR kind=?) AND (? OR kind!='archive')
                ORDER BY filename,rel_path LIMIT ?""",
                (course, kind, kind, include_archives or kind == "archive", limit + 1),
            ).fetchall()
        missing = missing_files(_json(self.settings.sync_status), course)
        return {
            "materials": [dict(r) for r in rows[:limit]],
            "missing": missing[:limit],
            "has_more": len(rows) > limit or len(missing) > limit,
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

    def read_material(self, material_id, start_page=1, end_page=8, max_chars=12000):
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
        return {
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
        return {
            "indexed": indexed,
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
        pattern = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        results = []
        with self.db.connect() as con:
            base = """SELECT m.material_id,m.course,m.filename,m.kind,f.page,f.content
                FROM material_fts f JOIN materials m ON m.material_id=f.material_id
                WHERE (?='' OR m.course=?) AND """
            rows = []
            if self.db.fts:
                phrase = 'content : "' + query.replace('"', '""') + '"'
                rows = con.execute(
                    base + "material_fts MATCH ? ORDER BY rank LIMIT ?", (course, course, phrase, limit)
                ).fetchall()
            # unicode61 does not segment continuous Chinese, so also try literal substrings.
            if not rows or (len(rows) < limit and not query.isascii()):
                rows += con.execute(
                    base + "f.content LIKE ? ESCAPE '!' LIMIT ?", (course, course, pattern, limit)
                ).fetchall()
            seen = set()
            for row in rows:
                key = row["material_id"], row["page"]
                if key in seen or len(results) == limit:
                    continue
                seen.add(key)
                hit = dict(row)
                text = hit.pop("content")
                start = max(0, text.lower().find(query.lower()) - 65)
                hit["snippet"] = " ".join(text[start : start + 230].split())
                results.append(hit)
            names = con.execute(
                """SELECT material_id,course,filename,kind FROM materials
                WHERE (?='' OR course=?) AND kind!='archive' AND filename LIKE ? ESCAPE '!'
                ORDER BY filename LIMIT ?""",
                (course, course, pattern, limit),
            )
            matched = {r["material_id"] for r in results}
            extra = [dict(r, match="filename") for r in names if r["material_id"] not in matched]
        return {"hits": (extra + results)[:limit], **report}
