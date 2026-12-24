"""Who the login rate limiter counts failures against.

`admin.py` previously read `CF-Connecting-IP` unconditionally. That header is set by Cloudflare,
but nothing stops a client that can reach the app from sending its own: the app publishes on
`127.0.0.1:8095` and any reverse proxy in front of it is expected to overwrite the header, yet a
request that arrives by any other path (a second proxy, a misconfigured one, an SSH tunnel, a
container on the same network) carries whatever the client typed. Since `is_locked_out` keys on
this value, a spoofed header meant every attempt looked like it came from a brand-new IP, so the
five-failure lockout never fired and the password could be brute-forced.

Two rules here. First, a forwarded header is honoured only when the *direct peer* -- the address
the TCP connection actually came from, which cannot be forged -- is in `TRUSTED_PROXY_IPS`. With
that variable unset the header is ignored entirely, so an unconfigured app is not a spoofable one.

Second, being behind a trusted proxy does not make everything it passes on true. Proxies usually
*append* the address they saw to `X-Forwarded-For` and hand every other header through unchanged,
so the chain's left end and `CF-Connecting-IP` can both be the client's own words. The chain is
therefore read from the right, up to the first hop that is not itself a trusted proxy, and
Cloudflare's headers count only when `TRUST_CLOUDFLARE_HEADERS=1` says that Cloudflare is really
in front.

Note that the peer seen inside a container is the container network's gateway, not the
proxy's public address; `deploy/README.md` covers what to put in the variable.
"""
from __future__ import annotations

import ipaddress

UNKNOWN_CLIENT_IP = "unknown"


def parse_trusted_proxies(raw: str | None) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parses the `TRUSTED_PROXY_IPS` value: a comma-separated list of addresses or CIDR blocks.

    An unparseable entry is dropped rather than raising, because the alternative is a web app
    that refuses to boot over a typo in an optional hardening variable.
    """
    if not raw:
        return ()
    networks = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _peer_is_trusted(peer: str | None, trusted_proxies) -> bool:
    if not peer or not trusted_proxies:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in trusted_proxies)


def _parse_address(candidate: str) -> str | None:
    candidate = candidate.strip()
    # Strip an optional port; IPv6 in this position may or may not be bracketed.
    if candidate.startswith("["):
        candidate = candidate[1:].split("]", 1)[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def resolve_client_ip(
    peer: str | None, headers, trusted_proxies, *, trust_cloudflare: bool = False
) -> str:
    """The address to attribute this request to.

    `headers` is Starlette's `request.headers`, or anything with its case-insensitive `.get(name)`
    and `.getlist(name)`.
    """
    if not _peer_is_trusted(peer, trusted_proxies):
        return peer or UNKNOWN_CLIENT_IP
    if trust_cloudflare:
        forwarded = _parse_address(headers.get("CF-Connecting-IP") or "")
        if forwarded is not None:
            return forwarded
    client = peer
    # A proxy may add its own header line rather than extend the client's, so read them all.
    for hop in reversed(",".join(headers.getlist("X-Forwarded-For")).split(",")):
        address = _parse_address(hop)
        if address is None:
            break
        client = address
        if not _peer_is_trusted(address, trusted_proxies):
            break
    return client


def resolve_client_country(
    peer: str | None, headers, trusted_proxies, *, trust_cloudflare: bool = False
) -> str | None:
    """Cloudflare's country code for this request, under the same rules as its address header."""
    if not trust_cloudflare or not _peer_is_trusted(peer, trusted_proxies):
        return None
    return headers.get("CF-IPCountry")
