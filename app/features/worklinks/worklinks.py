"""Work linked from the task and project pages (D-083)."""

from __future__ import annotations

import uuid

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.core.schema.pull_requests import PullConfirm, PullDraft, PullReview, PullSource
from app.core.schema.worklinks import WorkLinkCreate
from app.core.utils.history import batch
from app.core.utils.web import FormErrors, flash_undo, local_path, validate
from app.features.projects import projects_core
from app.features.tasks import tasks_core
from app.features.worklinks import github_work_core, pull_requests_core, worklinks_core

worklinks = Blueprint("worklinks", __name__)


def _back():
    return redirect(local_path(request.form.get("next")) or "/")


@worklinks.post("/work-links")
def add():
    values = {k: request.form.get(k, "") for k in ("target_type", "target_id", "kind", "ref", "note")}
    try:
        with batch() as batch_id:
            worklinks_core.add(validate(WorkLinkCreate, values))
    except FormErrors as exc:
        flash(" ".join(exc.errors.values()), "danger")
    except worklinks_core.WorkLinkError as exc:
        flash(str(exc), "danger")
    else:
        flash_undo("Linked.", batch_id)
    return _back()


@worklinks.post("/work-links/<uuid:link_id>/delete")
def remove(link_id: uuid.UUID):
    try:
        with batch() as batch_id:
            worklinks_core.remove(link_id)
    except worklinks_core.WorkLinkError as exc:
        flash(str(exc), "danger")
    else:
        flash_undo("Link removed.", batch_id)
    return _back()


# -- a task per pull request or issue (D-085) --------------------------------------------------------


@worklinks.get("/projects/<slug>/github")
def github(slug: str):
    try:
        project = projects_core.by_slug(slug)
    except projects_core.ProjectNotFound:
        abort(404)
    return render_template("worklinks/github.html", project=project, found=github_work_core.choices(project))


@worklinks.post("/projects/<slug>/github")
def make_tasks(slug: str):
    try:
        project = projects_core.by_slug(slug)
    except projects_core.ProjectNotFound:
        abort(404)
    try:
        with batch() as batch_id:
            made = github_work_core.make_tasks(project, request.form.getlist("refs")[:200])
    except github_work_core.GithubWorkError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("worklinks.github", slug=slug))
    flash_undo(f"{len(made)} task{'s' if len(made) != 1 else ''} made, each linked.", batch_id)
    return redirect(url_for("projects.detail", slug=slug, tab="tasks"))


def _task(task_id: uuid.UUID):
    try:
        return tasks_core.get_task(task_id)
    except tasks_core.TaskNotFound:
        abort(404)


def _pull_page(task, stage: str, values=None, error: str = "", status: int = 200):
    page = render_template("worklinks/pull_request.html", task=task, stage=stage, pull=values, error=error)
    return page, status


@worklinks.get("/tasks/<uuid:task_id>/pull-request")
def pull_request(task_id: uuid.UUID):
    task = _task(task_id)
    try:
        data = validate(PullSource, {key: request.args.get(key) for key in ("folder", "branch")})
        return _pull_page(task, "source", pull_requests_core.options(task, data))
    except FormErrors as exc:
        return _pull_page(task, "source", error=" ".join(exc.errors.values()), status=422)
    except pull_requests_core.PullRequestError as exc:
        return _pull_page(task, "source", error=str(exc), status=409)


@worklinks.post("/tasks/<uuid:task_id>/pull-request/draft")
def pull_draft(task_id: uuid.UUID):
    task = _task(task_id)
    values = {key: request.form.get(key) for key in ("folder", "branch", "destination")}
    values["base"] = request.form.get("base", "").strip() or None
    try:
        data = validate(PullDraft, values)
        return _pull_page(task, "draft", pull_requests_core.prepare(task, data))
    except FormErrors as exc:
        error, status = " ".join(exc.errors.values()), 422
    except pull_requests_core.PullRequestError as exc:
        error, status = str(exc), 409
    try:
        source = validate(PullSource, {key: values[key] for key in ("folder", "branch")})
        values = {**pull_requests_core.options(task, source), **values}
    except (FormErrors, pull_requests_core.PullRequestError):
        values = None
    return _pull_page(task, "source", values, error, status)


@worklinks.post("/tasks/<uuid:task_id>/pull-request/review")
def pull_review(task_id: uuid.UUID):
    task = _task(task_id)
    values = {key: request.form.get(key, "") for key in ("title", "body", "draft_token")}
    values["draft"] = request.form.get("draft") == "1"
    try:
        data = validate(PullReview, values)
        return _pull_page(task, "review", pull_requests_core.review(task, data))
    except FormErrors as exc:
        error, status = " ".join(exc.errors.values()), 422
    except pull_requests_core.PullRequestError as exc:
        error, status = str(exc), 409
    try:
        values = {**pull_requests_core.draft_facts(task, values["draft_token"]), **values}
    except pull_requests_core.PullRequestError:
        values = None
    return _pull_page(task, "draft", values, error, status)


@worklinks.post("/tasks/<uuid:task_id>/pull-request/edit")
def pull_edit(task_id: uuid.UUID):
    task = _task(task_id)
    try:
        data = validate(PullConfirm, {"confirmation": request.form.get("confirmation")})
        return _pull_page(task, "draft", pull_requests_core.reviewed(task, data.confirmation))
    except FormErrors as exc:
        return _pull_page(task, "draft", error=" ".join(exc.errors.values()), status=422)
    except pull_requests_core.PullRequestError as exc:
        return _pull_page(task, "draft", error=str(exc), status=409)


@worklinks.post("/tasks/<uuid:task_id>/pull-request/confirm")
def pull_confirm(task_id: uuid.UUID):
    task = _task(task_id)
    try:
        data = validate(PullConfirm, {"confirmation": request.form.get("confirmation")})
        values = pull_requests_core.reviewed(task, data.confirmation)
    except FormErrors as exc:
        return _pull_page(task, "review", error=" ".join(exc.errors.values()), status=422)
    except pull_requests_core.PullRequestError as exc:
        return _pull_page(task, "review", error=str(exc), status=409)
    try:
        result = pull_requests_core.confirm(task, data.confirmation)
    except pull_requests_core.PullRequestError as exc:
        return _pull_page(task, "review", values, str(exc), 409)
    action = "Opened and linked" if result["created"] else "Linked"
    flash(f"{action} {result['ref']}.", "success")
    if result["head_changed"]:
        flash("The source branch moved during creation. Review the pull request on GitHub.", "warning")
    return redirect(url_for("tasks.detail", task_id=task_id, tab="git"))
