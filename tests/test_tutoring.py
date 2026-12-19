import asyncio
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from zju_mcp.config import Settings
from zju_mcp.db import Database
from zju_mcp.ext_fetch import split_solutions
from zju_mcp.glossary import apply_glossary
from zju_mcp.handover import parse_handover
from zju_mcp.knowledge import Knowledge
from zju_mcp.materials import Materials
from zju_mcp.repair import means_correct, parse_weakness
from zju_mcp.tutoring import Tutor
from zju_mcp.zju_bridge import ZjuBridge

FIXTURE = Path(__file__).with_name("fixtures") / "freq_kp3.md"
BANK_URL = "https://bc0403.github.io/EC2024/freq.html"
COURSE = "电子电路基础"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("ZJU_"):
            monkeypatch.delenv(key)
    (tmp_path / "courses" / COURSE).mkdir(parents=True)
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("ZJU_COURSES_DIR", str(tmp_path / "courses"))
    monkeypatch.setenv("ZJU_DATA_DIR", str(tmp_path / "data"))
    cli = tmp_path / "fake.py"
    cli.write_text("raise SystemExit(1)")
    monkeypatch.setenv("ZJU_CLI", str(cli))
    return Settings.from_env()


@pytest.fixture
def db(settings):
    return Database(settings.db)


@pytest.fixture
def tutor(db, settings):
    return Tutor(db, Knowledge(settings.data_dir))


def store_bank(tutor):
    _, sections = split_solutions(FIXTURE.read_text(encoding="utf-8"))
    tutor.store_solutions(BANK_URL, sections)
    return sections


# ---------------------------------------------------------------- B1 import / migration
V1_SCHEMA = """CREATE TABLE learning_events(
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, course TEXT NOT NULL, topic TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('delivered','engaged','verified','skipped','weakness')),
    evidence TEXT NOT NULL, weakness TEXT NOT NULL, material_ids_json TEXT NOT NULL);"""


def dict_str(point, cause):
    return str({"point": point, "cause": cause})


def make_v1_db(path):
    rows = [
        ("射频", "第3課：" + dict_str("第1題 SWR 公式分子分母放反，算成 1/2", "記不清 SWR 公式"), "weakness",
         "imported from study.sqlite3 course_memory #3", dict_str("第1題 SWR 公式分子分母放反，算成 1/2", "記不清 SWR 公式")),
        ("射频", "第3課：" + dict_str("第4題 電壓比 0.1 換 dB 不會", "未掌握 dB 換算 20log10 與電壓比的對應關係"), "weakness",
         "imported from study.sqlite3 course_memory #3",
         dict_str("第4題 電壓比 0.1 換 dB 不會", "未掌握 dB 換算 20log10 與電壓比的對應關係")),
        ("射频", "第5課：" + dict_str("第5課練習第1題 BW 與第3題線長計算", "無，答對"), "weakness",
         "imported from study.sqlite3 course_memory #4", dict_str("第5課練習第1題 BW 與第3題線長計算", "無，答對")),
        ("电子", "第6課：" + dict_str("正向限幅位準", "不知道限幅位準由串聯電源加上二極體導通壓降決定"), "weakness",
         "imported from study.sqlite3 course_memory #5", dict_str("正向限幅位準", "不知道限幅位準由串聯電源加上二極體導通壓降決定")),
        ("射频", "SWR 公式", "weakness", "imported from study.sqlite3 review_items #4 (open)", "SWR 公式"),
        ("射频", "電壓比換 dB", "weakness", "imported from study.sqlite3 review_items #3 (open)", "電壓比換 dB"),
        ("电子", "限幅位準", "weakness", "imported from study.sqlite3 review_items #8 (open)", "限幅位準"),
        ("电子", "穩壓管電流分配", "weakness", "imported from study.sqlite3 review_items #7 (open)", "穩壓管電流分配"),
        ("射频", "第1課", "delivered", "", ""),
    ]
    with sqlite3.connect(path) as con:
        con.execute(V1_SCHEMA)
        con.executemany(
            "INSERT INTO learning_events(ts,course,topic,status,evidence,weakness,material_ids_json) VALUES(1,?,?,?,?,?,'[]')",
            rows,
        )


def test_parse_weakness_dict_string_and_correct_marker():
    point, cause = parse_weakness(dict_str("第2題 開路 λ/8 的 z_in 寫成 +j", "混淆開路與短路線的符號"))
    assert point == "第2題 開路 λ/8 的 z_in 寫成 +j" and cause == "混淆開路與短路線的符號"
    assert parse_weakness({"point": "a", "cause": "b"}) == ("a", "b")
    assert parse_weakness("plain text") == ("plain text", "")
    assert means_correct("無，答對") and means_correct("答对") and not means_correct("答對一半，單位錯")


def test_migration_splits_reclassifies_and_merges(tmp_path):
    path = tmp_path / "old.sqlite3"
    make_v1_db(path)
    db = Database(path)
    report = db.migration_report
    assert report["split"] == 4 and report["reclassified_verified"] == 1 and report["merged_duplicates"] == 3
    with db.connect() as con:
        rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM learning_events")}
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    weak = [r for r in rows.values() if r["status"] == "weakness"]
    assert len(weak) == 4  # SWR, dB, 限幅, 穩壓管
    assert all("{" not in r["topic"] and "{" not in r["weakness"] for r in rows.values())
    swr = next(r for r in weak if "SWR" in r["weakness"])
    assert swr["weakness"] == "第1題 SWR 公式分子分母放反，算成 1/2" and swr["weakness_cause"] == "記不清 SWR 公式"
    assert "merged #" in swr["evidence"]
    bw = rows[3]
    assert bw["status"] == "verified" and bw["weakness"] == "" and "答對" in bw["evidence"]
    assert db.repair()["merged_duplicates"] == 0  # idempotent
    with pytest.raises(sqlite3.IntegrityError), db.connect() as con:
        con.execute("UPDATE learning_events SET status='bad'")


def test_import_splits_dict_reclassifies_and_dedupes(db):
    events = parse_handover(
        json.dumps(
            [
                {"course": "射频", "topic": "第3課 SWR", "status": "weakness",
                 "weakness": {"point": "第1題 SWR 公式分子分母放反", "cause": "記不清公式"}},
                {"course": "射频", "topic": "第5課 BW", "status": "weakness",
                 "weakness": {"point": "第1題 BW 計算", "cause": "無，答對"}},
                {"course": "射频", "topic": "SWR 公式", "status": "weakness", "weakness": "SWR 公式"},
                {"course": "射频", "topic": "第2課", "status": "weakness",
                 "weakness": dict_str("趨膚深度中間值取位", "中間值過早四捨五入")},
            ]
        )
    )
    result = db.import_learning_events(events)
    assert result["imported"] == 3
    assert result["merged_similar_weaknesses"] == 1 and result["reclassified_correct_as_verified"] == 1
    with db.connect() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM learning_events ORDER BY id")]
    assert rows[0]["weakness"] == "第1題 SWR 公式分子分母放反" and rows[0]["weakness_cause"] == "記不清公式"
    assert rows[1]["status"] == "verified"
    assert rows[2]["weakness"] == "趨膚深度中間值取位" and rows[2]["weakness_cause"] == "中間值過早四捨五入"


# ---------------------------------------------------------------- B2 search
def test_search_synonyms_bigrams_and_case(settings, db):
    root = settings.courses_dir / COURSE
    (root / "第10章.txt").write_text("10.5.4 密勒定理\n密勒电容会使输入端等效电容增大", encoding="utf-8")
    (root / "射频.txt").write_text("使用 Smith\nChart 进行阻抗匹配；圆图上的等电阻圆", encoding="utf-8")
    (root / "其他.txt").write_text("这里只讲耦合电容和旁路电容", encoding="utf-8")
    (root / "部分.txt").write_text("米勒效应：跨接电容", encoding="utf-8")
    m = Materials(settings, db)
    hits = m.search_materials("米勒电容")["hits"]
    assert hits and hits[0]["filename"] == "第10章.txt" and "密勒电容" in hits[0]["matched"]
    names = [h["filename"] for h in hits]
    assert "其他.txt" not in names  # one common bigram ('电容') alone is not enough
    assert names.index("第10章.txt") < names.index("部分.txt")  # whole phrase beats partial hits
    smith = m.search_materials("Smith chart")
    assert smith["hits"] and smith["hits"][0]["filename"] == "射频.txt"
    assert "index_note" in smith and "indexed" not in smith
    assert m.search_materials("SMITH CHART")["hits"]
    assert m.search_materials("史密斯圆图")["hits"][0]["filename"] == "射频.txt"


# ---------------------------------------------------------------- B4 glossary
def test_glossary_replace_mark_and_auto(settings, db, monkeypatch):
    k = Knowledge(settings.data_dir)
    text = (
        "[00:07:32] 十的3次方是第一个几点。\n[00:08:20] 嗯，好，同学们今天下课以后记得交作业。\n"
        "[00:08:37] 就是几点。\n[00:08:50] 好的，大家先休息一下吧，然后再继续。\n[00:19:35] 都是gf除以10\n从那个香味上面看"
    )
    fixed, info = apply_glossary(text, COURSE, k, None)
    assert "第一个极点" in fixed and "jf除以10" in fixed
    assert "就是几点〔极点?〕" in fixed  # no context nearby: keep, but flag
    assert "香味〔相位?〕" in fixed
    assert {"from": "几点", "to": "极点", "count": 1} in info["replaced"]
    pytest.importorskip("pypinyin")
    monkeypatch.setattr("zju_mcp.glossary.course_terms", lambda course, db: Counter({"增益": 80, "相位": 60}))
    fixed, info = apply_glossary("这个增意很大", COURSE, k, db)
    assert "增意〔增益?〕" in fixed and info["marked"][0]["source"] == "auto"


def test_read_material_applies_glossary_and_slide_times(settings, db):
    tdir = settings.courses_dir / COURSE / "轉錄"
    tdir.mkdir()
    (tdir / "2026-12-18第1-2节.txt").write_text("[00:07:32] 十的3次方是第一个几点。", encoding="utf-8")
    m = Materials(settings, db)
    mid = m.list_materials(COURSE)["materials"][0]["material_id"]
    page = m.read_material(mid)
    assert "第一个极点" in page["text"] and page["glossary"]["replaced"]
    raw = m.read_material(mid, apply_glossary_fix=False)
    assert "几点" in raw["text"] and "glossary" not in raw


def test_list_materials_prefers_platform_time(settings, db):
    root = settings.courses_dir
    (root / COURSE / "HW3 作业.pdf").write_bytes(b"%PDF-1.4")
    (root / ".zju_manifest.json").write_text(
        json.dumps({"1:2": {"path": f"{COURSE}/HW3 作业.pdf", "published": "2026-10-08T01:30:00Z"}}),
        encoding="utf-8",
    )
    item = Materials(settings, db).list_materials(COURSE)["materials"][0]
    assert item["date"] == "2026-10-08" and item["date_source"] == "platform"


# ---------------------------------------------------------------- A7 hidden solutions
def test_hide_solutions_kp3_01(settings, db, tutor, monkeypatch):
    text = FIXTURE.read_text(encoding="utf-8")
    images = ["https://example.org/11-2-1.png", "https://example.org/image-20221006192801544.png"]
    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_page", lambda cache, url: ("频率响应", text, images))
    db.allow_ext_urls([BANK_URL])
    bridge = ZjuBridge(settings, db)
    body, _ = bridge.fetch_assignment_link(
        BANK_URL, ["CH10-KP3-01"], include_images=False, hide_solutions=True, store_solutions=tutor.store_solutions
    )
    assert "CH10-KP3-01" in body and "R_s" in body
    for leaked in ("1.74", "f_H = ", "111.5", "2600", "10.94"):
        assert leaked not in body
    assert "image-20221006192801544" not in body  # the solution's figure stays hidden too
    with db.connect() as con:
        row = con.execute("SELECT * FROM problem_solutions WHERE problem_id='CH10-KP3-01'").fetchone()
    assert "1.74" in row["solution"] and "1.74" not in row["statement"]
    shown, _ = bridge.fetch_assignment_link(BANK_URL, ["CH10-KP3-01"], include_images=False, hide_solutions=False)
    assert "1.74" in shown


def test_server_defaults_hide_solutions_in_socratic(settings, db, monkeypatch):
    pytest.importorskip("mcp")
    from zju_mcp.server import create_server

    text = FIXTURE.read_text(encoding="utf-8")
    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_page", lambda cache, url: ("频率响应", text, []))
    db.allow_ext_urls([BANK_URL])
    server = create_server(settings)
    out = asyncio.run(server.call_tool("fetch_assignment_link", {"url": BANK_URL, "problem_ids": ["CH10-KP3-01"]}))
    assert "1.74" not in out[0].text and "詳解已隱藏" in out[0].text
    profile = json.loads(asyncio.run(server.call_tool("get_learner_profile", {}))[0].text)
    assert profile["tutoring_style"] == "socratic" and profile["diagram_format"] == "svg"
    asyncio.run(server.call_tool("set_learner_preference", {"key": "tutoring_style", "value": "complete"}))
    out = asyncio.run(server.call_tool("fetch_assignment_link", {"url": BANK_URL, "problem_ids": ["CH10-KP3-01"]}))
    assert "1.74" in out[0].text
    state = json.loads(asyncio.run(server.call_tool("get_learning_state", {}))[0].text)
    assert state["profile"]["tutoring_style"] == "complete"


# ---------------------------------------------------------------- A2 profile
def test_profile_preferences(tutor):
    assert tutor.get_profile()["language"] == "zh-TW"
    assert tutor.set_preference("banned_emoji", "👉, ✅")["banned_emoji"] == ["👉", "✅"]
    assert tutor.set_preference("notes", "語音輸入常把 g_m 打成 GN")["notes"].startswith("語音")
    with pytest.raises(ValueError):
        tutor.set_preference("tutoring_style", "lecture")
    with pytest.raises(ValueError):
        tutor.set_preference("Bad Key", "x")


# ---------------------------------------------------------------- A3–A5 full KP3-01 round
MISSING_MILLER = """g_m = I_CQ / V_T = 1/26 S
r_π = β/g_m = 2.6 kΩ
R = (R_s + r_bb') // r_π = 821 Ω
ω_H = 1/(R·C_π) = 8.2×10^7 rad/s
f_H = 13 MHz"""

FULL_SOLUTION = """g_m = 1mA/26mV = 38.5 mS
r_π = 2600 Ω
C_π' = C_π + (1 + g_m R_L) C_μ = 111.5 pF
R = 821 Ω
ω_H = 1/(R C_π') = 1.09×10^7 rad/s
f_H = 1.74 MHz"""


def guided(tutor):
    store_bank(tutor)
    s = tutor.start_session(COURSE, "CH10-KP3-01", BANK_URL)
    assert s["givens"]["C_μ"] == "0.5 pF" and s["methods"] == ["高頻等效", "米勒", "開路時間常數"]
    assert s["progress"].startswith("CH10-KP3-01｜第 1/6 步") and s["has_hidden_solution"]
    assert "1.74" not in json.dumps(s, ensure_ascii=False)
    sid = s["session_id"]
    tutor.record_step(sid, 1, "先求 g_m，因為 r_π 要用到", "g_m = I_CQ/V_T = 1/26 S", True)
    tutor.record_step(sid, 2, "用 β 除以 g_m", "r_π = 2.6 kΩ", True)
    wrong = tutor.record_step(sid, 3, "直接求 f_H", "", False)
    assert wrong["current_step"] == 3
    step = tutor.record_step(sid, 3, "先畫高頻等效電路，標出 C_μ 跨在 B'C 之間", "", True)
    assert step["current_step"] == 4 and step["progress"].startswith("CH10-KP3-01｜第 4/6 步")
    return sid


def test_kp3_01_round_guided_cold_rewrite_transfer(tutor, db):
    sid = guided(tutor)
    view = tutor.active_session(COURSE)["active"]
    assert [x["step"] for x in view["student_plans"]] == [1, 2, 3, 3]
    assert len(view["answer_sheet"]) == 2
    # only guided -> never verified
    assert not any(m["verified"] for m in tutor.method_mastery(COURSE))
    with pytest.raises(ValueError):
        db.log_learning_event(COURSE, "米勒", "verified", method="米勒", mastery_check=tutor.mastery_check)
    with pytest.raises(ValueError):
        db.log_learning_event(COURSE, "米勒", "transfer_pass", method="米勒", mastery_check=tutor.mastery_check)
    tutor.set_phase(sid, "cold_rewrite")
    mastery = {m["method"]: m for m in tutor.method_mastery(COURSE)}
    assert mastery["米勒"]["guided_done"] and not mastery["米勒"]["verified"]
    assert mastery["米勒"]["summary"] == "米勒：講過，白紙重寫未過，換題未做"
    assert {p["method"] for p in tutor.pending_cold_start(COURSE)} == {"高頻等效", "米勒", "開路時間常數"}
    with pytest.raises(ValueError):
        tutor.record_step(sid, 4, "x", "", True)  # cold rewrite is graded as a whole
    result = tutor.grade_written(sid, MISSING_MILLER)
    blob = json.dumps(result, ensure_ascii=False)
    assert not result["passed"] and "米勒" in "".join(result["missing"]) and "米勒" in result["missing_methods"]
    assert "111.5" not in blob and "1+g_m" not in blob.replace(" ", "") and "1.74" not in blob
    verdicts = {r["line"]: r["verdict"] for r in result["lines"]}
    assert verdicts[1] == "correct" and verdicts[2] == "correct" and verdicts[4] == "wrong" and verdicts[5] == "wrong"
    passed = tutor.grade_written(sid, FULL_SOLUTION)
    assert passed["passed"] and passed["logged"]
    mastery = {m["method"]: m for m in tutor.method_mastery(COURSE)}
    assert mastery["米勒"]["cold_rewrite_pass"] and not mastery["米勒"]["verified"]
    assert mastery["米勒"]["summary"] == "米勒：講過，白紙重寫通過，換題未做"
    # transfer
    with pytest.raises(ValueError):
        tutor.set_phase(sid, "transfer")  # needs another problem
    suggestion = tutor.suggest_transfer(sid)["suggestions"]
    assert suggestion[0]["problem_id"] == "CH10-KP3-09"
    assert {"米勒", "開路時間常數"} <= set(suggestion[0]["shared_methods"])
    tutor.finish_session(sid, True)
    with pytest.raises(ValueError):
        tutor.start_session(COURSE, "CH10-KP3-01", phase="transfer", parent_session_id=sid)
    t = tutor.start_session(COURSE, "CH10-KP3-09", BANK_URL, phase="transfer", parent_session_id=sid)
    tid = t["session_id"]
    with pytest.raises(ValueError):
        tutor.finish_session(tid, True)  # no passing grade yet
    assert not any(m["verified"] for m in tutor.method_mastery(COURSE))


def test_transfer_pass_with_low_hint_verifies_methods(tutor, db, monkeypatch):
    sid = guided(tutor)
    tutor.set_phase(sid, "cold_rewrite")
    tutor.grade_written(sid, FULL_SOLUTION)
    tutor.finish_session(sid, True)
    # Use KP3-01 checkpoints for a made-up transfer problem in the same bank to exercise the ladder.
    monkeypatch.setattr(tutor, "_checkpoints", lambda con, row: tutor.__class__._checkpoints(tutor, con, dict(row) | {"problem_id": "CH10-KP3-01"}))
    t = tutor.start_session(COURSE, "CH10-KP3-09", BANK_URL, phase="transfer", parent_session_id=sid)
    tid = t["session_id"]
    tutor.record_step(tid, 1, "我先算直流偏壓", "", True, hint_level=1)
    assert tutor.grade_written(tid, FULL_SOLUTION)["passed"]
    done = tutor.finish_session(tid, True)
    assert done["max_hint_level"] == 1 and done["logged"]
    mastery = {m["method"]: m for m in tutor.method_mastery(COURSE)}
    assert mastery["米勒"]["verified"] and mastery["米勒"]["best_transfer_hint"] == 1
    assert "已精熟" in mastery["米勒"]["summary"]
    assert "米勒" not in {p["method"] for p in tutor.pending_cold_start(COURSE)}
    # an explicit verified for a method is accepted now that transfer_pass exists
    db.log_learning_event(COURSE, "米勒 複查", "verified", method="米勒", mastery_check=tutor.mastery_check)


def test_transfer_with_high_hint_is_not_verified(tutor, monkeypatch):
    sid = guided(tutor)
    tutor.set_phase(sid, "cold_rewrite")
    tutor.finish_session(sid, False)
    monkeypatch.setattr(tutor, "_checkpoints", lambda con, row: tutor.__class__._checkpoints(tutor, con, dict(row) | {"problem_id": "CH10-KP3-01"}))
    tid = tutor.start_session(COURSE, "CH10-KP3-04", BANK_URL, phase="transfer", parent_session_id=sid)["session_id"]
    tutor.record_step(tid, 2, "不知道", "", False, hint_level=3)
    tutor.grade_written(tid, FULL_SOLUTION)
    assert tutor.finish_session(tid, True)["max_hint_level"] == 3
    mastery = {m["method"]: m for m in tutor.method_mastery(COURSE)}
    assert mastery["米勒"]["transfer_pass"] and not mastery["米勒"]["verified"]
    assert "米勒" in {p["method"] for p in tutor.pending_cold_start(COURSE)}


def test_record_step_retry_is_idempotent_and_grading_is_limited(tutor):
    sid = guided(tutor)
    first = tutor.record_step(sid, 4, "用米勒定理", "C_M = 111.5 pF", True)
    again = tutor.record_step(sid, 4, "用米勒定理", "C_M = 111.5 pF", True)
    assert again["deduplicated"] and len(again["answer_sheet"]) == len(first["answer_sheet"])
    tutor.set_phase(sid, "cold_rewrite")
    for _ in range(6):
        tutor.grade_written(sid, MISSING_MILLER)
    with pytest.raises(ValueError):
        tutor.grade_written(sid, MISSING_MILLER)


def test_grading_without_solution_is_ungradable(tutor):
    s = tutor.start_session(COURSE, "X-1", givens={"R": "1 kΩ"}, method_steps=["a", "b"])
    assert "note" in s
    tutor.record_step(s["session_id"], 1, "先算 a", "", True)
    tutor.set_phase(s["session_id"], "cold_rewrite")
    assert tutor.grade_written(s["session_id"], "R = 1 kΩ")["gradable"] is False


# ---------------------------------------------------------------- A6 prerequisites
def test_prerequisites_chain_and_status(tutor, db):
    db.log_learning_event(COURSE, "跨導 g_m 計算", "weakness", weakness="g_m 單位搞錯")
    db.log_learning_event(COURSE, "熱電壓 V_T", "verified", evidence="答對 26 mV")
    out = tutor.prerequisites("f_H", COURSE)
    ids = [n["id"] for n in out["chain"]]
    assert out["found"] and ids[-1] == "f_H"
    for need in ("V_T", "q_point_notation", "g_m", "r_pi", "hf_model", "miller", "octc", "bode_standard"):
        assert need in ids
    assert ids.index("V_T") < ids.index("g_m") < ids.index("r_pi") < ids.index("miller")
    status = {n["id"]: n["status"] for n in out["chain"]}
    assert status["g_m"] == "weakness" and status["V_T"] == "verified" and status["octc"] == "unknown"
    assert tutor.prerequisites("密勒", COURSE)["target"] == "米勒定理"
    assert tutor.prerequisites("GN", COURSE)["target"] == "跨導 g_m"
    assert not tutor.prerequisites("量子穿隧", COURSE)["found"]


def test_knowledge_overlay_extends_banks(settings, tutor):
    overlay = settings.data_dir / "knowledge"
    overlay.mkdir()
    (overlay / "problem_methods.yaml").write_text(
        "banks:\n  extra:\n    course: 射频\n    problems:\n      RF-HW5-01: {methods: [圓圖], required: true}\n",
        encoding="utf-8",
    )
    k = Knowledge(settings.data_dir)
    assert k.find_problem("RF-HW5-01")[2]["methods"] == ["圓圖"]
    assert k.find_problem("CH10-KP3-01")[2]["required"] is True
