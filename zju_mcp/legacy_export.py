"""Export the learning records of v0.2 (learning_events, problem_sessions) to Markdown.

Learning tracking was removed in v0.3; old databases keep those tables untouched. This writes one line per
record (date, problem/topic, what went wrong), grouped by course and chapter.
"""

import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
STATUS = {
    "delivered": "已講",
    "engaged": "練習",
    "verified": "答對",
    "skipped": "跳過",
    "weakness": "錯",
    "guided_done": "引導完成",
    "cold_rewrite_pass": "白紙重寫通過",
    "transfer_pass": "換題通過",
}


def chapter_of(text: str) -> str:
    if m := re.search(r"CH0*(\d+)-", text, re.I):
        return f"第{m[1]}章"
    if m := re.search(r"第\s*(\d+)\s*([章課课講讲])", text):
        return f"第{m[1]}{m[2]}"
    if m := re.search(r"(?i)\bHW\s*0*(\d+)", text):
        return f"第{m[1]}章"
    if m := re.search(r"作业\s*(\d+)|作業\s*(\d+)", text):
        return f"作業{m[1] or m[2]}"
    return "其他"


def _day(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), SHANGHAI).strftime("%m-%d")
    except (TypeError, ValueError, OverflowError):
        return "??-??"


def _one_line(*parts) -> str:
    text = "；".join(p.strip() for p in parts if p and str(p).strip())
    return " ".join(text.split())


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def export_markdown(db_path, now=None) -> tuple[str, dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    tables = _tables(con)
    groups: dict[str, dict[str, list[tuple[float, str]]]] = defaultdict(lambda: defaultdict(list))
    counts = {"events": 0, "session_steps": 0, "sessions": 0}
    if "learning_events" in tables:
        for r in con.execute("SELECT * FROM learning_events ORDER BY ts, id"):
            keys = r.keys()
            topic = (r["topic"] or "").strip()
            status = STATUS.get(r["status"], r["status"])
            what = ""
            evidence = re.sub(r"\s*\(?imported from study\.sqlite3[^；)]*\)?", "", r["evidence"] or "").strip("；; ")
            if r["status"] == "weakness":
                cause = r["weakness_cause"] if "weakness_cause" in keys else ""
                point = (r["weakness"] or "").strip()
                if point and point in topic:  # the weakness only repeats the topic; the evidence says what was wrong
                    point = ""
                what = _one_line(point, f"原因：{cause}" if cause else "", evidence if not (point or cause) else "")
            elif r["status"] in ("verified", "engaged"):
                what = evidence
            line = f"- {_day(r['ts'])} {topic} — {status}" + (f"：{what}" if what else "")
            groups[r["course"]][chapter_of(topic)].append((r["ts"], line))
            counts["events"] += 1
    if "problem_sessions" in tables:
        for s in con.execute("SELECT * FROM problem_sessions ORDER BY created_at, id"):
            counts["sessions"] += 1
            pid = s["problem_id"]
            chapter = chapter_of(pid)
            sheet = json.loads(s["answer_sheet_json"] or "[]")
            plans = {(p.get("step"), p.get("ts")): p.get("text", "") for p in json.loads(s["plans_json"] or "[]")}
            hints = {(h.get("step"), h.get("ts")): h.get("level") for h in json.loads(s["hint_log_json"] or "[]")}
            state = "解完" if s["status"] == "done" and s["solved"] else f"停在第 {s['current_step']} 步（{s['phase']}）"
            groups[s["course"]][chapter].append(
                (s["created_at"], f"- {_day(s['created_at'])} {pid} — 解題紀錄，{state}")
            )
            for step in sheet:
                key = (step.get("step"), step.get("ts"))
                hint = hints.get(key)
                mark = "對" if step.get("correct") else "錯"
                plan = plans.get(key, "")
                detail = _one_line(
                    plan if not step.get("correct") else "",
                    f"寫：{step.get('line')}" if step.get("line") else "",
                    f"提示 L{hint}" if hint else "",
                )
                groups[s["course"]][chapter].append(
                    (step.get("ts") or s["created_at"],
                     f"  - {_day(step.get('ts') or s['created_at'])} {pid} 第{step.get('step')}步 {mark}"
                     + (f"：{detail}" if detail else ""))
                )
                counts["session_steps"] += 1
    con.close()
    stamp = (now or datetime.now(SHANGHAI)).strftime("%Y-%m-%d %H:%M")
    out = [
        "# 學習紀錄匯出",
        "",
        f"匯出時間 {stamp}（Asia/Shanghai）。來源：zju-mcp v0.2 的 learning_events 與 problem_sessions 表；",
        "v0.3 起學習追蹤移除，這份檔案是唯一的可讀版本，舊表留在資料庫裡不再讀寫。",
        "每行：日期、題號或主題、狀態，冒號後是錯在哪／答題內容。",
    ]
    for course in sorted(groups):
        out += ["", f"## {course}"]
        chapters = groups[course]
        for chapter in sorted(chapters, key=lambda c: (c == "其他", int(re.sub(r"\D", "", c) or 999), c)):
            out += ["", f"### {chapter}", ""]
            # Keep each session's steps right under its header line.
            out += [line for _, line in chapters[chapter]]
    return "\n".join(out) + "\n", counts
