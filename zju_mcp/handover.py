"""Parse Markdown or JSON learning handover documents into structured learning events."""

import json
import re

from .db import STATUSES

LABEL_MAP = (
    (re.compile(r"^(已學|已学|已講|已讲|完成|delivered|learned|covered)\s*[:：]\s*", re.I), "delivered"),
    (re.compile(r"^(互動|互动|追問|追问|engaged|qa)\s*[:：]\s*", re.I), "engaged"),
    (re.compile(r"^(已驗證|已验证|掌握|通過|通过|verified|mastered)\s*[:：]\s*", re.I), "verified"),
    (re.compile(r"^(跳過|跳过|略過|略过|skipped)\s*[:：]\s*", re.I), "skipped"),
    (re.compile(r"^(易錯|易错|薄弱|弱點|弱点|錯誤|错误|mistake|weakness|review|待複習|待复习)\s*[:：]\s*", re.I), "weakness"),
)
HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$")
BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")


def _split_items(text: str, max_item_len: int = 280) -> list[str]:
    parts = [p.strip() for p in re.split(r"[；;]+", text) if p.strip()]
    if len(parts) > 1:
        return [p[:max_item_len] for p in parts]
    if len(text) <= max_item_len:
        return [text.strip()]
    parts = [p.strip() for p in re.split(r"[、，,]+", text) if p.strip()]
    return [p[:max_item_len] for p in parts] if len(parts) > 1 else [text[:max_item_len].strip()]


def parse_handover(content: str, *, default_course: str = "", fmt: str = "auto") -> list[dict]:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Empty handover content")
    if len(content) > 60_000:
        raise ValueError("Handover content too large (max 60000 chars)")
    if fmt not in ("auto", "json", "md"):
        raise ValueError("format must be auto, json or md")

    stripped = content.strip()
    use_json = fmt == "json" or (fmt == "auto" and stripped[:1] in ("[", "{"))
    if use_json:
        raw = json.loads(stripped)
        items = raw.get("events", []) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ValueError("Expected a JSON list of events or {'events': [...]}")
        events = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Each event must be an object")
            status = str(item.get("status") or "delivered").strip()
            if status not in STATUSES:
                raise ValueError(f"Invalid status: {status}")
            course = str(item.get("course") or default_course).strip()
            topic = str(item.get("topic") or "").strip()
            if not course or not topic:
                raise ValueError("Each event requires course and topic")
            events.append(
                {
                    "course": course[:200],
                    "topic": topic[:300],
                    "status": status,
                    "evidence": str(item.get("evidence") or "")[:1000],
                    "weakness": item["weakness"]
                    if isinstance(item.get("weakness"), dict)
                    else str(item.get("weakness") or "")[:1000],
                    "weakness_cause": str(item.get("weakness_cause") or "")[:1000],
                    "material_ids": item.get("material_ids") if isinstance(item.get("material_ids"), list) else None,
                }
            )
        return events

    current_course = default_course.strip()
    events: list[dict] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hm = HEADING_RE.match(line)
        if hm:
            heading = hm.group(1).strip()
            # Ignore generic meta headings that aren't course names.
            if heading not in {"交接", "學習進度", "学习进度", "Handover", "Progress", "Summary", "歷史進度", "历史进度"}:
                current_course = heading[:200]
            continue
        bm = BULLET_RE.match(raw_line)
        body = bm.group(1).strip() if bm else line
        matched_status = None
        rest = body
        for pattern, st in LABEL_MAP:
            m = pattern.match(body)
            if m:
                matched_status = st
                rest = body[m.end() :].strip()
                break
        if matched_status is None:
            continue
        course = current_course or default_course.strip()
        if not course:
            raise ValueError("Specify course or add a course heading (## <course name>)")
        if matched_status == "weakness":
            for piece in _split_items(rest):
                events.append(
                    {
                        "course": course,
                        "topic": piece[:300],
                        "status": "weakness",
                        "evidence": "imported from handover",
                        "weakness": piece[:1000],
                        "material_ids": None,
                    }
                )
        else:
            events.append(
                {
                    "course": course,
                    "topic": rest[:300],
                    "status": matched_status,
                    "evidence": rest[:1000] if matched_status == "verified" else "imported from handover",
                    "weakness": "",
                    "material_ids": None,
                }
            )
    if not events:
        raise ValueError("No recognizable learning events found in handover text")
    return events
