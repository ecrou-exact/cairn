import json
import sys
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace

import pytest

from app.features.claude import replies_core, terminal_core
from manage import cmd_claude_reply
from tests.test_codex import _wait_for


def test_task_completion_alert_on_workflow_transition(signed_in):
    task = signed_in.post("/api/tasks", json={"title": "Finish the brief"}).json["task"]
    url = f"/tasks/{task['id']}"
    assert signed_in.post(f"/api{url}/status", json={"status": "done"}).status_code == 200
    assert signed_in.patch(f"/api{url}", json={"title": "Brief ready"}).status_code == 200
    alerts = signed_in.get("/api/notifications").json["notifications"]
    assert [alert["payload"] for alert in alerts] == [
        {"title": "Task completed", "body": "Finish the brief", "url": url}
    ]


def test_notifications_are_private(client, owner):
    assert client.get("/api/notifications").status_code == 401


def test_claude_stop_notifies_from_the_managed_terminal(signed_in, app, tmp_path, monkeypatch):
    with app.app_context():
        session = terminal_core.open_session(
            kind="claude",
            folder=tmp_path,
            title="Prepare the brief",
            build=lambda _: ([sys.executable, "-c", "input()"], ()),
            env=terminal_core._environment(),
        )
        session_id = session.id
    signal = replies_core.signal_path(app.config["CAIRN_DATA_DIR"], session_id)
    signal.parent.mkdir(exist_ok=True)
    for event in ("StopFailure", "Stop"):
        payload = {"hook_event_name": event, "last_assistant_message": "Private response."}
        monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
        assert cmd_claude_reply(Namespace(signal=signal)) == 0
    assert signal.read_bytes() == b"\n"
    alerts = _wait_for(lambda: signed_in.get("/api/notifications").json["notifications"])
    assert [alert["payload"] for alert in alerts] == [
        {"title": "Claude Code replied", "body": "Prepare the brief", "url": f"/agents/sessions/{session_id}"}
    ]


@pytest.mark.parametrize("kind", ["codex", "ollama"])
def test_native_alerts_ignore_resumed_history_and_duplicate_turns(
    signed_in, app, tmp_path, monkeypatch, kind
):
    rollout = tmp_path / "rollout.jsonl"
    monkeypatch.setattr(terminal_core, "native_thread", lambda *_, **__: SimpleNamespace(path=rollout))

    def turn(event, turn_id, at):
        return json.dumps(
            {
                "type": "event_msg",
                "timestamp": at.isoformat(),
                "payload": {
                    "type": event,
                    "turn_id": turn_id,
                    "root_turn_id": "old",
                    "last_agent_message": "Private response.",
                },
            }
        )

    rollout.write_text(turn("task_complete", "old", datetime.now(UTC) - timedelta(minutes=5)) + "\n")
    with app.app_context():
        session = terminal_core.open_session(
            kind=kind,
            folder=tmp_path,
            title="Prepare the brief",
            build=lambda _: ([sys.executable, "-c", "input()"], ()),
            env=terminal_core._environment(),
        )
        session_id = session.id
    now = datetime.now(UTC)
    with rollout.open("a") as out:
        for line in (turn("task_complete", "new", now), turn("turn_aborted", "aborted", now)):
            out.write(line + "\n")
    alerts = _wait_for(lambda: signed_in.get("/api/notifications").json["notifications"])
    assert [alert["payload"]["url"] for alert in alerts] == [f"/agents/sessions/{session_id}"]
    with rollout.open("a") as out:
        out.write(turn("task_complete", "new", now) + "\n")
        out.write(turn("task_complete", "follow-up", datetime.now(UTC)) + "\n")

    def replies():
        alerts = signed_in.get("/api/notifications").json["notifications"]
        return alerts if len(alerts) >= 2 else None

    assert len(_wait_for(replies)) == 2
