import re

from django.db import transaction
from django.views.decorators.http import require_GET

from .api import Problem, endpoint, field, throttle
from .git_auth import (
    authorization,
    authorize,
    callback,
    disconnect,
    installations,
    pages,
    repositories,
    token_for,
)
from .git_models import GitClone
from .git_store import branch, commit, status, sync
from .models import Project, WorkerHeartbeat
from .repository import GitHub
from .workspaces import access, get_project


def github(request, action):
    if action == "callback":
        return require_GET(callback)(request)
    return account(request, action=action)


@endpoint()
def account(request, data, action):
    user = request.user
    if action == "progress":
        job = GitClone.objects.get(pk=field(data, "job"), author=user)
        access(user, job.workspace_id)
        return {
            "status": job.status,
            "error": job.error,
            "id": job.project_id,
            "worker": WorkerHeartbeat.available(),
        }
    throttle("github:" + str(user.pk), 60)
    if action in ("connect", "install"):
        if action == "connect" and data.get("space"):
            workspace = int(data["space"])
            access(user, workspace)
            request.session["github_space"] = workspace
        return authorization(request, action == "install")
    if action == "disconnect":
        return disconnect(request)
    token = token_for(user)
    if action == "repos":
        return {
            "repos": [
                item for i in installations(token) for item in repositories(token, i)
            ]
        }
    repo = field(data, "repo", 200)
    installation = int(data.get("installation", 0))
    if action == "branches":
        authorize(token, installation, repo)
        return {
            "branches": [
                item["name"] for item in pages(GitHub(token, repo), "/branches")
            ]
        }
    if action == "clone":
        ws = int(data.get("space"))
        access(user, ws, "write")
        throttle("clone:" + str(user.pk), 8)
        base = field(data, "branch", 250)
        if installation <= 0 or base.startswith("-") or any(ord(c) < 32 for c in base):
            raise Problem("Invalid repository or branch.")
        job = GitClone(
            workspace_id=ws,
            author=user,
            repo=repo,
            installation=installation,
            base=base,
        )
        prefix = user.profile.preferences.get("branchPrefix", "conduit/")
        if not isinstance(prefix, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/", prefix
        ):
            prefix = "conduit/"
        job.branch = prefix + job.id.hex[:10]
        job.save()
        return {"job": str(job.pk)}
    raise Problem("Unknown GitHub action.")


@endpoint()
def project_git(request, data, pid):
    user = request.user
    op = field(data, "op")
    project = get_project(user, pid, "write")
    job = GitClone.objects.filter(project=project).first()
    if not job:
        raise Problem(
            "This project has no local clone. Use Clone to create a separate project."
        )
    if op == "status":
        return status(job)
    if op == "sync":
        sync(job, user)
        return {
            "notice": "Remote checked. Base and destination match the last known revisions."
        }
    if op not in ("branch", "commit", "push", "pr"):
        raise Problem("Unknown Git action.")
    with transaction.atomic():
        Project.objects.select_for_update().get(pk=pid)
        job = GitClone.objects.select_for_update().get(pk=job.pk)
        access(user, job.workspace_id, "write")
        if (job.head, job.branch, job.pushed) != (
            data.get("head"),
            data.get("branch"),
            data.get("pushed"),
        ):
            raise Problem("Branch or commits changed. Refresh and review again.", 409)
        if op == "commit":
            commit(job, data)
        elif op == "branch":
            branch(job, data)
        elif op == "push":
            throttle("push:" + str(user.pk), 20)
            sync(job, user, push=True)
        else:
            if not job.pushed or job.pushed != job.head:
                raise Problem("Push the latest commit before opening a draft PR.")
            sync(job, user)
            gh = GitHub(token_for(user), job.repo)
            existing = gh.call(
                "/pulls",
                params={
                    "head": job.repo.split("/")[0] + ":" + job.branch,
                    "base": job.base,
                    "state": "open",
                },
            )
            result = (
                existing[0]
                if existing
                else gh.call(
                    "/pulls",
                    {
                        "title": field(data, "title", 200),
                        "head": job.branch,
                        "base": job.base,
                        "draft": True,
                    },
                )
            )
            url = result["html_url"]
            if not re.fullmatch(
                r"https://github\.com/" + re.escape(job.repo) + r"/pull/\d+", url
            ):
                raise Problem("Invalid pull request URL.")
            return {"url": url}
