"""weekly_overview: deadlines and newly added materials, one block per course."""

from datetime import datetime, timedelta

from .config import bounded
from .materials import SHANGHAI

KIND_LABELS = {
    "transcript": "recordings",  # lecture transcripts
    "ppt": "slides",  # classroom slide screenshots
    "lecture": "handouts",
    "homework": "homework_files",
    "report": "reports",
    "other": "other",
}


def weekly_overview(bridge, materials, days=7):
    bounded(days, 1, 31)
    today = datetime.now(SHANGHAI).date()
    blocks: dict[str, dict] = {}

    def block(course):
        return blocks.setdefault(course, {"course": course, "deadlines": []})

    errors = {}
    try:
        for item in bridge.list_deadlines(days)["deadlines"]:
            entry = {k: item[k] for k in ("title", "due", "hours_left", "urgency", "activity_id")}
            block(item["course"])["deadlines"].append(entry)
    except (RuntimeError, ValueError) as exc:
        errors["deadlines"] = str(exc)
    try:
        for item in bridge.list_exams()["exams"]:
            if item.get("days_left", days + 1) <= days:
                entry = {k: item[k] for k in ("type", "time", "days_left", "place", "seat") if k in item}
                block(item["course"]).setdefault("exams", []).append(entry)
    except (RuntimeError, ValueError) as exc:
        errors["exams"] = str(exc)
    listing = materials.list_materials("", "all", False, 200, "", "", days)
    for item in listing["materials"]:
        label = KIND_LABELS.get(item["kind"], "other")
        new = block(item["course"]).setdefault("new", {})
        entry = {"date": item["date"], "filename": item["filename"], "material_id": item["material_id"]}
        if item.get("pages"):
            entry["pages"] = item["pages"]
        new.setdefault(label, []).append(entry)
    for b in blocks.values():
        for items in b.get("new", {}).values():
            items.sort(key=lambda e: e["date"], reverse=True)

    def order(b):
        hours = [d["hours_left"] for d in b["deadlines"]] + [e["days_left"] * 24 for e in b.get("exams", [])]
        return (min(hours) if hours else float("inf"), b["course"])

    courses = sorted(blocks.values(), key=order)
    for b in courses:
        if not b["deadlines"]:
            del b["deadlines"]
    result = {
        "range": f"{(today - timedelta(days=days - 1)):%m-%d} ~ {(today + timedelta(days=days)):%m-%d}",
        "note": f"deadlines: due in the next {days} days or overdue; exams: in the next {days} days; new: added in the last {days} days",
        "courses": courses,
    }
    if listing.get("has_more"):
        result["more_materials"] = "list_materials(days=...) for the full list"
    if errors:
        result["errors"] = errors
    return result
