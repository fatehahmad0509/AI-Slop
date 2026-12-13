import json

import pytest

from backend import groq_service
from backend.errors import UpstreamError


def reply(real=None, fake=None, desc="ok"):
    d = {"description": desc}
    if real is not None:
        d["real_percent"] = real
    if fake is not None:
        d["fake_percent"] = fake
    return json.dumps(d)


async def run(text="hello"):
    return await groq_service.analyze_text(text)


@pytest.mark.parametrize(
    "content,expected",
    [
        (reply(70, 70), (70, 30)),
        (reply(40, 60), (40, 60)),
        (reply(33.6, 10), (34, 66)),
        (reply(150, 0), (100, 0)),
        (reply(-20, 50), (0, 100)),
        (reply(fake=80), (20, 80)),
        (reply("65", "35"), (65, 35)),
    ],
)
async def test_normalization(fake_groq, content, expected):
    fake_groq([content])
    r = await run()
    assert (r.real_percent, r.fake_percent) == expected
    assert r.real_percent + r.fake_percent == 100


async def test_json_wrapped_in_fence_is_parsed(fake_groq):
    fake_groq(["```json\n" + reply(10, 90) + "\n```"])
    assert (await run()).fake_percent == 90


async def test_retry_once_on_invalid_json(fake_groq):
    fake = fake_groq(["not json", reply(20, 80)])
    r = await run()
    assert r.fake_percent == 80
    assert len(fake.calls) == 2


async def test_two_invalid_outputs_raise_502(fake_groq):
    fake = fake_groq(["nope", json.dumps({"description": "no numbers"})])
    with pytest.raises(UpstreamError):
        await run()
    assert len(fake.calls) == 2


async def test_api_exception_not_retried(fake_groq):
    fake = fake_groq([RuntimeError("boom gsk_SECRET_TEST_KEY")])
    with pytest.raises(UpstreamError) as ei:
        await run()
    assert len(fake.calls) == 1
    assert "gsk_" not in ei.value.message


def bad_request(code="json_validate_failed", failed=None, nested=True):
    import groq
    import httpx

    err = {"message": "Failed to generate JSON.", "type": "invalid_request_error", "code": code}
    if failed is not None:
        err["failed_generation"] = failed
    body = {"error": err} if nested else err
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return groq.BadRequestError("400", response=httpx.Response(400, request=req), body=body)


@pytest.mark.parametrize("nested", [True, False])
async def test_json_validate_failed_is_retried(fake_groq, nested):
    fake = fake_groq([bad_request(nested=nested), reply(20, 80)])
    r = await run()
    assert r.fake_percent == 80
    assert len(fake.calls) == 2


async def test_json_validate_failed_twice_is_502(fake_groq):
    fake = fake_groq([bad_request(), bad_request()])
    with pytest.raises(UpstreamError) as ei:
        await run()
    assert len(fake.calls) == 2
    assert "invalid response" in ei.value.message


async def test_json_validate_failed_salvages_failed_generation(fake_groq):
    fake = fake_groq([bad_request(failed="```json\n" + reply(10, 90) + "\n```")])
    r = await run()
    assert r.fake_percent == 90
    assert len(fake.calls) == 1


async def test_other_bad_request_not_retried(fake_groq):
    fake = fake_groq([bad_request(code="model_not_found"), reply(20, 80)])
    with pytest.raises(UpstreamError):
        await run()
    assert len(fake.calls) == 1


async def test_request_uses_json_mode_and_configured_model(fake_groq):
    fake = fake_groq([reply(50, 50)])
    await run("some text")
    call = fake.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["model"] == "test-text-model"
    assert "some text" in call["messages"][1]["content"]


async def test_image_message_shape(fake_groq):
    fake = fake_groq([reply(50, 50)])
    await groq_service.analyze_image("QUJD")
    call = fake.calls[0]
    assert call["model"] == "test-vision-model"
    part = call["messages"][1]["content"][1]
    assert part["image_url"]["url"] == "data:image/jpeg;base64,QUJD"


async def test_missing_model_is_502(monkeypatch):
    monkeypatch.setenv("GROQ_TEXT_MODEL", "")
    with pytest.raises(UpstreamError):
        await run()


async def test_missing_api_key_is_502(monkeypatch):
    monkeypatch.setenv("GROQ_TEXT_MODEL", "m")
    monkeypatch.setenv("GROQ_API_KEY", "")
    groq_service._get_client.cache_clear()
    with pytest.raises(UpstreamError) as ei:
        await run()
    assert "not configured" in ei.value.message


async def test_completion_is_capped_and_reasoning_effort_only_for_gpt_oss(fake_groq, monkeypatch):
    fake = fake_groq([reply(50, 50), reply(50, 50)])
    monkeypatch.setenv("GROQ_TEXT_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_VISION_MODEL", "qwen/some-vision")
    from backend.config import get_settings

    get_settings.cache_clear()
    await run()
    assert fake.calls[0]["max_completion_tokens"] == 2048
    assert fake.calls[0]["reasoning_effort"] == "low"
    await groq_service.analyze_image("AAAA")
    assert fake.calls[1]["max_completion_tokens"] == 2048
    assert "reasoning_effort" not in fake.calls[1]  # other models may reject the parameter


async def test_many_braces_do_not_block_the_event_loop(fake_groq):
    import time

    fake_groq(["{" * 15_000, "{" * 15_000])
    t = time.perf_counter()
    with pytest.raises(UpstreamError):
        await run()
    assert time.perf_counter() - t < 5.0


async def test_oversized_model_output_is_rejected_without_parsing(fake_groq):
    huge = json.dumps({"real_percent": 10, "description": "x" * 30_000})
    fake = fake_groq([huge, huge])
    with pytest.raises(UpstreamError):
        await run()
    assert len(fake.calls) == 2


async def test_deeply_nested_output_is_invalid_not_a_500(fake_groq):
    fake_groq(["[" * 15_000, "[" * 15_000])
    with pytest.raises(UpstreamError):
        await run()


async def test_prose_wrapped_json_still_parsed(fake_groq):
    fake_groq(["Sure! ```json" + chr(10) + reply(30, 70) + chr(10) + "```"])
    assert (await run()).real_percent == 30


async def test_description_is_truncated(fake_groq):
    fake_groq([reply(50, 50, desc="y" * 5000)])
    assert len((await run()).description) == groq_service.MAX_DESCRIPTION_CHARS
