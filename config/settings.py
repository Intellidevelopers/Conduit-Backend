import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
env = os.getenv
DEBUG = env("CONDUIT_DEBUG", "0") == "1"
SECRET_KEY = os.environ["CONDUIT_SECRET"]
ORIGIN = env("CONDUIT_ORIGIN", "http://localhost:8443").rstrip("/")
ALLOWED_HOSTS = env("CONDUIT_HOSTS", "localhost,127.0.0.1").split(",")
CSRF_TRUSTED_ORIGINS = [ORIGIN]
if DEBUG:
    CSRF_TRUSTED_ORIGINS.extend(
        f"http://{host}:{port}"
        for host in ("localhost", "127.0.0.1")
        for port in (8443, 8451, 3000)
    )
elif not ORIGIN.startswith("https://") or len(SECRET_KEY) < 50:
    raise RuntimeError("Configure an HTTPS origin and a strong production secret")
SESSION_COOKIE_NAME = "conduit_session"
CSRF_COOKIE_NAME = "conduit_csrf"
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
CSRF_FAILURE_VIEW = "core.api.csrf_error"
PASSWORD_RESET_TIMEOUT = 1800
DATA_UPLOAD_MAX_MEMORY_SIZE = 2_500_000
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TIME_ZONE = "UTC"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = [
    "django.contrib." + a
    for a in ("auth", "contenttypes", "sessions", "messages", "staticfiles", "admin")
] + ["core"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation." + v + "Validator"}
    for v in (
        "UserAttributeSimilarity",
        "MinimumLength",
        "CommonPassword",
        "NumericPassword",
    )
]
if env("PGDATABASE"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("PGDATABASE"),
            "USER": env("PGUSER"),
            "PASSWORD": env("PGPASSWORD"),
            "HOST": env("PGHOST"),
            "PORT": env("PGPORT"),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
        }
    }
elif DEBUG or "test" in __import__("sys").argv:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "conduit.sqlite3",
            "OPTIONS": {"timeout": 15, "transaction_mode": "IMMEDIATE"},
        }
    }
else:
    raise RuntimeError("PostgreSQL is required outside development")
EMAIL_HOST = env("CONDUIT_SMTP_HOST")
EMAIL_PORT = int(env("CONDUIT_SMTP_PORT", "587"))
EMAIL_HOST_USER = env("CONDUIT_SMTP_USER", "")
EMAIL_HOST_PASSWORD = env("CONDUIT_SMTP_PASSWORD", "")
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = env("CONDUIT_FROM") or "Conduit <noreply@localhost>"
EMAIL_TIMEOUT = 12
if not EMAIL_HOST:
    if not DEBUG and "test" not in __import__("sys").argv:
        raise RuntimeError("Configure a mail server")
    EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
    EMAIL_FILE_PATH = BASE_DIR / "mail"
# Included model IDs and keys are resolved server-side per request.
MODELS = {"local:tools": ("local", "tools")}
