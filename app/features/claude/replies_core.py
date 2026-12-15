"""Publish reply notifications without retaining the agent's response text."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from app.core.agents import AGENTS
from app.core.db_class.claude import ClaudeSession
from app.core.utils.events import publish
from app.features.claude.conversation_view import codex_payload
from app.features.claude.transcript_core import epoch


def publish_reply(session: ClaudeSession) -> None:
    publish(
        "notification.ai_reply",
        {
            "title": f"{AGENTS[session.kind]} replied",
            "body": session.title,
            "url": f"/agents/sessions/{session.id}",
        },
    )


def signal_path(data_dir: str | Path, session_id: uuid.UUID) -> Path:
    return Path(data_dir) / "claude" / f"{session_id}.replies"


def codex_turns(lines: list[str], since: float) -> set[str]:
    """IDs of completed turns with a reply in the terminal's own Codex/Ollama rollout."""
    completed = set()
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, payload = codex_payload(entry)
        if kind != "event_msg" or payload.get("type") not in ("task_complete", "turn_complete"):
            continue
        turn = payload.get("turn_id")
        reply = payload.get("last_agent_message")
        if (
            isinstance(turn, str)
            and turn
            and isinstance(reply, str)
            and reply.strip()
            and epoch(str(entry.get("timestamp") or "")) >= since
        ):
            completed.add(turn)
    return completed
