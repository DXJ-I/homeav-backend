"""HomeAV application: local accounts, media-provider APIs, and ticketed downloads."""
from __future__ import annotations

import hashlib
import base64
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

# Load config before importing modules that read environment variables during initialization.
# Docker Compose already injects environment values; override=False preserves those values.
load_dotenv(Path(__file__).with_name(".env"), override=False)

import auth  # noqa: E402
import backend_downloads  # noqa: E402
import download_jobs  # noqa: E402
import profiles  # noqa: E402
import providers  # noqa: E402
import radio  # noqa: E402

VERSION = "1.2.0"
IS_PRODUCTION = os.getenv("HOMEAV_ENV", "development").lower() == "production"

app = FastAPI(
    title="HomeAV",
    description="Self-hosted media companion for Jellyfin, Navidrome and Seerr",
    version=VERSION,
    # Interactive API docs are a development convenience; do not advertise the API surface in production.
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None,
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)
auth.init_auth_db()
app.include_router(auth.router)
app.include_router(profiles.router)
app.include_router(providers.router)
app.include_router(radio.router)
app.include_router(backend_downloads.router)
app.include_router(download_jobs.router)
# All account-scoped download endpoints share the same verified access-token dependency.
app.dependency_overrides[backend_downloads.get_current_user] = auth.get_current_user
app.dependency_overrides[download_jobs.get_current_user] = auth.get_current_user
download_jobs.get_source = providers.get_jellyfin_download_source
download_jobs.get_music_source = providers.get_navidrome_download_source
backend_downloads.get_source = providers.get_jellyfin_download_source
backend_downloads.get_music_source = providers.get_navidrome_download_source
backend_downloads.get_music_playback_source = providers.get_navidrome_playback_source

STATIC_DIR = Path(os.getenv("HOMEAV_STATIC_DIR", str(Path(__file__).with_name("static")))).resolve()
INDEX_FILE = STATIC_DIR / "index.html"


def _inline_script_hashes() -> str:
    """CSP hashes for the page's own inline <script> blocks, so no blanket 'unsafe-inline' is needed."""
    try:
        html = INDEX_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""
    hashes = []
    for body in re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S):
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode()
        hashes.append(f"'sha256-{digest}'")
    return " ".join(hashes)


# hls.js may be loaded from the CDN as a fallback for browsers without native HLS (everything but Safari).
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    f"script-src 'self' https://cdn.jsdelivr.net {_inline_script_hashes()}".strip(),
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https://image.tmdb.org",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if not request.url.path.startswith("/api/"):
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    if IS_PRODUCTION and request.headers.get("x-forwarded-proto", request.url.scheme) == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=15552000")
    return response


app.mount("/assets", StaticFiles(directory=str(STATIC_DIR)), name="assets")


@app.get("/", include_in_schema=False)
def home():
    # Revalidate the shell on every load so a redeploy never leaves clients on a stale UI.
    return FileResponse(INDEX_FILE, headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse("/assets/homeav-icon.svg", status_code=308)


@app.get("/healthz", include_in_schema=False)
def healthz():
    """Liveness: the process is up and serving. The native apps use this to verify a server address."""
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readyz():
    """Readiness: the account database and ticket store are reachable."""
    checks: dict[str, str] = {}
    try:
        with auth.connection() as conn:
            conn.execute("SELECT 1").fetchone()
        checks["accounts"] = "ok"
    except Exception:
        checks["accounts"] = "unavailable"
    try:
        client = getattr(backend_downloads.tickets, "client", None)
        if client is not None:
            client.ping()
        checks["tickets"] = "ok"
    except Exception:
        checks["tickets"] = "unavailable"
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if healthy else "degraded", "checks": checks, "version": VERSION},
                        status_code=200 if healthy else 503)
