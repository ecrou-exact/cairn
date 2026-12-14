"""The provider picker routes shared workflows and records the selected agent."""

import sys
import tomllib

from app.core.utils.settings import set_setting
from app.features.claude import caller_core, terminal_core
from tests.test_codex import _add_work, _wait_for


def test_ollama_default_starts_task_with_shared_mcp(app, signed_in, tmp_path, monkeypatch):
    commands = []
    taken = terminal_core.Pty.spawn

    def spawn(argv, **kwargs):
        commands.append(argv)
        return taken(argv, **kwargs)

    monkeypatch.setattr(terminal_core.Pty, "spawn", spawn)
    monkeypatch.setattr(terminal_core, "_codex_command", lambda: [sys.executable, "-c", "input()"])
    with app.app_context():
        set_setting("agents.default_provider", "ollama")
        set_setting("agents.ollama_model", "qwen3:8b")
    project, task = _add_work(signed_in, tmp_path)
    targets = signed_in.get("/api/agents/targets").json
    assert targets["default_provider"] == "ollama"
    assert {item["id"] for item in targets["providers"]} == {"claude", "codex", "ollama"}

    task_url = f"/tasks/{task['id']}?tab=ai"
    assert b"Open AI session" in signed_in.get(task_url).data
    response = signed_in.post("/agents/sessions", data={"task_id": task["id"], "next": task_url})
    detail_url = response.headers["Location"]
    assert detail_url.startswith("/agents/sessions/")
    assert b'aria-label="Ollama terminal"' in signed_in.get(detail_url).data

    (argv,) = commands
    config = tomllib.loads("\n".join(argv[i + 1] for i in range(3, len(argv) - 1) if argv[i] == "-c"))
    assert config["model_provider"] == "cairn_ollama"
    assert config["model_providers"]["cairn_ollama"]["base_url"] == "http://127.0.0.1:11434/v1/"
    assert argv[argv.index("--model") + 1] == "qwen3:8b"
    assert "Keep the header." in argv[-1] and "Keep this task true in Cairn" in argv[-1]
    server = config["mcp_servers"]["cairn"]
    sid = detail_url.rsplit("/", 1)[-1]
    assert server["env"]["CAIRN_MCP_SESSION"] == sid
    assert server["env_vars"] == ["DBUS_SESSION_BUS_ADDRESS"]
    assert server["default_tools_approval_mode"] == "prompt"
    assert server["tools"]["list_tasks"]["approval_mode"] == "approve"
    with app.app_context():
        assert caller_core.identify(sid).actor == f"ollama:{sid}"

    dashboard = signed_in.get("/agents?provider=ollama").data
    assert detail_url.encode() in dashboard and b"Ollama" in dashboard
    project_url = f"/projects/{project['slug']}?tab=ai"
    assert detail_url.encode() in signed_in.get(project_url).data
    assert signed_in.get("/api/agents/sessions?provider=codex").json["total"] == 0
    assert signed_in.get("/api/claude/tasks").json["tasks"][0]["state"] == "running"

    assert signed_in.post(f"{detail_url}/stop").status_code == 302
    _wait_for(lambda: signed_in.get("/api/agents/sessions?status=ended").json["total"] == 1)


def test_provider_override_uses_same_preset_and_validates_models(app, signed_in, tmp_path, monkeypatch):
    monkeypatch.setattr(terminal_core, "_codex_command", lambda: [sys.executable, "-c", "input()"])
    with app.app_context():
        set_setting("agents.default_provider", "ollama")
    project, _ = _add_work(signed_in, tmp_path)
    data = {"project_id": project["id"], "preset": "review"}
    assert signed_in.post("/api/agents/sessions", json=data).status_code == 409
    invalid = {**data, "provider": "codex", "model": "--not-a-model"}
    assert signed_in.post("/api/agents/sessions", json=invalid).status_code == 422
    override = signed_in.post("/api/agents/sessions", json={**data, "provider": "codex"})
    assert override.status_code == 201
    assert (override.json["session"]["kind"], override.json["session"]["title"]) == (
        "codex",
        "Review of Parser",
    )
