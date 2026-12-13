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


FRONT = "https://front.example"
OK_REPLY = '{"real_percent": 50, "fake_percent": 50, "description": "ok"}'
XFF = {"X-Forwarded-For": "8.3.3.3"}


@pytest.fixture
def cors_app(monkeypatch):
    """Build the real app with CORS_ORIGINS=FRONT; call it after setting any other env."""
    from backend.main import create_app

    monkeypatch.setenv("CORS_ORIGINS", FRONT)

    def build():
        get_settings.cache_clear()
        return TestClient(create_app(), raise_server_exceptions=False)

    return build


def _assert_cors(r, origin=FRONT):
    assert r.headers.get("access-control-allow-origin") == origin
    assert "retry-after" in r.headers.get("access-control-expose-headers", "").lower()
    assert "content-security-policy" in r.headers  # security headers still outermost


def test_cors_preflight_allowed_and_disallowed(cors_app):
    c = cors_app()
    r = c.options("/text", headers={
        "Origin": FRONT, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == FRONT
    assert r.headers["access-control-max-age"] == "600"
    assert "access-control-allow-credentials" not in r.headers
    r = c.options("/text", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in r.headers


def test_cors_headers_on_200_and_429_and_422(cors_app, fake_groq, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    fake_groq([OK_REPLY, OK_REPLY])
    c = cors_app()
    h = {"Origin": FRONT, **XFF}
    r = c.post("/text", json={"text": "hello"}, headers=h)
    assert r.status_code == 200
    _assert_cors(r)
    r = c.post("/text", json={"text": "hello"}, headers=h)
    assert r.status_code == 200
    r = c.post("/text", json={"text": "hello"}, headers=h)  # budget spent: guard's early 429
    assert r.status_code == 429 and r.headers["retry-after"]
    _assert_cors(r)
    r = c.post("/text", json={"text": " "}, headers={"Origin": FRONT, "X-Forwarded-For": "8.3.3.4"})
    assert r.status_code == 422
    _assert_cors(r)


def test_cors_headers_on_slowapi_429(cors_app, fake_groq, monkeypatch):
    # Guard's pre-check passes (budget not yet spent), the route decorator then raises RateLimitExceeded.
    from backend.rate_limit import limiter

    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    fake_groq([OK_REPLY])
    c = cors_app()
    from backend import rate_limit

    monkeypatch.setattr(rate_limit.UploadGuardMiddleware, "_exhausted", staticmethod(lambda scope, key: None))
    h = {"Origin": FRONT, **XFF}
    assert c.post("/text", json={"text": "hello"}, headers=h).status_code == 200
    r = c.post("/text", json={"text": "hello"}, headers=h)
    assert r.status_code == 429 and r.json()["error"] == "rate_limited" and r.headers["retry-after"]
    _assert_cors(r)
    limiter.reset()


def test_cors_headers_on_network_budget_429(cors_app, fake_groq, monkeypatch):
    monkeypatch.setenv("NETWORK_RATE_LIMIT_IPV4", "1/hour")
    monkeypatch.setenv("RATE_LIMIT", "50/minute")
    fake_groq([OK_REPLY])
    c = cors_app()
    h = {"Origin": FRONT, **XFF}
    assert c.post("/text", json={"text": "hello"}, headers=h).status_code == 200
    r = c.post("/text", json={"text": "hello"}, headers=h)
    assert r.status_code == 429 and "network" in r.json()["message"]
    _assert_cors(r)


def test_cors_headers_on_guard_503_busy_and_413_and_502(cors_app, fake_groq, monkeypatch):
    fake_groq([OK_REPLY])
    c = cors_app()
    monkeypatch.setenv("MAX_INFLIGHT_BODY_BYTES", str(1024 * 1024))  # after startup validation, like the existing test
    get_settings.cache_clear()
    h = {"Origin": FRONT, **XFF}
    r = c.post("/image", files={"file": ("a.png", b"x" * 1_500_000, "image/png")}, headers=h)
    assert r.status_code == 503 and r.headers["retry-after"] == "5"
    _assert_cors(r)
    monkeypatch.delenv("MAX_INFLIGHT_BODY_BYTES")
    get_settings.cache_clear()
    r = c.post("/text", content=b"x" * (101 * 1024), headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 413
    _assert_cors(r)
    r = c.post("/image", files={"file": ("a.txt", b"hi", "text/plain")}, headers=h)
    assert r.status_code == 415
    _assert_cors(r)


def test_cors_headers_on_502(cors_app, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "")
    c = cors_app()
    r = c.post("/text", json={"text": "hello"}, headers={"Origin": FRONT, **XFF})
    assert r.status_code == 502
    _assert_cors(r)


def test_cors_headers_on_catch_all_500(cors_app):
    from starlette.routing import Route

    async def boom(request):
        raise RuntimeError("secret-internal-detail")

    c = cors_app()
    c.app.router.routes.insert(0, Route("/boom", boom, methods=["POST", "GET"]))
    for method in (c.get, c.post):
        r = method("/boom", headers={"Origin": FRONT})
        assert r.status_code == 500 and r.json()["error"] == "internal_error"
        _assert_cors(r)


def test_cors_preflights_do_not_spend_budget(cors_app, fake_groq):
    fake_groq([OK_REPLY] * 5)
    c = cors_app()
    pre = {"Origin": FRONT, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    for _ in range(20):
        assert c.options("/text", headers=pre).status_code == 200
    for _ in range(5):
        assert c.post("/text", json={"text": "hello"}, headers={"Origin": FRONT, **XFF}).status_code == 200


def test_cors_origin_normalised_and_bad_values_rejected(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", " https://A.example/ , http://b.example:8080/ ,")
    assert Settings(_env_file=None).cors_origin_list == ["https://a.example", "http://b.example:8080"]
    for bad in ("*", "https://a.example/path", "a.example", "https://a.example,*"):
        monkeypatch.setenv("CORS_ORIGINS", bad)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


def test_cors_trailing_slash_origin_still_matches(cors_app, monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", FRONT + "/")
    r = cors_app().get("/health", headers={"Origin": FRONT})
    assert r.headers["access-control-allow-origin"] == FRONT


def test_no_cors_headers_at_all_when_unconfigured(client, fake_groq):
    fake_groq([OK_REPLY])
    r = client.post("/text", json={"text": "hello"}, headers={"Origin": FRONT, **XFF})
    assert r.status_code == 200
    assert not [k for k in r.headers if k.startswith("access-control-")]
    r = client.options("/text", headers={"Origin": FRONT, "Access-Control-Request-Method": "POST"})
    assert not [k for k in r.headers if k.startswith("access-control-")]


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
