"""Interactive terminals inside Cairn (D-050).

The local coding agent runs in a pseudo-terminal, in the project's folder, with the owner's
sign-in and settings. There is one `Terminal` per session,
kept in this (web) process while it runs, so leaving the page does not stop it; its output is
kept (up to `SCROLLBACK` characters) so a page that comes back, or a dropped stream, resumes
where it was.

Coding agents run as local executables in a folder the owner chose. Every start and end is logged.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
from flask import current_app
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.agents import AGENTS, AgentProvider
from app.core.db_class.base import utcnow
from app.core.db_class.claude import ClaudeSession
from app.core.db_class.planning import Project, Task
from app.core.extensions import db
from app.core.schema.claude import (
    AgentResume,
    CodexStart,
    NewProjectStart,
    OutsideAgent,
    OutsideStop,
    ResumeStart,
    SessionLink,
    SessionStart,
)
from app.core.schema.planning import ProjectCreate
from app.core.utils.actor import acting_as
from app.core.utils.events import publish
from app.core.utils.history import batch
from app.core.utils.logger import log_action
from app.core.utils.settings import get_setting
from app.features.claude import (
    codex_history,
    conversation_view,
    main_core,
    mcp_server,
    replies_core,
    session_settings,
    skills_core,
    transcript_core,
    worktrees_core,
)
from app.features.claude.pty_host import Pty
from app.features.connections import connections_core
from app.features.projects import place_core, projects_core
from app.features.tasks import brief_core

CLOSE_WAIT = 10.0  # seconds a Claude Code outside Cairn has to close before a take-over gives up
SCROLLBACK = 2_000_000  # characters of output kept per session for resuming
BRIEF_LIMIT = 24_000  # a first message stays well under Windows' 32k command line
# Markers a running Claude Code gives the processes it starts (its session, "child session",
# its messaging socket and token…). Cairn may itself have been started from a Claude Code
# session: the Claude it opens must be a fresh, top-level session of its own (otherwise it
# does not save its transcript), and the parent's token must not travel. Settings the owner
# sets on purpose (CLAUDE_CODE_USE_BEDROCK, limits…) are kept.
HIDDEN_ENV = frozenset(
    {
        "CLAUDECODE",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_AGENT_SDK_VERSION",
        "WERKZEUG_RUN_MAIN",
        "WERKZEUG_SERVER_FD",
    }
)
# Cairn's own settings never reach a program it starts: CAIRN_SECRET_KEY signs the owner's
# session, CAIRN_MASTER_KEY opens the vault, CAIRN_DATABASE_URL may hold a password (D-064).
HIDDEN_ENV_PREFIXES = ("CAIRN_", "CLAUDE_CODE_CHILD_", "CLAUDE_CODE_SESSION_", "CLAUDE_CODE_MESSAGING_")


class TerminalError(ValueError):
    pass


@dataclass
class Terminal:
    session_id: uuid.UUID
    pty: Pty
    files: tuple[Path, ...] = ()  # removed when the session ends (rules, MCP config, skills)
    kind: str = "claude"
    chunks: deque = field(default_factory=deque)  # (seq, text)
    size: int = 0
    seq: int = 0
    ended: bool = False
    left: bool = False
    reader: threading.Thread | None = None
    cond: threading.Condition = field(default_factory=threading.Condition)
    started: float = field(default_factory=time.time)
    native_ids: set[uuid.UUID] = field(default_factory=set)

    def observe_native(self) -> None:
        if self.kind in codex_history.CODEX_KINDS:
            self.native_ids.update(codex_history.open_threads(self.pty.pid, self.started))

    def append(self, text: str) -> None:
        with self.cond:
            self.seq += 1
            self.chunks.append((self.seq, text))
            self.size += len(text)
            while self.size > SCROLLBACK and len(self.chunks) > 1:
                _, old = self.chunks.popleft()
                self.size -= len(old)
            self.cond.notify_all()

    def finish(self) -> None:
        with self.cond:
            self.ended = True
            self.cond.notify_all()

    def since(self, after: int, wait: float = 0.0) -> tuple[list[tuple[int, str]], bool]:
        """Output after `after`, waiting up to `wait` seconds for some; and whether it ended."""
        with self.cond:
            if wait and not self.ended and (not self.chunks or self.chunks[-1][0] <= after):
                self.cond.wait(wait)
            return [(seq, text) for seq, text in self.chunks if seq > after], self.ended


_terminals: dict[uuid.UUID, Terminal] = {}
_lock = threading.RLock()


def _terminal(session_id: uuid.UUID) -> Terminal:
    with _lock:
        terminal = _terminals.get(session_id)
    if terminal is None:
        raise TerminalError("This Claude session is not running.")
    return terminal


def _existing_folder(text: str) -> Path:
    folder = Path(text).expanduser()
    if not folder.is_absolute():
        raise TerminalError("Give the folder's full path.")
    if not folder.is_dir():
        raise TerminalError(f"The folder {folder} does not exist on this machine.")
    return folder


def _project_folder(
    project_id: uuid.UUID | None, task_id: uuid.UUID | None
) -> tuple[Project, Task | None, Path]:
    task = db.session.get(Task, task_id) if task_id else None
    if task_id and (task is None or task.is_deleted):
        raise TerminalError("This task does not exist.")
    project = task.project if task is not None else db.session.get(Project, project_id)
    if project is None or project.is_deleted:
        if task is not None:
            raise TerminalError("Put this task in a project first.")
        raise TerminalError("This project does not exist.")
    if not project.local_path:
        raise TerminalError(f"Set the local folder of “{project.name}” first (Edit the project).")
    folder = Path(project.local_path).expanduser()
    if not folder.is_dir():
        raise TerminalError(f"The folder {folder} does not exist on this machine.")
    return project, task, folder


def _environment() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in HIDDEN_ENV and not key.upper().startswith(HIDDEN_ENV_PREFIXES)
    }
    env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor"})
    return env


# What a session is opened for (D-051): label, icon, what the launcher asks for. One place,
# used by the launcher, the palette and the buttons; the first message is built here.
PRESET_INFO = {
    "free": {
        "label": "Work freely",
        "icon": "fa-terminal",
        "asks": "",
        "hint": "Anything to start with (optional)",
    },
    "task": {
        "label": "Work on a task",
        "icon": "fa-list-check",
        "asks": "task",
        "hint": "Anything to add (optional)",
    },
    "pr": {
        "label": "Answer a pull request",
        "icon": "fa-code-pull-request",
        "asks": "url",
        "hint": "https://github.com/…/pull/42",
    },
    "fix": {"label": "Fix a bug", "icon": "fa-bug", "asks": "text", "hint": "What goes wrong, how to see it"},
    "fill": {
        "label": "Fill this project in Cairn",
        "icon": "fa-wand-magic-sparkles",
        "asks": "",
        "hint": "Anything to look at first (optional)",
    },
    "run": {
        "label": "Run this version",
        "icon": "fa-play",
        "asks": "",
        "hint": "How you want it run (optional)",
    },
    "review": {
        "label": "Review the changes",
        "icon": "fa-magnifying-glass",
        "asks": "",
        "hint": "What to look at (optional)",
    },
}


def _brief(task: Task) -> str:
    brief = brief_core.task_brief(task)
    if len(brief) > BRIEF_LIMIT:
        brief = (
            brief[:BRIEF_LIMIT] + "\n\n[The brief was cut here; the full one is on the task page in Cairn.]"
        )
    return brief


def _task_message(task: Task) -> str:
    return f"I want to work on this task, tracked in Cairn. Here is its brief:\n\n{_brief(task)}"


def _first_message(data: SessionStart, task: Task | None) -> str | None:
    """The message Claude Code starts with, from the preset and the owner's words."""
    words = data.detail.strip()
    about = f"\n\nThis is about the task “{task.title}” tracked in Cairn." if task is not None else ""
    if data.preset == "task" and task is not None:
        extra = f"\n\nAlso: {words}" if words else ""
        return f"{_task_message(task)}{extra}\n\n{KEEP_THE_TASK.format(task_id=task.id)}"
    if data.preset == "pr":
        return (
            f"Take care of this pull request: {words}\n"
            "Read it with its review comments (the gh CLI is the easiest way), answer each comment, "
            "make the changes asked for, run the tests, then show me the diff and wait for my go "
            f"before committing or pushing anything.{about}"
        )
    if data.preset == "fix":
        return (
            f"There is a bug to fix: {words}\n"
            "Find the cause first, fix it, add a test that fails without the fix, run the tests, "
            f"then show me the diff and wait for my go before committing.{about}"
        )
    if data.preset == "run":
        extra = f" Also: {words}." if words else ""
        return RUN_MESSAGE + extra
    if data.preset == "fill":
        focus = f" Look first at: {words}." if words else ""
        return FILL_MESSAGE + focus
    if data.preset == "review":
        focus = f" Look especially at: {words}." if words else ""
        return (
            "Review the current changes in this repository (git status, git diff, the last commits)."
            f"{focus} Correctness first, then clarity. List what you find by importance; do not change "
            f"code unless I ask.{about}"
        )
    return (words + about) if words else (about.strip() or None)


KEEP_THE_TASK = (
    "Keep this task true in Cairn as you go, with Cairn's tools (task id {task_id}): set_task_status to "
    "in progress now; tick_checklist each item the moment it is done; for each subtask, set_task_status "
    "when you start it and when it is done, and create_task (with parent_id) for the work you find on the "
    "way. Before you tell me you are done: every checklist item and subtask is ticked or left open with "
    "the reason, comment_on_task says what was done, on which branch, and what was checked, and the task "
    "moves to its next status. Only what is really done."
)


RUN_MESSAGE = (
    "Run the version of the project that is in this folder, on its current branch (say which). Find how "
    "it is started: README, docs, Makefile, package.json, pyproject, Procfile, compose files, .env.example. "
    "Install what it needs inside this folder only (its own virtual environment or node_modules), never "
    "system-wide, and ask before anything that needs sudo or changes files tracked by git. Start it on a "
    "free port (look at what listens first; another copy of the project may run already), in the "
    "background so that it keeps running, then give me its address and how to stop it. If it needs a "
    "database, a key or a service, say what is missing instead of inventing it."
)


FILL_MESSAGE = (
    "Fill this project in Cairn with what this folder already says, without changing any file here. "
    "Read: the README and every Markdown file (docs/, doc/, *.md), the configuration (pyproject, "
    "package.json, Dockerfile, compose, CI), the skills (.claude/skills, any SKILL.md), CLAUDE.md, "
    "AGENTS.md, the logos and images (logo*, docs/images, static), the git log and remotes. Then, with "
    "Cairn's tools, each change asked to me: update_project (what it is in a few paragraphs, its stack, "
    "tags, GitHub repository, main branch, its links: site, docs, demo, chat), set_project_logo with "
    "the best square-ish PNG, JPEG, GIF or WebP logo if there is one, add_resource for the documents "
    "and links worth keeping (a note with the essentials of a long doc, never a copy of it). Then "
    "found_in_project: tell me what can be brought in (to-do lists, issues, skills, commands) and give "
    "me its bring_in address, where I choose; skills are taken there, by me. Last, if the folder shows "
    "work to do, propose_changeset with the tasks, in order. Only facts from the files; say what you "
    "did not find."
)


def _title(data: SessionStart, name: str, task: Task | None) -> str:
    words = " ".join(data.detail.split())
    if data.preset == "pr":
        return f"PR {words.rstrip('/').rsplit('/', 1)[-1]}" if "/pull/" in words else "Pull request"
    if data.preset == "fix":
        return f"Fix: {words[:80]}"
    if data.preset == "review":
        return f"Review of {name}"
    if data.preset == "fill":
        return f"Fill {name}"
    if data.preset == "run":
        return f"Run {name}"
    return task.title if task is not None else name


def _rules(project: Project | None, cwd: str) -> str:
    rules = get_setting("claude.rules")
    text = "Rules from the owner, set in Cairn:\n" + "\n".join(f"- {rule}" for rule in rules)
    if project is not None and project.claude_instructions_md.strip():
        text += (
            f"\n\nInstructions for the project “{project.name}”:\n{project.claude_instructions_md.strip()}"
        )
    return text + main_core.rules(cwd) + worktrees_core.rules(cwd)


def _rules_file(session_id: uuid.UUID, project: Project | None, cwd: str) -> Path:
    folder = Path(current_app.config["CAIRN_DATA_DIR"]) / "claude"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.md"
    path.write_text(_rules(project, cwd) + "\n", encoding="utf-8")
    return path


def _mcp_launch(session_id: uuid.UUID) -> dict[str, Any]:
    manage = Path(current_app.root_path).parent / "manage.py"
    return {
        "command": sys.executable,
        "args": [str(manage), "mcp"],
        "env": {
            "CAIRN_MCP_SESSION": str(session_id),
            "CAIRN_DATA_DIR": str(current_app.config["CAIRN_DATA_DIR"]),
        },
    }


def _mcp_config(session_id: uuid.UUID) -> Path:
    """Cairn's MCP server for this session (D-052), started by Claude Code over stdio."""
    folder = Path(current_app.config["CAIRN_DATA_DIR"]) / "claude"
    folder.mkdir(parents=True, exist_ok=True)
    config = {"mcpServers": {mcp_server.SERVER_NAME: {"type": "stdio", **_mcp_launch(session_id)}}}
    path = folder / f"{session_id}.mcp.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def command(
    executable: str,
    cli_session_id: uuid.UUID,
    first_message: str | None,
    rules: Path | None = None,
    resume: bool = False,
    mcp: Path | None = None,
    settings: str | None = None,
    skills: Path | None = None,
    add_dir: Path | None = None,
) -> list[str]:
    """The argv Claude Code is started with. The first message comes right after the
    executable: `--mcp-config` and `--allowedTools` take several values and would swallow
    anything after them, so they come last; a message starting with "-" gets a leading space
    so it is never read as an option."""
    argv = [executable]
    if first_message:
        argv.append(" " + first_message if first_message.startswith("-") else first_message)
    argv += ["--resume" if resume else "--session-id", str(cli_session_id)]
    if rules is not None:
        argv += ["--append-system-prompt-file", str(rules)]
    if add_dir is not None:  # takes several values: never before the first message
        argv += ["--add-dir", str(add_dir)]
    if skills is not None:
        argv += ["--plugin-dir", str(skills)]
    if settings is not None:
        argv += ["--settings", settings]
    if mcp is not None:
        argv += ["--mcp-config", str(mcp)]
        argv += [
            "--allowedTools",
            ",".join(
                f"mcp__{mcp_server.SERVER_NAME}__{name}"
                for name in (*mcp_server.READ_TOOLS, *mcp_server.PROPOSAL_TOOLS)
            ),
        ]
    return argv


def _work_folder(project: Project | None, task: Task | None, folder: Path, wanted: bool | None) -> Path:
    if wanted is None:  # on a task, unless the settings say otherwise or it is not a git folder
        wanted = task is not None and get_setting("claude.worktrees") and worktrees_core.is_repository(folder)
    if wanted and project is not None:
        try:
            return Path(worktrees_core.open_for(project, task, folder).path)
        except worktrees_core.WorktreeError as exc:
            raise TerminalError(str(exc)) from exc
    return folder


def start(data: SessionStart) -> ClaudeSession:
    """Open an agent in a project, task worktree or free folder."""
    provider = data.provider or "claude"
    model = _agent_model(provider, data.model)
    if data.folder is None:
        project, task, folder = _project_folder(data.project_id, data.task_id)
    else:
        folder = _existing_folder(data.folder)
        project, task = place_core.project_for(str(folder)), None
    folder = _work_folder(project, task, folder, data.worktree)
    message = _first_message(data, task)
    title = _title(data, project.name if project else folder.name or str(folder), task)
    return _launch(
        project,
        task,
        folder,
        message,
        title,
        cols=data.cols,
        rows=data.rows,
        preset=data.preset,
        provider=provider,
        model=model,
    )


def _codex_command() -> list[str]:
    """Resolve the local CLI, including npm's Windows shim without executing a batch file."""
    executable = shutil.which("codex")
    if executable and sys.platform == "win32" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        npm_bin = Path(executable).parent
        script = npm_bin / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node = npm_bin / "node.exe"
        runtime = str(node) if node.is_file() else shutil.which("node.exe")
        if runtime and script.is_file():
            return [runtime, str(script)]
    elif executable:
        return [executable]
    raise TerminalError("Codex CLI was not found on Cairn's PATH. Install it for the user running Cairn.")


def start_codex(data: CodexStart) -> ClaudeSession:
    return start(SessionStart(**data.model_dump(), with_brief=bool(data.task_id), provider="codex"))


def _agent_model(provider: AgentProvider, model: str | None) -> str | None:
    if provider == "ollama" and not model:
        model = get_setting("agents.ollama_model")
        if not model:
            raise TerminalError(
                "Choose an installed Ollama model or set the default Ollama model in Settings."
            )
    return model


def _codex_mcp(session_id: uuid.UUID) -> str:
    settings = _mcp_launch(session_id)
    env = ", ".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in settings["env"].items()
    )
    tools = ", ".join(
        f'{name}={{approval_mode="approve"}}'
        for name in (
            *mcp_server.READ_TOOLS,
            *mcp_server.PROPOSAL_TOOLS,
        )
    )
    approval = "approve" if get_setting("claude.cairn_writes_allowed") else "prompt"
    command = json.dumps(settings["command"], ensure_ascii=False)
    # Codex's stdio environment needs the desktop bus address to reach the Linux keyring.
    return (
        f"mcp_servers.{mcp_server.SERVER_NAME}={{command={command}, "
        f"args={json.dumps(settings['args'], ensure_ascii=False)}, env={{{env}}}, enabled=true, "
        'env_vars=["DBUS_SESSION_BUS_ADDRESS"], '
        f'default_tools_approval_mode="{approval}", tools={{{tools}}}}}'
    )


def _launch_codex(
    project: Project | None,
    task: Task | None,
    folder: Path,
    message: str | None,
    title: str,
    *,
    cols: int,
    rows: int,
    provider: AgentProvider,
    model: str | None,
    preset: str,
    add_dir: Path | None,
    resume: uuid.UUID | None = None,
    model_provider: str | None = None,
) -> ClaudeSession:
    executable = _codex_command()
    if resume:
        executable.append("resume")
    executable.append("--no-daemon")
    model = _agent_model(provider, model)
    env = _environment()
    if provider == "ollama":
        model_provider = model_provider or "cairn_ollama"
        url = get_setting("agents.ollama_url")
        if model_provider == "ollama":
            env["CODEX_OSS_BASE_URL"] = url
        elif model_provider in codex_history.OLLAMA_PROVIDERS:
            executable.extend(
                (
                    "-c",
                    f'model_providers.{model_provider}={{name="Ollama", base_url={json.dumps(url)}, '
                    'wire_api="responses"}',
                )
            )
    if model_provider:
        executable.extend(("-c", f"model_provider={json.dumps(model_provider)}"))
    if model:
        executable.extend(("--model", model))
    if add_dir is not None:
        executable.extend(("--add-dir", str(add_dir)))

    def build(session: ClaudeSession) -> tuple[list[str], tuple[Path, ...]]:
        rules = _rules(project, session.cwd)
        path = Path(current_app.config["CAIRN_DATA_DIR"]) / "claude" / f"{session.id}-skills"
        skills = skills_core.write_plugin(path, skills_core.for_session(project, task))
        if skills:
            files = sorted((skills / "skills").glob("*/SKILL.md"))
            if files:
                rules += "\nCairn skills for this session. Read the relevant SKILL.md before using it:\n"
                rules += "\n".join(f"- {file.parent.name}: {file}" for file in files)
        instructions = json.dumps(rules, ensure_ascii=False)
        argv = [*executable, "-c", _codex_mcp(session.id), "-c", f"developer_instructions={instructions}"]
        if resume:
            argv.extend(("--", str(resume)))
        elif message:
            argv.extend(("--", message.replace("\0", "\ufffd")))
        return argv, (skills,) if skills else ()

    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID"):
        env.pop(key, None)
    return open_session(
        kind=provider,
        folder=folder,
        title=title,
        build=build,
        env=env,
        project=project,
        task=task,
        cli_session_id=resume,
        cols=cols,
        rows=rows,
        meta={"preset": preset, "model": model},
    )


def _read_message(name: str) -> str:
    return (
        f"This folder is now the project “{name}” in Cairn. Read it (README, documentation, "
        "configuration, main code, git log) without changing any file. Then fill the project with "
        "Cairn's update_project tool (what it is, its stack, its GitHub repository) and propose the "
        "tasks you see; create them with create_task once I agree."
    )


def link(session_id: uuid.UUID, data: SessionLink) -> tuple[ClaudeSession, ClaudeSession | None]:
    """Link a session to a project, a new one, or none (D-056), at any time. Returns the session
    and, when Claude was asked to read a new project's folder, the session that reads it: a
    separate one, so nothing is ever typed into a conversation in progress."""
    session = get(session_id)
    if session.kind not in AGENTS:
        raise TerminalError("Only an AI session can be linked.")
    with batch():
        folder = _existing_folder(data.folder or session.cwd)
        if data.name is not None:
            known = projects_core.by_folder(str(folder))
            if known is not None:
                raise TerminalError(f"{folder} is already the folder of “{known.name}”: link to it.")
            project = projects_core.create(ProjectCreate(name=data.name, local_path=str(folder)))
        else:
            project = projects_core.get_project(data.project_id) if data.project_id else None
        before, after = session.project_id, project.id if project else None
        if before != after:
            session.project_id = after
            session.task_id = None  # a task belongs to the project left
            log_action(
                "claude_session.link",
                target_type="claude_session",
                target_id=session.id,
                diff={"project_id": [str(before) if before else None, str(after) if after else None]},
            )
            _publish_session(session)
    if project is None or data.name is None or not data.read:
        return session, None
    reader = _launch(
        project,
        None,
        folder,
        _read_message(project.name),
        f"Read {project.name}",
        cols=120,
        rows=32,
        preset="read",
        provider=session.kind,
    )
    return session, reader


def start_new_project(data: NewProjectStart) -> ClaudeSession:
    """Create the project (and its folder when missing), then Claude Code in it (D-051): to set
    it up, or to read it when it has files (D-056)."""
    provider = data.provider or "claude"
    model = _agent_model(provider, data.model)
    folder = Path(data.folder).expanduser()
    if not folder.is_absolute():
        raise TerminalError("Give the folder's full path (for example C:\\Users\\me\\code\\new-app).")
    if folder.exists() and not folder.is_dir():
        raise TerminalError(f"{folder} is not a folder.")
    known = projects_core.by_folder(str(folder))
    if known is not None:
        raise TerminalError(f"{folder} is already the folder of “{known.name}”.")
    try:
        has_files = folder.is_dir() and any(folder.iterdir())
    except OSError as exc:
        raise TerminalError(f"Cannot read {folder}: {exc}") from exc
    with batch():
        project = projects_core.create(
            ProjectCreate(name=data.name, local_path=str(folder), description_md=data.description)
        )
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TerminalError(f"Cannot create {folder}: {exc}") from exc
        about = f"\n\nWhat it is for:\n{data.description.strip()}" if data.description.strip() else ""
        if has_files:
            message = _read_message(data.name) + about
        else:
            message = (
                f"This is a new, empty project: “{data.name}”.{about}\n\n"
                "Ask me what you need to know, propose a structure and tools, and set it up once I agree."
            )
        return _launch(
            project,
            None,
            folder,
            message,
            f"Read {data.name}" if has_files else f"Set up {data.name}",
            cols=data.cols,
            rows=data.rows,
            preset="setup",
            provider=provider,
            model=model,
        )


def stop_outside(data: OutsideStop) -> None:
    """Close a Claude Code running outside Cairn (D-056)."""
    for found in transcript_core.outside_sessions(running_pids()):
        if found["pid"] == data.pid and abs(found["started"] - data.started) < 1:
            _close_outside([data.pid], found["cli_session_id"], "stop_outside")
            publish("claude.changed", {"id": f"pid-{data.pid}", "status": "ended"})
            db.session.commit()
            return
    raise TerminalError("This Claude Code is no longer running.")


def view_outside(data: OutsideStop) -> ClaudeSession:
    """Read, in a terminal, the conversation of a Claude Code running outside Cairn, as it goes
    (D-075): the view already open on it, or a new one. Nothing typed there reaches it."""
    found = next(
        (
            s
            for s in transcript_core.outside_sessions(running_pids())
            if s["pid"] == data.pid and abs(s["started"] - data.started) < 1
        ),
        None,
    )
    if found is None:
        raise TerminalError("This Claude Code is no longer running.")
    conversation = found["cli_session_id"]
    path = transcript_core.transcript_path(found["cwd"], conversation) if conversation else None
    if path is None or not path.is_file():
        raise TerminalError("Nothing was said in this conversation yet.")
    return _view_conversation(
        path, Path(found["cwd"]), uuid.UUID(conversation), data.pid, "claude", found["usage"]["title"]
    )


def _view_conversation(
    path: Path, folder: Path, key: uuid.UUID, pid: int, provider: str, title: str
) -> ClaudeSession:
    for row in db.session.scalars(session_query(kind="log").where(ClaudeSession.cli_session_id == key)):
        if is_running(row.id):
            return row
    argv = [sys.executable, str(Path(conversation_view.__file__).resolve()), str(path)]
    if provider in codex_history.CODEX_KINDS:
        argv.append("codex")
    return open_session(
        kind="log",
        folder=folder,
        title=f"{AGENTS[provider]} · {title or folder.name}",
        build=lambda session: (argv, ()),
        env=_environment(),
        project=place_core.project_for(str(folder)),
        cli_session_id=key,
        meta={"conversation": str(key), "pid": pid, "provider": provider},
    )


def outside_writers(active: list[codex_history.Writer]) -> list[codex_history.Writer]:
    """Exclude Cairn terminals and their native CLI child processes."""
    with _lock:
        terminals = [
            (t.pty.pid, t.started) for t in _terminals.values() if t.kind in codex_history.CODEX_KINDS
        ]
    known = running_pids()
    for pid, started in terminals:
        known.update(codex_history.process_ids(pid, started))
    return [writer for writer in active if writer.pid not in known]


def _outside_agent(
    data: OutsideAgent, active: list[codex_history.Writer]
) -> tuple[codex_history.Writer, codex_history.Thread | None]:
    key = data.cli_session_id
    thread = codex_history.threads({key}).get(key) if key else None
    if key and (
        thread is None or thread.kind != data.provider or thread.source not in codex_history.INTERACTIVE
    ):
        raise TerminalError("This conversation is unavailable.")
    for writer in outside_writers(active):
        if writer.pid != data.pid or abs(writer.started - data.started) > 0.001:
            continue
        if key in writer.conversations or (
            key is None and not writer.conversations and writer.kind == data.provider
        ):
            return writer, thread
    raise TerminalError("This session is no longer open outside Cairn.")


def view_agent_outside(data: OutsideAgent) -> ClaudeSession:
    writer, thread = _outside_agent(data, codex_history.writers())
    if thread is None or not thread.path.is_file():
        raise TerminalError("There is no saved transcript for this session.")
    return _view_conversation(thread.path, Path(thread.cwd), thread.id, writer.pid, thread.kind, thread.title)


def _close_outside_agent(data: OutsideAgent, active: list[codex_history.Writer], action: str) -> None:
    writer, _ = _outside_agent(data, active)
    if not codex_history.can_stop(writer, active):
        raise TerminalError("Close this session in its original terminal or editor.")
    try:
        process = psutil.Process(writer.pid)
        if abs(process.create_time() - writer.started) > 0.001:
            raise TerminalError("This session is no longer open outside Cairn.")
        if data.cli_session_id and codex_history.open_threads(writer.pid, writer.started) != {
            data.cli_session_id
        }:
            raise TerminalError(
                "The terminal no longer holds just this conversation. Close it in its original client."
            )
        process.terminate()
        process.wait(timeout=CLOSE_WAIT)
    except psutil.NoSuchProcess:
        pass  # it closed during the action
    except (OSError, psutil.AccessDenied, psutil.TimeoutExpired) as exc:
        raise TerminalError(
            "The terminal could not be closed. Close it in its original terminal or editor."
        ) from exc
    with batch():
        log_action(
            f"{data.provider}_session.{action}",
            target_type="claude_session",
            meta={
                "cli_session_id": str(data.cli_session_id) if data.cli_session_id else None,
                "pid": data.pid,
            },
        )
        publish("agents.changed", {"id": str(data.cli_session_id or data.pid), "status": "ended"})


def stop_agent_outside(data: OutsideAgent) -> None:
    with _resume_lock:
        _close_outside_agent(data, codex_history.writers(), "stop_outside")


def move_agent_outside(data: OutsideAgent) -> ClaudeSession:
    if data.cli_session_id is None:
        raise TerminalError("There is no saved conversation to move.")
    return resume_agent(AgentResume(provider=data.provider, cli_session_id=data.cli_session_id), outside=data)


def outside_agent_action(data: OutsideAgent, action: str) -> ClaudeSession | None:
    return {"view": view_agent_outside, "stop": stop_agent_outside, "move": move_agent_outside}[action](data)


def _close_outside(pids: list[int], conversation: str | None, action: str) -> None:
    """Close Claude Code processes running outside Cairn. Refused when Cairn itself was started
    from one of them: closing it would stop Cairn."""
    if transcript_core.own_ancestors().intersection(pids):
        raise TerminalError(
            "Cairn was started from this Claude Code session: closing it would stop Cairn. "
            "Start Cairn from your own terminal first."
        )
    for pid in pids:
        try:
            background = transcript_core.in_background(psutil.Process(pid))
        except psutil.Error:
            continue
        if background:
            raise TerminalError("It runs in the background of Claude Code: stop it from there.")
        if transcript_core.holds_background(pid):
            raise TerminalError(
                "A background conversation at work depends on this Claude Code: closing it would stop it. "
                "Wait for it to finish."
            )
    processes = []
    for pid in pids:
        try:
            process = psutil.Process(pid)
            process.terminate()
            processes.append(process)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied as exc:
            raise TerminalError(f"Cannot close the other Claude Code (pid {pid}).") from exc
    _, alive = psutil.wait_procs(processes, timeout=CLOSE_WAIT)
    if alive:
        raise TerminalError(f"The other Claude Code (pid {alive[0].pid}) did not close: close it yourself.")
    with batch():  # recorded even if the reopening fails
        log_action(
            f"claude_session.{action}",
            target_type="claude_session",
            meta={"cli_session_id": conversation, "pids": pids},
        )


def _last_link(cli_session_id: uuid.UUID, kind: str = "claude") -> tuple[Project | None, Task | None] | None:
    """What this conversation was last linked to in Cairn (None: it never ran here)."""
    last = db.session.scalar(
        select(ClaudeSession)
        .where(ClaudeSession.cli_session_id == cli_session_id, ClaudeSession.kind == kind)
        .order_by(ClaudeSession.created_at.desc())
        .limit(1)
    )
    if last is None:
        return None
    project = db.session.get(Project, last.project_id) if last.project_id else None
    task = db.session.get(Task, last.task_id) if last.task_id else None
    return (
        project if project and not project.is_deleted else None,
        task if task and not task.is_deleted else None,
    )


def resume(data: ResumeStart) -> ClaudeSession:
    """Reopen a Claude Code conversation in Cairn (`claude --resume`), in its own folder: one
    started outside Cairn, or one of Cairn's that ended. Its project is the one whose local
    folder it is, if any. Two Claude Codes on one conversation do not see each other's turns:
    one open outside Cairn is closed first (`take_over`), or the request is refused."""
    cli_session_id, folder = data.cli_session_id, Path(data.cwd)
    if not folder.is_dir():
        raise TerminalError(f"The folder {folder} does not exist on this machine.")
    if not transcript_core.transcript_path(str(folder), str(cli_session_id)).is_file():
        raise TerminalError("Claude Code has no conversation with this id in that folder.")
    running = db.session.scalar(
        select(ClaudeSession).where(
            ClaudeSession.cli_session_id == cli_session_id, ClaudeSession.status == "running"
        )
    )
    if running is not None and is_running(running.id):
        return running  # already open in Cairn
    elsewhere = transcript_core.open_elsewhere(str(cli_session_id), running_pids())
    if elsewhere and not data.take_over:
        raise TerminalError(
            f"This conversation is open in another terminal (pid {elsewhere[0]}). Close it there, "
            "or move it here from its card on the Claude page."
        )
    if elsewhere:
        _close_outside(elsewhere, str(cli_session_id), "take_over")
    project, task = _last_link(cli_session_id) or (place_core.project_for(str(folder)), None)
    usage = transcript_core.session_usage(str(folder), str(cli_session_id))
    title = usage.title or (project.name if project else folder.name)
    return _launch(
        project,
        task,
        folder,
        None,
        title,
        cols=data.cols,
        rows=data.rows,
        preset="resume",
        resume=cli_session_id,
    )


_resume_lock = threading.Lock()


def resume_agent(data: AgentResume, *, outside: OutsideAgent | None = None) -> ClaudeSession:
    """Resume the named conversation exactly, in its saved working directory."""
    if data.provider == "claude":
        if not data.cwd:
            raise TerminalError("The Claude conversation's folder is required.")
        return resume(ResumeStart(cli_session_id=data.cli_session_id, cwd=data.cwd))
    with _resume_lock:
        key = data.cli_session_id
        thread = codex_history.threads({key}).get(key)
        if not thread or thread.kind != data.provider or not thread.path.is_file():
            raise TerminalError("This conversation is unavailable in the local Codex history.")
        folder = _existing_folder(thread.cwd)
        active = codex_history.writers()
        running = session_query(kind=data.provider).where(ClaudeSession.status == "running")
        for row in list(db.session.scalars(running)):
            if not is_running(row.id):
                continue
            native = native_thread(row, active)
            if row.cli_session_id == key or (native and native.id == key):
                return row
        if outside is not None:
            _codex_command()  # check launch prerequisites before closing the original terminal
            _agent_model(data.provider, thread.model or None)
            _close_outside_agent(outside, active, "take_over")
            active = codex_history.writers()
        if any(key in writer.conversations for writer in active):
            raise TerminalError(
                "This conversation is open outside Cairn. Close it there before resuming here."
            )
        project, task = _last_link(key, data.provider) or (place_core.project_for(str(folder)), None)
        return _launch_codex(
            project,
            task,
            folder,
            None,
            thread.title or (task.title if task else folder.name),
            cols=120,
            rows=32,
            provider=data.provider,
            model=thread.model or None,
            preset="resume",
            add_dir=main_core.code_folder() if folder == main_core.folder() else None,
            resume=key,
            model_provider=thread.model_provider or None,
        )


def native_thread(
    row: ClaudeSession,
    active: list[codex_history.Writer] | None = None,
    observed: set[uuid.UUID] | None = None,
) -> codex_history.Thread | None:
    if row.kind not in codex_history.CODEX_KINDS:
        return None
    thread = codex_history.threads({row.cli_session_id}).get(row.cli_session_id)
    if thread and thread.kind == row.kind:
        return thread
    thread = codex_history.match(
        row.pid,
        row.created_at.timestamp(),
        row.ended_at.timestamp() if row.ended_at else None,
        row.cwd,
        row.kind,
        active,
        observed,
    )
    if thread and row.cli_session_id != thread.id:
        with batch(), acting_as("system"):
            recorded = db.session.execute(
                update(ClaudeSession)
                .where(ClaudeSession.id == row.id, ClaudeSession.cli_session_id == row.cli_session_id)
                .values(cli_session_id=thread.id)
            )
            if recorded.rowcount:
                log_action(
                    f"{row.kind}_session.conversation",
                    target_type="claude_session",
                    target_id=row.id,
                    meta={"conversation": str(thread.id)},
                )
    return thread


def open_claude(
    folder: Path,
    title: str,
    *,
    preset: str,
    resume: uuid.UUID | None = None,
    add_dir: Path | None = None,
    provider: AgentProvider = "claude",
) -> ClaudeSession:
    """Claude Code in a folder of Cairn's own, free of any project."""
    return _launch(
        None,
        None,
        folder,
        None,
        title,
        cols=120,
        rows=32,
        preset=preset,
        resume=resume,
        add_dir=add_dir,
        provider=provider,
    )


def _launch(
    project: Project | None,
    task: Task | None,
    folder: Path,
    message: str | None,
    title: str,
    *,
    cols: int,
    rows: int,
    preset: str,
    resume: uuid.UUID | None = None,
    add_dir: Path | None = None,
    provider: AgentProvider = "claude",
    model: str | None = None,
) -> ClaudeSession:
    if provider != "claude":
        return _launch_codex(
            project,
            task,
            folder,
            message,
            title,
            cols=cols,
            rows=rows,
            provider=provider,
            model=model,
            preset=preset,
            add_dir=add_dir,
            resume=resume,
        )
    executable = connections_core.claude_code_path()
    if not executable:
        raise TerminalError(
            "Claude Code was not found on this machine. Install it, or set its path in Accounts."
        )
    cli_session_id = resume or uuid.uuid4()  # names the transcript Claude Code writes (context gauge)

    def build(session: ClaudeSession) -> tuple[list[str], tuple[Path, ...]]:
        rules, mcp = _rules_file(session.id, project, session.cwd), _mcp_config(session.id)
        reply_signal = replies_core.signal_path(current_app.config["CAIRN_DATA_DIR"], session.id)
        skills = skills_core.write_plugin(
            rules.with_name(f"{session.id}-skills"), skills_core.for_session(project, task)
        )
        argv = command(
            executable,
            cli_session_id,
            message,
            rules,
            resume=bool(resume),
            mcp=mcp,
            settings=session_settings.settings_json(session.cwd, reply_signal),
            skills=skills,
            add_dir=add_dir,
        )
        if model:
            argv[1:1] = ["--model", model]
        return argv, (rules, mcp, reply_signal, *([skills] if skills else []))

    return open_session(
        kind="claude",
        folder=folder,
        title=title,
        build=build,
        env=_environment(),
        project=project,
        task=task,
        cli_session_id=cli_session_id,
        cols=cols,
        rows=rows,
        meta={"preset": preset},
    )


def open_session(
    *,
    kind: str,
    folder: Path,
    title: str,
    build,
    env: dict[str, str],
    project: Project | None = None,
    task: Task | None = None,
    cli_session_id: uuid.UUID | None = None,
    instance_id: uuid.UUID | None = None,
    port: int | None = None,
    cols: int = 120,
    rows: int = 32,
    meta: dict[str, Any] | None = None,
    spawn=None,
) -> ClaudeSession:
    """Run a program in a terminal Cairn keeps (D-050, D-053): the session row, the terminal,
    the reader thread, the log and the event. `build(session)` gives the argv and the files
    to remove when it ends (it may need the session's id). `spawn(session, argv, **options)`
    starts it otherwise than in a terminal of this process (an instance that survives, D-070)."""
    # A session list must see the registered terminal as soon as the start event is committed.
    with _lock, ExitStack() as cleanup:
        with batch():
            session = ClaudeSession(
                kind=kind,
                project_id=project.id if project else None,
                task_id=task.id if task else None,
                instance_id=instance_id,
                port=port,
                cwd=str(folder),
                cli_session_id=cli_session_id or uuid.uuid4(),
                title=title[:200],
            )
            db.session.add(session)
            db.session.flush()
            argv, files = build(session)
            for path in files:
                cleanup.callback(_remove, path)
            try:
                options = {"cwd": str(folder), "env": env, "cols": cols, "rows": rows}
                pty = spawn(session, argv, **options) if spawn else Pty.spawn(argv, **options)
            except OSError as exc:
                raise TerminalError(f"{title} could not start: {exc}") from exc
            cleanup.callback(pty.exit_code)
            cleanup.callback(pty.kill)
            session.pid = pty.pid
            log_action(
                f"{kind}_session.start",
                target_type="claude_session",
                target_id=session.id,
                meta={"cwd": session.cwd, "task": str(task.id) if task else None, **(meta or {})},
            )
            _publish_session(session)
        _follow(Terminal(session.id, pty, tuple(files), kind))
        cleanup.pop_all()
    return session


def reattach(session: ClaudeSession, pty: Any) -> None:
    """Follow again a program that outlived a restart of Cairn (D-070)."""
    if not is_running(session.id):
        _follow(Terminal(session.id, pty, (), session.kind))


def _follow(terminal: Terminal) -> None:
    app = current_app._get_current_object()
    terminal.reader = threading.Thread(
        target=_pump, args=(app, terminal), name=f"{terminal.kind}-{terminal.session_id}", daemon=True
    )
    with _lock:
        _terminals[terminal.session_id] = terminal
    terminal.reader.start()


def _pump(app: Any, terminal: Terminal) -> None:
    """Read the terminal until it ends, then record how it ended."""
    notifier = None
    if terminal.kind in AGENTS:
        notifier = threading.Thread(target=_watch_replies, args=(app, terminal), daemon=True)
        notifier.start()
    next_observation = 0.0
    while True:
        try:
            text = terminal.pty.read()
        except EOFError:
            break
        except OSError:
            break
        if text:
            terminal.append(text)
            now = time.monotonic()
            if now >= next_observation:
                terminal.observe_native()
                next_observation = now + 1
    terminal.finish()
    if notifier is not None:
        notifier.join()  # collect a reply written just before exit, before cleaning up its signal
    if terminal.left:  # it goes on: Cairn only stops following it
        with _lock:
            _terminals.pop(terminal.session_id, None)
        return
    code = terminal.pty.exit_code()
    for path in terminal.files:  # the rules, MCP file and skills only live as long as their session
        _remove(path)
    try:
        with app.app_context(), acting_as("system"):
            record_end(terminal.session_id, code, "", observed=terminal.native_ids.copy())
    finally:
        with _lock:
            _terminals.pop(terminal.session_id, None)


def _watch_replies(app: Any, terminal: Terminal) -> None:
    """Follow provider completion records even when the terminal is quiet."""
    claude = terminal.kind == "claude"
    path = replies_core.signal_path(app.config["CAIRN_DATA_DIR"], terminal.session_id) if claude else None
    since = terminal.started
    marked = 0
    delivered: set[str] = set()
    last_change = None
    while True:
        with terminal.cond:
            ended = terminal.cond.wait_for(lambda: terminal.ended, timeout=2.0)
        try:
            with app.app_context():
                if path is None:
                    row = db.session.get(ClaudeSession, terminal.session_id)
                    observed = terminal.native_ids.copy()
                    if row and (thread := native_thread(row, active=[], observed=observed)):
                        path, since = thread.path, row.created_at.timestamp()
                if path is not None:
                    stat = path.stat()
                    change = (stat.st_mtime_ns, stat.st_size)
                    if change != last_change:
                        turns = (
                            set()
                            if claude
                            else replies_core.codex_turns(transcript_core.tail_lines(path), since)
                        )
                        count = stat.st_size - marked if claude else len(turns - delivered)
                        if count > 0:
                            row = db.session.get(ClaudeSession, terminal.session_id)
                            if row is not None and not row.is_deleted:
                                for _ in range(count):
                                    replies_core.publish_reply(row)
                                db.session.commit()
                        delivered.update(turns)
                        if claude:
                            marked = stat.st_size
                        last_change = change
        except OSError:
            pass  # the provider may not have written its signal or rollout yet
        except SQLAlchemyError:
            app.logger.exception("Could not record an AI reply for session %s", terminal.session_id)
        if ended:
            return


def record_end(
    session_id: uuid.UUID, code: int | None, reason: str, *, observed: set[uuid.UUID] | None = None
) -> None:
    """Close a session's row, with how it ended."""
    with batch():
        session = db.session.get(ClaudeSession, session_id)
        if session is None or session.status == "ended":
            return
        session.status, session.ended_at, session.exit_code, session.end_reason = (
            "ended",
            utcnow(),
            code,
            reason,
        )
        native_thread(session, observed=observed)
        log_action(
            f"{session.kind}_session.end",
            target_type="claude_session",
            target_id=session.id,
            meta={"exit_code": code, "reason": reason},
        )
        _publish_session(session)


def _publish_session(session: ClaudeSession) -> None:
    payload = {"id": str(session.id), "status": session.status}
    if session.kind in AGENTS:
        targets = ["agents:sessions"]
        if session.kind == "codex":
            targets.append("codex:sessions")
        if session.project_id:
            targets.append(f"project:{session.project_id}")
        if session.task_id:
            targets.append(f"task:{session.task_id}")
        payload["targets"] = targets
        publish("agents.changed", payload)
    publish(f"{session.kind}.changed", payload)


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _remove_session_files(session_id: uuid.UUID) -> None:
    """The rules, MCP file and skills of a session whose reader could not remove them."""
    folder = Path(current_app.config["CAIRN_DATA_DIR"]) / "claude"
    for name in (f"{session_id}.md", f"{session_id}.mcp.json", f"{session_id}-skills"):
        _remove(folder / name)


def write(session_id: uuid.UUID, text: str) -> None:
    terminal = _terminal(session_id)
    if terminal.ended:
        raise TerminalError("This session has ended.")
    try:
        terminal.pty.write(text)
    except OSError as exc:
        raise TerminalError("This program no longer takes keys.") from exc


def resize(session_id: uuid.UUID, cols: int, rows: int) -> None:
    try:
        _terminal(session_id).pty.resize(cols, rows)
    except OSError as exc:
        raise TerminalError("This program has just ended.") from exc


def stop(session_id: uuid.UUID) -> None:
    """Close the session (like closing its terminal). Its end is recorded by the reader."""
    terminal = _terminal(session_id)
    terminal.observe_native()
    terminal.pty.kill()


def close_all(wait: float = 10.0, *, survivors: bool = False) -> None:
    """Stop every terminal and let its reader record the end; an instance that survives Cairn is
    only left (`survivors`: stopped too). Run when Cairn exits, too: an
    interpreter ending while readers still wait for output can hang on their buffers."""
    with _lock:
        terminals = list(_terminals.values())
    for terminal in terminals:  # one at a time: each reader writes its session's end
        if getattr(terminal.pty, "survives", False) and not survivors:
            terminal.left = True
            terminal.pty.leave()
        else:
            terminal.observe_native()
            terminal.pty.kill()
        if terminal.reader is not None:
            terminal.reader.join(wait)


atexit.register(close_all)


def output(session_id: uuid.UUID, after: int, wait: float = 0.0) -> tuple[list[tuple[int, str]], bool]:
    """Output after `after` (and whether it ended); a session no longer running has none."""
    with _lock:
        terminal = _terminals.get(session_id)
    if terminal is None:
        return [], True
    return terminal.since(after, wait)


# Escape sequences a terminal program prints (colours, cursor moves, titles), to strip them.
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def preview(session_id: uuid.UUID, lines: int = 8) -> list[str]:
    """The last lines a terminal printed, as plain text (for a log-like program: an instance;
    a full-screen program such as Claude Code redraws its screen and reads poorly this way)."""
    with _lock:
        terminal = _terminals.get(session_id)
    if terminal is None:
        return []
    with terminal.cond:
        tail = "".join(text for _, text in list(terminal.chunks)[-40:])[-12000:]
    plain = ANSI.sub("", tail).replace("\r\n", "\n")
    shown = [line.rsplit("\r", 1)[-1].rstrip() for line in plain.split("\n")]
    return [line for line in shown if line.strip()][-lines:]


def is_running(session_id: uuid.UUID) -> bool:
    with _lock:
        return session_id in _terminals


def get(session_id: uuid.UUID) -> ClaudeSession:
    session = db.session.get(ClaudeSession, session_id)
    if session is None:
        raise TerminalError("This session does not exist.")
    return session


def session_query(
    *,
    project_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    kind: str | None = "claude",
    instance_id: uuid.UUID | None = None,
):
    query = select(ClaudeSession).where(ClaudeSession.deleted_at.is_(None))
    query = query.where(ClaudeSession.kind == kind if kind else ClaudeSession.kind.in_(AGENTS))
    if instance_id is not None:
        query = query.where(ClaudeSession.instance_id == instance_id)
    if project_id is not None:
        query = query.where(ClaudeSession.project_id == project_id)
    if task_id is not None:
        query = query.where(ClaudeSession.task_id == task_id)
    return query


def reconcile_session(row: ClaudeSession) -> None:
    if row.status != "running" or is_running(row.id):
        return
    db.session.refresh(row)  # its reader may have just recorded a normal exit
    if row.status == "running":
        with acting_as("system"):
            record_end(row.id, None, "Cairn was restarted while it ran")
        if row.kind in AGENTS:
            _remove_session_files(row.id)  # its reader died with the old process


def sessions(
    *,
    project_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    kind: str | None = "claude",
    instance_id: uuid.UUID | None = None,
    limit: int = 50,
):
    """Cairn's sessions of one kind, running first, then the most recent."""
    query = session_query(project_id=project_id, task_id=task_id, kind=kind, instance_id=instance_id)
    rows = list(db.session.scalars(query.order_by(ClaudeSession.created_at.desc()).limit(limit)))
    for row in rows:
        reconcile_session(row)
    rows.sort(key=lambda r: (r.status != "running", -r.created_at.timestamp()))
    return rows


def running_pids(kind: str | None = None) -> set[int]:
    with _lock:
        return {t.pty.pid for t in _terminals.values() if kind is None or t.kind == kind}


FROM_GITHUB = (
    "Start a new project on Cairn from {url}. Clone {repo} into `{target}` (git clone; if that folder "
    "is already a clone of it, use it). {checkout}Then use Cairn's tools as for `/cairn -init`: "
    "this_project, then start_project with that folder once I agree, and fill it (README, docs, links). "
    "{task}Do not run anything from the repository before I say so."
)


def start_from_github(url: str, provider: AgentProvider = "claude") -> ClaudeSession:
    """A Claude that clones a repository nobody started in Cairn, then starts its project (D-086)."""
    from app.features.search.search_core import github_place

    place = github_place(url)
    if place is None:
        raise TerminalError("Give a GitHub address.")
    repo, kind, what = place
    if any((p.github_repo or "").lower() == repo.lower() for p in projects_core.options()):
        raise TerminalError(f"{repo} is a project of Cairn already.")
    roots = [Path(r).expanduser() for r in get_setting("recap.folders")]
    root = next((r for r in roots if r.is_dir()), Path.home())
    name = repo.rsplit("/", 1)[-1]
    checkout = {
        "pull": f"Check out its pull request #{what} (gh pr checkout {what}). ",
        "tree": f"Check out its branch `{what}`. ",
        "commit": f"Look at the commit {what[:12]}. ",
    }.get(kind, "")
    task = (
        f"Once the project is made, propose the task for pull request #{what} with propose_changeset, "
        "and link it with link_work. "
        if kind == "pull"
        else f"Once the project is made, propose the task for issue #{what}. "
        if kind == "issues"
        else ""
    )
    message = FROM_GITHUB.format(url=url, repo=repo, target=root / name, checkout=checkout, task=task)
    title = f"From {repo}" + (f" #{what}" if kind in ("pull", "issues") else "")
    return _launch(
        None, None, root, message, title[:200], cols=120, rows=32, preset="github", provider=provider
    )
