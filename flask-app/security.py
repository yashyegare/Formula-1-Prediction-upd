"""
Security helpers: shared origin allowlist + CSRF protection.

Why Origin verification instead of CSRF tokens:
The frontends live on other origins (Vercel) and talk to this API with
credentials: "include" over SameSite=None cookies. A classic token would
require a token-issuance flow on every client. Origin checking is the
OWASP-recommended alternative for this setup ("Verifying Origin with
Standard Headers"): browsers always attach Origin to cross-origin POSTs
and cannot be scripted to forge it.

Scope: only requests that carry ambient credentials (the Flask session or
the flask-login remember_token cookie) are subject to the check — those are
the only requests CSRF can abuse. Cookie-less clients (curl, scripts,
health checks) are unaffected, and so are unauthenticated endpoints.
"""

import os
import re
import secrets

from flask import jsonify, request

# Dev origins are allowed everywhere except production; production frontends
# are appended from the CORS_ORIGINS env var (comma-separated). This is the
# single source of truth shared by the CORS configuration and the CSRF check.
_DEFAULT_DEV_ORIGINS = [
    "http://localhost:3000",   # Next.js dev
    "http://localhost:5173",   # Astro dev
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
]


def is_production() -> bool:
    """True on a deployed backend.

    APP_ENV=production is the explicit switch; Cloud Run (K_SERVICE) and
    Render (RENDER) are also recognised so an existing deployment can't
    silently run with development defaults.
    """
    return (
        os.environ.get("APP_ENV", "").strip().lower() == "production"
        or bool(os.environ.get("K_SERVICE"))
        or bool(os.environ.get("RENDER"))
    )


def get_secret_key() -> str:
    """The session-signing key.

    Production must set SECRET_KEY: a per-process random fallback logs users
    out on every restart and, with several gunicorn workers or Cloud Run
    instances, makes a session valid on one worker and invalid on the next.
    """
    key = os.environ.get("SECRET_KEY", "").strip()
    if key:
        return key
    if is_production():
        raise RuntimeError("SECRET_KEY must be set in production")
    return secrets.token_hex(32)


def get_allowed_origins() -> list:
    # A localhost page must not be able to make credentialed requests to the
    # production API (anyone can serve one), so dev origins stay dev-only.
    origins = [] if is_production() else list(_DEFAULT_DEV_ORIGINS)
    extra = os.environ.get("CORS_ORIGINS", "")
    if extra:
        origins.extend(o.strip() for o in extra.split(",") if o.strip())
    return origins


_REFERER_ORIGIN_RE = re.compile(r"^(https?://[^/]+)")


def register_csrf_protection(app):
    """Block state-changing browser requests whose Origin is not allowlisted."""

    @app.before_request
    def _csrf_verify_origin():
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None

        # No ambient credentials → nothing for CSRF to hijack.
        cookie_names = {app.config.get("SESSION_COOKIE_NAME", "session"), "remember_token"}
        if not (cookie_names & set(request.cookies.keys())):
            return None

        origin = request.headers.get("Origin", "")
        if not origin:
            # Fallback for older browsers: derive origin from Referer.
            match = _REFERER_ORIGIN_RE.match(request.headers.get("Referer", ""))
            origin = match.group(1) if match else ""

        if not origin:
            # Browsers always send Origin on cross-origin POSTs, so a request
            # without one is a non-browser client (curl, server-to-server).
            # It could not be tricked into carrying a forged form post.
            return None

        if origin not in get_allowed_origins():
            return jsonify({"error": "Cross-origin request blocked"}), 403

        return None


def register_security_headers(app):
    """Baseline security headers on every response.

    The API serves JSON only, so a conservative set covers it:
      - Strict-Transport-Security: force HTTPS for returning visitors
        (Render terminates TLS; this protects end-user agents).
      - X-Content-Type-Options: never MIME-sniff API responses.
      - X-Frame-Options: the API has no reason to be framed anywhere.
      - Referrer-Policy: never leak full URLs (e.g. reset tokens in
        query strings) via the Referer header.
    """

    @app.after_request
    def _set_security_headers(response):
        h = response.headers
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response
