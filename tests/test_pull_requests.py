"""The task Git tab prepares an exact pull request and writes only on confirmation."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.db_class.activity import Activity
from app.core.extensions import db
from app.core.schema.planning import ProjectCreate, TaskCreate
from app.core.schema.worklinks import WorkLinkCreate
from app.core.utils.actor import acting_as
from app.features.claude import claude_core
from app.features.folder import programs
from app.features.instances import found_core
from app.features.projects import projects_core
from app.features.recap import facts_core
from app.features.tasks import tasks_core
from app.features.worklinks import pull_requests_core, worklinks_core
from tests.test_folder import FORK, _clone, _git

FORK_REPO = {"full_name": "me/loo", "default_branch": "main"}
PARENT_REPO = {"full_name": "Look/loo", "default_branch": "development"}
BRANCH = "feature/tree"
TITLE = "Trees: load the canopy"
BODY = "## What changes\n\n**Trees**\n\n- Load the canopy.  \n- Keep <old> records.\n"


@pytest.fixture()
def work(app, monkeypatch, tmp_path):
    repo = _clone(tmp_path / "loo", FORK)
    base = programs.git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-c", BRANCH)
    _git(repo, "commit", "--allow-empty", "-qm", "add: [trees] load the canopy")
    head = programs.git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "main")
    _git(repo, "tag", "keep-local", head)
    _git(repo, "branch", "keep-local", head)
    _git(repo, "config", "push.followTags", "true")
    _git(tmp_path, "clone", "--bare", str(repo), "remote.git")
    remote = tmp_path / "remote.git"
    _git(remote, "update-ref", "-d", f"refs/heads/{BRANCH}")
    _git(remote, "update-ref", "-d", "refs/heads/keep-local")
    _git(remote, "update-ref", "-d", "refs/tags/keep-local")
    _git(repo, "config", "remote.fork.mirror", "true")
    with app.app_context():
        project = projects_core.create(
            ProjectCreate(name="Loo", local_path=str(repo), github_repo="Look/loo")
        )
        task = tasks_core.create(
            TaskCreate(title=TITLE, project_id=project.id, description_md="A private planning detail.")
        )
        worklinks_core.add(WorkLinkCreate(target_type="task", target_id=task.id, kind="branch", ref=BRANCH))
        task_id = task.id
    data = SimpleNamespace(
        folder=repo,
        remote=remote,
        base=base,
        head=head,
        task=task_id,
        writes=[],
        pushes=[],
        reject_create=False,
        lose_response=False,
        target_tip=base,
        prs=[],
    )
    monkeypatch.setattr(facts_core, "repositories", list)
    monkeypatch.setattr(found_core, "_containers", list)
    monkeypatch.setattr(found_core, "_listeners", dict)
    monkeypatch.setattr(claude_core, "outside", list)
    found_core._kept.clear()

    def gh(path, *fields, method="GET", payload=None, hostname=None):
        if path == "repos/me/loo":
            return {**FORK_REPO, "parent": PARENT_REPO, "source": PARENT_REPO}
        if "/git/matching-refs/heads/" in path:
            target, branch = path.removeprefix("repos/").split("/git/matching-refs/heads/")
            if target == "me/loo":
                sha = programs.git(remote, "show-ref", "--hash", "--verify", f"refs/heads/{branch}")
            else:
                sha = data.target_tip if branch == "development" else ""
            return [{"ref": f"refs/heads/{branch}", "object": {"sha": sha}}] if sha else []
        if path.endswith("/pulls") and method == "POST":
            assert hostname == "github.com"
            data.writes.append((path, payload))
            if data.reject_create:
                return None
            row = {
                **payload,
                "number": 17,
                "state": "open",
                "html_url": f"https://github.com/{path[6:-1]}/17",
                "head": {"ref": BRANCH, "sha": head, "repo": FORK_REPO},
                "base": {"ref": payload["base"], "repo": {"full_name": path.removeprefix("repos/")[:-6]}},
            }
            data.prs.append(row)
            return None if data.lose_response else row
        if path.endswith("/pulls"):
            return data.prs
        if path.endswith("/pulls/17") and data.prs:
            return data.prs[0]
        return None

    git_told = programs.git_told

    def local_push(folder, *args):
        if "push" not in args:
            return git_told(folder, *args)
        data.pushes.append(args)
        assert args[-2] == "fork"
        assert args.index("--") == len(args) - 3
        _git(data.folder, "remote", "set-url", "--push", "fork", str(remote))
        try:
            return git_told(folder, *args)
        finally:
            _git(data.folder, "config", "--unset", "remote.fork.pushurl")

    monkeypatch.setattr(programs, "gh", gh)
    monkeypatch.setattr(programs, "git_told", local_push)
    return data


def _route(work, suffix="", *, api=True):
    return f"{'/api' if api else ''}/tasks/{work.task}/pull-request{suffix}"


def _source(work):
    return {"folder": str(work.folder), "branch": BRANCH}


def _prepare(client, work, destination="fork:Look/loo"):
    response = client.post(_route(work, "/draft"), json={**_source(work), "destination": destination})
    assert response.status_code == 200, response.json
    return response.json


def _review(client, work, *, destination="fork:Look/loo", draft=False):
    prepared = _prepare(client, work, destination)
    response = client.post(
        _route(work, "/review"),
        json={"draft_token": prepared["draft_token"], "title": TITLE, "body": BODY, "draft": draft},
    )
    assert response.status_code == 200, response.json
    return response.json


def _field(page, name):
    return re.search(f'name="{name}" value="([^"]+)"', page.get_data(as_text=True))[1]


def _confirmed(client, work, review):
    return client.post(_route(work, "/confirm"), json={"confirmation": review["confirmation"]})


def test_task_git_tab_prepares_and_reviews_without_writes(app, signed_in, work):
    page = signed_in.get(f"/tasks/{work.task}?tab=git")
    assert b"Create pull request" in page.data
    url = _route(work, api=False)
    page = signed_in.get(url, query_string=_source(work))
    assert page.status_code == 200 and b"fork:Look/loo" in page.data and b"fork:me/loo" in page.data
    page = signed_in.post(
        f"{url}/draft",
        data={**_source(work), "destination": "fork:Look/loo", "base": "development"},
    )
    assert page.status_code == 200 and b"**Trees**" in page.data and b"- load the canopy" in page.data
    assert b"private planning detail" not in page.data
    page = signed_in.post(
        f"{url}/review",
        data={"draft_token": _field(page, "draft_token"), "title": TITLE, "body": BODY, "draft": "1"},
    )
    assert page.status_code == 200 and b"Confirm push and open pull request" in page.data
    assert TITLE.encode() in page.data and b"Draft" in page.data and work.head.encode() in page.data
    assert work.pushes == work.writes == []
    confirmation = _field(page, "confirmation")
    edited = signed_in.post(f"{url}/edit", data={"confirmation": confirmation})
    assert edited.status_code == 200 and b"Keep &lt;old&gt; records." in edited.data
    page = signed_in.post(f"{url}/confirm", data={"confirmation": confirmation}, follow_redirects=True)
    assert b"Opened and linked Look/loo#17" in page.data
    assert work.writes == [
        (
            "repos/Look/loo/pulls",
            {
                "title": TITLE,
                "body": BODY,
                "base": "development",
                "head": f"me:{BRANCH}",
                "head_repo": "loo",
                "draft": True,
            },
        )
    ]
    assert work.pushes[0][-1] == f"{work.head}:refs/heads/{BRANCH}"
    assert programs.git(work.folder, "branch", "--show-current") == "main"
    assert (
        programs.git(work.remote, "for-each-ref", "--format=%(refname)")
        == f"refs/heads/{BRANCH}\nrefs/heads/main"
    )
    with app.app_context():
        links = worklinks_core.for_target("task", work.task, deep=False)["own"]
        assert ("pull", "Look/loo#17") in {(link["kind"], link["ref"]) for link in links}
        actions = db.session.scalars(
            select(Activity.action).where(Activity.target_id == str(work.task))
        ).all()
        assert "git.push" in actions and "git.pull_request.create" in actions


def test_same_repo_and_already_pushed(signed_in, work):
    _git(work.remote, "update-ref", f"refs/heads/{BRANCH}", work.head)
    review = _review(signed_in, work, destination="fork:me/loo")
    assert not review["push"]
    response = _confirmed(signed_in, work, review)
    assert response.status_code == 201 and response.json["ref"] == "me/loo#17"
    work.prs.clear()  # a completed approval stays used after the PR leaves the open list
    assert _confirmed(signed_in, work, review).status_code == 200
    assert work.writes == [
        ("repos/me/loo/pulls", {"title": TITLE, "body": BODY, "base": "main", "head": BRANCH, "draft": False})
    ]
    assert work.pushes == []


@pytest.mark.parametrize("changed", ["local", "base", "remote", "destination"])
def test_changed_previews_require_new_confirmation(signed_in, work, changed):
    review = _review(signed_in, work)
    if changed == "local":
        _git(work.folder, "branch", "-f", BRANCH, work.base)
    elif changed == "base":
        work.target_tip = work.head
    elif changed == "remote":
        _git(work.remote, "update-ref", f"refs/heads/{BRANCH}", work.base)
    else:
        _git(work.folder, "remote", "set-url", "--push", "fork", "https://github.com/other/loo.git")
    response = _confirmed(signed_in, work, review)
    assert response.status_code == 409 and "new preview" in response.json["error"]
    assert work.pushes == work.writes == []


def test_confirmation_is_bound_to_the_task_and_owner(app, client, signed_in, work):
    prepared = _prepare(signed_in, work)
    review = _review(signed_in, work)
    altered = {**review, "confirmation": review["confirmation"] + "x"}
    for data in (prepared["draft_token"], altered["confirmation"]):
        assert _confirmed(signed_in, work, {"confirmation": data}).status_code == 409
    with app.app_context():
        task = tasks_core.get_task(work.task)
        other = tasks_core.create(TaskCreate(title="Other", project_id=task.project_id))
        with pytest.raises(pull_requests_core.PullRequestError, match="another task"):
            pull_requests_core.confirm(other, review["confirmation"])
        with acting_as("claude:example"), pytest.raises(pull_requests_core.PullRequestError, match="owner"):
            pull_requests_core.confirm(task, review["confirmation"])
    outsider = app.test_client()
    assert _confirmed(outsider, work, review).status_code == 401
    app.config["WTF_CSRF_ENABLED"] = True
    assert _confirmed(client, work, review).status_code == 400
    assert work.pushes == work.writes == []


def test_a_failed_create_can_retry_without_pushing_again(signed_in, work):
    review = _review(signed_in, work)
    work.reject_create = True
    response = _confirmed(signed_in, work, review)
    assert response.status_code == 409 and "branch is on GitHub" in response.json["error"]
    work.reject_create = False
    work.lose_response = True
    response = _confirmed(signed_in, work, review)
    assert response.status_code == 200 and response.json["ref"] == "Look/loo#17"
    assert len(work.pushes) == 1 and len(work.writes) == 2 and len(work.prs) == 1


def test_options_reject_wrong_copy_and_review_rejects_attribution(signed_in, work):
    url = _route(work)
    wrong = signed_in.get(url, query_string={**_source(work), "folder": str(Path(work.remote))})
    assert wrong.status_code == 409
    prepared = _prepare(signed_in, work)
    refused = signed_in.post(
        f"{url}/review",
        json={"draft_token": prepared["draft_token"], "title": TITLE, "body": "Written with AI"},
    )
    assert refused.status_code == 409 and "attribution" in refused.json["error"]
    assert work.pushes == work.writes == []
