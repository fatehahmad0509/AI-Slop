from functools import lru_cache
from pathlib import Path

import limits
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    # The app starts without a key; analysis then returns 502 "not configured".
    groq_api_key: SecretStr | None = None
    groq_vision_model: str = ""
    groq_text_model: str = ""
    rate_limit: str = "5/minute"
    # True only when every request passes through Cloudflare (Render). Then the client IP is
    # read from CF-Connecting-IP. Leave False otherwise: clients could fake the header.
    behind_cloudflare: bool = False

    @field_validator("rate_limit")
    @classmethod
    def valid_limit(cls, v: str) -> str:
        limits.parse_many(v)  # raises ValueError on typos like "5/min"; otherwise slowapi would silently not limit
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
