"""GitHub operations use the initiating user's credentials and a pinned base commit."""

import base64
import re
from datetime import timedelta
from urllib.parse import quote

import requests
from django.utils import timezone

from .api import Problem, endpoint, field, throttle
from .connections import credential
from .models import Project, Run
from .workspaces import get_project, valid_path


class GitHub:
    def __init__(self, key, repo=""):
        self.key = key
        self.prefix = "/repos/" + repo if repo else ""

    def call(self, path, data=None, params=None):
        try:
            response = requests.request(
                "GET" if data is None else "POST",
                "https://api.github.com" + self.prefix + path,
                headers={
                    "Authorization": "Bearer " + self.key,
                    "Accept": "application/vnd.github+json",
                },
                json=data,
                params=params,
                timeout=(5, 20),
                allow_redirects=False,
            )
            if response.status_code not in (200, 201):
                raise Problem(
                    f"GitHub returned {response.status_code}. Check the repository, permissions, path and rate limits.",
                    502,
                )
            return response.json()
        except (requests.RequestException, ValueError):
            raise Problem("Could not reach GitHub. Try again later.", 502)

    def head(self):
        info = self.call("")
        branch = info["default_branch"]
        commit = self.call("/commits/" + quote(branch, safe=""))
        return {
            "branch": branch,
            "sha": commit["sha"],
            "tree": commit["commit"]["tree"]["sha"],
            "repo_id": info["id"],
        }

    def tree(self, upstream):
        data = self.call("/git/trees/" + upstream["tree"], params={"recursive": 1})
        if data.get("truncated"):
            raise Problem("This repository is too large to inspect safely.")
        return {i["path"]: i for i in data["tree"]}


def client(user, p):
    if not p.repo:
        raise Problem("Create a project with a GitHub repository first.")
    return GitHub(credential(user, "github"), p.repo)


@endpoint()
def link(request, data, pid):
    project = get_project(request.user, pid, "manage")
    if project.repo:
        raise Problem("Project already linked.", 409)
    repo = field(data, "repo", 200)
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise Problem("Use owner/repository.")
    throttle("link:" + str(request.user.id), 20)
    head = GitHub(credential(request.user, "github"), repo).head()
    if not Project.objects.filter(pk=pid, repo="").update(repo=repo, upstream=head):
        raise Problem("Project already linked.", 409)


@endpoint()
def browse(request, data, pid):
    project = get_project(request.user, pid, "write")
    throttle("browse:" + str(request.user.id), 40)
    gh = client(request.user, project)
    head = project.upstream or gh.head()
    paths = []
    for path, item in gh.tree(head).items():
        if item["mode"] not in ("100644", "100755") or item.get("size", 0) > 60000:
            continue
        try:
            valid_path(path)
        except Problem:
            continue
        paths.append(path)
    return {"paths": paths, "branch": head["branch"], "sha": head["sha"]}


def read_file(user, project, path):
    gh = client(user, project)
    head = project.upstream or gh.head()
    meta = gh.call("/contents/" + quote(path), params={"ref": head["sha"]})
    if (
        not isinstance(meta, dict)
        or meta.get("type") != "file"
        or meta.get("size", 60001) > 60000
        or meta.get("encoding") != "base64"
    ):
        raise Problem("Select a text file of at most 60 KB.")
    try:
        return base64.b64decode(meta["content"]).decode("utf8"), head
    except (ValueError, KeyError):
        raise Problem("Expected a UTF-8 text file.")


def publish(run):
    project = get_project(run.author, run.task.project_id, "write")
    gh = client(run.author, project)
    base = project.upstream
    if not base or base["sha"] != run.publication["base"]:
        raise Problem("The repository base changed. Import into a new project.")
    branch = "conduit/" + str(run.key)
    owner = project.repo.split("/")[0]
    existing = gh.call(
        "/pulls",
        params={"head": owner + ":" + branch, "state": "all", "base": base["branch"]},
    )
    if existing:
        return existing[0]["html_url"]
    if gh.head() != base:
        raise Problem(
            "GitHub has newer changes. Import a fresh project before publishing."
        )
    tree = gh.tree(base)
    entries = []
    for change in run.changes:
        path = valid_path(change["path"])
        if path.lower().startswith(".github/"):
            raise Problem("GitHub automation files cannot be published here.")
        remote = tree.get(path)
        if remote and (
            remote["mode"] not in ("100644", "100755") or not change.get("imported")
        ):
            raise Problem("Import existing GitHub files before changing them.")
        current = project.files.filter(path=path).first()
        if (
            not current
            or current.content != change["content"]
            or current.version != change["version"] + 1
        ):
            raise Problem("Workspace edits have changed since this run.")
        entries.append(
            {
                "path": path,
                "type": "blob",
                "mode": remote["mode"] if remote else "100644",
                "content": change["content"],
            }
        )
    new = gh.call("/git/trees", {"base_tree": base["tree"], "tree": entries})
    if new["sha"] == base["tree"]:
        raise Problem("No changes compared with GitHub.")
    refs = gh.call("/git/matching-refs/heads/" + branch)
    if refs:
        commit = gh.call("/git/commits/" + refs[0]["object"]["sha"])
        if commit["tree"]["sha"] != new["sha"] or [
            p["sha"] for p in commit["parents"]
        ] != [base["sha"]]:
            raise Problem("The task branch was modified outside Conduit.")
    else:
        commit = gh.call(
            "/git/commits",
            {"message": run.task.title, "tree": new["sha"], "parents": [base["sha"]]},
        )
        gh.call("/git/refs", {"ref": "refs/heads/" + branch, "sha": commit["sha"]})
    result = gh.call(
        "/pulls",
        {
            "title": run.task.title,
            "head": branch,
            "base": base["branch"],
            "draft": True,
            "body": "Generated by Conduit. Review file changes and checks before merging.",
        },
    )
    return result["html_url"]


def publish_one():
    queued = Run.objects.filter(status="applied", publication__status="queued")
    run = queued.order_by("pk").first()
    if not run:
        cutoff = (timezone.now() - timedelta(minutes=6)).isoformat()
        stale = Run.objects.filter(
            publication__status="sending", publication__started__lt=cutoff
        ).first()
        if stale:
            Run.objects.filter(pk=stale.id, publication=stale.publication).update(
                publication={
                    **stale.publication,
                    "status": "failed",
                    "error": "Delivery interrupted. Retry to check for an existing PR.",
                }
            )
        return False
    state = {
        **run.publication,
        "status": "sending",
        "started": timezone.now().isoformat(),
    }
    if not queued.filter(pk=run.id).update(publication=state):
        return False
    try:
        url = publish(run)
        if not re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[0-9]+", url):
            raise Problem("Unexpected pull request URL.")
        result = {"status": "opened", "url": url}
    except Exception as exc:
        result = {
            **state,
            "status": "failed",
            "error": str(exc)
            if isinstance(exc, Problem)
            else "GitHub delivery failed. Retry to check the branch.",
        }
    Run.objects.filter(pk=run.id, publication=state).update(publication=result)
    return True
