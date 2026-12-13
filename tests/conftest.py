import os

import pytest
from fastapi.testclient import TestClient

from backend.config import get_settings
from backend.main import create_app

# The code default is 0 (fail-closed); tests exercise the proxy path like render.yaml (=1).
os.environ.setdefault("TRUSTED_PROXY_COUNT", "1")


@pytest.fixture(autouse=True)
def _clean_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The limiter is a module-level singleton; clear its counters around every test."""
    from backend.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


class FakeGroq:
    """Stand-in for AsyncGroq: returns queued replies (str content or Exception)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        from types import SimpleNamespace

        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        msg = SimpleNamespace(content=reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


@pytest.fixture
def fake_groq(monkeypatch):
    """Call fake_groq(replies) to install a mocked Groq client; returns it."""
    from backend import groq_service

    monkeypatch.setenv("GROQ_TEXT_MODEL", "test-text-model")
    monkeypatch.setenv("GROQ_VISION_MODEL", "test-vision-model")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_SECRET_TEST_KEY")

    def install(replies):
        get_settings.cache_clear()  # pick up env set above even if app was built earlier
        fake = FakeGroq(replies)
        monkeypatch.setattr(groq_service, "_get_client", lambda: fake)
        return fake

    return install


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """Run `async def` tests with asyncio.run (avoids a pytest-asyncio dependency)."""
    import asyncio
    import inspect

    if inspect.iscoroutinefunction(pyfuncitem.obj):
        args = {a: pyfuncitem.funcargs[a] for a in pyfuncitem._fixtureinfo.argnames}
        asyncio.run(pyfuncitem.obj(**args))
        return True
