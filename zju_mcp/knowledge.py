"""Hand-maintained YAML: search synonyms, course aliases and per-course transcript glossaries.

Packaged defaults live in zju_mcp/knowledge/. Files with the same name in <ZJU_DATA_DIR>/ (or the older
<ZJU_DATA_DIR>/knowledge/) are merged on top. Files are re-read on every call, so edits take effect on the
next request without a restart.
"""

import re
import unicodedata
from pathlib import Path

import yaml

PACKAGED = Path(__file__).with_name("knowledge")
CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
CJK_RUN = re.compile(f"[{CJK}]+")


def _merge(base, extra):
    if isinstance(base, dict) and isinstance(extra, dict):
        out = dict(base)
        for key, value in extra.items():
            out[key] = _merge(base.get(key), value) if key in base else value
        return out
    if isinstance(base, list) and isinstance(extra, list):
        return base + [x for x in extra if x not in base]
    return extra


def _read(path: Path):
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def word_pattern(term: str):
    """Case-insensitive pattern; ASCII terms must stand alone ('CE' does not match inside 'impedance')."""
    escaped = re.escape(term)
    if term.isascii():
        return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.I)
    return re.compile(escaped, re.I)


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text))


class Knowledge:
    def __init__(self, data_dir: Path | None = None, packaged: Path = PACKAGED):
        self.packaged = Path(packaged)
        self.overlays = [Path(data_dir), Path(data_dir) / "knowledge"] if data_dir else []

    def _paths(self, name: str):
        return [self.packaged / name, *(folder / name for folder in self.overlays)]

    def load(self, name: str) -> dict:
        data: dict = {}
        for path in self._paths(name):
            if path.is_file():
                data = _merge(data, _read(path))
        return data

    # ---------- synonyms ----------
    def synonym_groups(self) -> list[list[str]]:
        groups = self.load("synonyms.yaml").get("groups") or []
        return [[str(x) for x in g if str(x).strip()] for g in groups if isinstance(g, list)]

    def expand(self, query: str) -> tuple[list[str], list[list[str]]]:
        """(variants, concepts).

        variants: the whole query plus every spelling obtained by swapping in synonym-table words.
        concepts: one list of equivalent words per synonym-table word (or space-separated word) found in the
        query. Only whole words are produced, never character slices, so '米勒电容' yields [米勒, 密勒, …] and
        [电容, 電容, …] but not '勒电'.
        """
        q = " ".join(query.split())
        lowered = q.lower()
        variants = [q]
        concepts: list[list[str]] = []
        covered: list[tuple[int, int]] = []
        for group in self.synonym_groups():
            for term in sorted(group, key=len, reverse=True):
                m = word_pattern(term).search(q)
                pos = m.start() if m else -1
                if pos < 0 or any(a < pos + len(term) and pos < b for a, b in covered):
                    continue
                covered.append((pos, pos + len(term)))
                found = q[pos : pos + len(term)]
                concepts.append(list(dict.fromkeys([found, *group])))
                for other in group:
                    for v in list(variants):
                        cand = re.sub(re.escape(found), other, v, flags=re.I)
                        if cand not in variants:
                            variants.append(cand)
                break
        words = q.split()
        if len(words) > 1:
            known = {w.lower() for c in concepts for w in c}
            concepts += [[w] for w in words if w.lower() not in known]
        if len(concepts) == 1 and concepts[0][0].lower() == lowered:
            concepts = []  # the query is a single synonym word: variants already cover it
        return variants[:24], concepts

    # ---------- course aliases ----------
    def course_aliases(self) -> dict[str, list[str]]:
        data = self.load("course_aliases.yaml")
        raw = data.get("courses", data)
        out: dict[str, list[str]] = {}
        if isinstance(raw, dict):
            for name, aliases in raw.items():
                if isinstance(aliases, (list, tuple)):
                    out[str(name)] = [str(a) for a in aliases if str(a).strip()]
        return out

    # ---------- glossary ----------
    def glossary(self, course: str) -> dict:
        data: dict = {}
        for folder in [self.packaged / "glossary", *(o / "glossary" for o in self.overlays)]:
            path = folder / f"{course}.yaml"
            if path.is_file():
                data = _merge(data, _read(path))
        return data
