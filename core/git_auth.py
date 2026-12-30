"""Session-bound GitHub App authorization and installation discovery."""

import base64
import hashlib
import os
import re
import secrets
import time
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.db import transaction
from django.http import HttpResponseRedirect
from django.views.decorators.cache import never_cache

from .api import Problem
from .connections import credential, vault
from .models import Profile
from .repository import GitHub


def config():
    client, secret, slug = [
        os.getenv("CONDUIT_GITHUB_" + name, "")
        for name in ("CLIENT_ID", "CLIENT_SECRET", "APP_SLUG")
    ]
    if not client or not secret or not re.fullmatch(r"[\w-]+", slug):
        raise Problem(
            "GitHub App is unavailable. Ask the operator to configure its client ID, secret and slug.",
            503,
        )
    return client, secret, slug


def authorization(request, install=False):
    client, _, slug = config()
    if install:
        # The installation URL only grants access. Never trust an installation ID from a redirect.
        return {"url": f"https://github.com/apps/{slug}/installations/new"}
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    request.session["github_app"] = [state, verifier, request.user.pk, time.time()]
    return {
        "url": "https://github.com/login/oauth/authorize?"
        + urlencode(
            {
                "client_id": client,
                "redirect_uri": settings.ORIGIN + "/api/github/callback",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    }


@never_cache
def callback(request):
    pending = request.session.pop("github_app", None)
    result = "failed"
    try:
        if (
            not pending
            or not request.user.is_authenticated
            or pending[2] != request.user.pk
            or time.time() - pending[3] > 600
            or not secrets.compare_digest(pending[0], request.GET.get("state", ""))
            or not request.GET.get("code")
        ):
            raise Problem("Authorization expired.")
        client, secret, _ = config()
        response = requests.post(
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": client,
                "client_secret": secret,
                "code": request.GET["code"],
                "redirect_uri": settings.ORIGIN + "/api/github/callback",
                "code_verifier": pending[1],
            },
            headers={"Accept": "application/json"},
            timeout=(4, 12),
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise Problem("Authorization failed.")
        token = response.json()["access_token"]
        login = GitHub(token).call("/user")["login"]
        with transaction.atomic():
            profile = Profile.objects.select_for_update().get(user=request.user)
            profile.connections["github"] = {
                "login": login,
                "model": "",
                "app": client,
                "secret": vault(request.user, "github")
                .encrypt(token.encode())
                .decode(),
            }
            profile.save(update_fields=["connections"])
        result = "connected"
    except (
        Problem,
        KeyError,
        TypeError,
        ValueError,
        requests.RequestException,
        Profile.DoesNotExist,
    ):
        pass
    space = request.session.pop("github_space", None)
    response = HttpResponseRedirect(
        settings.ORIGIN
        + "/app?page=projects&github="
        + result
        + ("&space=" + str(space) if space else "")
    )
    response["Referrer-Policy"] = "no-referrer"
    return response


def disconnect(request):
    request.session.pop("github_app", None)
    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=request.user)
        old = profile.connections.pop("github", {})
        profile.save(update_fields=["connections"])
    if old.get("app"):
        from cryptography.fernet import InvalidToken

        try:
            client, secret, _ = config()
            token = (
                vault(request.user, "github").decrypt(old["secret"].encode()).decode()
            )
            response = requests.delete(
                f"https://api.github.com/applications/{client}/token",
                auth=(client, secret),
                json={"access_token": token},
                timeout=(4, 12),
                allow_redirects=False,
            )
            if response.status_code == 204:
                return {"notice": "GitHub disconnected."}
        except (Problem, requests.RequestException, InvalidToken):
            pass
        return {
            "notice": "Disconnected locally. Revoke access in GitHub settings to complete revocation."
        }
    return {"notice": "Disconnected locally. Revoke your token in GitHub settings."}


def token_for(user):
    if not user.profile.connections.get("github", {}).get("app"):
        raise Problem("Connect the GitHub App in Projects to clone and push.")
    return credential(user, "github")


def pages(client, path, key=None):
    for page in range(1, 101):
        data = client.call(path, params={"per_page": 100, "page": page})
        items = data[key] if key else data
        yield from items
        if len(items) < 100:
            return
    raise Problem(
        "Too many results. Narrow the GitHub App installation to selected repositories."
    )


def installations(token):
    return [
        int(item["id"])
        for item in pages(GitHub(token), "/user/installations", "installations")
        if not item.get("suspended_at")
    ]


def repositories(token, installation):
    for item in pages(
        GitHub(token),
        f"/user/installations/{int(installation)}/repositories",
        "repositories",
    ):
        yield {
            "repo": item["full_name"],
            "id": item["id"],
            "installation": installation,
            "private": item["private"],
            "branch": item["default_branch"],
        }


def authorize(token, installation, repo, write=False):
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise Problem("Invalid GitHub repository.")
    for item in repositories(token, installation):
        if item["repo"] == repo:
            details = GitHub(token, repo).call("")
            if details["id"] == item["id"] and (
                not write or details.get("permissions", {}).get("push")
            ):
                return details
    raise Problem(
        "Check your GitHub App installation and repository permissions, then reconnect.",
        403,
    )
