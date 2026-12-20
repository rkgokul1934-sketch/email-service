"""
GTMR Email Service - Configuration
Standalone email microservice settings.
"""
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    APP_NAME: str = "Email Outreach Service"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True
    STANDALONE_MODE: bool = True

    # Own database
    DATABASE_URL: str = "postgresql+asyncpg://email:email_secret@email-db:5432/email_db"

    # Shared Redis (DB 1)
    REDIS_URL: str = "redis://redis:6379/1"

    # External CRM / Analytics integrations (disabled by default in STANDALONE_MODE)
    GTMR_API_URL: str = ""
    GTMR_SERVICE_KEY: str = ""
    ANALYTICS_SERVICE_URL: str = ""

    # JWT (shared with GTMR for token validation)
    JWT_SECRET_KEY: str = "dev-secret-key-do-not-use-in-prod"
    JWT_ALGORITHM: str = "HS256"

    # AI Provider
    BEDROCK_API_URL: str = ""
    BEDROCK_API_KEY: str = ""
    BEDROCK_MODEL: str = "minimax.minimax-m2.5"

    # Email sending
    SMTP_ENCRYPTION_KEY: str = ""
    BASE_URL: str = "http://localhost:8001"
    APPEND_TID_ON_CLICK_REDIRECT: bool = False

    # Queue config (email generation)
    EMAIL_QUEUE_ENABLED: bool = True
    EMAIL_QUEUE_SCAN_INTERVAL: int = 600  # seconds
    EMAIL_QUEUE_POLL_INTERVAL: int = 15
    EMAIL_QUEUE_MAX_CONCURRENT: int = 2

    # Regen worker config (Phase 2: auto-regen existing low-confidence drafts)
    EMAIL_REGEN_ENABLED: bool = True
    EMAIL_REGEN_SCAN_INTERVAL: int = 300        # seconds between regen batch runs (5 min)
    EMAIL_REGEN_BATCH_SIZE: int = 5             # max drafts processed per batch
    EMAIL_REGEN_LOW_SCORE_THRESHOLD: int = 75  # confidence score below this triggers regen

    # Send worker config
    EMAIL_SEND_ENABLED: bool = True
    EMAIL_SEND_SCAN_INTERVAL: int = 60       # Scan for approved drafts every 60s
    EMAIL_SEND_POLL_INTERVAL: int = 10       # Worker poll interval
    EMAIL_SEND_MAX_RETRIES: int = 3          # Max SMTP retries per job

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()

# ── Startup validation ──
def validate_config():
    """Validate critical configuration on startup."""
    if not settings.SMTP_ENCRYPTION_KEY:
        import warnings
        warnings.warn(
            "SMTP_ENCRYPTION_KEY is not set! Email password encryption will fail. "
            "Set this env var before creating senders.",
            RuntimeWarning,
            stacklevel=2,
        )

validate_config()
