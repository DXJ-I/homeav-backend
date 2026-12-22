import providers


def test_native_client_routes_are_registered():
    paths = {route.path for route in providers.router.routes}
    expected = {
        '/api/v1/providers/jellyfin/items',
        '/api/v1/providers/jellyfin/next-up',
        '/api/v1/providers/jellyfin/items/{series_id}/seasons',
        '/api/v1/providers/jellyfin/seasons/{season_id}/episodes',
        '/api/v1/providers/jellyfin/items/{item_id}/playback-token',
        '/api/v1/providers/navidrome/search',
        '/api/v1/providers/navidrome/albums',
        '/api/v1/providers/navidrome/artists',
        '/api/v1/providers/navidrome/albums/{album_id}/songs',
        '/api/v1/providers/navidrome/cover-art/{cover_art}',
        '/api/v1/providers/navidrome/songs/{song_id}/playback-token',
        '/api/v1/providers/navidrome/songs/{song_id}/lyrics',
        '/api/v1/providers/seerr/search',
        '/api/v1/providers/seerr/discover',
        '/api/v1/providers/seerr/requests',
    }
    assert expected <= paths


def test_provider_url_legacy_environment_aliases(monkeypatch):
    monkeypatch.delenv('JELLYFIN_URL', raising=False)
    monkeypatch.setenv('JELLYFIN_BASE_URL', 'http://jellyfin:8096/')
    assert providers.env('JELLYFIN_URL') == 'http://jellyfin:8096'


def test_playback_capability_route_streams_without_app_bearer(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import backend_downloads as backend

    class Source:
        filename = 'clip.mp4'
        media_type = 'video/mp4'
        size_bytes = 4
        def open(self, start=0):
            yield b'abcd'[start:]

    monkeypatch.setattr(backend, 'get_source', lambda media_id, user: Source())
    token = backend.tickets.issue('playback-user', 'clip-1')
    app = FastAPI()
    app.include_router(backend.router)
    with TestClient(app) as client:
        response = client.get('/api/v1/providers/playback/clip-1', headers={'X-Playback-Token': token})
    assert response.status_code == 200
    assert response.content == b'abcd'


def test_lyrics_payload_prefers_synced_and_applies_offset():
    payload = providers._lyrics_payload({'lyricsList': {'structuredLyrics': [
        {'synced': False, 'line': [{'value': 'Hello'}, {'value': 'World'}]},
        {'synced': True, 'offset': 500, 'line': [{'start': 1000, 'value': ' Hello '}, {'start': 62500, 'value': 'World'}]},
    ]}})
    assert payload['found'] is True
    assert payload['synced'].splitlines() == ['[00:01.50]Hello', '[01:03.00]World']
    assert payload['plain'] == 'Hello\nWorld'


def test_lyrics_payload_reports_not_found_when_empty():
    assert providers._lyrics_payload({})['found'] is False
    assert providers._lyrics_payload({'lyricsList': {'structuredLyrics': [{'synced': True, 'line': []}]}})['found'] is False


def test_lyrics_route_degrades_to_not_found_when_server_lacks_extension(monkeypatch):
    from fastapi import HTTPException
    def boom(*args, **kwargs):
        raise HTTPException(502, 'Navidrome/Subsonic request failed')
    monkeypatch.setattr(providers, 'subsonic', boom)
    assert providers.native_navidrome_song_lyrics('42', user=object())['found'] is False
