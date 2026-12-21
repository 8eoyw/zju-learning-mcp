"""Resolve what the user typed as a course ('電路', 'RF', '大物') to the synced course name.

Order: exact name or course ID -> alias table (course_aliases.yaml) -> unique substring. Comparison is by
pinyin, so Traditional/Simplified spellings and case do not matter. No match raises CourseNotFound with the
closest course names, which the tool layer returns as candidates instead of an error.
"""

import difflib
import re
from functools import lru_cache

from .knowledge import Knowledge, nfkc


class CourseNotFound(ValueError):
    def __init__(self, query: str, candidates: list[str], ambiguous: bool = False):
        super().__init__(f"Unknown course: {query}")
        self.query, self.candidates, self.ambiguous = query, candidates, ambiguous

    def as_result(self) -> dict:
        return {
            "error": "ambiguous_course" if self.ambiguous else "course_not_found",
            "query": self.query,
            "candidates": self.candidates,
            "hint": "請用 candidates 裡的課程名稱重試。",
        }


@lru_cache(maxsize=4096)
def key(text: str) -> str:
    """Pinyin-folded comparison key: '電路' == '电路' == 'dianlu'; 'Ⅱ' -> 'ii'; spaces/punctuation dropped."""
    from pypinyin import lazy_pinyin

    text = re.sub(r"[\s\-_·・()（）【】\[\]]+", "", nfkc(text).lower())
    return "".join(lazy_pinyin(text))


def resolve(query: str, courses: list[dict], knowledge: Knowledge) -> str:
    """courses: [{'course': name, 'course_id': id}] as returned by Materials._courses()."""
    q = (query or "").strip()
    if not q:
        return ""
    names = [c["course"] for c in courses]
    for c in courses:
        if q == c["course"] or (c.get("course_id") and q == str(c["course_id"])):
            return c["course"]
    kq = key(q)
    if not kq:
        raise CourseNotFound(q, names[:5])

    def available(canonical):
        kc = key(canonical)
        exact = [n for n in names if key(n) == kc]
        return exact or [n for n in names if kc in key(n) or key(n) in kc]

    for canonical, aliases in knowledge.course_aliases().items():
        if any(key(a) == kq for a in [canonical, *aliases]):
            hits = available(canonical)
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise CourseNotFound(q, hits, ambiguous=True)
    for n in names:
        if key(n) == kq:
            return n
    contains = [n for n in names if kq in key(n)]
    if len(contains) == 1:
        return contains[0]
    if contains:
        raise CourseNotFound(q, contains, ambiguous=True)
    scored = sorted(names, key=lambda n: -difflib.SequenceMatcher(None, kq, key(n)).ratio())
    raise CourseNotFound(q, scored[:3])
