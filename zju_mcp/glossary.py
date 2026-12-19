"""Post-process lecture transcripts with a per-course glossary.

Manual 'replace' rules fire only when a context word is nearby (otherwise the word is only flagged); manual 'mark' rules and automatic
candidates (frequent slide terms that sound the same as a transcript word) are only annotated inline as
「原詞〔建議?〕」, never replaced. The transcript file itself is never modified.
"""

import json
import re
import time
from collections import Counter

from .knowledge import CJK, CJK_RUN, Knowledge

AUTO_MIN_TERM_FREQ = 15
AUTO_MAX_MARKS = 40


def _context_ok(text: str, start: int, end: int, context: list[str], window: int) -> bool:
    if not context:
        return True
    around = text[max(0, start - window) : end + window]
    return any(c in around for c in context)


def _pattern(word: str, ascii_word: bool):
    escaped = re.escape(word)
    return re.compile(rf"(?<![A-Za-z]){escaped}(?![A-Za-z])" if ascii_word else escaped)


def course_terms(course: str, db, kinds=("lecture", "ppt", "homework")) -> Counter:
    """CJK 2-3 gram counts over a course's indexed slides/lectures, cached until the index changes."""
    with db.connect() as con:
        sig_row = con.execute(
            f"""SELECT count(*), coalesce(max(indexed_mtime),0) FROM materials WHERE course=? AND
            kind IN ({",".join("?" * len(kinds))}) AND indexed_mtime>0""",
            (course, *kinds),
        ).fetchone()
        sig = f"{sig_row[0]}:{sig_row[1]}"
        key = f"glossary_terms:{course}"
        hit = con.execute("SELECT value_json FROM kv_cache WHERE key=?", (key,)).fetchone()
        if hit:
            cached = json.loads(hit[0])
            if cached.get("sig") == sig:
                return Counter(cached["terms"])
        counts: Counter = Counter()
        for (content,) in con.execute(
            f"""SELECT f.content FROM material_fts f JOIN materials m ON m.material_id=f.material_id
            WHERE m.course=? AND m.kind IN ({",".join("?" * len(kinds))})""",
            (course, *kinds),
        ):
            for run in CJK_RUN.findall(content):
                for n in (2, 3):
                    counts.update(run[i : i + n] for i in range(len(run) - n + 1))
    terms = {t: c for t, c in counts.items() if c >= 3}
    with db.connect(write=True) as con:
        con.execute(
            "INSERT OR REPLACE INTO kv_cache VALUES(?,?,?)",
            (key, json.dumps({"sig": sig, "terms": terms}, ensure_ascii=False), time.time()),
        )
    return Counter(terms)


def _auto_candidates(text: str, terms: Counter, protected: list[tuple[int, int]]):
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return []
    frequent = {t: c for t, c in terms.items() if c >= AUTO_MIN_TERM_FREQ}
    if not frequent:
        return []
    cache: dict[str, str] = {}

    def py(ch):
        if ch not in cache:
            cache[ch] = lazy_pinyin(ch)[0] if re.match(f"[{CJK}]", ch) else ""
        return cache[ch]

    by_sound: dict[tuple, str] = {}
    for term, count in sorted(frequent.items(), key=lambda kv: -kv[1]):
        key = tuple(py(c) for c in term)
        if all(key):
            by_sound.setdefault(key, term)
    sounds = [py(c) for c in text]
    found = []
    i = 0
    while i < len(text):
        hit = None
        for n in (3, 2):
            seg = text[i : i + n]
            key = tuple(sounds[i : i + n])
            if len(seg) < n or not all(key):
                continue
            term = by_sound.get(key)
            if term and term != seg and terms.get(seg, 0) <= 1:
                if not any(a < i + n and i < b for a, b in protected):
                    hit = (i, i + n, seg, term)
                    break
        if hit:
            found.append(hit)
            i = hit[1]
        else:
            i += 1
    return found


def apply_glossary(text: str, course: str, knowledge: Knowledge, db=None, auto: bool = True):
    data = knowledge.glossary(course)
    window = int(data.get("window") or 20)
    replaced: Counter = Counter()
    for rule in sorted(data.get("replace") or [], key=lambda r: -len(str(r.get("wrong", "")))):
        wrong, right = str(rule.get("wrong") or ""), str(rule.get("right") or "")
        if not wrong or not right:
            continue
        rx, context = _pattern(wrong, bool(rule.get("ascii"))), [str(c) for c in rule.get("context") or []]
        source = text

        def sub(m, source=source, context=context, wrong=wrong, right=right):
            if _context_ok(source, m.start(), m.end(), context, window):
                replaced[(wrong, right)] += 1
                return right
            return m.group(0)

        text = rx.sub(sub, text)
    marks = []
    for rule in data.get("replace") or []:  # context missing: keep the word, flag it as uncertain
        wrong, right = str(rule.get("wrong") or ""), str(rule.get("right") or "")
        if wrong and right and rule.get("context") and rule.get("mark_if_unsure", True):
            for m in _pattern(wrong, bool(rule.get("ascii"))).finditer(text):
                marks.append((m.start(), m.end(), wrong, right, "unsure"))
    for rule in data.get("mark") or []:
        wrong, suggest = str(rule.get("wrong") or ""), str(rule.get("suggest") or "")
        if wrong and suggest:
            for m in _pattern(wrong, wrong.isascii()).finditer(text):
                marks.append((m.start(), m.end(), wrong, suggest, "manual"))
    if auto and db is not None:
        protected = [(a, b) for a, b, *_ in marks]
        try:
            terms = course_terms(course, db)
        except Exception:  # glossary is best-effort; never break reading a transcript
            terms = Counter()
        for a, b, seg, term in _auto_candidates(text, terms, protected)[: AUTO_MAX_MARKS * 4]:
            marks.append((a, b, seg, term, "auto"))
    marks.sort()
    out, last, counts = [], 0, Counter()
    for a, b, word, suggest, source in marks:
        if a < last:
            continue
        out += [text[last:b], f"〔{suggest}?〕"]
        last = b
        counts[(word, suggest, source)] += 1
    out.append(text[last:])
    return "".join(out), {
        "replaced": [{"from": w, "to": r, "count": c} for (w, r), c in replaced.items()],
        "marked": [
            {"word": w, "suggest": s, "count": c, "source": src} for (w, s, src), c in counts.most_common(AUTO_MAX_MARKS)
        ],
        "note": "replaced = glossary fixes with matching context; 〔x?〕 marks are unverified suggestions.",
    }
