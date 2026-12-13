import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import groq_service
from backend.config import get_settings
from backend.main import create_app
from backend.rate_limit import limiter


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """Fresh settings and rate-limit counters for every test."""
    monkeypatch.setenv("BEHIND_CLOUDFLARE", "false")
    monkeypatch.setenv("RATE_LIMIT", "1000/minute")
    monkeypatch.setenv("GROQ_TEXT_MODEL", "test-text-model")
    monkeypatch.setenv("GROQ_VISION_MODEL", "test-vision-model")
    get_settings.cache_clear()
    limiter.reset()
    yield
    get_settings.cache_clear()
    limiter.reset()


@pytest.fixture
def client():
    # raise_server_exceptions=False: we want to see the 500 response, not a Python exception
    return TestClient(create_app(), raise_server_exceptions=False)


class FakeGroq:
    """Replaces the Groq client. Each call returns the next reply (a string, or an Exception to raise)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])


@pytest.fixture
def fake_groq(monkeypatch):
    """fake_groq(["reply1", ...]) installs a fake Groq client and returns it."""

    def install(replies):
        fake = FakeGroq(replies)
        monkeypatch.setattr(groq_service, "get_client", lambda: fake)
        return fake

    return install


def make_image(fmt="PNG", size=(40, 30), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, "red").save(buf, format=fmt)
    return buf.getvalue()


GOOD_REPLY = '{"real_percent": 30, "fake_percent": 70, "description": "Looks generated."}'
