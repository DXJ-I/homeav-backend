"""Regression tests for bugs found in the professionalisation audit. Run: pytest -q backend_tests"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import auth  # noqa: E402
import backend_downloads as bd  # noqa: E402
import providers  # noqa: E402

PASSWORD = "a-secure-password-123"


def auth_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMEAV_AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("HOMEAV_ENV", "development")
    monkeypatch.setenv("HOMEAV_AUTH_SECRET", "test-secret-that-is-long-enough-for-jwt-signing-123456")
    monkeypatch.delenv("HOMEAV_REDIS_URL", raising=False)
    monkeypatch.delenv("HOMEAV_ALLOW_REGISTRATION", raising=False)
    auth.limiter = None
    auth.init_auth_db()
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app)


def test_token_pair_includes_profile_for_web_client(tmp_path, monkeypatch):
    with auth_client(tmp_path, monkeypatch) as client:
        pair = client.post("/api/v1/auth/register", json={"username": "Alice_1", "password": PASSWORD}).json()
        assert pair["user"]["username"] == "Alice_1"
        login = client.post("/api/v1/auth/login", json={"username": "alice_1", "password": PASSWORD}).json()
        assert login["user"]["id"] == pair["user"]["id"]


def test_login_accepts_accounts_created_under_a_weaker_policy(tmp_path, monkeypatch):
    with auth_client(tmp_path, monkeypatch) as client:
        client.post("/api/v1/auth/register", json={"username": "legacy", "password": PASSWORD})
        # Complexity rules are for registration only; a wrong password is a 401, never a 422.
        assert client.post("/api/v1/auth/login", json={"username": "legacy", "password": "short"}).status_code == 401


def test_registration_can_be_disabled_and_is_discoverable(tmp_path, monkeypatch):
    with auth_client(tmp_path, monkeypatch) as client:
        assert client.get("/api/v1/auth/config").json() == {"registration_enabled": True}
        monkeypatch.setenv("HOMEAV_ALLOW_REGISTRATION", "false")
        assert client.get("/api/v1/auth/config").json() == {"registration_enabled": False}
        blocked = client.post("/api/v1/auth/register", json={"username": "newbie", "password": PASSWORD})
        assert blocked.status_code == 403


def test_refresh_token_cannot_be_redeemed_twice_and_expired_tokens_are_purged(tmp_path, monkeypatch):
    with auth_client(tmp_path, monkeypatch) as client:
        pair = client.post("/api/v1/auth/register", json={"username": "rotator", "password": PASSWORD}).json()
        first = client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
        assert first.status_code == 200 and first.json()["user"]["username"] == "rotator"
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]}).status_code == 401
        # An expired token is deleted (the delete must survive the 401 response).
        with auth.connection() as conn:
            conn.execute("UPDATE refresh_tokens SET expires_at=1")
        stale = first.json()["refresh_token"]
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": stale}).status_code == 401
        with auth.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM refresh_tokens").fetchone()[0] == 0


def test_download_works_with_real_account_auth_wiring(monkeypatch):
    """The ticket travels in `Authorization: Bearer`, which is NOT an account JWT. The download route must
    authorise by ticket alone; it used to also demand a JWT in the same header, so every download was a 401."""
    class Source:
        filename = "fixture.mp4"
        media_type = "video/mp4"
        size_bytes = 6

        def open(self, start=0):
            return iter([b"abcdef"[start:]])

    app = FastAPI()
    app.include_router(bd.router)
    # Real auth dependency (no override): ticket creation needs a JWT, the download itself must not.
    app.dependency_overrides[bd.get_current_user] = lambda: bd.User("real-user")
    monkeypatch.setattr(bd, "get_source", lambda media_id, user: Source())
    with TestClient(app) as client:
        ticket = client.post("/api/v1/providers/jellyfin/items/movie-1/download-token").json()
        app.dependency_overrides.clear()  # from here on no account dependency is available at all
        bearer = {"Authorization": "Bearer " + ticket["download_token"]}
        assert client.get(ticket["download_url"], headers=bearer).content == b"abcdef"
        via_header = client.get(ticket["download_url"], headers={"X-Playback-Token": ticket["download_token"]})
        assert via_header.status_code == 200
        assert client.get(ticket["download_url"]).status_code == 403
        assert client.get(ticket["download_url"], headers={"Authorization": "Bearer nope"}).status_code == 403
        other = client.get("/api/v1/providers/downloads/movie-2", headers=bearer)
        assert other.status_code == 403  # ticket is scoped to one title


def test_non_latin_titles_do_not_break_download_headers():
    header = bd._content_disposition("attachment", "千と千尋の神隠し.mkv")
    header.encode("latin-1")  # Starlette encodes headers as latin-1; this must not raise
    assert "filename*=UTF-8''" in header
    injected = bd._content_disposition("attachment", 'x"\r\nSet-Cookie: a=b.mp4')
    assert "\r" not in injected and "\n" not in injected
    assert bd._content_disposition("attachment", "movie.mkv") == 'attachment; filename="movie.mkv"'


def test_container_names_map_to_real_extensions():
    assert providers._container_extension("matroska,webm") == ".mkv"
    assert providers._container_extension("mov,mp4,m4a,3gp,3g2,mj2") == ".mp4"
    assert providers._container_extension(None) == ".mkv"


def test_remote_download_skips_leading_bytes_when_provider_ignores_range(monkeypatch):
    class Response:
        status = 200  # a 200 (not 206) to a Range request means the whole body follows
        def __init__(self): self._data = [b"abcd", b"efgh", b""]
        def read(self, _n): return self._data.pop(0)
        def close(self): pass

    monkeypatch.setattr(providers.urllib.request, "urlopen", lambda *a, **k: Response())
    source = providers.RemoteDownload("http://provider.invalid/f", {}, "f.bin", size_bytes=8)
    assert b"".join(source.open(6)) == b"gh"
