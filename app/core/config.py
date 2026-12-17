from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Alera Backend API"
    app_version: str = "0.1.0"
    environment: str = "development"
    allow_legacy_test_actor: bool = False

    database_url: str | None = None
    sql_echo: bool = False

    # Dedicated send-only onboarding transport, never enabled implicitly.
    onboarding_email_enabled: bool = False
    gmail_client_id: SecretStr | None = None
    gmail_client_secret: SecretStr | None = None
    gmail_refresh_token: SecretStr | None = None
    gmail_sender: str | None = None

    fcm_enabled: bool = False
    firebase_project_id: str | None = None
    firebase_service_account_json: SecretStr | None = None

    sms_enabled: bool = False
    semaphore_api_key: SecretStr | None = None
    semaphore_sender_name: str | None = None
    semaphore_api_url: str = "https://api.semaphore.co/api/v4/messages"
    sms_timeout_seconds: float = 10.0

    device_heartbeat_stale_seconds: int = 150
    device_liveness_check_seconds: int = 30
    watch_not_worn_grace_seconds: int = 180

    inactivity_timezone: str = "Asia/Manila"
    inactivity_threshold_hours: int = 8
    inactivity_day_start_hour: int = 6
    inactivity_day_end_hour: int = 22
    activity_step_stale_seconds: int = 900

    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.8-flash"
    ai_insights_enabled: bool = False

    alera_jwt_secret: str | None = None
    alera_jwt_access_token_minutes: int = 60

    # Admin identity-first login only. Always enforced; no disable switch.
    admin_login_identity_limit: int = Field(default=5, ge=1, le=20)
    admin_login_identity_window_seconds: int = Field(default=300, ge=60, le=900)
    admin_login_service_limit: int = Field(default=30, ge=1, le=120)
    admin_login_service_window_seconds: int = Field(default=60, ge=30, le=120)

    reminder_lifecycle_secret: SecretStr | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    supabase_url: str | None = None
    supabase_secret_key: SecretStr | None = None
    supabase_patient_photo_bucket: str = "patient-profile-photos"


@lru_cache
def get_settings() -> Settings:
    return Settings()
