"""Git plumbing for bare repositories, without working trees, hooks or shell commands."""

import base64
import difflib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .api import Problem, field
from .git_auth import authorize, token_for
from .git_models import GitClone
from .models import Project
from .workspaces import access, valid_path


def git(path, *args, token=None, payload=None, index=None):
    env = {
        k: os.environ[k]
        for k in ("PATH", "SystemRoot", "TEMP", "TMP", "WINDIR")
        if k in os.environ
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="https",
        GIT_TERMINAL_PROMPT="0",
        GIT_LITERAL_PATHSPECS="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_AUTHOR_NAME="Conduit",
        GIT_AUTHOR_EMAIL="workspace@conduit.invalid",
        GIT_COMMITTER_NAME="Conduit",
        GIT_COMMITTER_EMAIL="workspace@conduit.invalid",
    )
    if index:
        env["GIT_INDEX_FILE"] = index
    if token:
        basic = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + basic,
        )
    try:
        return subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "credential.helper=",
                "-c",
                "http.followRedirects=false",
                "-c",
                "gc.auto=0",
                "-c",
                "fetch.fsckObjects=true",
                *args,
            ],
            cwd=path,
            env=env,
            input=payload or b"",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120 if args[0] == "clone" else 18,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise Problem(
            "Git operation failed. Check Git, connectivity, repository access and branch rules. Refresh before retrying.",
            502,
        ) from None


def remote(repo):
    return f"https://github.com/{repo}.git"


def clone_one():
    now = timezone.now()
    jobs = GitClone.objects.filter(project=None)
    jobs.filter(
        status__in=["authorizing", "cloning", "preparing"],
        updated__lt=now - timedelta(minutes=6),
    ).update(status="failed", error="Clone interrupted. Retry from Projects.")
    job = jobs.filter(status="queued").order_by("updated").first()
    if not job or not jobs.filter(pk=job.pk, status="queued").update(
        status="authorizing", updated=now
    ):
        return False
    try:
        access(job.author, job.workspace_id, "write")
        token = token_for(job.author)
        info = authorize(token, job.installation, job.repo)
        if info.get("size", 0) > 512000:
            raise Problem("Repository exceeds the 500 MiB clone limit.")
        jobs.filter(pk=job.pk).update(status="cloning")
        job.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        job.path.mkdir(mode=0o700)
        git(
            job.path,
            "clone",
            "--bare",
            "--single-branch",
            "--no-tags",
            "--no-recurse-submodules",
            "--template=",
            "--branch",
            job.base,
            "--",
            remote(job.repo),
            ".",
            token=token,
        )
        jobs.filter(pk=job.pk).update(status="preparing")
        job.head = (
            git(job.path, "rev-parse", "--verify", "refs/heads/" + job.base)
            .decode()
            .strip()
        )
        tree = git(job.path, "rev-parse", job.head + "^{tree}").decode().strip()
        git(job.path, "update-ref", "refs/heads/" + job.branch, job.head)
        git(job.path, "symbolic-ref", "HEAD", "refs/heads/" + job.branch)
        with transaction.atomic():
            jobs.select_for_update().get(pk=job.pk, status="preparing")
            access(job.author, job.workspace_id, "write")
            name = job.repo.split("/")[1][:100]
            if Project.objects.filter(
                workspace_id=job.workspace_id, name=name
            ).exists():
                name += " " + job.id.hex[:8]
            job.project = Project.objects.create(
                workspace_id=job.workspace_id,
                name=name,
                repo=job.repo,
                upstream={
                    "branch": job.base,
                    "sha": job.head,
                    "tree": tree,
                    "repo_id": info["id"],
                },
            )
            job.status = "ready"
            job.save(update_fields=["project", "head", "status", "updated"])
    except Exception as exc:  # noqa: BLE001 - contain job failures and sanitize details
        shutil.rmtree(job.path, ignore_errors=True)
        jobs.filter(pk=job.pk).update(
            status="failed",
            error=str(exc)
            if isinstance(exc, Problem)
            else "Could not prepare this clone. Check workspace access and try again.",
        )
    return True


def changes(job):
    sources = list(job.project.files.order_by("path"))
    if not sources:
        return []
    entries = git(
        job.path,
        "ls-tree",
        "-lz",
        job.head,
        "--",
        *[valid_path(f.path) for f in sources],
    )
    blobs = {}
    for row in entries.split(b"\0"):
        if row:
            metadata, path = row.split(b"\t", 1)
            blobs[path.decode()] = metadata.decode().split()
    result = []
    for source in sources:
        name = source.path
        entry = blobs.get(name)
        old = ""
        if entry:
            mode, _, oid, size = entry
            if mode not in ("100644", "100755") or int(size) > 240000:
                raise Problem(f"Cannot stage {name}. Select a small regular text file.")
            try:
                old = git(job.path, "cat-file", "blob", oid).decode()
            except UnicodeError:
                raise Problem("Cannot replace binary content.")
            if old == source.content:
                continue
        if name.lower().startswith(".github/") or (
            entry and (not source.imported or "\0" in old)
        ):
            result.append(
                {
                    "path": name,
                    "blocked": True,
                    "diff": "Automation and unimported existing files cannot be published.",
                }
            )
            continue
        lines = difflib.unified_diff(
            old.splitlines(keepends=True),
            source.content.splitlines(keepends=True),
            fromfile="a/" + name if entry else "/dev/null",
            tofile="b/" + name,
        )
        result.append(
            {
                "path": name,
                "version": source.version,
                "mode": entry[0] if entry else "100644",
                "diff": "".join(
                    line
                    if line.endswith("\n")
                    else line + "\n\\ No newline at end of file\n"
                    for line in lines
                )
                or "New empty file",
            }
        )
    return result


def status(job):
    base = job.project.upstream["sha"]
    prior = job.pushed or base
    pending = ""
    if prior != job.head:
        pending = git(
            job.path,
            "log",
            "-p",
            "--reverse",
            "--format=Commit %h %s",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            prior + ".." + job.head,
            "--",
        ).decode(errors="replace")
    return {
        "branch": job.branch,
        "base": job.base,
        "head": job.head,
        "pushed": job.pushed,
        "pending": pending,
        "ahead": prior != job.head,
        "changes": changes(job),
        "message": git(job.path, "log", "-1", "--format=%s", job.head)
        .decode(errors="replace")
        .strip()[:200]
        if job.head != base
        else "",
    }


def commit(job, data):
    message = field(data, "message", 200)
    staged = data.get("staged")
    if not isinstance(staged, dict) or not staged:
        raise Problem("Stage one or more files.")
    selected = {item["path"]: item for item in changes(job) if not item.get("blocked")}
    with tempfile.TemporaryDirectory(dir=job.path) as folder:
        index = os.path.join(folder, "index")
        git(job.path, "read-tree", job.head, index=index)
        for path, version in staged.items():
            source = job.project.files.filter(path=path).first()
            if path not in selected or not source or version != source.version:
                raise Problem(
                    "Files changed since review. Refresh and stage the current versions.",
                    409,
                )
            oid = (
                git(
                    job.path,
                    "hash-object",
                    "-w",
                    "--stdin",
                    payload=source.content.encode(),
                )
                .decode()
                .strip()
            )
            git(
                job.path,
                "update-index",
                "--add",
                "--cacheinfo",
                selected[path]["mode"],
                oid,
                path,
                index=index,
            )
        tree = git(job.path, "write-tree", index=index).decode().strip()
    head = (
        git(
            job.path,
            "commit-tree",
            tree,
            "-p",
            job.head,
            "-F",
            "-",
            payload=message.encode(),
        )
        .decode()
        .strip()
    )
    git(job.path, "update-ref", "refs/heads/" + job.branch, head, job.head)
    job.head = head
    job.project.files.filter(path__in=staged).update(imported=True)
    job.save(update_fields=["head"])


def branch(job, data):
    name = field(data, "name", 200)
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._/-]*", name) or name == job.base:
        raise Problem("Enter a new feature branch name.")
    git(job.path, "check-ref-format", "--branch", name)
    git(job.path, "update-ref", "refs/heads/" + name, job.head, "0" * 40)
    git(job.path, "symbolic-ref", "HEAD", "refs/heads/" + name)
    job.branch = name
    job.pushed = ""
    job.save(update_fields=["branch", "pushed"])


def sync(job, user, push=False):
    token = token_for(user)
    details = authorize(token, job.installation, job.repo, write=push)
    if details["id"] != job.project.upstream["repo_id"]:
        raise Problem("Repository identity changed. Clone again.", 409)
    destination = "refs/heads/" + job.branch
    base = "refs/heads/" + job.base
    output = git(
        job.path,
        "ls-remote",
        "--heads",
        remote(job.repo),
        base,
        destination,
        token=token,
    )
    refs = {
        ref: oid for oid, ref in (line.split() for line in output.decode().splitlines())
    }
    if (
        refs.get(base) != job.project.upstream["sha"]
        or refs.get(destination, "") != job.pushed
    ):
        raise Problem(
            "Remote changed. Clone the latest base and reapply your changes, or use a new branch if only the destination changed.",
            409,
        )
    if push:
        if job.branch in (job.base, details["default_branch"]) or job.head == (
            job.pushed or job.project.upstream["sha"]
        ):
            raise Problem("Create a feature branch with new commits before pushing.")
        access(user, job.workspace_id, "write")
        git(
            job.path,
            "push",
            "--no-verify",
            "--porcelain",
            remote(job.repo),
            job.head + ":" + destination,
            token=token,
        )
        job.pushed = job.head
        job.save(update_fields=["pushed"])
