from __future__ import annotations

import gzip
import socket
import threading
import time
import urllib.request
import zlib
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import pytest

from beehive import url_safety
from beehive.connectors.http import (
    DEFAULT_MAX_BYTES,
    ConnectorHttpError,
    ConnectorHttpErrorKind,
    fetch_bytes,
    fetch_json,
    fetch_text,
    post_json,
    post_json_browser_tls,
)
from beehive.connectors.http import (_ALLOWED_HOSTS_ATTR, UnsafeRedirectError,
                                      _attempt_seconds, _install_validating_opener,
                                      _ValidatingRedirectHandler)
from tests.connectors.http_stubs import urlopen_response

_URL = "https://example.com/feed.json"
_REAL_SLEEP = time.sleep  # the retry tests patch time.sleep for the whole process
_REAL_RESOLVE = url_safety._resolve  # before the package's offline fixture replaces it


def _http_error(code: int, headers=None) -> HTTPError:
    return HTTPError(_URL, code, "boom", hdrs=headers, fp=None)


# --------------------------------------------------------------------------
# Happy path and validators
# --------------------------------------------------------------------------

def test_a_successful_fetch_returns_the_body_and_its_cache_validators():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            b"payload", headers={"ETag": '"v1"', "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT"})
        response = fetch_bytes(_URL)

    assert response.body == b"payload"
    assert response.etag == '"v1"'
    assert response.last_modified == "Wed, 21 Oct 2015 07:28:00 GMT"
    assert response.not_modified is False


def test_accept_encoding_is_pinned_rather_than_left_to_the_client():
    """urllib/httpx advertise whatever codecs happen to be installed, so a transitive dependency
    adding brotli would silently start returning bodies the parsing side cannot decode."""
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"x")
        fetch_bytes(_URL)

    assert urlopen.call_args.args[0].get_header("Accept-encoding") == "gzip, deflate"


def test_supplied_validators_become_conditional_request_headers():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"x")
        fetch_bytes(_URL, etag='"v1"', last_modified="Wed, 21 Oct 2015 07:28:00 GMT")

    request = urlopen.call_args.args[0]
    assert request.get_header("If-none-match") == '"v1"'
    assert request.get_header("If-modified-since") == "Wed, 21 Oct 2015 07:28:00 GMT"


def test_a_304_is_a_normal_result_carrying_no_body():
    with patch("beehive.connectors.http.urllib.request.urlopen", side_effect=_http_error(304)):
        response = fetch_bytes(_URL, etag='"v1"')

    assert response.not_modified is True
    assert response.body is None
    assert response.etag == '"v1"'


def test_extra_headers_are_merged_into_the_request():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"x")
        fetch_bytes(_URL, extra_headers={"X-Requested-With": "XMLHttpRequest"})

    assert urlopen.call_args.args[0].get_header("X-requested-with") == "XMLHttpRequest"


def test_post_json_sends_a_json_body_with_the_requested_content_type():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b'{"ok": true}')

        result = post_json(
            _URL,
            {"page": 2},
            content_type="application/x-www-form-urlencoded",
        )

    request = urlopen.call_args.args[0]
    assert request.get_method() == "POST"
    assert request.data == b'{"page":2}'
    assert request.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert result == {"ok": True}


def test_browser_tls_post_keeps_ssrf_and_size_controls():
    response = SimpleNamespace(
        status_code=200,
        iter_content=lambda **kwargs: [b'{"products": [{"id": 1}]}'],
        close=Mock(),
    )
    with patch(
        "beehive.connectors.http.browser_requests.post",
        return_value=response,
    ) as post:
        result = post_json_browser_tls(
            _URL,
            {"page": 1},
            allowed_hosts=frozenset({"example.com"}),
            extra_headers={"X-Store": "EURO"},
        )

    assert result == {"products": [{"id": 1}]}
    assert post.call_args.kwargs["impersonate"] == "chrome"
    assert post.call_args.kwargs["json"] == {"page": 1}
    assert post.call_args.kwargs["headers"]["X-Store"] == "EURO"
    assert post.call_args.kwargs["allow_redirects"] is False
    assert post.call_args.kwargs["stream"] is True
    response.close.assert_called_once_with()


def test_browser_tls_post_rejects_an_oversized_stream():
    response = SimpleNamespace(
        status_code=200,
        iter_content=lambda **kwargs: [b"123456", b"78901"],
        close=Mock(),
    )
    with patch(
        "beehive.connectors.http.browser_requests.post",
        return_value=response,
    ):
        with pytest.raises(ConnectorHttpError) as excinfo:
            post_json_browser_tls(
                _URL,
                {"page": 1},
                allowed_hosts=frozenset({"example.com"}),
                max_bytes=10,
            )

    assert excinfo.value.kind is ConnectorHttpErrorKind.TOO_LARGE
    response.close.assert_called_once_with()


def test_browser_tls_post_rejects_a_host_outside_the_allow_list():
    with patch("beehive.connectors.http.browser_requests.post") as post:
        with pytest.raises(ConnectorHttpError) as excinfo:
            post_json_browser_tls(
                _URL,
                {"page": 1},
                allowed_hosts=frozenset({"api.example.com"}),
            )

    assert excinfo.value.kind is ConnectorHttpErrorKind.UNSAFE_URL
    post.assert_not_called()


# --------------------------------------------------------------------------
# Size cap
# --------------------------------------------------------------------------

def test_a_body_over_the_cap_is_rejected_instead_of_buffered():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"x" * 11)
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL, max_bytes=10)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TOO_LARGE


def test_a_body_exactly_at_the_cap_is_accepted():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"x" * 10)
        assert fetch_bytes(_URL, max_bytes=10).body == b"x" * 10


def test_an_oversized_content_length_is_rejected_before_the_body_is_read():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        response = urlopen_response(b"x", headers={"Content-Length": "999999"})
        urlopen.return_value = response
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL, max_bytes=10)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TOO_LARGE
    response.__enter__.return_value.read.assert_not_called()


def test_a_malformed_content_length_is_not_itself_fatal():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"ok", headers={"Content-Length": "banana"})
        assert fetch_bytes(_URL, max_bytes=10).body == b"ok"


def test_gzip_content_encoding_is_decompressed_before_json_parsing():
    body = gzip.compress(b'{"products": [{"id": 1}]}')
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            body,
            headers={"Content-Encoding": "gzip"},
        )

        assert fetch_json(_URL) == {"products": [{"id": 1}]}


def test_deflate_content_encoding_is_decompressed_before_text_decoding():
    body = zlib.compress(b"<html>products</html>")
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            body,
            headers={"Content-Encoding": "deflate"},
        )

        assert fetch_text(_URL) == "<html>products</html>"


def test_decompressed_body_over_the_cap_is_rejected():
    body = gzip.compress(b"x" * 1_000)
    assert len(body) < 50
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            body,
            headers={"Content-Encoding": "gzip"},
        )

        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL, max_bytes=50)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TOO_LARGE


def test_malformed_compressed_body_is_a_protocol_error():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            b"not gzip",
            headers={"Content-Encoding": "gzip"},
        )

        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.PROTOCOL


def test_a_compressed_body_with_trailing_data_is_a_protocol_error():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            gzip.compress(b"payload") + b"junk", headers={"Content-Encoding": "gzip"})

        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.PROTOCOL


def test_unrequested_content_encoding_is_a_protocol_error():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(
            b"opaque",
            headers={"Content-Encoding": "br"},
        )

        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.PROTOCOL


# --------------------------------------------------------------------------
# Retries and error classification
# --------------------------------------------------------------------------

@pytest.mark.parametrize("code", [408, 425, 429, 500, 502, 503, 504])
def test_transient_statuses_are_retried_then_classified_transient(code):
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[_http_error(code)] * 3,
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep"),
    ):
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert urlopen.call_count == 3
    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT


def test_a_retry_succeeds_without_raising():
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[_http_error(503), urlopen_response(b"ok")],
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep"),
    ):
        assert fetch_bytes(_URL).body == b"ok"

    assert urlopen.call_count == 2


@pytest.mark.parametrize(
    "code,kind",
    [
        (401, ConnectorHttpErrorKind.ACCESS_DENIED),
        (403, ConnectorHttpErrorKind.ACCESS_DENIED),
        (404, ConnectorHttpErrorKind.NOT_FOUND),
        (410, ConnectorHttpErrorKind.NOT_FOUND),
        (400, ConnectorHttpErrorKind.PROTOCOL),
    ],
)
def test_permanent_statuses_are_classified_and_not_retried(code, kind):
    with patch(
        "beehive.connectors.http.urllib.request.urlopen", side_effect=_http_error(code)
    ) as urlopen:
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert urlopen.call_count == 1
    assert excinfo.value.kind is kind


@pytest.mark.parametrize("code,attempts", [(404, 1), (403, 1), (503, 3)])
def test_an_origin_answer_carries_its_http_status(code, attempts):
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[_http_error(code)] * attempts,
        ),
        patch("beehive.connectors.http.time.sleep"),
    ):
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert excinfo.value.status == code


@pytest.mark.parametrize(
    "failure", [URLError("name resolution failed"), TimeoutError("timed out"), OSError("reset")])
def test_a_failure_without_an_origin_answer_carries_no_status(failure):
    with (
        patch("beehive.connectors.http.urllib.request.urlopen", side_effect=[failure] * 3),
        patch("beehive.connectors.http.time.sleep"),
    ):
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    assert excinfo.value.status is None


def test_a_connection_level_failure_is_retried_as_transient():
    """Only HTTPError used to be retried, so `URLError`/timeouts -- the *common* transients --
    lost the source until the next scheduled fetch, up to 24 hours later."""
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[URLError("connection reset"), urlopen_response(b"ok")],
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep"),
    ):
        assert fetch_bytes(_URL).body == b"ok"

    assert urlopen.call_count == 2


def test_a_timeout_is_retried_as_transient():
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[TimeoutError("timed out"), urlopen_response(b"ok")],
        ),
        patch("beehive.connectors.http.time.sleep"),
    ):
        assert fetch_bytes(_URL).body == b"ok"


def test_backoff_is_jittered_so_sibling_sources_do_not_retry_in_lockstep():
    delays = []
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[_http_error(503), _http_error(503), urlopen_response(b"ok")],
        ),
        patch("beehive.connectors.http.time.sleep", side_effect=delays.append),
    ):
        fetch_bytes(_URL)

    assert len(delays) == 2
    assert all(0.0 <= d <= 4.0 for d in delays)


def test_a_short_retry_after_is_honoured_verbatim():
    from email.message import Message

    headers = Message()
    headers["Retry-After"] = "7"
    delays = []
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[_http_error(429, headers), urlopen_response(b"ok")],
        ),
        patch("beehive.connectors.http.time.sleep", side_effect=delays.append),
    ):
        fetch_bytes(_URL)

    assert delays == [7.0]


def test_an_absurd_retry_after_is_refused_rather_than_slept_off():
    """A hostile or misconfigured origin must not be able to park a collector process for hours."""
    from email.message import Message

    headers = Message()
    headers["Retry-After"] = "86400"
    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=_http_error(503, headers),
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep") as sleep,
    ):
        with pytest.raises(ConnectorHttpError):
            fetch_bytes(_URL)

    assert urlopen.call_count == 1
    sleep.assert_not_called()


def test_an_unsafe_url_fails_fast_without_any_request():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes("file:///etc/passwd")

    assert excinfo.value.kind is ConnectorHttpErrorKind.UNSAFE_URL
    urlopen.assert_not_called()


def test_the_error_message_carries_its_kind():
    error = ConnectorHttpError(ConnectorHttpErrorKind.NOT_FOUND, "gone")
    assert str(error) == "[not_found] gone"


# --------------------------------------------------------------------------
# Decoding helpers
# --------------------------------------------------------------------------

def test_text_decoding_replaces_bad_bytes_rather_than_losing_the_page():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"caf\xff")
        assert fetch_text(_URL) == "caf\ufffd"


def test_invalid_json_is_reported_as_a_protocol_error():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = urlopen_response(b"<html>maintenance</html>")
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_json(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.PROTOCOL


# ============================================================================
# Redirect validation (SSRF)
# ============================================================================
#
# urllib follows 3xx automatically, so validating only the initial URL left a real hole: an
# allow-listed origin could answer with `Location: http://169.254.169.254/...` and the client
# would fetch it. These exercise the handler directly -- a redirect target is refused before any
# connection is attempted, so there is nothing to serve and no network is touched.

_ALLOWED = frozenset({"rbnz.govt.nz"})


def _redirect_request(newurl, *, allowed_hosts=_ALLOWED, start="https://www.rbnz.govt.nz/feeds"):
    """Drives the handler exactly as urllib does when it sees a Location header."""
    request = urllib.request.Request(start)
    if allowed_hosts is not _UNSET_SENTINEL:
        setattr(request, _ALLOWED_HOSTS_ATTR, allowed_hosts)
    headers = Message()
    headers["Location"] = newurl
    return _ValidatingRedirectHandler().redirect_request(
        request, None, 302, "Found", headers, newurl)


_UNSET_SENTINEL = object()


def test_a_redirect_within_the_allowlist_is_followed():
    redirected = _redirect_request("https://www.rbnz.govt.nz/feeds/news")
    assert redirected is not None
    assert redirected.full_url == "https://www.rbnz.govt.nz/feeds/news"


def test_the_allowlist_is_carried_onto_the_redirected_request():
    """Otherwise hop three would be unchecked -- the interesting hop for an attacker."""
    redirected = _redirect_request("https://www.rbnz.govt.nz/feeds/news")
    assert getattr(redirected, _ALLOWED_HOSTS_ATTR) == _ALLOWED


def test_a_redirect_off_the_allowlist_is_refused():
    with pytest.raises(UnsafeRedirectError) as excinfo:
        _redirect_request("https://evil.example.com/collect")
    assert "evil.example.com" in str(excinfo.value.url)


def test_a_redirect_to_a_non_standard_port_is_refused():
    with pytest.raises(UnsafeRedirectError):
        _redirect_request("http://127.0.0.1:8000/admin", allowed_hosts=None)


def test_a_redirect_to_a_private_address_is_refused():
    with pytest.raises(UnsafeRedirectError) as excinfo:
        _redirect_request("http://10.0.0.5/admin", allowed_hosts=None)
    assert "prohibited address" in str(excinfo.value)


def test_a_redirect_to_cloud_metadata_is_refused_even_with_no_allowlist():
    """The link-local metadata address is the canonical SSRF target, and a caller that passed no
    allow-list is still protected by the address rules."""
    with pytest.raises(UnsafeRedirectError) as excinfo:
        _redirect_request("http://169.254.169.254/latest/meta-data/", allowed_hosts=None)
    assert "169.254.169.254" in str(excinfo.value)


def test_an_allow_listed_host_redirecting_to_a_private_address_is_refused(monkeypatch):
    """The realistic attack: the request goes to a host the allow-list trusts, and the ANSWER
    points somewhere internal."""
    monkeypatch.setattr(
        "beehive.url_safety._resolve",
        lambda hostname: ["127.0.0.1"] if hostname == "internal.rbnz.govt.nz"
        else ["93.184.216.34"])
    with pytest.raises(UnsafeRedirectError):
        _redirect_request("https://internal.rbnz.govt.nz/metrics")


def test_a_redirect_to_a_non_http_scheme_is_refused():
    with pytest.raises(UnsafeRedirectError):
        _redirect_request("file:///etc/passwd", allowed_hosts=None)


def test_a_subdomain_of_an_allowed_host_is_still_allowed():
    redirected = _redirect_request("https://api.rbnz.govt.nz/feeds/news")
    assert redirected is not None


def test_a_lookalike_host_is_refused():
    with pytest.raises(UnsafeRedirectError):
        _redirect_request("https://evil-rbnz.govt.nz.attacker.test/x")


def test_a_foreign_request_without_our_marker_is_left_alone():
    """The handler is installed globally, so it must be a strict no-op for any urllib user that
    is not this module."""
    request = urllib.request.Request("https://example.com/a")
    headers = Message()
    headers["Location"] = "https://anywhere.example.net/b"
    redirected = _ValidatingRedirectHandler().redirect_request(
        request, None, 302, "Found", headers, "https://anywhere.example.net/b")
    assert redirected is not None


def test_an_unsafe_redirect_surfaces_as_an_unsafe_url_connector_error():
    """The taxonomy a caller branches on must match what an unsafe initial URL produces."""
    with patch("beehive.connectors.http.urllib.request.urlopen",
               side_effect=UnsafeRedirectError("https://evil.example.com/x", "not allowed")):
        with pytest.raises(ConnectorHttpError) as excinfo:
            fetch_bytes("https://www.rbnz.govt.nz/feeds/news", allowed_hosts=_ALLOWED)
    assert excinfo.value.kind is ConnectorHttpErrorKind.UNSAFE_URL
    assert "refused redirect to https://evil.example.com/x" in str(excinfo.value)


def test_the_final_url_is_reported_after_a_redirect():
    response = urlopen_response(
        b"payload", headers={"Content-Type": "application/xml"},
        url="https://www.rbnz.govt.nz/feeds/news-moved")
    with patch("beehive.connectors.http.urllib.request.urlopen", return_value=response):
        result = fetch_bytes("https://www.rbnz.govt.nz/feeds/news", allowed_hosts=_ALLOWED)
    assert result.final_url == "https://www.rbnz.govt.nz/feeds/news-moved"


def test_the_final_url_defaults_to_the_requested_url():
    response = urlopen_response(b"payload")
    with patch("beehive.connectors.http.urllib.request.urlopen", return_value=response):
        result = fetch_bytes("https://www.rbnz.govt.nz/feeds/news", allowed_hosts=_ALLOWED)
    assert result.final_url == "https://www.rbnz.govt.nz/feeds/news"


def test_a_stubbed_response_never_yields_a_mock_final_url():
    """Guards the shared stub: `url` is set explicitly because an auto-created MagicMock
    attribute is truthy, and would hand every stubbed caller a Mock where a URL string belongs."""
    with patch("beehive.connectors.http.urllib.request.urlopen",
               return_value=urlopen_response(b"payload")):
        result = fetch_bytes("https://www.rbnz.govt.nz/feeds/news", allowed_hosts=_ALLOWED)
    assert isinstance(result.final_url, str)
    assert result.final_url == "https://www.rbnz.govt.nz/feeds/news"


# ============================================================================
# Real sockets: pinned connections, the total time limit, incomplete bodies
# ============================================================================

_LOOPBACK = "127.0.0.1"


class _Server:
    """A raw loopback server. `answer(conn)` writes one response; a connection that arrives when
    none is left is only accepted. `requests` holds the first bytes of each connection."""

    def __init__(self, *answers):
        self.requests: list[bytes] = []
        self._answers = list(answers)
        self._listener = socket.create_server((_LOOPBACK, 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            with conn:
                self.requests.append(conn.recv(65536))
                if self._answers:
                    try:
                        self._answers.pop(0)(conn)
                    except OSError:
                        pass  # the client gave up first

    def close(self):
        self._listener.close()


def _sends(raw: bytes):
    return lambda conn: conn.sendall(raw)


def _trickles(prefix: bytes):
    """Sends `prefix`, then one byte at a time, each well inside the read timeout."""

    def answer(conn):
        conn.sendall(prefix)
        for _ in range(200):
            conn.sendall(b"a")
            _REAL_SLEEP(0.02)

    return answer


@pytest.fixture
def serve(monkeypatch):
    """Starts a loopback server that the client is allowed to reach: its port and address pass
    the URL rules, and no proxy from the environment gets in between."""
    servers = []

    def start(*answers) -> _Server:
        server = _Server(*answers)
        servers.append(server)
        monkeypatch.setattr(url_safety, "_FETCH_ALLOWED_PORTS", frozenset({server.port}))
        return server

    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(url_safety, "_resolve", lambda hostname: [_LOOPBACK])
    monkeypatch.setattr(url_safety, "is_prohibited_address", lambda ip: False)
    monkeypatch.setattr("beehive.connectors.http.time.sleep", lambda seconds: None)
    # The installed opener read the proxy settings when it was built, so build it afresh.
    monkeypatch.setattr(urllib.request, "_opener", None)
    _install_validating_opener()
    yield start
    for server in servers:
        server.close()


def _response(body: bytes, *headers: str, length: int | None = None) -> bytes:
    lines = ["HTTP/1.1 200 OK", *headers]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return "\r\n".join([*lines, "", ""]).encode() + body


def _refuse_dns(monkeypatch):
    """Any lookup of a name (not an address literal) while connecting fails the test."""
    real = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        assert host == _LOOPBACK, f"{host!r} was resolved a second time"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def test_the_connection_goes_to_the_checked_address_and_keeps_the_host_name(serve, monkeypatch):
    """A name resolved again at connect time could answer with another, unchecked address."""
    server = serve(_sends(_response(b"ok", length=2)))
    _refuse_dns(monkeypatch)

    result = fetch_bytes(f"http://shop.example:{server.port}/x")

    assert result.body == b"ok"
    assert f"Host: shop.example:{server.port}".encode() in server.requests[0]


def test_a_redirect_hop_connects_to_its_own_checked_address(serve, monkeypatch):
    server = serve()
    server._answers = [
        _sends(f"HTTP/1.1 302 Found\r\nLocation: http://b.example:{server.port}/y\r\n"
               "Content-Length: 0\r\n\r\n".encode()),
        _sends(_response(b"moved", length=5)),
    ]
    addresses = {"a.example": _LOOPBACK, "b.example": "127.0.0.2"}
    monkeypatch.setattr(url_safety, "_resolve", lambda host: [addresses[host]])
    connected = []
    real_connect = socket.create_connection
    monkeypatch.setattr(
        socket, "create_connection",
        lambda address, *args: connected.append(address[0]) or real_connect(
            (_LOOPBACK, address[1]), *args))

    result = fetch_bytes(f"http://a.example:{server.port}/x")

    assert result.body == b"moved"
    assert result.final_url == f"http://b.example:{server.port}/y"
    assert connected == [_LOOPBACK, "127.0.0.2"]
    assert b"Host: b.example" in server.requests[1]


def test_the_next_checked_address_is_tried_when_one_refuses(serve, monkeypatch):
    server = serve(_sends(_response(b"ok", length=2)))
    monkeypatch.setattr(url_safety, "_resolve", lambda host: ["127.0.0.9", _LOOPBACK])

    assert fetch_bytes(f"http://shop.example:{server.port}/x", max_attempts=1).body == b"ok"


def test_https_keeps_the_host_name_for_tls(serve, monkeypatch):
    server = serve()
    _refuse_dns(monkeypatch)

    with pytest.raises(ConnectorHttpError) as excinfo:
        fetch_bytes(f"https://shop.example:{server.port}/x", max_attempts=1)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    assert b"shop.example" in server.requests[0]  # the server name in the TLS ClientHello


def test_a_proxy_from_the_environment_is_still_used(serve, monkeypatch):
    server = serve(_sends(_response(b"via proxy", length=9)))
    monkeypatch.setenv("http_proxy", f"http://{_LOOPBACK}:{server.port}")
    monkeypatch.setenv("https_proxy", f"http://{_LOOPBACK}:{server.port}")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setattr(url_safety, "_resolve", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(url_safety, "_FETCH_ALLOWED_PORTS", frozenset({80, 443}))
    _install_validating_opener()

    assert fetch_bytes("http://shop.example/x").body == b"via proxy"
    with pytest.raises(ConnectorHttpError):
        fetch_bytes("https://shop.example/x", max_attempts=1)

    assert server.requests[0].startswith(b"GET http://shop.example/x HTTP/1.1")
    assert server.requests[1].startswith(b"CONNECT shop.example:443 HTTP/1.1")


@pytest.mark.parametrize(
    "prefix",
    [b"HTTP/1.1 200 OK\r\nX-Slow: ", _response(b"", length=5000), _response(b"")],
    ids=["headers", "body", "body-without-length"],
)
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_trickling_origin_runs_out_of_total_time(serve, monkeypatch, prefix, scheme):
    """Every byte arrives inside the read timeout, so only a limit on the whole attempt ends it.
    Over https the same bytes stall the TLS handshake."""
    if scheme == "https":
        prefix = b"\x16\x03\x03\x40\x00"  # a TLS record header announcing 16 KiB
    server = serve(*[_trickles(prefix)] * 3)
    monkeypatch.setattr("beehive.connectors.http._MIN_ATTEMPT_SECONDS", 0.3)
    monkeypatch.setattr("beehive.connectors.http._ATTEMPT_TIMEOUT_FACTOR", 0)
    started = time.monotonic()

    with pytest.raises(ConnectorHttpError, match="no complete response within") as excinfo:
        fetch_bytes(f"{scheme}://slow.example:{server.port}/", timeout=5)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    assert time.monotonic() - started < 2
    assert len(server.requests) == 1  # it would only trickle again


@pytest.mark.parametrize("prefix", [b"HTTP/1.1 200 OK\r\nX-Slow: ", _response(b"", length=5000)])
def test_a_trickling_browser_tls_post_runs_out_of_total_time(serve, monkeypatch, prefix):
    server = serve(*[_trickles(prefix)] * 3)
    monkeypatch.setattr("beehive.connectors.http._MIN_ATTEMPT_SECONDS", 0.3)
    monkeypatch.setattr("beehive.connectors.http._ATTEMPT_TIMEOUT_FACTOR", 0)

    with pytest.raises(ConnectorHttpError, match="no complete response within") as excinfo:
        post_json_browser_tls(f"http://slow.example:{server.port}/", {}, timeout=5)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    # The name does not exist, so reaching the server at all shows the pinned address in use.
    assert f"Host: slow.example:{server.port}".encode() in server.requests[0]
    assert len(server.requests) == 1


def test_the_total_time_limit_leaves_room_for_the_largest_page_on_a_slow_link():
    for timeout in (15, 20, 30, 45, 60):
        assert _attempt_seconds(timeout) >= DEFAULT_MAX_BYTES * 8 / 400_000
        assert _attempt_seconds(timeout) >= 3 * timeout


_WHOLE = gzip.compress(b"payload " * 100)


@pytest.mark.parametrize(
    "raw",
    [
        _response(b"half a pa", length=20),
        _response(b"", length=20),
        _response(b"14\r\nhalf a pa", "Transfer-Encoding: chunked"),
        _response(_WHOLE[:-10], "Content-Encoding: gzip"),
        b"garbage\r\n\r\n",
        b"",
    ],
    ids=["short", "no-body", "short-chunk", "short-gzip", "bad-status-line", "no-response"],
)
def test_a_response_cut_off_early_is_retried_then_transient(serve, raw):
    server = serve(_sends(raw), _sends(_response(b"whole", length=5)))
    assert fetch_bytes(f"http://shop.example:{server.port}/").body == b"whole"

    server = serve(*[_sends(raw)] * 3)
    with pytest.raises(ConnectorHttpError) as excinfo:
        fetch_bytes(f"http://shop.example:{server.port}/")
    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    assert len(server.requests) == 3


# ============================================================================
# Name resolution and unusual URLs
# ============================================================================

def _resolver(monkeypatch, *answers):
    """Real resolution code over scripted getaddrinfo answers; returns the names looked up."""
    lookups = []

    def getaddrinfo(host, *args, **kwargs):
        lookups.append(host)
        answer = answers[min(len(lookups), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, 0))]

    monkeypatch.setattr(url_safety, "_resolve", _REAL_RESOLVE)
    monkeypatch.setattr("beehive.url_safety.socket.getaddrinfo", getaddrinfo)
    monkeypatch.setattr("beehive.connectors.http.time.sleep", lambda seconds: None)
    return lookups


_TRY_AGAIN = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


def test_a_resolver_hiccup_is_retried(monkeypatch):
    lookups = _resolver(monkeypatch, _TRY_AGAIN, "93.184.216.34")
    with patch("beehive.connectors.http.urllib.request.urlopen",
               return_value=urlopen_response(b"ok")):
        assert fetch_bytes(_URL).body == b"ok"

    assert lookups == ["example.com"] * 2


@pytest.mark.parametrize("send", [fetch_bytes, lambda url: post_json_browser_tls(url, {})])
def test_a_host_that_does_not_resolve_is_transient_not_an_unsafe_address(monkeypatch, send):
    lookups = _resolver(monkeypatch, _TRY_AGAIN)
    with pytest.raises(ConnectorHttpError) as excinfo:
        send(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT
    assert len(lookups) == 3


@pytest.mark.parametrize("send", [fetch_bytes, lambda url: post_json_browser_tls(url, {})])
def test_a_prohibited_address_is_unsafe_and_not_retried(monkeypatch, send):
    lookups = _resolver(monkeypatch, "10.0.0.5")
    with pytest.raises(ConnectorHttpError) as excinfo:
        send(_URL)

    assert excinfo.value.kind is ConnectorHttpErrorKind.UNSAFE_URL
    assert len(lookups) == 1


def test_a_redirect_to_a_host_that_does_not_resolve_is_not_an_unsafe_redirect(monkeypatch):
    _resolver(monkeypatch, _TRY_AGAIN)
    with pytest.raises(url_safety.UnresolvableHostError):
        _redirect_request("https://www.rbnz.govt.nz/feeds/news")


def test_a_non_ascii_url_is_sent_in_its_ascii_form():
    with patch("beehive.connectors.http.urllib.request.urlopen",
               return_value=urlopen_response(b"ok")) as urlopen:
        fetch_bytes("https://münchen.example/schöne schuhe?q=größe&p=a%20b")

    assert urlopen.call_args.args[0].full_url == (
        "https://xn--mnchen-3ya.example/sch%C3%B6ne%20schuhe?q=gr%C3%B6%C3%9Fe&p=a%20b")


@pytest.mark.parametrize("host", ["a..example", "x" * 64 + ".example"])
def test_an_impossible_host_name_is_an_unsafe_url(host):
    with pytest.raises(ConnectorHttpError) as excinfo:
        fetch_bytes(f"https://{host}/")

    assert excinfo.value.kind is ConnectorHttpErrorKind.UNSAFE_URL
