import ipaddress
import logging
import math
import time

from fastapi import FastAPI, HTTPException, Request
from limits import parse_many
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from starlette.types import ASGIApp, Receive, Scope, Send

from .config import get_settings
from .errors import BusyError, error_response

logger = logging.getLogger("aislop")


def _key_for(ip, v6_prefix: int = 64, v4_prefix: int = 32) -> str:
    """Canonical bucket key: IPv4-mapped IPv6 -> IPv4; IPv6 -> its /v6_prefix network (a client owns
    a whole /64, often much more); IPv4 -> its /v4_prefix network. Non-IP strings pass through."""
    if isinstance(ip, str):
        return ip
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        else:
            return str(ipaddress.ip_network(f"{ip}/{v6_prefix}", strict=False))
    if v4_prefix >= 32:
        return str(ip)
    return str(ipaddress.ip_network(f"{ip}/{v4_prefix}", strict=False))


def _forwarded_for(headers) -> list[str]:
    raw = ",".join(headers)
    return [p.strip() for p in raw.split(",") if p.strip()]


UNPARSEABLE_KEY = "xff-unparseable"


def _parse_xff_entry(part: str):
    """Parse one X-Forwarded-For entry: plain IP, `ip:port`, `[v6]` or `[v6]:port`. None if unparseable."""
    candidates = [part]
    if part.startswith("[") and "]" in part:
        candidates.append(part[1 : part.index("]")])
    elif part.count(":") == 1:
        candidates.append(part.split(":", 1)[0])
    for cand in candidates:
        try:
            return ipaddress.ip_address(cand)
        except ValueError:
            continue
    return None


def _resolve_ip(xff_values, peer: str | None):
    """Pick the client from X-Forwarded-For by walking from the RIGHT and skipping trusted proxies.

    Returns an ip_address object, or a plain string for UNPARSEABLE_KEY / a non-IP peer.

    Each proxy appends the address it saw, so entries on the right were written by our own
    infrastructure and entries on the left may be forged. The first entry from the right that is
    not a trusted proxy (private ranges / Cloudflare by default) is the client; this does not
    depend on how many hops sit in front. A missing header or TRUSTED_PROXY_COUNT=0 fall back to
    the socket peer. An entry that cannot be parsed maps to ONE shared key (never to the peer:
    behind `--forwarded-allow-ips` the peer is the attacker-controlled leftmost entry).
    """
    settings = get_settings()
    fallback = peer or "unknown"
    try:
        fallback = ipaddress.ip_address(fallback)
    except ValueError:
        pass
    if settings.trusted_proxy_count > 0:
        parts = _forwarded_for(xff_values)
        networks = settings.trusted_networks
        for i, part in enumerate(reversed(parts)):
            ip = _parse_xff_entry(part)
            if ip is None:
                return UNPARSEABLE_KEY
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if any(ip in net for net in networks) and i < len(parts) - 1:
                continue
            return ip
    return fallback


# IPv6 prefix for the in-flight cap and the per-network budget. /56 is a typical single-customer
# allocation; /48 would merge hundreds of unrelated households into one key (FR-002).
IPV6_NETWORK_PREFIX = 56


def resolve_client_key(xff_values, peer: str | None) -> str:
    """Rate-limit budget key: the client's IPv4 address or IPv6 /64."""
    return _key_for(_resolve_ip(xff_values, peer))


def resolve_concurrency_key(xff_values, peer: str | None) -> str:
    """In-flight cap key: IPv6 /56 (a typical customer prefix; 256 /64s must not multiply the cap, while a whole /48 of unrelated households must not share one slot), IPv4 address."""
    return _key_for(_resolve_ip(xff_values, peer), v6_prefix=IPV6_NETWORK_PREFIX)


def resolve_network_key(xff_values, peer: str | None) -> str:
    """Per-network budget key: IPv6 /56, IPv4 /24."""
    return _key_for(_resolve_ip(xff_values, peer), v6_prefix=IPV6_NETWORK_PREFIX, v4_prefix=24)


def _xff_and_peer(request: Request):
    return request.headers.getlist("x-forwarded-for"), request.client.host if request.client else None


def client_ip_key(request: Request) -> str:
    return resolve_client_key(*_xff_and_peer(request))


def network_key_func(request: Request) -> str:
    return resolve_network_key(*_xff_and_peer(request))


def _limit_value(*_args) -> str:
    # Read lazily so RATE_LIMIT changes (and test overrides) take effect.
    return get_settings().rate_limit


def _network_limit_value(key: str | None = None) -> str:
    """Per-network limit: IPv6 /56 keys (contain ':') use NETWORK_RATE_LIMIT, IPv4 /24 keys the higher
    NETWORK_RATE_LIMIT_IPV4 (a /24 is a small, often shared allocation: one client must not lock 253 neighbours)."""
    settings = get_settings()
    if key is not None and ":" not in key:
        return settings.network_rate_limit_ipv4
    return settings.network_rate_limit


NETWORK_SCOPE = "analyze_network"

limiter = Limiter(key_func=client_ip_key, storage_uri="memory://")

# Analysis endpoints draw from one per-client budget (spent by the route decorator, i.e. also by requests
# that later fail validation), plus one per-network budget (IPv6 /56, IPv4 /24). The network budget is
# spent by spend_shared_budgets() only right before the Groq call, so requests that are rejected by cheap
# validation (415, 400, 413, 422) can never drain it.
_per_key_limit = limiter.shared_limit(_limit_value, scope="analyze")


def analysis_limit(func):
    return _per_key_limit(func)


class BudgetExceeded(Exception):
    def __init__(self, retry_after: int | None, scope: str):
        super().__init__(scope)
        self.retry_after = retry_after
        self.scope = scope


def _shared_budgets(network_key: str):
    return (
        (_network_limit_value(network_key), network_key, NETWORK_SCOPE),
    )


def spend_shared_budgets(request: Request) -> None:
    """Spend exactly one unit of the network budget; call right before the Groq call
    (after all cheap validation). Nothing is spent if the budget is exhausted (BudgetExceeded -> 429)."""
    network_key = network_key_func(request)
    items = [(item, k, sc) for value, k, sc in _shared_budgets(network_key) for item in parse_many(value)]
    for item, k, sc in items:
        if not limiter.limiter.test(item, k, sc):
            reset, _ = limiter.limiter.get_window_stats(item, k, sc)
            raise BudgetExceeded(max(1, math.ceil(reset - time.time())), sc)
    for item, k, sc in items:  # no await between test and hit: atomic on the event loop
        limiter.limiter.hit(item, k, sc)


def _rate_limited_response(retry_after: int | None, scope: str = "analyze", network_key: str | None = None):
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    if scope == NETWORK_SCOPE:
        limit = _network_limit_value(network_key)
        return error_response(
            429,
            "rate_limited",
            f"Too many requests from your network. Limit is {limit.replace('/', ' per ')}, please try again later.",
            headers,
        )
    limit = _limit_value()
    return error_response(
        429,
        "rate_limited",
        f"Too many requests. Limit is {limit.replace('/', ' per ')}, please try again later.",
        headers,
    )


async def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    retry_after = None
    try:
        retry_after = int(exc.limit.limit.get_expiry())
    except Exception:  # noqa: BLE001 - header is best effort
        pass
    return _rate_limited_response(retry_after, getattr(exc.limit, "scope", None) or "analyze", network_key_func(request))


async def _budget_exceeded_handler(request: Request, exc: BudgetExceeded):
    return _rate_limited_response(exc.retry_after, exc.scope, network_key_func(request))


def _scope_header_values(scope: Scope):
    xff = [v.decode("latin-1") for k, v in scope["headers"] if k == b"x-forwarded-for"]
    client = scope.get("client")
    return xff, client[0] if client else None


def key_from_scope(scope: Scope) -> str:
    return resolve_client_key(*_scope_header_values(scope))


def charge_budget(scope: Scope) -> None:
    """Spend one unit of the client's budget AND its network's budget for a request that failed while
    its body was read (408/413, or the client hung up before the body was complete): such requests
    never reach the route, so without this a client could repeat them for free (and rotating
    addresses inside one network would not be noticed)."""
    try:
        key = key_from_scope(scope)
        for item in parse_many(_limit_value()):
            limiter.limiter.hit(item, key, "analyze")
        network_key = resolve_network_key(*_scope_header_values(scope))
        for item in parse_many(_network_limit_value(network_key)):
            limiter.limiter.hit(item, network_key, NETWORK_SCOPE)
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("could not charge rate-limit budget")


class AnalysisSlots:
    """Global cap on requests in the CPU/RAM heavy stage (image decode + Groq call). Held only after
    the body has been fully received, so slow body uploads cannot occupy it."""

    def __init__(self):
        self.active = 0

    def __enter__(self):
        if self.active >= get_settings().max_concurrent_uploads:
            raise BusyError("The server is busy processing other uploads, please retry shortly.")
        self.active += 1
        return self

    def __exit__(self, *exc):
        self.active -= 1


analysis_slots = AnalysisSlots()


class UploadGuardMiddleware:
    """Cheap checks that run BEFORE the request body is read (pure ASGI).

    1. If the client's or the network's budget is already exhausted, answer 429 without
       parsing the body (only a read-only test: the per-client unit is spent by the route decorator, the
       network unit by spend_shared_budgets() right before the Groq call).
    2. Cap in-flight POSTs per client concurrency key (IPv6 /56; image: 1, text: 2) so a client cannot
       park many slow bodies / Groq calls; excess gets 429 `upload_in_progress` / `request_in_progress`.
    3. Cap total in-flight POSTs (/text + /image) well below uvicorn's --limit-concurrency: excess gets
       a JSON 503 `busy` here instead of uvicorn's plain-text 503 for every request.
    4. Bound the /image bytes buffered in RAM (counted as they arrive): excess gets 503 `busy`.
    """

    def __init__(self, app: ASGIApp, paths: set[str]):
        self.app = app
        self.paths = paths
        self.inflight = 0  # in-flight POSTs on guarded paths
        self.body_bytes = 0  # /image body bytes currently buffered
        self.per_key: dict[tuple[str, str], int] = {}  # in-flight requests per (path, concurrency key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope.get("path") not in self.paths:
            await self.app(scope, receive, send)
            return

        key = key_from_scope(scope)
        exhausted = self._exhausted(scope, key)
        if exhausted is not None:
            await _rate_limited_response(*exhausted)(scope, receive, send)
            return

        path = scope["path"]
        settings = get_settings()
        slot = (path, resolve_concurrency_key(*_scope_header_values(scope)))
        if path == "/image":
            per_key_max, code = settings.max_concurrent_per_key_image, "upload_in_progress"
            message = "You already have an image upload in progress, please wait for it to finish."
        else:
            per_key_max, code = settings.max_concurrent_per_key_text, "request_in_progress"
            message = "You already have requests in progress, please wait for them to finish."
        if self.per_key.get(slot, 0) >= per_key_max:
            # Stalled bodies / slow Groq calls cannot pile up per client.
            await error_response(429, code, message, {"Retry-After": "5"})(scope, receive, send)
            return
        if self.inflight >= settings.max_inflight_posts:
            await error_response(
                503, "busy", "The server is busy, please retry shortly.", {"Retry-After": "5"}
            )(scope, receive, send)
            return
        self.per_key[slot] = self.per_key.get(slot, 0) + 1
        self.inflight += 1
        mine = 0  # body bytes this request has added to self.body_bytes

        async def counting_receive():
            nonlocal mine
            msg = await receive()
            if path == "/image" and msg["type"] == "http.request":
                n = len(msg.get("body", b""))
                if self.body_bytes + n > settings.max_inflight_body_bytes:
                    # HTTPException so FastAPI's body parsing re-raises it instead of mapping to 400.
                    raise HTTPException(503, "The server is busy, please retry shortly.", {"Retry-After": "5"})
                self.body_bytes += n
                mine += n
            return msg

        try:
            await self.app(scope, counting_receive, send)
        finally:
            self.body_bytes -= mine
            self.inflight -= 1
            if self.per_key[slot] <= 1:
                del self.per_key[slot]
            else:
                self.per_key[slot] -= 1

    @staticmethod
    def _exhausted(scope: Scope, key: str) -> tuple[int, str, str] | None:
        """(retry_after, scope name, network key) if a budget is spent, else None."""
        try:
            xff, peer = _scope_header_values(scope)
            network_key = resolve_network_key(xff, peer)
            for value, k, scope_name in (
                (_limit_value(), key, "analyze"),
                *_shared_budgets(network_key),
            ):
                for item in parse_many(value):
                    if not limiter.limiter.test(item, k, scope_name):
                        reset, _ = limiter.limiter.get_window_stats(item, k, scope_name)
                        return max(1, math.ceil(reset - time.time())), scope_name, network_key
        except Exception:  # noqa: BLE001 - never block on a pre-check failure; the decorator still enforces
            logger.exception("rate-limit pre-check failed")
        return None


def register_rate_limit(app: FastAPI) -> None:
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)
    app.add_exception_handler(BudgetExceeded, _budget_exceeded_handler)
