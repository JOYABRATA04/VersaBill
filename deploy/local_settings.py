"""Isolated smoke-test and benchmark settings. Never use this for deployment."""
import os
import secrets
from pathlib import Path
from tempfile import mkdtemp

from cryptography.fernet import Fernet

os.environ.setdefault("DJANGO_SECRET_KEY", secrets.token_urlsafe(48))
os.environ["DJANGO_DEBUG"] = "True"
os.environ["EMAIL_PROVIDER"] = "smtp"
os.environ["FIELD_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
for name in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT"):
    os.environ.setdefault(name, "local-synthetic-fixture")

from VirsaBill.settings import *

isolated = Path(os.environ["MINTY_SYNTHETIC_ROOT"]) if "MINTY_SYNTHETIC_ROOT" in os.environ else Path(
    mkdtemp(prefix="minty-synthetic-"),
)
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": isolated / "fixture.sqlite3"}}
STATIC_ROOT = isolated / "static"
MEDIA_ROOT = isolated / "media"
MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
MINTY_PLATFORM_MAIL_ALIAS = "default"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_SSL_REDIRECT = False
