"""Hand-maintained knowledge files: prerequisites, problem method tags, search synonyms, transcript glossaries.

Packaged defaults live in zju_mcp/knowledge/. Files with the same name under <data_dir>/knowledge/
are merged on top, so a deployment can extend chapters, courses or banks without editing the package.
"""

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import yaml

PACKAGED = Path(__file__).with_name("knowledge")
CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
CJK_RUN = re.compile(f"[{CJK}]+")
ASCII_WORD = re.compile(r"[a-z0-9]+(?:[_'][a-z0-9]+)*")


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


def normalize(text: str) -> str:
    """Lowercase, NFKC, drop spaces/LaTeX noise so 'C_{\\pi}^{\\prime}' and 'Cπ'' compare equal."""
    text = unicodedata.normalize("NFKC", str(text)).lower()
    for src, dst in (
        ("\\prime", "'"), ("′", "'"), ("’", "'"), ("‘", "'"), ("\\pi", "π"), ("\\mu", "μ"),
        ("\\omega", "ω"), ("\\beta", "β"), ("\\left", ""), ("\\right", ""), ("\\rm", ""), ("\\mathrm", ""),
        ("pi", "π"), ("mu", "μ"), ("omega", "ω"), ("beta", "β"),
    ):
        text = text.replace(src, dst)
    return re.sub(r"[\s\\{}_^$*~`]", "", text)


def tokens(text: str) -> set[str]:
    """CJK bigrams (single char for 1-char runs) plus ASCII words, for fuzzy overlap."""
    text = unicodedata.normalize("NFKC", str(text)).lower()
    out = set()
    for run in CJK_RUN.findall(text):
        out.update([run] if len(run) == 1 else (run[i : i + 2] for i in range(len(run) - 1)))
    out.update(w for w in ASCII_WORD.findall(text) if len(w) >= 2)
    return out


class Knowledge:
    def __init__(self, data_dir: Path | None = None, packaged: Path = PACKAGED):
        self.packaged = Path(packaged)
        self.overlay = Path(data_dir) / "knowledge" if data_dir else None

    def load(self, name: str) -> dict:
        data = _read(self.packaged / name)
        if self.overlay and (self.overlay / name).is_file():
            data = _merge(data, _read(self.overlay / name))
        return data

    # ---------- synonyms ----------
    def synonym_groups(self) -> list[list[str]]:
        groups = self.load("synonyms.yaml").get("groups") or []
        return [[str(x) for x in g if str(x).strip()] for g in groups if isinstance(g, list)]

    def expand(self, query: str) -> list[list[str]]:
        """Return concepts: each concept is a list of equivalent phrasings found for one part of the query.

        The first concept is always the full query (with synonym substitutions), so a page matching the
        whole phrase in any spelling ranks first; scoring counts each concept once.
        """
        q = " ".join(query.split())
        lowered = q.lower()
        variants = [q]
        for group in self.synonym_groups():
            for term in sorted(group, key=len, reverse=True):
                pos = lowered.find(term.lower())
                if pos < 0:
                    continue
                found = q[pos : pos + len(term)]
                for other in group:
                    for v in list(variants):
                        cand = re.sub(re.escape(found), other, v, flags=re.I)
                        if cand not in variants:
                            variants.append(cand)
                break
        return [variants[:24]]

    # ---------- problems ----------
    def banks(self) -> dict:
        banks = self.load("problem_methods.yaml").get("banks") or {}
        return {k: v for k, v in banks.items() if isinstance(v, dict)}

    def find_problem(self, problem_id: str, source: str = "", course: str = ""):
        pid = str(problem_id).strip().upper()
        hits = []
        for key, bank in self.banks().items():
            problems = {str(k).upper(): v for k, v in (bank.get("problems") or {}).items()}
            if pid in problems:
                hits.append((key, bank, problems[pid] or {}))
        if len(hits) > 1:
            narrowed = [h for h in hits if (source and h[1].get("source") == source) or (course and h[1].get("course") == course)]
            hits = narrowed or hits
        return hits[0] if hits else (None, None, {})

    # ---------- prerequisites ----------
    def prerequisite_nodes(self, course: str = "") -> dict[str, dict]:
        """Flatten nodes to {'<course>/<chapter>.<id>': node} with resolved requires."""
        courses = self.load("prerequisites.yaml").get("courses") or {}
        nodes = {}
        for cname, chapters in courses.items():
            if course and course not in str(cname) and str(cname) not in course:
                continue
            for chapter, body in (chapters or {}).items():
                for nid, node in ((body or {}).get("nodes") or {}).items():
                    key = f"{cname}/{chapter}.{nid}"
                    requires = []
                    for req in node.get("requires") or []:
                        req = str(req)
                        requires.append(f"{cname}/{req}" if "." in req else f"{cname}/{chapter}.{req}")
                    nodes[key] = {
                        "id": key,
                        "course": cname,
                        "chapter": chapter,
                        "chapter_title": (body or {}).get("title", ""),
                        "name": node.get("name") or nid,
                        "aliases": [str(a) for a in node.get("aliases") or []],
                        "requires": requires,
                        "methods": [str(m) for m in node.get("methods") or []],
                        "short_id": nid,
                    }
        return nodes

    def match_node(self, topic: str, course: str = ""):
        nodes = self.prerequisite_nodes(course)
        want = normalize(topic)
        if not want:
            return None
        best, best_score = None, 0
        for key, node in nodes.items():
            names = [node["short_id"], node["name"], *node["aliases"], *node["methods"]]
            for name in names:
                n = normalize(name)
                if not n:
                    continue
                score = 3 if n == want else 2 if (len(n) >= 2 and n in want) or (len(want) >= 2 and want in n) else 0
                if score > best_score or (score == best_score and score and len(n) > len(normalize(best[1]))):
                    best, best_score = (key, name), score
        return nodes[best[0]] if best else None

    # ---------- glossary ----------
    def glossary(self, course: str) -> dict:
        folder = self.packaged / "glossary"
        candidates = [folder / f"{course}.yaml"]
        if self.overlay:
            candidates.append(self.overlay / "glossary" / f"{course}.yaml")
        data: dict = {}
        for path in candidates:
            if path.is_file():
                data = _merge(data, _read(path))
        return data


@lru_cache(maxsize=4)
def default_knowledge(data_dir: str | None = None) -> Knowledge:
    return Knowledge(Path(data_dir) if data_dir else None)
