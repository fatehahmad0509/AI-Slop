import pytest

from backend.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import Settings
from backend.errors import BadRequestError, register_error_handlers
from backend.schemas import AnalysisResult, TextRequest


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_unknown_path_json_404(client):
    r = client.get("/nope")
    assert r.status_code == 404
    body = r.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == "not_found"


@pytest.mark.parametrize("text", ["", "   \n\t ", "a" * 5001])
def test_text_request_rejects(text):
    with pytest.raises(ValidationError):
        TextRequest(text=text)


def test_text_request_accepts_limit():
    assert TextRequest(text="a" * 5000).text == "a" * 5000


def test_analysis_result_requires_sum_100():
    assert AnalysisResult(real_percent=40, fake_percent=60, description="x")
    with pytest.raises(ValidationError):
        AnalysisResult(real_percent=40, fake_percent=50, description="x")
    with pytest.raises(ValidationError):
        AnalysisResult(real_percent=101, fake_percent=-1, description="x")


def test_settings_defaults(monkeypatch):
    for k in ("RATE_LIMIT", "GROQ_API_KEY", "CORS_ORIGINS", "TRUSTED_PROXY_COUNT"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert s.rate_limit == "5/minute"
    assert s.groq_api_key is None
    assert s.cors_origin_list == []
    assert s.trusted_proxy_count == 0


def test_settings_reads_env(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    assert Settings(_env_file=None).rate_limit == "2/minute"


def _error_app() -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret-internal-detail")

    @app.get("/bad")
    def bad():
        raise BadRequestError("nope")

    @app.post("/echo")
    def echo(req: TextRequest):
        return {"ok": True}

    return app


def test_error_handlers():
    c = TestClient(_error_app(), raise_server_exceptions=False)

    r = c.get("/boom")
    assert r.status_code == 500
    assert r.json() == {"error": "internal_error", "message": "Internal server error."}
    assert "secret-internal-detail" not in r.text

    r = c.get("/bad")
    assert r.status_code == 400 and r.json() == {"error": "bad_request", "message": "nope"}

    r = c.post("/echo", json={"text": "  "})
    assert r.status_code == 422 and r.json()["error"] == "validation_error"

    r = c.post("/echo", json={})
    assert r.status_code == 422

    r = c.post("/echo", content="{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_unexpected_error_is_not_reraised_and_logs_type_only(caplog):
    """BE-006: ServerErrorMiddleware re-raises after the 500 (uvicorn then logs a full traceback)."""
    from starlette.routing import Route

    from backend.main import create_app

    async def boom(request):
        raise RuntimeError("secret-internal-detail")

    app = create_app()
    app.router.routes.insert(0, Route("/boom", boom))
    c = TestClient(app)  # raise_server_exceptions=True: would raise if the error escaped
    with caplog.at_level("ERROR", logger="aislop"):
        r = c.get("/boom")
    assert r.status_code == 500
    assert r.json() == {"error": "internal_error", "message": "Internal server error."}
    assert "secret-internal-detail" not in r.text
    recs = [x for x in caplog.records if "RuntimeError" in x.getMessage()]
    assert recs and all(x.exc_info is None for x in recs)
    assert "secret-internal-detail" not in caplog.text and "Traceback" not in caplog.text


async def test_catch_all_after_response_started_only_logs(caplog):
    from backend.errors import CatchAllMiddleware

    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("late")

    async def send(m):
        sent.append(m)

    with caplog.at_level("ERROR", logger="aislop"):
        await CatchAllMiddleware(app)({"type": "http", "path": "/x"}, None, send)
    assert [m["type"] for m in sent] == ["http.response.start"]
    assert "RuntimeError" in caplog.text


def test_no_cors_middleware_by_default(client):
    r = client.get("/", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_cors_enabled_only_when_configured(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.main import create_app

    monkeypatch.setenv("CORS_ORIGINS", "https://a.example")
    get_settings.cache_clear()
    with TestClient(create_app()) as c:
        r = c.get("/", headers={"Origin": "https://a.example"})
    assert r.headers["access-control-allow-origin"] == "https://a.example"


def test_security_headers_on_every_response(client):
    for r in (client.get("/"), client.get("/missing"), client.post("/text", json={"text": ""})):
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"


def test_health_head_200_empty_body(client):
    r = client.head("/health")
    assert r.status_code == 200
    assert r.content == b""
    assert r.headers["cache-control"] == "no-store"


def test_health_get_200_tiny_body(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.text == "OK"
    assert r.headers["cache-control"] == "no-store"


def test_health_post_is_405_json(client):
    r = client.post("/health")
    assert r.status_code == 405
    assert r.json()["error"] == "method_not_allowed"


def test_health_not_rate_limited_and_spends_no_budget(client, fake_groq):
    fake_groq(['{"real_percent": 50, "fake_percent": 50, "description": "ok"}'] * 5)
    xff = {"X-Forwarded-For": "8.2.2.2"}
    for i in range(20):
        r = client.head("/health", headers=xff) if i % 2 else client.get("/health", headers=xff)
        assert r.status_code == 200
    # The per-key allowance is untouched: all of it is still available for /text.
    allowance = int(get_settings().rate_limit.split("/")[0])
    for _ in range(allowance):
        assert client.post("/text", json={"text": "hello"}, headers=xff).status_code == 200
    assert client.post("/text", json={"text": "hello"}, headers=xff).status_code == 429
    assert client.get("/health", headers=xff).status_code == 200  # still fine while the key is limited
