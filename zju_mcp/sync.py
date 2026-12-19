"""Single-attempt course sync, shared by the CLI, scheduler and MCP bridge."""

import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Settings, bounded, checked, course_allowed
from .db import Database
from .materials import Materials

DEFAULT_CONFIG = {
    "courses": [],
    "ignore": [],
    "days": 3,
    "fetch_transcript": True,
    "fetch_ppt": True,
    "auto_index": True,
}


def atomic_write(path: Path, text: str):
    """Publish a complete, owner-only file, including when replacing an old one."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _save(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _config(path, **overrides):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raise TypeError("Invalid sync config")
    cfg = {**DEFAULT_CONFIG, **raw, **{k: v for k, v in overrides.items() if v is not None}}
    for key in ("courses", "ignore"):
        if not isinstance(cfg[key], list) or any(type(x) not in (str, int) for x in cfg[key]):
            raise ValueError("Expected course names or IDs")
        cfg[key] = [checked(str(x), 200) for x in cfg[key]]
    bounded(cfg["days"], 1, 365)
    if any(type(cfg[k]) is not bool for k in ("fetch_transcript", "fetch_ppt", "auto_index")):
        raise ValueError("Expected boolean sync options")
    return cfg


def cli_command(settings):
    cli = Path(settings.cli)
    if not cli.is_file():
        found = shutil.which(str(cli))
        if not found:
            return None
        cli = Path(found)
    if cli.suffix == ".py":
        return [str(settings.python), str(cli)]
    if os.access(cli, os.X_OK):
        return [str(cli.absolute())]
    return None


def invoke(settings, argv, *, timeout, cwd=None):
    return subprocess.run(
        argv,
        cwd=cwd,
        check=False,
        timeout=timeout,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        env={**os.environ, "TZ": "Asia/Shanghai", "ZJU_OUT": str(settings.courses_dir.absolute())},
    )


def parse_courses(output):
    courses = {}
    for line in output.splitlines():
        fields = line.split("\t", 3)
        if len(fields) == 4 and re.fullmatch(r"[0-9]+", fields[0]) and fields[2].strip():
            courses[fields[0]] = checked(fields[2], 200)
    return courses


def _select(courses, cfg, course):
    selected = {}
    for cid, name in courses.items():
        if course_allowed((name, cid), cfg["courses"], cfg["ignore"]):
            selected[cid] = name
    if not course:
        return selected
    if course in selected:
        return {course: selected[course]}
    matches = {cid: name for cid, name in selected.items() if course == name}
    return matches if len(matches) == 1 else {}


def _failures(output, course):
    # Never persist raw stdout/stderr: exceptions may include signed URLs or cookies.
    lines = []
    for line in output.splitlines():
        match = re.search(r"\[失[敗败]\]\s*(.+?)[:：].*?\b403\b", line)
        if match:
            filename = Path(match[1].split("?")[0]).name
            if filename and not re.search(r"(?i)token|secret|password|cookie|authorization|=", filename):
                lines.append(f"[失敗] {filename[:255]}: HTTP 403")
    if lines:
        return "\n".join([f"== {course}（{len(lines)} 個檔）", *lines])
    return ""


def _standalone(settings, db, command, cfg, course, steps):
    def run(name, *args, label=""):
        message = ""
        try:
            proc = invoke(settings, [*command, name, *args], timeout=60 if name == "courses" else 300)
            output = proc.stdout or ""
            if name == "sync":
                message = _failures(output + "\n" + (proc.stderr or ""), label)
            ok = proc.returncode == 0 and not message
            if not ok and not message:
                message = "Check zju login and connectivity" if name == "courses" else "CLI failed"
        except (OSError, subprocess.SubprocessError):
            ok, output, message = False, "", "CLI unavailable or timed out"
        steps.append({"name": name, "ok": ok, "message": message})
        return output if ok else None

    output = run("courses")
    if output is None:
        return "courses_failed"
    courses = parse_courses(output)
    if output.strip() and not courses:
        steps[-1].update(ok=False, message="Invalid zju courses output")
        return "courses_failed"
    _save(settings.sync_courses, courses)
    selected = _select(courses, cfg, course)
    if course and not selected:
        steps.append({"name": "sync", "ok": False, "message": "Unknown, excluded or ambiguous course"})
        return "course_not_found"

    # Names are substring queries upstream. Use IDs to avoid syncing similarly named courses.
    for cid, name in selected.items():
        run("sync", cid, label=name)
    # Zhiyun has a separate ID space. --days is schedule-wide, never a single-course request.
    if not course and selected:
        for name in ("transcript", "ppt"):
            if cfg["fetch_" + name]:
                run(name, "--days", str(cfg["days"]))
    if cfg["auto_index"]:
        report = Materials(settings, db).index_all()
        failures = len(report.get("failed", []))
        steps.append({"name": "index", "ok": not failures, "message": f"{failures} failures"})
    return "ok" if all(step["ok"] for step in steps) else "failed"


def run_sync(
    settings: Settings,
    db: Database,
    *,
    course="",
    days=None,
    fetch_transcript=None,
    fetch_ppt=None,
    auto_index=None,
):
    course = checked(course, 200, True)
    if course.startswith("-") or any(x in course for x in ("/", "\\", "..")):
        raise ValueError("Invalid course")
    settings.sync_lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with settings.sync_lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        started = datetime.now(UTC).isoformat()
        steps = []
        try:
            if settings.sync_cmd:
                argv = [*settings.sync_cmd]
                if course:
                    argv.extend(["--course", course])
                proc = invoke(settings, argv, timeout=300, cwd=settings.sync_cwd)
                status = "ok" if proc.returncode == 0 else "failed"
                steps.append({"name": "sync", "ok": status == "ok", "message": ""})
            elif command := cli_command(settings):
                cfg = _config(
                    settings.sync_config,
                    days=days,
                    fetch_transcript=fetch_transcript,
                    fetch_ppt=fetch_ppt,
                    auto_index=auto_index,
                )
                settings.courses_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                status = _standalone(settings, db, command, cfg, course, steps)
            else:
                status = "missing_cli"
                steps.append({"name": "courses", "ok": False, "message": "Install zju or set ZJU_CLI"})
        except (TypeError, ValueError):
            status = "invalid_config"
            steps.append({"name": "sync", "ok": False, "message": "Check sync config and course data"})
        except (OSError, subprocess.SubprocessError, sqlite3.Error):
            status = "failed"
            steps.append({"name": "sync", "ok": False, "message": "Command or storage failure"})
        _save(
            settings.sync_status,
            {
                "started_at": started,
                "finished_at": datetime.now(UTC).isoformat(),
                "ok": status == "ok",
                "steps": steps,
            },
        )
        return {"status": status}


def sync_loop(settings, db):
    def stop(signum, frame):
        # Interrupt sleep and let subprocess.run terminate any in-flight child.
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    while True:
        try:
            status = run_sync(settings, db)["status"]
        except (OSError, sqlite3.Error):
            status = "storage_error"
        print(f"sync: {status}", flush=True)
        time.sleep(settings.sync_interval_seconds)
