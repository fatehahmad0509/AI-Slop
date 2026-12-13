"""Talks to Groq in JSON mode, validates the answer, retries once if it is not valid."""

import json
import logging
from functools import lru_cache

from groq import AsyncGroq, BadRequestError
from pydantic import ValidationError

from .config import get_settings
from .errors import AppError
from .prompts import (
    IMAGE_SYSTEM_PROMPT,
    IMAGE_USER_PROMPT,
    TEXT_SYSTEM_PROMPT,
    build_text_user_message,
)
from .schemas import AnalysisResult, ModelOutput

logger = logging.getLogger("aislop")

NOT_CONFIGURED = "Analysis service is not configured."


@lru_cache
def get_client() -> AsyncGroq:
    key = get_settings().groq_api_key
    if key is None or not key.get_secret_value():
        raise AppError(502, NOT_CONFIGURED)
    return AsyncGroq(api_key=key.get_secret_value(), timeout=30, max_retries=0)


def parse_answer(content: str | None) -> AnalysisResult:
    """Turn the model's text into a result. Raises ValueError if it is unusable."""
    try:
        raw = ModelOutput.model_validate(json.loads(content or ""))
    except ValidationError as exc:
        raise ValueError("bad shape") from exc
    if raw.real_percent is not None:
        real = raw.real_percent
    elif raw.fake_percent is not None:
        real = 100 - raw.fake_percent
    else:
        raise ValueError("no percentages")
    real = max(0, min(100, round(real)))
    description = raw.description.strip()[:1000] or "No explanation was provided."
    return AnalysisResult(real_percent=real, fake_percent=100 - real, description=description)


async def ask_groq(messages: list[dict], model: str) -> AnalysisResult:
    if not model:
        raise AppError(502, NOT_CONFIGURED)
    client = get_client()
    extra = {}
    if model.startswith("openai/gpt-oss"):
        extra["reasoning_effort"] = "low"  # only gpt-oss models accept this

    for attempt in (1, 2):  # try, then retry once if the answer is unusable
        try:
            completion = await client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
                max_completion_tokens=2048,  # reasoning models spend tokens thinking too
                **extra,
            )
            return parse_answer(completion.choices[0].message.content)
        except ValueError:  # bad JSON from the model: retry
            logger.warning("Unusable Groq answer (attempt %d)", attempt)
        except BadRequestError as exc:  # retry only if Groq rejected the model's JSON
            error = exc.body.get("error") if isinstance(exc.body, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            if code != "json_validate_failed":
                logger.error("Groq rejected the request: %s", code)  # error code only, no key
                raise AppError(502, "The analysis service is currently unavailable. Please try again later.") from None
            logger.warning("Groq rejected the JSON (attempt %d)", attempt)
        except Exception as exc:  # network, auth, timeout, rate limit at Groq...
            logger.error("Groq call failed: %s", type(exc).__name__)  # type only, never the message
            raise AppError(502, "The analysis service is currently unavailable. Please try again later.") from None
    raise AppError(502, "The analysis service returned an invalid response. Please try again.")


async def analyze_text(text: str) -> AnalysisResult:
    messages = [
        {"role": "system", "content": TEXT_SYSTEM_PROMPT},
        {"role": "user", "content": build_text_user_message(text)},
    ]
    return await ask_groq(messages, get_settings().groq_text_model)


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
    return await ask_groq(messages, get_settings().groq_vision_model)
