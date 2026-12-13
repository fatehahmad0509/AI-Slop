import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from groq import BadRequestError

from backend import image_utils
from backend.config import get_settings
from backend.main import create_app
from backend.rate_limit import client_ip
from conftest import GOOD_REPLY, make_image


def post_text(client, text="hello world", **kwargs):
    return client.post("/text", json={"text": text}, **kwargs)


def post_image(client, data=None, content_type="image/png", name="a.png"):
    data = make_image() if data is None else data
    return client.post("/image", files={"file": (name, data, content_type)})


def assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert body["error"] == code
    assert isinstance(body["message"], str) and body["message"]


# ---------- basics ----------

def test_health_get_and_head(client):
    assert client.get("/health").status_code == 200
    assert client.get("/health").text == "OK"
    assert client.head("/health").status_code == 200


def test_frontend_is_served(client):
    assert client.get("/").status_code == 200
    assert client.get("/app.js").status_code == 200


def test_security_headers(client):
    r = client.get("/health")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


def test_unknown_path_is_json_404(client):
    assert_error(client.get("/nope/x"), 404, "not_found")


def test_wrong_method_is_json_405(client):
    assert_error(client.post("/health"), 405, "method_not_allowed")


def test_unexpected_error_is_json_500_without_details(client, monkeypatch):
    async def boom(text):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr("backend.groq_service.analyze_text", boom)
    r = post_text(client)
    assert_error(r, 500, "internal_error")
    assert "secret" not in r.text
    assert "content-security-policy" in r.headers


def test_huge_content_length_is_413(client):
    r = client.post("/text", content=b"x", headers={"content-length": str(50 * 1024 * 1024)})
    assert_error(r, 413, "payload_too_large")


# ---------- /text ----------

def test_text_success(client, fake_groq):
    fake = fake_groq([GOOD_REPLY])
    r = post_text(client)
    assert r.status_code == 200
    assert r.json() == {"real_percent": 30, "fake_percent": 70, "description": "Looks generated."}
    call = fake.calls[0]
    assert call["model"] == "test-text-model"
    assert call["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("text", ["", "   \n\t ", "x" * 5001])
def test_text_invalid_is_422(client, text):
    assert_error(post_text(client, text), 422, "validation_error")


def test_text_exactly_5000_chars_is_ok(client, fake_groq):
    fake_groq([GOOD_REPLY])
    assert post_text(client, "x" * 5000).status_code == 200


def test_text_missing_field_is_422(client):
    assert_error(client.post("/text", json={}), 422, "validation_error")


# ---------- /image ----------

@pytest.mark.parametrize("fmt,mime", [("PNG", "image/png"), ("JPEG", "image/jpeg")])
def test_image_success(client, fake_groq, fmt, mime):
    fake = fake_groq([GOOD_REPLY])
    r = post_image(client, make_image(fmt), mime)
    assert r.status_code == 200
    assert r.json()["real_percent"] == 30
    url = fake.calls[0]["messages"][1]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")


def test_image_with_transparency_works(client, fake_groq):
    fake_groq([GOOD_REPLY])
    assert post_image(client, make_image("PNG", mode="RGBA")).status_code == 200


def test_image_wrong_content_type_is_415(client):
    assert_error(post_image(client, make_image("GIF"), "image/gif", "a.gif"), 415, "unsupported_media_type")


def test_image_lying_content_type_is_400(client):
    assert_error(post_image(client, b"this is not an image"), 400, "bad_request")


def test_image_gif_labelled_png_is_400(client):
    assert_error(post_image(client, make_image("GIF")), 400, "bad_request")


def test_image_corrupt_is_400(client):
    assert_error(post_image(client, make_image("PNG")[:60]), 400, "bad_request")


def test_image_empty_is_400(client):
    assert_error(post_image(client, b""), 400, "bad_request")


def test_image_over_10mb_is_413(client):
    big = b"\x89PNG" + b"0" * (10 * 1024 * 1024)
    assert_error(post_image(client, big), 413, "payload_too_large")


def test_image_missing_file_is_422(client):
    assert_error(client.post("/image"), 422, "validation_error")


def test_decompression_bomb_is_400(client, monkeypatch):
    monkeypatch.setattr(image_utils.Image, "MAX_IMAGE_PIXELS", 100)
    assert_error(post_image(client, make_image(size=(500, 500))), 400, "bad_request")


def test_big_image_is_downscaled():
    from PIL import Image
    import base64, io

    b64 = image_utils.prepare_image(make_image("PNG", size=(4000, 2000)))
    img = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert img.format == "JPEG"
    assert max(img.size) == image_utils.MAX_SIDE


# ---------- Groq answer handling ----------

def test_percentages_are_normalised_to_100(client, fake_groq):
    fake_groq(['{"real_percent": 33.6, "fake_percent": 10, "description": "x"}'])
    body = post_text(client).json()
    assert body["real_percent"] == 34 and body["fake_percent"] == 66


def test_percentages_are_clamped(client, fake_groq):
    fake_groq(['{"real_percent": 250, "fake_percent": -5, "description": "x"}'])
    body = post_text(client).json()
    assert (body["real_percent"], body["fake_percent"]) == (100, 0)


def test_only_fake_percent_is_enough(client, fake_groq):
    fake_groq(['{"fake_percent": 80, "description": "x"}'])
    body = post_text(client).json()
    assert (body["real_percent"], body["fake_percent"]) == (20, 80)


def test_invalid_json_is_retried_once(client, fake_groq):
    fake = fake_groq(["not json", GOOD_REPLY])
    assert post_text(client).status_code == 200
    assert len(fake.calls) == 2


def test_invalid_json_twice_is_502(client, fake_groq):
    fake = fake_groq(["not json", '{"description": "no numbers"}'])
    assert_error(post_text(client), 502, "upstream_error")
    assert len(fake.calls) == 2


def test_groq_json_rejection_is_retried(client, fake_groq):
    response = httpx.Response(400, request=httpx.Request("POST", "https://x"))
    rejected = BadRequestError("bad", response=response, body={"error": {"code": "json_validate_failed"}})
    fake = fake_groq([rejected, GOOD_REPLY])
    assert post_text(client).status_code == 200
    assert len(fake.calls) == 2


def test_groq_error_is_502_without_retry(client, fake_groq):
    fake = fake_groq([RuntimeError("gsk_SECRET exploded")])
    r = post_text(client)
    assert_error(r, 502, "upstream_error")
    assert "gsk_" not in r.text
    assert len(fake.calls) == 1


def test_missing_key_is_502(client, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "")
    r = post_text(client)
    assert_error(r, 502, "upstream_error")
    assert r.json()["message"] == "Analysis service is not configured."


def test_gpt_oss_gets_reasoning_effort_but_others_do_not(client, fake_groq, monkeypatch):
    fake = fake_groq([GOOD_REPLY, GOOD_REPLY])
    monkeypatch.setenv("GROQ_TEXT_MODEL", "openai/gpt-oss-120b")
    get_settings.cache_clear()
    post_text(client)
    assert fake.calls[0]["reasoning_effort"] == "low"
    monkeypatch.setenv("GROQ_TEXT_MODEL", "other/model")
    get_settings.cache_clear()
    post_text(client)
    assert "reasoning_effort" not in fake.calls[1]


# ---------- rate limit ----------

def test_rate_limit_returns_json_429_with_retry_after(client, fake_groq, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    get_settings.cache_clear()
    fake_groq([GOOD_REPLY] * 3)
    assert post_text(client).status_code == 200
    assert post_text(client).status_code == 200
    r = post_text(client)
    assert_error(r, 429, "rate_limited")
    assert int(r.headers["retry-after"]) > 0


def test_rate_limit_is_shared_by_image_and_text(client, fake_groq, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    get_settings.cache_clear()
    fake_groq([GOOD_REPLY] * 3)
    assert post_text(client).status_code == 200
    assert post_image(client).status_code == 200
    assert post_text(client).status_code == 429
    assert post_image(client).status_code == 429


def test_health_is_not_rate_limited(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    get_settings.cache_clear()
    assert all(client.get("/health").status_code == 200 for _ in range(10))


def test_each_ip_has_its_own_limit(client, fake_groq, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    monkeypatch.setenv("BEHIND_CLOUDFLARE", "true")
    get_settings.cache_clear()
    fake_groq([GOOD_REPLY] * 2)
    assert post_text(client, headers={"CF-Connecting-IP": "1.1.1.1"}).status_code == 200
    assert post_text(client, headers={"CF-Connecting-IP": "2.2.2.2"}).status_code == 200
    assert post_text(client, headers={"CF-Connecting-IP": "1.1.1.1"}).status_code == 429


def test_spoofed_forwarded_header_does_not_change_the_key(client, fake_groq, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    monkeypatch.setenv("BEHIND_CLOUDFLARE", "true")
    get_settings.cache_clear()
    fake_groq([GOOD_REPLY])
    cf = {"CF-Connecting-IP": "1.1.1.1"}
    assert post_text(client, headers={**cf, "X-Forwarded-For": "3.3.3.3, 104.22.17.40"}).status_code == 200
    assert post_text(client, headers={**cf, "X-Forwarded-For": "4.4.4.4, 104.22.17.40"}).status_code == 429


def test_unlimited_rate_limit_typo_fails_at_startup(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "5/min")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="rate_limit"):
        create_app()


def test_rejected_uploads_count_but_validation_errors_do_not(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    get_settings.cache_clear()
    assert post_text(client, text="x" * 5001).status_code == 422  # rejected before the limiter
    assert post_text(client, text="x" * 5001).status_code == 422
    assert post_image(client, content_type="image/gif").status_code == 415  # counts
    assert post_image(client, content_type="image/gif").status_code == 415  # counts
    assert post_image(client, content_type="image/gif").status_code == 429


def test_chunked_upload_over_limit_is_json_413_without_content_length(client):
    def chunks():
        for _ in range(20):
            yield b"x" * (1024 * 1024)

    r = client.post("/image", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert_error(r, 413, "payload_too_large")


def test_huge_pixel_count_is_rejected(client):
    buf = io.BytesIO()
    Image.new("1", (7000, 7000)).save(buf, format="PNG")
    r = post_image(client, buf.getvalue())
    assert_error(r, 400, "bad_request")
    assert "too large (in pixels)" in r.json()["message"]


def test_other_groq_400_is_not_retried(client, fake_groq):
    response = httpx.Response(400, request=httpx.Request("POST", "https://x"))
    gone = BadRequestError("bad", response=response, body={"error": {"code": "model_decommissioned"}})
    fake = fake_groq([gone, GOOD_REPLY])
    assert_error(post_text(client), 502, "upstream_error")
    assert len(fake.calls) == 1


# ---------- client IP ----------

def fake_request(cf=None, xff=None, peer="9.9.9.9"):
    headers = {k: v for k, v in {"cf-connecting-ip": cf, "x-forwarded-for": xff}.items() if v}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))


def test_ip_ignores_cloudflare_header_when_not_behind_cloudflare():
    assert client_ip(fake_request(cf="1.2.3.4")) == "9.9.9.9"


def test_ip_uses_cloudflare_header_and_ignores_forwarded_for(monkeypatch):
    monkeypatch.setenv("BEHIND_CLOUDFLARE", "true")
    get_settings.cache_clear()
    # Render's real format: visitor, then the Cloudflare edge address.
    assert client_ip(fake_request(cf="99.61.165.29", xff="99.61.165.29, 104.22.17.40", peer="10.21.157.68")) == "99.61.165.29"
    assert client_ip(fake_request(xff="1.1.1.1", peer="10.21.157.68")) == "10.21.157.68"  # no header: peer


def test_ipv6_in_same_64_shares_a_key(monkeypatch):
    monkeypatch.setenv("BEHIND_CLOUDFLARE", "true")
    get_settings.cache_clear()
    a = client_ip(fake_request(cf="2001:db8::1"))
    assert a == client_ip(fake_request(cf="2001:db8::ffff:2")) == "2001:db8::/64"
    assert a != client_ip(fake_request(cf="2001:db8:0:1::1"))
    assert client_ip(fake_request(cf="::ffff:1.2.3.4")) == "1.2.3.4"


# ---------- review fixes ----------

def test_large_jpeg_over_16mp_is_accepted(client, fake_groq):
    fake_groq([GOOD_REPLY])
    assert post_image(client, make_image("JPEG", size=(6000, 4000)), "image/jpeg", "a.jpg").status_code == 200


def test_panorama_jpeg_over_16mp_is_accepted(client, fake_groq):
    fake_groq([GOOD_REPLY])
    assert post_image(client, make_image("JPEG", size=(11000, 2800)), "image/jpeg", "p.jpg").status_code == 200


def test_png_beyond_pillow_limit_says_pixels(client, monkeypatch):
    monkeypatch.setattr(image_utils.Image, "MAX_IMAGE_PIXELS", 100)
    r = post_image(client, make_image(size=(500, 500)))
    assert_error(r, 400, "bad_request")
    assert "too large (in pixels)" in r.json()["message"]


def test_text_over_64kb_content_length_is_json_413(client):
    r = client.post("/text", content=b"x", headers={"content-length": str(100 * 1024)})
    assert_error(r, 413, "payload_too_large")


@pytest.mark.parametrize("body", ["<html>bad gateway</html>", {"error": "oops"}])
def test_groq_400_with_odd_body_is_502(client, fake_groq, body):
    response = httpx.Response(400, request=httpx.Request("POST", "https://x"))
    fake_groq([BadRequestError("bad", response=response, body=body)])
    assert_error(post_text(client), 502, "upstream_error")
