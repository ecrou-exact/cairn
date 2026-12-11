"""Claude pages (D-050): the overview of every Claude Code session, a session's terminal,
and the stream of its output."""

from __future__ import annotations

import json
import secrets
import time
import uuid
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)

from app.core.agents import AGENTS
from app.core.schema.claude import (
    AgentResume,
    CodexStart,
    OutsideAgent,
    OutsideStop,
    ResumeStart,
    SessionLink,
    SessionStart,
)
from app.core.security.headers import allow_own_frame, csp_terminal
from app.core.utils.events import latest_event_id
from app.core.utils.history import batch
from app.core.utils.settings import get_setting
from app.core.utils.web import FormErrors, flash_undo, local_path, validate
from app.features.changesets import changesets_core
from app.features.claude import claude_core, main_core, terminal_core, tools_core, worktrees_core
from app.features.graph.graph import with_graph_csp
from app.features.projects import projects_core

claude = Blueprint("claude", __name__)
codex = Blueprint("codex", __name__)
agents = Blueprint("agents", __name__)

KEEP_ALIVE = 15.0


def with_terminal_csp(response, nonce: str):
    response.headers["Content-Security-Policy"] = csp_terminal(nonce)
    return response


@claude.get("/claude")
def index():
    after = latest_event_id()
    return render_template(
        "claude/index.html",
        overview=claude_core.overview(),
        proposals=changesets_core.waiting(),
        events_after=after,
    )


@codex.get("/codex", endpoint="index")
def codex_index():
    after = latest_event_id()
    page = claude_core.codex_sessions(request.args)
    return render_template("codex/index.html", page=page, events_after=after)


@agents.get("/agents", endpoint="index")
def agent_index():
    after = latest_event_id()
    return render_template(
        "agents/index.html",
        page=claude_core.agent_sessions(request.args),
        activity=claude_core.agent_activity(),
        events_after=after,
        assistant=main_core.running(),
    )


@agents.post("/agents/sessions")
def start_agent():
    values = {key: request.form.get(key) or None for key in ("project_id", "task_id", "provider", "model")}
    values["provider"] = values["provider"] or get_setting("agents.default_provider")
    values["with_brief"] = bool(values["task_id"])
    back = local_path(request.form.get("next")) or url_for("agents.index")
    try:
        row = terminal_core.start(validate(SessionStart, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    else:
        return redirect(url_for("agents.session", session_id=row.id))
    return redirect(back)


@codex.post("/codex/sessions")
def start_codex():
    values = {key: request.form.get(key) or None for key in ("project_id", "task_id")}
    back = local_path(request.form.get("next")) or url_for("codex.index")
    try:
        session = terminal_core.start_codex(validate(CodexStart, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    else:
        return redirect(url_for("codex.session", session_id=session.id))
    return redirect(back)


@claude.post("/claude/worktrees/<uuid:worktree_id>/remove")
def remove_worktree(worktree_id: uuid.UUID):
    """Remove a worktree's folder (its branch stays)."""
    try:
        row = worktrees_core.remove(worktree_id)
    except worktrees_core.WorktreeError as exc:
        flash(str(exc), "danger")
    else:
        flash(f"Removed. The branch {row.branch} and its commits stay.", "success")
    return redirect(local_path(request.form.get("next")) or url_for("claude.index"))


@claude.post("/claude/clean")
def clean():
    """Ended sessions off the page; their conversations stay in Claude Code (D-092)."""
    with batch() as batch_id:
        count = claude_core.clear_ended()
    if count:
        flash_undo(
            f"{count} ended session{'s' if count != 1 else ''} cleared; Claude Code keeps the conversations.",
            batch_id,
        )
    else:
        flash("No ended session to clear.", "info")
    return redirect(url_for("claude.index"))


@agents.post("/agents/clean")
def clean_agents():
    with batch() as batch_id:
        count = claude_core.clear_ended(tuple(AGENTS))
    if count:
        flash_undo(f"Cleared {count} ended session{'s' if count != 1 else ''}.", batch_id)
    else:
        flash("No ended sessions to clear.", "info")
    return redirect(url_for("agents.index"))


@agents.post("/agents/assistant", endpoint="open_assistant")
@claude.post("/claude/main")
def open_main():
    """Go to Cairn's own Claude, opening it if needed (D-060)."""
    try:
        session = main_core.open_main()
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("agents.index" if request.blueprint == "agents" else "claude.index"))
    endpoint = (
        "agents.session" if request.blueprint == "agents" or session.kind != "claude" else "claude.session"
    )
    return redirect(url_for(endpoint, session_id=session.id))


@claude.get("/claude/tools")
def tools():
    """What Claude can use, and what it used (D-072)."""
    q, kind = request.args.get("q", "")[:100], request.args.get("kind", "")
    kind = kind if kind in tools_core.KINDS else ""
    return render_template("claude/tools.html", overview=tools_core.overview(q, kind), q=q, kind=kind)


@agents.get("/agents/live", endpoint="live")
@claude.get("/claude/live")
def live():
    """Live activity of local agents (D-059, D-113)."""
    key = request.args.get("session", "")[:64]
    try:
        shown = claude_core.describe(terminal_core.get(uuid.UUID(key)))
    except (ValueError, terminal_core.TerminalError):  # one outside Cairn, or all of them
        shown = None
    return with_graph_csp(
        make_response(
            render_template(
                "claude/live.html",
                session=key,
                shown=shown,
                events_after=latest_event_id(),
            )
        )
    )


@agents.get("/agents/sessions/<uuid:session_id>", endpoint="session")
@codex.get("/codex/sessions/<uuid:session_id>", endpoint="session")
@claude.get("/claude/sessions/<uuid:session_id>")
def session(session_id: uuid.UUID):
    try:
        row = terminal_core.get(session_id)
    except terminal_core.TerminalError:
        abort(404)
    if request.blueprint == "agents" and row.kind not in AGENTS:
        abort(404)
    if request.blueprint == "codex" and row.kind != "codex":
        abort(404)
    if row.kind in ("codex", "ollama"):
        if request.blueprint == "claude":
            return redirect(url_for("agents.session", session_id=session_id))
        terminal_core.reconcile_session(row)
    nonce = secrets.token_urlsafe(16)
    page = render_template(
        "claude/session.html",
        session=claude_core.describe(row),
        log=claude_core.ended_log(row),
        **({"dock": False} if main_core.is_main(row) else {}),  # already on the page
        targets=claude_core.targets() if row.kind in AGENTS else None,
        back=_came_from(row),
        nonce=nonce,
        events_after=latest_event_id(),
    )
    return with_terminal_csp(make_response(page), nonce)


def _came_from(row) -> str:
    """Where the owner came from, on this site; else the session's project, else the Claude page."""
    came = urlsplit(request.referrer or "")
    if came.netloc == request.host and came.path != request.path:
        found = local_path(came.path + (f"?{came.query}" if came.query else ""))
        if found:
            return found
    described = claude_core.describe(row)
    if request.blueprint == "agents" or row.kind in ("codex", "ollama"):
        if described["task"]:
            return url_for("tasks.detail", task_id=row.task_id, tab="ai")
        if described["project"]:
            return url_for("projects.detail", slug=described["project"]["slug"], tab="ai")
        return url_for("agents.index")
    if described["project"]:
        return url_for("projects.detail", slug=described["project"]["slug"], tab="claude")
    return url_for("claude.index")


@claude.get("/claude/sessions/<uuid:session_id>/panel")
def panel(session_id: uuid.UUID):
    """A session's terminal alone, for the dock's frame (D-063)."""
    try:
        row = terminal_core.get(session_id)
    except terminal_core.TerminalError:
        abort(404)
    nonce = secrets.token_urlsafe(16)
    page = make_response(render_template("claude/panel.html", session=row, nonce=nonce))
    return allow_own_frame(with_terminal_csp(page, nonce))


def _stream(session_id: uuid.UUID, after: int, lifetime: float):
    """`id: <seq>` + `data: {"t": text}` per batch of output; `event: end` once it has ended.
    The stream closes after `lifetime` and the browser resumes with Last-Event-ID."""
    yield f"retry: 1500\nid: {after}\n: connected\n\n"
    started = last = time.monotonic()
    while True:
        chunks, ended = terminal_core.output(session_id, after, wait=1.0 if lifetime else 0.0)
        if chunks:
            after = chunks[-1][0]
            yield f"id: {after}\ndata: {json.dumps({'t': ''.join(text for _, text in chunks)})}\n\n"
            last = time.monotonic()
        if ended:
            yield "event: end\ndata: {}\n\n"
            return
        now = time.monotonic()
        if now - started >= lifetime:
            return
        if now - last >= KEEP_ALIVE:
            yield ": keep-alive\n\n"
            last = now


@claude.get("/claude/sessions/<uuid:session_id>/stream")
def stream(session_id: uuid.UUID):
    raw = request.headers.get("Last-Event-ID") or request.args.get("after") or "0"
    after = int(raw) if raw.isdigit() else 0
    body = _stream(session_id, after, float(current_app.config["SSE_LIFETIME_SECONDS"]))
    return Response(
        stream_with_context(body),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@claude.post("/claude/sessions")
def start():
    """Open Claude Code from a project's or a task's Claude tab, or free in a folder (form)."""
    values = {key: request.form.get(key) or None for key in ("project_id", "task_id", "folder")}
    values["with_brief"] = request.form.get("with_brief") == "1"
    if request.form.get("worktree") in ("0", "1"):
        values["worktree"] = request.form["worktree"] == "1"
    back = local_path(request.form.get("next")) or url_for("claude.index")
    try:
        session = terminal_core.start(validate(SessionStart, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
        return redirect(back)
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
        return redirect(back)
    return redirect(url_for("claude.session", session_id=session.id))


@agents.post("/agents/sessions/<uuid:session_id>/stop", endpoint="stop")
@claude.post("/claude/sessions/<uuid:session_id>/stop")
def stop(session_id: uuid.UUID):
    try:
        terminal_core.stop(session_id)
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    return redirect(
        url_for(
            "agents.session" if request.blueprint == "agents" else "claude.session", session_id=session_id
        )
    )


@claude.post("/claude/resume")
def resume():
    """Open a conversation found on the machine in Cairn's terminal (form)."""
    values = {key: request.form.get(key) or None for key in ("cli_session_id", "cwd")}
    values["take_over"] = request.form.get("take_over") == "1"
    try:
        session = terminal_core.resume(validate(ResumeStart, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
        return redirect(url_for("claude.index"))
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("claude.index"))
    return redirect(url_for("claude.session", session_id=session.id))


@agents.post("/agents/resume")
def resume_agent():
    values = {key: request.form.get(key) or None for key in ("provider", "cli_session_id", "cwd")}
    try:
        session = terminal_core.resume_agent(validate(AgentResume, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    else:
        return redirect(url_for("agents.session", session_id=session.id))
    return redirect(local_path(request.form.get("next")) or url_for("agents.index"))


@claude.post("/claude/sessions/<uuid:session_id>/link")
def link(session_id: uuid.UUID):
    """Link a session to a project, a new one, or none (form)."""
    back = redirect(url_for("claude.session", session_id=session_id))
    values = {key: request.form.get(key) or None for key in ("project_id", "name", "folder")}
    values["read"] = request.form.get("read") == "1"
    try:
        _, reader = terminal_core.link(session_id, validate(SessionLink, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
        return back
    except (terminal_core.TerminalError, projects_core.ProjectError) as exc:
        flash(str(exc), "danger")
        return back
    return redirect(url_for("claude.session", session_id=reader.id)) if reader else back


@claude.post("/claude/outside/view")
def view_outside():
    """Read the conversation of a Claude Code running outside Cairn (form)."""
    values = {key: request.form.get(key) for key in ("pid", "started")}
    try:
        session = terminal_core.view_outside(validate(OutsideStop, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
        return redirect(url_for("claude.index"))
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("claude.index"))
    return redirect(url_for("claude.session", session_id=session.id))


@claude.post("/claude/outside/stop")
def stop_outside():
    """Close a Claude Code running outside Cairn (form)."""
    values = {key: request.form.get(key) for key in ("pid", "started")}
    try:
        terminal_core.stop_outside(validate(OutsideStop, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("claude.index"))


@agents.post("/agents/outside/<any(view,stop,move):action>")
def outside_agent(action: str):
    values = {key: request.form.get(key) for key in ("pid", "started", "provider", "cli_session_id")}
    values["cli_session_id"] = values["cli_session_id"] or None
    try:
        session = terminal_core.outside_agent_action(validate(OutsideAgent, values), action)
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except terminal_core.TerminalError as exc:
        flash(str(exc), "danger")
    else:
        if session is not None:
            endpoint = "claude.session" if session.kind == "log" else "agents.session"
            return redirect(url_for(endpoint, session_id=session.id))
    return redirect(local_path(request.form.get("next")) or url_for("agents.index"))
