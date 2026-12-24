from __future__ import annotations

import pytest
from starlette.datastructures import Headers

from beehive.web.client_ip import (
    parse_trusted_proxies,
    resolve_client_country,
    resolve_client_ip,
)


def _Headers(**values) -> Headers:
    """The real request headers, which keep a repeated header as separate lines: pass a list."""
    return Headers(raw=[
        (key.lower().replace("_", "-").encode(), line.encode())
        for key, value in values.items()
        for line in ([value] if isinstance(value, str) else value)
    ])


_LOCAL_PROXY = parse_trusted_proxies("10.88.0.1")


def test_a_forwarded_header_is_ignored_when_no_proxy_is_trusted():
    """The default configuration. Trusting the header unconditionally was the actual bug: the
    login lockout keys on this value, so an attacker rotating it never hit the five-failure
    limit."""
    ip = resolve_client_ip("10.88.0.1", _Headers(CF_Connecting_IP="1.2.3.4"), ())
    assert ip == "10.88.0.1"


def test_a_forwarded_header_is_ignored_when_the_peer_is_not_the_trusted_proxy():
    ip = resolve_client_ip("203.0.113.9", _Headers(CF_Connecting_IP="1.2.3.4"), _LOCAL_PROXY)
    assert ip == "203.0.113.9"


def test_a_forwarded_header_is_honoured_when_the_peer_is_the_trusted_proxy():
    ip = resolve_client_ip("10.88.0.1", _Headers(X_Forwarded_For="1.2.3.4"), _LOCAL_PROXY)
    assert ip == "1.2.3.4"


def test_x_forwarded_for_is_read_from_the_right_so_a_client_cannot_prepend_an_address():
    """A proxy appends the address it saw to what the client sent. Reading the left end let every
    sign-in attempt claim a new address, so the lockout never fired."""
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(X_Forwarded_For="1.2.3.4, 203.0.113.9"), _LOCAL_PROXY)
    assert ip == "203.0.113.9"


def test_a_proxy_that_adds_its_own_forwarded_line_is_still_read_last():
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(X_Forwarded_For=["1.2.3.4", "203.0.113.9"]), _LOCAL_PROXY)
    assert ip == "203.0.113.9"


def test_trusted_hops_are_skipped_up_to_the_first_untrusted_one():
    trusted = parse_trusted_proxies("10.88.0.1, 10.0.0.0/8")
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(X_Forwarded_For="1.2.3.4, 203.0.113.9, 10.0.0.2"), trusted)
    assert ip == "203.0.113.9"


def test_an_unreadable_hop_ends_the_walk_at_the_last_good_address():
    trusted = parse_trusted_proxies("10.0.0.0/8")
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(X_Forwarded_For="1.2.3.4, unknown, 10.0.0.2"), trusted)
    assert ip == "10.0.0.2"


def test_cloudflare_headers_are_ignored_unless_cloudflare_is_trusted():
    """Another kind of proxy passes both headers on untouched, exactly as the client typed them."""
    headers = _Headers(
        CF_Connecting_IP="1.2.3.4", CF_IPCountry="NZ", X_Forwarded_For="203.0.113.9")
    assert resolve_client_ip("10.88.0.1", headers, _LOCAL_PROXY) == "203.0.113.9"
    assert resolve_client_country("10.88.0.1", headers, _LOCAL_PROXY) is None


def test_cloudflare_headers_win_over_x_forwarded_for_once_trusted():
    headers = _Headers(
        CF_Connecting_IP="1.2.3.4", CF_IPCountry="NZ", X_Forwarded_For="9.9.9.9")
    assert resolve_client_ip(
        "10.88.0.1", headers, _LOCAL_PROXY, trust_cloudflare=True) == "1.2.3.4"
    assert resolve_client_country(
        "10.88.0.1", headers, _LOCAL_PROXY, trust_cloudflare=True) == "NZ"


def test_trusting_cloudflare_does_not_trust_every_peer():
    headers = _Headers(CF_Connecting_IP="1.2.3.4", CF_IPCountry="NZ")
    assert resolve_client_ip(
        "203.0.113.9", headers, _LOCAL_PROXY, trust_cloudflare=True) == "203.0.113.9"
    assert resolve_client_country(
        "203.0.113.9", headers, _LOCAL_PROXY, trust_cloudflare=True) is None


def test_a_forwarded_value_that_is_not_an_address_falls_back_to_the_peer():
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(CF_Connecting_IP="not-an-ip"), _LOCAL_PROXY, trust_cloudflare=True)
    assert ip == "10.88.0.1"


def test_a_port_suffix_is_stripped_from_a_forwarded_address():
    ip = resolve_client_ip("10.88.0.1", _Headers(X_Forwarded_For="1.2.3.4:51234"), _LOCAL_PROXY)
    assert ip == "1.2.3.4"


def test_a_bracketed_ipv6_forwarded_address_is_unwrapped():
    ip = resolve_client_ip(
        "10.88.0.1", _Headers(X_Forwarded_For="[2001:db8::1]:443"), _LOCAL_PROXY)
    assert ip == "2001:db8::1"


def test_a_missing_peer_reports_unknown_rather_than_none():
    assert resolve_client_ip(None, _Headers(), ()) == "unknown"


def test_a_cidr_block_covers_every_address_inside_it():
    trusted = parse_trusted_proxies("10.88.0.0/16")
    assert resolve_client_ip(
        "10.88.4.7", _Headers(X_Forwarded_For="1.2.3.4"), trusted) == "1.2.3.4"
    assert resolve_client_ip(
        "10.89.4.7", _Headers(X_Forwarded_For="1.2.3.4"), trusted) == "10.89.4.7"


@pytest.mark.parametrize(
    "raw,expected_count",
    [
        (None, 0),
        ("", 0),
        ("   ", 0),
        ("10.0.0.1", 1),
        ("10.0.0.1, 192.168.0.0/24", 2),
        ("10.0.0.1,,192.168.0.0/24", 2),
        ("not-a-network", 0),
        ("10.0.0.1, not-a-network", 1),
    ],
)
def test_trusted_proxy_parsing_drops_unusable_entries_without_raising(raw, expected_count):
    """A typo in an optional hardening variable must not stop the web app from booting."""
    assert len(parse_trusted_proxies(raw)) == expected_count


def test_a_host_bearing_cidr_is_accepted_without_strict_masking():
    assert len(parse_trusted_proxies("10.88.4.7/16")) == 1
