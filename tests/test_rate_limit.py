import json

import pytest

from backend.config import get_settings

from tests.test_image import make_image

OK = json.dumps({"real_percent": 50, "fake_percent": 50, "description": "ok"})


def text(client, xff=None):
    headers = {"X-Forwarded-For": xff} if xff else {}
    return client.post("/text", json={"text": "hello"}, headers=headers)


def image(client, xff=None):
    headers = {"X-Forwarded-For": xff} if xff else {}
    return client.post("/image", files={"file": ("a.png", make_image(), "image/png")}, headers=headers)


def test_sixth_request_is_429(client, fake_groq):
    fake_groq([OK] * 6)
    codes = [text(client, xff="1.1.1.1").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]
    r = text(client, xff="1.1.1.1")
    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"
    assert set(r.json()) == {"error", "message"}
    assert "5 per minute" in r.json()["message"]
    assert int(r.headers["Retry-After"]) > 0


def test_text_and_image_share_budget(client, fake_groq):
    fake_groq([OK] * 6)
    for _ in range(3):
        assert text(client, xff="2.2.2.2").status_code == 200
    for _ in range(2):
        assert image(client, xff="2.2.2.2").status_code == 200
    assert image(client, xff="2.2.2.2").status_code == 429
    assert text(client, xff="2.2.2.2").status_code == 429


def test_different_ips_have_separate_limits(client, fake_groq):
    fake_groq([OK] * 20)
    for _ in range(5):
        assert text(client, xff="3.3.3.3").status_code == 200
    assert text(client, xff="3.3.3.3").status_code == 429
    assert text(client, xff="4.4.4.4").status_code == 200


def test_spoofed_leftmost_entry_does_not_bypass(client, fake_groq):
    fake_groq([OK] * 20)
    # Proxy appends the real client (9.9.9.9) on the right; the attacker rotates the left.
    for i in range(5):
        assert text(client, xff=f"10.0.0.{i}, 9.9.9.9").status_code == 200
    assert text(client, xff="10.0.0.99, 9.9.9.9").status_code == 429
    assert text(client, xff="9.9.9.9").status_code == 429


def test_no_header_uses_client_host(client, fake_groq):
    fake_groq([OK] * 10)
    for _ in range(5):
        assert text(client).status_code == 200
    assert text(client).status_code == 429
    # A header-bearing client is a different bucket.
    assert text(client, xff="5.5.5.5").status_code == 200


def test_rate_limit_env_is_respected(client, fake_groq, monkeypatch):
    fake_groq([OK] * 5)
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    from backend.config import get_settings

    get_settings.cache_clear()
    assert text(client, xff="6.6.6.6").status_code == 200
    assert text(client, xff="6.6.6.6").status_code == 200
    r = text(client, xff="6.6.6.6")
    assert r.status_code == 429
    assert "2 per minute" in r.json()["message"]


def test_walks_from_right_skipping_trusted_proxies(client, fake_groq, monkeypatch):
    fake_groq([OK] * 10)
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "8.8.8.0/24,7.7.7.0/24")
    get_settings.cache_clear()
    # Rightmost two entries are our proxies; the client is the first untrusted one from the right.
    for i in range(5):
        assert text(client, xff=f"1.2.3.{i}, 6.6.6.6, 7.7.7.7, 8.8.8.8").status_code == 200
    assert text(client, xff="1.2.3.99, 6.6.6.6, 7.7.7.7, 8.8.8.8").status_code == 429
    # Fewer hops (hop count changed) still resolves to the same client.
    assert text(client, xff="6.6.6.6, 8.8.8.8").status_code == 429
    assert text(client, xff="6.6.6.7, 7.7.7.7, 8.8.8.8").status_code == 200


def test_cloudflare_edge_is_skipped_by_default(client, fake_groq):
    fake_groq([OK] * 10)
    # Render appends the CF edge (104.16.0.1 is a Cloudflare range) after the real client.
    for _ in range(5):
        assert text(client, xff="203.0.113.5, 104.16.0.1").status_code == 200
    assert text(client, xff="203.0.113.5, 104.16.0.1").status_code == 429
    assert text(client, xff="203.0.113.6, 104.16.0.1").status_code == 200  # other user, same edge


def test_trusted_proxy_count_zero_ignores_header(client, fake_groq, monkeypatch):
    fake_groq([OK] * 10)
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "0")
    get_settings.cache_clear()
    for i in range(5):
        assert text(client, xff=f"9.9.9.{i}").status_code == 200
    assert text(client, xff="9.9.9.200").status_code == 429


def test_ipv6_keyed_by_slash_64(client, fake_groq):
    fake_groq([OK] * 10)
    for i in range(5):
        assert text(client, xff=f"2001:db8:1:2::{i + 1}").status_code == 200
    assert text(client, xff="2001:db8:1:2:aaaa:bbbb:cccc:dddd").status_code == 429
    assert text(client, xff="2001:db8:1:3::1").status_code == 200


def test_unparseable_xff_falls_back_to_peer():
    from backend.rate_limit import resolve_client_key

    assert resolve_client_key([], "10.1.1.1") == "10.1.1.1"  # no header at all -> socket peer
    assert resolve_client_key([], "unknown") == "unknown"
    assert resolve_client_key(["::ffff:1.2.3.4"], None) == "1.2.3.4"


@pytest.mark.parametrize("bad", ["5/min", "5 req/minute", "five/minute", "", "5"])
def test_invalid_rate_limit_fails_at_startup(monkeypatch, bad):
    from pydantic import ValidationError

    monkeypatch.setenv("RATE_LIMIT", bad)
    get_settings.cache_clear()
    with pytest.raises(ValidationError):
        get_settings()


def test_valid_rate_limit_forms_accepted(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT", "10/minute;100/hour")
    get_settings.cache_clear()
    assert get_settings().rate_limit == "10/minute;100/hour"


def test_exhausted_budget_rejected_before_body_is_read(client, fake_groq, monkeypatch):
    from starlette.requests import Request

    fake_groq([OK] * 10)
    for _ in range(5):
        assert image(client, xff="5.5.5.5").status_code == 200

    async def boom(self):
        raise AssertionError("body was parsed for a rate-limited client")

    monkeypatch.setattr(Request, "form", boom)
    monkeypatch.setattr(Request, "body", boom)
    r = image(client, xff="5.5.5.5")
    assert r.status_code == 429
    assert set(r.json()) == {"error", "message"}
    assert int(r.headers["Retry-After"]) > 0
    r = client.post("/image", content=b"x" * 1000, headers={"X-Forwarded-For": "5.5.5.5", "Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 429


def test_concurrent_decode_slots_are_capped(client, fake_groq, monkeypatch):
    fake_groq([OK] * 5)
    monkeypatch.setenv("MAX_CONCURRENT_UPLOADS", "1")
    get_settings.cache_clear()
    from backend.rate_limit import analysis_slots

    assert image(client, xff="11.1.1.1").status_code == 200
    analysis_slots.active = 1  # simulate one decode/Groq stage already running
    try:
        r = image(client, xff="11.1.1.2")
        assert r.status_code == 503 and r.json()["error"] == "busy"
        assert set(r.json()) == {"error", "message"} and r.headers["Retry-After"]
    finally:
        analysis_slots.active = 0
    assert image(client, xff="11.1.1.3").status_code == 200


def test_static_files_not_limited(client):
    for _ in range(10):
        assert client.get("/").status_code == 200


def test_invalid_requests_before_limit_do_not_consume_budget(client, fake_groq):
    fake_groq([OK] * 10)
    for _ in range(8):
        assert client.post("/text", json={"text": ""}, headers={"X-Forwarded-For": "8.1.1.1"}).status_code == 422
    assert text(client, xff="8.1.1.1").status_code == 200


def test_limiter_state_does_not_leak_between_tests(client, fake_groq):
    fake_groq([OK] * 5)
    for _ in range(5):
        assert text(client, xff="1.1.1.1").status_code == 200


def test_default_trusted_list_excludes_cloudflare_workers_range():
    from backend.rate_limit import resolve_client_key

    # A Worker sets its own XFF; its egress address must be the key, not the forged entry.
    assert resolve_client_key(["198.51.100.77, 2a06:98c0:3600::103, 172.70.1.1"], "10.0.0.1") == "2a06:98c0:3600::/64"
    assert resolve_client_key(["198.51.100.77, 172.70.1.1"], "10.0.0.1") == "198.51.100.77"  # normal CF edge still skipped


def _guard_scope(xff):
    return {"type": "http", "method": "POST", "path": "/image", "headers": [(b"x-forwarded-for", xff.encode())],
            "client": ("10.0.0.1", 1)}


async def test_one_inflight_image_upload_per_client_key():
    import asyncio

    from backend.rate_limit import UploadGuardMiddleware

    gate = asyncio.Event()

    async def app(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    guard = UploadGuardMiddleware(app, paths={"/image"})
    sent = []

    async def send(m):
        sent.append(m)

    async def recv():
        return {"type": "http.disconnect"}

    first = asyncio.create_task(guard(_guard_scope("9.9.9.9"), recv, send))
    await asyncio.sleep(0.05)
    second = []

    async def send2(m):
        second.append(m)

    await guard(_guard_scope("9.9.9.9"), recv, send2)  # same key -> rejected
    assert second[0]["status"] == 429
    other = []

    async def send3(m):
        other.append(m)

    third = asyncio.create_task(guard(_guard_scope("9.9.9.8"), recv, send3))  # different key -> admitted
    await asyncio.sleep(0.05)
    assert guard.inflight == 2 and other == []
    gate.set()
    await asyncio.gather(first, third)
    assert guard.inflight == 0 and guard.per_key == {}
    await guard(_guard_scope("9.9.9.9"), recv, send2)  # slot released
    assert second[-2]["status"] == 200


async def test_stalled_body_times_out_with_408_and_frees_slot(monkeypatch):
    import asyncio

    from backend.main import create_app

    monkeypatch.setenv("UPLOAD_READ_TIMEOUT_SECONDS", "0.3")
    get_settings.cache_clear()
    app = create_app()
    sent = []

    async def recv():
        await asyncio.sleep(3600)  # client sends headers, never the body

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": "/image", "headers": [
        (b"content-type", b"multipart/form-data; boundary=x"), (b"content-length", b"1000")],
        "client": ("1.2.3.4", 1), "query_string": b"", "scheme": "http", "http_version": "1.1", "server": ("t", 80),
        "root_path": "", "app": app}
    await asyncio.wait_for(app(scope, recv, send), timeout=5)
    assert sent[0]["status"] == 408
    body = json.loads(sent[1]["body"])
    assert set(body) == {"error", "message"} and body["error"] == "request_timeout"


def test_xff_entries_with_port_are_parsed():
    from backend.rate_limit import resolve_client_key

    assert resolve_client_key(["203.0.113.9:4444"], "10.0.0.1") == "203.0.113.9"
    assert resolve_client_key(["[2001:db8:1:2::5]:4444"], "10.0.0.1") == "2001:db8:1:2::/64"
    assert resolve_client_key(["[2001:db8:1:2::5]"], "10.0.0.1") == "2001:db8:1:2::/64"


def test_unparseable_xff_never_falls_back_to_attacker_controlled_peer():
    from backend.rate_limit import UNPARSEABLE_KEY, resolve_client_key

    # uvicorn --forwarded-allow-ips="*" makes the peer the (forgeable) leftmost entry.
    assert resolve_client_key(["198.51.100.1, unknown"], "198.51.100.1") == UNPARSEABLE_KEY
    assert resolve_client_key(["not-an-ip"], "10.1.1.1") == UNPARSEABLE_KEY


def test_rotating_left_entry_with_unparseable_right_entry_is_limited(client, fake_groq):
    fake_groq([OK] * 10)
    codes = [text(client, xff=f"198.51.100.{i}, unknown").status_code for i in range(7)]
    assert codes.count(429) == 2


def test_per_key_limit_does_not_spend_network_budget(client, fake_groq, monkeypatch):
    fake_groq([OK] * 10)
    monkeypatch.setenv("NETWORK_RATE_LIMIT_IPV4", "6/hour")
    get_settings.cache_clear()
    for _ in range(5):
        assert text(client, xff="21.0.0.1").status_code == 200
    for _ in range(3):
        assert text(client, xff="21.0.0.1").json()["error"] == "rate_limited"
    assert text(client, xff="21.0.0.2").status_code == 200  # 6th network unit still available (same /24)


def test_invalid_network_rate_limit_fails_at_startup(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("NETWORK_RATE_LIMIT", "lots")
    get_settings.cache_clear()
    with pytest.raises(ValidationError):
        get_settings()


async def test_text_allows_two_inflight_per_key_then_request_in_progress():
    import asyncio

    from backend.rate_limit import UploadGuardMiddleware

    gate = asyncio.Event()

    async def app(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    guard = UploadGuardMiddleware(app, paths={"/image", "/text"})

    async def recv():
        return {"type": "http.disconnect"}

    def scope(path):
        return {**_guard_scope("9.8.7.6"), "path": path}

    async def send(m):
        pass

    t1 = asyncio.create_task(guard(scope("/text"), recv, send))
    t2 = asyncio.create_task(guard(scope("/text"), recv, send))
    await asyncio.sleep(0.05)
    third = []

    async def send3(m):
        third.append(m)

    await guard(scope("/text"), recv, send3)
    assert third[0]["status"] == 429 and json.loads(third[1]["body"])["error"] == "request_in_progress"
    assert guard.inflight == 2  # the rejected third request never counted
    img = []

    async def send4(m):
        img.append(m)

    t3 = asyncio.create_task(guard(scope("/image"), recv, send))
    await asyncio.sleep(0.05)
    await guard(scope("/image"), recv, send4)
    assert img[0]["status"] == 429 and json.loads(img[1]["body"])["error"] == "upload_in_progress"
    gate.set()
    await asyncio.gather(t1, t2, t3)
    assert guard.per_key == {} and guard.inflight == 0


def _body_scope(app, path="/text", length=b"1000", xff=b"7.7.7.7"):
    return {"type": "http", "method": "POST", "path": path, "headers": [
        (b"content-type", b"application/json"), (b"content-length", length), (b"x-forwarded-for", xff)],
        "client": ("1.2.3.4", 1), "query_string": b"", "scheme": "http", "http_version": "1.1", "server": ("t", 80),
        "root_path": "", "app": app}


async def _drive(app, recv, scope):
    sent = []

    async def send(m):
        sent.append(m)

    await asyncio.wait_for(app(scope, recv, send), timeout=5)
    return sent


import asyncio  # noqa: E402


async def test_idle_body_gets_408_quickly_and_costs_budget(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "0.2")
    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    get_settings.cache_clear()
    app = create_app()

    async def stalled():
        await asyncio.sleep(3600)

    for _ in range(2):
        sent = await _drive(app, stalled, _body_scope(app))
        assert sent[0]["status"] == 408
    # Budget (2/minute) is spent by the two stalled bodies: next attempt is rejected up front.
    sent = await _drive(app, stalled, _body_scope(app))
    assert sent[0]["status"] == 429
    assert json.loads(sent[1]["body"])["error"] == "rate_limited"
    # A different client is unaffected by it.
    sent = await _drive(app, stalled, _body_scope(app, xff=b"7.7.7.8"))
    assert sent[0]["status"] == 408


async def test_dripping_body_below_min_rate_gets_408(monkeypatch):
    from backend import body_limit
    from backend.main import create_app

    monkeypatch.setattr(body_limit, "_RATE_GRACE_SECONDS", 0.0)
    monkeypatch.setenv("UPLOAD_MIN_BYTES_PER_SECOND", "100000")
    get_settings.cache_clear()
    app = create_app()

    async def drip():
        await asyncio.sleep(0.05)
        return {"type": "http.request", "body": b"x", "more_body": True}

    sent = await _drive(app, drip, _body_scope(app))
    assert sent[0]["status"] == 408


async def test_total_deadline_still_applies_to_steady_drip(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("UPLOAD_READ_TIMEOUT_SECONDS", "0.3")
    monkeypatch.setenv("UPLOAD_MIN_BYTES_PER_SECOND", "0")
    get_settings.cache_clear()
    app = create_app()

    async def drip():
        await asyncio.sleep(0.05)
        return {"type": "http.request", "body": b"x", "more_body": True}

    sent = await _drive(app, drip, _body_scope(app))
    assert sent[0]["status"] == 408


async def test_413_by_content_length_costs_budget(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    get_settings.cache_clear()
    app = create_app()

    async def recv():
        return {"type": "http.disconnect"}

    sent = await _drive(app, recv, _body_scope(app, length=b"999999999"))
    assert sent[0]["status"] == 413
    sent = await _drive(app, recv, _body_scope(app, length=b"999999999"))
    assert sent[0]["status"] == 429


async def test_slow_legitimate_upload_within_limits_is_accepted(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()
    app = create_app()
    chunks = [b'{"text":', b'"hi"}']

    async def recv():
        await asyncio.sleep(0.3)  # each chunk later than a "fast" client, but within idle timeout
        body = chunks.pop(0) if chunks else b""
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    sent = await _drive(app, recv, _body_scope(app, length=b"14"))
    assert sent[0]["status"] != 408


async def test_run_until_disconnect_cancels_upstream_call():
    from backend.cancel import ClientDisconnectedError, run_until_disconnect

    class Req:
        async def receive(self):
            await asyncio.sleep(0.1)
            return {"type": "http.disconnect"}

    cancelled = asyncio.Event()

    async def slow_groq():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(ClientDisconnectedError):
        await asyncio.wait_for(run_until_disconnect(Req(), slow_groq()), timeout=5)
    assert cancelled.is_set()


async def test_run_until_disconnect_returns_result_when_client_stays():
    from backend.cancel import run_until_disconnect

    class Req:
        async def receive(self):
            await asyncio.sleep(3600)

    async def quick():
        return 42

    assert await run_until_disconnect(Req(), quick()) == 42


# ---- security round 2 (SEC-201, BE-003, SEC-202) ----


async def test_disconnect_mid_body_is_charged_to_the_budget(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("RATE_LIMIT", "2/minute")
    get_settings.cache_clear()
    app = create_app()

    def make_recv():
        msgs = [{"type": "http.request", "body": b'{"text":', "more_body": True}, {"type": "http.disconnect"}]

        async def recv():
            return msgs.pop(0) if msgs else {"type": "http.disconnect"}

        return recv

    for _ in range(2):  # hang up before the body is complete: not free any more
        await _drive(app, make_recv(), _body_scope(app, length=b"20"))
    sent = await _drive(app, make_recv(), _body_scope(app, length=b"20"))
    assert sent[0]["status"] == 429 and json.loads(sent[1]["body"])["error"] == "rate_limited"


async def test_disconnect_after_complete_body_is_not_charged(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("RATE_LIMIT", "1/minute")
    get_settings.cache_clear()
    app = create_app()
    msgs = [{"type": "http.request", "body": b'{"text":"hi"}', "more_body": False}]

    async def recv():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    charged = []
    monkeypatch.setattr("backend.body_limit.charge_budget", lambda scope: charged.append(1))
    await _drive(app, recv, _body_scope(app, length=b"13"))
    assert charged == []


async def test_inflight_post_cap_gives_json_503_and_get_still_works(client, monkeypatch):
    from backend.rate_limit import UploadGuardMiddleware

    monkeypatch.setenv("MAX_INFLIGHT_POSTS", "2")
    monkeypatch.setenv("MAX_CONCURRENT_PER_KEY_TEXT", "5")
    get_settings.cache_clear()
    gate = asyncio.Event()

    async def app(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    guard = UploadGuardMiddleware(app, paths={"/image", "/text"})

    async def recv():
        return {"type": "http.disconnect"}

    async def send(m):
        pass

    def scope(i):
        return {**_guard_scope(f"60.0.{i}.1"), "path": "/text"}

    tasks = [asyncio.create_task(guard(scope(i), recv, send)) for i in range(2)]
    await asyncio.sleep(0.05)
    out = []

    async def send_out(m):
        out.append(m)

    await guard(scope(9), recv, send_out)
    assert out[0]["status"] == 503
    assert json.loads(out[1]["body"])["error"] == "busy" and (b"retry-after", b"5") in out[0]["headers"]
    # Non-POST traffic is not guarded: the page keeps working while POSTs are saturated.
    assert client.get("/").status_code == 200
    gate.set()
    await asyncio.gather(*tasks)
    assert guard.inflight == 0


async def test_image_body_bytes_are_bounded_and_released(monkeypatch):
    from fastapi import HTTPException

    from backend.rate_limit import UploadGuardMiddleware

    monkeypatch.setenv("MAX_INFLIGHT_BODY_BYTES", str(1024 * 1024))
    get_settings.cache_clear()
    seen = []

    async def app(scope, receive, send):
        try:
            while True:
                m = await receive()
                seen.append(guard.body_bytes)
                if not m.get("more_body"):
                    break
        except HTTPException as exc:
            seen.append(exc.status_code)

    guard = UploadGuardMiddleware(app, paths={"/image"})
    msgs = [{"type": "http.request", "body": b"x" * 700_000, "more_body": True}] * 2

    async def recv():
        return msgs.pop(0)

    async def send(m):
        pass

    await guard(_guard_scope("61.0.0.1"), recv, send)
    assert seen == [700_000, 503]
    assert guard.body_bytes == 0 and guard.inflight == 0  # released at the end of the request


async def test_stalled_image_body_does_not_hold_a_decode_slot(monkeypatch):
    from backend.main import create_app
    from backend.rate_limit import analysis_slots

    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "0.3")
    get_settings.cache_clear()
    app = create_app()

    async def stalled():
        await asyncio.sleep(3600)

    scope = _body_scope(app, path="/image", length=b"500000")
    scope["headers"] = [(b"content-type", b"multipart/form-data; boundary=x")] + [
        h for h in scope["headers"] if h[0] != b"content-type"]
    task = asyncio.create_task(_drive(app, stalled, scope))
    await asyncio.sleep(0.1)
    assert analysis_slots.active == 0  # the global 4 decode/Groq slots are only taken after the body
    sent = await task
    assert sent[0]["status"] == 408


def test_concurrency_key_is_slash_56_for_ipv6_and_budget_key_stays_slash_64():
    from backend.rate_limit import resolve_client_key, resolve_concurrency_key, resolve_network_key

    a, b = "2001:db8:1:1::5", "2001:db8:1:2::5"
    assert resolve_client_key([a], "10.0.0.1") != resolve_client_key([b], "10.0.0.1")
    assert resolve_concurrency_key([a], "10.0.0.1") == resolve_concurrency_key([b], "10.0.0.1") == "2001:db8:1::/56"
    assert resolve_concurrency_key([a], "10.0.0.1") != resolve_concurrency_key(["2001:db8:1:100::5"], "10.0.0.1")  # FR-002: next /56
    assert resolve_concurrency_key(["203.0.113.9"], "10.0.0.1") == "203.0.113.9"
    assert resolve_network_key(["203.0.113.9"], "10.0.0.1") == "203.0.113.0/24"
    assert resolve_network_key([a], "10.0.0.1") == "2001:db8:1::/56"
    assert resolve_network_key(["::ffff:203.0.113.9"], "10.0.0.1") == "203.0.113.0/24"


async def test_inflight_cap_uses_slash_56_across_slash_64s():
    from backend.rate_limit import UploadGuardMiddleware

    gate = asyncio.Event()

    async def app(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    guard = UploadGuardMiddleware(app, paths={"/image"})

    async def recv():
        return {"type": "http.disconnect"}

    async def send(m):
        pass

    first = asyncio.create_task(guard(_guard_scope("2001:db8:1:1::1"), recv, send))
    await asyncio.sleep(0.05)
    out = []

    async def send_out(m):
        out.append(m)

    await guard(_guard_scope("2001:db8:1:77::1"), recv, send_out)  # other /64, same /56
    assert out[0]["status"] == 429 and json.loads(out[1]["body"])["error"] == "upload_in_progress"
    other = asyncio.create_task(guard(_guard_scope("2001:db8:2:1::1"), recv, send))  # other /56: admitted
    await asyncio.sleep(0.05)
    assert guard.inflight == 2
    gate.set()
    await asyncio.gather(first, other)


def test_per_key_limit_runs_before_network_even_without_precheck(client, fake_groq, monkeypatch):
    from backend.rate_limit import UploadGuardMiddleware

    fake_groq([OK] * 20)
    monkeypatch.setattr(UploadGuardMiddleware, "_exhausted", staticmethod(lambda *a: None))  # decorator only
    monkeypatch.setenv("NETWORK_RATE_LIMIT_IPV4", "6/hour")
    get_settings.cache_clear()
    for _ in range(5):
        assert text(client, xff="22.0.0.1").status_code == 200
    for _ in range(4):
        assert text(client, xff="22.0.0.1").json()["error"] == "rate_limited"  # must not spend network units
    assert text(client, xff="22.0.0.2").status_code == 200  # 6th network unit still available (same /24)
    r = text(client, xff="22.0.0.3")
    assert r.status_code == 429 and "network" in r.json()["message"]


def test_network_budget_limits_a_single_network(client, fake_groq, monkeypatch):
    fake_groq([OK] * 20)
    monkeypatch.setenv("NETWORK_RATE_LIMIT", "3/hour")
    monkeypatch.setenv("NETWORK_RATE_LIMIT_IPV4", "3/hour")
    get_settings.cache_clear()
    for i in range(3):  # three different IPs of one /24 share the network budget
        assert text(client, xff=f"198.51.100.{i + 1}").status_code == 200
    r = text(client, xff="198.51.100.200")
    assert r.status_code == 429 and r.json()["error"] == "rate_limited" and "network" in r.json()["message"]
    assert text(client, xff="198.51.101.1").status_code == 200  # other /24 unaffected
    # IPv6: many /64 of one /56 share it as well
    for i in range(3):
        assert text(client, xff=f"2001:db8:5:{i}::1").status_code == 200
    r = text(client, xff="2001:db8:5:98::1")
    assert r.status_code == 429 and "network" in r.json()["message"]
    # FR-002: another /56 inside the same /48 is a different household and has its own budget
    assert text(client, xff="2001:db8:5:100::1").status_code == 200


async def test_text_body_has_a_short_total_deadline(monkeypatch):
    from backend.main import create_app

    monkeypatch.setenv("TEXT_READ_TIMEOUT_SECONDS", "0.3")
    monkeypatch.setenv("UPLOAD_MIN_BYTES_PER_SECOND", "0")
    get_settings.cache_clear()
    app = create_app()

    async def drip():
        await asyncio.sleep(0.05)
        return {"type": "http.request", "body": b"x", "more_body": True}

    sent = await _drive(app, drip, _body_scope(app))
    assert sent[0]["status"] == 408


def _remaining(value, key, scope):
    from limits import parse_many

    from backend.rate_limit import limiter

    return [limiter.limiter.get_window_stats(item, key, scope)[1] for item in parse_many(value)]


def test_rejected_requests_do_not_spend_network_budget(client, fake_groq):
    # SEC-302: 415 / 400 / 422 are cheap rejections; only the per-client unit is spent.
    from backend.rate_limit import NETWORK_SCOPE

    fake_groq([OK] * 5)
    s = get_settings()
    xff = {"X-Forwarded-For": "30.1.2.3"}
    r = client.post("/image", files={"file": ("a.txt", b"hello", "text/plain")}, headers=xff)
    assert r.status_code == 415
    r = client.post("/image", files={"file": ("a.png", b"not an image", "image/png")}, headers=xff)
    assert r.status_code in (400, 415)
    r = client.post("/text", json={"text": ""}, headers=xff)
    assert r.status_code == 422
    assert _remaining(s.network_rate_limit_ipv4, "30.1.2.0/24", NETWORK_SCOPE) == [200]
    assert _remaining(s.rate_limit, "30.1.2.3", "analyze") == [3]  # per-client: only the 2 requests that reached the route


def test_successful_analysis_spends_exactly_one_unit_of_each_budget(client, fake_groq):
    from backend.rate_limit import NETWORK_SCOPE

    fake_groq([OK] * 5)
    s = get_settings()
    assert image(client, xff="31.1.2.3").status_code == 200
    assert _remaining(s.network_rate_limit_ipv4, "31.1.2.0/24", NETWORK_SCOPE) == [199]
    assert _remaining(s.rate_limit, "31.1.2.3", "analyze") == [4]
    assert text(client, xff="31.1.2.3").status_code == 200
    assert _remaining(s.network_rate_limit_ipv4, "31.1.2.0/24", NETWORK_SCOPE) == [198]
    assert _remaining(s.rate_limit, "31.1.2.3", "analyze") == [3]


def test_network_budget_exhausted_mid_flight_gives_429_and_spends_nothing_more(client, fake_groq, monkeypatch):
    # Pre-check passes (budget left), then the budget is taken by someone else before the Groq call.
    from backend import rate_limit

    fake = fake_groq([OK] * 5)
    monkeypatch.setenv("NETWORK_RATE_LIMIT_IPV4", "1/hour")
    get_settings.cache_clear()
    monkeypatch.setattr(rate_limit.UploadGuardMiddleware, "_exhausted", staticmethod(lambda scope, key: None))
    assert text(client, xff="32.0.0.1").status_code == 200
    r = text(client, xff="32.0.0.2")  # same /24, different client key
    assert r.status_code == 429 and r.json()["error"] == "rate_limited" and "network" in r.json()["message"]
    assert int(r.headers["Retry-After"]) > 0
    assert len(fake.calls) == 1


def test_ipv4_network_budget_is_separate_and_higher_than_ipv6(monkeypatch):
    assert get_settings().network_rate_limit == "60/hour"
    assert get_settings().network_rate_limit_ipv4 == "200/hour"


async def test_burst_then_drip_is_cut_off_by_sliding_rate_window(monkeypatch):
    # SEC-301: a fast burst must not buy a slow drip (the old lifetime average allowed it).
    from backend import body_limit
    from backend.main import create_app

    monkeypatch.setattr(body_limit, "_RATE_GRACE_SECONDS", 0.3)
    monkeypatch.setenv("UPLOAD_MIN_BYTES_PER_SECOND", "100000")
    monkeypatch.setenv("UPLOAD_READ_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "5")
    get_settings.cache_clear()
    app = create_app()
    n = 0
    CRLF = bytes([13, 10])

    async def recv():
        nonlocal n
        n += 1
        if n == 1:
            head = (b'--x' + CRLF + b'Content-Disposition: form-data; name="file"; filename="a.png"' + CRLF
                    + b'Content-Type: image/png' + CRLF + CRLF)
            return {"type": "http.request", "body": head + b"x" * 5_000_000, "more_body": True}  # burst
        await asyncio.sleep(0.2)
        return {"type": "http.request", "body": b"x", "more_body": True}  # drip

    scope = _body_scope(app, path="/image", length=b"9000000")
    scope["headers"] = [
        (k, b"multipart/form-data; boundary=x" if k == b"content-type" else v) for k, v in scope["headers"]
    ]
    sent = await _drive(app, recv, scope)
    assert sent[0]["status"] == 408
    assert n < 10


async def test_408_and_413_and_disconnect_charge_the_network_budget(monkeypatch):
    from backend.main import create_app
    from backend.rate_limit import NETWORK_SCOPE

    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "0.1")
    get_settings.cache_clear()
    app = create_app()
    s = get_settings()

    async def stalled():
        await asyncio.sleep(3600)

    async def gone():
        return {"type": "http.disconnect"}

    assert (await _drive(app, stalled, _body_scope(app, xff=b"33.0.0.1")))[0]["status"] == 408
    assert _remaining(s.network_rate_limit_ipv4, "33.0.0.0/24", NETWORK_SCOPE) == [199]
    assert (await _drive(app, gone, _body_scope(app, xff=b"33.0.0.2", length=b"999999999")))[0]["status"] == 413
    assert _remaining(s.network_rate_limit_ipv4, "33.0.0.0/24", NETWORK_SCOPE) == [198]
    msgs = [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}]

    async def partial():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    await _drive(app, partial, _body_scope(app, xff=b"33.0.0.3", length=b"20"))
    assert _remaining(s.network_rate_limit_ipv4, "33.0.0.0/24", NETWORK_SCOPE) == [197]


async def test_disconnect_after_complete_body_charges_exactly_one_unit_through_the_decorator(monkeypatch):
    # The body-limit layer charges nothing; the decorator takes exactly one per-client unit.
    from backend.main import create_app

    monkeypatch.setenv("RATE_LIMIT", "3/minute")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_x")
    monkeypatch.setenv("GROQ_TEXT_MODEL", "m")
    get_settings.cache_clear()
    from backend import groq_service

    async def fake_analyze_text(text):
        return {"real_percent": 50, "fake_percent": 50, "description": "ok"}

    monkeypatch.setattr(groq_service, "analyze_text", fake_analyze_text)
    app = create_app()
    msgs = [{"type": "http.request", "body": b'{"text":"hi"}', "more_body": False}]

    async def recv():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    await _drive(app, recv, _body_scope(app, length=b"13", xff=b"34.0.0.1"))
    assert _remaining("3/minute", "34.0.0.1", "analyze") == [2]


async def test_guard_counters_return_to_zero_after_408_413_and_disconnect(monkeypatch):
    from backend.rate_limit import UploadGuardMiddleware
    from backend.main import create_app

    monkeypatch.setenv("UPLOAD_IDLE_TIMEOUT_SECONDS", "0.1")
    get_settings.cache_clear()
    app = create_app()
    node = app
    guard = None
    while node is not None:  # find the guard in the middleware stack
        if isinstance(node, UploadGuardMiddleware):
            guard = node
            break
        node = getattr(node, "app", None)
    if guard is None:
        mw = app.middleware_stack or app.build_middleware_stack()
        node = mw
        while node is not None and not isinstance(node, UploadGuardMiddleware):
            node = getattr(node, "app", None)
        guard = node
    assert guard is not None

    async def stalled():
        await asyncio.sleep(3600)

    async def partial_then_gone():
        return {"type": "http.disconnect"}

    big = [{"type": "http.request", "body": b"x" * 1000, "more_body": True}] * 3

    async def too_big():
        return big.pop(0) if big else {"type": "http.disconnect"}

    await _drive(app, stalled, _body_scope(app, path="/image", length=b"500000"))
    await _drive(app, partial_then_gone, _body_scope(app, path="/image", length=b"500000"))
    await _drive(app, too_big, _body_scope(app, path="/image", length=b"500000"))
    assert guard.inflight == 0 and guard.body_bytes == 0 and guard.per_key == {}


def test_image_body_bytes_budget_gives_json_busy_end_to_end(client, monkeypatch):
    monkeypatch.setenv("MAX_INFLIGHT_BODY_BYTES", str(1024 * 1024))
    get_settings.cache_clear()
    r = client.post("/image", files={"file": ("a.png", b"x" * 1_500_000, "image/png")},
                    headers={"X-Forwarded-For": "35.0.0.1"})
    assert r.status_code == 503
    assert r.json()["error"] == "busy"
    assert r.headers["Retry-After"] == "5"


def test_inflight_body_cap_below_largest_body_is_rejected_at_startup(monkeypatch):
    # FR-004: a cap smaller than the largest accepted /image body would 503 every big valid upload forever.
    from backend.main import MAX_IMAGE_BODY, create_app

    monkeypatch.setenv("MAX_INFLIGHT_BODY_BYTES", str(8 * 1024 * 1024))
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="MAX_INFLIGHT_BODY_BYTES"):
        create_app()
    monkeypatch.setenv("MAX_INFLIGHT_BODY_BYTES", str(MAX_IMAGE_BODY))
    get_settings.cache_clear()
    create_app()
    get_settings.cache_clear()


def test_default_upload_timeout_is_120_seconds():
    get_settings.cache_clear()
    assert get_settings().upload_read_timeout_seconds == 120
