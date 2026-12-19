import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Settings, bounded, truncate
from .db import Database
from .ext_fetch import (
    ZJU_HOSTS,
    extract_external_links,
    extract_inline_image_urls,
    fetch_cached_image,
    fetch_cached_page,
    slice_by_problem_ids,
    split_solutions,
)
from .materials import safe_path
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
    text = re.sub(r"(?i)(https?://[^\s?]+)\?[^\s\])\"'>]+", r"\1", text)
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
        self.ext_cache = safe_path(settings.data_dir, "mcp_cache/ext")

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
        raw = self._run("show", activity_id, "--read", timeout=45)
        self.db.allow_ext_urls(extract_external_links(raw))
        return truncate(_clean(raw), max_chars)

    def get_assignment_detail_with_images(self, activity_id, max_chars=12000, include_images=True, max_images=6):
        if (
            not isinstance(activity_id, str)
            or not activity_id.isascii()
            or not activity_id.isdigit()
            or len(activity_id) > 32
        ):
            raise ValueError("Expected a numeric activity_id")
        bounded(max_chars, 1, 50000)
        bounded(max_images, 0, 8)
        if type(include_images) is not bool:
            raise ValueError("include_images must be boolean")
        raw = self._run("show", activity_id, "--read", timeout=45)
        ext_links = extract_external_links(raw)
        if ext_links:
            self.db.allow_ext_urls(ext_links)
        text = truncate(_clean(raw), max_chars)
        images = []
        notes = []
        if include_images and max_images > 0:
            for url in extract_inline_image_urls(raw)[:max_images]:
                try:
                    data, mime = fetch_cached_image(
                        self.ext_cache, url, use_zju_cookies=True, allowed_hosts=ZJU_HOSTS
                    )
                    images.append((url.split("?", 1)[0], data, mime))
                except ValueError as exc:
                    notes.append(f"[圖片下載失敗：{url.split('?', 1)[0]} ({exc})]")
        if notes:
            text = truncate(text + "\n\n" + "\n".join(notes), max_chars)
        return text, images

    def fetch_assignment_link(
        self,
        url: str,
        problem_ids: list[str] | None = None,
        include_images: bool = True,
        image_offset: int = 0,
        max_images: int = 6,
        max_chars: int = 12000,
        hide_solutions: bool = False,
        store_solutions=None,
    ):
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("Expected an HTTPS URL")
        bounded(max_chars, 1, 50000)
        bounded(image_offset, 0, 200)
        bounded(max_images, 0, 8)
        if type(include_images) is not bool:
            raise ValueError("include_images must be boolean")
        if problem_ids is not None and (not isinstance(problem_ids, list) or len(problem_ids) > 40):
            raise ValueError("Expected at most 40 problem_ids")
        if not self.db.is_ext_url_allowed(url):
            raise ValueError("URL not in assignment link allowlist; call get_assignment_detail first")
        if type(hide_solutions) is not bool:
            raise ValueError("hide_solutions must be boolean")
        title, full_text, all_images = fetch_cached_page(self.ext_cache, url)
        statement_text, sections = split_solutions(full_text)
        if sections and store_solutions:
            store_solutions(url, sections)
        if hide_solutions:
            full_text = statement_text
            hidden = {img for s in sections for img in s["solution_images"]}
            all_images = [img for img in all_images if img not in hidden and f"[IMG:{img}]" in full_text]
        if problem_ids:
            body, target_images = slice_by_problem_ids(full_text, problem_ids)
        else:
            body, target_images = full_text, all_images
        images = []
        notes = []
        if include_images and max_images > 0:
            batch = target_images[image_offset : image_offset + max_images]
            for img_url in batch:
                try:
                    data, mime = fetch_cached_image(self.ext_cache, img_url)
                    images.append((img_url, data, mime))
                except ValueError as exc:
                    notes.append(f"[圖片下載失敗：{img_url} ({exc})]")
            remaining = len(target_images) - (image_offset + len(batch))
            if remaining > 0:
                notes.append(f"[尚有 {remaining} 張圖片，可用 image_offset={image_offset + len(batch)} 繼續讀取]")
        header = f"# {title}\n來源：{url}\n圖片數：{len(target_images)}\n\n" if title else f"來源：{url}\n圖片數：{len(target_images)}\n\n"
        if hide_solutions and sections:
            header += "（詳解已隱藏並存入伺服器，只供 grade_written_solution 批改使用）\n\n"
        text = truncate(header + body + ("\n\n" + "\n".join(notes) if notes else ""), max_chars)
        return text, images

    def refresh_zju(self, course=""):
        result = run_sync(self.settings, self.db, course=course)
        if result["status"] == "ok":
            result["todo_count"] = len(self._todo(True))
            if course:
                result["synced"] = course
        return result
