"""Codex and Ollama conversations in the AI dashboard."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime

import pytest

from app.core.db_class.claude import ClaudeSession
from app.core.extensions import db
from app.features.claude import codex_history, conversation_view, terminal_core
from app.features.tasks import tasks_core
from tests.test_codex import _add_work


@pytest.fixture
def history(app, tmp_path):
    root = codex_history.home()
    rollouts = root / "sessions"
    rollouts.mkdir(parents=True)
    state = root / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as connection, connection:
        connection.execute(
            "CREATE TABLE threads (id TEXT, cwd TEXT, rollout_path TEXT, source TEXT, "
            "model_provider TEXT, model TEXT, title TEXT, name TEXT, tokens_used INTEGER, "
            "created_at INTEGER, updated_at INTEGER, archived INTEGER)"
        )

    def save(kind="codex", name="Saved conversation", cwd=tmp_path, model_provider=None):
        key = uuid.uuid4()
        now = int(time.time())
        path = rollouts / f"rollout-{key}.jsonl"
        payload = {
            "type": "token_count",
            "info": {
                "last_token_usage": {"total_tokens": 2_500},
                "total_token_usage": {"total_tokens": 15_060},
                "model_context_window": 10_000,
            },
            "rate_limits": {
                "limit_id": "codex",
                "primary": {"used_percent": 30, "window_minutes": 300, "resets_at": now + 600},
            },
        }
        stamp = datetime.now(UTC).isoformat()
        path.write_text(
            json.dumps({"type": "event_msg", "payload": payload, "timestamp": stamp}) + "\n{",
            encoding="utf-8",
        )
        with closing(sqlite3.connect(state)) as connection, connection:
            connection.execute(
                "INSERT INTO threads VALUES (?, ?, ?, 'cli', ?, ?, ?, ?, 15060, ?, ?, 0)",
                (
                    str(key),
                    str(cwd),
                    str(path),
                    model_provider or ("cairn_ollama" if kind == "ollama" else "openai"),
                    "qwen3.5:0.8b" if kind == "ollama" else "gpt-5.4",
                    name,
                    name,
                    now,
                    now,
                ),
            )
        return key

    return save


def test_usage_and_outside_sessions_share_dashboard(signed_in, history, monkeypatch, tmp_path):
    open_codex = history(name="External Codex")
    open_ollama = history(kind="ollama", name="External Ollama")
    finished = history(kind="ollama", name="Saved Ollama")
    monkeypatch.setattr(
        codex_history,
        "writers",
        lambda: [
            codex_history.Writer(
                1234, str(tmp_path), time.time(), frozenset({open_codex, open_ollama}), "codex"
            )
        ],
    )
    monkeypatch.setattr(codex_history, "location", lambda _: "a terminal")

    response = signed_in.get("/api/agents/activity")
    assert response.status_code == 200
    outside = {item["cli_session_id"]: item for item in response.json["outside"] if item["kind"] != "claude"}
    assert outside[str(open_codex)]["usage"]["rate_limits"][0]["left"] == 70
    ollama_usage = outside[str(open_ollama)]["usage"]
    assert ollama_usage["context_tokens"] == 2_500 and ollama_usage["percent"] == 25
    assert ollama_usage["total_tokens"] == 15_060 and ollama_usage["rate_limits"] == []
    assert [item["cli_session_id"] for item in response.json["saved"]] == [str(finished)]
    assert response.json["codex_limits"][0]["label"] == "5h"

    page = signed_in.get("/agents").data
    for label in (
        b"Running outside Cairn",
        b"External Codex",
        b"External Ollama",
        b"Recent local conversations",
        b"Saved Ollama",
        b"15,060 tokens total",
        b"70% left",
    ):
        assert label in page
    assert (
        signed_in.post(
            "/api/agents/resume", json={"cli_session_id": str(open_codex), "provider": "codex"}
        ).status_code
        == 409
    )


@pytest.mark.parametrize(
    ("kind", "model_provider"),
    [("codex", "openai"), ("ollama", "cairn_ollama"), ("ollama", "ollama-launch"), ("ollama", "ollama")],
)
def test_resume_preserves_native_conversation_and_task(
    app, signed_in, history, monkeypatch, tmp_path, kind, model_provider
):
    _, task = _add_work(signed_in, tmp_path)
    key = history(kind=kind, name="Linked conversation", model_provider=model_provider)
    other = history(kind=kind, name="Different conversation in the same folder")
    with app.app_context():
        task_row = tasks_core.get_task(uuid.UUID(task["id"]))
        original = ClaudeSession(
            cli_session_id=key,
            kind=kind,
            cwd=str(tmp_path),
            task_id=task_row.id,
            project_id=task_row.project_id,
            status="ended",
            title="Original",
        )
        db.session.add(original)
        db.session.commit()

    commands = []
    real_spawn = terminal_core.Pty.spawn

    def spawn(argv, **kwargs):
        commands.append((argv, kwargs["cwd"], kwargs["env"]))
        return real_spawn(argv, **kwargs)

    monkeypatch.setattr(terminal_core.Pty, "spawn", spawn)
    monkeypatch.setattr(terminal_core, "_codex_command", lambda: [sys.executable, "-c", "input()"])
    monkeypatch.setattr(codex_history, "writers", list)
    chosen = {"cli_session_id": str(key), "provider": kind}
    for _ in range(2):
        resumed = signed_in.post("/api/agents/resume", json=chosen)
        assert resumed.status_code == 201
        assert resumed.json["session"]["task"]["id"] == task["id"]
        assert resumed.json["session"]["cli_session_id"] == str(key)
    ((argv, cwd, env),) = commands
    assert cwd == str(tmp_path) and argv[3:5] == ["resume", "--no-daemon"]
    assert argv[-1] == str(key) and str(other) not in argv
    assert f'model_provider="{model_provider}"' in argv
    assert argv[argv.index("--model") + 1] == ("qwen3.5:0.8b" if kind == "ollama" else "gpt-5.4")
    if model_provider == "ollama":
        assert env["CODEX_OSS_BASE_URL"] == "http://127.0.0.1:11434/v1/"
    if model_provider == "ollama-launch":
        assert any(item.startswith("model_providers.ollama-launch=") for item in argv)


def test_match_uses_process_evidence_and_does_not_guess(history, monkeypatch, tmp_path):
    key = history()
    other = history(name="Same folder, equally recent")
    started = time.time() - 3
    monkeypatch.setattr(codex_history, "process_ids", lambda *_: {1234, 1235})
    writer = codex_history.Writer(1235, str(tmp_path), started, frozenset({key}), "codex")
    assert codex_history.match(1234, started, None, str(tmp_path), "codex", [writer]).id == key
    monkeypatch.setattr(codex_history, "_log_ids", lambda *_: {key, other})
    assert codex_history.match(1234, started, started + 30, str(tmp_path), "codex") is None


def test_standalone_ollama_terminal_is_detected_without_a_resumable_thread(monkeypatch, tmp_path):
    class Process:
        pid = 1234

        def __init__(self):
            self.info = {"name": "ollama", "username": "owner", "create_time": 100}

        def username(self):
            return self.info["username"]

        def cmdline(self):
            return ["ollama", "run", "qwen3.5:0.8b"]

        def cwd(self):
            return str(tmp_path)

        def terminal(self):
            return "/dev/pts/0"

    monkeypatch.setattr(codex_history.psutil, "Process", Process)
    monkeypatch.setattr(codex_history.psutil, "process_iter", lambda _: [Process()])
    (writer,) = codex_history.writers()
    assert writer.kind == "ollama" and writer.model == "qwen3.5:0.8b"
    assert writer.dedicated
    assert not writer.conversations


def test_standalone_ollama_stop_has_no_transcript_or_move(signed_in, monkeypatch, tmp_path):
    monkeypatch.setattr(codex_history, "location", lambda _: "a terminal")
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path) as process:
        try:
            started = codex_history.psutil.Process(process.pid).create_time()
            writer = codex_history.Writer(
                process.pid, str(tmp_path), started, frozenset(), "ollama", "example-model", True
            )
            monkeypatch.setattr(codex_history, "writers", lambda: [writer] if process.poll() is None else [])
            card = next(
                row
                for row in signed_in.get("/api/agents/activity").json["outside"]
                if row["kind"] == "ollama"
            )
            assert card["can_stop"] and not (card["can_move"] or card["can_view"])
            data = {"provider": "ollama", "pid": process.pid, "started": started}
            assert signed_in.post("/api/agents/outside/move", json=data).status_code == 409
            assert signed_in.post("/api/agents/outside/stop", json=data).status_code == 200
            assert process.poll() is not None
        finally:
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize("kind", ["codex", "ollama"])
def test_native_live_graph_shows_outside_turn_and_tool_events(
    app, signed_in, history, monkeypatch, tmp_path, kind
):
    key = history(kind=kind)
    path = codex_history.threads({key})[key].path
    agent = uuid.uuid4()
    stamp = datetime.now(UTC).isoformat()

    def row(event, payload):
        return json.dumps({"type": event, "payload": payload, "timestamp": stamp})

    lines = [
        row("event_msg", {"type": "task_started"}),
        row(
            "response_item",
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "Hidden setup"}],
            },
        ),
        row(
            "event_msg",
            {
                "type": "item_completed",
                "item": {
                    "type": "UserMessage",
                    "content": [{"type": "text", "text": "Read a README"}],
                },
            },
        ),
        row(
            "event_msg",
            {
                "type": "item_completed",
                "item": {
                    "type": "SubAgentActivity",
                    "kind": "spawned",
                    "agent_thread_id": str(agent),
                    "agent_path": "Explorer",
                },
            },
        ),
        row(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "shell",
                "arguments": '{"cmd":"pwd"}',
            },
        ),
        row("response_item", {"type": "function_call_output", "call_id": "shell", "output": "Finished"}),
        row(
            "response_item",
            {
                "type": "function_call",
                "name": "cairn_overview",
                "namespace": "mcp__cairn",
                "call_id": "overview",
            },
        ),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        codex_history,
        "writers",
        lambda: [
            codex_history.Writer(1234, str(tmp_path), time.time() - 3, frozenset({key}), kind),
        ],
    )
    monkeypatch.setattr(codex_history, "location", lambda _: "an editor")

    link = f"/agents/live?session=outside-{key}"
    assert link.encode() in signed_in.get("/agents").data
    api = f"/api{link}"
    graph = signed_in.get(api).json
    nodes = {node["data"]["kind"]: node["data"] for node in graph["nodes"]}
    assert nodes["session"]["state"] == "working"
    assert nodes["session"]["prompt"] == "Read a README"
    assert nodes["session"]["items"][1]["state"] == "done"
    assert nodes["running"]["label"] == "Cairn: cairn overview"
    assert nodes["agent"]["label"] == "Explorer"
    assert "Hidden setup" not in str(graph)
    assert not conversation_view.render_codex(json.loads(lines[1]))
    assert "Read a README" in "".join(conversation_view.render_codex(json.loads(lines[2])))

    with path.open("a", encoding="utf-8") as file:
        file.write(row("event_msg", {"type": "task_complete"}) + "\n")
    assert signed_in.get(api).json["nodes"][0]["data"]["state"] == "waiting"

    with app.app_context():
        session = ClaudeSession(cli_session_id=key, kind=kind, cwd=str(tmp_path), title="Inside Cairn")
        db.session.add(session)
        db.session.commit()
        session_id = session.id
    monkeypatch.setattr(codex_history, "writers", list)
    monkeypatch.setattr(terminal_core, "is_running", lambda value: value == session_id)
    inside = signed_in.get(f"/api/agents/live?session={session_id}").json["nodes"][0]["data"]
    assert inside["state"] == "waiting" and inside["prompt"] == "Read a README"
    assert inside["url"] == f"/agents/sessions/{session_id}"


@pytest.mark.parametrize("kind", ["codex", "ollama"])
def test_move_native_session_closes_exclusive_terminal_and_reopens_exact_id(
    signed_in, history, monkeypatch, tmp_path, kind
):
    key = history(kind=kind)
    monkeypatch.setattr(terminal_core, "_codex_command", lambda: [sys.executable, "-c", "input()"])
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path) as process:
        try:
            started = codex_history.psutil.Process(process.pid).create_time()
            writer = codex_history.Writer(
                process.pid, str(tmp_path), started, frozenset({key}), kind, dedicated=True
            )
            monkeypatch.setattr(codex_history, "writers", lambda: [writer] if process.poll() is None else [])
            data = {"provider": kind, "pid": process.pid, "started": started, "cli_session_id": str(key)}
            shared = codex_history.Writer(99999, str(tmp_path), started, frozenset({key}), kind)
            with monkeypatch.context() as patch:
                patch.setattr(codex_history, "writers", lambda: [writer, shared])
                assert signed_in.post("/api/agents/outside/move", json=data).status_code == 409
                assert process.poll() is None
            monkeypatch.setattr(codex_history, "open_threads", lambda *_: {key, uuid.uuid4()})
            assert signed_in.post("/api/agents/outside/move", json=data).status_code == 409
            assert process.poll() is None
            monkeypatch.setattr(codex_history, "open_threads", lambda *_: {key})
            assert (
                signed_in.post("/api/agents/outside/stop", json={**data, "started": started - 1}).status_code
                == 409
            )
            assert process.poll() is None
            viewer = signed_in.post("/api/agents/outside/view", json=data)
            assert viewer.status_code == 201 and viewer.json["session"]["kind"] == "log"
            assert (
                signed_in.post("/api/agents/outside/view", json=data).json["session"]["id"]
                == viewer.json["session"]["id"]
            )
            moved = signed_in.post("/api/agents/outside/move", json=data)
            assert moved.status_code == 201
            assert moved.json["session"]["cli_session_id"] == str(key)
            assert moved.json["session"]["kind"] == kind and process.poll() is not None
        finally:
            if process.poll() is None:
                process.kill()
