import base64
import hashlib
import re
import secrets

from fastapi import HTTPException, Request

CSRF_COOKIE = "rt_csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def is_valid_token(value: str | None) -> bool:
    return bool(value) and _TOKEN_RE.fullmatch(value) is not None


def session_csrf_token(session_token: str) -> str:
    """CSRF token derived from the (secret) session token; changes per session."""
    digest = hashlib.sha256(b"csrf:" + session_token.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def verify_csrf(request: Request) -> None:
    """Check the submitted token (header or form field) on unsafe methods.

    Authenticated requests must carry the session-derived token. Only
    pre-session forms (/setup, /login) use the double-submit cookie.
    """
    if request.method not in _UNSAFE_METHODS:
        return
    if getattr(request.state, "csrf_session_bound", False):
        expected = request.state.csrf_token
    else:
        expected = request.cookies.get(CSRF_COOKIE)
    submitted = request.headers.get(CSRF_HEADER)
    if not submitted:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get(CSRF_FIELD)
            submitted = value if isinstance(value, str) else None
    if (
        not is_valid_token(expected)
        or not submitted
        or not secrets.compare_digest(expected.encode(), submitted.encode())
    ):
        raise HTTPException(status_code=403, detail="CSRF-Prüfung fehlgeschlagen")
