"""Learning log (append-only Markdown shared by all clients) and exam dates."""

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from zju_mcp.config import Settings
from zju_mcp.courses import CourseNotFound
from zju_mcp.db import Database
from zju_mcp.knowledge import Knowledge
from zju_mcp.learning_log import STATUSES, LearningLog
from zju_mcp.materials import Materials
from zju_mcp.overview import weekly_overview
from zju_mcp.zju_bridge import SHANGHAI, ZjuBridge, current_term

RF = "射频电路与系统"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("ZJU_"):
            monkeypatch.delenv(key)
    root = tmp_path / "courses"
    for name in ("电子电路基础", RF, "大学物理基础Ⅱ"):
        (root / name).mkdir(parents=True)
    (tmp_path / "data").mkdir()
    cli = tmp_path / "fake.py"
    cli.write_text("raise SystemExit(1)", encoding="utf-8")
    for key, value in {"COURSES_DIR": root, "DATA_DIR": tmp_path / "data", "CLI": cli, "OCR": "0",
                       "MCP_LOG_DIR": tmp_path / "logs", "INDEX_INTERVAL_SECONDS": "0"}.items():
        monkeypatch.setenv("ZJU_" + key, str(value))
    return Settings.from_env()


@pytest.fixture
def log(settings):
    return LearningLog(settings, Materials(settings, Database(settings.db)), lambda: ["量子力学"])


def test_spellings_share_one_file(log, settings):
    for name in ("射频电路与系统", "射頻電路與系統", "RF"):
        assert log.append(name, "第3章 阻抗匹配", "讀完", "ok")["course"] == RF
    assert [p.name for p in settings.log_dir.iterdir()] == [f"{RF}.md"]
    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    text = (settings.log_dir / f"{RF}.md").read_text(encoding="utf-8")
    assert text == f"# {RF}\n\n" + f"- {today}｜第3章 阻抗匹配｜讀完｜ok\n" * 3


def test_invalid_status_writes_nothing(log, settings):
    result = log.append("RF", "第3章", "精通", "")
    assert result["error"] == "invalid_status" and result["allowed"] == ["開始", "讀完", "複習", "卡住"]
    assert not settings.log_dir.exists()


def test_separators_and_line_breaks_are_neutralised(log):
    log.append("RF", "第3章\n阻抗｜匹配", "卡住", "a\r\nb｜c\u2028# d\x0b- 2026-01-01｜x｜讀完｜y")
    log.append("RF", "第4章", "開始")
    result = log.read("RF")
    assert result["total"] == 2 and result["entries"][0]["chapter"] == "第3章 阻抗/匹配"
    assert result["entries"][0]["note"] == "a b/c # d - 2026-01-01/x/讀完/y"
    assert result["entries"][1]["note"] == ""


def test_read_empty_last_n_and_overview(log):
    assert log.read("電路") == {"course": "电子电路基础", "total": 0, "entries": []}
    assert log.read() == {"courses": []}
    for i in range(25):
        log.append("RF", f"第{i}章", "讀完")
    log.append("大物", "第14章", "複習", "x")
    log.append("量子力學", "第1章", "開始")  # enrolled but not synced
    result = log.read("RF")
    assert result["total"] == 25 and [e["chapter"] for e in result["entries"]] == [f"第{i}章" for i in range(5, 25)]
    listing = {c["course"]: c for c in log.read()["courses"]}
    assert set(listing) == {RF, "大学物理基础Ⅱ", "量子力学"} and listing[RF]["last"]["chapter"] == "第24章"
    with pytest.raises(CourseNotFound):
        log.append("../../etc/passwd", "x", "讀完")


def test_hand_edited_file_without_final_newline(log, settings):
    settings.log_dir.mkdir()
    path = settings.log_dir / f"{RF}.md"
    path.write_bytes("\ufeff# RF\r\n\r\n- 2026-12-01｜第1章｜讀完｜手改".encode())
    log.append("RF", "第2章", "開始")
    assert [e["chapter"] for e in log.read("RF")["entries"]] == ["第1章", "第2章"]


def test_concurrent_appends(log, settings):
    code = (
        "import sys; from zju_mcp.config import Settings; from zju_mcp.db import Database;"
        "from zju_mcp.materials import Materials; from zju_mcp.learning_log import LearningLog;"
        "s=Settings.from_env(); l=LearningLog(s, Materials(s, Database(s.db)));"
        "[l.append('RF', f'{sys.argv[1]}-{i}', '讀完', '長'*1500) for i in range(20)]"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, f"p{n}"]) for n in range(3)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: log.append("RF", f"t-{i}", "讀完", "短" * 1500), range(40)))
    assert [p.wait(60) for p in procs] == [0, 0, 0]
    text = (settings.log_dir / f"{RF}.md").read_text(encoding="utf-8")
    assert text.count("# ") == 1 and len(text.splitlines()) == 2 + 100
    entries = log.read("RF", 500)["entries"]
    assert len({e["chapter"] for e in entries}) == 100 and all(len(e["note"]) == 1500 for e in entries)


def test_mcp_tools_round_trip(settings):
    from zju_mcp.server import create_server

    server = create_server(settings)

    def call(name, **args):
        out = asyncio.run(server.call_tool(name, args))
        return json.loads((out[0] if isinstance(out, tuple) else out)[0].text)

    assert call("append_learning_log", course="RF", chapter="第3章", status="x")["allowed"] == list(STATUSES)
    assert call("append_learning_log", course="RF", chapter="第3章", status="讀完", note="n")["ok"]
    assert call("read_learning_log", course="射頻")["total"] == 1
    assert call("read_learning_log")["courses"][0]["course"] == RF
    assert call("read_learning_log", course="zzz")["error"] == "course_not_found"


def exam(kind, start, hours=2, **extra):
    end = start + timedelta(hours=hours)
    return {"kind": kind, "date": f"{start:%Y-%m-%d}", "start": f"{start:%Y-%m-%dT%H:%M}",
            "end": f"{end:%Y-%m-%dT%H:%M}", "raw": "", "place": "", "seat": "", **extra}


def test_exams(settings, monkeypatch):
    now = datetime.now(SHANGHAI)
    term = current_term()
    state = {"code": 0, "calls": 0}
    rows = [
        {"name": RF, "term": term, "exams": [exam("期中", now - timedelta(days=30)), exam("期末", now + timedelta(days=20))]},
        {"name": "电子电路基础", "term": term, "exams": [exam("期末", now + timedelta(days=3), place="东1-101", seat="7")]},
        {"name": "电子电路基础[补考]", "term": term, "exams": []},
        {"name": "天线理论与设计", "term": term, "exams": []},
        {"name": "量子力学", "term": term, "exams": [{"kind": "期末", "date": "", "start": "", "end": "", "raw": "冬第3天(10:30-12:30)", "place": "", "seat": ""}]},
        {"name": "微积分", "term": "2020-2021-1", "exams": [exam("期末", now - timedelta(days=900))]},
    ]

    def run(argv, **kwargs):
        if argv[2:4] != ["zdbk", "exams"]:
            return subprocess.CompletedProcess(argv, 0, "[]")
        state["calls"] += 1
        return subprocess.CompletedProcess(argv, state["code"], json.dumps(rows))

    monkeypatch.setattr(subprocess, "run", run)
    db = Database(settings.db)
    bridge, knowledge = ZjuBridge(settings, db), Knowledge(settings.data_dir)
    assert bridge.enrolled_courses() == [] and state["calls"] == 0
    result = bridge.list_exams(knowledge=knowledge)
    assert [(e["course"], e.get("days_left")) for e in result["exams"]] == [("电子电路基础", 3), (RF, 20), ("量子力学", None)]
    assert result["exams"][0]["place"] == "东1-101" and result["exams"][1]["place"] == "未公布"
    assert result["no_schedule"] == ["天线理论与设计"]
    assert [e["type"] for e in bridge.list_exams("射頻", True, knowledge=knowledge)["exams"]] == ["期中", "期末"]
    assert bridge.list_exams("天線", knowledge=knowledge)["exams"] == []
    assert "微积分" not in bridge.enrolled_courses() and state["calls"] == 1  # cached
    week = weekly_overview(bridge, Materials(settings, db, knowledge), 7)
    assert week["courses"][0]["course"] == "电子电路基础" and week["courses"][0]["exams"][0]["days_left"] == 3
    state["code"] = 1  # zdbk down: keep serving the last copy, say so
    stale = bridge.list_exams(force=True, knowledge=knowledge)
    assert stale["exams"] == result["exams"] and "refresh failed" in stale["warning"]
