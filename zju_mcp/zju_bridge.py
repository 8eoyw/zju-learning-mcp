import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Settings, bounded, truncate
from .db import Database
from .sync import cli_command, invoke, run_sync

SHANGHAI = ZoneInfo("Asia/Shanghai")
ISO_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|\+00:00)")


def local_time(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(SHANGHAI)


def urgency(hours):
    if hours < 0:
        return "overdue"
    if hours <= 48:
        return "urgent_48h"
    return "soon_7d" if hours <= 168 else "later"


def _localized(match):
    try:
        dt = local_time(match[0])
        return f"{dt.isoformat()} ({dt:%Y-%m-%d %H:%M})"
    except ValueError:
        return match[0]


def _clean(text):
    text = re.sub(r"(?i)(https?://[^\s?]+)\?\S+", r"\1", text)
    text = re.sub(
        r"(?im)\b(authorization|cookie|password|passphrase|[\w-]*token|api[_-]?key|secret)\s*[:=].*",
        "[redacted]",
        text,
    )
    return ISO_UTC.sub(_localized, text)


class ZjuBridge:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db

    def _run(self, *args, timeout):
        command = cli_command(self.settings)
        if not command:
            raise RuntimeError("Install zju or set ZJU_CLI")
        try:
            proc = invoke(self.settings, [*command, *args], timeout=timeout)
            proc.check_returncode()
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("ZJU CLI failed or timed out") from None
        return proc.stdout

    def _todo(self, force):
        if not force:
            with self.db.connect() as con:
                hit = con.execute(
                    "SELECT value_json FROM kv_cache WHERE key='todo' AND updated_at>?",
                    (time.time() - self.settings.todo_cache_seconds,),
                ).fetchone()
            if hit:
                return json.loads(hit[0])
        try:
            data = json.loads(self._run("todo", "--json", timeout=30))
        except ValueError:
            raise RuntimeError("Invalid ZJU todo response") from None
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise RuntimeError("Invalid ZJU todo response")
        items = []
        for item in data:
            activity = str(item.get("activity_id") or item.get("id") or "")
            row = {
                "activity_id": activity if activity.isascii() and activity.isdigit() else "",
                "title": _clean(str(item.get("title") or ""))[:300],
                "course": _clean(str(item.get("course_name") or ""))[:200],
            }
            for key in ("start_time", "end_time"):
                if item.get(key):
                    try:
                        dt = local_time(item[key])
                    except (ValueError, TypeError, OverflowError):
                        continue
                    row[key] = dt.isoformat()
                    row[key + "_local"] = dt.strftime("%Y-%m-%d %H:%M")
            items.append(row)
        with self.db.connect(write=True) as con:
            con.execute("INSERT OR REPLACE INTO kv_cache VALUES('todo',?,?)", (json.dumps(items), time.time()))
        return items

    def list_deadlines(self, days=21, force=False):
        bounded(days, 1, 365)
        if type(force) is not bool:
            raise ValueError("force must be boolean")
        items = self._todo(force)
        now = datetime.now(SHANGHAI)
        result = []
        for row in items:
            if "end_time" not in row:
                continue
            left = local_time(row["end_time"]) - now
            if left <= timedelta(days=days):
                hours = left.total_seconds() / 3600
                result.append(dict(row, hours_left=round(hours, 2), urgency=urgency(hours)))
        return sorted(result, key=lambda r: r["hours_left"])

    def get_assignment_detail(self, activity_id, max_chars=12000):
        if (
            not isinstance(activity_id, str)
            or not activity_id.isascii()
            or not activity_id.isdigit()
            or len(activity_id) > 32
        ):
            raise ValueError("Expected a numeric activity_id")
        bounded(max_chars, 1, 50000)
        return truncate(_clean(self._run("show", activity_id, "--read", timeout=45)), max_chars)

    def refresh_zju(self, course=""):
        result = run_sync(self.settings, self.db, course=course)
        if result["status"] == "ok":
            result["todo_count"] = len(self._todo(True))
            if course:
                result["synced"] = course
        return result
