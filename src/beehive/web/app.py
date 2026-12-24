from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from beehive.db.connection import connect, init_schema
from beehive.db.reading_actions import ReadingAction, get_reading_action
from beehive.db.research_sessions import count_unread_completed_research_sessions
from beehive.db.tracker_watches import count_failed_tracker_reminders
from beehive.localization import load_localizer
from beehive.web import admin, public, research
from beehive.web.client_ip import parse_trusted_proxies
from beehive.web.deps import same_site_page
from beehive.web.formatting import format_count, short_time_label
from beehive.web.images import image_srcset, sized_image_url
from beehive.web.readiness import check_readiness
from beehive.web.shell import chosen_theme

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_LOGGER = logging.getLogger(__name__)

_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
        "script-src 'self'; frame-ancestors 'none'")
# `deploy/README.md` tells the operator to generate this with `openssl rand -hex 32` (64 chars),
# so 32 is a floor well under any legitimate value.
MIN_SESSION_SECRET_LENGTH = 32


class InsecureSessionSecretError(RuntimeError):
    """`SESSION_SECRET` is missing or too short to sign a session cookie with.

    Raised at startup rather than tolerated, because the failure is otherwise silent and total:
    `sign_session_id` HMACs with whatever it is given, so an empty secret means anybody can mint
    `<any-session-id>.<hmac-with-empty-key>` and `require_admin_session` accepts it. The app came
    up looking healthy, served `/admin/*` to the world, and nothing in the logs said why.
    """


def _resolve_session_secret(explicit: str | None) -> str:
    secret = explicit if explicit is not None else os.environ.get("SESSION_SECRET", "")
    if len(secret.strip()) < MIN_SESSION_SECRET_LENGTH:
        raise InsecureSessionSecretError(
            f"SESSION_SECRET must be at least {MIN_SESSION_SECRET_LENGTH} characters; "
            "generate one with `openssl rand -hex 32` (see deploy/README.md)")
    return secret


def _static_asset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(_STATIC_DIR.iterdir()):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@pass_context
def _short_time_filter(context, value: str | None) -> str:
    """`{{ iso|short_time }}`: "Today 14:21" or "2026-10-02 10:02", in the host time zone."""
    if not value:
        return ""
    return short_time_label(value, datetime.now(timezone.utc), context["localizer"])


def _public_origin(request: Request) -> str:
    """The site's origin as a visitor sees it, for absolute URLs in share metadata. The proxy in
    front terminates TLS, so its X-Forwarded-Proto gives the scheme; only http or https is taken,
    and a spoofed value only changes the sender's own response, which is never cached."""
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = forwarded if forwarded in {"http", "https"} else request.url.scheme
    return f"{scheme}://{request.url.netloc}"


def _localization_context(request: Request) -> dict:
    """Exposes t()/localizer/locale to every template via Jinja2Templates' context_processors.
    Matched routes populate request.state.localizer through the get_localizer dependency (over
    the same cached get_db connection, see deps.py); the custom 404 handler below never runs
    normal dependencies, so it loads the Localizer itself before rendering.

    is_owner mirrors request.state.is_owner, stashed by deps.py's _get_valid_session on every
    request that depends on require_admin_session or get_optional_session (every page in the
    app except the unmatched-route 404 handler, which never runs dependencies at all -- hence
    the getattr default of False there). The navigation is gated on this single flag, so
    the Owner's links never appear for an anonymous visitor on any page."""
    localizer = request.state.localizer
    is_owner = getattr(request.state, "is_owner", False)
    research_unread_count = 0
    watch_failure_count = 0
    reading_action = None
    if is_owner:
        with _request_db(request) as conn:
            research_unread_count = count_unread_completed_research_sessions(conn)
            watch_failure_count = count_failed_tracker_reminders(conn)
            action_token = getattr(request.state, "reading_action_token", None) or request.query_params.get("reading_action")
            reading_action = get_reading_action(conn, action_token, datetime.now(timezone.utc))
            result = request.query_params.get("reading_result")
            if reading_action is None and result in {"restored", "unavailable"}:
                reading_action = ReadingAction("", result, False)
    return {
        "t": localizer.text, "localizer": localizer, "locale": localizer.code,
        "is_owner": is_owner,
        "global_csrf_token": getattr(request.state, "csrf_token", None),
        "research_unread_count": research_unread_count,
        "watch_failure_count": watch_failure_count,
        "reading_action": reading_action,
        "public_origin": _public_origin(request),
        "theme": chosen_theme(request),
    }


@contextmanager
def _request_db(request: Request) -> Iterator[sqlite3.Connection]:
    """The request's existing connection, or a short-lived one when there is none.

    Rendering happens inside the route handler, so get_db's connection (deps.py stashes it on
    request.state) is still open and can be reused. Opening a second one per render meant every
    owner page paid an extra sqlite3.connect plus the WAL/foreign-key PRAGMAs just to read one
    integer. The fallback matters for the error handlers, which render without ever running a
    dependency."""
    existing = getattr(request.state, "db", None)
    if existing is not None:
        yield existing
        return
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _apply_security_headers(request: Request, response: Response) -> Response:
    response.headers["Content-Security-Policy"] = _CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "private, no-store"
        vary = response.headers.get("Vary")
        if not vary:
            response.headers["Vary"] = "Cookie"
        elif "cookie" not in {value.strip().lower() for value in vary.split(",")}:
            response.headers["Vary"] = f"{vary}, Cookie"
    return response


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """App-wide, not admin-only: a same-origin XSS on the *public* Dashboard/drill-down could
    otherwise pivot into stealing the *admin* session cookie now that one exists (Slice 3).

    This covers every response the routing layer produces, including the 403/404/422 handlers --
    but NOT an unhandled exception. Starlette serves those from ServerErrorMiddleware, which wraps
    the whole middleware stack from the outside, so a 500 response never travels back through
    here. The 500 handler therefore calls _apply_security_headers itself."""

    async def dispatch(self, request: Request, call_next) -> Response:
        return _apply_security_headers(request, await call_next(request))


def create_app(db_path: str, session_secret: str | None = None) -> FastAPI:
    conn = connect(db_path)
    try:
        init_schema(conn)
    finally:
        conn.close()

    app_version = package_version("beehive")
    # No schema pages: they would list every admin route to anyone, private reading or not, and the
    # CSP blocks the scripts they need anyway.
    app = FastAPI(version=app_version, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_SecurityHeadersMiddleware)
    app.state.db_path = db_path
    app.state.session_secret = _resolve_session_secret(session_secret)
    app.state.trusted_proxies = parse_trusted_proxies(os.environ.get("TRUSTED_PROXY_IPS"))
    app.state.trust_cloudflare = os.environ.get("TRUST_CLOUDFLARE_HEADERS", "").strip() == "1"
    app.state.templates = Jinja2Templates(
        directory=str(_TEMPLATES_DIR),
        context_processors=[_localization_context],
    )
    revision = os.environ.get("BEEHIVE_REVISION", "").strip() or "dev"
    app.state.templates.env.globals.update(
        asset_version=_static_asset_version(),
        build_revision=revision,
        app_version=app_version,
    )
    app.state.templates.env.filters["count"] = format_count
    app.state.templates.env.filters["short_time"] = _short_time_filter
    app.state.templates.env.filters["sized"] = sized_image_url
    app.state.templates.env.filters["srcset"] = image_srcset
    # The slim container image has no /etc/mime.types, and Python alone does not know .woff2, so
    # the admin's self-hosted font would go out as application/octet-stream.
    mimetypes.add_type("font/woff2", ".woff2")
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> Response:
        """Can this process serve a request right now? Asked over loopback by the dashboard
        control plane, which decides from this one call whether a resume worked.

        Owner-only surfaces are gated by the admin session (deps.py); this route is not, so it
        carries nothing a visitor could not already learn by watching the port answer at all --
        a status word and a fixed reason code. The reason exists so "the volume is not mounted"
        and "the file is there but unreadable" are distinguishable without a shell on the host.

        Reads `app.state.db_path` per call rather than closing over it, so the path stays a
        single source of truth with the rest of the app.
        """
        result = check_readiness(app.state.db_path)
        return JSONResponse(result.body(), status_code=result.status_code)

    def _load_request_localizer(request: Request) -> None:
        if hasattr(request.state, "localizer"):
            return
        with _request_db(request) as request_conn:
            request.state.localizer = load_localizer(request_conn)

    def _wants_html(request: Request) -> bool:
        return (
            "text/html" in request.headers.get("accept", "").lower()
            or request.headers.get("HX-Request") == "true"
        )

    def _error_page(
        request: Request,
        *,
        status_code: int,
        title_key: str,
        message_key: str,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        _load_request_localizer(request)
        return app.state.templates.TemplateResponse(
            request,
            "error.html",
            {
                "status_code": status_code,
                "error_title": request.state.localizer.text(title_key),
                "error_message": request.state.localizer.text(message_key),
                "back_url": same_site_page(request, "referer"),
            },
            status_code=status_code,
            headers=headers,
        )

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> Response:
        if isinstance(exc, StarletteHTTPException) and exc.detail != "Not Found":
            if _wants_html(request):
                return _error_page(
                    request,
                    status_code=404,
                    title_key="web.error.not_found_title",
                    message_key="web.error.not_found_message",
                )
            return JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        # Unmatched routes never run get_localizer (no route means no dependencies), so the
        # context processor above would find nothing on request.state -- load it directly here.
        _load_request_localizer(request)
        return app.state.templates.TemplateResponse(
            request,
            "not_found.html",
            status_code=404,
        )

    @app.exception_handler(403)
    async def forbidden(request: Request, exc: Exception) -> Response:
        if not _wants_html(request) and isinstance(exc, StarletteHTTPException):
            return JSONResponse(
                {"detail": exc.detail},
                status_code=403,
                headers=exc.headers,
            )
        return _error_page(
            request,
            status_code=403,
            title_key="web.error.forbidden_title",
            message_key="web.error.forbidden_message",
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        """Every other refusal (a conflict, a wrong method): a page with a way back for a browser.
        Redirects, and htmx's HX-Redirect, carry their answer in the headers instead."""
        moves_the_browser = exc.status_code < 400 or "HX-Redirect" in (exc.headers or {})
        if moves_the_browser or not _wants_html(request):
            return await http_exception_handler(request, exc)
        return _error_page(
            request,
            status_code=exc.status_code,
            title_key="web.error.refused_title",
            message_key="web.error.refused_message",
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        if not _wants_html(request):
            # Without the submitted values: an uploaded file is not JSON, and a password sent to
            # the wrong field should not be echoed.
            detail = [
                {key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()
            ]
            return JSONResponse({"detail": detail}, status_code=422)
        return _error_page(
            request,
            status_code=422,
            title_key="web.error.invalid_request_title",
            message_key="web.error.invalid_request_message",
        )

    @app.exception_handler(500)
    async def internal_error(request: Request, exc: Exception) -> Response:
        _LOGGER.error(
            "Unhandled web request error",
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        # Starlette serves this from ServerErrorMiddleware, outside _SecurityHeadersMiddleware,
        # so the response has to pick up the headers here or it ships with none at all -- no CSP,
        # no nosniff, and no `Cache-Control: private, no-store` on an HTML page that a shared
        # cache would then be free to store.
        if not _wants_html(request):
            return _apply_security_headers(
                request,
                JSONResponse({"detail": "Internal server error"}, status_code=500),
            )
        return _apply_security_headers(
            request,
            _error_page(
                request,
                status_code=500,
                title_key="web.error.internal_title",
                message_key="web.error.internal_message",
            ),
        )

    app.include_router(public.router)
    app.include_router(admin.router)
    app.include_router(research.router)
    return app
