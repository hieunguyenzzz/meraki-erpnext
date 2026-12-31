"""
Centralized configuration using Pydantic Settings.

All environment variables are loaded and validated here.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ERPNext
    erpnext_url: str = "http://merakierp.loc"
    erpnext_api_key: str = ""
    erpnext_api_secret: str = ""

    # MinIO (optional)
    minio_endpoint: str | None = None
    minio_access_key: str | None = None
    minio_secret_key: str | None = None
    minio_bucket: str = "email-attachments"
    minio_secure: bool = True

    # classifier-agent service (reads expense bill photos)
    classifier_service_url: str = "http://classifier-agent:8002"

    # reCAPTCHA (for public inquiry form)
    recaptcha_secret_key: str = ""

    # Shared secret for the public website contact form (server-to-server)
    website_inquiry_secret: str = ""

    # Google Calendar integration
    google_service_account_json: str = ""  # Full JSON string of service account key
    google_organizer_email: str = ""  # Google account the SA impersonates (e.g. xuanhoang@merakiwp.com)

    @property
    def erpnext_auth_header(self) -> dict[str, str]:
        """ERPNext API authorization header."""
        return {"Authorization": f"token {self.erpnext_api_key}:{self.erpnext_api_secret}"}


# Global settings instance
settings = Settings()
