"""Local HomeAV account authentication: Argon2id passwords, JWT access tokens, rotating opaque refresh tokens."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Iterator
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])
_db_ready: set[str] = set()
bearer = HTTPBearer(auto_error=False)
password_hasher = PasswordHasher()
USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}$")
ACCESS_TTL_SECONDS = 15 * 60
REFRESH_TTL_SECONDS = 30 * 24 * 60 * 60
# A fixed dummy hash reduces username-enumeration timing differences on failed login.
DUMMY_HASH = password_hasher.hash("not-a-real-password-value")


def _secret() -> str:
    value = os.getenv("HOMEAV_AUTH_SECRET", "").strip()
    if len(value) < 32:
        if os.getenv("HOMEAV_ENV", "development").lower() == "production":
            raise RuntimeError("HOMEAV_AUTH_SECRET must be set to a random value of at least 32 characters")
        value = "development-only-change-this-secret-32bytes"
    return value


def _db_path() -> str:
    return os.getenv("HOMEAV_AUTH_DB_PATH", "/data/homeav-auth.sqlite3")


@contextmanager
def connection(*, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    path = _db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    if immediate:
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    else:
        conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if immediate:
            if conn.in_transaction:
                conn.execute("COMMIT")
        else:
            conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def registration_enabled() -> bool:
    """Public sign-up is on by default; set HOMEAV_ALLOW_REGISTRATION=false once your household has accounts."""
    return os.getenv("HOMEAV_ALLOW_REGISTRATION", "true").strip().lower() not in {"0", "false", "no", "off"}


def init_auth_db() -> None:
    path = _db_path()
    if path in _db_ready and path != ":memory:" and Path(path).exists():
        return
    with connection() as conn:
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("""
          CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            username_normalized TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at INTEGER NOT NULL
          )
        """)
        conn.execute("""
          CREATE TABLE IF NOT EXISTS refresh_tokens (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL
          )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS refresh_tokens_user_idx ON refresh_tokens(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS refresh_tokens_expires_idx ON refresh_tokens(expires_at)")
        import profiles  # local import: profiles imports this module
        profiles.migrate(conn)
    _db_ready.add(path)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        value = value.strip()
        if not USERNAME_RE.fullmatch(value):
            raise ValueError("Username must be 3–32 characters and use letters, numbers, dots, underscores or hyphens.")
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("Password must not begin or end with whitespace.")
        if not any(c.isalpha() for c in value) or not any(c.isdigit() for c in value):
            raise ValueError("Password must contain at least one letter and one number.")
        return value


class LoginCredentials(BaseModel):
    """Sign-in payload. Complexity rules apply only when an account is created, so accounts made
    under an older policy (and any future policy change) can always sign in."""
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("username")
    @classmethod
    def strip_username(cls, value: str) -> str:
        return value.strip()


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(min_length=32, max_length=256)


class UserProfile(BaseModel):
    id: str
    username: str
    # The viewing profile this session belongs to ("Who's watching?"). Older servers omit it.
    profile: dict[str, Any] | None = None


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = ACCESS_TTL_SECONDS
    user: UserProfile | None = None
    profile: dict[str, Any] | None = None


class AuthConfig(BaseModel):
    registration_enabled: bool


class RateLimiter:
    """Shared Redis fixed-window limiter in production; local fallback only in development."""
    def __init__(self) -> None:
        self._counts: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()
        self._redis = None
        url = os.getenv("HOMEAV_REDIS_URL", "").strip()
        if url:
            import redis
            self._redis = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
            self._redis.ping()
        elif os.getenv("HOMEAV_ENV", "development").lower() == "production":
            raise RuntimeError("HOMEAV_REDIS_URL is required in production for authentication rate limiting")

    def allow(self, key: str, limit: int, window: int) -> bool:
        now = int(time.time())
        bucket = now // window
        if self._redis is not None:
            redis_key = f"homeav:auth-rate:{key}:{bucket}"
            pipe = self._redis.pipeline()
            pipe.incr(redis_key)
            pipe.expire(redis_key, window + 2)
            count, _ = pipe.execute()
            return int(count) <= limit
        with self._lock:
            entry = self._counts.get(key)
            if entry is not None and entry[1] == bucket:
                count = entry[0] + 1
            else:
                count = 1
            self._counts[key] = (count, bucket, (bucket + 1) * window)
            # Keep the development-only dictionary bounded using wall-clock expiry so mixed windows never collide.
            if len(self._counts) > 10000:
                self._counts = {k: v for k, v in self._counts.items() if v[2] > now}
        return count <= limit


limiter: RateLimiter | None = None
_limiter_lock = threading.Lock()


def get_limiter() -> RateLimiter:
    global limiter
    if limiter is not None:
        return limiter
    with _limiter_lock:
        if limiter is None:
            limiter = RateLimiter()
        return limiter


# action -> (per-IP limit per 60 s, per-username limit per 300 s or None)
_RATE_LIMITS = {"login": (20, 10), "register": (8, 5), "refresh": (60, None), "pin": (30, 5)}


def enforce_rate_limit(request: Request, username: str, action: str) -> None:
    # Only trust the direct peer by default. Do not accept arbitrary X-Forwarded-For,
    # which clients can spoof; configure trusted proxy handling at the reverse proxy.
    host = request.client.host if request.client else "unknown"
    ip_key = hashlib.sha256(host.encode()).hexdigest()
    user_key = hashlib.sha256(username.casefold().encode()).hexdigest()
    ip_limit, user_limit = _RATE_LIMITS.get(action, (8, 5))
    try:
        rate = get_limiter()
        allowed = rate.allow(f"{action}:ip:{ip_key}", ip_limit, 60)
        if user_limit is not None:
            allowed = rate.allow(f"{action}:user:{user_key}", user_limit, 300) and allowed
    except Exception:
        if os.getenv("HOMEAV_ENV", "development").lower() == "production":
            raise HTTPException(503, "Authentication temporarily unavailable. Please try again shortly.")
        raise HTTPException(503, "Rate limiter unavailable.")
    if not allowed:
        raise HTTPException(429, "Too many authentication attempts. Please wait before trying again.",
                            headers={"Retry-After": "60"})


def issue_pair(user_id: str, username: str, profile_id: str | None = None) -> TokenPair:
    """New access/refresh pair bound to one viewing profile (the owner profile when none is given)."""
    import profiles
    profile = profiles.get_profile(user_id, profile_id) if profile_id else profiles.ensure_owner(user_id, username)
    if profile is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This profile no longer exists. Choose another profile.",
                            headers={"WWW-Authenticate": "Bearer"})
    now = datetime.now(timezone.utc)
    access = jwt.encode(
        {"sub": user_id, "username": username, "pid": profile.id, "iat": now,
         "exp": now + timedelta(seconds=ACCESS_TTL_SECONDS), "iss": "homeav"},
        _secret(), algorithm="HS256",
    )
    refresh = secrets.token_urlsafe(48)
    now_epoch = int(time.time())
    with connection() as conn:
        conn.execute("DELETE FROM refresh_tokens WHERE expires_at < ?", (now_epoch,))
        conn.execute("INSERT INTO refresh_tokens(token_hash,user_id,expires_at,created_at,profile_id) VALUES(?,?,?,?,?)",
                     (hashlib.sha256(refresh.encode()).hexdigest(), user_id,
                      now_epoch + REFRESH_TTL_SECONDS, now_epoch, profile.id))
    summary = profiles.ProfileOut.of(profile).model_dump()
    return TokenPair(access_token=access, refresh_token=refresh,
                     user=UserProfile(id=user_id, username=username, profile=summary), profile=summary)


_issue_pair = issue_pair  # earlier name, kept for callers and tests


def get_current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    # Use the same User shape as backend_downloads.py without coupling auth storage to the router.
    from backend_downloads import User
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = jwt.decode(credentials.credentials, _secret(), algorithms=["HS256"], issuer="homeav",
                            options={"require": ["exp", "iat", "sub", "iss"]})
        user_id = str(claims["sub"])
        profile_id = claims.get("pid")
        profile_id = str(profile_id) if profile_id else None
    except (jwt.PyJWTError, KeyError, TypeError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired access token",
                            headers={"WWW-Authenticate": "Bearer"})
    import profiles
    with connection() as conn:
        row = conn.execute("SELECT id, username FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Account no longer exists",
                                headers={"WWW-Authenticate": "Bearer"})
        if profile_id is None:
            prow = conn.execute("SELECT * FROM profiles WHERE user_id=? AND is_owner=1", (user_id,)).fetchone()
        else:
            prow = conn.execute("SELECT * FROM profiles WHERE id=? AND user_id=?", (profile_id, user_id)).fetchone()
    if prow is not None:
        profile = profiles.Profile.from_row(prow)
    elif profile_id is None:
        # Tokens issued before profiles existed have no `pid` and belong to the owner profile.
        profile = profiles.ensure_owner(user_id, row["username"])
    else:
        profile = None
    if profile is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This profile no longer exists. Choose another profile.",
                            headers={"WWW-Authenticate": "Bearer"})
    return User(id=user_id, profile=profile)


@router.get("/config", response_model=AuthConfig)
def auth_config():
    """Public, non-sensitive capabilities so clients can hide the sign-up option when it is disabled."""
    return AuthConfig(registration_enabled=registration_enabled())


@router.post("/register", response_model=TokenPair, status_code=201)
def register(payload: Credentials, request: Request):
    if not registration_enabled():
        raise HTTPException(403, "New account registration is disabled on this server.")
    init_auth_db()
    enforce_rate_limit(request, payload.username, "register")
    normalized = payload.username.casefold()
    user_id = secrets.token_urlsafe(18)
    encoded = password_hasher.hash(payload.password)
    try:
        with connection() as conn:
            conn.execute(
                "INSERT INTO users(id,username,username_normalized,password_hash,created_at) VALUES(?,?,?,?,?)",
                (user_id, payload.username, normalized, encoded, int(time.time())),
            )
    except sqlite3.IntegrityError:
        # Deliberately do not disclose whether a username already exists.
        raise HTTPException(409, "Unable to create account with those details. Try signing in or use another username.")
    return _issue_pair(user_id, payload.username)


@router.post("/login", response_model=TokenPair)
def login(payload: LoginCredentials, request: Request):
    init_auth_db()
    enforce_rate_limit(request, payload.username, "login")
    with connection() as conn:
        row = conn.execute("SELECT id,username,password_hash FROM users WHERE username_normalized=?",
                           (payload.username.casefold(),)).fetchone()
    stored_hash = row["password_hash"] if row else DUMMY_HASH
    valid = False
    try:
        valid = password_hasher.verify(stored_hash, payload.password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        valid = False
    if not row or not valid:
        raise HTTPException(401, "Invalid username or password",
                            headers={"WWW-Authenticate": "Bearer"})
    if password_hasher.check_needs_rehash(stored_hash):
        with connection() as conn:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                         (password_hasher.hash(payload.password), row["id"]))
    return _issue_pair(row["id"], row["username"])


@router.post("/refresh", response_model=TokenPair)
def refresh(payload: RefreshRequest, request: Request):
    init_auth_db()
    enforce_rate_limit(request, "refresh", "refresh")
    token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
    now = int(time.time())
    with connection(immediate=True) as conn:
        # Delete-and-check inside an IMMEDIATE transaction so concurrent requests cannot deadlock on lock upgrade.
        row = conn.execute(
            "SELECT r.user_id, r.expires_at, r.profile_id, u.username FROM refresh_tokens r "
            "JOIN users u ON u.id=r.user_id WHERE r.token_hash=?", (token_hash,),
        ).fetchone()
        claimed = conn.execute("DELETE FROM refresh_tokens WHERE token_hash=?", (token_hash,)).rowcount
    # Raise only after the transaction has committed, otherwise the cleanup delete is rolled back.
    if row is None or claimed != 1 or row["expires_at"] <= now:
        raise HTTPException(401, "Invalid or expired refresh token")
    # The refreshed session stays on the same profile; a deleted profile cannot be refreshed back to life.
    return issue_pair(row["user_id"], row["username"], row["profile_id"])


@router.post("/logout", status_code=204)
def logout(payload: RefreshRequest):
    init_auth_db()
    token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
    with connection() as conn:
        conn.execute("DELETE FROM refresh_tokens WHERE token_hash=?", (token_hash,))
    return None


@router.get("/me", response_model=UserProfile)
def me(user=Depends(get_current_user)):
    with connection() as conn:
        row = conn.execute("SELECT id,username FROM users WHERE id=?", (user.id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Account not found")
    import profiles
    active = getattr(user, "profile", None) or profiles.ensure_owner(row["id"], row["username"])
    return UserProfile(id=row["id"], username=row["username"], profile=profiles.ProfileOut.of(active).model_dump())
