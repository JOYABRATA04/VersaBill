
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet():
    key = getattr(settings, "FIELD_ENCRYPTION_KEY", None)
    if not key:
        raise RuntimeError("FIELD_ENCRYPTION_KEY is not configured.")
    return Fernet(key.encode() if isinstance(key, str) else key)


def encrypt_secret(value):
    if not value:
        return ""
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(value):
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError(
            "Could not decrypt provider credentials. Check FIELD_ENCRYPTION_KEY."
        ) from exc
