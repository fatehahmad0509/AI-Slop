from functools import lru_cache
import ipaddress
import re
from pathlib import Path

from limits import parse_many
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

# Proxies whose X-Forwarded-For entries are skipped when looking for the client:
# loopback/private ranges (Render's internal hop) and Cloudflare's published edge ranges
# (https://www.cloudflare.com/ips-v4 and /ips-v6). The Cloudflare Workers egress range
# (2a06:98c0::/29) is deliberately NOT trusted: a Worker can set its own X-Forwarded-For, so
# trusting its address would make an attacker-chosen entry the rate-limit key.
DEFAULT_TRUSTED_PROXY_CIDRS = (
    "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7,"
    "173.245.48.0/20,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,141.101.64.0/18,"
    "108.162.192.0/18,190.93.240.0/20,188.114.96.0/20,197.234.240.0/22,198.41.128.0/17,"
    "162.158.0.0/15,104.16.0.0/13,104.24.0.0/14,172.64.0.0/13,131.0.72.0/22,"
    "2400:cb00::/32,2606:4700::/32,2803:f800::/32,2405:b500::/32,2405:8100::/32,"
    "2c0f:f248::/32"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Optional at startup so the app (and static frontend) can boot without a key;
    # analysis calls fail with 502 "service not configured" instead.
    groq_api_key: SecretStr | None = None
    groq_vision_model: str = ""
    groq_text_model: str = ""
    rate_limit: str = "5/minute"
    # Same-origin frontend needs no CORS (empty = no CORS middleware). For a separately hosted frontend:
    # exact origins, comma-separated, validated and normalised by _valid_cors_origins.
    cors_origins: str = ""
    # 0 = ignore X-Forwarded-For (no proxy in front); >0 = read it, see rate_limit.client_ip_key.
    # Default 0 (fail-closed): without a proxy in front, X-Forwarded-For is client-controlled.
    # render.yaml sets 1 for the Render deployment.
    trusted_proxy_count: int = Field(default=0, ge=0)
    trusted_proxy_cidrs: str = DEFAULT_TRUSTED_PROXY_CIDRS
    # Concurrent image decode + Groq stage (the body-receiving stage does NOT hold one of these slots).
    max_concurrent_uploads: int = Field(default=4, ge=1)
    # Total bytes of /image bodies buffered in RAM at once (counted while they arrive, released when
    # the request ends). Slow droppers hold few bytes, so they cannot starve others.
    max_inflight_body_bytes: int = Field(default=48 * 1024 * 1024, ge=1024 * 1024)
    # In-app ceiling on in-flight POSTs (/text + /image). Keep well below uvicorn --limit-concurrency
    # so a flood gets JSON 503 here instead of uvicorn's plain-text 503 for every request (GET / too).
    max_inflight_posts: int = Field(default=100, ge=1)
    groq_timeout_seconds: float = Field(default=30, gt=0)
    # Receiving a POST body: hard total cap, max silence between chunks, and a minimum transfer rate
    # (checked per 10 s window, so a fast burst cannot buy a slow drip afterwards). Violations get 408
    # and cost one budget unit. 120 s allows a full 10 MB image at ~0.7 Mbit/s upstream (the sliding-window
    # minimum rate and the idle timeout already cut drip-feeding, so the total cap can stay generous).
    upload_read_timeout_seconds: float = Field(default=120, gt=0)
    upload_idle_timeout_seconds: float = Field(default=10, gt=0)
    upload_min_bytes_per_second: int = Field(default=16 * 1024, ge=0)
    # /text bodies are <= 100 KB: a much shorter total cap than the image one.
    text_read_timeout_seconds: float = Field(default=15, gt=0)
    # Budget per network (limits how much Groq spend a single network can cause): IPv6 /56 ...
    network_rate_limit: str = "60/hour"
    # ... and IPv4 /24 (higher: a /24 is a small, often shared allocation, e.g. campus/NAT).
    network_rate_limit_ipv4: str = "200/hour"
    # In-flight requests per client key (Groq calls and slow bodies hold a slot).
    max_concurrent_per_key_image: int = Field(default=1, ge=1)
    max_concurrent_per_key_text: int = Field(default=2, ge=1)
    groq_max_completion_tokens: int = Field(default=2048, ge=64)

    @field_validator("rate_limit", "network_rate_limit", "network_rate_limit_ipv4")
    @classmethod
    def _valid_rate_limit(cls, v: str) -> str:
        # slowapi swallows a bad limit string at request time and stops limiting (fail-open).
        try:
            parse_many(v)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"invalid rate limit {v!r}; expected e.g. '5/minute'") from exc
        return v

    @field_validator("cors_origins")
    @classmethod
    def _valid_cors_origins(cls, v: str) -> str:
        # A browser Origin is exactly scheme://host[:port] (lowercase, no path, no trailing slash), so
        # anything else would silently never match. Normalise the harmless cases, fail on the rest.
        out = []
        for item in v.split(","):
            origin = item.strip().rstrip("/")
            if not origin:
                continue
            if origin == "*":
                raise ValueError("CORS_ORIGINS must list exact origins; '*' is not accepted")
            if not re.fullmatch(r"https?://[^/\s?#@]+", origin, re.IGNORECASE):
                raise ValueError(
                    f"invalid CORS origin {item.strip()!r}; expected scheme://host[:port] with no path, "
                    "e.g. https://aislop.example.com"
                )
            out.append(origin.lower())
        return ",".join(out)

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def _valid_cidrs(cls, v: str) -> str:
        for item in v.split(","):
            if item.strip():
                ipaddress.ip_network(item.strip(), strict=False)  # ValueError -> validation error
        return v

    @property
    def trusted_networks(self) -> list:
        return [ipaddress.ip_network(c.strip(), strict=False) for c in self.trusted_proxy_cidrs.split(",") if c.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
