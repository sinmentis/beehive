"""Per-request DB connection dependency. WAL mode (Task 3) allows concurrent readers, so
opening/closing one short-lived connection per request is a fine, simple default at this
app's traffic scale — no pooling needed for a single-operator tool.

require_admin_session (Slice 3) gates every /admin/* route and, later, Slice 2's vote/read-state
writes (ADR-0005) — both are owner-only mutations protected by the same session. It short-circuits
via a 303 redirect (not a bare 401) since this guards a browser-navigated admin UI, not an API.
Every Research route (ADR-0008: Research Sessions are owner-only) also depends on it -- there is
no public/optional Research read, unlike the public Dashboard/Archive/Channel pages below.

_get_valid_session stashes request.state.is_owner on every call (success or failure) so app.py's
template context processor can expose a single `is_owner` flag to every page -- this is what lets
the top-level Research nav link stay owner-only without each page duplicating its own session
check (see that module's docstring).

get_localizer (localization slice) loads the platform's saved language once per request through
the already-cached get_db connection and stashes it on request.state so the Jinja context
processor (app.py) and the custom 404 handler -- which never runs normal dependencies -- can both
read the same per-request Localizer without any process-global mutable cache."""
from __future__ import annotations

import hmac
import sqlite3
from collections.abc import Generator
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import Depends, HTTPException, Request
from pydantic import Field

from beehive.auth.tokens import verify_signed_session_id
from beehive.db.connection import connect
from beehive.db.sessions import get_session
from beehive.localization import Localizer, load_localizer
from beehive.reading_access import reading_is_private

SESSION_COOKIE_NAME = "admin_session"

# The largest integer SQLite can hold. sqlite3 raises OverflowError for anything above it.
MAX_SQL_INTEGER = 2**63 - 1
# A row id taken from a path, query or form. An id SQLite cannot hold is a bad request, not a crash.
RowId = Annotated[int, Field(ge=-MAX_SQL_INTEGER, le=MAX_SQL_INTEGER)]


def get_db(request: Request) -> Generator[sqlite3.Connection, None, None]:
    conn = connect(request.app.state.db_path)
    # Stashed so app.py's template context processor can render over this same connection
    # instead of opening a second one per page (it runs inside the handler, while this is still
    # open). Cleared on the way out so nothing can reach a closed connection through it.
    request.state.db = conn
    try:
        yield conn
    finally:
        request.state.db = None
        conn.close()


def get_localizer(request: Request,
                   conn: sqlite3.Connection = Depends(get_db)) -> Localizer:
    localizer = load_localizer(conn)
    request.state.localizer = localizer
    return localizer


def _get_valid_session(request: Request, conn: sqlite3.Connection) -> dict | None:
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    session_id = (verify_signed_session_id(raw_cookie, request.app.state.session_secret)
                  if raw_cookie else None)
    session = get_session(conn, session_id) if session_id else None
    if session is None or session["expires_at"] <= datetime.now(timezone.utc).isoformat():
        request.state.is_owner = False
        request.state.csrf_token = None
        return None
    # Single choke point for "is this request from the authenticated Owner", stashed on
    # request.state so app.py's _localization_context can expose it to EVERY template (the
    # top-level Research nav link's owner-only visibility, ADR-0008) without any page needing
    # its own duplicate session check -- both require_admin_session and get_optional_session
    # below call this helper, so any route depending on either one populates it.
    request.state.is_owner = True
    request.state.csrf_token = session["csrf_token"]
    return session


def same_site_page(request: Request, header: str) -> str | None:
    """The path and query of the page a request came from, or None when `header` names no page on
    this site. The value is the client's own words, so another site's address is never used."""
    try:
        page = urlparse(request.headers.get(header, ""))
    except ValueError:
        return None
    if page.netloc and page.netloc != request.url.netloc:
        return None
    # A path of "//host" would lead off the site again as soon as it stood alone in a link.
    if not page.path.startswith("/") or page.path.startswith("//"):
        return None
    return f"{page.path}?{page.query}" if page.query else page.path


def _sign_in_required(
    request: Request, *, fallback: str, mark_reauth: bool = False
) -> HTTPException:
    """The answer to a request that needs a session: sign in, then return to the page it came
    from. For a form post or an htmx fragment that page is not the request's own URL, which may
    not even answer a GET. An htmx request gets 401 with HX-Redirect, because htmx would follow a
    303 itself and swap the sign-in page's missing fragment over the content on screen."""
    own_url = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
    is_htmx = request.headers.get("hx-request") == "true"
    is_read = request.method in ("GET", "HEAD")
    if is_htmx:
        target = same_site_page(request, "hx-current-url") or (own_url if is_read else fallback)
    elif is_read:
        target = own_url
    else:
        target = same_site_page(request, "referer") or fallback
    if mark_reauth:
        path, _, query = target.partition("?")
        params = {**dict(parse_qsl(query, keep_blank_values=True)), "reauth": "1"}
        target = f"{path}?{urlencode(params)}"
    login = f"/admin/login?{urlencode({'next': target})}"
    if is_htmx:
        return HTTPException(status_code=401, headers={"HX-Redirect": login})
    return HTTPException(status_code=303, headers={"Location": login})


def require_admin_session(request: Request,
                           conn: sqlite3.Connection = Depends(get_db)) -> dict:
    session = _get_valid_session(request, conn)
    if session is None:
        raise _sign_in_required(request, fallback="/admin/", mark_reauth=True)
    return session


def get_optional_session(request: Request,
                          conn: sqlite3.Connection = Depends(get_db)) -> dict | None:
    return _get_valid_session(request, conn)


def require_reader(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> None:
    """The gate on every reading page (ADR-0011). Open to anyone unless the Owner made reading
    private; then a signed-out browser is sent to sign in and brought back to the same page."""
    if not reading_is_private(conn) or _get_valid_session(request, conn) is not None:
        return
    raise _sign_in_required(request, fallback="/")


def verify_csrf(session: dict, csrf_token: str) -> None:
    # Compare as bytes: hmac.compare_digest raises TypeError on non-ASCII str input (see tokens.py).
    if not hmac.compare_digest(session["csrf_token"].encode(), csrf_token.encode()):
        raise HTTPException(status_code=403, detail="CSRF token mismatch")
