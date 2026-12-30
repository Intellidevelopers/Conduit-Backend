import re
from datetime import timedelta
from time import sleep
from uuid import UUID

import requests
from django.conf import settings
from django.contrib.auth.models import User
from django.core import signing
from django.core.mail import send_mail
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from .api import Problem, email, endpoint, field, make_workspace, throttle
from .connections import models_for
from .included import allowances, attachments, reserve
from .models import Invitation, Member, Organization, Project, Run, Source, Task


def access(user, ws, level="read"):
    m = Member.objects.select_related("workspace__organization").get(
        workspace_id=ws, user=user
    )
    if (
        level == "manage"
        and m.role not in ["owner", "admin"]
        or level == "write"
        and m.role == "viewer"
    ):
        raise Problem("Your workspace role does not allow this action.", 403)
    return m


@endpoint("GET")
def state(request, data):
    user = request.user
    memberships = Member.objects.filter(user=user).order_by("id")
    spaces = [
        {
            "id": m.workspace.id,
            "name": m.workspace.name,
            "role": m.role,
            "organization": m.workspace.organization.name,
            "org": m.workspace.organization_id,
            "owner": m.workspace.organization.owner_id == user.id,
        }
        for m in memberships.select_related("workspace__organization")
    ]
    result = {
        "spaces": spaces,
        "models": list(models_for(user)),
        "allowances": allowances(user),
        "connections": {
            k: v.get("login", v.get("model", ""))
            for k, v in user.profile.connections.items()
        },
    }
    if not spaces:
        return result
    ws = int(data.get("space") or spaces[0]["id"])
    m = access(user, ws)
    projects = Project.objects.filter(workspace_id=ws).order_by("id")
    tasks = Task.objects.filter(
        Q(project__workspace_id=ws) | Q(chat_workspace_id=ws, author=user)
    )
    runs = Run.objects.filter(task__in=tasks)
    members = Member.objects.filter(workspace_id=ws).select_related("user")
    result.update(
        space=ws,
        projects=list(
            projects.annotate(fileCount=Count("files")).values(
                "id", "name", "repo", "fileCount", "upstream"
            )
        ),
        tasks=list(
            tasks.order_by("-pinned", "-updated").values(
                "id", "title", "project_id", "updated", "pinned", "archived"
            )[:500]
        ),
        members=[
            {
                "id": a.id,
                "name": a.user.first_name,
                "email": a.user.email,
                "role": a.role,
            }
            for a in members
        ],
        invites=list(
            Invitation.objects.filter(
                workspace_id=ws, expires__gt=timezone.now()
            ).values("id", "email", "role")
        )
        if m.role in ("admin", "owner")
        else [],
        stats=runs.aggregate(total=Count("id"), tokens=Sum("usage", default=0)),
    )
    for task in result["tasks"]:
        task["productMode"] = "conduit" if task["project_id"] else "chat"
    return result


@endpoint()
def create_space(request, data):
    user = request.user
    with transaction.atomic():
        name = field(data, "name")
        if data.get("org"):
            org = Organization.objects.get(pk=int(data["org"]), owner=user)
        else:
            org = Organization.objects.create(
                owner=user, name=field(data, "organization")
            )
        ws = make_workspace(user, org, name)
    return {"id": ws.pk}


@endpoint()
def join(request, data):
    try:
        iid = signing.loads(field(data, "token", 260), salt="team", max_age=604800)
    except signing.BadSignature:
        raise Problem("Invalid or expired invitation.")
    with transaction.atomic():
        invite = Invitation.objects.select_for_update().get(
            pk=iid, email=request.user.email, expires__gt=timezone.now()
        )
        Member.objects.get_or_create(
            workspace=invite.workspace,
            user=request.user,
            defaults={"role": invite.role},
        )
        invite.delete()
    return {"id": invite.workspace_id}


@endpoint()
def people(request, data, ws):
    m = access(request.user, ws, "manage")
    op = field(data, "op")
    role = data.get("role")
    if op in ("invite", "role") and role not in ["developer", "viewer"] + (
        ["admin"] if m.role == "owner" else []
    ):
        raise Problem("Invalid team role.")
    if op == "invite":
        addr = email(data)
        throttle("invite:" + str(request.user.id), 25)
        if Member.objects.filter(workspace_id=ws, user__email=addr).exists():
            raise Problem("Already a member.")
        with transaction.atomic():
            Invitation.objects.filter(
                workspace_id=ws, email=addr, expires__lte=timezone.now()
            ).delete()
            inv = Invitation.objects.create(
                workspace_id=ws,
                email=addr,
                role=role,
                expires=timezone.now() + timedelta(days=7),
            )
            token = signing.dumps(inv.id, salt="team")
        try:
            send_mail(
                "Conduit workspace invitation",
                f"Join {m.workspace.name} within seven days using this account:\n{settings.ORIGIN}/auth#invite={token}",
                None,
                [addr],
            )
        except Exception:
            inv.delete()
            raise
    elif op == "revoke":
        Invitation.objects.get(pk=int(data.get("id")), workspace_id=ws).delete()
    elif op in ("role", "remove"):
        target = Member.objects.get(pk=int(data.get("id")), workspace_id=ws)
        if target.role == "owner" or (m.role != "owner" and target.role == "admin"):
            raise Problem("Cannot change this member.", 403)
        if op == "remove":
            target.delete()
        else:
            target.role = role
            target.save()
    elif op == "rename":
        m.workspace.name = field(data, "name")
        m.workspace.save()
    elif op == "organization":
        org = Organization.objects.get(
            pk=m.workspace.organization_id, owner=request.user
        )
        org.name = field(data, "name")
        org.save()
    else:
        raise Problem("Unknown team action.")


def valid_path(path):
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 300
        or any(
            part.endswith((" ", "."))
            or re.match(r"(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)", part)
            for part in path.split("/")
        )
        or any(c in path for c in '*?"<>|')
        or any(c in path for c in "\\:\x00\r\n")
        or any(p in ("", ".", "..", ".git") for p in path.split("/"))
        or any(
            p.lower().startswith(".env")
            or p.lower() in (".git", ".npmrc", ".netrc", ".ssh")
            for p in path.split("/")
        )
        or path.lower().endswith((".pem", ".key", ".p12"))
    ):
        raise Problem("Choose a relative source path without secrets.")
    return path


def github(repo, path):
    import base64
    from urllib.parse import quote

    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise Problem("Enter a GitHub repository as owner/name.")
    try:
        r = requests.get(
            "https://api.github.com/repos/" + repo + "/contents/" + quote(path),
            timeout=(4, 12),
            allow_redirects=False,
        )
        if r.status_code != 200:
            raise Problem(
                "GitHub could not read this public file. Check its path and rate limit.",
                502,
            )
        meta = r.json()
        if (
            not isinstance(meta, dict)
            or meta.get("type") != "file"
            or meta.get("size", 0) > 60000
        ):
            raise Problem("Choose a text file of at most 60 KB.")
        return base64.b64decode(meta["content"]).decode()
    except (ValueError, KeyError, requests.RequestException):
        raise Problem("Could not import this GitHub file.", 502)


@endpoint()
def projects(request, data, ws):
    access(request.user, ws, "write")
    name = field(data, "name", 120)
    repo = field(data, "repo", 200, True)
    if repo and not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise Problem("Enter a GitHub repository as owner/name.")
    if data.get("id"):
        p = Project.objects.get(pk=int(data["id"]), workspace_id=ws)
        if data.get("remove") is True:
            access(request.user, ws, "manage")
            p.delete()
            return
        p.name = name
        p.save(update_fields=["name"])
    else:
        p = Project.objects.create(workspace_id=ws, name=name, repo=repo)
    return {"id": p.id}


def get_project(user, pid, level="read"):
    project = Project.objects.get(pk=pid)
    access(user, project.workspace_id, level)
    return project


@endpoint("GET")
def files(request, data, pid):
    project = get_project(request.user, pid)
    return {
        "files": list(
            project.files.order_by("path").values("path", "content", "version")
        )
    }


@endpoint()
def save_file(request, data, pid):
    project = get_project(request.user, pid, "write")
    path = valid_path(field(data, "path", 300))
    version = int(data.get("version", 0))
    head = None
    if data.get("github") is True:
        if "github" in request.user.profile.connections:
            from .repository import read_file

            content, head = read_file(request.user, project, path)
        else:
            content = github(project.repo, path)
    else:
        content = field(data, "content", 60000, True, True)
    if "\x00" in content:
        raise Problem("Only UTF-8 text is supported.")
    with transaction.atomic():
        project = Project.objects.select_for_update().get(id=pid)
        access(request.user, project.workspace_id, "write")
        if head:
            if project.upstream and head != project.upstream:
                raise Problem("Repository changed. Retry import.", 409)
            project.upstream = head
            project.save(update_fields=["upstream"])
        old = project.files.filter(path=path).first()
        if version != (old.version if old else 0):
            raise Problem("This file changed. Reload before editing.", 409)
        if data.get("remove") is True:
            if old:
                old.delete()
            return
        if not old and project.files.count() >= 50:
            raise Problem("Project limit of 50 source files reached.")
        Source.objects.update_or_create(
            project=project,
            path=path,
            defaults={
                "content": content,
                "version": version + 1,
                "imported": bool(head or (old and old.imported)),
            },
        )


def task_access(user, task, level="read"):
    if task.chat_workspace_id:
        if user.pk != task.author_id:
            raise Problem("Resource not found.", 404)
        return access(user, task.chat_workspace_id, level)
    return access(user, task.project.workspace_id, level)


@endpoint("GET")
def thread(request, data, tid):
    task = Task.objects.select_related("project").get(pk=tid)
    task_access(request.user, task)
    from .models import WorkerHeartbeat

    return {
        "worker": WorkerHeartbeat.available(),
        "productMode": "chat" if task.chat_workspace_id else "conduit",
        "runs": list(
            task.runs.order_by("id").values(
                "id",
                "prompt",
                "attachments",
                "research",
                "model",
                "status",
                "mode",
                "reply",
                "publication",
                "checks",
                "changes",
                "error",
                "usage",
                "created",
            )
        ),
    }


@endpoint()
def chat(request, data, ws):
    access(request.user, ws, "write")
    if set(data) - {
        "task",
        "model",
        "mode",
        "key",
        "prompt",
        "research",
        "productMode",
        "attachments",
    }:
        raise Problem("Chat cannot use workspace tools.")
    if data.get("model") != "instant" or data.get("mode", "chat") != "chat":
        raise Problem("Only Instant is available for Chat.")
    if not isinstance(data.get("research", False), bool):
        raise Problem("Invalid research selection.")
    return enqueue(request.user, data, ws, None, "instant", "chat")


@endpoint()
def submit(request, data, pid):
    project = get_project(request.user, pid, "write")
    if set(data) - {
        "task",
        "model",
        "mode",
        "key",
        "prompt",
        "productMode",
        "attachments",
        "terminal",
        "publish",
    }:
        raise Problem("Unsupported coding option.")
    if any(not isinstance(data.get(k, False), bool) for k in ("terminal", "publish")):
        raise Problem("Invalid coding action.")
    model = field(data, "model", 160)
    mode = field(data, "mode")
    if mode not in ("plan", "ask", "autonomous"):
        raise Problem("Invalid run mode or tools.")
    if model == "instant":
        raise Problem("Instant is only available in Chat.")
    if data.get("terminal") is True:
        if len(field(data, "prompt", 16000)) > 8000:
            raise Problem("Command too long.")
        model, mode = "local:terminal", "ask"
    elif model not in models_for(request.user):
        raise Problem("No configured model matches this selection.", 503)
    return enqueue(request.user, data, project.workspace_id, project, model, mode)


def enqueue(user, data, ws, project, model, mode):
    # Shared-cache SQLite raises SQLITE_LOCKED immediately, ignoring the busy timeout.
    # A rollback before retry keeps the same request ID and reservation indivisible.
    for attempt in range(6):
        try:
            return enqueue_once(user, data, ws, project, model, mode)
        except OperationalError as exc:
            if (
                connection.vendor != "sqlite"
                or "table is locked" not in str(exc)
                or attempt == 5
                or connection.in_atomic_block
            ):
                raise
            sleep(0.025 * 2**attempt)


@transaction.atomic
def enqueue_once(user, data, ws, project, model, mode):
    product = "conduit" if project else "chat"
    if data.get("productMode", product) != product:
        raise Problem("Incorrect product mode.")
    key = UUID(field(data, "key"))
    prompt = field(data, "prompt", 16000)
    files = attachments(data.get("attachments", []), model in ("gemini", "openai"))
    if files and model.startswith("local:"):
        raise Problem("Local tools operate on project files only.")
    research = data.get("research", False)
    # A single lock serializes submissions across every workspace for this user.
    User.objects.select_for_update().get(pk=user.pk, is_active=True)
    access(user, ws, "write")
    if project:
        project = Project.objects.select_for_update().get(
            pk=project.pk, workspace_id=ws
        )
    current = Run.objects.filter(author=user, key=key).select_related("task").first()
    if current:
        if (
            current.task.project_id != (project.pk if project else None)
            or current.task.chat_workspace_id != (None if project else ws)
            or current.prompt != prompt
            or current.model != model
            or current.mode != mode
            or current.research != research
            or current.attachments != files
            or (data.get("task") and int(data["task"]) != current.task_id)
        ):
            raise Problem("Submission already used.", 409)
        return {"id": current.task_id}
    reserve(user, key, model)
    if Run.objects.filter(author=user, status__in=["queued", "running"]).count() >= 3:
        raise Problem("Wait for a running task to finish.", 429)
    scope = (
        {"project": project} if project else {"chat_workspace_id": ws, "author": user}
    )
    if data.get("task"):
        task = Task.objects.select_for_update().get(
            pk=int(data["task"]), archived=False, **scope
        )
    else:
        task = Task.objects.create(
            project=project,
            chat_workspace_id=None if project else ws,
            author=user,
            title=prompt[:95],
        )
    publication = {}
    if data.get("publish") is True:
        if (
            not project
            or mode == "plan"
            or model == "local:terminal"
            or not project.upstream
            or "github" not in user.profile.connections
        ):
            raise Problem(
                "Connect GitHub and import a file before requesting a pull request."
            )
        publication = {"status": "pending", "base": project.upstream["sha"]}
    Run.objects.create(
        publication=publication,
        author=user,
        key=key,
        task=task,
        model=model,
        prompt=prompt,
        mode=mode,
        attachments=files,
        research=research,
    )
    task.save()
    return {"id": task.id}


@endpoint()
def change_task(request, data, tid):
    from .worker import apply_changes

    with transaction.atomic():
        task = Task.objects.select_for_update().get(pk=tid)
        task_access(request.user, task, "write")
        if task.chat_workspace_id and data.get("op") in (
            "approve",
            "reject",
            "retry_pr",
        ):
            raise Problem("Chat has no project actions.")
        op = field(data, "op")
        if op == "rename":
            task.title = field(data, "title", 120)
        elif op == "pin":
            task.pinned = not task.pinned
        elif op == "archive":
            task.archived = not task.archived
        elif op == "delete":
            if task.runs.filter(publication__status="sending").exists():
                raise Problem(
                    "Wait for GitHub delivery before deleting this task.", 409
                )
            if task.author_id != request.user.id:
                access(request.user, task.project.workspace_id, "manage")
            task.delete()
            return
        elif op == "retry_pr":
            run = task.runs.select_for_update().get(
                pk=int(data.get("run")), author=request.user, status="applied"
            )
            if run.publication.get("status") != "failed":
                raise Problem("No failed delivery to retry.", 409)
            run.publication = {"status": "queued", "base": run.publication["base"]}
            run.save(update_fields=["publication"])
        elif op in ("cancel", "approve", "reject"):
            run = task.runs.select_for_update().get(pk=int(data.get("run")))
            if op == "cancel" and run.status in ("queued", "running"):
                run.status = "cancelled"
            elif op in ("approve", "reject") and run.status == "review":
                if op == "approve":
                    if run.publication and run.author_id != request.user.id:
                        raise Problem("Only the author may publish this change.", 403)
                    apply_changes(run)
                    if run.publication:
                        run.publication["status"] = "queued"
                run.status = "applied" if op == "approve" else "rejected"
            else:
                raise Problem("Run is no longer pending.", 409)
            if run.status in ("cancelled", "rejected"):
                run.publication = {}
            run.finished = timezone.now()
            run.save()
        else:
            raise Problem("Unknown task action.")
        task.save()
