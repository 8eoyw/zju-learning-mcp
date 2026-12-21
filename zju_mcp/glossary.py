"""Fix ASR terms in lecture transcripts with a hand-written per-course glossary.

<ZJU_DATA_DIR>/glossary/<course>.yaml (merged over the packaged zju_mcp/knowledge/glossary/<course>.yaml):

    replace:                 # always replaced
      西派: C_π
      摩斯馆: MOS管
      gm: g_m                # pure-ASCII words only match as whole words (not inside 'gmail')
    context_replace:         # replaced only when a context word is within `window` characters
      - {wrong: 小店路, right: 小电容, context: [电容]}

A hit is replaced in place with no marker. The file is re-read on every call. Transcript files are never
modified; the fixes apply when reading and in search snippets.
"""

import re
from collections import Counter

from .knowledge import Knowledge


def _pattern(word: str):
    escaped = re.escape(word).replace(r"\ ", r"\s*")
    if word.isascii():
        return re.compile(rf"(?<![A-Za-z]){escaped}(?![A-Za-z])", re.I)
    return re.compile(escaped)


def rules(data: dict) -> list[tuple[str, str, list[str]]]:
    """[(wrong, right, context)] from either the mapping form or the older list-of-dicts form."""
    out = []
    for key in ("replace", "context_replace"):
        section = data.get(key) or []
        if isinstance(section, dict):
            section = [{"wrong": w, "right": r} for w, r in section.items()]
        for rule in section if isinstance(section, list) else []:
            if not isinstance(rule, dict):
                continue
            wrong, right = str(rule.get("wrong") or "").strip(), str(rule.get("right") or "").strip()
            if wrong and right and wrong != right:
                out.append((wrong, right, [str(c) for c in rule.get("context") or []]))
    # Longest first so '摩斯馆的' style overlaps and 'bg t' beat shorter entries.
    return sorted(out, key=lambda r: -len(r[0]))


def apply_glossary(text: str, course: str, knowledge: Knowledge) -> tuple[str, list[dict]]:
    data = knowledge.glossary(course)
    window = int(data.get("window") or 20)
    replaced: Counter = Counter()
    for wrong, right, context in rules(data):
        source = text

        def sub(m, source=source, context=context, wrong=wrong, right=right):
            if context:
                around = source[max(0, m.start() - window) : m.end() + window]
                if not any(c in around for c in context):
                    return m.group(0)
            replaced[(wrong, right)] += 1
            return right

        text = _pattern(wrong).sub(sub, text)
    return text, [{"from": w, "to": r, "count": c} for (w, r), c in replaced.most_common()]


def reverse_terms(query: str, course: str, knowledge: Knowledge) -> list[str]:
    """ASR spellings whose correction appears in the query, so searching 'C_π' also finds raw '西派'."""
    if not course:
        return []
    found = []
    for wrong, right, _ in rules(knowledge.glossary(course)):
        if right and right.lower() in query.lower():
            found.append(re.sub(re.escape(right), wrong, query, flags=re.I))
    return list(dict.fromkeys(found))
