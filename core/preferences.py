"""Private account preferences, per-user activity and opt-in profile directory."""

import re
from collections import defaultdict
from django.db import transaction
from django.db.models import Count, Q
from .api import endpoint, Problem, identity, field
from .models import Member, Profile, Run, ModelReservation

CHOICES = {
    "contrast": ("System", "High", "Normal"),
    "font": ("System", "Arial", "Verdana"),
    "notifications": ("Always", "When away", "Never"),
    "avatar": ("green", "purple", "blue", "orange", "pink"),
    "pet": (
        "None",
        "Conduit",
        "Dewey",
        "Fireball",
        "Hoots",
        "Rocky",
        "Seedy",
        "Stacky",
        "BSOD",
        "Null Signal",
    ),
}


@endpoint()
@transaction.atomic
def preferences(request, data):
    p = Profile.objects.select_for_update().get(user=request.user)
    for k, v in data.items():
        if k in CHOICES and v in CHOICES[k]:
            continue
        if k in ("public", "permissions", "silent") and isinstance(v, bool):
            continue
        if k in (
            "chatInstructions",
            "codingInstructions",
            "commitInstructions",
            "prInstructions",
        ):
            data[k] = field(data, k, 1500, optional=True)
            continue
        if k == "displayName":
            data[k] = field(data, k, 100)
            continue
        if k == "handle":
            handle = field(data, k, 32).lower()
            if not re.fullmatch(r"[a-z0-9_][a-z0-9._-]{2,31}", handle):
                raise Problem(
                    "Use 3–32 letters, numbers, dots, underscores or hyphens."
                )
            if (
                Profile.objects.exclude(pk=p.pk)
                .filter(preferences__handle=handle)
                .exists()
            ):
                raise Problem("That username is already taken.", 409)
            data[k] = handle
            continue
        if (
            k == "branchPrefix"
            and isinstance(v, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/", v)
        ):
            continue
        if (
            k == "showcase"
            and isinstance(v, list)
            and len(v) <= 3
            and all(isinstance(s, str) and 0 < len(s.strip()) <= 100 for s in v)
        ):
            continue
        if (
            k == "bindings"
            and isinstance(v, dict)
            and len(v) <= 50
            and all(
                re.fullmatch("[a-z]+", i)
                and isinstance(b, str)
                and (not b or re.fullmatch(r"Ctrl\+Alt\+(Shift\+)?[A-Z]", b))
                for i, b in v.items()
            )
        ):
            chords = [b for b in v.values() if b]
            if len(set(chords)) != len(chords):
                raise Problem("Shortcut already in use.")
            continue
        if (
            k == "tone"
            and isinstance(v, dict)
            and all(
                i
                in (
                    "Base style and tone",
                    "Warmth",
                    "Enthusiasm",
                    "Emoji",
                    "Visual answers",
                    "Headers and lists",
                    "Verbosity",
                )
                and b in ("More", "Less", "Default", "Professional", "Friendly")
                for i, b in v.items()
            )
        ):
            continue
        raise Problem("Invalid preference. Check the value and try again.")
    p.preferences.update(data)
    if p.preferences.get("public") and not (
        p.preferences.get("displayName") and p.preferences.get("handle")
    ):
        raise Problem("Choose a public name and handle first.")
    p.save(update_fields=["preferences"])
    return {"user": identity(request.user)}


@endpoint("GET")
def profile(request, data, uid):
    if not uid:
        term = field(data, "q", 32).lower().lstrip("@")
        if len(term) < 2:
            return {"matches": []}
        matches = Profile.objects.filter(
            preferences__public=True,
            preferences__handle__icontains=term,
            user__is_active=True,
        )[:10]
        return {
            "matches": [
                {"handle": x.preferences["handle"], "id": x.user_id}
                for x in matches
                if x.preferences.get("public") is True
            ]
        }
    p = Profile.objects.get(user_id=uid, user__is_active=True)
    if uid != request.user.id and p.preferences.get("public") is not True:
        raise Problem("Profile unavailable.", 404)
    return {
        k: p.preferences.get(k) for k in ("displayName", "handle", "avatar", "showcase")
    }


@endpoint("GET")
def activity(request, data):
    spaces = Member.objects.filter(user=request.user).values("workspace_id")
    visible = Q(task__project__workspace__in=spaces) | Q(
        task__chat_workspace__in=spaces, task__author=request.user
    )
    runs = Run.objects.filter(visible, author=request.user).order_by("-created")
    if data.get("export") == "1":
        return {
            "user": identity(request.user),
            "history": list(
                runs.values(
                    "created", "prompt", "reply", "usage", "status", "task__title"
                )
            ),
        }
    days = defaultdict(int)
    duration = 0
    events = []
    for r in runs.values(
        "created",
        "model",
        "mode",
        "usage",
        "started",
        "finished",
        "task_id",
        "task__title",
        "status",
    ).iterator():
        date = r["created"].date().isoformat()
        days[date] += r["usage"]
        if r["finished"] and r["started"]:
            duration = max(
                duration, int((r["finished"] - r["started"]).total_seconds())
            )
        if len(events) < 10000:
            events.append(
                dict(
                    date=date,
                    model=r["model"]
                    if r["model"]
                    in ("instant", "gemini", "openai", "local:tools", "local:terminal")
                    else "Legacy",
                    surface="Chat" if r["mode"] == "chat" else "Conduit",
                    title=r["task__title"],
                    id=r["task_id"],
                    tokens=r["usage"],
                    status=r["status"],
                )
            )
    return {
        "days": dict(days),
        "duration": duration,
        "events": events,
        "reservations": list(
            ModelReservation.objects.filter(user=request.user)
            .values("day", "model")
            .annotate(count=Count("pk"))
        ),
    }
