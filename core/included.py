"""Operator choices and daily accounting. No secrets in API representations."""

import base64
import os
import re
from datetime import datetime, timedelta
from datetime import timezone as utc

from django.db.models import Count
from django.utils import timezone

from .api import Problem, field
from .models import ModelReservation

# label, mode, service, default daily requests
REGISTRY = {
    "instant": ("Instant", "chat", "cohere", 30),
    "gemini": ("Gemini", "conduit", "gemini", 20),
    "openai": ("OpenAI", "conduit", "openai", 20),
}


def config(choice):
    _, _, service, default = REGISTRY[choice]
    prefix = "CONDUIT_" + service.upper() + "_"
    key = os.getenv(prefix + "KEY", "").strip()
    model = os.getenv(prefix + "MODEL", "").strip()
    if service == "openai" and prefix + "MODEL" not in os.environ:
        model = os.getenv(prefix + "MODELS", "").split(",")[0].strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,199}", model):
        model = ""
    try:
        limit = max(0, int(os.getenv(prefix + "DAILY_LIMIT", str(default))))
    except ValueError:
        limit = 0
    return key, model, limit


def allowances(user, day=None):
    day = day or timezone.now().date()
    counts = dict(
        ModelReservation.objects.filter(user=user, day=day)
        .values("model")
        .annotate(total=Count("id"))
        .values_list("model", "total")
    )
    reset = datetime.combine(day + timedelta(days=1), datetime.min.time(), utc.utc)
    choices = []
    for choice, (label, mode, _, _) in REGISTRY.items():
        key, model, limit = config(choice)
        used = counts.get(choice, 0)
        choices.append(
            dict(
                id=choice,
                label=label,
                mode=mode,
                available=bool(key and model and limit),
                used=used,
                limit=limit,
                remaining=max(0, limit - used),
                resetAt=reset,
            )
        )
    return choices


def reserve(user, key, choice):
    """Caller locks the user in the transaction creating the run (SQLite IMMEDIATE)."""
    if ModelReservation.objects.filter(user=user, key=key).exists():
        raise Problem("This request was already accepted and removed.", 409)
    if choice not in REGISTRY:
        return
    day = timezone.now().date()
    choices = allowances(user, day)
    current = next(c for c in choices if c["id"] == choice)
    if not current["available"]:
        raise Problem(
            f"{current['label']} is unavailable. Check server configuration.", 503
        )
    if not current["remaining"]:
        alternatives = [
            c["id"]
            for c in choices
            if c["mode"] == current["mode"] and c["available"] and c["remaining"]
        ]
        raise Problem(
            f"{current['label']} daily limit reached. Resets at midnight UTC.",
            429,
            resetAt=current["resetAt"],
            remaining=0,
            alternatives=alternatives,
        )
    ModelReservation.objects.create(user=user, key=key, model=choice, day=day)


def attachments(items, images=False):
    if not isinstance(items, list) or len(items) > 8:
        raise Problem("Attach up to eight files.")
    total = text = 0
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"name", "content"}:
            raise Problem("Invalid attachment.")
        name = field(item, "name", 255)
        if (
            "/" in name
            or "\\" in name
            or name.lower().startswith(".env")
            or name.lower() in (".npmrc", ".netrc", "id_rsa", "id_ed25519")
            or name.lower().endswith((".key", ".pem", ".p12"))
        ):
            raise Problem("Choose a file without credentials.")
        value = field(item, "content", 1500000, optional=True, raw=True)
        total += len(value)
        if value.startswith("data:image/"):
            header, _, data = value.partition(",")
            sig = {
                "data:image/png;base64": b"\x89PNG\r\n\x1a\n",
                "data:image/jpeg;base64": b"\xff\xd8\xff",
                "data:image/webp;base64": b"RIFF",
            }.get(header)
            if not images or not sig:
                raise Problem("Use text files in Chat or PNG, JPEG or WebP in Conduit.")
            raw = base64.b64decode(data, validate=True)
            if not raw.startswith(sig) or (sig == b"RIFF" and raw[8:12] != b"WEBP"):
                raise Problem("Invalid image attachment.")
        else:
            text += len(value)
        if total > 1500000 or text > 60000:
            raise Problem(
                "Attachments exceed 60,000 text or 1,500,000 total encoded characters."
            )
    return items
