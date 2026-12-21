"""v0.3: course aliases, glossary, synonym expansion, deadline filter, get_problem/get_solution, read by date,
weekly overview, legacy export."""

import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from zju_mcp.config import Settings
from zju_mcp.courses import CourseNotFound
from zju_mcp.db import Database
from zju_mcp.glossary import apply_glossary
from zju_mcp.knowledge import Knowledge
from zju_mcp.materials import Materials, material_id, parse_day
from zju_mcp.overview import weekly_overview
from zju_mcp.zju_bridge import ZjuBridge, assignment_number, match_problem


@pytest.fixture
def settings(tmp_path, monkeypatch):
    import os

    for key in os.environ.copy():
        if key.startswith("ZJU_"):
            monkeypatch.delenv(key)
    root = tmp_path / "courses"
    for name in ("电子电路基础", "射频电路与系统", "大学物理基础Ⅱ", "信息电子学物理基础"):
        (root / name).mkdir(parents=True)
    monkeypatch.setenv("ZJU_COURSES_DIR", str(root))
    monkeypatch.setenv("ZJU_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ZJU_OCR", "0")
    cli = tmp_path / "fake.py"
    cli.write_text("raise SystemExit(1)")
    monkeypatch.setenv("ZJU_CLI", str(cli))
    cfg = Settings.from_env()
    cfg.data_dir.mkdir()
    return cfg


@pytest.fixture
def db(settings):
    return Database(settings.db)


@pytest.fixture
def materials(settings, db):
    return Materials(settings, db)


def test_course_aliases(materials, settings):
    assert materials.resolve_course("電路") == "电子电路基础"
    assert materials.resolve_course("ec") == "电子电路基础"
    assert materials.resolve_course("RF") == "射频电路与系统"
    assert materials.resolve_course("大物") == "大学物理基础Ⅱ"
    assert materials.resolve_course("物理") == "大学物理基础Ⅱ"
    assert materials.resolve_course("射頻電路與系統") == "射频电路与系统"
    assert materials.resolve_course("信息电子") == "信息电子学物理基础"
    with pytest.raises(CourseNotFound) as exc:
        materials.resolve_course("電子線路")
    assert "电子电路基础" in exc.value.candidates
    # A data-dir alias file is merged and read on the next call.
    (settings.data_dir / "course_aliases.yaml").write_text("courses:\n  射频电路与系统: [微波]\n", encoding="utf-8")
    assert materials.resolve_course("微波") == "射频电路与系统"


def test_glossary_replaces_without_marks(settings):
    knowledge = Knowledge(settings.data_dir)
    raw = ("有两个西派跟二派并联西缪接在积极和集电极之间，摩斯馆的话呢，像bg t的话，B阶梯，白塔是100，"
           "共发射级接法，gm2C，小佃农还没有看到小电容在哪里，我一直和自己，近似的图")
    text, fixes = apply_glossary(raw, "电子电路基础", knowledge)
    for right in ("C_π", "C_μ", "基极", "MOS管", "BJT", "β", "共发射极", "g_m2C", "小电容还没有"):
        assert right in text, right
    for wrong in ("西派", "白塔", "摩斯馆", "B阶梯", "〔"):
        assert wrong not in text
    assert "一直" in text and "近似的" in text
    assert {f["from"] for f in fixes} >= {"西派", "白塔"}
    gdir = settings.data_dir / "glossary"
    gdir.mkdir()
    (gdir / "电子电路基础.yaml").write_text("replace:\n  二派: r_π\n", encoding="utf-8")
    assert "r_π" in apply_glossary(raw, "电子电路基础", knowledge)[0]


def test_synonyms_only_whole_words(settings):
    variants, concepts = Knowledge(settings.data_dir).expand("米勒电容")
    words = set(variants) | {w for c in concepts for w in c}
    assert "勒电" not in words and "米勒" in words and "密勒电容" in variants
    assert all(len(c) > 1 for c in concepts)


def test_search_and_read_by_date(materials, settings):
    tdir = settings.courses_dir / "电子电路基础/轉錄"
    tdir.mkdir()
    path = tdir / "2026-12-18第1-2节.txt"
    path.write_text("[01:05:22] 有两个西派接在积极和集电极之间，米勒电容很重要。\n", encoding="utf-8")
    (settings.courses_dir / "电子电路基础/2026-12-18讲义.txt").write_text("密勒效应 handout", encoding="utf-8")
    hits = materials.search_materials("米勒电容")
    assert "searched_terms" not in hits and "index_note" not in hits
    assert "C_π" in hits["hits"][0]["snippet"] and "西派" not in hits["hits"][0]["snippet"]
    assert materials.search_materials("米勒电容", debug=True)["searched_terms"]
    assert materials.search_materials("C_π", "電路")["hits"]  # reverse glossary finds raw ASR
    one = materials.read_material(course="電路", date_value="12-18", kind="transcript")
    assert one["material_id"] == material_id(path.relative_to(settings.courses_dir))
    assert "C_π" in one["text"] and "〔" not in one["text"]
    many = materials.read_material(course="电路", date_value="2026-12-18")
    assert len(many["candidates"]) == 2
    assert parse_day("2026-12-18") == "2026-12-18"


def fake_cli(monkeypatch, todo=(), acts=(), show=""):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[2:])
        if argv[2] == "todo":
            return subprocess.CompletedProcess(argv, 0, json.dumps(list(todo)))
        if argv[2] == "activities":
            return subprocess.CompletedProcess(argv, 0, json.dumps(list(acts)))
        if argv[2] == "show":
            return subprocess.CompletedProcess(argv, 0, show)
        return subprocess.CompletedProcess(argv, 1, "")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_deadlines_hide_answer_keys(settings, db, monkeypatch):
    end = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    todo = [
        {"id": 1, "title": "第14章作业答案", "course_name": "大学物理基础Ⅱ", "end_time": end},
        {"id": 2, "title": "第15章作业", "course_name": "大学物理基础Ⅱ", "end_time": end},
    ]
    fake_cli(monkeypatch, todo=todo)
    bridge = ZjuBridge(settings, db)
    shown = bridge.list_deadlines()
    assert [d["title"] for d in shown["deadlines"]] == ["第15章作业"] and shown["hidden_answer_items"] == 1
    assert len(bridge.list_deadlines(include_all=True)["deadlines"]) == 2


BANK = """# Freq
**CH10-KP3-01**：BJT 高频 [IMG:https://bank.example/a.png]
> 解：米勒 [IMG:https://bank.example/sol1.png]

**CH10-KP3-03**：两级放大电路，求 f_L [IMG:https://bank.example/c.png]
> 解：C1 看到 R_B1∥R_B2∥r_π1
> f_L1 = 3.8 Hz
"""


def test_get_problem_and_solution(settings, db, monkeypatch):
    acts = [
        {"id": 1086767, "title": "HW10 频率响应", "course_id": 93061, "end_time": "2026-06-08T15:00:00Z"},
        {"id": 1165137, "title": "HW10 频率响应", "course_id": 101232, "end_time": "2026-12-20T15:00:00Z"},
        {"id": 1165138, "title": "HW11 反馈", "course_id": 101232, "end_time": "2026-12-27T15:00:00Z"},
    ]
    show = "[作業] HW10 频率响应\n- https://bank.example/freq.html\n- CH10-KP3-03（必做）\n"
    calls = fake_cli(monkeypatch, acts=acts, show=show)
    fetched = []
    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_page", lambda cache, url: ("Freq", BANK, []))
    monkeypatch.setattr(
        "zju_mcp.zju_bridge.fetch_cached_image", lambda cache, url, **kw: fetched.append(url) or (b"x", "image/jpeg")
    )
    bridge = ZjuBridge(settings, db)
    text, images = bridge.get_problem("电子电路基础", "HW10", "KP3-03")
    assert "两级放大电路" in text and "R_B1" not in text and "3.8 Hz" not in text
    assert "1165137" in text and fetched == ["https://bank.example/c.png"] and len(images) == 1
    listing, _ = bridge.get_problem("电子电路基础", "10")
    assert [p["problem_id"] for p in listing["problems"]] == ["CH10-KP3-01", "CH10-KP3-03"]
    assert listing["problems"][1].get("assigned") and "f_L" in listing["problems"][1]["summary"]
    solution, sol_images = bridge.get_solution("KP3-03")
    assert "3.8 Hz" in solution and "R_B1" in solution
    first, _ = bridge.get_solution("KP3-01")
    assert "米勒" in first and fetched[-1] == "https://bank.example/sol1.png"
    assert bridge.get_solution("KP9-99")[0]["error"] == "solution_not_stored"
    assert bridge.find_assignment("电子电路基础", "HW11 反馈")[0]["activity_id"] == "1165138"
    assert sum(1 for c in calls if c[0] == "activities") == 1  # cached
    assert assignment_number("第十四章作业") == 14 and assignment_number("HW05 正弦") == 5
    assert match_problem("kp3-03", ["CH10-KP3-03", "CH10-KP3-01"]) == ["CH10-KP3-03"]


def test_weekly_overview_groups_by_course(settings, db, materials, monkeypatch):
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    todo = [{"id": 7, "title": "HW11 反馈", "course_name": "电子电路基础", "end_time": soon}]
    fake_cli(monkeypatch, todo=todo)
    today = datetime.now(UTC).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    tdir = settings.courses_dir / "射频电路与系统/轉錄"
    tdir.mkdir()
    (tdir / f"{today}第3-4节.txt").write_text("内容", encoding="utf-8")
    result = weekly_overview(ZjuBridge(settings, db), materials, 7)
    names = [c["course"] for c in result["courses"]]
    assert names[0] == "电子电路基础" and result["courses"][0]["deadlines"][0]["urgency"] == "urgent_48h"
    rf = result["courses"][names.index("射频电路与系统")]
    assert rf["new"]["recordings"][0]["filename"].startswith(today)


def test_legacy_export(tmp_path):
    from zju_mcp.legacy_export import export_markdown

    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE learning_events(id INTEGER PRIMARY KEY, ts REAL, course TEXT, topic TEXT, status TEXT,
      evidence TEXT, weakness TEXT, material_ids_json TEXT, weakness_cause TEXT, method TEXT, hint_level INTEGER,
      session_id INTEGER);
    CREATE TABLE problem_sessions(id INTEGER PRIMARY KEY, course TEXT, problem_id TEXT, phase TEXT,
      current_step INTEGER, answer_sheet_json TEXT, plans_json TEXT, hint_log_json TEXT, status TEXT,
      solved INTEGER, created_at REAL);
    """)
    con.execute("INSERT INTO learning_events VALUES(1,1797737552,'电子电路基础','CH10-KP3-03 第4步：r_π2=βV_T/I_CQ2','weakness',"
                "'學生原話：g_m 分子分母顛倒','r_π2=βV_T/I_CQ2','[]','','',NULL,1)")
    con.execute("INSERT INTO problem_sessions VALUES(1,'电子电路基础','CH10-KP3-03','guided',5,?,?,?,'active',NULL,1797737552)",
                (json.dumps([{"step": 4, "correct": False, "line": "r=25/0.86", "ts": 5}]),
                 json.dumps([{"step": 4, "text": "g_m 顛倒", "ts": 5}]), json.dumps([{"step": 4, "level": 2, "ts": 5}])))
    con.commit()
    con.close()
    text, counts = export_markdown(path)
    assert counts == {"events": 1, "session_steps": 1, "sessions": 1}
    assert "## 电子电路基础" in text and "### 第10章" in text
    assert "g_m 分子分母顛倒" in text and "第4步 錯：g_m 顛倒；寫：r=25/0.86；提示 L2" in text


def test_ocr_noise_filter():
    from zju_mcp.ocr import clean_text, keep_line

    noise = ["chap_10m 频率响应- PowerPoint", "文件", "告诉我你想要做什么", "60%", "x", "C1", "RL", "★", "十",
             "2026/12/18", "7:56", "bc0403.github.io/EC2024/freq.html", "Pchap_10m 频率响应 - PowerP...",
             "幻灯片第33张，共0..72张", "36"]
    for line in noise:
        assert not keep_line(line), line
    assert not keep_line("VEEASRLETBENNG", 0.54)
    for line in ["10.4 放大器的低频响应", "解题步骤:", "gmνπ", "极点", "R′ =r.//RD//RL", "ω1 = 1e8, ω2 = 1e6"]:
        assert keep_line(line, 0.9), line
    assert clean_text("文件\n1）求解中频增益。\n60%") == "1）求解中频增益。"
