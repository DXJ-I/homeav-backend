"""Viewing profiles inside one HomeAV account ("Who's watching?").

Every account has an *owner* profile (created automatically, named after the account) and up to
``HOMEAV_MAX_PROFILES`` profiles in total. A profile can be a **kids** profile with a maturity limit,
and any profile can be locked with a four-digit PIN.

Access tokens carry the active profile (``pid`` claim) and refresh tokens remember it, so the
profile's limits are enforced by the server on every request. Switching profile issues a new token
pair; a PIN-locked profile can only be entered with its PIN.

Management rules:
- Only the owner profile can create, delete or change the limits of profiles.
- Any non-kids profile can rename itself and change its own avatar, colour and PIN.
- Kids profiles cannot change anything, so a child cannot lift their own limits.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass

from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

import auth
from content_policy import MATURITY_LABELS, MATURITY_LEVELS, maturity_key

router = APIRouter(prefix="/api/v1/profiles", tags=["profiles"])

AVATARS = (
    "person", "star", "heart", "bolt", "leaf", "flame", "moon", "sun", "music", "game", "rocket",
    "crown", "sparkles", "cat", "dog", "bird", "fish", "hare", "tortoise", "car", "ball",
)
COLORS = ("burgundy", "rose", "coral", "amber", "lime", "emerald", "teal", "sky", "indigo", "violet", "slate")
PIN_RE = re.compile(r"^\d{4}$")
NAME_MAX = 24


def max_profiles() -> int:
    try:
        return max(1, min(12, int(os.getenv("HOMEAV_MAX_PROFILES", "6"))))
    except ValueError:
        return 6


@dataclass(frozen=True)
class Profile:
    id: str
    user_id: str
    name: str
    avatar: str
    color: str
    is_owner: bool
    is_kids: bool
    max_age: int | None
    allow_unrated: bool
    allow_music: bool
    allow_requests: bool
    has_pin: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Profile:
        return cls(
            id=row["id"], user_id=row["user_id"], name=row["name"], avatar=row["avatar"], color=row["color"],
            is_owner=bool(row["is_owner"]), is_kids=bool(row["is_kids"]),
            max_age=row["max_age"] if row["max_age"] is not None else None,
            allow_unrated=bool(row["allow_unrated"]), allow_music=bool(row["allow_music"]),
            allow_requests=bool(row["allow_requests"]), has_pin=bool(row["pin_hash"]),
        )


class ProfileOut(BaseModel):
    id: str
    name: str
    avatar: str
    color: str
    is_owner: bool
    is_kids: bool
    has_pin: bool
    maturity: str
    maturity_label: str
    max_age: int | None
    allow_unrated: bool
    allow_music: bool
    allow_requests: bool

    @classmethod
    def of(cls, p: Profile) -> ProfileOut:
        key = maturity_key(p.max_age)
        return cls(id=p.id, name=p.name, avatar=p.avatar, color=p.color, is_owner=p.is_owner, is_kids=p.is_kids,
                   has_pin=p.has_pin, maturity=key, maturity_label=MATURITY_LABELS[key], max_age=p.max_age,
                   allow_unrated=p.allow_unrated, allow_music=p.allow_music, allow_requests=p.allow_requests)


class ProfilesResponse(BaseModel):
    profiles: list[ProfileOut]
    active_profile_id: str
    can_manage: bool
    max_profiles: int


def _clean_name(value: str) -> str:
    value = re.sub(r"\s+", " ", "".join(ch for ch in value if ch.isprintable())).strip()
    if not value:
        raise ValueError("Enter a profile name.")
    if len(value) > NAME_MAX:
        raise ValueError(f"Profile names can be up to {NAME_MAX} characters.")
    return value


class _ProfileFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    avatar: str | None = None
    color: str | None = None
    maturity: str | None = None
    allow_unrated: bool | None = None
    allow_music: bool | None = None
    allow_requests: bool | None = None
    pin: str | None = Field(default=None, description="Four digits; sets or replaces the profile PIN")

    @field_validator("avatar")
    @classmethod
    def _avatar(cls, v):
        if v is not None and v not in AVATARS:
            raise ValueError("Unknown avatar.")
        return v

    @field_validator("color")
    @classmethod
    def _color(cls, v):
        if v is not None and v not in COLORS:
            raise ValueError("Unknown colour.")
        return v

    @field_validator("maturity")
    @classmethod
    def _maturity(cls, v):
        if v is not None and v not in MATURITY_LEVELS:
            raise ValueError("Unknown maturity level.")
        return v

    @field_validator("pin")
    @classmethod
    def _pin(cls, v):
        if v is not None and not PIN_RE.fullmatch(v):
            raise ValueError("A PIN is exactly four digits.")
        return v


class ProfileCreate(_ProfileFields):
    name: str = Field(min_length=1, max_length=64)
    is_kids: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return _clean_name(v)


class ProfileUpdate(_ProfileFields):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    is_kids: bool | None = None
    remove_pin: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return _clean_name(v) if v is not None else v


class SelectProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pin: str | None = Field(default=None, max_length=8)
    # The session being replaced; revoked so switching never leaves a second live session behind.
    refresh_token: str | None = Field(default=None, min_length=32, max_length=256)


# ---------------------------------------------------------------- storage

def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema setup, called from ``auth.init_auth_db``."""
    conn.execute("""
      CREATE TABLE IF NOT EXISTS profiles (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        avatar TEXT NOT NULL DEFAULT 'person',
        color TEXT NOT NULL DEFAULT 'burgundy',
        is_owner INTEGER NOT NULL DEFAULT 0,
        is_kids INTEGER NOT NULL DEFAULT 0,
        max_age INTEGER,
        allow_unrated INTEGER NOT NULL DEFAULT 1,
        allow_music INTEGER NOT NULL DEFAULT 1,
        allow_requests INTEGER NOT NULL DEFAULT 1,
        pin_hash TEXT,
        position INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
      )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS profiles_user_idx ON profiles(user_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS profiles_owner_idx ON profiles(user_id) WHERE is_owner=1")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(refresh_tokens)").fetchall()}
    if "profile_id" not in columns:
        conn.execute("ALTER TABLE refresh_tokens ADD COLUMN profile_id TEXT")


def _row(conn: sqlite3.Connection, user_id: str, profile_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM profiles WHERE id=? AND user_id=?", (profile_id, user_id)).fetchone()


def ensure_owner(user_id: str, username: str | None = None) -> Profile:
    """The account's owner profile, created on first use (accounts made before profiles existed)."""
    with auth.connection() as conn:
        row = conn.execute("SELECT * FROM profiles WHERE user_id=? AND is_owner=1", (user_id,)).fetchone()
        if row is None:
            if username is None:
                found = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
                username = found["username"] if found else "Me"
            try:
                name = _clean_name((username or "")[:NAME_MAX])
            except ValueError:
                name = "Me"
            try:
                conn.execute(
                    "INSERT INTO profiles(id,user_id,name,is_owner,position,created_at) VALUES(?,?,?,?,?,?)",
                    (secrets.token_urlsafe(12), user_id, name, 1, 0, int(time.time())))
            except sqlite3.IntegrityError:
                pass  # created concurrently
            row = conn.execute("SELECT * FROM profiles WHERE user_id=? AND is_owner=1", (user_id,)).fetchone()
    return Profile.from_row(row)


def get_profile(user_id: str, profile_id: str | None) -> Profile | None:
    """The profile a token names, or the owner when the token predates profiles (no ``pid``)."""
    if not profile_id:
        return ensure_owner(user_id)
    with auth.connection() as conn:
        row = _row(conn, user_id, profile_id)
    return Profile.from_row(row) if row else None


def list_profiles(user_id: str) -> list[Profile]:
    ensure_owner(user_id)
    with auth.connection() as conn:
        rows = conn.execute("SELECT * FROM profiles WHERE user_id=? ORDER BY is_owner DESC, position, created_at",
                            (user_id,)).fetchall()
    return [Profile.from_row(r) for r in rows]


def _pin_hash(pin: str) -> str:
    return auth.password_hasher.hash(pin)


def _verify_pin(stored: str, pin: str | None) -> bool:
    if not pin:
        return False
    try:
        return auth.password_hasher.verify(stored, pin)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def _limits(is_kids: bool, maturity: str | None, current_max_age: int | None = None) -> int | None:
    if maturity is not None:
        return MATURITY_LEVELS[maturity]
    if is_kids:
        return current_max_age if current_max_age is not None else MATURITY_LEVELS["older_kids"]
    return current_max_age


# ---------------------------------------------------------------- routes

def _active(user) -> Profile:
    profile = getattr(user, "profile", None)
    if profile is None:
        profile = ensure_owner(user.id)
    return profile


def _require_owner(user) -> Profile:
    active = _active(user)
    if not active.is_owner:
        raise HTTPException(403, "Only the account owner's profile can manage profiles.")
    return active


def _response(user) -> ProfilesResponse:
    active = _active(user)
    return ProfilesResponse(profiles=[ProfileOut.of(p) for p in list_profiles(user.id)],
                            active_profile_id=active.id, can_manage=active.is_owner, max_profiles=max_profiles())


@router.get("", response_model=ProfilesResponse)
def get_profiles(user=Depends(auth.get_current_user)):
    return _response(user)


@router.get("/current", response_model=ProfileOut)
def current_profile(user=Depends(auth.get_current_user)):
    return ProfileOut.of(_active(user))


@router.post("", response_model=ProfileOut, status_code=201)
def create_profile(payload: ProfileCreate, user=Depends(auth.get_current_user)):
    _require_owner(user)
    is_kids = payload.is_kids
    max_age = _limits(is_kids, payload.maturity)
    # Kids profiles default to the safe choices; adults default to everything.
    allow_unrated = payload.allow_unrated if payload.allow_unrated is not None else not is_kids
    allow_music = payload.allow_music if payload.allow_music is not None else True
    allow_requests = payload.allow_requests if payload.allow_requests is not None else not is_kids
    profile_id = secrets.token_urlsafe(12)
    pin_hash = _pin_hash(payload.pin) if payload.pin else None
    with auth.connection(immediate=True) as conn:
        rows = conn.execute(
            "SELECT name FROM profiles WHERE user_id=? ORDER BY position ASC, created_at ASC",
            (user.id,),
        ).fetchall()
        if len(rows) >= max_profiles():
            raise HTTPException(409, f"This account already has the maximum of {max_profiles()} profiles.")
        if any(r["name"].casefold() == payload.name.casefold() for r in rows):
            raise HTTPException(409, "Another profile already uses that name.")
        conn.execute(
            "INSERT INTO profiles(id,user_id,name,avatar,color,is_owner,is_kids,max_age,allow_unrated,allow_music,"
            "allow_requests,pin_hash,position,created_at) VALUES(?,?,?,?,?,0,?,?,?,?,?,?,?,?)",
            (profile_id, user.id, payload.name, payload.avatar or ("hare" if is_kids else "person"),
             payload.color or ("amber" if is_kids else COLORS[len(rows) % len(COLORS)]),
             int(is_kids), max_age, int(allow_unrated), int(allow_music), int(allow_requests),
             pin_hash, len(rows), int(time.time())))
    created = get_profile(user.id, profile_id)
    assert created is not None
    return ProfileOut.of(created)


@router.patch("/{profile_id}", response_model=ProfileOut)
def update_profile(profile_id: str, payload: ProfileUpdate, user=Depends(auth.get_current_user)):
    active = _active(user)
    target = get_profile(user.id, profile_id)
    if target is None:
        raise HTTPException(404, "Profile not found.")
    editing_self = target.id == active.id
    if not active.is_owner:
        if active.is_kids:
            raise HTTPException(403, "Kids profiles can't change profile settings.")
        if not editing_self:
            raise HTTPException(403, "Only the account owner's profile can change other profiles.")
        restricted = (payload.is_kids, payload.maturity, payload.allow_unrated, payload.allow_music, payload.allow_requests)
        if any(v is not None for v in restricted):
            raise HTTPException(403, "Only the account owner's profile can change content limits.")
    if target.is_owner and (
        payload.is_kids
        or (payload.maturity not in (None, "all"))
        or payload.allow_unrated is False
        or payload.allow_music is False
        or payload.allow_requests is False
    ):
        raise HTTPException(400, "The owner profile always has full access.")
    is_kids = target.is_kids if payload.is_kids is None else payload.is_kids
    if payload.is_kids is False and payload.maturity is None:
        max_age = None  # leaving kids mode lifts the limit unless one is set explicitly
    else:
        max_age = _limits(is_kids, payload.maturity, target.max_age)
    if target.is_owner:
        max_age = None
    fields: dict[str, object] = {"is_kids": int(is_kids), "max_age": max_age}
    for key in ("name", "avatar", "color"):
        value = getattr(payload, key)
        if value is not None:
            fields[key] = value
    # Transitioning an adult profile into kids mode defaults unrated/requests off unless specified.
    entering_kids = not target.is_kids and is_kids
    for key in ("allow_unrated", "allow_music", "allow_requests"):
        value = getattr(payload, key)
        if value is not None:
            fields[key] = int(value)
        elif entering_kids and key in ("allow_unrated", "allow_requests"):
            fields[key] = 0
    if payload.pin is not None:
        fields["pin_hash"] = _pin_hash(payload.pin)
    elif payload.remove_pin:
        fields["pin_hash"] = None
    assignments = ",".join(f"{k}=?" for k in fields)
    with auth.connection(immediate=True) as conn:
        if payload.name is not None and payload.name.casefold() != target.name.casefold():
            other_names = conn.execute(
                "SELECT name FROM profiles WHERE user_id=? AND id<>?",
                (user.id, target.id),
            ).fetchall()
            if any(r["name"].casefold() == payload.name.casefold() for r in other_names):
                raise HTTPException(409, "Another profile already uses that name.")
        conn.execute(f"UPDATE profiles SET {assignments} WHERE id=? AND user_id=?",
                     (*fields.values(), target.id, user.id))
        updated_row = conn.execute("SELECT * FROM profiles WHERE id=? AND user_id=?", (target.id, user.id)).fetchone()
    assert updated_row is not None
    return ProfileOut.of(Profile.from_row(updated_row))


@router.delete("/{profile_id}", status_code=204)
def delete_profile(profile_id: str, user=Depends(auth.get_current_user)):
    active = _require_owner(user)
    target = get_profile(user.id, profile_id)
    if target is None:
        raise HTTPException(404, "Profile not found.")
    if target.is_owner or target.id == active.id:
        raise HTTPException(400, "The owner profile can't be deleted.")
    with auth.connection() as conn:
        conn.execute("DELETE FROM refresh_tokens WHERE user_id=? AND profile_id=?", (user.id, target.id))
        conn.execute("DELETE FROM profiles WHERE id=? AND user_id=?", (target.id, user.id))
    return None


@router.post("/{profile_id}/select", response_model=auth.TokenPair)
def select_profile(profile_id: str, payload: SelectProfile, request: Request, user=Depends(auth.get_current_user)):
    """Switch the session to another profile of the same account; PIN-locked profiles need their PIN."""
    with auth.connection() as conn:
        row = _row(conn, user.id, profile_id)
        account = conn.execute("SELECT username FROM users WHERE id=?", (user.id,)).fetchone()
    if row is None or account is None:
        raise HTTPException(404, "Profile not found.")
    if row["pin_hash"]:
        auth.enforce_rate_limit(request, f"pin:{user.id}:{profile_id}", "pin")
        if not _verify_pin(row["pin_hash"], payload.pin):
            raise HTTPException(403, "That PIN isn't right. Try again.")
    if payload.refresh_token:
        token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
        with auth.connection() as conn:
            conn.execute("DELETE FROM refresh_tokens WHERE token_hash=? AND user_id=?", (token_hash, user.id))
    return auth.issue_pair(user.id, account["username"], profile_id)
