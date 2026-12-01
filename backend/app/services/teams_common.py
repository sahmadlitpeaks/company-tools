"""Configuration and encryption helpers for the per-user Teams integration."""
import hashlib
import json
import uuid
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


class TeamsError(Exception):
    """A fixed, non-sensitive code safe to return through the API."""

    def __init__(self, code: str, status: int = 503):
        self.code, self.status = code, status
        super().__init__(code)


def encryption():
    try:
        return Fernet(settings.TEAMS_ENCRYPTION_KEY.strip().encode())
    except (AttributeError, ValueError, TypeError):
        raise TeamsError("teams_encryption_not_configured") from None


def encrypt(value: dict) -> str:
    return encryption().encrypt(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    ).decode()


def decrypt(value: str) -> dict:
    try:
        result = json.loads(encryption().decrypt(value.encode()))
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (InvalidToken, ValueError, TypeError, AttributeError):
        raise TeamsError("teams_encryption_key_unavailable") from None


def configuration_errors() -> list[str]:
    names = ["TENANT_ID", "CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI", "ENCRYPTION_KEY"]
    missing = [f"TEAMS_{name}" for name in names if not getattr(settings, f"TEAMS_{name}")]
    if missing:
        return missing
    try:
        uuid.UUID(settings.TEAMS_TENANT_ID)
        uuid.UUID(settings.TEAMS_CLIENT_ID)
        encryption()
        parsed = urlparse(settings.TEAMS_REDIRECT_URI)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
            raise ValueError()
        is_local_dev = (
            settings.ENVIRONMENT == "development"
            and parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1"}
        )
        if parsed.scheme != "https" and not is_local_dev:
            raise ValueError()
    except (ValueError, TeamsError):
        missing.append("invalid_teams_identity_redirect_or_encryption_configuration")
    return missing


def require_config() -> None:
    if not settings.TEAMS_ENABLED:
        raise TeamsError("teams_disabled", 503)
    if configuration_errors():
        raise TeamsError("teams_not_configured", 503)


def attachments_configured() -> bool:
    """Validate optional attachment limits without exposing configuration values."""
    return bool(
        settings.TEAMS_ATTACHMENTS_ENABLED
        and 1 <= settings.TEAMS_ATTACHMENTS_MAX_FILES <= 10
        and 1 <= settings.TEAMS_ATTACHMENTS_MAX_FILE_BYTES <= 25 * 1024 * 1024
        and 1 <= settings.TEAMS_ATTACHMENTS_MAX_PAGES <= 50
        and 1_000 <= settings.TEAMS_ATTACHMENTS_MAX_TEXT_CHARS <= 200_000
        and 5 <= settings.TEAMS_ATTACHMENTS_OCR_TIMEOUT_SECONDS <= 120
    )


def scope_key() -> str:
    value = f"{settings.TEAMS_TENANT_ID.lower()}:{settings.TEAMS_CLIENT_ID.lower()}"
    return hashlib.sha256(value.encode()).hexdigest()
