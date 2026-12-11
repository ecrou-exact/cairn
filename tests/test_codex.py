"""Codex launch, terminal input and session tracking through Cairn's pages and API."""

import sys
import time
import uuid

import pytest

from app.core.db_class.claude import ClaudeSession
from app.core.extensions import db
from app.features.claude import terminal_core

# A stand-in for the local CLI. The prompt still goes through the real PTY and argv.
FAKE = """
import os, sys
print('READY', os.getcwd(), repr(sys.argv[1:]), bool(os.environ.get('CODEX_THREAD_ID')), flush=True)
print('GOT', input(), flush=True)
"""


@pytest.fixture
def fake_codex(monkeypatch):
    monkeypatch.setattr(terminal_core, "_codex_command", lambda: [sys.executable, "-c", FAKE])
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")


def _wait_for(check):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    pytest.fail("Timed out waiting for the Codex terminal")


def _add_work(client, folder):
    project = client.post("/api/projects", json={"name": "Parser", "local_path": str(folder)}).json["project"]
    task = client.post(
        "/api/tasks",
        json={
            "project_id": project["id"],
            "title": "Handle empty files",
            "description_md": "Keep the header.",
        },
    ).json["task"]
    return project, task


def test_codex_launch_and_track_sessions(signed_in, tmp_path, fake_codex):
    project, task = _add_work(signed_in, tmp_path)
    project_page = f"/projects/{project['slug']}?tab=codex"
    task_page = f"/tasks/{task['id']}?tab=codex"
    assert b"Open Codex in this project" in signed_in.get(project_page).data
    assert b"Open Codex on this task" in signed_in.get(task_page).data

    project_start = signed_in.post(
        "/codex/sessions", data={"project_id": project["id"], "next": project_page}
    )
    project_url = project_start.headers["Location"]
    assert project_url.startswith("/codex/sessions/")
    assert b'aria-label="Codex terminal"' in signed_in.get(project_url).data

    task_start = signed_in.post("/api/codex/sessions", json={"task_id": task["id"]})
    assert task_start.status_code == 201
    session = task_start.json["session"]
    sid, url = session["id"], session["url"]
    assert session["kind"] == "codex" and session["cli_session_id"] is None
    assert session["project"]["id"] == project["id"] and session["task"]["id"] == task["id"]

    def ready_output():
        response = signed_in.get(f"/claude/sessions/{sid}/stream?after=0")
        assert response.mimetype == "text/event-stream"
        return response.data if b"READY" in response.data else None

    output = _wait_for(ready_output)
    assert b"Handle empty files" in output and b"Keep the header." in output
    assert b"False" in output  # the launching Codex's thread id is not inherited
    assert url.encode() in signed_in.get(project_page).data
    assert url.encode() in signed_in.get(task_page).data
    assert project_url.encode() not in signed_in.get(task_page).data
    assert url.encode() in signed_in.get("/codex?q=empty&status=running").data
    assert signed_in.get("/api/claude/sessions").json["sessions"] == []

    session_api = f"/api/claude/sessions/{sid}"
    assert signed_in.post(f"{session_api}/input", json={"data": "hello\r"}).status_code == 200
    _wait_for(lambda: signed_in.get("/api/codex/sessions?status=ended").json["sessions"])
    assert b"This Codex session has ended" in signed_in.get(url).data

    project_sid = project_url.rsplit("/", 1)[-1]
    assert signed_in.post(f"/api/claude/sessions/{project_sid}/stop").status_code == 200
    _wait_for(lambda: signed_in.get("/api/codex/sessions?status=ended").json["total"] == 2)


def test_codex_reports_missing_cli_and_invalid_targets(signed_in, tmp_path, monkeypatch):
    project, task = _add_work(signed_in, tmp_path)
    project_page = f"/projects/{project['slug']}?tab=codex"
    monkeypatch.setattr(terminal_core.shutil, "which", lambda program: None)

    invalid = signed_in.post("/api/codex/sessions", json={"project_id": project["id"], "task_id": task["id"]})
    assert invalid.status_code == 422
    response = signed_in.post("/codex/sessions", data={"project_id": project["id"], "next": project_page})
    assert response.headers["Location"] == project_page
    assert b"Codex CLI was not found" in signed_in.get(project_page).data
    assert signed_in.get("/api/codex/sessions").json["total"] == 0


def test_codex_history_recovers_a_session_after_restart(app, signed_in, tmp_path):
    with app.app_context():
        session = ClaudeSession(
            kind="codex", cli_session_id=uuid.uuid4(), cwd=str(tmp_path), title="Interrupted by restart"
        )
        db.session.add(session)
        db.session.commit()
        sid = session.id

    history = signed_in.get("/api/codex/sessions?status=ended").json["sessions"]
    assert [row["id"] for row in history] == [str(sid)]
    assert history[0]["end_reason"] == "Cairn was restarted while it ran"
