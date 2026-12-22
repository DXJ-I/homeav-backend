"""Contract tests for ticket security and range behaviour. Run: pytest -q backend_tests"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend_downloads import TicketStore

def test_ticket_is_bound_to_user_and_media_and_allows_resume():
    store = TicketStore()
    token = store.issue("alice", "movie-1")
    assert not store.consume(token, "bob", "movie-1")
    assert not store.consume(token, "alice", "movie-2")
    assert store.consume(token, "alice", "movie-1")
    assert store.consume(token, "alice", "movie-1")  # range resume within TTL

def test_ticket_happy_path_and_scope():
    store = TicketStore()
    token = store.issue("alice", "movie-1")
    assert store.consume(token, "alice", "movie-1")
    assert not store.consume(token, "alice", "movie-2")

def test_http_ticket_download_and_replay(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = "fixture.mp4"
        media_type = "video/mp4"
        size_bytes = 6
        def open(self, start=0):
            return iter([b"abcdef"[start:]])

    app = FastAPI()
    app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User("integration-user")
    monkeypatch.setattr(backend, "get_source", lambda media_id, user: FakeSource())
    monkeypatch.setattr(backend, "get_music_source", lambda song_id, user: FakeSource())
    with TestClient(app) as client:
        response = client.post("/api/v1/providers/jellyfin/items/movie-1/download-token")
        assert response.status_code == 200, response.text
        ticket = response.json()
        assert ticket["expires_in"] > 0
        headers = {"Authorization": "Bearer " + ticket["download_token"]}
        downloaded = client.get(ticket["download_url"], headers=headers)
        assert downloaded.status_code == 200
        assert downloaded.content == b"abcdef"
        resumed = client.get(ticket["download_url"], headers={**headers, "Range": "bytes=2-"})
        assert resumed.status_code == 206
        assert resumed.content == b"cdef"

def test_http_music_ticket_supports_range(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = "fixture.mp3"
        media_type = "audio/mpeg"
        size_bytes = 6
        def open(self, start=0): return iter([b"abcdef"[start:]])

    app = FastAPI(); app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User("integration-user")
    monkeypatch.setattr(backend, "get_music_source", lambda song_id, user: FakeSource())
    with TestClient(app) as client:
        response = client.post("/api/v1/providers/navidrome/songs/song-1/download-token")
        assert response.status_code == 200, response.text
        ticket = response.json()
        result = client.get(ticket["download_url"], headers={"Authorization": "Bearer " + ticket["download_token"], "Range": "bytes=2-"})
        assert result.status_code == 206
        assert result.content == b"cdef"

def test_http_download_supports_bounded_and_suffix_ranges(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = 'fixture.mp4'
        media_type = 'video/mp4'
        size_bytes = 6
        def open(self, start=0):
            return iter([b'abcdef'[start:]])

    app = FastAPI()
    app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User('range-user')
    monkeypatch.setattr(backend, 'get_source', lambda media_id, user: FakeSource())
    with TestClient(app) as client:
        ticket = client.post('/api/v1/providers/jellyfin/items/movie-1/download-token').json()
        url = ticket['download_url']
        headers = {'Authorization': 'Bearer ' + ticket['download_token']}
        bounded = client.get(url, headers={**headers, 'Range': 'bytes=1-3'})
        assert bounded.status_code == 206
        assert bounded.content == b'bcd'
        assert bounded.headers['content-range'] == 'bytes 1-3/6'
        assert bounded.headers['content-length'] == '3'
        suffix = client.get(url, headers={**headers, 'Range': 'bytes=-2'})
        assert suffix.status_code == 206
        assert suffix.content == b'ef'
        assert suffix.headers['content-range'] == 'bytes 4-5/6'

def test_http_download_rejects_unsatisfiable_range(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = 'fixture.mp4'
        media_type = 'video/mp4'
        size_bytes = 6
        def open(self, start=0):
            return iter([b'abcdef'[start:]])

    app = FastAPI()
    app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User('range-user')
    monkeypatch.setattr(backend, 'get_source', lambda media_id, user: FakeSource())
    with TestClient(app) as client:
        ticket = client.post('/api/v1/providers/jellyfin/items/movie-1/download-token').json()
        response = client.get(ticket['download_url'], headers={
            'Authorization': 'Bearer ' + ticket['download_token'], 'Range': 'bytes=9-12'
        })
        assert response.status_code == 416
        assert response.headers['content-range'] == 'bytes */6'


def test_bounded_and_suffix_ranges_have_exact_headers(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = 'fixture.mp4'
        media_type = 'video/mp4'
        size_bytes = 6
        def open(self, start=0): return iter([b'abcdef'[start:]])

    app = FastAPI(); app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User('range-user')
    monkeypatch.setattr(backend, 'get_source', lambda media_id, user: FakeSource())
    with TestClient(app) as client:
        ticket = client.post('/api/v1/providers/jellyfin/items/movie/download-token').json()
        headers = {'Authorization': 'Bearer ' + ticket['download_token']}
        bounded = client.get(ticket['download_url'], headers={**headers, 'Range': 'bytes=1-3'})
        assert bounded.status_code == 206
        assert bounded.content == b'bcd'
        assert bounded.headers['content-range'] == 'bytes 1-3/6'
        assert bounded.headers['content-length'] == '3'
        suffix = client.get(ticket['download_url'], headers={**headers, 'Range': 'bytes=-2'})
        assert suffix.status_code == 206
        assert suffix.content == b'ef'
        assert suffix.headers['content-range'] == 'bytes 4-5/6'
        assert suffix.headers['content-length'] == '2'


def test_unsatisfiable_range_returns_416_with_total_size(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class FakeSource:
        filename = 'fixture.mp4'; media_type = 'video/mp4'; size_bytes = 6
        def open(self, start=0): return iter([b'abcdef'[start:]])

    app = FastAPI(); app.include_router(backend.router)
    app.dependency_overrides[backend.get_current_user] = lambda: backend.User('range-user')
    monkeypatch.setattr(backend, 'get_source', lambda media_id, user: FakeSource())
    with TestClient(app) as client:
        ticket = client.post('/api/v1/providers/jellyfin/items/movie/download-token').json()
        response = client.get(ticket['download_url'], headers={'Authorization': 'Bearer ' + ticket['download_token'], 'Range': 'bytes=99-'})
        assert response.status_code == 416
        assert response.headers['content-range'] == 'bytes */6'


def test_production_refuses_in_memory_ticket_store(monkeypatch):
    import backend_downloads as backend
    monkeypatch.setenv('HOMEAV_ENV', 'production')
    monkeypatch.delenv('HOMEAV_REDIS_URL', raising=False)
    try:
        backend.build_ticket_store()
    except RuntimeError as exc:
        assert 'HOMEAV_REDIS_URL is required' in str(exc)
    else:
        raise AssertionError('Production must not use in-memory ticket storage')


def test_ticket_expiry(monkeypatch):
    import backend_downloads as backend
    now = [1_000]
    monkeypatch.setattr(backend.time, 'time', lambda: now[0])
    store = backend.TicketStore()
    token = store.issue('alice', 'movie-1')
    assert store.consume(token, 'alice', 'movie-1')
    now[0] += backend.TICKET_TTL_SECONDS + 1
    assert not store.consume(token, 'alice', 'movie-1')
