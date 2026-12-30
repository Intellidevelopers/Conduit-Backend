import base64
import hashlib
import re

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import transaction

from .api import Problem, endpoint, field, throttle
from .models import Profile


def vault(user, provider):
    key = hashlib.blake2b(
        f"conduit:connections:{user.pk}:{provider}".encode(),
        key=hashlib.sha256(settings.SECRET_KEY.encode()).digest(),
        digest_size=32,
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def credential(user, provider):
    record = Profile.objects.get(user=user).connections.get(provider)
    if not record:
        raise Problem("Connect your " + provider + " account in Integrations.")
    try:
        return vault(user, provider).decrypt(record["secret"].encode()).decode()
    except InvalidToken:
        raise Problem("Reconnect your " + provider + " account.")


def models_for(user):
    result = {**settings.MODELS, "gemini": ("gemini", ""), "openai": ("openai", "")}
    for provider, item in Profile.objects.get(user=user).connections.items():
        if provider in ("openai", "anthropic"):
            model = item["model"]
            result[f"mine:{provider}:{model}"] = (provider, model)
    return result


@endpoint()
def connection(request, data):
    user = request.user
    throttle("connections:" + str(user.id), 20)
    provider = field(data, "provider")
    if provider not in ("github", "openai", "anthropic"):
        raise Problem("Unknown connection.")
    item = None
    if not data.get("remove"):
        key = field(data, "key", 1024)
        if not re.fullmatch("[!-~]+", key):
            raise Problem("Invalid key format.")
        model = "" if provider == "github" else field(data, "model", 120)
        if model and not re.fullmatch("[a-zA-Z0-9._:-]+", model):
            raise Problem("Invalid model ID.")
        item = {
            "secret": vault(user, provider).encrypt(key.encode()).decode(),
            "model": model,
        }
        if provider == "github":
            from .repository import GitHub

            item["login"] = GitHub(key).call("/user")["login"]
    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=user)
        if item:
            profile.connections[provider] = item
        else:
            profile.connections.pop(provider, None)
        profile.save(update_fields=["connections"])
