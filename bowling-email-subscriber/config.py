from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApplicationSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="APPLICATION_",
        extra="ignore",
    )

    NAME: str = "bowling-subscriber"
    VERSION: str = "0.1.0"


class GoogleSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="GOOGLE_OAUTH_",
        extra="ignore",
    )

    CLIENT_ID: str
    CLIENT_SECRET: SecretStr


class OpenAISettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="OPENAI_",
        extra="ignore",
    )

    API_KEY: SecretStr


class GmailSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="GMAIL_", extra="ignore"
    )

    PUBSUB_TOPIC: str = "projects/bowling-subscriber/topics/gmail-inbox"
    TOKEN_JSON: SecretStr | None = None
    DATABASE_URL: SecretStr | None = Field(
        default=None, validation_alias="DATABASE_URL"
    )
    PUSH_AUDIENCE: str | None = None
    PUSH_SERVICE_ACCOUNT: str | None = None
    WATCH_AUDIENCE: str | None = None
    WATCH_SERVICE_ACCOUNT: str | None = None
    # Local-hosting mode (see docs/local-hosting.md): run on an always-on
    # laptop behind a Cloudflare Tunnel instead of Cloud Run. Enables the
    # durable SQLite push queue with ack-fast 204s, the background worker
    # (queue drain + Gmail watch renewal), and warm Gmail/Playwright paths.
    # Off by default so cloud behavior is unchanged.
    LOCAL_MODE: bool = False
    # SQLite state file for local mode. Defaults to gmail-history.sqlite3
    # next to the app. Ignored unless LOCAL_MODE is on.
    SQLITE_PATH: str | None = None
    # How often the local worker renews the Gmail watch (it expires after
    # 7 days). Ignored unless LOCAL_MODE is on.
    WATCH_RENEW_INTERVAL_HOURS: float = 24.0
    ADMIN_TOKEN: SecretStr | None = None


class LogfireSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="LOGFIRE_",
        extra="ignore",
    )

    TOKEN: SecretStr | None = None


class Settings(BaseModel):
    app: ApplicationSettings = Field(default_factory=ApplicationSettings)
    google: GoogleSettings = Field(default_factory=GoogleSettings)
    openai: OpenAISettings = Field(default_factory=OpenAISettings)


def get_settings() -> Settings:
    return Settings()
