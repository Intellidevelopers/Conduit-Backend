import hashlib
import json
import logging
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import (
    ObjectDoesNotExist,
    RequestDataTooBig,
    ValidationError,
)
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, OperationalError, connection, transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .models import Contact, Member, Organization, Profile, Throttle, Workspace

log = logging.getLogger("conduit")


class Problem(Exception):
    def __init__(self, message, status=400, **details):
        self.details = details
        self.status = status
        super().__init__(message)


def error(message, status):
    return JsonResponse({"error": message}, status=status)


def csrf_error(request, reason=""):
    return error("Session changed. Refresh and try again.", 403)


def endpoint(method="POST", public=False):
    def decorate(view):
        @never_cache
        @wraps(view)
        def handle(request, **kwargs):
            try:
                if request.method != method:
                    return error("Method not allowed", 405)
                if not public and not request.user.is_authenticated:
                    return error("Sign in to continue.", 401)
                if method == "GET":
                    data = request.GET
                elif request.content_type == "application/json":
                    data = json.loads(request.body)
                    if not isinstance(data, dict):
                        raise Problem("Expected a JSON object.")
                elif view.__name__ == "contact":
                    data = request.POST.dict()
                else:
                    return error("Send JSON.", 415)
                result = view(request, data, **kwargs)
                return JsonResponse(result or {"ok": True})
            except Problem as exc:
                return JsonResponse(
                    {"error": str(exc), **exc.details}, status=exc.status
                )
            except ObjectDoesNotExist:
                return error("Resource not found.", 404)
            except RequestDataTooBig:
                return error("Request too large.", 413)
            except ValidationError as exc:
                return error(" ".join(exc.messages), 400)
            except (ValueError, TypeError, OverflowError):
                return error("Invalid request.", 400)
            except IntegrityError:
                return error(
                    "A conflicting record already exists. Refresh and retry.", 409
                )
            except OperationalError:
                log.exception("Database unavailable")
                return error("Storage unavailable. Try again shortly.", 503)
            except Exception:
                log.exception("Request failed")
                return error("Request failed. Try again later.", 500)

        return handle

    return decorate


def field(data, name, limit=100, optional=False, raw=False):
    v = data.get(name, "")
    if (
        not isinstance(v, str)
        or (not optional and not v.strip())
        or len(v) > limit
        or "\x00" in v
    ):
        raise Problem("Invalid or missing " + name + ".")
    return v if raw else v.strip()


def email(data, key="email"):
    value = field(data, key, 150).lower()
    validate_email(value)
    return value


def throttle(key, limit=12, seconds=600):
    digest = hashlib.sha256(key.encode()).hexdigest()
    now = timezone.now()
    with transaction.atomic():
        item, _ = Throttle.objects.select_for_update().get_or_create(key=digest)
        if item.expires <= now:
            item.count = 0
            item.expires = now + timedelta(seconds=seconds)
        if item.count >= limit:
            raise Problem("Too many requests. Try again later.", 429)
        item.count += 1
        item.save()


def identity(user):
    if not user.is_authenticated:
        return None
    profile, _ = Profile.objects.get_or_create(user=user)
    preferences = dict(profile.preferences)
    previous = preferences.get("model", "")
    if previous.startswith("openai:"):
        preferences["model"] = "openai"
    elif previous.startswith(("anthropic:", "ollama:")):
        preferences["model"] = ""
    return {
        "id": user.id,
        "name": user.first_name or user.username,
        "email": user.email,
        "onboarded": bool(profile.onboarding),
        "preferences": preferences,
    }


@endpoint("GET", True)
def health(request, data):
    from .models import WorkerHeartbeat

    with connection.cursor() as c:
        c.execute("SELECT 1")
    return {"ok": True, "worker": WorkerHeartbeat.available()}


@endpoint("GET", True)
def session(request, data):
    return {"csrf": get_token(request), "user": identity(request.user)}


@endpoint(public=True)
def auth(request, data, action):
    addr = email(data)
    throttle("auth:" + addr, 20)
    password = field(data, "password", 256, raw=True)
    if action == "signup":
        name = field(data, "name")
        user = User(username=addr, email=addr, first_name=name)
        validate_password(password, user)
        with transaction.atomic():
            user.set_password(password)
            user.save()
            Profile.objects.create(user=user)
    else:
        user = authenticate(request, username=addr, password=password)
        if not user:
            raise Problem("Incorrect email or password.", 401)
    login(request, user)
    return {"user": identity(user), "csrf": get_token(request)}


@endpoint()
def signout(request, data):
    logout(request)


@endpoint(public=True)
def recovery(request, data):
    addr = email(data)
    throttle("reset:" + addr, 4)
    user = User.objects.filter(email=addr, is_active=True).first()
    if user:
        token = default_token_generator.make_token(user)
        link = f"{settings.ORIGIN}/auth#reset={user.id}:{token}"
        send_mail(
            "Reset your Conduit password",
            "Use this link within 30 minutes:\n" + link,
            None,
            [user.email],
        )


@endpoint(public=True)
def reset(request, data):
    uid, token = field(data, "code", 200).split(":", 1)
    user = User.objects.get(pk=int(uid), is_active=True)
    password = field(data, "password", 256, raw=True)
    validate_password(password, user)
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.id)
        if not default_token_generator.check_token(user, token):
            raise Problem("Reset link is expired or invalid.")
        user.set_password(password)
        user.save()


@endpoint()
def account(request, data):
    user = request.user
    if "password" in data:
        throttle("change:" + str(user.id))
    return save_account(request, data)


@transaction.atomic
def save_account(request, data):
    from .connections import models_for

    user = User.objects.select_for_update().get(pk=request.user.pk)
    if "password" in data:
        if not user.check_password(field(data, "current", 256, raw=True)):
            raise Problem("Current password is incorrect.")
        password = field(data, "password", 256, raw=True)
        validate_password(password, user)
        user.set_password(password)
        user.save(update_fields=["password"])
        update_session_auth_hash(request, user)
    if "name" in data:
        user.first_name = field(data, "name")
        user.save(update_fields=["first_name"])
    if "preferences" in data:
        prefs = data["preferences"]
        allowed = {
            "theme": ["dark", "light", "system"],
            "mode": ["ask", "plan", "autonomous"],
            "productMode": ["conduit", "chat"],
            "accent": [
                "#ff5c19",
                "#5b9cf6",
                "#3db87a",
                "#c8972a",
                "#c759e8",
                "#59c8e8",
            ],
            "reduceMotion": [True, False],
            "model": list(models_for(user)) + [""],
        }
        if not isinstance(prefs, dict) or any(
            v not in allowed.get(k, []) for k, v in prefs.items()
        ):
            raise Problem("Invalid preferences.")
        with transaction.atomic():
            profile = Profile.objects.select_for_update().get(user=user)
            profile.preferences.update(prefs)
            profile.save()
    return {"user": identity(user)}


def make_workspace(user, org, name):
    ws = Workspace.objects.create(organization=org, name=name)
    Member.objects.create(user=user, workspace=ws, role="owner")
    return ws


@endpoint()
def setup(request, data):
    from .models import Project

    answers = {k: field(data, k, 120) for k in ["role", "usecase", "source", "mode"]}
    if answers["mode"] not in ("ask", "plan", "autonomous"):
        raise Problem("Invalid mode.")
    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=request.user)
        if not profile.onboarding:
            profile.onboarding = answers
            profile.preferences["mode"] = answers["mode"]
            profile.save()
            org = Organization.objects.create(owner=request.user, name="Personal")
            ws = make_workspace(request.user, org, "Personal")
            name = field(data, "project", 120, True)
            if name:
                Project.objects.create(workspace=ws, name=name)
    return {"user": identity(request.user)}


@endpoint(public=True)
def contact(request, data):
    addr = email(data, "Email")
    throttle("contact:" + addr, 5)
    details = {
        k: field(data, k, 5000, True)
        for k in ("Company", "Team size", "Budget", "Message")
    }
    Contact.objects.create(name=field(data, "Name", 150), email=addr, details=details)
