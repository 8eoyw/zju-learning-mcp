"""Append-only learning log shared by every MCP client: one Markdown file per course.

``<ZJU_MCP_LOG_DIR>/<course>.md`` holds one record per line: ``- date｜chapter｜status｜note``.
The server only records. Mastery, grading and review scheduling are left to the AI reading the log, and
corrections are made by a person editing the file.
"""

import fcntl
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import Settings, bounded
from .courses import CourseNotFound, resolve
from .materials import Materials

SHANGHAI = ZoneInfo("Asia/Shanghai")
STATUSES = ("開始", "讀完", "複習", "卡住")
MAX_CHAPTER, MAX_NOTE = 200, 2000
ENTRY_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2})｜([^｜]*)｜([^｜]*)｜(.*)$")
UNSAFE_NAME = str.maketrans({c: chr(ord(c) + 0xFEE0) for c in '/\\:*?"<>|'})  # fullwidth look-alikes


def one_line(text, size: int) -> str:
    """Collapse every kind of line break to a space and keep the field separator out of the value."""
    if not isinstance(text, str):
        raise ValueError("Invalid text")
    text = " ".join(part.strip() for part in text.splitlines()).replace("｜", "/")
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if len(text) > size:
        raise ValueError(f"Text too long ({len(text)} > {size} characters); shorten it")
    return text


def parse(text: str) -> list[dict]:
    rows = (ENTRY_RE.match(line.rstrip("\r")) for line in text.split("\n"))
    return [dict(zip(("date", "chapter", "status", "note"), m.groups(), strict=True)) for m in rows if m]


class LearningLog:
    def __init__(self, settings: Settings, materials: Materials, extra_courses=lambda: ()):
        """extra_courses: names of enrolled courses that are not synced, so they can be logged too."""
        self.dir = settings.log_dir.resolve()
        self.materials = materials
        self.extra_courses = extra_courses

    def _logged(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(p.stem for p in self.dir.glob("*.md") if p.is_file() and not p.name.startswith("."))

    def resolve_course(self, course: str) -> str:
        if not isinstance(course, str) or not course.strip() or len(course) > 200:
            raise ValueError("course is required")
        known = self.materials._courses()
        names = {c["course"] for c in known}
        known += [{"course": n, "course_id": ""} for n in self._logged() if n not in names]
        try:
            return resolve(course, known, self.materials.knowledge)
        except CourseNotFound as exc:
            extra = [{"course": n, "course_id": ""} for n in self.extra_courses()]
            if exc.ambiguous or not extra:
                raise
            try:
                return resolve(course, extra, self.materials.knowledge)
            except CourseNotFound as second:
                raise (second if second.ambiguous else exc) from None

    def _path(self, course: str):
        name = course.translate(UNSAFE_NAME).strip()
        if not name or name.startswith("."):
            raise ValueError("Invalid course name")
        return self.dir / f"{name}.md"

    def append(self, course: str, chapter: str, status: str, note: str = "") -> dict:
        if status not in STATUSES:
            return {"error": "invalid_status", "status": status, "allowed": list(STATUSES)}
        course = self.resolve_course(course)
        chapter = one_line(chapter, MAX_CHAPTER)
        if not chapter:
            raise ValueError("chapter is required")
        line = f"- {datetime.now(SHANGHAI):%Y-%m-%d}｜{chapter}｜{status}｜{one_line(note, MAX_NOTE)}"
        path = self._path(course)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # released on close; covers threads and other processes
            if f.seek(0, os.SEEK_END) == 0:
                prefix = f"# {course}\n\n"
            else:  # a hand-edited file may lack the final newline
                f.seek(-1, os.SEEK_END)
                prefix = "" if f.read(1) == b"\n" else "\n"
            f.write(f"{prefix}{line}\n".encode())
            f.flush()
            os.fsync(f.fileno())
        return {"ok": True, "course": course, "line": line, "path": str(path)}

    def _entries(self, course: str) -> list[dict]:
        try:
            with self._path(course).open("rb") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                return parse(f.read().decode("utf-8-sig", "replace"))
        except FileNotFoundError:
            return []

    def read(self, course: str = "", last_n: int = 20) -> dict:
        bounded(last_n, 1, 500)
        if not course.strip():
            rows = []
            for name in self._logged():
                entries = self._entries(name)
                if entries:
                    rows.append({"course": name, "total": len(entries), "last": entries[-1]})
            rows.sort(key=lambda r: r["last"]["date"], reverse=True)
            return {"courses": rows}
        course = self.resolve_course(course)
        entries = self._entries(course)
        return {"course": course, "total": len(entries), "entries": entries[-last_n:]}
