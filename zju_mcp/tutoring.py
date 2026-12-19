"""Learner profile, problem sessions (guided -> cold rewrite -> transfer), method mastery and prerequisites."""

import json
import re
import time

from .config import bounded, checked
from .db import Database
from .grading import auto_checkpoints, grade, prepare_checkpoints
from .knowledge import Knowledge, normalize

PHASES = ("guided", "cold_rewrite", "transfer")
PROFILE_DEFAULTS = {
    "tutoring_style": "socratic",
    "diagram_format": "svg",
    "banned_emoji": ["👉"],
    "language": "zh-TW",
    "notes": "",
}
PROFILE_CHOICES = {"tutoring_style": ("socratic", "complete"), "diagram_format": ("svg",)}
SESSION_STATUSES = ("guided_done", "cold_rewrite_pass", "transfer_pass")
MAX_GRADES_PER_PHASE = 6
MIN_MASTERY_CHECKPOINTS = 3
PHASE_RULES = {
    "guided": (
        "帶著走：每一步先問學生「下一步要求什麼？為什麼？」，說對才往下算；說錯就指回 method_steps，不直接給答案。"
        "每個概念講完都問「這一步在作業上寫成哪一行算式？」，由學生寫出那一行，用 record_step 存進 answer_sheet。"
        "圖畫在這一題自己的電路上（SVG），只用 givens 的數值，一輪只問一個問題，一個概念只用一個名稱。"
    ),
    "cold_rewrite": (
        "白紙重寫：請學生不看對話，從頭把整題寫出來（手寫照片請先讀成文字）。拿到後呼叫 grade_written_solution，"
        "只能逐行指出哪一行錯或漏了哪一步，不能給下一行、不能給正確數值，也不要把 answer_sheet 拿給學生看。"
    ),
    "transfer": (
        "換題：學生獨立解這一題。卡住時依提示階梯一次升一級：L1 只說目前在套路第幾步 → L2 指出要看圖上哪個部分 → "
        "L3 給公式 → L4 示範這一步；每次提示都用 record_step 的 hint_level 記下。寫完用 grade_written_solution 批改，"
        "再 finish_session。"
    ),
}


def _loads(text, default):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _text(value, size, optional=True):
    """Like config.checked but keeps line breaks (written solutions span lines)."""
    if not isinstance(value, str) or len(value) > size:
        raise ValueError("Invalid text")
    if not all(ch.isprintable() or ch in "\n\r\t" for ch in value):
        raise ValueError("Invalid text")
    value = value.strip()
    if not value and not optional:
        raise ValueError("Empty text")
    return value


def _str_map(value, name, limit=40):
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > limit:
        raise ValueError(f"{name} must be an object with at most {limit} entries")
    return {checked(str(k), 60): checked(str(v), 200) for k, v in value.items()}


def _str_list(value, name, limit=20, size=300):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"{name} must be a list with at most {limit} items")
    return [checked(str(x), size) for x in value if str(x).strip()]


class Tutor:
    def __init__(self, db: Database, knowledge: Knowledge):
        self.db = db
        self.knowledge = knowledge

    # ---------------- profile ----------------
    def get_profile(self) -> dict:
        profile = {k: (list(v) if isinstance(v, list) else v) for k, v in PROFILE_DEFAULTS.items()}
        with self.db.connect() as con:
            for row in con.execute("SELECT key, value_json FROM learner_profile"):
                try:
                    profile[row["key"]] = json.loads(row["value_json"])
                except ValueError:
                    continue
        return profile

    def set_preference(self, key: str, value: str) -> dict:
        key = checked(key, 40)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key):
            raise ValueError("Preference keys use lowercase letters, digits and underscores")
        value = _text(value, 2000)
        if key in PROFILE_CHOICES and value not in PROFILE_CHOICES[key]:
            raise ValueError(f"{key} must be one of: {', '.join(PROFILE_CHOICES[key])}")
        stored = [x.strip() for x in re.split(r"[,，\s]+", value) if x.strip()] if key == "banned_emoji" else value
        with self.db.connect(write=True) as con:
            con.execute(
                "INSERT OR REPLACE INTO learner_profile VALUES(?,?,?)",
                (key, json.dumps(stored, ensure_ascii=False), time.time()),
            )
        return self.get_profile()

    def tutoring_style(self) -> str:
        return str(self.get_profile().get("tutoring_style") or "socratic")

    # ---------------- hidden solutions ----------------
    def store_solutions(self, source: str, sections: list[dict]):
        now = time.time()
        with self.db.connect(write=True) as con:
            for s in sections:
                con.execute(
                    "INSERT OR REPLACE INTO problem_solutions VALUES(?,?,?,?,?,?)",
                    (source, s["problem_id"], s["statement"], s["solution"], json.dumps(s["solution_images"]), now),
                )

    def _solution(self, con, source: str, problem_id: str):
        row = con.execute(
            "SELECT * FROM problem_solutions WHERE source=? AND upper(problem_id)=upper(?)", (source, problem_id)
        ).fetchone()
        if row is None:
            row = con.execute(
                "SELECT * FROM problem_solutions WHERE upper(problem_id)=upper(?) ORDER BY fetched_at DESC",
                (problem_id,),
            ).fetchone()
        return row

    # ---------------- sessions ----------------
    def _row(self, con, session_id):
        bounded(session_id, 1, 10**12)
        row = con.execute("SELECT * FROM problem_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown session_id")
        return row

    def _view(self, con, row, compact=False) -> dict:
        steps = _loads(row["method_steps_json"], [])
        current = row["current_step"]
        phase = row["phase"]
        total = len(steps)
        label = steps[current - 1] if 1 <= current <= total else ("全部步驟完成" if total else "")
        progress = f"{row['problem_id']}｜第 {min(current, total)}/{total} 步：{label}" if total else row["problem_id"]
        sheet = _loads(row["answer_sheet_json"], [])
        view = {
            "session_id": row["id"],
            "course": row["course"],
            "problem_id": row["problem_id"],
            "phase": phase,
            "phase_rules": PHASE_RULES[phase],
            "progress": progress,
            "current_step": current,
            "method_steps": [{"step": i, "text": t, "done": i < current} for i, t in enumerate(steps, 1)],
            "givens": _loads(row["givens_json"], {}),
            "methods": _loads(row["methods_json"], []),
            "answer_sheet": [x for x in sheet if x.get("phase") == phase],
            "status": row["status"],
        }
        if compact:
            return view
        hints = [
            {k: h[k] for k in ("step", "level") if k in h}
            for h in _loads(row["hint_log_json"], [])
            if h.get("phase") == phase
        ]
        view.update(
            {
                "source": row["source"],
                "student_plans": [p for p in _loads(row["plans_json"], []) if p.get("phase") == phase],
                "hint_log": hints,
                "max_hint_level": max((h["level"] for h in hints), default=0),
                "grades": [
                    {k: g[k] for k in ("phase", "passed", "missing", "wrong") if k in g}
                    for g in _loads(row["grades_json"], [])
                ][-3:],
                "parent_session_id": row["parent_session_id"],
            }
        )
        sol = self._solution(con, row["source"], row["problem_id"])
        view["statement"] = sol["statement"] if sol else ""
        view["has_hidden_solution"] = bool(sol and sol["solution"].strip())
        return view

    def start_session(
        self,
        course,
        problem_id,
        source="",
        givens=None,
        method_steps=None,
        phase="guided",
        parent_session_id=0,
        methods=None,
    ) -> dict:
        course, problem_id = checked(course, 200), checked(problem_id, 80).upper()
        source = checked(source, 2000, True)
        if phase not in PHASES:
            raise ValueError("phase must be guided, cold_rewrite or transfer")
        bounded(parent_session_id, 0, 10**12)
        bank_key, bank, problem = self.knowledge.find_problem(problem_id, source, course)
        givens = _str_map(givens, "givens") or {str(k): str(v) for k, v in (problem.get("givens") or {}).items()}
        steps = _str_list(method_steps, "method_steps") or [str(x) for x in problem.get("method_steps") or []]
        tags = _str_list(methods, "methods", size=60) or [str(x) for x in problem.get("methods") or []]
        source = source or (bank or {}).get("source", "")
        now = time.time()
        with self.db.connect(write=True) as con:
            if phase == "transfer":
                if not parent_session_id:
                    raise ValueError("A transfer session needs parent_session_id (the guided session it follows)")
                parent = self._row(con, parent_session_id)
                if parent["problem_id"].upper() == problem_id:
                    raise ValueError("Transfer must use a different problem than the parent session")
            existing = con.execute(
                """SELECT * FROM problem_sessions WHERE status='active' AND course=? AND problem_id=? AND phase=?
                ORDER BY id DESC""",
                (course, problem_id, phase),
            ).fetchone()
            if existing:
                return dict(self._view(con, existing), resumed=True)
            cur = con.execute(
                """INSERT INTO problem_sessions(course,problem_id,source,bank,givens_json,method_steps_json,methods_json,
                phase,parent_session_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    course,
                    problem_id,
                    source,
                    bank_key or "",
                    json.dumps(givens, ensure_ascii=False),
                    json.dumps(steps, ensure_ascii=False),
                    json.dumps(tags, ensure_ascii=False),
                    phase,
                    parent_session_id or None,
                    now,
                    now,
                ),
            )
            view = self._view(con, self._row(con, cur.lastrowid))
        if not view["has_hidden_solution"]:
            view["note"] = "No hidden solution stored yet: call fetch_assignment_link(url, problem_ids, hide_solutions=true)."
        return dict(view, resumed=False)

    def active_session(self, course="") -> dict:
        course = checked(course, 200, True)
        with self.db.connect() as con:
            rows = con.execute(
                """SELECT * FROM problem_sessions WHERE status='active' AND (?='' OR course=?)
                ORDER BY updated_at DESC, id DESC""",
                (course, course),
            ).fetchall()
            if not rows:
                return {"active": None, "others": []}
            return {
                "active": self._view(con, rows[0]),
                "others": [
                    {"session_id": r["id"], "course": r["course"], "problem_id": r["problem_id"], "phase": r["phase"]}
                    for r in rows[1:10]
                ],
            }

    def _update(self, con, row, **fields):
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields) + ",revision=revision+1"
        cur = con.execute(
            f"UPDATE problem_sessions SET {sets} WHERE id=? AND revision=?",
            (*fields.values(), row["id"], row["revision"]),
        )
        if not cur.rowcount:
            raise ValueError("Session changed concurrently; call get_active_session and retry")

    def _event(self, con, row, status, topic, evidence="", weakness="", method="", hint_level=None):
        recent = con.execute(
            """SELECT id FROM learning_events WHERE session_id=? AND status=? AND topic=? AND method=? AND
            evidence=?""",
            (row["id"], status, topic[:300], method, evidence[:1000]),
        ).fetchone()
        if recent:
            return recent["id"]
        cur = con.execute(
            """INSERT INTO learning_events
            (ts,course,topic,status,evidence,weakness,material_ids_json,weakness_cause,method,hint_level,session_id)
            VALUES(?,?,?,?,?,?,'[]','',?,?,?)""",
            (time.time(), row["course"], topic[:300], status, evidence[:1000], weakness[:1000], method, hint_level, row["id"]),
        )
        return cur.lastrowid

    def record_step(self, session_id, step, student_plan="", student_line="", correct=False, hint_level=0) -> dict:
        bounded(step, 1, 100)
        bounded(hint_level, 0, 4)
        student_plan, student_line = _text(student_plan, 1000), _text(student_line, 1000)
        if type(correct) is not bool:
            raise ValueError("correct must be boolean")
        if not (student_plan or student_line):
            raise ValueError("Record the student's own plan or written line")
        with self.db.connect(write=True) as con:
            row = self._row(con, session_id)
            if row["status"] != "active":
                raise ValueError("Session already finished")
            if row["phase"] == "cold_rewrite":
                raise ValueError("Cold rewrite is graded with grade_written_solution, not step by step")
            steps = _loads(row["method_steps_json"], [])
            if steps and step > len(steps):
                raise ValueError(f"step must be 1..{len(steps)}")
            phase, now = row["phase"], time.time()
            plans = _loads(row["plans_json"], [])
            sheet = _loads(row["answer_sheet_json"], [])
            hints = _loads(row["hint_log_json"], [])
            entry = {"phase": phase, "step": step, "correct": correct}
            last = hints[-1] if hints else {}
            duplicate = (
                last.get("phase") == phase
                and last.get("step") == step
                and last.get("plan") == student_plan
                and last.get("line") == student_line
                and now - last.get("ts", 0) < 60
            )
            if not duplicate:
                if student_plan:
                    plans.append(dict(entry, text=student_plan, ts=now))
                if student_line:
                    sheet.append(dict(entry, line=student_line, ts=now))
                hints.append(
                    {"phase": phase, "step": step, "level": hint_level, "plan": student_plan, "line": student_line, "ts": now}
                )
            current = row["current_step"]
            if correct:
                current = max(current, step + 1)
                if steps:
                    current = min(current, len(steps) + 1)
            self._update(
                con,
                row,
                plans_json=json.dumps(plans, ensure_ascii=False),
                answer_sheet_json=json.dumps(sheet, ensure_ascii=False),
                hint_log_json=json.dumps(hints),
                current_step=current,
            )
            if not correct and not duplicate:
                label = steps[step - 1] if steps and step <= len(steps) else f"第 {step} 步"
                self._event(
                    con,
                    row,
                    "weakness",
                    f"{row['problem_id']} 第{step}步：{label}",
                    evidence=f"學生原話：{student_plan or student_line}",
                    weakness=label,
                    hint_level=hint_level or None,
                )
            return dict(self._view(con, self._row(con, session_id), compact=True), deduplicated=duplicate)

    def set_phase(self, session_id, phase) -> dict:
        if phase not in PHASES:
            raise ValueError("phase must be guided, cold_rewrite or transfer")
        with self.db.connect(write=True) as con:
            row = self._row(con, session_id)
            if row["status"] != "active":
                raise ValueError("Session already finished")
            if phase == "transfer" and not row["parent_session_id"]:
                raise ValueError(
                    "Transfer needs a different problem: call suggest_transfer_problem, then "
                    "start_problem_session(..., phase='transfer', parent_session_id=this id)"
                )
            logged = []
            if row["phase"] == "guided" and phase == "cold_rewrite":
                logged = self._guided_done(con, row)
            self._update(con, row, phase=phase, current_step=1 if phase != row["phase"] else row["current_step"])
            return dict(self._view(con, self._row(con, session_id)), logged=logged)

    def _guided_done(self, con, row):
        plans = [p for p in _loads(row["plans_json"], []) if p.get("phase") == "guided"]
        if not plans:
            raise ValueError("Guided phase has no recorded steps yet (record_step with student_plan)")
        ids = []
        for method in _loads(row["methods_json"], []) or [""]:
            ids.append(
                self._event(con, row, "guided_done", f"{row['problem_id']}（帶著走完成）", f"{len(plans)} 個步驟由學生說出計畫", method=method)
            )
        return ids

    def _checkpoints(self, con, row):
        _, _, problem = self.knowledge.find_problem(row["problem_id"], row["source"], row["course"])
        curated = prepare_checkpoints(problem.get("checkpoints") or [])
        if curated:
            return curated, "curated"
        sol = self._solution(con, row["source"], row["problem_id"])
        return (auto_checkpoints(sol["solution"]) if sol else []), "auto"

    def grade_written(self, session_id, student_text) -> dict:
        student_text = _text(student_text, 12000, optional=False)
        with self.db.connect(write=True) as con:
            row = self._row(con, session_id)
            if row["status"] != "active":
                raise ValueError("Session already finished")
            checkpoints, source = self._checkpoints(con, row)
            grades = _loads(row["grades_json"], [])
            attempts = sum(1 for g in grades if g.get("phase") == row["phase"]) + 1
            if attempts > MAX_GRADES_PER_PHASE:
                raise ValueError("Too many grading attempts in this phase; review with the student first")
            if len(checkpoints) < 2:
                return {
                    "session_id": row["id"],
                    "gradable": False,
                    "reason": "No hidden solution or checkpoints for this problem; compare by reading the student's work.",
                }
            result = grade(student_text, checkpoints)
            result.update(
                {
                    "session_id": row["id"],
                    "phase": row["phase"],
                    "gradable": True,
                    "attempt": attempts,
                    "checkpoint_source": source,
                    "note": "Point at the wrong or missing line only. Do not give the next line or the expected value.",
                }
            )
            grades.append(
                {
                    "phase": row["phase"],
                    "passed": result["passed"],
                    "missing": result["missing"],
                    "wrong": result["wrong"],
                    "checkpoints": len(checkpoints),
                    "ts": time.time(),
                }
            )
            self._update(con, row, grades_json=json.dumps(grades, ensure_ascii=False))
            logged = []
            if row["phase"] == "cold_rewrite":
                if result["passed"] and len(checkpoints) >= MIN_MASTERY_CHECKPOINTS:
                    for method in _loads(row["methods_json"], []) or [""]:
                        logged.append(self._event(con, row, "cold_rewrite_pass", f"{row['problem_id']}（白紙重寫）",
                                                  f"第 {attempts} 次白紙重寫全部檢查點正確", method=method))
                elif not result["passed"]:
                    gaps = "、".join(result["missing"] + result["wrong"])
                    logged.append(self._event(con, row, "weakness", f"{row['problem_id']} 白紙重寫：{gaps}"[:300],
                                              f"學生原文節錄：{student_text[:300]}", weakness=gaps))
            result["logged"] = logged
            return result

    def finish_session(self, session_id, solved) -> dict:
        if type(solved) is not bool:
            raise ValueError("solved must be boolean")
        with self.db.connect(write=True) as con:
            row = self._row(con, session_id)
            if row["status"] != "active":
                raise ValueError("Session already finished")
            phase, methods, logged = row["phase"], _loads(row["methods_json"], []) or [""], []
            grades = [g for g in _loads(row["grades_json"], []) if g.get("phase") == phase]
            hints = [h["level"] for h in _loads(row["hint_log_json"], []) if h.get("phase") == phase]
            max_hint = max(hints, default=0)
            if phase == "guided":
                logged = self._guided_done(con, row)
            elif phase == "transfer" and solved:
                parent = self._row(con, row["parent_session_id"]) if row["parent_session_id"] else None
                if parent is None or parent["problem_id"] == row["problem_id"]:
                    raise ValueError("Transfer session must follow a different parent problem")
                last = grades[-1] if grades else None
                if not last or not last.get("passed") or last.get("checkpoints", 0) < MIN_MASTERY_CHECKPOINTS:
                    raise ValueError(
                        "solved=true needs a passing grade_written_solution in this transfer session "
                        f"(at least {MIN_MASTERY_CHECKPOINTS} checkpoints)"
                    )
                parent_methods = set(_loads(parent["methods_json"], []))
                for method in methods:
                    topic = f"{row['problem_id']}（換題，接續 {parent['problem_id']}）"
                    logged.append(self._event(con, row, "transfer_pass", topic, f"獨立完成，最高提示 L{max_hint}",
                                              method=method, hint_level=max_hint))
                    if max_hint <= 1 and (not parent_methods or method in parent_methods or not method):
                        logged.append(self._event(con, row, "verified", f"{method or row['problem_id']}（方法精熟）",
                                                  f"換題 {row['problem_id']} 獨立完成，最高提示 L{max_hint}",
                                                  method=method, hint_level=max_hint))
            elif not solved:
                logged.append(self._event(con, row, "weakness", f"{row['problem_id']}（{phase} 未完成）",
                                          f"最高提示 L{max_hint}", hint_level=max_hint or None))
            self._update(con, row, status="done", solved=int(solved))
            return {"session_id": row["id"], "phase": phase, "solved": solved, "max_hint_level": max_hint, "logged": logged}

    def suggest_transfer(self, session_id, limit=3) -> dict:
        bounded(limit, 1, 10)
        with self.db.connect() as con:
            row = self._row(con, session_id)
            bank = self.knowledge.banks().get(row["bank"]) if row["bank"] else None
            if bank is None:
                key, bank, _ = self.knowledge.find_problem(row["problem_id"], row["source"], row["course"])
            if not bank:
                return {"session_id": row["id"], "suggestions": [], "reason": "Problem is not in problem_methods.yaml"}
            current = set(_loads(row["methods_json"], []))
            done = {
                r["problem_id"].upper()
                for r in con.execute(
                    """SELECT problem_id FROM problem_sessions WHERE course=? AND solved=1 AND phase IN
                    ('transfer','cold_rewrite')""",
                    (row["course"],),
                )
            }
            done |= {
                r["topic"].split("（", 1)[0].upper()
                for r in con.execute(
                    "SELECT topic FROM learning_events WHERE course=? AND status IN ('transfer_pass','cold_rewrite_pass')",
                    (row["course"],),
                )
            }
        out = []
        for pid, info in (bank.get("problems") or {}).items():
            pid = str(pid).upper()
            info = info or {}
            tags = [str(t) for t in info.get("methods") or []]
            shared = [t for t in tags if t in current]
            if pid == row["problem_id"].upper() or pid in done or not shared:
                continue
            out.append(
                {
                    "problem_id": pid,
                    "methods": tags,
                    "shared_methods": shared,
                    "required": bool(info.get("required")),
                    "source": bank.get("source", ""),
                    "score": len(shared) * 10 + (5 if info.get("required") else 0),
                }
            )
        out.sort(key=lambda x: (-x["score"], x["problem_id"]))
        for item in out:
            item.pop("score")
        return {
            "session_id": row["id"],
            "suggestions": out[:limit],
            "next": "start_problem_session(course, problem_id, source, phase='transfer', parent_session_id=session_id)",
        }

    # ---------------- mastery ----------------
    def method_mastery(self, course="") -> list[dict]:
        course = checked(course, 200, True)
        stats: dict[tuple, dict] = {}
        with self.db.connect() as con:
            rows = con.execute(
                """SELECT course, method, status, hint_level FROM learning_events WHERE method!='' AND
                (?='' OR course=?) ORDER BY id""",
                (course, course),
            ).fetchall()
        for r in rows:
            s = stats.setdefault(
                (r["course"], r["method"]),
                {"guided_done": False, "cold_rewrite_pass": False, "transfer_pass": False, "best_transfer_hint": None,
                 "weakness": 0},
            )
            if r["status"] in ("guided_done", "cold_rewrite_pass"):
                s[r["status"]] = True
            elif r["status"] == "transfer_pass":
                s["transfer_pass"] = True
                level = r["hint_level"] if r["hint_level"] is not None else 4
                s["best_transfer_hint"] = level if s["best_transfer_hint"] is None else min(level, s["best_transfer_hint"])
            elif r["status"] == "weakness":
                s["weakness"] += 1
        out = []
        for (cname, method), s in stats.items():
            verified = s["transfer_pass"] and (s["best_transfer_hint"] or 0) <= 1
            parts = ["講過" if s["guided_done"] else "未帶著走過",
                     "白紙重寫通過" if s["cold_rewrite_pass"] else "白紙重寫未過",
                     f"換題通過（最高提示 L{s['best_transfer_hint']}）" if s["transfer_pass"] else "換題未做"]
            if verified:
                parts.append("已精熟")
            out.append({"course": cname, "method": method, **s, "verified": verified,
                        "summary": f"{method}：" + "，".join(parts)})
        return out

    def pending_cold_start(self, course="") -> list[dict]:
        return [
            {"course": m["course"], "method": m["method"], "summary": m["summary"]}
            for m in self.method_mastery(course)
            if (m["guided_done"] or m["cold_rewrite_pass"] or m["transfer_pass"]) and not m["verified"]
        ]

    def mastery_check(self, con, course, method, status):
        """Guard for log_learning_event: session statuses and method verification need evidence."""
        if status in SESSION_STATUSES:
            raise ValueError(f"{status} is recorded by the problem-session tools, not log_learning_event")
        if status == "verified" and method:
            ok = con.execute(
                """SELECT 1 FROM learning_events WHERE course=? AND method=? AND status='transfer_pass'
                AND hint_level IS NOT NULL AND hint_level<=1""",
                (course, method),
            ).fetchone()
            if not ok:
                raise ValueError("A method is verified only after transfer_pass with hints at most L1")

    # ---------------- prerequisites ----------------
    def prerequisites(self, topic, course="") -> dict:
        topic, course = checked(topic, 200), checked(course, 200, True)
        node = self.knowledge.match_node(topic, course)
        if node is None:
            return {"topic": topic, "found": False, "chain": []}
        nodes = self.knowledge.prerequisite_nodes(node["course"])
        order, seen = [], set()

        def visit(key):
            if key in seen or key not in nodes:
                return
            seen.add(key)
            for req in nodes[key]["requires"]:
                visit(req)
            order.append(key)

        visit(node["id"])
        mastery = {m["method"]: m for m in self.method_mastery(node["course"])}
        with self.db.connect() as con:
            events = con.execute(
                "SELECT topic, status, weakness, method FROM learning_events WHERE course=? ORDER BY id",
                (node["course"],),
            ).fetchall()
        # Attribute each event to the single node whose alias it matches most specifically (longest alias),
        # so a step label that mentions several symbols does not mark every node.
        alias_index = [
            (key, normalize(x)) for key, n in nodes.items() for x in [n["name"], *n["aliases"]] if len(normalize(x)) >= 2
        ]
        owner_status: dict[str, list[str]] = {}
        for e in events:
            text = normalize(e["topic"] + " " + e["weakness"])
            hits = [(len(a), key) for key, a in alias_index if a in text]
            if hits:
                owner_status.setdefault(max(hits)[1], []).append(e["status"])
        chain = []
        for key in order:
            n = nodes[key]
            status, detail = "unknown", ""
            for m in n["methods"]:
                if m in mastery:
                    status = "verified" if mastery[m]["verified"] else status
                    detail = mastery[m]["summary"]
            if status != "verified":
                for st in owner_status.get(key, []):  # chronological: the latest record wins
                    if st == "weakness":
                        status = "weakness"
                    elif st in ("verified", "transfer_pass"):
                        status = "verified"
                    detail = detail or f"最近紀錄：{st}"
            chain.append(
                {
                    "id": n["short_id"],
                    "name": n["name"],
                    "requires": [nodes[r]["short_id"] for r in n["requires"] if r in nodes],
                    "status": status,
                    **({"detail": detail} if detail else {}),
                }
            )
        return {
            "topic": topic,
            "found": True,
            "target": node["name"],
            "chapter": node["chapter_title"],
            "chain": chain,
            "rule": "Fill a prerequisite only when the student is stuck because of it; never open with a prerequisite lesson.",
        }
