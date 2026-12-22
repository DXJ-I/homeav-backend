"""Viewing profiles: management rules, PIN locks, profile-scoped sessions and kids enforcement."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import profiles
import providers

PASSWORD = "a-secure-password-123"

LIBRARY = [
    {"Id": "m-g", "Type": "Movie", "Name": "Toy Tale", "OfficialRating": "G"},
    {"Id": "m-pg13", "Type": "Movie", "Name": "Hero Saga", "OfficialRating": "PG-13"},
    {"Id": "m-r", "Type": "Movie", "Name": "Night Crime", "OfficialRating": "R"},
    {"Id": "s-y7", "Type": "Series", "Name": "Space Pups", "OfficialRating": "TV-Y7"},
    {"Id": "s-ma", "Type": "Series", "Name": "Dark City", "OfficialRating": "TV-MA"},
    {"Id": "m-nr", "Type": "Movie", "Name": "Home Video", "OfficialRating": None},
]
EPISODES = [
    {"Id": "e-pups", "Type": "Episode", "Name": "Pilot", "SeriesId": "s-y7", "SeriesName": "Space Pups"},
    {"Id": "e-dark", "Type": "Episode", "Name": "Pilot", "SeriesId": "s-ma", "SeriesName": "Dark City"},
]
BY_ID = {x["Id"]: x for x in LIBRARY + EPISODES}


def fake_jellyfin(path, params=None):
    params = params or {}
    if path == "/Items" and params.get("Ids"):
        ids = params["Ids"].split(",")
        return {"Items": [BY_ID[i] for i in ids if i in BY_ID]}
    if path == "/Items":
        items = list(LIBRARY)
        if params.get("HasOfficialRating") == "true":
            items = [x for x in items if x.get("OfficialRating")]
        start, limit = int(params.get("StartIndex", 0)), int(params.get("Limit", 100))
        return {"Items": items[start:start + limit], "TotalRecordCount": len(items)}
    if path == "/Shows/NextUp":
        return {"Items": list(EPISODES), "TotalRecordCount": len(EPISODES)}
    raise AssertionError(f"unexpected Jellyfin call {path}")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMEAV_AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("HOMEAV_ENV", "development")
    monkeypatch.setenv("HOMEAV_AUTH_SECRET", "test-secret-that-is-long-enough-for-jwt-signing-123456")
    monkeypatch.delenv("HOMEAV_REDIS_URL", raising=False)
    auth.limiter = None
    auth.init_auth_db()
    monkeypatch.setattr(providers, "jellyfin", fake_jellyfin)
    monkeypatch.setattr(providers, "jellyfin_user_id", lambda: None)
    monkeypatch.setattr(providers, "jellyfin_item", lambda item_id, fields=None: dict(BY_ID[item_id]))
    providers._library_scans.clear()
    providers._rating_cache.clear()
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(profiles.router)
    app.include_router(providers.router)
    with TestClient(app) as c:
        yield c


def bearer(pair):
    return {"Authorization": f"Bearer {pair['access_token']}"}


def register(client, name="Parent1"):
    r = client.post("/api/v1/auth/register", json={"username": name, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return r.json()


def make_kids(client, owner, **extra):
    body = {"name": "Mia", "is_kids": True, "maturity": "older_kids", **extra}
    r = client.post("/api/v1/profiles", json=body, headers=bearer(owner))
    assert r.status_code == 201, r.text
    return r.json()


def select(client, pair, profile_id, **body):
    return client.post(f"/api/v1/profiles/{profile_id}/select", json=body, headers=bearer(pair))


def test_owner_profile_is_created_and_returned_with_tokens(client):
    pair = register(client)
    assert pair["profile"]["is_owner"] is True and pair["profile"]["name"] == "Parent1"
    listing = client.get("/api/v1/profiles", headers=bearer(pair)).json()
    assert [p["name"] for p in listing["profiles"]] == ["Parent1"]
    assert listing["can_manage"] is True and listing["active_profile_id"] == pair["profile"]["id"]


def test_kids_profile_defaults_are_safe(client):
    owner = register(client)
    kids = make_kids(client, owner)
    assert kids["is_kids"] and kids["maturity"] == "older_kids" and kids["max_age"] == 12
    assert kids["allow_unrated"] is False and kids["allow_requests"] is False and kids["allow_music"] is True


def test_selecting_a_profile_scopes_the_session_and_survives_refresh(client):
    owner = register(client)
    kids = make_kids(client, owner)
    switched = select(client, owner, kids["id"], refresh_token=owner["refresh_token"])
    assert switched.status_code == 200, switched.text
    session = switched.json()
    assert session["profile"]["id"] == kids["id"]
    # The replaced session was revoked.
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": owner["refresh_token"]}).status_code == 401
    refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": session["refresh_token"]}).json()
    assert refreshed["profile"]["id"] == kids["id"]
    assert client.get("/api/v1/auth/me", headers=bearer(refreshed)).json()["profile"]["is_kids"] is True


def test_pin_locked_profile_requires_its_pin(client):
    owner = register(client)
    kids = make_kids(client, owner)
    locked = client.patch(f"/api/v1/profiles/{owner['profile']['id']}", json={"pin": "4821"}, headers=bearer(owner))
    assert locked.status_code == 200 and locked.json()["has_pin"] is True
    child = select(client, owner, kids["id"]).json()
    assert select(client, child, owner["profile"]["id"]).status_code == 403
    assert select(client, child, owner["profile"]["id"], pin="0000").status_code == 403
    back = select(client, child, owner["profile"]["id"], pin="4821")
    assert back.status_code == 200 and back.json()["profile"]["is_owner"] is True


def test_kids_profile_cannot_manage_profiles_or_lift_limits(client):
    owner = register(client)
    kids = make_kids(client, owner)
    child = select(client, owner, kids["id"]).json()
    h = bearer(child)
    assert client.post("/api/v1/profiles", json={"name": "Sneaky"}, headers=h).status_code == 403
    assert client.patch(f"/api/v1/profiles/{kids['id']}", json={"maturity": "all"}, headers=h).status_code == 403
    assert client.patch(f"/api/v1/profiles/{kids['id']}", json={"is_kids": False}, headers=h).status_code == 403
    assert client.delete(f"/api/v1/profiles/{kids['id']}", headers=h).status_code == 403
    assert client.get("/api/v1/profiles", headers=h).json()["can_manage"] is False


def test_adult_profile_can_edit_itself_but_not_limits_or_others(client):
    owner = register(client)
    adult = client.post("/api/v1/profiles", json={"name": "Sam"}, headers=bearer(owner)).json()
    kids = make_kids(client, owner)
    sam = select(client, owner, adult["id"]).json()
    h = bearer(sam)
    assert client.patch(f"/api/v1/profiles/{adult['id']}", json={"name": "Samuel", "avatar": "rocket"}, headers=h).status_code == 200
    assert client.patch(f"/api/v1/profiles/{kids['id']}", json={"maturity": "all"}, headers=h).status_code == 403
    assert client.patch(f"/api/v1/profiles/{adult['id']}", json={"maturity": "teens"}, headers=h).status_code == 403


def test_owner_profile_cannot_be_restricted_or_deleted(client):
    owner = register(client)
    oid = owner["profile"]["id"]
    assert client.patch(f"/api/v1/profiles/{oid}", json={"is_kids": True}, headers=bearer(owner)).status_code == 400
    assert client.delete(f"/api/v1/profiles/{oid}", headers=bearer(owner)).status_code == 400


def test_deleting_a_profile_ends_its_sessions(client):
    owner = register(client)
    kids = make_kids(client, owner)
    child = select(client, owner, kids["id"]).json()
    assert client.delete(f"/api/v1/profiles/{kids['id']}", headers=bearer(owner)).status_code == 204
    assert client.get("/api/v1/auth/me", headers=bearer(child)).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": child["refresh_token"]}).status_code == 401


def test_profile_limit_and_unique_names(client, monkeypatch):
    monkeypatch.setenv("HOMEAV_MAX_PROFILES", "2")
    owner = register(client)
    assert client.post("/api/v1/profiles", json={"name": "parent1"}, headers=bearer(owner)).status_code == 409
    assert client.post("/api/v1/profiles", json={"name": "Two"}, headers=bearer(owner)).status_code == 201
    assert client.post("/api/v1/profiles", json={"name": "Three"}, headers=bearer(owner)).status_code == 409


def test_profiles_are_isolated_between_accounts(client):
    first = register(client, "Parent1")
    second = register(client, "Parent2")
    kids = make_kids(client, first)
    assert select(client, second, kids["id"]).status_code == 404
    assert client.patch(f"/api/v1/profiles/{kids['id']}", json={"name": "x"}, headers=bearer(second)).status_code == 404


def test_kids_library_is_filtered_and_paged_exactly(client):
    owner = register(client)
    kids = make_kids(client, owner)
    child = select(client, owner, kids["id"]).json()
    adult_page = client.get("/api/v1/providers/jellyfin/items", headers=bearer(owner)).json()
    assert adult_page["total"] == len(LIBRARY)
    page = client.get("/api/v1/providers/jellyfin/items?limit=1", headers=bearer(child)).json()
    assert page["total"] == 2  # G film + TV-Y7 series; PG-13, R, TV-MA and unrated are hidden
    second = client.get("/api/v1/providers/jellyfin/items?limit=1&start_index=1", headers=bearer(child)).json()
    assert [i["id"] for i in page["items"] + second["items"]] == ["m-g", "s-y7"]


def test_kids_next_up_hides_episodes_of_adult_series(client):
    owner = register(client)
    child = select(client, owner, make_kids(client, owner)["id"]).json()
    items = client.get("/api/v1/providers/jellyfin/next-up", headers=bearer(child)).json()["items"]
    assert [i["id"] for i in items] == ["e-pups"]


def test_kids_cannot_open_or_play_blocked_titles(client):
    owner = register(client)
    child = select(client, owner, make_kids(client, owner)["id"]).json()
    h = bearer(child)
    assert client.get("/api/v1/providers/jellyfin/items/m-r/details", headers=h).status_code == 403
    assert client.post("/api/v1/providers/jellyfin/items/m-r/playback-token", headers=h).status_code == 403
    assert client.post("/api/v1/providers/jellyfin/items/e-dark/playback-token", headers=h).status_code == 403
    assert client.get("/api/v1/providers/jellyfin/items/s-ma/seasons", headers=h).status_code == 403
    with pytest.raises(Exception) as blocked:
        providers.get_jellyfin_download_source("m-r", auth.get_current_user(
            auth.HTTPAuthorizationCredentials(scheme="Bearer", credentials=child["access_token"])))
    assert getattr(blocked.value, "status_code", None) == 403


def test_requests_and_music_follow_profile_switches(client, monkeypatch):
    owner = register(client)
    kids = make_kids(client, owner, allow_music=False)
    child = select(client, owner, kids["id"]).json()
    h = bearer(child)
    assert client.get("/api/v1/providers/seerr/search?query=dune", headers=h).status_code == 403
    assert client.get("/api/v1/providers/navidrome/albums", headers=h).status_code == 403


def test_kids_music_hides_explicit_tracks(client, monkeypatch):
    owner = register(client)
    child = select(client, owner, make_kids(client, owner)["id"]).json()
    monkeypatch.setattr(providers, "subsonic", lambda path, params=None: {"searchResult3": {"song": [
        {"id": "1", "title": "Clean Song", "explicitStatus": "clean"},
        {"id": "2", "title": "Rude Song", "explicitStatus": "explicit"},
    ]}})
    kid_songs = client.get("/api/v1/providers/navidrome/search?query=song", headers=bearer(child)).json()["songs"]
    adult_songs = client.get("/api/v1/providers/navidrome/search?query=song", headers=bearer(owner)).json()["songs"]
    assert [s["id"] for s in kid_songs] == ["1"]
    assert [s["id"] for s in adult_songs] == ["1", "2"]


def test_legacy_tokens_without_profile_claim_act_as_owner(client):
    import jwt
    from datetime import datetime, timedelta, timezone
    owner = register(client)
    claims = jwt.decode(owner["access_token"], options={"verify_signature": False})
    now = datetime.now(timezone.utc)
    legacy = jwt.encode({"sub": claims["sub"], "username": "Parent1", "iat": now,
                         "exp": now + timedelta(minutes=5), "iss": "homeav"}, auth._secret(), algorithm="HS256")
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy}"}).json()
    assert me["profile"]["is_owner"] is True
