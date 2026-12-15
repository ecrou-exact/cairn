"""Work linked to a project or a task (D-083)."""

from __future__ import annotations

import uuid

from flask import jsonify, request
from pydantic import ValidationError

from app.api import ApiError, api_blueprint, body
from app.core.schema.pull_requests import PullConfirm, PullDraft, PullReview, PullSource
from app.core.schema.worklinks import WorkLinkCreate
from app.features.tasks import tasks_core
from app.features.worklinks import pull_requests_core, worklinks_core

worklinks_api = api_blueprint("worklinks_api")


@worklinks_api.get("/<any(project, task):target_type>s/<uuid:target_id>/work")
def list_links(target_type: str, target_id: uuid.UUID):
    """Its own links, what Cairn made for it, and what comes from its parents and project."""
    try:
        return jsonify(worklinks_core.for_target(target_type, target_id))
    except worklinks_core.WorkLinkError as exc:
        raise ApiError(str(exc), 404) from exc


@worklinks_api.post("/work-links")
def add_link():
    try:
        link = worklinks_core.add(body(WorkLinkCreate))
    except worklinks_core.WorkLinkError as exc:
        raise ApiError(str(exc), 404) from exc
    return jsonify(id=str(link.id)), 201


@worklinks_api.delete("/work-links/<uuid:link_id>")
def remove_link(link_id: uuid.UUID):
    try:
        worklinks_core.remove(link_id)
    except worklinks_core.WorkLinkError as exc:
        raise ApiError(str(exc), 404) from exc
    return "", 204


def _pull_action(task_id, action, data):
    try:
        return action(tasks_core.get_task(task_id), data)
    except tasks_core.TaskNotFound as exc:
        raise ApiError(str(exc), 404) from exc
    except pull_requests_core.PullRequestError as exc:
        raise ApiError(str(exc), 409) from exc


@worklinks_api.get("/tasks/<uuid:task_id>/pull-request")
def pull_request(task_id: uuid.UUID):
    try:
        data = PullSource.model_validate(request.args.to_dict())
    except ValidationError as exc:
        raise ApiError("Provide the Git copy folder and branch.", 422) from exc
    return jsonify(_pull_action(task_id, pull_requests_core.options, data))


@worklinks_api.post("/tasks/<uuid:task_id>/pull-request/draft")
def pull_draft(task_id: uuid.UUID):
    return jsonify(_pull_action(task_id, pull_requests_core.prepare, body(PullDraft)))


@worklinks_api.post("/tasks/<uuid:task_id>/pull-request/review")
def pull_review(task_id: uuid.UUID):
    return jsonify(_pull_action(task_id, pull_requests_core.review, body(PullReview)))


@worklinks_api.post("/tasks/<uuid:task_id>/pull-request/edit")
def pull_edit(task_id: uuid.UUID):
    return jsonify(_pull_action(task_id, pull_requests_core.reviewed, body(PullConfirm).confirmation))


@worklinks_api.post("/tasks/<uuid:task_id>/pull-request/confirm")
def pull_confirm(task_id: uuid.UUID):
    result = _pull_action(task_id, pull_requests_core.confirm, body(PullConfirm).confirmation)
    return jsonify(result), 201 if result["created"] else 200
