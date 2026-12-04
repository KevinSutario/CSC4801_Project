"""Security spine. Owned by T02 (frozen afterwards).

Installs the per-request user loader, CSRF protection and security headers, and
provides the login_required / role_required decorators, the safe-redirect check
and the in-memory login rate limiter. See docs/plan/04-AUTH-SECURITY.md.
"""

import functools
import hashlib
import hmac
import secrets
import time
from threading import RLock

from flask import (
    Flask,
    abort,
    current_app,
    g,
    redirect,
    request,
    session,
    url_for,
)

from .db import get_db, transaction
from .email_identity import email_identity

# ---- Security headers (docs/plan/04-AUTH-SECURITY.md, exact list) -----------
_CSP = (
    "default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; img-src 'self' data:; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": _CSP,
}

# POST-like methods that must carry a valid CSRF token.
_CSRF_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Rate limit: 5 failures within the window blocks for the window from the last one.
_MAX_FAILURES = 5
_WINDOW_SECONDS = 600

def _login_target() -> str:
    if not request.query_string:
        return request.path
    return f"{request.path}?{request.query_string.decode('latin-1')}"


def login_required(view):
    """Require a signed-in user. GET redirects to sign-in; other methods 401."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            if request.method == "GET":
                return redirect(url_for("auth.login", next=_login_target()))
            abort(401)
        return view(*args, **kwargs)

    wrapped.requires_login = True
    return wrapped


def role_required(role: str):
    """Require a signed-in user with the given role ('candidate' | 'employer')."""

    def decorator(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if g.get("user") is None:
                if request.method == "GET":
                    return redirect(url_for("auth.login", next=_login_target()))
                abort(401)
            if g.user["role"] != role:
                abort(403)
            return view(*args, **kwargs)

        wrapped.requires_login = True
        return wrapped

    return decorator


# ---- Login rate limiter -----------------------------------------------------
# Stored per app at app.extensions["login_limiter"], so each test app is fresh.


def _limiter() -> dict[str, list[float]]:
    return current_app.extensions["login_limiter"]


def login_key(email: str, ip: str) -> str:
    """Normalise an email+ip into a single limiter key."""
    identifier = email_identity(email) or email.strip().lower()
    return f"{identifier}|{ip}"


def _recent_failures(key: str) -> list[float]:
    """Failure timestamps for this key within the window (prunes old ones)."""
    now = time.monotonic()
    kept = [t for t in _limiter().get(key, []) if now - t < _WINDOW_SECONDS]
    if kept:
        _limiter()[key] = kept
    else:
        _limiter().pop(key, None)
    return kept


def is_login_blocked(key: str) -> bool:
    """True once there are at least 5 failures inside the window."""
    with current_app.extensions["login_limiter_lock"]:
        return len(_recent_failures(key)) >= _MAX_FAILURES


def record_failed_login(key: str) -> None:
    """Record one failed attempt at the current time."""
    with current_app.extensions["login_limiter_lock"]:
        _limiter().setdefault(key, []).append(time.monotonic())


def reset_login_failures(key: str) -> None:
    """Clear the failure history for a key (call after a successful sign-in)."""
    with current_app.extensions["login_limiter_lock"]:
        _limiter().pop(key, None)


def reserve_login_attempt(keys: tuple[str, str]) -> bool:
    """Reserve one password verification for both limiter keys."""
    state = current_app.extensions
    with state["login_limiter_lock"]:
        pending = state["login_attempts_pending"]
        if any(len(_recent_failures(key)) + pending.get(key, 0) >= _MAX_FAILURES
               for key in keys):
            return False
        for key in keys:
            pending[key] = pending.get(key, 0) + 1
        return True


def finish_login_attempt(keys: tuple[str, str], succeeded: bool | None) -> None:
    """Release the reservation and record a result, if verification finished."""
    state = current_app.extensions
    with state["login_limiter_lock"]:
        pending = state["login_attempts_pending"]
        for key in keys:
            pending[key] -= 1
            if not pending[key]:
                del pending[key]
        if succeeded is False:
            for key in keys:
                record_failed_login(key)
        elif succeeded:
            reset_login_failures(keys[0])


def init_app(app: Flask) -> None:
    """Register hooks, Jinja globals and the per-app login limiter."""
    app.extensions["login_limiter"] = {}
    app.extensions["login_limiter_lock"] = RLock()
    app.extensions["login_attempts_pending"] = {}

    app.before_request(load_user)
    app.before_request(csrf_protect)
    app.after_request(add_security_headers)

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.context_processor
    def inject_current_user() -> dict:
        return {"current_user": g.get("user")}


def _login_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_login_session(user_id: int) -> str:
    """Return a new login token and persist only its digest and expiry."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + int(current_app.permanent_session_lifetime.total_seconds())
    conn = get_db()
    with transaction(conn):
        conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (_login_token_hash(token), user_id, expires_at),
        )
    return token


def revoke_login_session() -> None:
    """Remove the current browser's login token from the server."""
    token = session.get("login_token")
    if isinstance(token, str):
        conn = get_db()
        with transaction(conn):
            conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?", (_login_token_hash(token),)
            )


def load_user() -> None:
    """Load the user for a live login token, clearing expired or revoked sessions."""
    g.user = None
    user_id = session.get("user_id")
    if user_id is None:
        return
    token = session.get("login_token")
    row = None
    if isinstance(token, str):
        row = get_db().execute(
            "SELECT u.id, u.email, u.role, u.display_name"
            " FROM auth_sessions AS s JOIN users AS u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND s.user_id = ? AND s.expires_at > ?",
            (_login_token_hash(token), user_id, int(time.time())),
        ).fetchone()
    if row is None:
        session.clear()
        return
    g.user = dict(row)


def csrf_token() -> str:
    """Return the session CSRF token, creating it on first use."""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def rotate_csrf() -> None:
    """Replace the CSRF token (call right after a successful sign-in)."""
    session["csrf"] = secrets.token_urlsafe(32)


def csrf_protect() -> None:
    """before_request: reject an unsafe-method request with a bad CSRF token."""
    if request.method in _CSRF_METHODS:
        view = current_app.view_functions.get(request.endpoint)
        if g.get("user") is None and getattr(view, "requires_login", False):
            abort(401)
        sent = request.form.get("csrf_token") or ""
        expected = session.get("csrf") or ""
        if (
            not isinstance(expected, str) or not expected or not expected.isascii()
            or not sent.isascii() or not hmac.compare_digest(sent, expected)
        ):
            abort(403)


def add_security_headers(response):
    """after_request: attach the fixed security headers to every response."""
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


def is_safe_next(target: str | None) -> bool:
    """True for a local path without backslashes or ASCII control characters."""
    if not target or not isinstance(target, str):
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    if "\\" in target:
        return False
    return all(ord(character) >= 32 and ord(character) != 127 for character in target)
