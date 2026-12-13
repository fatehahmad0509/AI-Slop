import ipaddress

from slowapi import Limiter

from .config import get_settings


def client_ip(request) -> str:
    """Rate-limit key: the visitor's IP; IPv6 grouped by /64 (one user owns a whole /64).

    On Render every request passes through Cloudflare, which sets CF-Connecting-IP to the
    address that connected to it. X-Forwarded-For is NOT used: Render appends the Cloudflare
    edge address to it, so its last entry is Cloudflare, not the visitor.
    """
    ip = request.client.host if request.client else ""
    if get_settings().behind_cloudflare:  # true only on Render (render.yaml)
        ip = request.headers.get("cf-connecting-ip", ip)
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ip or "unknown"
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


limiter = Limiter(key_func=client_ip, storage_uri="memory://")


def current_limit() -> str:
    return get_settings().rate_limit  # read on every request so it follows the env


# One shared counter ("analyze") for /image and /text.
analysis_limit = limiter.shared_limit(current_limit, scope="analyze")
