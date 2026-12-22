import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Settings, bounded, truncate
from .courses import resolve
from .db import Database
from .ext_fetch import (
    PROBLEM_MARKER_RE,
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
EXAM_CACHE_SECONDS = 12 * 3600  # schedules rarely change, and each fetch may sign the student out of zdbk
ISO_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|\+00:00)")


def local_time(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(SHANGHAI)


ANSWER_RE = re.compile(r"答案|参考答案|參考答案|解答|题解|題解|solution", re.I)
CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def current_term():
    """'2026-2027-1' (autumn/winter, Aug–Jan) or '2026-2027-2' (spring/summer, Feb–Jul)."""
    now = datetime.now(SHANGHAI)
    year = now.year if now.month >= 8 else now.year - 1
    return f"{year}-{year + 1}-{1 if now.month >= 8 or now.month == 1 else 2}"


def fmt_local(dt):
    """'12-27 23:00' this year, '2027-01-03 23:00' otherwise (Asia/Shanghai)."""
    dt = dt.astimezone(SHANGHAI)
    return dt.strftime("%m-%d %H:%M" if dt.year == datetime.now(SHANGHAI).year else "%Y-%m-%d %H:%M")


def cn_number(text):
    """Arabic or simple Chinese numerals (第十四章 -> 14); None if absent."""
    m = re.search(r"\d+", text)
    if m:
        return int(m[0])
    m = re.search(r"[零一二两三四五六七八九十]+", text)
    if not m:
        return None
    run, total = m[0], 0
    if "十" in run:
        tens, _, ones = run.partition("十")
        total = (CN_DIGITS.get(tens, 1) if tens else 1) * 10 + (CN_DIGITS.get(ones, 0) if ones else 0)
    else:
        for ch in run:
            total = total * 10 + CN_DIGITS[ch]
    return total


def assignment_number(title):
    """HW10 频率响应 -> 10; 第14章作业 -> 14; 作业5 -> 5."""
    m = re.search(r"(?i)(?:hw|homework|作业|作業|assignment)\s*0*(\d+)", title) or re.search(
        r"第\s*([0-9零一二两三四五六七八九十]+)\s*[章次讲講周週]", title
    )
    return cn_number(m[1]) if m else None


def normalize_problem_id(pid):
    return re.sub(r"\s+", "", str(pid or "")).upper()


def match_problem(pid, ids):
    """Exact ID, else IDs ending with '-<pid>' (KP3-03 -> CH10-KP3-03)."""
    pid = normalize_problem_id(pid)
    if pid in ids:
        return [pid]
    return [i for i in ids if i.endswith("-" + pid)]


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

    def list_deadlines(self, days=21, force=False, include_all=False):
        bounded(days, 1, 365)
        if type(force) is not bool or type(include_all) is not bool:
            raise ValueError("force and include_all must be boolean")
        items = self._todo(force)
        now = datetime.now(SHANGHAI)
        result, hidden = [], 0
        for row in items:
            if "end_time" not in row:
                continue
            if not include_all and ANSWER_RE.search(row["title"]):
                hidden += 1  # answer keys posted as 'homework' that nobody submits
                continue
            due = local_time(row["end_time"])
            left = due - now
            if left <= timedelta(days=days):
                hours = left.total_seconds() / 3600
                result.append(
                    {
                        "course": row["course"],
                        "title": row["title"],
                        "due": fmt_local(due),
                        "hours_left": round(hours, 1),
                        "urgency": urgency(hours),
                        "activity_id": row["activity_id"],
                    }
                )
        result.sort(key=lambda r: r["hours_left"])
        return {"deadlines": result, **({"hidden_answer_items": hidden} if hidden else {})}

    # ---------- exams ----------
    def _exam_cache(self):
        with self.db.connect() as con:
            hit = con.execute("SELECT value_json,updated_at FROM kv_cache WHERE key='exams'").fetchone()
        return (json.loads(hit[0]), hit[1]) if hit else (None, 0.0)

    def _exam_rows(self, force=False):
        """(rows, fetched_at, error). A failed refresh falls back to the last good copy, however old."""
        rows, fetched = self._exam_cache()
        if rows is not None and not force and time.time() - fetched < EXAM_CACHE_SECONDS:
            return rows, fetched, ""
        try:
            data = json.loads(self._run("zdbk", "exams", "--json", timeout=60))
            if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
                raise ValueError
            fresh = [
                {
                    "course": re.sub(r"\s*\[补考\]$", "", str(x["name"])),
                    "term": str(x["term"]),
                    "exams": [
                        {k: str(e.get(k) or "") for k in ("kind", "date", "start", "end", "raw", "place", "seat")}
                        for e in x["exams"]
                    ],
                }
                for x in data
            ]
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
            error = str(exc) if isinstance(exc, RuntimeError) else "Invalid ZJU exams response"
            if rows is None:
                raise RuntimeError(error) from None
            return rows, fetched, error
        fetched = time.time()
        with self.db.connect(write=True) as con:
            con.execute("INSERT OR REPLACE INTO kv_cache VALUES('exams',?,?)", (json.dumps(fresh), fetched))
        return fresh, fetched, ""

    def enrolled_courses(self):
        """Course names of the current and later terms, from the cached exam list only (no network)."""
        rows, _ = self._exam_cache()
        return sorted({r["course"] for r in rows or [] if r["term"] >= current_term()})

    def list_exams(self, course="", include_past=False, force=False, knowledge=None):
        if type(include_past) is not bool or type(force) is not bool:
            raise ValueError("include_past and force_refresh must be boolean")
        rows, fetched, error = self._exam_rows(force)
        now, term = datetime.now(SHANGHAI), current_term()
        if not include_past:
            rows = [r for r in rows if r["term"] >= term]
        if (course or "").strip():
            names = sorted({r["course"] for r in rows})
            name = resolve(course, [{"course": n, "course_id": ""} for n in names], knowledge)
            rows = [r for r in rows if r["course"] == name]
        exams, missing = [], []
        for r in rows:
            for e in r["exams"]:
                item = {"course": r["course"], "type": e["kind"], "term": r["term"]}
                if e["date"]:
                    day = datetime.fromisoformat(e["date"]).date()
                    ended = local_time(e["end"]) < now if e["end"] else day < now.date()
                    if ended and not include_past:
                        continue
                    hours = f" {e['start'][11:]}-{e['end'][11:]}" if e["start"] else ""
                    item["time"] = f"{e['date']} 周{'一二三四五六日'[day.weekday()]}{hours}"
                    item["days_left"] = (day - now.date()).days
                else:  # e.g. '冬第3天(10:30-12:30)' before the calendar is fixed
                    item["time"] = e["raw"]
                item["place"] = e["place"] or "未公布"
                if e["seat"]:
                    item["seat"] = e["seat"]
                exams.append(item)
            if r["term"] == term and not r["exams"]:
                missing.append(r["course"])
        exams.sort(key=lambda x: x["time"] if "days_left" in x else "9999")
        dated = {x["course"] for x in exams if x["term"] == term}
        missing = sorted(set(missing) - dated)
        result = {"exams": exams, "updated_at": fmt_local(datetime.fromtimestamp(fetched, SHANGHAI))}
        if missing:
            result["no_schedule"] = missing
            result["no_schedule_note"] = "教務網沒有排考試時間：可能是隨堂考、交論文或尚未公布，不代表不考試"
        if error:
            result["warning"] = f"refresh failed, showing the copy from updated_at: {error}"
        return result

    # ---------- assignments and problem banks ----------
    def homework(self, course):
        """Homework activities of a course (all semesters with that name), cached for an hour."""
        key = f"activities:{course}"
        with self.db.connect() as con:
            hit = con.execute(
                "SELECT value_json FROM kv_cache WHERE key=? AND updated_at>?", (key, time.time() - 3600)
            ).fetchone()
        if hit:
            return json.loads(hit[0])
        try:
            data = json.loads(self._run("activities", course, "--type", "homework", "--json", timeout=60))
        except ValueError:
            raise RuntimeError("Invalid ZJU activities response") from None
        rows = []
        for x in data if isinstance(data, list) else []:
            if not isinstance(x, dict) or not str(x.get("id", "")).isdigit():
                continue
            rows.append(
                {
                    "activity_id": str(x["id"]),
                    "title": _clean(str(x.get("title") or ""))[:300],
                    "course_id": x.get("course_id"),
                    "end_time": x.get("end_time") or "",
                }
            )
        with self.db.connect(write=True) as con:
            con.execute("INSERT OR REPLACE INTO kv_cache VALUES(?,?,?)", (key, json.dumps(rows), time.time()))
        return rows

    def find_assignment(self, course, hw):
        hw = str(hw or "").strip()
        rows = self.homework(course)
        if hw.isdigit() and len(hw) > 5:
            match = [r for r in rows if r["activity_id"] == hw]
        else:
            number = assignment_number(hw) if not hw.isdigit() else int(hw)
            if number is None:
                number = cn_number(hw)
            if number is not None:
                match = [r for r in rows if assignment_number(r["title"]) == number]
            else:
                match = [r for r in rows if hw.lower() in r["title"].lower()]
            if len(match) > 1 and hw:  # 'HW11 反馈' also narrows by the rest of the text
                words = [w for w in re.split(r"[\s\d]+", re.sub(r"(?i)hw|作业|作業", " ", hw)) if w]
                narrowed = [r for r in match if all(w in r["title"] for w in words)]
                match = narrowed or match
            if len(match) > 1:
                plain = [r for r in match if not ANSWER_RE.search(r["title"])]
                match = plain or match
        if not match:
            return None, [r["title"] for r in rows]
        # Same title in several semesters: the most recent deadline is this semester's.
        match.sort(key=lambda r: (r["end_time"], r["activity_id"]), reverse=True)
        return match[0], []

    def _detail_raw(self, activity_id):
        key = f"show:{activity_id}"
        with self.db.connect() as con:
            hit = con.execute(
                "SELECT value_json FROM kv_cache WHERE key=? AND updated_at>?", (key, time.time() - 3600)
            ).fetchone()
        if hit:
            return json.loads(hit[0])
        raw = self._run("show", activity_id, "--read", timeout=45)
        with self.db.connect(write=True) as con:
            con.execute("INSERT OR REPLACE INTO kv_cache VALUES(?,?,?)", (key, json.dumps(raw), time.time()))
        return raw

    def _images(self, urls, max_images, notes):
        images = []
        for url in urls[:max_images]:
            try:
                data, mime = fetch_cached_image(self.ext_cache, url)
                images.append((url, data, mime))
            except ValueError as exc:
                notes.append(f"[圖片下載失敗：{url} ({exc})]")
        if len(urls) > max_images:
            notes.append(f"[另有 {len(urls) - max_images} 張圖未附上]")
        return images

    def get_problem(self, course, hw="", problem_id="", hide_solutions=True, max_images=6, max_chars=12000):
        bounded(max_images, 0, 8)
        bounded(max_chars, 1, 50000)
        if type(hide_solutions) is not bool:
            raise ValueError("hide_solutions must be boolean")
        if not hw and not problem_id:
            raise ValueError("Give hw (e.g. HW10) and/or problem_id (e.g. KP3-03)")
        if not hw:  # a bare problem_id: look in banks already fetched for this course
            stored = self.db.find_solutions(problem_id, course)
            if not stored:
                raise ValueError("Unknown problem_id; give hw too so the assignment's problem bank is fetched")
            hw = stored[0]["assignment"] or ""
            if not hw:
                return self._from_stored(stored, problem_id, hide_solutions, max_images, max_chars)
        act, titles = self.find_assignment(course, hw)
        if act is None:
            return {
                "error": "assignment_not_found",
                "course": course,
                "hw": hw,
                "assignments": titles[-30:],
            }, []
        raw = self._detail_raw(act["activity_id"])
        links = extract_external_links(raw)
        if links:
            self.db.allow_ext_urls(links)
        due = ""
        if act["end_time"]:
            try:
                due = fmt_local(local_time(act["end_time"]))
            except ValueError:
                pass
        head = f"# {course} · {act['title']}" + (f"（截止 {due}）" if due else "") + f"\nactivity_id: {act['activity_id']}"
        bank = None
        for url in links:
            try:
                title, text, images = fetch_cached_page(self.ext_cache, url)
            except ValueError:
                continue
            if PROBLEM_MARKER_RE.search(text):
                bank = (url, text, images)
                break
        notes = []
        if bank is None:
            if problem_id:
                notes.append(f"[這份作業沒有外部題庫，找不到題號 {problem_id}；以下是作業說明]")
            text, images = self.get_assignment_detail_with_images(act["activity_id"], max_chars, True, max_images)
            return truncate(head + "\n" + "\n".join(notes) + "\n\n" + text, max_chars), images
        url, full_text, _ = bank
        statement_text, sections = split_solutions(full_text)
        if sections:
            self.db.store_solutions(url, sections, course, act["title"])
        ids = [s["problem_id"] for s in sections]
        # Problems the assignment names explicitly (e.g. '重点关注习题') come first in the list.
        assigned = [i for i in ids if i in raw.upper()]
        if not problem_id:
            listing = []
            for s in sections:
                line = re.sub(r"\[IMG:[^\]]+\]|[#>*`$]", " ", s["statement"])
                line = " ".join(line.replace(s["problem_id"], "", 1).split()).lstrip("：:.、 ")
                listing.append({"problem_id": s["problem_id"], "summary": line[:70], **({"assigned": True} if s["problem_id"] in assigned else {})})
            return {
                "course": course,
                "assignment": act["title"],
                "activity_id": act["activity_id"],
                **({"due": due} if due else {}),
                "source": url,
                "problems": listing,
                "hint": "用 get_problem(course, hw, problem_id) 取單題（含圖）。",
            }, []
        found = match_problem(problem_id, ids)
        if len(found) != 1:
            return {
                "error": "problem_not_found" if not found else "ambiguous_problem_id",
                "problem_id": problem_id,
                "candidates": found or [i for i in ids][:60],
            }, []
        section = next(s for s in sections if s["problem_id"] == found[0])
        body_source = statement_text if hide_solutions else full_text
        body, image_urls = slice_by_problem_ids(body_source, [found[0]])
        if hide_solutions:
            hidden = set(section["solution_images"])
            image_urls = [u for u in image_urls if u not in hidden]
        images = self._images(image_urls, max_images, notes)
        tail = "\n\n（詳解已隱藏；需要時用 get_solution 取得）" if hide_solutions and section["solution"] else ""
        if not section["solution"]:
            tail = "\n\n（題庫沒有這題的詳解）"
        text = f"{head}\n來源：{url}\n\n{body}{tail}" + ("\n\n" + "\n".join(notes) if notes else "")
        return truncate(text, max_chars), images

    def _from_stored(self, stored, problem_id, hide_solutions, max_images, max_chars):
        row = stored[0]
        notes = []
        urls = list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", row["statement"])))
        text = f"# {row['problem_id']}\n來源：{row['source']}\n\n{row['statement']}"
        if not hide_solutions and row["solution"]:
            text += "\n\n" + row["solution"]
            urls += row["solution_images"]
        images = self._images(urls, max_images, notes)
        return truncate(text + ("\n\n" + "\n".join(notes) if notes else ""), max_chars), images

    def get_solution(self, problem_id, course="", max_images=6, max_chars=12000):
        bounded(max_images, 0, 8)
        bounded(max_chars, 1, 50000)
        if not normalize_problem_id(problem_id):
            raise ValueError("Expected a problem_id such as KP3-03")
        stored = self.db.find_solutions(problem_id, course)
        exact = [r for r in stored if r["problem_id"].upper() == normalize_problem_id(problem_id)]
        stored = exact or stored
        distinct = list(dict.fromkeys((r["problem_id"], r["source"]) for r in stored))
        if not stored:
            return {
                "error": "solution_not_stored",
                "problem_id": problem_id,
                "hint": "先用 get_problem(course, hw, problem_id) 抓題目，詳解會同時存起來。",
            }, []
        if len(distinct) > 1:
            return {
                "error": "ambiguous_problem_id",
                "candidates": [{"problem_id": p, "source": s} for p, s in distinct],
                "hint": "給完整題號（如 CH10-KP3-03）或加 course。",
            }, []
        row = stored[0]
        if not row["solution"].strip():
            return {"problem_id": row["problem_id"], "solution": None, "note": "題庫沒有這題的詳解。"}, []
        notes = []
        images = self._images(row["solution_images"], max_images, notes)
        head = f"# {row['problem_id']} 詳解" + (f"（{row['course']} · {row['assignment']}）" if row["assignment"] else "")
        text = f"{head}\n來源：{row['source']}\n\n{row['solution']}" + ("\n\n" + "\n".join(notes) if notes else "")
        return truncate(text, max_chars), images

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
        if sections:
            self.db.store_solutions(url, sections)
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
            header += "（詳解已隱藏；需要時用 get_solution 取得）\n\n"
        text = truncate(header + body + ("\n\n" + "\n".join(notes) if notes else ""), max_chars)
        return text, images

    def refresh_zju(self, course=""):
        result = run_sync(self.settings, self.db, course=course)
        with self.db.connect(write=True) as con:
            con.execute("DELETE FROM kv_cache WHERE key LIKE 'activities:%' OR key LIKE 'show:%'")
        if result["status"] == "ok":
            result["todo_count"] = len(self._todo(True))
            if course:
                result["synced"] = course
        return result
