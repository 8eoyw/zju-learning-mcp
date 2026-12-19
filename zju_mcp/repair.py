"""Clean-up rules for imported learning events (shared by the importer and the v2 migration)."""

import ast
import json
import re

from .knowledge import normalize, tokens

DICT_RE = re.compile(r"\{\s*['\"](?:point|cause)['\"]\s*:.*\}", re.S)
CORRECT_RE = re.compile(r"^\s*(無|无|没有|沒有|none|n/?a)?\s*[，,、;；]?\s*(答對|答对|正確|正确|全對|全对|correct)\s*[。.]?\s*$", re.I)


def parse_weakness(value) -> tuple[str, str]:
    """Return (point, cause) from a dict, a JSON/Python dict string, or plain text."""
    if isinstance(value, dict):
        return str(value.get("point") or "").strip(), str(value.get("cause") or "").strip()
    text = str(value or "").strip()
    match = DICT_RE.search(text)
    if match:
        raw = match.group(0)
        parsed = None
        for loader in (json.loads, ast.literal_eval):
            try:
                parsed = loader(raw)
                break
            except (ValueError, SyntaxError):
                continue
        if isinstance(parsed, dict):
            return str(parsed.get("point") or "").strip(), str(parsed.get("cause") or "").strip()
    return text, ""


def replace_dict_text(text: str, point: str) -> str:
    """'第3課：{'point': ...}' -> '第3課：<point>'."""
    return DICT_RE.sub(point, str(text or "")).strip()


def means_correct(cause: str) -> bool:
    return bool(CORRECT_RE.match(str(cause or "")))


def similar_point(a: str, b: str, b_extra: str = "", a_extra: str = "") -> bool:
    """Same course weakness? Containment after normalization, or >=60% of the shorter point's tokens
    appear in the other entry (its point plus cause)."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return False
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) >= 2 and short in long_:
        return True
    ta, tb = tokens(a), tokens(b)
    if len(ta) <= len(tb):
        short_t, other = ta, tb | tokens(b_extra)
    else:
        short_t, other = tb, ta | tokens(a_extra)
    if len(short_t) < 2:
        return False
    return len(short_t & other) / len(short_t) >= 0.6


def _richness(row) -> tuple:
    return (bool(row["weakness_cause"]), len(row["weakness"]) + len(row["weakness_cause"]), -row["id"])


def repair_events(con) -> dict:
    """Idempotent fix of imported rows: split dict strings, reclassify '答對', merge duplicate weaknesses."""
    report = {"split": 0, "reclassified_verified": 0, "merged_duplicates": 0, "merged": []}
    rows = con.execute("SELECT * FROM learning_events ORDER BY id").fetchall()
    for row in rows:
        point = cause = None
        for field in ("weakness", "topic", "evidence"):
            if DICT_RE.search(row[field] or ""):
                point, cause = parse_weakness(row[field])
                break
        if point is None:
            continue
        topic = replace_dict_text(row["topic"], point) or point
        status, weakness, wcause, evidence = row["status"], point, cause, row["evidence"]
        if means_correct(cause):
            status, weakness, wcause = "verified", "", ""
            evidence = (evidence + "；" if evidence else "") + f"原紀錄註記：{cause}"
            report["reclassified_verified"] += 1
        con.execute(
            "UPDATE learning_events SET topic=?, status=?, weakness=?, weakness_cause=?, evidence=? WHERE id=?",
            (topic[:300], status, weakness[:1000], wcause[:1000], evidence[:1000], row["id"]),
        )
        report["split"] += 1
    # Separately reclassify plain rows whose cause/weakness text says the answer was correct.
    for row in con.execute(
        "SELECT * FROM learning_events WHERE status='weakness' AND weakness_cause!=''"
    ).fetchall():
        if means_correct(row["weakness_cause"]):
            con.execute(
                "UPDATE learning_events SET status='verified', weakness='', weakness_cause='' WHERE id=?", (row["id"],)
            )
            report["reclassified_verified"] += 1
    weak = con.execute("SELECT * FROM learning_events WHERE status='weakness' ORDER BY id").fetchall()
    removed = set()
    for i, a in enumerate(weak):
        if a["id"] in removed:
            continue
        for b in weak[i + 1 :]:
            if b["id"] in removed or a["course"] != b["course"]:
                continue
            pa, pb = a["weakness"] or a["topic"], b["weakness"] or b["topic"]
            if not similar_point(pa, pb, b["weakness_cause"], a["weakness_cause"]):
                continue
            keep, drop = (a, b) if _richness(a) >= _richness(b) else (b, a)
            note = f"merged #{drop['id']}: {drop['evidence']}"[:300]
            evidence = keep["evidence"] if note in keep["evidence"] else f"{keep['evidence']}；{note}"
            con.execute("UPDATE learning_events SET evidence=? WHERE id=?", (evidence[:1000], keep["id"]))
            con.execute("DELETE FROM learning_events WHERE id=?", (drop["id"],))
            removed.add(drop["id"])
            report["merged"].append([keep["id"], drop["id"]])
            report["merged_duplicates"] += 1
            if drop["id"] == a["id"]:
                break
            a = con.execute("SELECT * FROM learning_events WHERE id=?", (a["id"],)).fetchone()
    return report


def is_duplicate_weakness(con, course: str, point: str, cause: str = "") -> int | None:
    for row in con.execute(
        "SELECT id, topic, weakness, weakness_cause FROM learning_events WHERE status='weakness' AND course=?",
        (course,),
    ):
        other = row["weakness"] or row["topic"]
        if similar_point(point, other, row["weakness_cause"], cause):
            return row["id"]
    return None
