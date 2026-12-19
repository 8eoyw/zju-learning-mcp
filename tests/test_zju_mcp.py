import asyncio
import base64
import fcntl
import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from zju_mcp.config import Settings, hash_passphrase, verify_passphrase
from zju_mcp.db import Database
from zju_mcp.materials import LARGE, Materials, classify, material_id, safe_path
from zju_mcp.sync import DEFAULT_CONFIG, run_sync
from zju_mcp.zju_bridge import ZjuBridge, local_time, urgency


def verifier(password):
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 1000)
    return f"pbkdf2_sha256$1000${salt.hex()}${key.hex()}"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("ZJU_"):
            monkeypatch.delenv(key)
    root = tmp_path / "courses"
    (root / "Circuits").mkdir(parents=True)
    monkeypatch.setenv("ZJU_COURSES_DIR", str(root))
    monkeypatch.setenv("ZJU_DATA_DIR", str(tmp_path / "data"))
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


def test_settings(settings, monkeypatch):
    assert settings.port == 8460 and settings.todo_cache_seconds == 600
    assert not settings.no_auth and not settings.sync_cmd and settings.sync_cwd is None
    monkeypatch.setenv("ZJU_MCP_NO_AUTH", "true")
    assert not Settings.from_env().no_auth
    monkeypatch.setenv("ZJU_MCP_NO_AUTH", "1")
    assert Settings.from_env().no_auth
    monkeypatch.setenv("ZJU_MCP_HOST", "0.0.0.0")
    with pytest.raises(ValueError):
        Settings.from_env()


def test_hash():
    password = secrets.token_urlsafe()
    encoded = verifier(password)
    assert verify_passphrase(password, encoded)
    assert not verify_passphrase(password + "x", encoded)
    for invalid in (
        "",
        None,
        "x",
        encoded[:-1],
        encoded + "x",
        encoded.replace("sha256", "sha1"),
        *(encoded.replace("$1000$", f"${n}$") for n in ("0", "10000001", "-1", "NaN")),
    ):
        assert not verify_passphrase(password, invalid)


def test_containment(settings, materials, tmp_path):
    root = settings.courses_dir
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    rel = "Circuits/link.txt"
    (root / rel).symlink_to(outside)
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    for path in ("../outside.txt", rel, "escape/outside.txt", "Circuits/../Circuits", str(outside)):
        with pytest.raises(ValueError):
            safe_path(root, path)
    assert materials.list_materials("Circuits")["materials"] == []
    (root / "Circuits/old.txt").write_text("original")
    mid = materials.list_materials("Circuits")["materials"][0]["material_id"]
    (root / "Circuits/old.txt").rename(root / "Circuits/moved.txt")
    (root / "Circuits/old.txt").symlink_to(outside)
    with pytest.raises(ValueError):
        materials.read_material(mid)
    with pytest.raises(ValueError):
        materials.read_material("../outside.txt")


def test_discovery_and_failures(materials, settings):
    root = settings.courses_dir
    for name in (".hidden", "Ignored", "Unlisted"):
        (root / name).mkdir()
    settings.sync_courses.write_text(json.dumps({"1": "Circuits", "2": "Ignored", "3": "Remote"}))
    settings.sync_config.write_text(json.dumps({"courses": [1, 2, 3], "ignore": ["2"]}))
    message = "[失敗] absent.pdf: HTTP 403 denied\n[失敗] slow.pdf: 500"
    settings.sync_status.write_text(json.dumps({"steps": [{"name": "sync", "message": message}]}))
    expected = {
        "轉錄/x.md": "transcript",
        "智雲PPT/x.pdf": "ppt",
        "HW1.doc": "homework",
        "习题.pptx": "homework",
        "报告.docx": "report",
        "slides.pdf": "lecture",
        "Project.zip": "archive",
        "video.mp4": "other",
    }
    for rel, kind in expected.items():
        path = root / "Circuits" / rel
        path.parent.mkdir(exist_ok=True)
        path.touch()
        assert classify(path) == kind
    courses = materials.list_courses()
    assert [(c["course"], c["local"]) for c in courses] == [("Circuits", True), ("Remote", False)]
    listing = materials.list_materials("Circuits")
    assert len(listing["materials"]) == 7
    assert listing["missing"] == [{"filename": "absent.pdf", "error": 403, "course_unknown": True}]
    assert len(materials.list_materials("Circuits", include_archives=True)["materials"]) == 8
    with pytest.raises(ValueError):
        materials.list_materials("Ignored")


def test_paging_and_search(materials, settings, db):
    path = settings.courses_dir / "Circuits/轉錄/lesson.md"
    path.parent.mkdir()
    path.write_text("a" * 3000 + "測試戴維寧等效電路 impedance" + " " * 3000 + "third")
    mid = material_id(path.relative_to(settings.courses_dir))
    first = materials.search_materials("戴維寧")
    assert db.fts and first["hits"][0]["material_id"] == mid
    assert first["hits"][0]["page"] == 2
    assert materials.search_materials("IMPEDANCE", "Circuits")["hits"][0]["page"] == 2
    assert not materials.search_materials('"%_')["hits"]
    page = materials.read_material(mid, 2, 2)
    assert page["total_pages"] == 3 and page["has_more"] and page["text"].startswith("測試")
    assert not materials.read_material(mid, 3, 9)["has_more"]
    short = materials.read_material(mid, max_chars=90)
    assert len(short["text"]) <= 90 and "截斷" in short["text"]
    with pytest.raises(ValueError):
        materials.read_material(mid, 4, 5)
    path.write_text("replacement")
    assert not materials.search_materials("impedance")["hits"]
    db.fts = False
    assert materials.search_materials("replace")["hits"]
    path.rename(path.with_name("renamed.txt"))
    assert materials.search_materials("replacement")["hits"][0]["material_id"] != mid


def test_index_budget_and_large(materials, settings):
    folder = settings.courses_dir / "Circuits"
    for i in range(3):
        (folder / f"{i}.txt").write_text("hello")
    with (folder / "big.pdf").open("wb") as handle:
        handle.truncate(LARGE + 1)
    assert materials.ensure_indexed(budget=1)["unindexed_count"] == 2
    report = materials.search_materials("big")
    assert report["skipped_large"] == [report["hits"][0]["material_id"]]
    assert report["hits"][0]["match"] == "filename"
    assert len(materials.search_materials("hello")["hits"]) == 3


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdftoppm", "pdfinfo", "pdftotext")), reason="Poppler")
def test_pdf_render_and_office_cache(settings, materials, monkeypatch):
    path = settings.courses_dir / "Circuits/scan.pdf"
    image = Image.new("RGB", (900, 500), "white")
    image.save(path, save_all=True, append_images=[image], resolution=72)
    hit = materials.search_materials("scan")["hits"][0]
    mid = hit["material_id"]
    assert hit["match"] == "filename"
    assert materials.read_material(mid)["total_pages"] == 2
    result = materials.render_material_pages(mid, [2, 1, 2], 150)
    assert [r[0] for r in result] == [2, 1]
    for _, data, mime in result:
        assert max(Image.open(io.BytesIO(data)).size) <= 1400 and mime == "image/jpeg"
    for bad in ([], [0], [3], [1, 2, 3, 4, 5], [True]):
        with pytest.raises(ValueError):
            materials.render_material_pages(mid, bad)
    office = path.with_name("deck.pptx")
    office.touch()
    calls = []

    def convert(args, timeout):
        assert args[0] == "soffice" and timeout == 90
        calls.append(args)
        shutil.copyfile(path, args[-2] + "/deck.pdf")

    monkeypatch.setattr("zju_mcp.materials._run", convert)
    cached = materials.convert_to_pdf(office)
    assert cached == materials.convert_to_pdf(office) and len(calls) == 1
    os.utime(office, (office.stat().st_mtime + 3,) * 2)
    assert materials.convert_to_pdf(office) != cached and len(calls) == 2


def test_deadlines(settings, db, monkeypatch):
    assert local_time("2026-12-26T15:59:00Z").isoformat() == "2026-12-26T23:59:00+08:00"
    assert [urgency(x) for x in (-1, 0, 48, 49, 168, 169)] == [
        "overdue",
        "urgent_48h",
        "urgent_48h",
        "soon_7d",
        "soon_7d",
        "later",
    ]
    calls = []
    now = datetime.now(UTC)
    items = [
        {
            "id": n,
            "end_time": (now + timedelta(hours=h)).isoformat(),
            "title": "task",
            "course_name": "Circuits",
            "private": "omit",
        }
        for n, h in enumerate((-2, 20, 75, 201, 600))
    ]

    def run(argv, **kwargs):
        calls.append((argv[2:], kwargs["timeout"]))
        assert kwargs["env"]["TZ"] == "Asia/Shanghai"
        if argv[2] == "courses":
            return subprocess.CompletedProcess(argv, 0, "12\tTerm\tCircuits\t")
        if argv[2] == "show":
            return subprocess.CompletedProcess(argv, 0, "2026-12-26T15:59:00Z\nAuthorization: omit")
        return subprocess.CompletedProcess(argv, 0, json.dumps(items))

    monkeypatch.setattr(subprocess, "run", run)
    bridge = ZjuBridge(settings, db)
    result = bridge.list_deadlines()
    assert [r["urgency"] for r in result] == ["overdue", "urgent_48h", "soon_7d", "later"]
    assert all(r["end_time"].endswith("+08:00") and "private" not in r for r in result)
    assert len(bridge.list_deadlines(1)) == 2 and len(calls) == 1
    bridge.list_deadlines(force=True)
    assert calls == [(["todo", "--json"], 30)] * 2
    detail = bridge.get_assignment_detail("123")
    assert "23:59" in detail and "omit" not in detail
    assert calls[-1] == (["show", "123", "--read"], 45)
    with settings.sync_lock.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert bridge.refresh_zju()["status"] == "busy"
    assert bridge.refresh_zju("Circuits")["status"] == "ok"
    assert calls[-3:] == [(["courses"], 60), (["sync", "12"], 300), (["todo", "--json"], 30)]
    for value in ("", "1x", "--help", "²", -1, "123\n"):
        with pytest.raises(ValueError):
            bridge.get_assignment_detail(value)
    with pytest.raises(ValueError):
        bridge.refresh_zju("--all")


def test_sync_failure_no_retry(settings, db, monkeypatch):
    calls = []

    def fail(argv, **kwargs):
        calls.append(argv[2])
        if argv[2] == "sync":
            raise subprocess.TimeoutExpired(argv, 300)
        return subprocess.CompletedProcess(argv, 0, "12\tTerm\tCircuits\t")

    monkeypatch.setattr(subprocess, "run", fail)
    assert ZjuBridge(settings, db).refresh_zju("Circuits") == {"status": "failed"}
    assert calls == ["courses", "sync"]


def test_events(db, monkeypatch):
    args = ("Circuits", "KCL", "delivered", "example")
    monkeypatch.setattr("zju_mcp.db.time.time", lambda: 100)
    event = db.log_learning_event(*args)
    monkeypatch.setattr("zju_mcp.db.time.time", lambda: 159)
    assert db.log_learning_event(*args)["id"] == event["id"]
    monkeypatch.setattr("zju_mcp.db.time.time", lambda: 160)
    assert not db.log_learning_event(*args)["deduplicated"]
    db.log_learning_event("Circuits", "KCL", "weakness", weakness="signs")
    db.log_learning_event("Other", "A", "engaged")
    state = db.get_learning_state("Circuits", 1)
    assert state["counts"] == {"delivered": 2, "weakness": 1}
    assert len(state["recent"]) == 1 and state["recent"][0]["weakness"] == "signs"
    for invalid in (("", "x", "verified"), ("A", " ", "verified"), ("A", "B", "mastered")):
        with pytest.raises(ValueError):
            db.log_learning_event(*invalid)
    with pytest.raises(ValueError):
        db.log_learning_event(*args, material_ids=["../bad"])
    with db.connect() as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE learning_events SET status='bad'")


@pytest.fixture
def web(settings):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    from zju_mcp.server import create_app

    password = secrets.token_urlsafe()
    settings.passphrase_hash_file.write_text(verifier(password))
    with TestClient(create_app(settings), base_url=settings.public_url, follow_redirects=False) as client:
        yield client, password


CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def authorize(client, settings, method="none"):
    resp = client.post(
        "/register",
        json={
            "client_name": "<demo>",
            "redirect_uris": [CALLBACK],
            "scope": "study",
            "token_endpoint_auth_method": method,
        },
    )
    assert resp.status_code == 201, resp.status_code
    credentials = {k: v for k, v in resp.json().items() if k in ("client_id", "client_secret") and v}
    verifier_text = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier_text.encode()).digest()).decode().rstrip("=")
    params = {
        "client_id": credentials["client_id"],
        "response_type": "code",
        "scope": "study",
        "redirect_uri": CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": settings.public_url + "/mcp",
        "state": "roundtrip",
    }
    resp = client.get("/authorize", params=params)
    assert resp.is_redirect
    location = resp.headers["location"]
    assert location.startswith(settings.public_url + "/login?req=")
    page = client.get(location)
    assert page.status_code == 200 and "&lt;demo&gt;" in page.text and "study" in page.text
    assert "<script" not in page.text and page.headers["cache-control"] == "no-store"
    return credentials, verifier_text, parse_qs(urlsplit(location).query)["req"][0]


def test_routes_and_registration(web):
    client, _ = web
    assert client.get("/healthz").json() == {"ok": True, "service": "zju-mcp"}
    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"].endswith("/register")
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert client.post("/mcp", json={}).status_code == 401
    for uri in (
        "https://claude.ai.evil.invalid/api/mcp/auth_callback",
        CALLBACK + "evil",
        CALLBACK + "#fragment",
        "http://localhost.evil.invalid",
        "https://bad.invalid",
        "http://localhost@127.0.0.1",
        "https://gemini.google.com/*",
        "javascript:alert(1)",
        "https://claude.ai:999/api/mcp/auth_callback",
        "http://127.0.0.1:8000/cb?state=x",
    ):
        response = client.post("/register", json={"redirect_uris": [CALLBACK, uri]})
        assert response.status_code == 400, uri
    for uri in (
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "http://localhost:9999/callback",
        "https://gemini.google.com/cb",
        "https://oauth-redirect.googleusercontent.com/r/example",
    ):
        assert client.post("/register", json={"redirect_uris": [uri]}).status_code == 201


def test_rate_limit(web, settings, db):
    client, password = web
    _, _, req = authorize(client, settings)
    for _ in range(5):
        assert client.post("/login", data={"req": req, "passphrase": "wrong"}).status_code == 403
    valid = {"req": req, "passphrase": password}
    assert client.post("/login", data=valid).status_code == 429
    with db.connect(write=True) as con:
        con.execute("UPDATE auth_failures SET ts=ts-901")
    assert client.post("/login", data=valid, headers={"Origin": "https://evil.invalid"}).status_code == 403
    assert client.post("/login", data=valid).is_redirect


@pytest.mark.parametrize("method", ["none", "client_secret_post"])
def test_oauth_pkce_rotation_reopen(web, settings, method):
    from starlette.testclient import TestClient

    from zju_mcp.oauth import Provider
    from zju_mcp.server import create_app

    client, password = web
    credentials, proof, req = authorize(client, settings, method)
    login = {"req": req, "passphrase": password}
    response = client.post("/login", data=login)
    assert response.status_code == 303
    assert client.post("/login", data=login).status_code == 400
    callback = response.headers["location"]
    assert callback.startswith(CALLBACK + "?")
    params = parse_qs(urlsplit(callback).query)
    assert params["state"] == ["roundtrip"]
    code = params["code"][0]
    form = dict(
        credentials, grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=proof
    )
    assert client.post("/token", data=dict(form, code_verifier="x" * 64)).status_code == 400
    response = client.post("/token", data=form)
    assert response.status_code == 200
    tokens = response.json()
    assert client.post("/token", data=form).status_code == 400
    access, refresh = tokens["access_token"], tokens["refresh_token"]
    provider = Provider(settings, Database(settings.db))
    loaded = asyncio.run(provider.load_access_token(access))
    assert loaded.client_id == credentials["client_id"] and loaded.scopes == ["study"]
    assert loaded.resource == settings.public_url + "/mcp" and loaded.expires_at
    with provider.db.connect() as con:
        dump = "\n".join(con.iterdump())
        for raw in [code, access, refresh, req, password, credentials.get("client_secret")]:
            assert not raw or raw not in dump

    with TestClient(create_app(settings), base_url=settings.public_url) as reopened:
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        headers = {"Authorization": "Bearer " + access, "Accept": "application/json, text/event-stream"}
        tools = reopened.post("/mcp", json=rpc, headers=headers)
        assert tools.status_code == 200 and "list_courses" in tools.text
        data = dict(credentials, grant_type="refresh_token", refresh_token=refresh)
        assert reopened.post("/token", data=dict(data, scope="extra")).status_code == 400
        rotated = reopened.post("/token", data=data).json()
        assert rotated["refresh_token"] != refresh and rotated["access_token"] != access
        assert reopened.post("/token", data=data).status_code == 400
        assert asyncio.run(provider.load_access_token(access)) is None
        fresh = asyncio.run(provider.load_access_token(rotated["access_token"]))
        assert fresh.resource == loaded.resource and fresh.scopes == loaded.scopes
        revoke = dict(credentials, token=rotated["refresh_token"], token_type_hint="refresh_token")
        assert reopened.post("/revoke", data=revoke).status_code == 200
        assert asyncio.run(provider.load_access_token(fresh.token)) is None
        assert (
            reopened.post("/token", data=dict(data, refresh_token=rotated["refresh_token"])).status_code == 400
        )


def test_expired_pending(web, settings, db):
    client, password = web
    _, _, req = authorize(client, settings)
    with db.connect(write=True) as con:
        con.execute("UPDATE oauth_pending_auth SET expires_at=0")
    assert client.post("/login", data={"req": req, "passphrase": password}).status_code == 400


def test_tool_registry_and_images(settings):
    pytest.importorskip("mcp")
    from zju_mcp.server import create_server

    server = create_server(settings)
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == {
        "list_courses",
        "list_deadlines",
        "get_assignment_detail",
        "fetch_assignment_link",
        "list_materials",
        "search_materials",
        "read_material",
        "render_material_pages",
        "get_learning_state",
        "log_learning_event",
        "import_learning_history",
        "refresh_zju",
        "get_learner_profile",
        "set_learner_preference",
        "start_problem_session",
        "get_active_session",
        "record_step",
        "set_phase",
        "grade_written_solution",
        "suggest_transfer_problem",
        "finish_session",
        "get_prerequisites",
    }
    if not all(shutil.which(x) for x in ("pdftoppm", "pdfinfo")):
        pytest.skip("Poppler")
    path = settings.courses_dir / "Circuits/page.pdf"
    Image.new("RGB", (40, 40)).save(path)
    result = asyncio.run(server.call_tool("list_materials", {"course": "Circuits"}))
    mid = json.loads(result[0].text)["materials"][0]["material_id"]
    items = asyncio.run(server.call_tool("render_material_pages", {"material_id": mid, "pages": [1]}))
    assert items[0].type == "text" and items[1].mimeType == "image/jpeg"


def test_cli(settings, monkeypatch, capsys):
    from zju_mcp.cli import main

    (settings.courses_dir / "Circuits/sample.txt").write_text("test")
    for command, key in (("index", "indexed"), ("stats", "material_fts")):
        monkeypatch.setattr(sys, "argv", ["cli", command])
        main()
        assert json.loads(capsys.readouterr().out)[key] == 1


def test_fallback_db(settings, monkeypatch):
    original = sqlite3.connect

    class WithoutFTS(sqlite3.Connection):
        def execute(self, sql, *args):
            if "USING fts5" in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: original(*a, **kw, factory=WithoutFTS))
    db = Database(settings.db)
    assert not db.fts
    (settings.courses_dir / "Circuits/lesson.txt").write_text("10% gain")
    materials = Materials(settings, db)
    assert materials.search_materials("10%")["hits"][0]["page"] == 1
    assert not materials.search_materials("10_")["hits"]


@pytest.mark.skipif(not all(shutil.which(x) for x in ("ps2pdf", "pdftotext")), reason="Ghostscript and Poppler")
def test_pdf_text_pages(settings, materials):
    path = settings.courses_dir / "Circuits/lesson.pdf"
    source = b"""%!PS
/Helvetica findfont 18 scalefont setfont
72 720 moveto (voltage) show showpage
72 720 moveto (resistance) show showpage
"""
    subprocess.run(["ps2pdf", "-", str(path)], input=source, check=True, cwd=settings.data_dir)
    hit = materials.search_materials("resistance")["hits"][0]
    assert hit["page"] == 2
    page = materials.read_material(hit["material_id"], 1, 1)
    assert "voltage" in page["text"] and "resistance" not in page["text"]
    assert page["total_pages"] == 2 and page["has_more"]


def test_failed_index_does_not_starve(settings, materials, monkeypatch):
    def fail(*args):
        raise ValueError("cannot open")

    monkeypatch.setattr("zju_mcp.materials.pdf_text", fail)
    (settings.courses_dir / "Circuits/bad.pdf").touch()
    (settings.courses_dir / "Circuits/good.txt").write_text("ok")
    assert materials.ensure_indexed(budget=1)["failed"]
    assert materials.ensure_indexed(budget=1)["indexed"] == 1


def test_no_auth_loopback(settings, monkeypatch):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    from zju_mcp.server import create_app

    monkeypatch.setenv("ZJU_MCP_NO_AUTH", "1")
    with TestClient(create_app(), base_url="http://127.0.0.1:8460") as client:
        headers = {"Accept": "application/json, text/event-stream"}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert client.post("/mcp", headers=headers, json=body).status_code == 200
        assert client.post("/mcp", headers=dict(headers, Host="evil.invalid"), json=body).status_code == 421
        assert client.get("/login").status_code == 404


def test_atomic_exchange_and_expiry(web, settings, db):
    from concurrent.futures import ThreadPoolExecutor

    from mcp.server.auth.provider import TokenError

    from zju_mcp.oauth import Provider

    client, password = web
    creds, _, req = authorize(client, settings)
    response = client.post("/login", data={"req": req, "passphrase": password})
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    provider = Provider(settings, db)
    info = asyncio.run(provider.get_client(creds["client_id"]))
    grant = asyncio.run(provider.load_authorization_code(info, code))

    def exchange(_):
        try:
            return asyncio.run(provider.exchange_authorization_code(info, grant))
        except TokenError:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = [x for x in pool.map(exchange, range(2)) if x]
    assert len(results) == 1
    tokens = results[0]
    with db.connect(write=True) as con:
        con.execute("UPDATE oauth_tokens SET expires_at=0")
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(info, tokens.refresh_token)) is None


def test_portable_defaults(settings, monkeypatch):
    for key in ("ZJU_COURSES_DIR", "ZJU_DATA_DIR", "ZJU_CLI"):
        monkeypatch.delenv(key)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    cfg = Settings.from_env()
    assert cfg.public_url == "http://127.0.0.1:8460"
    assert cfg.data_dir == Path("data") and cfg.courses_dir == Path("courses")
    assert cfg.cli == Path("vendor/zju-learning-cli/zju.py")
    assert cfg.python == Path(sys.executable)
    assert cfg.lang == "zh-CN" and cfg.sync_interval_seconds == 7200
    assert cfg.allowed_hosts == ("127.0.0.1:8460", "127.0.0.1", "127.0.0.1:*", "localhost:*")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/zju")
    monkeypatch.setenv("ZJU_SYNC_INTERVAL_SECONDS", "10")
    monkeypatch.setenv("ZJU_MCP_PUBLIC_URL", "https://mcp.example.com:9443/")
    cfg = Settings.from_env()
    assert cfg.cli == Path("/usr/bin/zju") and cfg.sync_interval_seconds == 300
    assert cfg.allowed_hosts == ("mcp.example.com:9443", "mcp.example.com", "127.0.0.1:*", "localhost:*")
    monkeypatch.setenv("ZJU_ALLOWED_HOSTS", "mcp.example.com, localhost:*")
    assert Settings.from_env().allowed_hosts == ("mcp.example.com", "localhost:*")
    monkeypatch.setenv("ZJU_MCP_PUBLIC_URL", "http://mcp.example.com")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.delenv("ZJU_MCP_PUBLIC_URL")
    monkeypatch.setenv("ZJU_MCP_LANG", "unsupported")
    with pytest.raises(ValueError):
        Settings.from_env()


def test_hash_cli_and_init(settings, monkeypatch, capsys):
    from zju_mcp.cli import main

    monkeypatch.delenv("ZJU_DATA_DIR")
    monkeypatch.delenv("ZJU_COURSES_DIR")
    monkeypatch.chdir(settings.data_dir)
    cfg = Settings.from_env()
    main(["init"])
    assert cfg.courses_dir.is_dir() and json.loads(cfg.sync_config.read_text()) == DEFAULT_CONFIG
    cfg.sync_config.write_text("{}")
    main(["init"])
    assert cfg.sync_config.read_text() == "{}"
    password = secrets.token_urlsafe()
    encoded = hash_passphrase(password)
    assert encoded.startswith("pbkdf2_sha256$600000$") and verify_passphrase(password, encoded)
    assert not verify_passphrase(password + "!", encoded)
    cfg.passphrase_hash_file.touch(mode=0o644)
    monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
    main(["hash", "--stdin", "--write"])
    assert capsys.readouterr().out == ""
    assert cfg.passphrase_hash_file.stat().st_mode & 0o777 == 0o600
    assert verify_passphrase(password, cfg.passphrase_hash_file.read_text())
    answers = iter([password, password])
    monkeypatch.setattr("zju_mcp.cli.getpass", lambda _: next(answers))
    main(["hash"])
    assert verify_passphrase(password, capsys.readouterr().out.strip())


@pytest.mark.parametrize("lang, label", [("zh-CN", "访问口令"), ("zh-TW", "通行密語"), ("en", "Passphrase")])
def test_consent_and_null_origin(settings, monkeypatch, lang, label):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    from zju_mcp.server import create_app

    monkeypatch.setenv("ZJU_MCP_LANG", lang)
    monkeypatch.setenv("ZJU_MCP_PUBLIC_URL", "https://mcp.example.com")
    cfg = Settings.from_env()
    password = secrets.token_urlsafe()
    cfg.passphrase_hash_file.write_text(verifier(password))
    with TestClient(create_app(cfg), base_url=cfg.public_url, follow_redirects=False) as client:
        _, _, req = authorize(client, cfg)
        page = client.get("/login", params={"req": req})
        assert f'lang="{lang}"' in page.text and label in page.text
        assert page.headers["referrer-policy"] == "same-origin"
        assert "default-src 'none'" in page.headers["content-security-policy"]
        data = {"req": req, "passphrase": password}
        for site, code in (("cross-site", 403), ("same-site", 403), ("same-origin", 303)):
            headers = {"Origin": "null", "Sec-Fetch-Site": site}
            assert client.post("/login", data=data, headers=headers).status_code == code


@pytest.fixture
def fake(settings, monkeypatch):
    calls = settings.data_dir / "calls"
    monkeypatch.setenv("CALLS", str(calls))
    settings.cli.write_text(r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(os.environ["CALLS"], "a") as f:
    print(json.dumps(sys.argv[1:]), file=f)
cmd = sys.argv[1]
if cmd == "courses":
    print("10\tTerm\tCircuits\t")
    print("20\tTerm\tCircuits Lab\tTeacher")
    print("30\tTerm\tOther\tTeacher")
elif cmd == "sync":
    root = Path(os.environ["ZJU_OUT"]) / "Circuits"
    root.mkdir(exist_ok=True)
    (root / "sample.txt").write_text("test")
    if os.environ.get("FAIL"):
        print("[失敗] absent.pdf: HTTP 403 " + os.environ["FAIL"], file=sys.stderr)
        sys.exit(2)
elif cmd == "todo":
    print("[]")
elif cmd == "show":
    print("details")
''')
    return lambda: [json.loads(line) for line in calls.read_text().splitlines()]


def test_sync_filters_and_index(settings, db, fake):
    settings.sync_config.write_text(json.dumps({"courses": ["Circ"], "ignore": ["Lab"]}))
    assert run_sync(settings, db, days=5)["status"] == "ok"
    assert fake() == [["courses"], ["sync", "10"], ["transcript", "--days", "5"], ["ppt", "--days", "5"]]
    assert json.loads(settings.sync_courses.read_text()) == {
        "10": "Circuits", "20": "Circuits Lab", "30": "Other",
    }
    report = json.loads(settings.sync_status.read_text())
    assert report["ok"] and report["started_at"] <= report["finished_at"]
    assert report["steps"][1] == {"name": "sync", "ok": True, "message": ""}
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM material_fts").fetchone()[0] == 1
    assert run_sync(settings, db, course="Circuits Lab")["status"] == "course_not_found"
    assert fake()[4:] == [["courses"]]


def test_sync_binary_and_flags(settings, db, fake, monkeypatch):
    from zju_mcp.cli import main

    binary = settings.cli.with_name("zju")
    settings.cli.rename(binary)
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("ZJU_CLI", "zju")
    cfg = Settings.from_env()
    main(["sync", "--no-ppt", "--no-transcript", "--no-index"])
    assert fake() == [["courses"], ["sync", "10"], ["sync", "20"], ["sync", "30"]]
    bridge = ZjuBridge(cfg, db)
    assert bridge.refresh_zju("Circuits")["todo_count"] == 0
    assert bridge.get_assignment_detail("1").strip() == "details"
    assert fake()[4:] == [["courses"], ["sync", "10"], ["todo", "--json"], ["show", "1", "--read"]]


def test_sync_status_403_and_lock(settings, db, fake, monkeypatch):
    secret = secrets.token_urlsafe()
    monkeypatch.setenv("FAIL", secret)
    assert run_sync(settings, db, course="10") == {"status": "failed"}
    report = settings.sync_status.read_text()
    assert secret not in report and not json.loads(report)["ok"]
    materials = Materials(settings, db)
    assert materials.list_materials("Circuits")["missing"] == [{"filename": "absent.pdf", "error": 403}]
    assert not materials.list_materials("Other")["missing"]
    with settings.sync_lock.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run_sync(settings, db) == {"status": "busy"}
    assert fake() == [["courses"], ["sync", "10"]] and settings.sync_status.read_text() == report


def test_sync_missing_cli_and_login(settings, db):
    missing = replace(settings, cli=settings.data_dir / "missing")
    assert run_sync(missing, db) == {"status": "missing_cli"}
    assert run_sync(settings, db) == {"status": "courses_failed"}
    assert "login" in settings.sync_status.read_text()


def test_sync_custom_override(settings, db, fake):
    cfg = replace(settings, sync_cmd=(sys.executable, str(settings.cli)), sync_cwd=settings.data_dir)
    assert ZjuBridge(cfg, db).refresh_zju("Other")["status"] == "ok"
    assert fake() == [["--course", "Other"], ["todo", "--json"]]


@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM"])
def test_sync_loop_sleeps_and_stops(settings, sig):
    import signal

    with subprocess.Popen(
        [sys.executable, "-m", "zju_mcp.cli", "sync-loop"], stdout=subprocess.PIPE, text=True
    ) as proc:
        try:
            import select

            assert select.select([proc.stdout], [], [], 10)[0]
            assert proc.stdout.readline().strip() == "sync: courses_failed"
            assert proc.poll() is None
            proc.send_signal(getattr(signal, sig))
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


def test_list_materials_date_filter_and_index_totals(materials, settings):
    tdir = settings.courses_dir / "Circuits/轉錄"
    tdir.mkdir(parents=True)
    (tdir / "2026-12-01第1-2节.txt").write_text("older lecture impedance")
    (tdir / "2026-12-18第1-2节.txt").write_text("latest lecture bode plot")
    res = materials.list_materials(course="", since="2026-12-10", until="2026-12-20")
    assert [m["filename"] for m in res["materials"]] == ["2026-12-18第1-2节.txt"]
    assert res["materials"][0]["date"] == "2026-12-18"
    assert res["materials"][0]["date_source"] == "filename"
    assert res["materials"][0]["course"] == "Circuits"
    first = materials.search_materials("bode")
    assert first["indexed_total"] == 2 and first["indexed_pages"] >= 2 and first["newly_indexed"] == 2
    second = materials.search_materials("bode")
    assert second["newly_indexed"] == 0 and second["indexed_total"] == 2 and second["indexed_pages"] >= 2


def test_asr_warning_detection():
    from zju_mcp.materials import detect_asr_warning

    garbled = "\n".join(
        f"[00:0{i}:00] the we discussed 匪人给你的 this thing and" for i in range(15)
    )
    assert detect_asr_warning(garbled)
    normal = "\n".join(f"[00:0{i}:00] 今天我们讲解共射放大电路的频率响应和截止频率" for i in range(15))
    assert detect_asr_warning(normal) is None


def test_ext_fetch_html_and_problem_slice(settings, db, monkeypatch):
    from zju_mcp import ext_fetch

    sample_html = """
    <html><head><title>Freq Bank</title></head><body>
    <nav>Skip menu</nav>
    <main>
      <p><strong><code>CH10-KP1-01</code></strong>: First problem <img src="/bank/a.png"></p>
      <p><strong><code>CH10-KP1-06</code></strong>: Gain <mjx-container><svg><path d="M0 0"/></svg></mjx-container></p>
      <blockquote>10 10</blockquote>
      <p><strong><code>CH10-KP3-01</code></strong>: Circuit <img src="./b.png"></p>
    </main>
    </body></html>
    """
    title, text, images = ext_fetch.html_to_markdown(sample_html, "https://example.github.io/bank/freq.html")
    assert title == "Freq Bank" and "Skip menu" not in text and "<svg" not in text
    assert images == ["https://example.github.io/bank/a.png", "https://example.github.io/bank/b.png"]
    sliced, simgs = ext_fetch.slice_by_problem_ids(text, ["CH10-KP1-06", "CH10-KP3-01"])
    assert "CH10-KP1-01" not in sliced and "CH10-KP1-06" in sliced and "CH10-KP3-01" in sliced
    assert simgs == ["https://example.github.io/bank/b.png"]
    with pytest.raises(ValueError):
        ext_fetch.validate_public_url("https://127.0.0.1/secret")
    with pytest.raises(ValueError):
        ext_fetch.validate_public_url("http://example.com/")
    bridge = ZjuBridge(settings, db)
    with pytest.raises(ValueError):
        bridge.fetch_assignment_link("https://example.github.io/bank/freq.html")
    db.allow_ext_urls(["https://example.github.io/bank/freq.html"])
    buf = io.BytesIO()
    Image.new("RGBA", (20, 20), (0, 0, 0, 0)).save(buf, "PNG")
    jpeg, mime = ext_fetch.to_jpeg(buf.getvalue())
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(jpeg)) as out:
        assert out.getpixel((10, 10))[0] > 240  # Transparent background flattened to white.
    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_page", lambda *_: (title, text, images))
    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_image", lambda *a, **kw: (jpeg, "image/jpeg"))
    res_text, res_imgs = bridge.fetch_assignment_link(
        "https://example.github.io/bank/freq.html", problem_ids=["CH10-KP3-01"]
    )
    assert "CH10-KP3-01" in res_text and len(res_imgs) == 1


def test_handover_import_idempotent(db, settings):
    from zju_mcp.cli import main
    from zju_mcp.handover import parse_handover

    md = """
    # 交接
    ## 射频电路与系统
    - 已學：第 1 課射頻定義
    - 易錯：開路線沿線旋轉與電抗正負；SWR 公式
    - 已驗證：Smith Chart 基礎換算
    """
    events = parse_handover(md)
    assert len(events) == 4
    first = db.import_learning_events(events)
    second = db.import_learning_events(events)
    assert first["imported"] == 4 and first["skipped_duplicates"] == 0
    assert second["imported"] == 0 and second["skipped_duplicates"] == 4
    state = db.get_learning_state("射频电路与系统")
    assert state["counts"]["weakness"] == 2 and state["counts"]["verified"] == 1
    hf = settings.data_dir / "handover.json"
    hf.write_text(json.dumps([{"course": "Circuits", "topic": "Bode", "status": "delivered"}]))
    main(["import-handover", str(hf)])
    assert db.get_learning_state("Circuits")["counts"]["delivered"] == 1


def test_assignment_detail_with_images_preserves_query_and_registers_links(settings, db, monkeypatch):
    raw = (
        "[作業] HW5\n"
        "[圖 https://courses.zju.edu.cn/api/uploads/4313822/in-rich-content?created_at=2021-10-24T13:18:19Z]\n"
        "https://bc0403.github.io/EC2024/freq.html\n"
    )
    bridge = ZjuBridge(settings, db)
    seen = []
    monkeypatch.setattr(bridge, "_run", lambda *a, **kw: raw)

    def fake_img(cache, url, use_zju_cookies=False, allowed_hosts=None):
        seen.append((url, use_zju_cookies, allowed_hosts))
        return b"jpg", "image/jpeg"

    monkeypatch.setattr("zju_mcp.zju_bridge.fetch_cached_image", fake_img)
    text, imgs = bridge.get_assignment_detail_with_images("1159402")
    assert "created_at=" not in text and len(imgs) == 1
    assert seen[0][0].endswith("?created_at=2021-10-24T13:18:19Z")
    assert seen[0][1] is True and "courses.zju.edu.cn" in seen[0][2]
    assert db.is_ext_url_allowed("https://bc0403.github.io/EC2024/freq.html")
