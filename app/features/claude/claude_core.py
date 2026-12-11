"""The Claude overview (D-050): every Claude Code session on this machine, where it runs,
how full its context is. Cairn's own sessions (with their terminal) and the ones started
outside Cairn (seen by their process)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core.agents import AGENTS
from app.core.db_class.claude import ClaudeSession
from app.core.db_class.planning import Project, Task
from app.core.extensions import db
from app.core.utils.listing import FilterSpec, ListPage, ListSpec, run_list
from app.core.utils.settings import get_setting
from app.features.claude import codex_history, limits_core, main_core, terminal_core, transcript_core
from app.features.projects import place_core

AGENT_SESSIONS = ListSpec(
    sortable={"started": ClaudeSession.created_at, "status": ClaudeSession.status},
    default_sort="started",
    searchable=(ClaudeSession.title, ClaudeSession.cwd),
    filters=(
        FilterSpec("status", "Status", ClaudeSession.status, (("running", "Running"), ("ended", "Ended"))),
        FilterSpec("provider", "Provider", ClaudeSession.kind, tuple(AGENTS.items())),
    ),
    views=("cards",),
    tiebreak=ClaudeSession.id,
)


def _project_chip(project: Project) -> dict[str, str]:
    return {
        "id": str(project.id),
        "name": project.name,
        "slug": project.slug,
        "color": project.color,
        "icon": project.icon,
        "image_url": project.image_url,
    }


def describe(session: ClaudeSession, active: list[codex_history.Writer] | None = None) -> dict[str, Any]:
    project = db.session.get(Project, session.project_id) if session.project_id else None
    task = db.session.get(Task, session.task_id) if session.task_id else None
    native = terminal_core.native_thread(session, active)
    if session.kind == "claude":
        usage = transcript_core.session_usage(session.cwd, str(session.cli_session_id))
    else:
        usage = codex_history.usage(native) if native else transcript_core.Usage()
    from app.features.instances import instances_core  # instances build on this module

    running = terminal_core.is_running(session.id)
    section = {"codex": "codex", "ollama": "agents"}.get(session.kind, "claude")
    return {
        "id": str(session.id),
        "kind": session.kind,
        "port": session.port,
        "ports": instances_core.listening_ports(session.pid)
        if running and session.kind == "instance"
        else [],
        "url": f"/{section}/sessions/{session.id}",
        "provider": AGENTS.get(session.kind),
        "agent_url": f"/agents/sessions/{session.id}" if session.kind in AGENTS else None,
        "title": usage.title or session.title,
        "label": session.title,
        "main": main_core.is_main(session),
        "cwd": session.cwd,
        "cli_session_id": str(native.id)
        if native
        else (str(session.cli_session_id) if session.kind not in codex_history.CODEX_KINDS else None),
        "can_resume": native.path.is_file() if native else session.kind == "claude" and usage.transcript,
        "status": session.status,
        "running": running,
        "started": session.created_at.isoformat(),
        "ended": session.ended_at.isoformat() if session.ended_at else None,
        "exit_code": session.exit_code,
        "end_reason": session.end_reason,
        "project": _project_chip(project) if project else None,
        "task": {"id": str(task.id), "title": task.title} if task else None,
        "usage": usage.as_dict(),
        "log": terminal_core.preview(session.id) if running and session.kind == "instance" else [],
    }


def agent_sessions(
    args: Mapping[str, Any],
    *,
    project_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    kind: str | None = None,
) -> ListPage:
    query = terminal_core.session_query(kind=kind, project_id=project_id, task_id=task_id)
    for row in list(db.session.scalars(query.where(ClaudeSession.status == "running"))):
        terminal_core.reconcile_session(row)
    page = run_list(AGENT_SESSIONS, query, args)
    active = (
        codex_history.writers()
        if any(row.kind in codex_history.CODEX_KINDS and row.status == "running" for row in page.items)
        else None
    )
    page.items = [describe(row, active) for row in page.items]
    if project_id or task_id:
        page.extra["tab"] = "codex" if kind == "codex" else "ai"
    return page


def codex_sessions(args: Mapping[str, Any], **scope: Any) -> ListPage:
    return agent_sessions(args, kind="codex", **scope)


def ended_log(session: ClaudeSession) -> str:
    """The end of an instance's log, once it has ended (colours left out)."""
    if session.kind != "instance" or terminal_core.is_running(session.id):
        return ""
    from app.features.instances import survivor  # instances build on this module

    text = terminal_core.ANSI.sub("", survivor.tail(session.id)) if survivor.available() else ""
    return text.replace("\r\n", "\n")


def outside() -> list[dict[str, Any]]:
    """The Claude Codes running outside Cairn, with the project of their folder."""
    sessions = transcript_core.outside_sessions(terminal_core.running_pids())
    for session in sessions:
        project = place_core.project_for(session["cwd"])
        session["project"] = _project_chip(project) if project else None
    return sessions


def _native_card(
    thread: codex_history.Thread | None, writer: codex_history.Writer | None = None, *, can_stop: bool = False
) -> dict[str, Any]:
    kind = thread.kind if thread else writer.kind
    cwd = thread.cwd if thread else writer.cwd
    project = place_core.project_for(cwd)
    started = (thread.created if thread else writer.started) or 0
    usage = codex_history.usage(thread) if thread else transcript_core.Usage(model=writer.model)
    saved = bool(thread and usage.transcript)
    return {
        "key": str(thread.id) if thread else f"pid-{writer.pid}",
        "kind": kind,
        "provider": AGENTS[kind],
        "cwd": cwd,
        "title": usage.title or (project.name if project else Path(cwd).name or AGENTS[kind]),
        "project": _project_chip(project) if project else None,
        "usage": usage.as_dict(),
        "running": writer is not None,
        "started": datetime.fromtimestamp(started, UTC).isoformat(),
        "host": codex_history.location(writer) if writer else None,
        "pid": writer.pid if writer else None,
        "process_started": writer.started if writer else None,
        "dedicated": bool(writer and writer.dedicated),
        "cli_session_id": str(thread.id) if thread else None,
        "can_resume": saved and writer is None,
        "can_view": saved and writer is not None,
        "can_stop": can_stop,
        "can_move": saved and can_stop,
    }


def native_outside(writers: list[codex_history.Writer]) -> list[dict[str, Any]]:
    writers_outside = terminal_core.outside_writers(writers)
    available = codex_history.threads({key for writer in writers_outside for key in writer.conversations})
    external = []
    seen = set()
    for writer in writers_outside:
        can_stop = codex_history.can_stop(writer, writers)
        for key in writer.conversations - seen:
            thread = available.get(key)
            if thread and thread.source in codex_history.INTERACTIVE:
                external.append(_native_card(thread, writer, can_stop=can_stop))
                seen.add(key)
        if not writer.conversations:
            external.append(_native_card(None, writer, can_stop=can_stop))
    return external


def agent_activity() -> dict[str, Any]:
    """Live sessions outside Cairn and recent, untracked Codex conversations."""
    writes = codex_history.writers()
    tracked = set(
        db.session.scalars(
            select(ClaudeSession.cli_session_id).where(ClaudeSession.kind.in_(codex_history.CODEX_KINDS))
        )
    )
    live_ids = {key for writer in writes for key in writer.conversations}
    recent = codex_history.threads(limit=50)
    external = native_outside(writes)
    for session in outside():
        external.append(
            {
                **session,
                "key": f"claude-{session['pid']}",
                "kind": "claude",
                "provider": AGENTS["claude"],
                "title": session["usage"]["title"] or Path(session["cwd"]).name,
                "running": True,
                "can_resume": False,
            }
        )
    untracked = [thread for key, thread in recent.items() if key not in live_ids | tracked]
    limits = next(
        (
            found.rate_limits
            for thread in recent.values()
            if thread.kind == "codex" and (found := codex_history.usage(thread)).rate_limits
        ),
        [],
    )
    return {
        "outside": external,
        "saved": [_native_card(thread) for thread in untracked[:25]],
        "codex_limits": limits,
        "claude_limits": limits_core.limits(),
    }


def overview(*, project_id: uuid.UUID | None = None, task_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Cairn's sessions (of a project or a task, or all) and the ones running outside Cairn: all
    of them, or the project's."""
    rows = terminal_core.sessions(project_id=project_id, task_id=task_id)
    mine = [describe(row) for row in rows]
    instances = [
        describe(row)
        for row in terminal_core.sessions(kind="instance", project_id=project_id, limit=30)
        if terminal_core.is_running(row.id)
    ]
    if task_id:
        found = []
    elif project_id:  # the project's own Claude Codes of the owner's terminals, whatever the copy (D-082)
        found = [s for s in outside() if s["project"] and s["project"]["id"] == str(project_id)]
    else:
        found = outside()
    return {
        "sessions": mine,
        "outside": found,
        "instances": instances,
        "limits": limits_core.limits(),
        "notes": main_core.waiting(),
        "running": sum(1 for s in mine if s["running"]) + len(found),
    }


def targets() -> dict[str, Any]:
    """What the launcher offers: the presets, and the projects (with whether Claude can open
    in their folder)."""
    projects = db.session.scalars(
        select(Project)
        .where(Project.deleted_at.is_(None), Project.status != "archived")
        .order_by(Project.name)
    )
    return {
        "limits": limits_core.limits(),
        "providers": [{"id": key, "name": name} for key, name in AGENTS.items()],
        "default_provider": get_setting("agents.default_provider"),
        "ollama_model": get_setting("agents.ollama_model"),
        "worktrees": bool(get_setting("claude.worktrees")),
        "presets": [{"key": key, **info} for key, info in terminal_core.PRESET_INFO.items()],
        "projects": [
            {
                "id": str(p.id),
                "name": p.name,
                "color": p.color,
                "icon": p.icon,
                "folder": p.local_path or "",
                "edit": f"/projects/{p.slug}/edit",
            }
            for p in projects
        ],
    }


# -- clean up (D-092) -----------------------------------------------------------------------------


def clear_ended(kinds: tuple[str, ...] = ("claude", "log")) -> int:
    """Take the ended Claude sessions and log terminals off Cairn's pages, in one undoable step.
    Their conversations stay on the machine: Claude Code keeps them, `claude --resume` finds them."""
    from app.core.db_class.base import utcnow
    from app.core.utils.history import batch
    from app.core.utils.logger import log_action

    rows = list(
        db.session.scalars(
            select(ClaudeSession).where(
                ClaudeSession.deleted_at.is_(None),
                ClaudeSession.kind.in_(kinds),
                ClaudeSession.status == "ended",
            )
        )
    )
    rows = [row for row in rows if not terminal_core.is_running(row.id)]
    if not rows:
        return 0
    with batch():
        now = utcnow()
        for row in rows:
            row.deleted_at = now
        log_action("claude.clear_ended", target_type="claude", meta={"sessions": [str(r.id) for r in rows]})
    return len(rows)


def _undo_clear(row) -> None:
    for raw in (row.meta or {}).get("sessions", []):
        found = db.session.get(ClaudeSession, uuid.UUID(raw))
        if found is not None:
            found.deleted_at = None


def _register() -> None:
    from app.core.utils.history import register_undo

    register_undo("claude.clear_ended", _undo_clear)


_register()
