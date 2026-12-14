"""Project the saved Codex rollout onto Cairn's conversation activity."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.features.claude.conversation_view import clean, codex_arguments, codex_message, codex_payload
from app.features.claude.transcript_core import describe_tool, epoch, tail_lines

TURN_START = {"task_started", "turn_started"}
TURN_END = {"task_complete", "turn_complete", "turn_aborted"}


@dataclass
class Call:
    id: str
    name: str
    input: dict
    at: str
    label: str
    icon: str
    done: bool = False
    failed: bool = False


@dataclass
class Conversation:
    prompt: str = ""
    prompt_at: str = ""
    calls: list[Call] = field(default_factory=list)
    background: dict[str, Call] = field(default_factory=dict)
    ids: set[str] = field(default_factory=set)
    state: str = "running"
    turn_at: float = 0
    agents: dict[uuid.UUID, tuple[str, str, bool | None]] = field(default_factory=dict)


def _function(data: dict) -> tuple[str, dict]:
    name = str(data.get("name") or "Tool")
    args = codex_arguments(data)
    if name in ("exec_command", "execute_command", "shell", "shell_command"):
        return "Bash", {"command": _command(args.get("cmd") or args.get("command"))}
    if name in ("write_stdin", "read_stdin"):
        return "Bash", {"description": "Checking a running command"}
    if name == "apply_patch":
        return "Bash", {"description": "Applying a patch"}
    if name == "spawn_agent":
        return "Agent", {"description": clean(args.get("agent_type") or "subagent")[:70]}
    namespace = str(data.get("namespace") or "")
    if namespace.startswith("mcp__") and not name.startswith("mcp__"):
        return f"{namespace.rstrip('_')}__{name}", {}
    return clean(name)[:120], {}


def _command(value: object) -> str:
    text = " ".join(map(str, value)) if isinstance(value, list) else str(value or "")
    return " ".join(clean(text).split())[:160]


def _tool(kind: str, data: dict) -> list[tuple[str, str, dict, bool, bool]]:
    """Normalize durable tool records, using a stable ID to join older start/end pairs."""
    event = data.get("type")
    key = str(data.get("call_id") or data.get("id") or "")
    if not key:
        return []
    failed = data.get("status") in ("failed", "declined", "interrupted") or data.get("success") is False
    if kind == "response_item" and event in ("function_call", "custom_tool_call"):
        name, args = _function(data)
        return [(key, name, args, False, False)]
    if (kind, event) in (
        ("item", "CommandExecution"),
        ("event_msg", "exec_command_begin"),
        ("event_msg", "exec_command_end"),
    ):
        code = data.get("exit_code")
        args = {"command": _command(data.get("command"))}
        failed = failed or (isinstance(code, int) and code != 0)
        return [(key, "Bash", args, event != "exec_command_begin", failed)]
    if (kind, event) in (("item", "FileChange"), ("event_msg", "patch_apply_end")):
        changes = data.get("changes")
        return (
            [(f"{key}:{path}", "Edit", {"file_path": clean(path)[:500]}, True, failed) for path in changes]
            if isinstance(changes, dict)
            else []
        )
    if (kind, event) in (("item", "McpToolCall"), ("event_msg", "mcp_tool_call_end")):
        invocation = data.get("invocation")
        invocation = invocation if isinstance(invocation, dict) else data
        server = clean(invocation.get("server") or "MCP")[:80]
        tool = clean(invocation.get("tool") or "tool")[:120]
        return [(key, f"mcp__{server}__{tool}", {}, True, failed)]
    if (kind, event) in (("item", "WebSearch"), ("event_msg", "web_search_end")):
        return [(key, "WebSearch", {"query": clean(data.get("query") or "")[:100]}, True, failed)]
    if kind == "item" and event == "DynamicToolCall":
        name, args = _function({**data, "name": data.get("tool")})
        return [(key, name, args, True, failed)]
    if kind == "item" and event == "CollabAgentToolCall":
        return [(key, clean(data.get("tool") or "Tool")[:120], {}, True, failed)]
    return []


def _agent(found: Conversation, kind: str, payload: dict) -> None:
    event = payload.get("type")
    if (kind, event) in (("item", "SubAgentActivity"), ("event_msg", "sub_agent_activity")):
        key = payload.get("agent_thread_id")
        label = payload.get("agent_path")
        status = payload.get("kind")
    elif kind == "event_msg" and event == "collab_agent_spawn_end":
        key = payload.get("new_thread_id")
        label = payload.get("new_agent_nickname")
        status = "spawned"
    else:
        return
    try:
        agent_id = uuid.UUID(str(key))
    except ValueError:
        return
    previous, model, active = found.agents.get(agent_id, ("Subagent", "", None))
    if status in ("completed", "closed", "failed", "interrupted"):
        active = False
    elif status in ("spawned", "started", "working", "running"):
        active = True
    found.agents[agent_id] = (
        clean(label)[:120] if isinstance(label, str) and label else previous,
        clean(payload.get("model") or model)[:120],
        active,
    )


def read_conversation(lines: list[str], cwd: str) -> Conversation:
    found = Conversation()
    calls: dict[str, Call] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, payload = codex_payload(entry)
        if not kind:
            continue
        at = str(entry.get("timestamp") or "")
        event = payload.get("type")
        if kind == "event_msg" and isinstance(event, str):
            if event in TURN_START:
                calls.clear()
                found.agents = {key: info for key, info in found.agents.items() if info[2] is not False}
                found.prompt, found.prompt_at = "", ""
                found.state, found.turn_at = "working", epoch(at)
            elif event in TURN_END:
                found.state = "waiting"
        role, words = codex_message(kind, payload)
        if role == "user" and words:
            calls.clear()
            found.prompt, found.prompt_at = clean(words).strip()[:400], at
        for key, name, args, done, failed in _tool(kind, payload):
            icon, label = describe_tool(name, args, cwd)
            calls[key] = Call(key, name, args, at, label, icon, done, failed)
        if kind == "response_item" and event in ("function_call_output", "custom_tool_call_output"):
            call = calls.get(str(payload.get("call_id") or ""))
            if call:
                call.done = True
                output = payload.get("output")
                if isinstance(output, dict):
                    call.failed = (
                        call.failed or output.get("is_error") is True or output.get("success") is False
                    )
        _agent(found, kind, payload)
    found.calls = list(calls.values())
    return found


@lru_cache(maxsize=256)
def _read(path: Path, cwd: str, _modified: int, _size: int) -> Conversation:
    try:
        return read_conversation(tail_lines(path), cwd)
    except OSError:
        return Conversation()


def conversation(path: Path, cwd: str) -> Conversation:
    try:
        stat = path.stat()
    except OSError:
        return Conversation()
    return _read(path, cwd, stat.st_mtime_ns, stat.st_size)
