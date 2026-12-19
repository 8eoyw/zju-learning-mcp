"""Line-by-line comparison of a student's written solution against hidden checkpoints.

The output names which checkpoint a line hits and whether its value is right, and which checkpoints are
missing — never the expected value or formula.
"""

import re
from fractions import Fraction

from .knowledge import normalize

PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "μ": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
UNITS = {"f": "F", "ω": "Ω", "ohm": "Ω", "Ω": "Ω", "s": "S", "hz": "Hz", "rad/s": "rad/s", "a": "A", "v": "V"}
NUM = re.compile(
    r"(?P<num>(?<![\w.])\d+(?:\.\d+)?(?:\s*/\s*\(?\s*\d+(?:\.\d+)?)?)"
    r"(?:\s*(?:[×x*·]\s*10\s*\^?\s*\(?(?P<exp>[-−]?\d+)\)?|[eE](?P<e>[-−]?\d+)))?"
    r"\s*(?P<unit>(?:[pnuμµmkKMG])?(?:rad/s|Hz|ohm|Ω|F|S|A|V)(?![A-Za-z]))?"
)
LATEX_CLEAN = (
    (r"\\times", "×"), (r"\\cdot", "·"), (r"\\Omega", "Ω"), (r"\\mu", "μ"), (r"\\rm", ""), (r"\\mathrm", ""),
    (r"\\text", ""), (r"\\approx", "≈"), (r"\\pi", "π"), (r"\\left", ""), (r"\\right", ""), (r"\\,", ""),
    (r"\\;", ""), (r"\\ ", ""),
)


def clean_math(text: str) -> str:
    out = str(text)
    for src, dst in LATEX_CLEAN:
        out = out.replace(src.replace("\\\\", "\\"), dst)
    out = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"(\1)/(\2)", out)
    return out.replace("{", "").replace("}", "").replace("$", "").replace("−", "-")


def parse_quantities(text: str) -> list[dict]:
    """Numbers with optional power of ten and SI unit: '111.5 pF', '1/26 S', '10.94×10^6 rad/s'."""
    found = []
    for m in NUM.finditer(clean_math(text)):
        raw = m.group("num").replace(" ", "").replace("(", "")
        try:
            value = float(Fraction(raw)) if "/" in raw else float(raw)
        except (ValueError, ZeroDivisionError):
            continue
        exp = m.group("exp") or m.group("e")
        if exp:
            value *= 10 ** int(exp.replace("−", "-"))
        unit = m.group("unit") or ""
        dim = ""
        if unit:
            for suffix in ("rad/s", "Hz", "ohm", "Ω", "F", "S", "A", "V"):
                if unit.endswith(suffix):
                    prefix = unit[: -len(suffix)]
                    value *= PREFIX.get(prefix, 1.0)
                    dim = UNITS.get(suffix.lower(), suffix)
                    break
            if "/" in raw and dim == "Ω":  # '1/26 Ω' means 1/(26 Ω) = siemens
                value, dim = value / PREFIX.get(unit[:-1], 1.0) / PREFIX.get(unit[:-1], 1.0), "S"
        found.append({"value": value, "dim": dim, "mantissa": float(Fraction(raw)) if "/" in raw else float(raw)})
    return found


def _close(a: float, b: float, tol: float) -> bool:
    if b == 0:
        return abs(a) < 1e-12
    return abs(a - b) <= tol * abs(b)


def value_matches(q: dict, expected: list[dict], tol: float) -> bool:
    for e in expected:
        if q["dim"] and e["dim"] and q["dim"] != e["dim"]:
            continue
        if q["dim"]:
            if _close(q["value"], e["value"], tol):
                return True
        elif _close(q["value"], e["value"], tol) or _close(q["value"], e["mantissa"], tol):
            return True
    return False


def prepare_checkpoints(raw: list[dict]) -> list[dict]:
    out = []
    for i, cp in enumerate(raw or [], 1):
        if not isinstance(cp, dict):
            continue
        expected = [q for v in cp.get("values") or [] for q in parse_quantities(str(v))[-1:]]
        aliases = [normalize(clean_math(a)) for a in cp.get("aliases") or []]
        aliases = [a for a in aliases if a]
        if not expected and not aliases:
            continue
        out.append(
            {
                "id": str(cp.get("id") or f"cp{i}"),
                "name": str(cp.get("name") or (cp.get("aliases") or [f"第 {i} 個檢查點"])[0]),
                "step": cp.get("step"),
                "method": str(cp.get("method") or ""),
                "aliases": aliases,
                "expected": expected,
                "tol": float(cp.get("tol") or 0.03),
            }
        )
    return out


def auto_checkpoints(solution: str) -> list[dict]:
    """Derive checkpoints from '$LHS = ... = value$' lines of a hidden solution."""
    raw, seen = [], set()
    for seg in re.findall(r"\$\$?(.+?)\$\$?", solution, re.S):
        text = clean_math(seg)
        if "=" not in text:
            continue
        lhs = text.split("=", 1)[0]
        rhs = text.rsplit("=", 1)[1]
        qs = parse_quantities(rhs)
        key = normalize(lhs)
        if not qs or not key or len(key) > 14 or key in seen:
            continue
        seen.add(key)
        name = re.sub(r"\s+", "", lhs)[:20]
        raw.append({"id": f"auto{len(raw) + 1}", "name": name, "aliases": [lhs], "values": [rhs.strip()[-40:]]})
    return prepare_checkpoints(raw)


def _split_lines(text: str) -> list[str]:
    parts = re.split(r"[\n；;]+", str(text))
    return [p.strip() for p in parts if p.strip()]


def _alias_hit(lhs: str, checkpoints: list[dict]):
    best, best_len = None, 0
    for cp in checkpoints:
        for alias in cp["aliases"]:
            if lhs == alias:
                return cp
            if len(alias) >= 2 and alias in lhs and len(alias) > best_len:
                best, best_len = cp, len(alias)
    return best


def grade(student_text: str, checkpoints: list[dict]) -> dict:
    lines = _split_lines(student_text)
    status = {cp["id"]: "missing" for cp in checkpoints}
    rank = {"missing": 0, "symbolic": 1, "wrong": 2, "correct": 3}
    report = []
    for n, line in enumerate(lines, 1):
        text = clean_math(line)
        parts = re.split(r"[=≈]", text, maxsplit=1)
        lhs = normalize(parts[0]) if len(parts) == 2 else ""
        rhs = parts[1] if len(parts) == 2 else text
        qs = parse_quantities(rhs)
        cp = _alias_hit(lhs, checkpoints) if lhs else None
        if cp is None and len(parts) == 1:
            cp = _alias_hit(normalize(text), checkpoints) if not qs else None
        verdict = "unmatched"
        if cp is not None:
            if not qs:
                verdict = "symbolic"
            elif any(value_matches(q, cp["expected"], cp["tol"]) for q in qs[-1:]) or any(
                value_matches(q, cp["expected"], cp["tol"]) for q in qs
            ):
                verdict = "correct"
            else:
                verdict = "wrong"
        elif qs:
            hits = [c for c in checkpoints if value_matches(qs[-1], c["expected"], c["tol"])]
            if len(hits) == 1:
                cp, verdict = hits[0], "correct"
        entry = {"line": n, "text": line[:200], "verdict": verdict}
        if cp is not None:
            entry["checkpoint"] = cp["name"]
            if cp["step"]:
                entry["step"] = cp["step"]
            if rank[verdict] > rank[status[cp["id"]]] or (status[cp["id"]] == "wrong" and verdict == "correct"):
                status[cp["id"]] = verdict
        report.append(entry)
    summary = [
        {"checkpoint": cp["name"], "step": cp["step"], "method": cp["method"], "status": status[cp["id"]]}
        for cp in checkpoints
    ]
    missing = [s["checkpoint"] for s in summary if s["status"] == "missing"]
    wrong = [s["checkpoint"] for s in summary if s["status"] == "wrong"]
    no_number = [s["checkpoint"] for s in summary if s["status"] == "symbolic"]
    return {
        "lines": report,
        "checkpoints": summary,
        "missing": missing,
        "wrong": wrong,
        "without_number": no_number,
        "missing_methods": sorted({s["method"] for s in summary if s["status"] == "missing" and s["method"]}),
        "passed": bool(checkpoints) and all(s["status"] == "correct" for s in summary),
    }
