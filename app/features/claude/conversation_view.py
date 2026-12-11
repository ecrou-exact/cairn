"""An agent conversation in a terminal, read from its transcript as it grows (D-075): for a
session Cairn did not open, whose own terminal cannot be mirrored. Read-only: nothing typed here
reaches it. Run by Cairn as `python conversation_view.py <transcript.jsonl>`.

Standard library only. What a conversation holds (a command's output, a web page…) never drives
this terminal: control characters are removed before anything is printed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any

TAIL = 3 * 1024 * 1024
PAUSE = 0.5
RESULT_LINES = 10
DIFF_LINES = 14
LINE_MAX = 400
RESET, BOLD, DIM, RED, GREEN, ORANGE, BAR = (
    "\x1b[0m",
    "\x1b[1m",
    "\x1b[2m",
    "\x1b[31m",
    "\x1b[32m",
    "\x1b[38;5;209m",
    "\x1b[48;5;237m",
)
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
ABOUT = ("description", "file_path", "notebook_path", "pattern", "query", "url", "skill", "prompt")
CHANGES = {"Edit": ("old_string", "new_string"), "Write": (None, "content")}


def clean(text: Any) -> str:
    plain = ESCAPES.sub("", str(text)).replace("\r\n", "\n").replace("\t", "    ")
    return CONTROL.sub("", plain)


def lines_of(text: Any, most: int) -> list[str]:
    found = clean(text).strip("\n").split("\n")
    shown = [line[:LINE_MAX] + ("…" if len(line) > LINE_MAX else "") for line in found[:most]]
    if len(found) > most:
        shown.append(f"… +{len(found) - most} lines")
    return shown


def words(content: Any) -> str:
    """The text of a message or a tool's answer."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict):
            kind = block.get("type")
            if kind in ("text", "Text", "input_text", "output_text"):
                parts.append(str(block.get("text", "")))
            elif kind == "image":
                parts.append("[image]")
    return "\n".join(part for part in parts if part)


def call(name: str, data: dict[str, Any]) -> list[str]:
    about = next(
        (data[key] for key in ABOUT if isinstance(data.get(key), str) and data[key]),
        "",
    )
    if name == "Bash" and isinstance(data.get("command"), str):
        about = data["command"]
    head = lines_of(about, 1)[0] if about else ""
    out = [f"{GREEN}●{RESET} {BOLD}{clean(name)[:80]}{RESET}({head[:160]})"]
    if name in CHANGES:
        old, new = CHANGES[name]
        if old:
            out += [f"    {RED}- {line}{RESET}" for line in lines_of(data.get(old, ""), DIFF_LINES)]
        out += [f"    {GREEN}+ {line}{RESET}" for line in lines_of(data.get(new, ""), DIFF_LINES)]
    return out


def render(entry: Any) -> list[str]:
    """One transcript line, as it would read in Claude Code; nothing for what it does not show."""
    if not isinstance(entry, dict) or entry.get("isSidechain") or entry.get("isMeta"):
        return []
    message = entry.get("message")
    if not isinstance(message, dict):
        return []
    content, out = message.get("content"), []
    if entry.get("type") == "user":
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                colour = RED if block.get("is_error") else DIM
                answer = lines_of(words(block.get("content")) or "(nothing)", RESULT_LINES)
                out += [f"  {colour}{'⎿ ' if n == 0 else '  '}{line}{RESET}" for n, line in enumerate(answer)]
        asked = clean(words(content)).strip()
        if asked and not asked.startswith("<"):
            mine = enumerate(lines_of(asked, 60))
            out += ["", *(f"{BAR}{BOLD}{'  ' if n else '❯ '}{line}{RESET}" for n, line in mine), ""]
    elif entry.get("type") == "assistant":
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text", "")).strip():
                said = enumerate(lines_of(block["text"], 400))
                out += ["", *(f"{'  ' if n else ORANGE + '● ' + RESET}{line}" for n, line in said), ""]
            elif block.get("type") == "tool_use":
                data = block.get("input")
                out += call(str(block.get("name", "")), data if isinstance(data, dict) else {})
    return out


def codex_payload(entry: Any) -> tuple[str, dict]:
    if not isinstance(entry, dict) or not isinstance(payload := entry.get("payload"), dict):
        return "", {}
    if entry.get("type") == "event_msg" and payload.get("type") == "item_completed":
        item = payload.get("item")
        return "item", item if isinstance(item, dict) else {}
    return str(entry.get("type") or ""), payload


def codex_message(kind: str, payload: dict) -> tuple[str, str]:
    """Use recorded user turns and visible answers, excluding raw prompts and reasoning."""
    match (kind, payload.get("type")):
        case ("event_msg", "user_message"):
            return "user", words(payload.get("message"))
        case ("event_msg", "agent_message"):
            return "assistant", words(payload.get("message"))
        case ("item", "UserMessage"):
            return "user", words(payload.get("content"))
        case ("item", "AgentMessage"):
            return "assistant", words(payload.get("content"))
        case _:
            return "", ""


def codex_arguments(payload: dict) -> dict:
    args = payload.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return {}
    return args if isinstance(args, dict) else {}


def render_codex(entry: Any) -> list[str]:
    kind, payload = codex_payload(entry)
    role, message = codex_message(kind, payload)
    if message:
        if role == "user":
            return [
                "",
                *(
                    f"{BAR}{BOLD}{'  ' if n else '❯ '}{line}{RESET}"
                    for n, line in enumerate(lines_of(message, 60))
                ),
                "",
            ]
        return [
            "",
            *(
                f"{'  ' if n else ORANGE + '● ' + RESET}{line}"
                for n, line in enumerate(lines_of(message, 400))
            ),
            "",
        ]
    if kind == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
        name, args = str(payload.get("name") or ""), codex_arguments(payload)
        if name in ("exec_command", "shell", "shell_command"):
            return call("Bash", {"command": args.get("cmd") or args.get("command")})
        return call(name, args)
    if kind == "item" and payload.get("type") == "CommandExecution":
        command = payload.get("command")
        return call(
            "Bash", {"command": " ".join(map(str, command)) if isinstance(command, list) else command}
        )
    if kind == "item" and payload.get("type") in ("DynamicToolCall", "McpToolCall"):
        return call(str(payload.get("tool") or "Tool"), codex_arguments(payload))
    if kind == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
        output = payload.get("output")
        result = words(output.get("content") if isinstance(output, dict) else output)
        if result:
            return [
                f"  {DIM}{'⎿ ' if n == 0 else '  '}{line}{RESET}"
                for n, line in enumerate(lines_of(result, RESULT_LINES))
            ]
    return []


def show(raw: bytes, renderer=render) -> None:
    try:
        out = renderer(json.loads(raw))
    except (ValueError, RecursionError):
        return
    if out:
        sys.stdout.write("\r\n".join(out) + "\r\n")


def main() -> int:
    path, pending = sys.argv[1], b""
    renderer = render_codex if sys.argv[2:] == ["codex"] else render
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="")
    print(f"{DIM}Read-only: this conversation runs in another terminal.{RESET}\r\n", flush=True)
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > TAIL:
            handle.seek(size - TAIL)
            handle.readline()
            print(f"{DIM}… the beginning is not shown{RESET}\r\n")
        while True:
            data = handle.read(1024 * 1024)
            if not data:
                sys.stdout.flush()
                time.sleep(PAUSE)
                continue
            *complete, pending = (pending + data).split(b"\n")
            for raw in complete:
                show(raw, renderer)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, BrokenPipeError):
        sys.exit(0)
