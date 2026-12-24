"""One HTTP client for every connector, so the operational rules a connector must not get wrong
live in exactly one place instead of being re-derived (or forgotten) per provider.

What this centralizes, and why each rule exists:

- **SSRF validation, including every redirect hop.** Every request target goes through
  `url_safety.assert_fetchable_url`. This matters most for URLs the app did not construct itself:
  `reddit.fetch_comments` builds its target from a `<link href>` that arrived in a feed and was
  then stored in the database, so without this check a `file://`, `http://127.0.0.1:8000/...` or
  link-local URL was reachable. Callers that know the provider pass `allowed_hosts` for a much
  tighter control.

  Validating only the *initial* URL was not enough, and that was a real hole: urllib follows 3xx
  responses automatically, so an origin (or anyone who could influence one) could answer a
  perfectly valid request with `Location: http://169.254.169.254/...` and reach a target the
  allow-list existed to forbid. `_ValidatingRedirectHandler` re-runs `assert_fetchable_url` with
  the SAME `allowed_hosts` on every hop before it is followed, so an off-allow-list or
  private-address redirect fails as UNSAFE_URL instead of being fetched. `HttpResponse.final_url`
  reports where the chain actually ended, so a caller that cares can see it.

  Checking a name and then letting the connection resolve it again left a second hole: whoever
  runs that name's DNS can answer the check with a public address and the connection with a
  private one. So the connection goes to the addresses that were checked (`_PinnedHTTPHandler`),
  while the `Host` header, the TLS server name and the certificate check keep the host name. A
  proxy from the environment still works: the connection then goes to the proxy, which does its
  own resolving.
- **A time limit for the whole attempt.** `timeout` bounds one socket operation, so an origin that
  sends a byte every few seconds never trips it and could hold the collector for as long as it
  liked. `_AttemptDeadline` shuts the connection down when the attempt as a whole takes too long,
  whether it is stuck in the TLS handshake, the headers or the body.
- **Raw and decompressed response-size caps.** `response.read()` with no argument was previously
  used by all seven urllib connectors, so one oversized or hostile response could exhaust the
  512 MB container (`land_sea_collection`'s module docstring records that this already happened
  once). Reading `cap + 1` raw bytes and applying the same cap while decoding gzip/deflate makes
  both oversized responses and compression bombs clean, per-source errors. The narrowly scoped
  browser-TLS POST transport used by Mytheresa applies the same cap while streaming its decoded
  body.
- **Incomplete bodies are failures.** `HTTPResponse.read(n)` returns whatever arrived when the
  connection drops before `Content-Length`, so half a page used to pass for a whole one.
- **Retry with jittered backoff, honouring `Retry-After`.** Previously only
  `shopify_collection` retried, and only on `HTTPError` -- so `URLError`, `socket.timeout`, and
  connection resets, which are the common transients, lost the source for a whole
  `fetch_interval_hours` (up to 24 h). Backoff is jittered because every Source in a Channel
  fetches in the same cycle, and unjittered linear backoff makes them retry in lockstep.
- **Conditional GET.** `fetch_bytes` accepts and returns validators, so a caller that persists
  them can turn an unchanged feed into a 304 with no body. `NotModified` is a distinct outcome
  rather than an exception, because "nothing changed" is a normal, common result.
- **A typed error taxonomy** (`ConnectorHttpError.kind`). `record_fetch_error` previously stored
  whatever `str(exc)` produced, so nothing downstream could tell "transient 429, retry sooner"
  from "this host does not exist, tell the Owner". `deep_read.fetch.FetchFailureReason` is the
  model this follows.

Not a general-purpose HTTP library: it does exactly what the connectors need (GET, JSON POST,
bounded bodies, and one cookie-free browser-TLS POST) and nothing more.
"""
from __future__ import annotations

import http.client
import json
import random
import socket
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from curl_cffi import CurlOpt
from curl_cffi import requests as browser_requests

from beehive.url_safety import (
    FetchTarget,
    UnresolvableHostError,
    UnsafeUrlError,
    resolve_fetchable_url,
)

DEFAULT_USER_AGENT = "beehive/0.1 (+https://github.com/sinmentis/beehive)"
DEFAULT_TIMEOUT_SECONDS = 30.0
# 8 MiB is comfortably above the largest legitimate response any current connector sees (the
# widest Shopify collection page is ~1 MB of JSON) while staying far below the container's
# 512 MB ceiling even if several Sources fail this way in the same cycle.
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_ATTEMPTS = 3
# The limit for one whole attempt, redirects included: a few times the caller's per-read timeout,
# and never less than an 8 MiB page needs on a 400 kbit/s link.
_ATTEMPT_TIMEOUT_FACTOR = 4
_MIN_ATTEMPT_SECONDS = 180.0
_MAX_BACKOFF_SECONDS = 30.0
# Cap on an upstream-supplied Retry-After: a hostile or misconfigured origin must not be able to
# park a collector process for hours. Past this we give up on the attempt instead of sleeping.
_MAX_HONORED_RETRY_AFTER_SECONDS = 60.0
_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_SUPPORTED_CONTENT_ENCODINGS = frozenset({"", "identity", "gzip", "x-gzip", "deflate"})
_GZIP_WBITS = zlib.MAX_WBITS | 16


class ConnectorHttpErrorKind(str, Enum):
    """Why a connector fetch failed, in terms a caller can branch on.

    TRANSIENT covers anything worth retrying on the normal schedule (5xx, 429, timeouts, resets).
    UNSAFE_URL and NOT_FOUND are permanent for this configuration and mean the Owner (or a
    provider change) needs to act. TOO_LARGE and PROTOCOL mean the provider returned something
    this connector cannot process, which usually signals an upstream format change.
    """

    TRANSIENT = "transient"
    UNSAFE_URL = "unsafe_url"
    NOT_FOUND = "not_found"
    ACCESS_DENIED = "access_denied"
    TOO_LARGE = "too_large"
    PROTOCOL = "protocol"


class ConnectorHttpError(RuntimeError):
    def __init__(
        self, kind: ConnectorHttpErrorKind, message: str, *, status: int | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        # The HTTP status the origin answered with; None when no response arrived at all
        # (DNS, TLS, timeout, reset), which a TRANSIENT kind alone cannot tell apart.
        self.status = status

    def __str__(self) -> str:
        return f"[{self.kind.value}] {super().__str__()}"


@dataclass(frozen=True)
class HttpResponse:
    """`body` is None exactly when `not_modified` is True -- a 304 carries no body by
    definition, and the caller is expected to keep whatever it parsed last time.

    `content_type` is the bare media type the origin declared, lower-cased with any `; charset=`
    parameter stripped, or None when it sent no `Content-Type` at all. Surfaced because an origin
    that starts serving an HTML error page where XML or JSON used to be is the most common way a
    crawler silently begins producing nonsense -- `beehive.civic.fetching` asserts on it, and a
    caller that does not care can keep ignoring it exactly as before.

    `final_url` is where the redirect chain actually ended (the requested URL when nothing
    redirected). Every hop has already passed the same `assert_fetchable_url` check with the same
    `allowed_hosts`, so this is reporting rather than a control -- but a caller resolving relative
    links, or recording provenance, needs to know it moved."""

    body: bytes | None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    content_type: str | None = None
    final_url: str | None = None


def _classify_status(code: int) -> ConnectorHttpErrorKind:
    if code in _RETRYABLE_STATUS_CODES:
        return ConnectorHttpErrorKind.TRANSIENT
    if code in (401, 403):
        return ConnectorHttpErrorKind.ACCESS_DENIED
    if code in (404, 410):
        return ConnectorHttpErrorKind.NOT_FOUND
    return ConnectorHttpErrorKind.PROTOCOL


def _classify_http_error(exc: urllib.error.HTTPError) -> ConnectorHttpErrorKind:
    return _classify_status(exc.code)


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """The upstream's own Retry-After, in seconds, if it sent a usable one. Supports both the
    delta-seconds and the HTTP-date form."""
    raw = exc.headers.get("Retry-After") if exc.headers else None
    if not raw:
        return None
    raw = raw.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        return None
    return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())


def _backoff_seconds(attempt: int) -> float:
    """Exponential with full jitter. Jitter matters because every Source in a Channel is fetched
    in the same cycle, so a shared upstream outage would otherwise have them all retry in
    lockstep and hammer the recovering origin."""
    ceiling = min(_MAX_BACKOFF_SECONDS, 2.0 ** attempt)
    return random.uniform(0.0, ceiling)


def _decompress_capped(
    body: bytes,
    *,
    wbits: int,
    max_bytes: int,
    url: str,
) -> bytes:
    decompressor = zlib.decompressobj(wbits)
    decoded = decompressor.decompress(body, max_bytes + 1)
    if len(decoded) > max_bytes:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.TOO_LARGE,
            f"{url}: decompressed response body exceeds the {max_bytes} byte cap",
        )
    decoded += decompressor.flush(max_bytes - len(decoded) + 1)
    if len(decoded) > max_bytes:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.TOO_LARGE,
            f"{url}: decompressed response body exceeds the {max_bytes} byte cap",
        )
    if not decompressor.eof:
        # The stream itself was sound as far as it went, so the connection dropped early.
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.TRANSIENT, f"{url}: compressed response body is incomplete")
    if decompressor.unused_data:
        raise zlib.error("compressed response has trailing data")
    return decoded


def _decode_content_encoding(
    body: bytes,
    *,
    encoding: str,
    max_bytes: int,
    url: str,
) -> bytes:
    normalized = encoding.strip().lower()
    if normalized in ("", "identity"):
        return body
    if normalized not in _SUPPORTED_CONTENT_ENCODINGS:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.PROTOCOL,
            f"{url}: unsupported Content-Encoding {normalized!r}",
        )
    try:
        if normalized in ("gzip", "x-gzip"):
            return _decompress_capped(
                body,
                wbits=_GZIP_WBITS,
                max_bytes=max_bytes,
                url=url,
            )
        try:
            return _decompress_capped(
                body,
                wbits=zlib.MAX_WBITS,
                max_bytes=max_bytes,
                url=url,
            )
        except zlib.error:
            return _decompress_capped(
                body,
                wbits=-zlib.MAX_WBITS,
                max_bytes=max_bytes,
                url=url,
            )
    except ConnectorHttpError:
        raise
    except zlib.error as exc:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.PROTOCOL,
            f"{url}: invalid {normalized} response body: {exc}",
        ) from exc


class UnsafeRedirectError(Exception):
    """Internal signal that a redirect target failed `assert_fetchable_url`.

    Deliberately not an `HTTPError`: urllib's own handlers catch and re-dispatch those, and this
    must abort the whole request rather than become another status code to classify. `fetch_bytes`
    converts it into `ConnectorHttpError(UNSAFE_URL)` so callers see the same taxonomy an unsafe
    initial URL produces."""

    def __init__(self, url: str, reason: str):
        super().__init__(reason)
        self.url = url
        self.reason = reason


# The attribute `fetch_bytes` stamps on its Request so the redirect handler below knows which
# allow-list to enforce. A Request without it is not ours -- some other library sharing this
# process -- and is passed through untouched, so installing our handler globally cannot change
# anyone else's behaviour.
_ALLOWED_HOSTS_ATTR = "_beehive_allowed_hosts"
# Set the same way, and read by _PinnedHTTPHandler: the addresses this hop may connect to and the
# deadline the whole attempt runs against.
_CONNECTION_ATTR = "_beehive_connection"
_UNSET = object()


class _AttemptDeadline:
    """Enforces an attempt's total time limit from outside the thread doing the request, by
    shutting down its sockets, which wakes a read blocked on a trickling server. `expired` tells
    such an end of stream apart from the origin's own."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.expired = False
        self._ends_at = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def __enter__(self) -> _AttemptDeadline:
        self._timer.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._timer.cancel()
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()

    def remaining(self) -> float:
        return self._ends_at - time.monotonic()

    def watch(self, sock: socket.socket) -> None:
        # A duplicate, because wrapping a socket in TLS detaches the original object, which would
        # leave the handshake with nothing to shut down.
        with self._lock:
            self._sockets.append(sock.dup())
            if self.expired:
                self._shut_down()

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            self._shut_down()

    def _shut_down(self) -> None:
        for sock in self._sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # already closed by the other side


@dataclass(frozen=True)
class _PinnedConnection:
    addresses: tuple[str, ...]
    deadline: _AttemptDeadline

    def connect(self, address, timeout, source_address=None, *, proxied: bool) -> socket.socket:
        """Stands in for `socket.create_connection` inside `HTTPConnection`: tries the checked
        addresses in turn. `address` names the proxy when the request goes through one."""
        host, port = address
        last_error: OSError | None = None
        for target in (host,) if proxied else self.addresses:
            remaining = self.deadline.remaining()
            if remaining <= 0:
                break
            try:
                sock = socket.create_connection(
                    (target, port), min(timeout, remaining), source_address)
            except OSError as exc:
                last_error = exc
                continue
            sock.settimeout(timeout)
            self.deadline.watch(sock)
            return sock
        raise last_error or TimeoutError("timed out before connecting")


class _PinnedConnectionMixin:
    """Makes a urllib handler connect as the Request's `_PinnedConnection` says. Only the TCP
    target changes: urllib still derives `Host`, the TLS server name and the certificate check
    from the URL."""

    def do_open(self, http_class, req, **http_conn_args):
        pinned = getattr(req, _CONNECTION_ATTR, None)
        if pinned is None:
            return super().do_open(http_class, req, **http_conn_args)
        # urllib's own ProxyHandler has already pointed the Request at the proxy by now.
        proxied = bool(req._tunnel_host) or req.has_proxy()

        def pinned_class(host, **kwargs):
            connection = http_class(host, **kwargs)
            connection._create_connection = partial(pinned.connect, proxied=proxied)
            return connection

        return super().do_open(pinned_class, req, **http_conn_args)


class _PinnedHTTPHandler(_PinnedConnectionMixin, urllib.request.HTTPHandler):
    pass


class _PinnedHTTPSHandler(_PinnedConnectionMixin, urllib.request.HTTPSHandler):
    pass


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validates every redirect target before it is followed.

    urllib follows 3xx automatically, so without this an origin could answer a request to an
    allow-listed host with `Location: http://169.254.169.254/latest/meta-data/` and the client
    would fetch it -- the allow-list would have been checked exactly once, against a URL the
    attacker never needed to control. The allow-list is read from the Request rather than baked
    into the handler so one installed opener can serve calls with different allow-lists.

    The redirected Request is re-stamped with the same allow-list, so hop three is checked as
    strictly as hop one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        allowed_hosts = getattr(req, _ALLOWED_HOSTS_ATTR, _UNSET)
        if allowed_hosts is _UNSET:
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        try:
            target = resolve_fetchable_url(newurl, allowed_hosts=allowed_hosts)
        except UnresolvableHostError:
            raise  # says nothing about the redirect itself, and may work on the next attempt
        except UnsafeUrlError as exc:
            raise UnsafeRedirectError(newurl, str(exc)) from exc
        redirected = super().redirect_request(req, fp, code, msg, headers, target.url)
        if redirected is not None:
            setattr(redirected, _ALLOWED_HOSTS_ATTR, allowed_hosts)
            pinned = getattr(req, _CONNECTION_ATTR, None)
            if pinned is not None:
                setattr(redirected, _CONNECTION_ATTR, replace(pinned, addresses=target.addresses))
        return redirected


def _install_validating_opener() -> None:
    """Installs the redirect check and the pinned connections into urllib's opener chain, once, at
    import.

    Installed globally rather than built per call so `urllib.request.urlopen` -- which every
    connector and every existing test already goes through -- keeps working unchanged. The
    handlers are a strict no-op for any Request that does not carry their attributes."""
    urllib.request.install_opener(urllib.request.build_opener(
        _ValidatingRedirectHandler(), _PinnedHTTPHandler(), _PinnedHTTPSHandler()))


_install_validating_opener()


def _media_type(raw: str | None) -> str | None:
    """The bare media type from a Content-Type header, lower-cased with parameters dropped."""
    if not raw:
        return None
    return raw.split(";", 1)[0].strip().lower() or None


def _read_capped(response, max_bytes: int, url: str) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise ConnectorHttpError(
                    ConnectorHttpErrorKind.TOO_LARGE,
                    f"{url}: Content-Length {declared} exceeds the {max_bytes} byte cap")
        except ValueError:
            pass  # a malformed Content-Length is not itself fatal; the read cap still applies
    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.TOO_LARGE,
            f"{url}: response body exceeds the {max_bytes} byte cap")
    # What http.client still expected to read; it does not complain about this itself.
    if response.length:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.TRANSIENT,
            f"{url}: the connection closed {response.length} bytes before the end of the body")
    return _decode_content_encoding(
        body,
        encoding=response.headers.get("Content-Encoding") or "identity",
        max_bytes=max_bytes,
        url=url,
    )


def _attempt_seconds(timeout: float) -> float:
    return max(_MIN_ATTEMPT_SECONDS, timeout * _ATTEMPT_TIMEOUT_FACTOR)


class _AttemptTimeoutError(Exception):
    """An attempt used up its total time limit."""


def _attempt(
    request: urllib.request.Request, target: FetchTarget, *, timeout: float, max_bytes: int,
) -> HttpResponse:
    """Sends `request` once, to the checked addresses and within the attempt's total time limit."""
    with _AttemptDeadline(_attempt_seconds(timeout)) as deadline:
        setattr(request, _CONNECTION_ATTR, _PinnedConnection(target.addresses, deadline))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                result = HttpResponse(
                    body=_read_capped(response, max_bytes, target.url),
                    etag=response.headers.get("ETag"),
                    last_modified=response.headers.get("Last-Modified"),
                    content_type=_media_type(response.headers.get("Content-Type")),
                    final_url=getattr(response, "url", None) or target.url,
                )
        except Exception as exc:
            # A socket the deadline shut down surfaces as whatever error the read hit.
            if deadline.expired:
                raise _AttemptTimeoutError from exc
            raise
        if deadline.expired:
            raise _AttemptTimeoutError  # a body without a declared length just looks finished
        return result


def _attempt_timed_out(url: str, timeout: float) -> ConnectorHttpError:
    """The error for an attempt that hit its total limit. Callers do not retry it: an origin that
    trickled for minutes would only do so again, while every other Source waits."""
    return ConnectorHttpError(
        ConnectorHttpErrorKind.TRANSIENT,
        f"{url}: no complete response within {_attempt_seconds(timeout):.0f} seconds")


def fetch_bytes(
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    accept: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    etag: str | None = None,
    last_modified: str | None = None,
    method: str = "GET",
    body: bytes | None = None,
    sleep=None,
) -> HttpResponse:
    """Requests `url` and returns its bounded body plus any cache validators it carried.

    Raises `ConnectorHttpError` (never a bare urllib exception) so `record_fetch_error` stores a
    classified failure. Passing `etag`/`last_modified` from a previous fetch turns an unchanged
    resource into `HttpResponse(body=None, not_modified=True)` with no body transferred.
    """
    method = method.upper()
    if method not in {"GET", "POST"}:
        raise ValueError(f"unsupported HTTP method: {method}")
    if method != "GET" and (etag or last_modified):
        raise ValueError("conditional validators are only supported for GET requests")

    headers = {
        "User-Agent": user_agent,
        # Pinned explicitly rather than left to the client: httpx/urllib derive this from what
        # happens to be installed, so a transitive dependency adding a brotli or zstd codec would
        # silently start advertising an encoding the parsing side does not handle.
        "Accept-Encoding": "gzip, deflate",
    }
    if accept is not None:
        headers["Accept"] = accept
    if extra_headers:
        headers.update(extra_headers)
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    last_error: ConnectorHttpError | None = None
    # Resolved per call rather than bound as a default, so `time.sleep` stays patchable.
    sleep = sleep or time.sleep
    for attempt in range(max_attempts):
        try:
            # Checked per attempt, so a resolver hiccup is retried like any other transient.
            target = resolve_fetchable_url(url, allowed_hosts=allowed_hosts)
            request = urllib.request.Request(
                target.url, data=body, headers=headers, method=method)
            # Read back by _ValidatingRedirectHandler on every hop.
            setattr(request, _ALLOWED_HOSTS_ATTR, allowed_hosts)
            return _attempt(request, target, timeout=timeout, max_bytes=max_bytes)
        except UnresolvableHostError as exc:
            last_error = ConnectorHttpError(
                ConnectorHttpErrorKind.TRANSIENT, f"{url}: {exc}")
            delay = _backoff_seconds(attempt)
        except UnsafeUrlError as exc:
            raise ConnectorHttpError(ConnectorHttpErrorKind.UNSAFE_URL, str(exc)) from exc
        except UnsafeRedirectError as exc:
            raise ConnectorHttpError(
                ConnectorHttpErrorKind.UNSAFE_URL,
                f"{url}: refused redirect to {exc.url}: {exc.reason}") from exc
        except _AttemptTimeoutError as exc:
            raise _attempt_timed_out(url, timeout) from exc
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return HttpResponse(
                    body=None, etag=etag, last_modified=last_modified, not_modified=True)
            kind = _classify_http_error(exc)
            last_error = ConnectorHttpError(
                kind, f"{url}: HTTP {exc.code} {exc.reason}", status=exc.code)
            if kind is not ConnectorHttpErrorKind.TRANSIENT:
                raise last_error from exc
            honored = _retry_after_seconds(exc)
            if honored is not None and honored > _MAX_HONORED_RETRY_AFTER_SECONDS:
                raise last_error from exc
            delay = honored if honored is not None else _backoff_seconds(attempt)
        except ConnectorHttpError as exc:
            if exc.kind is not ConnectorHttpErrorKind.TRANSIENT:
                raise
            last_error = exc
            delay = _backoff_seconds(attempt)
        except (OSError, http.client.HTTPException) as exc:
            last_error = ConnectorHttpError(
                ConnectorHttpErrorKind.TRANSIENT, f"{url}: {type(exc).__name__}: {exc}")
            delay = _backoff_seconds(attempt)

        if attempt == max_attempts - 1:
            break
        sleep(delay)

    assert last_error is not None
    raise last_error


def fetch_text(url: str, **kwargs) -> str:
    """`fetch_bytes` decoded as text. Decoding is deliberately lenient (`errors="replace"`): a
    single bad byte in one product description must not lose a whole page of a storefront."""
    response = fetch_bytes(url, **kwargs)
    if response.body is None:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.PROTOCOL,
            f"{url}: 304 Not Modified returned to a caller that did not ask for text")
    return response.body.decode("utf-8", errors="replace")


def fetch_json(url: str, **kwargs) -> Any:
    """`fetch_bytes` parsed as JSON, with a decode failure reported as PROTOCOL rather than as a
    bare `json.JSONDecodeError`. An upstream that starts serving an HTML error page where JSON
    used to be is the common cause, and the caller should treat that as "provider changed", not
    as a bug in its own parsing."""
    body = fetch_text(url, **kwargs)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ConnectorHttpError(
            ConnectorHttpErrorKind.PROTOCOL, f"{url}: response is not valid JSON: {exc}") from exc


def post_json(
    url: str,
    payload: Any,
    *,
    content_type: str = "application/json",
    **kwargs,
) -> Any:
    """POST a JSON-encoded payload and parse the bounded JSON response."""
    extra_headers = dict(kwargs.pop("extra_headers", None) or {})
    extra_headers.setdefault("Content-Type", content_type)
    return fetch_json(
        url,
        method="POST",
        body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        accept="application/json",
        extra_headers=extra_headers,
        **kwargs,
    )


def _curl_options(target: FetchTarget, timeout: float) -> dict[CurlOpt, Any]:
    """The total time limit, and libcurl's own form of pinning a host to the checked addresses.
    (A streamed curl_cffi request treats `timeout` as a stall limit only.)"""
    parts = urlsplit(target.url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    addresses = ",".join(f"[{ip}]" if ":" in ip else ip for ip in target.addresses)
    return {
        CurlOpt.TIMEOUT_MS: int(_attempt_seconds(timeout) * 1000),
        CurlOpt.RESOLVE: [f"{parts.hostname}:{port}:{addresses}"],
    }


def post_json_browser_tls(
    url: str,
    payload: Any,
    *,
    allowed_hosts: frozenset[str] | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    sleep=None,
) -> Any:
    """POST JSON using a browser TLS fingerprint for public storefront APIs that reject urllib.

    The target still passes the same SSRF allow-list, pinned addresses, retry taxonomy, per-read
    and total time limits, and decoded-body cap as the regular connector client. This transport is intentionally narrow: no cookies,
    challenge solving, proxying, or arbitrary methods.
    """
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)

    last_error: ConnectorHttpError | None = None
    sleep = sleep or time.sleep
    for attempt in range(max_attempts):
        response = None
        started_at = time.monotonic()
        try:
            target = resolve_fetchable_url(url, allowed_hosts=allowed_hosts)
            response = browser_requests.post(
                target.url,
                headers=headers,
                json=payload,
                timeout=timeout,
                impersonate="chrome",
                allow_redirects=False,
                stream=True,
                curl_options=_curl_options(target, timeout),
            )
            if 200 <= response.status_code < 300:
                body = bytearray()
                for chunk in response.iter_content():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise ConnectorHttpError(
                            ConnectorHttpErrorKind.TOO_LARGE,
                            f"{url}: response body exceeds the {max_bytes} byte cap",
                        )
                try:
                    return json.loads(bytes(body))
                except json.JSONDecodeError as exc:
                    raise ConnectorHttpError(
                        ConnectorHttpErrorKind.PROTOCOL,
                        f"{url}: response is not valid JSON: {exc}",
                    ) from exc

            kind = _classify_status(response.status_code)
            last_error = ConnectorHttpError(
                kind,
                f"{url}: HTTP {response.status_code}",
                status=response.status_code,
            )
            if kind is not ConnectorHttpErrorKind.TRANSIENT:
                raise last_error
            delay = _backoff_seconds(attempt)
        except UnresolvableHostError as exc:
            last_error = ConnectorHttpError(
                ConnectorHttpErrorKind.TRANSIENT, f"{url}: {exc}")
            delay = _backoff_seconds(attempt)
        except UnsafeUrlError as exc:
            raise ConnectorHttpError(ConnectorHttpErrorKind.UNSAFE_URL, str(exc)) from exc
        except browser_requests.RequestsError as exc:
            if time.monotonic() - started_at >= _attempt_seconds(timeout):
                raise _attempt_timed_out(url, timeout) from exc
            last_error = ConnectorHttpError(
                ConnectorHttpErrorKind.TRANSIENT,
                f"{url}: {type(exc).__name__}: {exc}",
            )
            delay = _backoff_seconds(attempt)
        finally:
            if response is not None:
                response.close()

        if attempt == max_attempts - 1:
            break
        sleep(delay)

    assert last_error is not None
    raise last_error
