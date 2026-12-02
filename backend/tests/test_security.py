"""Security unit tests."""

import pytest
from fastapi import HTTPException

from ai_service_mesh.security import (
    INSECURE_DEFAULT_TOKENS,
    RateLimiter,
    UnsafeTarget,
    assert_production_tokens,
    pin_target,
    require_bearer,
    url_is_safe,
)


def test_url_blocks_localhost():
    assert url_is_safe("https://localhost/api") is False
    assert url_is_safe("https://127.0.0.1/api") is False


def test_url_requires_https():
    assert url_is_safe("http://example.com/api") is False


def test_url_allows_localhost_when_configured():
    assert url_is_safe("http://127.0.0.1:8091", allow_localhost=True) is True
    assert url_is_safe("http://127.0.0.1:8091", allow_localhost=False) is False


def test_url_allows_public_https(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    import socket

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert url_is_safe("https://example.com/agent") is True


@pytest.mark.parametrize("endpoint", [
    "https://[example", "https://example.test:bad", "https://93.184.216.34:70000",
    "http://localhost:0", "https://user:pass@example.test", "https://100.64.0.1",
    "https://224.0.0.1",
])
def test_invalid_endpoint_is_refused_during_registration_and_pinning(endpoint):
    assert not url_is_safe(endpoint, allow_localhost=True)
    with pytest.raises(UnsafeTarget):
        pin_target(endpoint, allow_localhost=True)


def test_pin_uses_one_resolution_and_preserves_the_internationalized_name(monkeypatch):
    import socket

    calls = []

    def resolve(host, port, **kwargs):
        calls.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    target, headers, extensions = pin_target("https://café.example:8443/path")
    assert calls == [("xn--caf-dma.example", 8443)]
    assert target == "https://93.184.216.34:8443/path"
    assert headers == {"Host": "xn--caf-dma.example:8443"}
    assert extensions == {"sni_hostname": "xn--caf-dma.example"}


def test_bearer_rejects_non_ascii_without_a_server_error():
    with pytest.raises(HTTPException) as exc:
        require_bearer("Bearer café", "ascii-token", disabled_detail="disabled")
    assert exc.value.status_code == 403
    require_bearer("Bearer ascii-token", "ascii-token", disabled_detail="disabled")


def test_rate_limiter_blocks_burst():
    from fastapi import HTTPException

    lim = RateLimiter(3)
    lim.check("1.2.3.4")
    lim.check("1.2.3.4")
    lim.check("1.2.3.4")
    try:
        lim.check("1.2.3.4")
        raise AssertionError("expected 429")
    except HTTPException as e:
        assert e.status_code == 429


def test_rate_limiter_prunes_stale_ips():
    import time

    lim = RateLimiter(5)
    lim.check("10.0.0.1")
    assert "10.0.0.1" in lim._hits
    lim._prune_stale_keys(time.time() + 61)
    assert "10.0.0.1" not in lim._hits


def test_production_rejects_default_tokens():
    with pytest.raises(RuntimeError, match="MESH_API_TOKEN"):
        assert_production_tokens("production", "mesh-local-api", "secret-admin")
    with pytest.raises(RuntimeError):
        assert_production_tokens("production", "good-token", "mesh-local-admin")


def test_production_allows_insecure_when_flagged():
    assert_production_tokens(
        "production",
        "mesh-local-api",
        "mesh-local-admin",
        allow_insecure_tokens=True,
    )


def test_insecure_defaults_documented():
    assert "mesh-local-api" in INSECURE_DEFAULT_TOKENS


# ── client_ip behind a proxy (SEC-08, revisited 2026-09-11) ────────────────────────

def _nets(raw):
    from ai_service_mesh.security import parse_trusted_proxies

    return parse_trusted_proxies(raw)


_PROXY = _nets("10.0.0.0/8")


class _Req:
    def __init__(self, xff, peer="10.0.0.2"):
        self.headers = {"x-forwarded-for": xff} if xff is not None else {}
        self.client = type("C", (), {"host": peer})()


def test_forwarded_chain_is_read_from_the_right():
    """nginx APPENDS the peer it saw; the leftmost entry is whatever the caller typed.

    Reading split(",")[0] let a client present a fresh address per request and dodge
    the limiter entirely. The rightmost hop is the one nginx observed.
    """
    from ai_service_mesh.security import client_ip

    req = _Req("1.2.3.4, 5.6.7.8, 203.0.113.9")
    assert client_ip(req, trust_forwarded=True, trusted_proxies=_PROXY) == "203.0.113.9"


def test_forged_forwarded_header_cannot_choose_the_bucket():
    from ai_service_mesh.security import client_ip

    real = "203.0.113.9"
    for forged in ("1.1.1.1", "1.1.1.1, 2.2.2.2", " , ,"):
        req = _Req(f"{forged}, {real}")
        assert client_ip(req, trust_forwarded=True, trusted_proxies=_PROXY) == real


def test_forwarded_header_is_ignored_unless_trusted():
    from ai_service_mesh.security import client_ip

    req = _Req("1.2.3.4, 203.0.113.9", peer="10.0.0.2")
    assert client_ip(req, trust_forwarded=False) == "10.0.0.2"


def test_empty_forwarded_header_falls_back_to_the_peer():
    from ai_service_mesh.security import client_ip

    assert client_ip(_Req("", peer="10.0.0.7"), trust_forwarded=True, trusted_proxies=_PROXY) == "10.0.0.7"
    assert client_ip(_Req(None, peer="10.0.0.7"), trust_forwarded=True, trusted_proxies=_PROXY) == "10.0.0.7"


def test_forwarded_header_from_a_peer_that_is_not_a_proxy_is_ignored():
    """MOMUS code finding mom-fa8250468f2c4d5a (2026-11-16): the flag alone let a direct caller pick its bucket."""
    from ai_service_mesh.security import client_ip

    for forged in ("1.1.1.1", "2.2.2.2, 3.3.3.3"):
        req = _Req(forged, peer="198.51.100.7")
        assert client_ip(req, trust_forwarded=True, trusted_proxies=_PROXY) == "198.51.100.7"
    # trusted with no proxies configured trusts nobody
    assert client_ip(_Req("1.1.1.1", peer="10.0.0.2"), trust_forwarded=True) == "10.0.0.2"


def test_trusted_proxies_setting_parses_and_rejects_garbage():
    import pytest

    from ai_service_mesh.config import Settings

    nets = _nets(Settings().trusted_proxies)
    assert [str(n) for n in nets] == ["127.0.0.1/32", "::1/128"]
    assert [str(n) for n in _nets(" 172.16.0.0/12 , ,10.1.2.3")] == ["172.16.0.0/12", "10.1.2.3/32"]
    with pytest.raises(ValueError):
        _nets("172.16.0.0/12,not-a-net")
