from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://voice:voice@localhost:5432/voice"

    livekit_url: str = "http://localhost:7880"
    livekit_public_url: str = "ws://localhost:7880"
    livekit_api_key: str
    livekit_api_secret: str
    agent_name: str = "support-agent"

    internal_token: str = "dev-internal-token"

    groq_api_key: str = ""
    compliance_model: str = "openai/gpt-oss-120b"
    recording_window_seconds: float = 30.0

    job_max_attempts: int = 5
    job_poll_interval: float = 1.0
    job_stale_after_seconds: float = 120.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
