import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, Request, Response
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import LoginSession, User

SESSION_COOKIE = "rt_session"
SESSION_LIFETIME = timedelta(days=30)
MAX_FAILED_ATTEMPTS = 5
LOCK_DURATION = timedelta(minutes=5)
MIN_PASSWORD_LENGTH = 10

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


class LoginLocked(Exception):
    """Too many failed attempts; login is blocked until `locked_until`."""

    def __init__(self, locked_until: datetime):
        super().__init__("Anmeldung vorübergehend gesperrt")
        self.locked_until = locked_until


class NotAuthenticated(Exception):
    pass


def utcnow() -> datetime:
    """Naive UTC; all timestamps in login_sessions / users use this form."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_password(pw: str) -> str:
    return _hasher.hash(pw)


def verify_password(hash: str, pw: str) -> bool:
    try:
        return _hasher.verify(hash, pw)
    except (VerificationError, InvalidHashError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db: Session, user: User, now: datetime) -> str:
    token = secrets.token_urlsafe(32)
    db.add(
        LoginSession(
            token_hash=_token_hash(token),
            user_id=user.id,
            expires_at=now + SESSION_LIFETIME,
        )
    )
    db.commit()
    return token


def login(db: Session, username: str, password: str, now: datetime) -> str | None:
    """Return a plaintext session token, None on bad credentials.

    Raises LoginLocked while the account is locked (also for correct passwords).
    """
    user = db.query(User).filter(User.username == username).one_or_none()
    if user is None:
        verify_password(_DUMMY_HASH, password)  # keep timing similar
        return None
    if user.locked_until is not None and now < user.locked_until:
        raise LoginLocked(user.locked_until)
    if not verify_password(user.password_hash, password):
        # Atomic increment in SQL: parallel failed attempts must each count once.
        attempts = db.execute(
            update(User)
            .where(User.id == user.id)
            .values(failed_attempts=User.failed_attempts + 1)
            .returning(User.failed_attempts)
        ).scalar_one()
        if attempts >= MAX_FAILED_ATTEMPTS:
            db.execute(
                update(User)
                .where(User.id == user.id)
                .values(locked_until=now + LOCK_DURATION, failed_attempts=0)
            )
        db.commit()
        return None
    # Password was right: re-check the lock against the DB (a parallel request
    # may have locked the account while argon2 was running).
    db.refresh(user)
    if user.locked_until is not None and now < user.locked_until:
        raise LoginLocked(user.locked_until)
    db.execute(update(User).where(User.id == user.id).values(failed_attempts=0, locked_until=None))
    db.commit()
    return create_session(db, user, now)


def get_session_user(db: Session, token: str | None, now: datetime) -> User | None:
    if not token:
        return None
    session = (
        db.query(LoginSession).filter(LoginSession.token_hash == _token_hash(token)).one_or_none()
    )
    if session is None:
        return None
    if session.expires_at <= now:
        db.delete(session)
        db.commit()
        return None
    return db.get(User, session.user_id)


def end_session(db: Session, token: str | None) -> None:
    if token:
        db.query(LoginSession).filter(LoginSession.token_hash == _token_hash(token)).delete()
        db.commit()


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_session_user(db, request.cookies.get(SESSION_COOKIE), utcnow())
    if user is None:
        raise NotAuthenticated()
    request.state.user = user
    return user
