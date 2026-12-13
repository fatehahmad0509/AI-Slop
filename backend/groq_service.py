"""Groq integration: JSON-mode calls, Pydantic validation, normalization, one retry."""

import json
import logging
import math
from functools import lru_cache
from typing import Any

from groq import AsyncGroq, BadRequestError
from pydantic import ValidationError

from .config import get_settings
from .errors import UpstreamError
from .prompts import (
    IMAGE_SYSTEM_PROMPT,
    IMAGE_USER_PROMPT,
    TEXT_SYSTEM_PROMPT,
    build_text_user_message,
)
from .schemas import AnalysisResult, LLMRawResult

logger = logging.getLogger("aislop")

MAX_MODEL_OUTPUT_CHARS = 20_000  # longer model output is treated as invalid before any parsing
MAX_DESCRIPTION_CHARS = 1000
MAX_ATTEMPTS = 2  # first try + one retry on invalid model output
_NOT_CONFIGURED = "Analysis service is not configured."
_UNAVAILABLE = "The analysis service is currently unavailable. Please try again later."
_BAD_OUTPUT = "The analysis service returned an invalid response. Please try again."


class _InvalidModelOutput(Exception):
    pass


@lru_cache
def _get_client() -> AsyncGroq:
    settings = get_settings()
    if settings.groq_api_key is None or not settings.groq_api_key.get_secret_value():
        raise UpstreamError(_NOT_CONFIGURED)
    # max_retries=0: our own retry policy applies only to invalid JSON, not API errors.
    return AsyncGroq(
        api_key=settings.groq_api_key.get_secret_value(),
        timeout=settings.groq_timeout_seconds,
        max_retries=0,
    )


def _clamp_round(value: float) -> int:
    return max(0, min(100, int(math.floor(value + 0.5))))


def _parse_json(content: str) -> Any:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        # Some models wrap the object in prose/fences despite JSON mode.
        # Linear-time slice (a greedy regex is quadratic on long runs of "{").
        start, end = content.find("{"), content.rfind("}")
        if 0 <= start < end:
            return json.loads(content[start : end + 1])
        raise


def normalize(raw: LLMRawResult) -> AnalysisResult:
    """real is authoritative; fake = 100 - real. Falls back to fake if real is missing."""
    real = raw.real_percent
    fake = raw.fake_percent
    if real is not None and not math.isfinite(real):
        real = None
    if fake is not None and not math.isfinite(fake):
        fake = None
    if real is not None:
        real_i = _clamp_round(real)
    elif fake is not None:
        real_i = 100 - _clamp_round(fake)
    else:
        raise _InvalidModelOutput("no percentages")
    description = raw.description.strip()[:MAX_DESCRIPTION_CHARS].strip() or "No explanation was provided by the model."
    return AnalysisResult(real_percent=real_i, fake_percent=100 - real_i, description=description)


def _parse_result(content: str | None) -> AnalysisResult:
    if not content:
        raise _InvalidModelOutput("empty")
    if len(content) > MAX_MODEL_OUTPUT_CHARS:
        raise _InvalidModelOutput("too long")
    try:
        data = _parse_json(content)
        if not isinstance(data, dict):
            raise _InvalidModelOutput("not an object")
        return normalize(LLMRawResult.model_validate(data))
    except (ValueError, ValidationError, RecursionError) as exc:  # JSONDecodeError is a ValueError
        raise _InvalidModelOutput(type(exc).__name__) from None


def _error_body(exc: BadRequestError) -> dict:
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return {}
    inner = body.get("error", body)
    return inner if isinstance(inner, dict) else {}


def _error_code(exc: BadRequestError) -> str | None:
    code = _error_body(exc).get("code")
    return code if isinstance(code, str) else None


def _failed_generation(exc: BadRequestError) -> str | None:
    value = _error_body(exc).get("failed_generation")
    return value if isinstance(value, str) else None


async def _complete_json(messages: list[dict], model: str) -> AnalysisResult:
    if not model:
        raise UpstreamError(_NOT_CONFIGURED)
    client = _get_client()
    settings = get_settings()
    extra: dict = {}
    if model.startswith("openai/gpt-oss"):
        extra["reasoning_effort"] = "low"  # only the gpt-oss family accepts low/medium/high
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            completion = await client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
                max_completion_tokens=settings.groq_max_completion_tokens,
                **extra,
            )
            content = completion.choices[0].message.content
        except BadRequestError as exc:
            # In JSON mode Groq reports unparseable model output as HTTP 400 json_validate_failed
            # instead of returning content: treat it like invalid output (salvage, else retry).
            if _error_code(exc) != "json_validate_failed":
                logger.error("Groq call failed: %s", type(exc).__name__)
                raise UpstreamError(_UNAVAILABLE) from None
            try:
                return _parse_result(_failed_generation(exc))
            except _InvalidModelOutput as inner:
                logger.warning(
                    "Groq json_validate_failed (attempt %d/%d): %s", attempt, MAX_ATTEMPTS, inner
                )
                continue
        except Exception as exc:  # network, auth, upstream 4xx/5xx, timeout
            # Log the exception type only; messages could echo request data.
            logger.error("Groq call failed: %s", type(exc).__name__)
            raise UpstreamError(_UNAVAILABLE) from None
        try:
            return _parse_result(content)
        except _InvalidModelOutput as exc:
            logger.warning("Invalid model output (attempt %d/%d): %s", attempt, MAX_ATTEMPTS, exc)
    raise UpstreamError(_BAD_OUTPUT)


async def analyze_text(text: str) -> AnalysisResult:
    messages = [
        {"role": "system", "content": TEXT_SYSTEM_PROMPT},
        {"role": "user", "content": build_text_user_message(text)},
    ]
    return await _complete_json(messages, get_settings().groq_text_model)


async def analyze_image(b64_jpeg: str) -> AnalysisResult:
    messages = [
        {"role": "system", "content": IMAGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": IMAGE_USER_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpeg}"}},
            ],
        },
    ]
    return await _complete_json(messages, get_settings().groq_vision_model)
