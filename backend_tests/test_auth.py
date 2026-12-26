"""Authentication integration tests. Run with pytest -q backend_tests."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient
import auth


def make_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMEAV_AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("HOMEAV_ENV", "development")
    monkeypatch.setenv("HOMEAV_AUTH_SECRET", "test-secret-that-is-long-enough-for-jwt-signing-123456")
    monkeypatch.delenv("HOMEAV_REDIS_URL", raising=False)
    auth.limiter = None
    auth.init_auth_db()
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app)


def test_register_login_me_and_refresh_rotation(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        registered = client.post("/api/v1/auth/register", json={
            "username": "Alice_1", "password": "a-secure-password-123"
        })
        assert registered.status_code == 201, registered.text
        pair = registered.json()
        assert pair["token_type"] == "bearer"
        assert pair["access_token"] and pair["refresh_token"]
        assert client.get("/api/v1/auth/me", headers={
            "Authorization": f"Bearer {pair['access_token']}"
        }).json()["username"] == "Alice_1"

        login = client.post("/api/v1/auth/login", json={
            "username": "alice_1", "password": "a-secure-password-123"
        })
        assert login.status_code == 200
        refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
        assert refreshed.status_code == 200
        assert refreshed.json()["refresh_token"] != pair["refresh_token"]
        replay = client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
        assert replay.status_code == 401


def test_duplicate_username_is_case_insensitive_and_generic(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        body = {"username": "Alice", "password": "a-secure-password-123"}
        assert client.post("/api/v1/auth/register", json=body).status_code == 201
        duplicate = client.post("/api/v1/auth/register", json={
            "username": "alice", "password": "another-password-456"
        })
        assert duplicate.status_code == 409
        assert "Unable to create account" in duplicate.json()["detail"]


def test_registration_server_side_validation(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        assert client.post("/api/v1/auth/register", json={
            "username": "x", "password": "weak"
        }).status_code == 422
        assert client.post("/api/v1/auth/register", json={
            "username": "valid_user", "password": "letters-only"
        }).status_code == 422
        assert client.post("/api/v1/auth/register", json={
            "username": "valid_user", "password": "password-123", "admin": True
        }).status_code == 422


def test_bad_password_and_logout(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        pair = client.post("/api/v1/auth/register", json={
            "username": "user123", "password": "a-secure-password-123"
        }).json()
        bad = client.post("/api/v1/auth/login", json={
            "username": "user123", "password": "incorrect-password-123"
        })
        assert bad.status_code == 401
        assert client.post("/api/v1/auth/logout", json={
            "refresh_token": pair["refresh_token"]
        }).status_code == 204
        assert client.post("/api/v1/auth/refresh", json={
            "refresh_token": pair["refresh_token"]
        }).status_code == 401


def test_auth_rate_limit_returns_429(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        # The windows are fixed: hold the clock so the attempts cannot straddle two of them.
        monkeypatch.setattr("auth.time.time", lambda: 1_700_000_100.0)
        # Registration allows five attempts per username per five-minute window.
        body = {"username": "same_user", "password": "a-secure-password-123"}
        assert client.post("/api/v1/auth/register", json=body).status_code == 201
        for _ in range(4):
            assert client.post("/api/v1/auth/register", json=body).status_code == 409
        limited = client.post("/api/v1/auth/register", json=body)
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "60"
