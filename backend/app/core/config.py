from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # App
    APP_NAME: str = "AG Holding Internal Platform"
    ENVIRONMENT: str = "development"
    SQL_ECHO: bool = False
    SECRET_KEY: str = "change-me"
    # Comma-separated string; use the `cors_origins` property for the parsed list.
    BACKEND_CORS_ORIGINS: str = "http://localhost:5173"
    # Public base URLs. Leave blank to auto-derive from the incoming request
    # (works on any host/IP behind the bundled nginx); set them for a fixed
    # domain or to force https.
    PUBLIC_BASE_URL: str = ""
    FRONTEND_BASE_URL: str = ""
    # Comma-separated email domains allowed to sign in (empty = allow any).
    # New accounts still land in "pending" until an admin approves them.
    ALLOWED_EMAIL_DOMAINS: str = ""
    # Run the in-process background scheduler (asset warranty/maintenance alerts).
    RUN_SCHEDULER: bool = True
    # Escape hatch to allow demo-data seeding even in production (default: off).
    ALLOW_DEMO_SEED: bool = False
    # Bootstrap admin, created on first start when there are no users yet. The
    # account is forced to change its password on first login.
    DEFAULT_ADMIN_EMAIL: str = "admin@agholding.net"
    DEFAULT_ADMIN_PASSWORD: str = "admin"

    # Database
    DATABASE_URL: str = "postgresql+psycopg://platform:platform@localhost:5432/platform"

    # Azure Entra ID
    AZURE_TENANT_ID: str = ""
    AZURE_CLIENT_ID: str = ""
    AZURE_CLIENT_SECRET: str = ""
    AZURE_REDIRECT_URI: str = "http://localhost:8000/api/auth/callback"

    # Session JWT
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 480

    # Storage
    MEDIA_ROOT: str = "./media"
    MEDIA_URL: str = "/media"
    BACKUP_ROOT: str = "./backups"
    BACKUP_RETENTION_DAYS: int = 30
    BACKUP_HOUR_DUBAI: int = 2
    BACKUP_IMPORT_MAX_BYTES: int = 5 * 1024 * 1024 * 1024
    AI_BASE_URL: str = ""
    AI_API_KEY: str = ""
    AI_MODEL: str = ""
    AI_MAX_INPUT_CHARS: int = 2000
    AI_MAX_CONTEXT_CHARS: int = 12000

    # SharePoint Intelligence: independent of the existing AI Help endpoint.
    SHAREPOINT_ENABLED: bool = False
    SHAREPOINT_TENANT_ID: str = ""
    SHAREPOINT_CLIENT_ID: str = ""
    SHAREPOINT_CLIENT_SECRET: str = ""
    SHAREPOINT_SITE_ID: str = ""
    SHAREPOINT_DRIVE_ID: str = ""
    SHAREPOINT_FOLDER_ID: str = ""
    SHAREPOINT_REDIRECT_URI: str = "http://localhost:5173/api/sharepoint/callback"
    SHAREPOINT_ENCRYPTION_KEY: str = ""
    SHAREPOINT_PREVIOUS_ENCRYPTION_KEYS: str = ""
    SHAREPOINT_OPENAI_API_KEY: str = ""
    SHAREPOINT_OPENAI_MODEL: str = ""
    SHAREPOINT_REVIEWER_IDS: str = ""
    SHAREPOINT_POLLING_ENABLED: bool = True
    SHAREPOINT_SYNC_INTERVAL_SECONDS: int = 60
    SHAREPOINT_MAX_FILE_BYTES: int = 25 * 1024 * 1024
    SHAREPOINT_MAX_TEXT_CHARS: int = 200000
    SHAREPOINT_MAX_ITEMS: int = 2000
    SHAREPOINT_NER_LANGUAGES: str = "all"
    SHAREPOINT_NER_MODEL_DIR: str = "./nlp-models"
    SHAREPOINT_PARSER_TIMEOUT_SECONDS: int = 120

    # Microsoft Teams Personal Assistant. This is a delegated, per-user OAuth
    # integration and is intentionally separate from SharePoint and the
    # outbound Teams webhook below.
    TEAMS_ENABLED: bool = False
    TEAMS_TENANT_ID: str = ""
    TEAMS_CLIENT_ID: str = ""
    TEAMS_CLIENT_SECRET: str = ""
    TEAMS_REDIRECT_URI: str = "http://localhost:5173/api/teams/callback"
    TEAMS_ENCRYPTION_KEY: str = ""
    TEAMS_OPENAI_MODEL: str = ""
    TEAMS_OPENAI_API_KEY: str = ""
    # Optional per-request Teams attachment analysis. These limits are kept
    # deliberately smaller than SharePoint ingestion because Teams content is
    # fetched live with an individual user's delegated token.
    TEAMS_ATTACHMENTS_ENABLED: bool = False
    TEAMS_ATTACHMENTS_MAX_FILES: int = 3
    TEAMS_ATTACHMENTS_MAX_FILE_BYTES: int = 10 * 1024 * 1024
    TEAMS_ATTACHMENTS_MAX_PAGES: int = 20
    TEAMS_ATTACHMENTS_MAX_TEXT_CHARS: int = 50_000
    TEAMS_ATTACHMENTS_OCR_TIMEOUT_SECONDS: int = 60

    # SMTP (optional — used to email secure-transfer links)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_STARTTLS: bool = True
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""

    # Outbound notification fan-out (optional).
    SLACK_WEBHOOK_URL: str = ""
    # Microsoft Teams incoming webhook (optional).
    TEAMS_WEBHOOK_URL: str = ""
    # Master switch: also email/Slack/Teams in-app notifications as created.
    NOTIFY_OUTBOUND: bool = False

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.BACKEND_CORS_ORIGINS.split(",") if o.strip()]

    @property
    def allowed_domains(self) -> list[str]:
        return [
            d.strip().lstrip("@").lower()
            for d in self.ALLOWED_EMAIL_DOMAINS.split(",")
            if d.strip()
        ]

    @property
    def azure_discovery_url(self) -> str:
        return (
            f"https://login.microsoftonline.com/{self.AZURE_TENANT_ID}"
            "/v2.0/.well-known/openid-configuration"
        )

    @property
    def azure_authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.AZURE_TENANT_ID}"


# Secrets that ship as defaults and must never survive into production.
_INSECURE_SECRETS = {"change-me", "change-me-to-a-long-random-string"}


def assert_production_secrets(s: "Settings") -> None:
    """Refuse to run production with shipped-default credentials.

    A default ``SECRET_KEY`` lets anyone forge an admin session JWT (the token is
    only signed, not encrypted), so this is a hard boot failure rather than a
    warning. Called from the app's startup lifespan so import-only use (tooling,
    tests inspecting the app) is unaffected.
    """
    if s.ENVIRONMENT.lower() != "production":
        return
    problems: list[str] = []
    if s.SECRET_KEY in _INSECURE_SECRETS or len(s.SECRET_KEY) < 32:
        problems.append(
            "SECRET_KEY must be set to a unique random value of at least 32 "
            "characters (the default lets attackers forge admin tokens)."
        )
    if s.DEFAULT_ADMIN_PASSWORD == "admin":
        problems.append(
            "DEFAULT_ADMIN_PASSWORD must be changed from the public default."
        )
    if problems:
        raise RuntimeError(
            "Refusing to start in production with insecure configuration:\n  - "
            + "\n  - ".join(problems)
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
