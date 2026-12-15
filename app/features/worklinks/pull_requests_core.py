"""Prepare and open a task's pull request with the owner's explicit confirmation."""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from flask import current_app
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select

from app.core.db_class.activity import Activity
from app.core.db_class.planning import Task
from app.core.extensions import db
from app.core.schema.pull_requests import PullDraft, PullReview, PullSource
from app.core.schema.worklinks import WorkLinkCreate
from app.core.utils.actor import current_actor
from app.core.utils.history import batch
from app.core.utils.logger import log_action
from app.features.folder import copies_core, programs
from app.features.worklinks import worklinks_core

REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
GITHUB_REMOTE = re.compile(
    r"(?:git@github\.com:|ssh://git@github\.com(?::22)?/|https://github\.com/)"
    r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?",
    re.I,
)
SHA = re.compile(r"[a-f0-9]{40}")
SUBJECT = re.compile(r"^(?:new|add|chg|fix): \[([\w ./-]+)\] (.+)$", re.I)
ATTRIBUTION = re.compile(
    r"(?im)(?:^\s*(?:co-authored-by|assisted-by|generated-by|written-by)\s*:.*\b"
    r"(?:claude|anthropic|codex|openai|chatgpt|copilot|gemini|cursor|ollama|ai)\b"
    r"|\b(?:generated|written|drafted|assisted|co-authored)\s+(?:with|by|using)\s+"
    r"(?:an?\s+)?(?:claude|codex|chatgpt|copilot|gemini|cursor|ollama|ai)\b|@claude\b)"
)
REVIEW_AGE = 30 * 60
GITHUB_HOST = "github.com"


class PullRequestError(ValueError):
    pass


@dataclass(frozen=True)
class Destination:
    remote: str
    head_repo: str
    base_repo: str
    default_branch: str

    @property
    def key(self) -> str:
        return f"{self.remote}:{self.base_repo}"


@dataclass(frozen=True)
class Snapshot:
    folder: str
    remote: str
    branch: str
    head_repo: str
    head_sha: str
    remote_sha: str
    base_repo: str
    base: str
    base_sha: str

    @property
    def push(self) -> bool:
        return self.remote_sha != self.head_sha

    def facts(self) -> dict[str, Any]:
        return {**asdict(self), "push": self.push}


def _owner() -> None:
    if current_actor() != "user":
        raise PullRequestError("Only the owner can prepare or open a pull request.")


def _folder(task: Task, folder: str) -> Path:
    if task.project is None or not task.project.local_path or "\0" in folder:
        raise PullRequestError("Choose a local Git copy of the task’s project.")
    try:
        wanted = Path(folder).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PullRequestError("Choose a local Git copy of the task’s project.") from exc
    if wanted not in copies_core.folders(task.project):
        raise PullRequestError("This folder is outside the task’s project copies.")
    return wanted


def _local_tip(folder: Path, branch: str) -> str:
    ok, _ = programs.git_told(folder, "check-ref-format", f"refs/heads/{branch}")
    sha = programs.git(folder, "rev-parse", "--verify", f"refs/heads/{branch}")
    if not ok or not SHA.fullmatch(sha):
        raise PullRequestError("Choose a local branch with a commit in this copy.")
    return sha


def _repo_name(value: Any) -> str:
    name = value.get("full_name") if isinstance(value, dict) else None
    return name if isinstance(name, str) and REPO.fullmatch(name) else ""


def _destinations(task: Task, folder: Path) -> list[Destination]:
    project_repo = (task.project.github_repo or "").lower()
    result = []
    seen = set()
    for remote in programs.git(folder, "remote").splitlines():
        urls = programs.git(folder, "remote", "get-url", "--push", "--all", "--", remote).splitlines()
        match = GITHUB_REMOTE.fullmatch(urls[0]) if len(urls) == 1 else None
        if not match:
            continue
        name = match[1]
        repo = programs.gh(f"repos/{name}", hostname=GITHUB_HOST)
        if _repo_name(repo).lower() != name.lower():
            continue
        parent = repo.get("parent")
        network = {_repo_name(value).lower() for value in (repo, parent, repo.get("source"))}
        if project_repo and project_repo not in network:
            continue
        for target in (repo, parent):
            base_repo = _repo_name(target)
            default = target.get("default_branch") if base_repo else None
            key = (name.lower(), base_repo.lower())
            if default and key not in seen:
                result.append(Destination(remote, repo["full_name"], base_repo, default))
                seen.add(key)
    return result


def options(task: Task, data: PullSource) -> dict[str, Any]:
    _owner()
    folder = _folder(task, data.folder)
    _local_tip(folder, data.branch)
    destinations = _destinations(task, folder)
    if not destinations:
        raise PullRequestError("No matching GitHub push remote was found. Check the remotes and gh sign-in.")
    return {
        "folder": str(folder),
        "branch": data.branch,
        "destinations": [{**asdict(item), "key": item.key} for item in destinations],
    }


def _tip(repo: str, branch: str) -> str:
    rows = programs.gh(f"repos/{repo}/git/matching-refs/heads/{quote(branch)}", hostname=GITHUB_HOST)
    if not isinstance(rows, list):
        raise PullRequestError(f"GitHub could not read {repo}:{branch}.")
    for row in rows:
        if row.get("ref") == f"refs/heads/{branch}":
            sha = row.get("object", {}).get("sha", "")
            if SHA.fullmatch(sha):
                return sha
            raise PullRequestError(f"GitHub did not return a commit for {repo}:{branch}.")
    return ""


def _log(task: Task, action: str, *, done: bool, **meta: Any) -> None:
    with batch():
        log_action(
            action,
            target_type="task",
            target_id=task.id,
            level="info" if done else "warning",
            meta={"done": done, **meta},
        )


def _subjects(task: Task, plan: Snapshot) -> list[str]:
    folder = Path(plan.folder)
    if not programs.git(folder, "cat-file", "-t", plan.base_sha):
        ok, _ = programs.git_told(
            folder,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--",
            f"https://github.com/{plan.base_repo}.git",
            plan.base_sha,
        )
        _log(task, "git.fetch", done=ok, repo=plan.base_repo, sha=plan.base_sha)
        if not ok:
            raise PullRequestError("Fetch the target branch to bring its commit here, then try again.")
    ok, _ = programs.git_told(folder, "merge-base", plan.base_sha, plan.head_sha)
    if not ok:
        raise PullRequestError("The branches need a common history. Fetch their history and try again.")
    commits = programs.git(
        folder,
        "log",
        "--reverse",
        "--format=%H%x1f%s",
        f"{plan.base_sha}..{plan.head_sha}",
        "--",
    ).splitlines()
    if not commits:
        raise PullRequestError("There are no commits on this branch beyond the selected target.")
    return [line.partition("\x1f")[2] for line in commits]


def _copy(task: Task, subjects: list[str]) -> tuple[str, str]:
    title = " ".join(task.title.split())
    if not title or ATTRIBUTION.search(title):
        allowed = (subject for subject in subjects if subject and not ATTRIBUTION.search(subject))
        title = next(allowed, "Update the project")
    areas: dict[str, list[str]] = {}
    for subject in subjects:
        if not subject or ATTRIBUTION.search(subject):
            continue
        match = SUBJECT.fullmatch(subject)
        area, words = match.groups() if match else ("Changes", subject)
        areas.setdefault(area[:1].upper() + area[1:], []).append(f"- {words[:500]}")
    sections = ["## What changes"]
    sections.extend(f"**{area}**\n\n" + "\n".join(items) for area, items in areas.items())
    return title[:256], "\n\n".join(sections)


def _signer(stage: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt=f"cairn.pull-request.{stage}")


def _decode(task: Task, token: str, stage: str) -> tuple[Snapshot, dict[str, Any]]:
    try:
        data = _signer(stage).loads(token, max_age=REVIEW_AGE)
    except BadData as exc:
        raise PullRequestError("This pull request form is invalid or expired. Start a new preview.") from exc
    if data["task"] != str(task.id):
        raise PullRequestError("This pull request form belongs to another task.")
    return Snapshot(**data["plan"]), data


def prepare(task: Task, data: PullDraft) -> dict[str, Any]:
    _owner()
    folder = _folder(task, data.folder)
    sha = _local_tip(folder, data.branch)
    chosen = next((item for item in _destinations(task, folder) if item.key == data.destination), None)
    if chosen is None:
        raise PullRequestError("Choose one of this copy’s GitHub destinations.")
    base = data.base or chosen.default_branch
    ok, _ = programs.git_told(folder, "check-ref-format", f"refs/heads/{base}")
    if not ok:
        raise PullRequestError("Choose a valid target branch.")
    if chosen.head_repo.lower() == chosen.base_repo.lower() and data.branch == base:
        raise PullRequestError("Choose a different target branch.")
    base_sha = _tip(chosen.base_repo, base)
    if not base_sha:
        raise PullRequestError("That target branch does not exist on GitHub.")
    remote_sha = _tip(chosen.head_repo, data.branch)
    plan = Snapshot(
        str(folder),
        chosen.remote,
        data.branch,
        chosen.head_repo,
        sha,
        remote_sha,
        chosen.base_repo,
        base,
        base_sha,
    )
    title, body = _copy(task, _subjects(task, plan))
    return {
        **plan.facts(),
        "title": title,
        "body": body[:20000],
        "draft": True,
        "draft_token": _signer("draft").dumps({"task": str(task.id), "plan": asdict(plan)}),
    }


def draft_facts(task: Task, draft_token: str) -> dict[str, Any]:
    _owner()
    plan, _ = _decode(task, draft_token, "draft")
    return plan.facts()


def review(task: Task, data: PullReview) -> dict[str, Any]:
    _owner()
    plan, _ = _decode(task, data.draft_token, "draft")
    body = data.body.replace("\r\n", "\n").replace("\r", "\n")
    if ATTRIBUTION.search(data.title) or ATTRIBUTION.search(body):
        raise PullRequestError("Remove AI attribution from the title or body before continuing.")
    payload = {"title": data.title, "body": body, "draft": data.draft, "base": plan.base, "head": plan.branch}
    if plan.head_repo.lower() != plan.base_repo.lower():
        owner, repo = plan.head_repo.split("/")
        payload.update(head=f"{owner}:{plan.branch}", head_repo=repo)
    confirmation = _signer("confirm").dumps(
        {
            "task": str(task.id),
            "plan": asdict(plan),
            "payload": payload,
            "approval": uuid.uuid4().hex,
        }
    )
    return {**plan.facts(), **payload, "confirmation": confirmation}


def reviewed(task: Task, confirmation: str) -> dict[str, Any]:
    _owner()
    plan, data = _decode(task, confirmation, "confirm")
    return {
        **plan.facts(),
        **data["payload"],
        "confirmation": confirmation,
        "draft_token": _signer("draft").dumps({"task": str(task.id), "plan": asdict(plan)}),
    }


def _same_ref(value: dict, repo: str, branch: str) -> bool:
    return value.get("ref") == branch and _repo_name(value.get("repo")).lower() == repo.lower()


def _existing(plan: Snapshot, payload: dict[str, Any]) -> dict | None:
    owner = plan.head_repo.split("/")[0]
    rows = programs.gh(
        f"repos/{plan.base_repo}/pulls",
        "state=open",
        f"head={owner}:{plan.branch}",
        f"base={plan.base}",
        hostname=GITHUB_HOST,
    )
    if not isinstance(rows, list):
        raise PullRequestError("GitHub could not check for an existing pull request.")
    for row in rows:
        head = row.get("head") or {}
        if not _same_ref(head, plan.head_repo, plan.branch) or not _same_ref(
            row.get("base") or {}, plan.base_repo, plan.base
        ):
            continue
        if (
            head.get("sha") == plan.head_sha
            and row.get("title") == payload["title"]
            and (row.get("body") or "") == payload["body"]
            and row.get("draft") == payload["draft"]
        ):
            return row
        raise PullRequestError(f"Pull request #{row['number']} is already open for these branches on GitHub.")
    return None


def _link(task: Task, plan: Snapshot, row: dict, approval: str, *, created: bool) -> dict[str, Any]:
    number = row.get("number")
    if type(number) is not int or number < 1:
        raise PullRequestError("GitHub did not return the pull request number. Check GitHub before retrying.")
    ref = f"{plan.base_repo}#{number}"
    result = {
        "ref": ref,
        "url": f"https://github.com/{plan.base_repo}/pull/{number}",
        "created": created,
        "head_changed": (row.get("head") or {}).get("sha") != plan.head_sha,
    }
    with batch():
        for kind, value in (("branch", plan.branch), ("pull", ref)):
            worklinks_core.add(WorkLinkCreate(target_type="task", target_id=task.id, kind=kind, ref=value))
        log_action(
            "git.pull_request.create" if created else "git.pull_request.link",
            target_type="task",
            target_id=task.id,
            meta={
                "pull": ref,
                "base": plan.base,
                "sha": plan.head_sha,
                "draft": row.get("draft"),
                "approval": approval,
                "result": result,
            },
        )
    return result


def confirm(task: Task, confirmation: str) -> dict[str, Any]:
    _owner()
    plan, data = _decode(task, confirmation, "confirm")
    payload = data["payload"]
    approval = data["approval"]
    previous = db.session.scalar(
        select(Activity.meta)
        .where(
            Activity.target_type == "task",
            Activity.target_id == str(task.id),
            Activity.meta["approval"].as_string() == approval,
        )
        .limit(1)
    )
    if previous:
        return {**previous["result"], "created": False}
    folder = _folder(task, plan.folder)
    if not any(
        (item.remote, item.head_repo, item.base_repo) == (plan.remote, plan.head_repo, plan.base_repo)
        for item in _destinations(task, folder)
    ):
        raise PullRequestError("The GitHub destination changed. Start a new preview.")
    existing = _existing(plan, payload)
    if existing is not None:
        return _link(task, plan, existing, approval, created=False)
    if _local_tip(folder, plan.branch) != plan.head_sha or _tip(plan.base_repo, plan.base) != plan.base_sha:
        raise PullRequestError("A branch changed after the preview. Start a new preview.")
    remote_sha = _tip(plan.head_repo, plan.branch)
    if remote_sha not in {plan.remote_sha, plan.head_sha}:
        raise PullRequestError("The remote source branch changed after the preview. Start a new preview.")
    pushed = remote_sha != plan.head_sha
    if pushed:
        ok, _ = programs.git_told(
            folder,
            "-c",
            f"remote.{plan.remote}.mirror=false",
            "push",
            "--no-follow-tags",
            "--no-push-option",
            "--recurse-submodules=no",
            "--",
            plan.remote,
            f"{plan.head_sha}:refs/heads/{plan.branch}",
        )
        _log(task, "git.push", done=ok, repo=plan.head_repo, branch=plan.branch, sha=plan.head_sha)
        if not ok:
            raise PullRequestError("Git could not confirm the push. Check the remote branch before retrying.")
        if _tip(plan.head_repo, plan.branch) != plan.head_sha:
            raise PullRequestError("Git reported a successful push, but GitHub could not verify the branch.")
        if _tip(plan.base_repo, plan.base) != plan.base_sha:
            raise PullRequestError("The branch was pushed. The target changed. Start a new preview.")
    row = programs.gh(f"repos/{plan.base_repo}/pulls", method="POST", payload=payload, hostname=GITHUB_HOST)
    if isinstance(row, dict) and row.get("number"):
        return _link(task, plan, row, approval, created=True)
    _log(task, "git.pull_request.create", done=False, repo=plan.base_repo, branch=plan.branch)
    row = _existing(plan, payload)
    if row is not None:
        return _link(task, plan, row, approval, created=False)
    raise PullRequestError("The branch is on GitHub. Pull request creation was unconfirmed. Try again.")
