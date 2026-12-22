"""FastAPI download-ticket router for HomeAV.

`app_main.py` mounts this router and binds it to local account authentication and the
Jellyfin/Navidrome provider adapters. Tickets are opaque, short-lived and bound to a
HomeAV user + media ID; valid tickets can be reused for range-resume requests until expiry.
Production mode requires shared Redis ticket storage for multi-worker safety.
"""
from __future__ import annotations
import hashlib, hmac, json, os, secrets, threading, time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Protocol
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

router = APIRouter(prefix="/api/v1/providers", tags=["downloads"])
TICKET_TTL_SECONDS = 120
# Playback tokens must outlive a whole film: AVPlayer re-requests byte ranges / HLS segments for the
# entire session, so a 2-minute ticket (fine for a one-shot download) kills playback after 2 minutes.
PLAYBACK_TTL_SECONDS = int(os.getenv("HOMEAV_PLAYBACK_TTL_SECONDS", str(6 * 60 * 60)))

@dataclass(frozen=True)
class User:
    id: str
    # Active viewing profile (profiles.Profile). None for capability-ticket redemption, which was
    # authorised when the ticket was issued.
    profile: object | None = field(default=None, compare=False, hash=False)

class DownloadSource(Protocol):
    filename: str
    media_type: str
    size_bytes: int | None
    def open(self, start: int = 0): ...

class TicketStore:
    """Single-process development store. Use RedisTicketStore for production/multiple workers."""
    def __init__(self):
        self._tickets: dict[str, tuple[str, str, int]] = {}
        self._lock = threading.Lock()
    def issue(self, user_id: str, media_id: str, ttl: int | None = None) -> str:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            if len(self._tickets) > 2048:  # opportunistic purge so the dev store cannot grow without bound
                self._tickets = {k: v for k, v in self._tickets.items() if v[2] >= now}
            self._tickets[digest] = (user_id, media_id, now + (ttl or TICKET_TTL_SECONDS))
        return token
    def consume(self, token: str, user_id: str, media_id: str) -> bool:
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        with self._lock:
            record = self._tickets.get(digest)
            if record and record[2] < now:
                self._tickets.pop(digest, None)
                return False
        return bool(record and hmac.compare_digest(record[0], user_id) and hmac.compare_digest(record[1], media_id) and record[2] >= now)
    def user_for_capability(self, token: str, media_id: str) -> str | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        with self._lock:
            record = self._tickets.get(digest)
        if not record or record[2] < now or not hmac.compare_digest(record[1], media_id):
            return None
        return record[0]

    def revoke(self, token: str) -> None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            self._tickets.pop(digest, None)

class RedisTicketStore:
    """Shared TTL-backed store. Requires `redis` package and a configured Redis URL."""
    def __init__(self, url: str):
        try:
            import redis
        except ImportError as exc:
            raise RuntimeError("Install backend-requirements.txt to enable Redis ticket storage") from exc
        self.client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)
        self.client.ping()

    @staticmethod
    def _key(token: str) -> str:
        return "homeav:download-ticket:" + hashlib.sha256(token.encode()).hexdigest()

    def issue(self, user_id: str, media_id: str, ttl: int | None = None) -> str:
        token = secrets.token_urlsafe(32)
        self.client.setex(self._key(token), ttl or TICKET_TTL_SECONDS, json.dumps({"user": user_id, "media": media_id}))
        return token

    def consume(self, token: str, user_id: str, media_id: str) -> bool:
        raw = self.client.get(self._key(token))
        if not raw:
            return False
        try:
            record = json.loads(raw)
            return hmac.compare_digest(str(record.get("user", "")), user_id) and hmac.compare_digest(str(record.get("media", "")), media_id)
        except (ValueError, TypeError):
            return False

    def user_for_capability(self, token: str, media_id: str) -> str | None:
        raw = self.client.get(self._key(token))
        if not raw:
            return None
        try:
            record = json.loads(raw)
            if hmac.compare_digest(str(record.get("media", "")), media_id):
                return str(record.get("user", "")) or None
        except (ValueError, TypeError):
            return None
        return None

    def revoke(self, token: str) -> None:
        self.client.delete(self._key(token))

    def allow_issue(self, user_id: str, limit: int = 30, window_seconds: int = 60) -> bool:
        """Atomic per-user fixed-window issuance limiter shared by all workers."""
        key = f"homeav:download-ticket-rate:{hashlib.sha256(user_id.encode()).hexdigest()}:{int(time.time()) // window_seconds}"
        pipe = self.client.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds + 2)
        count, _ = pipe.execute()
        return int(count) <= limit


def build_ticket_store():
    redis_url = os.getenv("HOMEAV_REDIS_URL", "").strip()
    if redis_url:
        return RedisTicketStore(redis_url)
    if os.getenv("HOMEAV_ENV", "development").lower() == "production":
        raise RuntimeError("HOMEAV_REDIS_URL is required in production; refusing unsafe in-memory ticket storage")
    return TicketStore()

class TicketResponse(BaseModel):
    download_url: str
    download_token: str
    expires_in: int

# The application binds these dependencies in app_main.py before serving requests.
def get_current_user() -> User:
    raise HTTPException(401, "Authentication required")
def get_source(media_id: str, user: User) -> DownloadSource:
    raise HTTPException(501, "Provider adapter not configured")
def get_music_source(song_id: str, user: User) -> DownloadSource:
    raise HTTPException(501, "Navidrome adapter not configured")
# Optional: a playback-optimised source (e.g. transcoded to a format AVPlayer can decode).
# When unset, playback falls back to the original-file download source.
get_music_playback_source: Callable[[str, User], DownloadSource] | None = None

tickets = build_ticket_store()

def enforce_ticket_rate_limit(user: User) -> None:
    allow_issue = getattr(tickets, "allow_issue", None)
    if allow_issue and not allow_issue(user.id):
        raise HTTPException(429, "Too many download tickets requested; retry shortly", headers={"Retry-After": "60"})

@router.post("/jellyfin/items/{media_id}/download-token", response_model=TicketResponse)
def create_jellyfin_download_ticket(media_id: str, user: User = Depends(get_current_user)):
    if not media_id or len(media_id) > 256:
        raise HTTPException(400, "Invalid media ID")
    enforce_ticket_rate_limit(user)
    # Provider adapter MUST verify that this user can access the requested item.
    get_source(media_id, user)  # Validate access before issuing a capability.
    token = tickets.issue(user.id, media_id)
    return TicketResponse(download_url=f"/api/v1/providers/downloads/{media_id}", download_token=token, expires_in=TICKET_TTL_SECONDS)

@router.post("/navidrome/songs/{song_id}/download-token", response_model=TicketResponse)
def create_music_download_ticket(song_id: str, user: User = Depends(get_current_user)):
    if not song_id or len(song_id) > 256:
        raise HTTPException(400, "Invalid song ID")
    enforce_ticket_rate_limit(user)
    get_music_source(song_id, user)  # Adapter must check the user's provider/library permissions.
    token = tickets.issue(user.id, "music-" + song_id)
    return TicketResponse(download_url=f"/api/v1/providers/downloads/music-{song_id}", download_token=token, expires_in=TICKET_TTL_SECONDS)

def _capability_token(request: Request) -> str:
    """The ticket arrives as `Authorization: Bearer <ticket>` (URLSession downloads) or `X-Playback-Token`."""
    token = request.headers.get("authorization", "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    else:
        token = ""
    return token or request.headers.get("x-playback-token", "").strip()


@router.get("/downloads/{media_id}")
def download_media(media_id: str, request: Request):
    """Ticketed download. Deliberately NOT behind the account-JWT dependency: the client presents the
    short-lived, user-and-media-bound ticket in the Authorization header, which is not an access token, so
    requiring both made every real download fail with 401. The ticket record supplies the user identity."""
    token = _capability_token(request)
    user_id = tickets.user_for_capability(token, media_id) if token else None
    if not user_id:
        raise HTTPException(403, "Invalid, expired, or out-of-scope download token")
    user = User(user_id)
    source = get_music_source(media_id[6:], user) if media_id.startswith("music-") else get_source(media_id, user)
    return _serve_source(source, request, inline=False)


def _content_disposition(disposition: str, filename: str) -> str:
    """ASCII fallback plus RFC 5987 `filename*` so titles with non-Latin characters never break the header."""
    cleaned = "".join(c for c in filename if c not in '\\"\r\n' and c.isprintable()) or "download"
    ascii_name = cleaned.encode("ascii", "replace").decode("ascii").replace("?", "_")
    header = f'{disposition}; filename="{ascii_name}"'
    if ascii_name != cleaned:
        header += f"; filename*=UTF-8''{urllib.parse.quote(cleaned, safe='')}"
    return header


def _serve_source(source: DownloadSource, request: Request, inline: bool = False):
    start = 0
    end = source.size_bytes - 1 if source.size_bytes is not None else None
    range_header = request.headers.get("range")
    partial = False
    if range_header and source.size_bytes is not None:
        try:
            unit, separator, spec = range_header.partition("=")
            if unit.strip().lower() != "bytes" or not separator or "," in spec or "-" not in spec:
                raise ValueError("Unsupported range")
            first, last = (part.strip() for part in spec.split("-", 1))
            if not first and not last:
                raise ValueError("Empty range")
            if not first:
                suffix_length = int(last)
                if suffix_length <= 0:
                    raise ValueError("Invalid suffix range")
                start = max(0, source.size_bytes - suffix_length)
            else:
                start = int(first)
                if start < 0:
                    raise ValueError("Negative range")
                if last:
                    end = int(last)
                    if end < start:
                        raise ValueError("Reversed range")
            if start >= source.size_bytes:
                raise ValueError("Range starts past end")
            end = min(end if end is not None else source.size_bytes - 1, source.size_bytes - 1)
            partial = True
        except (ValueError, TypeError):
            size = source.size_bytes
            raise HTTPException(416, "Invalid or unsatisfiable range", headers={"Content-Range": f"bytes */{size}", "Cache-Control": "no-store"})

    stream = source.open(start)

    def bounded_stream():
        remaining = (end - start + 1) if partial and end is not None else None
        try:
            for chunk in stream:
                if remaining is None:
                    yield chunk
                    continue
                if remaining <= 0:
                    break
                piece = chunk[:remaining]
                if piece:
                    yield piece
                    remaining -= len(piece)
                if remaining <= 0:
                    break
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    disposition = "inline" if inline else "attachment"
    headers = {
        "Content-Disposition": _content_disposition(disposition, source.filename),
        "Accept-Ranges": "bytes" if source.size_bytes is not None else "none",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    status_code = 206 if partial else 200
    if source.size_bytes is not None:
        actual_end = end if end is not None else source.size_bytes - 1
        headers["Content-Length"] = str(actual_end - start + 1 if partial else source.size_bytes)
        if partial:
            headers["Content-Range"] = f"bytes {start}-{actual_end}/{source.size_bytes}"
    return StreamingResponse(bounded_stream(), media_type=source.media_type or "application/octet-stream", headers=headers, status_code=status_code)


@router.get("/playback/{media_id}")
def playback_media(media_id: str, request: Request):
    """Capability URL for AVPlayer (direct file / audio), which cannot reliably attach HomeAV bearer auth.

    The unguessable, short-lived X-Playback-Token is bound to this exact media ID
    and user in the ticket store. It is not a provider credential.
    """
    # Native players send the header; browsers' <audio>/<video> elements cannot, so allow ?token= too.
    token = request.headers.get("x-playback-token", "").strip() or request.query_params.get("token", "").strip()
    if not token:
        raise HTTPException(403, "Playback token required")
    user_id = tickets.user_for_capability(token, media_id)
    if not user_id:
        raise HTTPException(403, "Invalid, expired, or out-of-scope playback token")
    user = User(user_id)
    if media_id.startswith("music-"):
        factory = get_music_playback_source or get_music_source
        source = factory(media_id[6:], user)
    else:
        source = get_source(media_id, user)
    return _serve_source(source, request, inline=True)
