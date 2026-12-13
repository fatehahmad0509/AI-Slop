import json

import pytest

OK = json.dumps({"real_percent": 40, "fake_percent": 60, "description": "Looks generic."})


def post(client, text):
    return client.post("/text", json={"text": text})


def test_valid_text(client, fake_groq):
    fake_groq([OK])
    r = post(client, "Some human text.")
    assert r.status_code == 200
    body = r.json()
    assert body == {"real_percent": 40, "fake_percent": 60, "description": "Looks generic."}


def test_normalized_to_100(client, fake_groq):
    fake_groq([json.dumps({"real_percent": 70, "fake_percent": 70, "description": "x"})])
    body = post(client, "hi").json()
    assert (body["real_percent"], body["fake_percent"]) == (70, 30)


def test_retry_then_success(client, fake_groq):
    fake = fake_groq(["garbage", OK])
    assert post(client, "hi").status_code == 200
    assert len(fake.calls) == 2


def test_two_invalid_is_502(client, fake_groq):
    fake_groq(["garbage", "{broken"])
    r = post(client, "hi")
    assert r.status_code == 502
    assert set(r.json()) == {"error", "message"}
    assert "Traceback" not in r.text


def test_groq_exception_is_502_without_leaks(client, fake_groq):
    fake_groq([RuntimeError("401 key gsk_SECRET_TEST_KEY")])
    r = post(client, "hi")
    assert r.status_code == 502
    assert "gsk_" not in r.text and "Traceback" not in r.text


@pytest.mark.parametrize("text", ["", "   \n\t ", "a" * 5001])
def test_invalid_text_422(client, fake_groq, text):
    fake = fake_groq([OK])
    r = post(client, text)
    assert r.status_code == 422
    assert r.json()["error"] == "validation_error"
    assert fake.calls == []


def test_max_length_accepted(client, fake_groq):
    fake_groq([OK])
    assert post(client, "a" * 5000).status_code == 200


def test_missing_field_422(client):
    assert client.post("/text", json={}).status_code == 422


def test_broken_json_400(client):
    r = client.post("/text", content="{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"


def test_not_configured_502(client, monkeypatch):
    monkeypatch.setenv("GROQ_TEXT_MODEL", "m")
    monkeypatch.setenv("GROQ_API_KEY", "")
    from backend import groq_service

    groq_service._get_client.cache_clear()
    r = post(client, "hi")
    assert r.status_code == 502
    assert "not configured" in r.json()["message"]
