"""iPhone/iPad radio sources: the whole song library, similar songs, artist radio, AudioMuse-AI sonic
similarity, scrobbling and the AudioMuse-AI provider status. (The Apple TV stations are in test_radio.py.)"""
import pytest
from fastapi import HTTPException

import providers
import radio


def song(i, **extra):
    return {'id': str(i), 'title': f'Song {i}', 'artist': 'A', 'artistId': 'ar1', 'album': 'X', 'albumId': 'al1',
            'playCount': i if isinstance(i, int) else 'n/a', 'starred': i == 1, **extra}


def test_library_songs_walks_every_page(monkeypatch):
    calls = []

    def fake_subsonic(path, params=None):
        assert path == 'search3' and params['query'] == ''
        calls.append(params['songOffset'])
        offset = params['songOffset']
        count = 500 if offset < 1000 else 7
        return {'searchResult3': {'song': [song(offset + n) for n in range(count)]}}

    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    radio._song_index_cache.clear()
    page = radio.library_songs(user=None, offset=0, limit=5000)
    assert calls == [0, 500, 1000]
    assert page['total'] == 1007 and len(page['songs']) == 1007
    assert page['songs'][3]['playCount'] == 3 and page['songs'][1]['starred'] is True
    assert radio.library_songs(user=None, offset=1000, limit=5)['songs'][0]['id'] == '1000'


def test_sonic_prefers_navidrome_plugin_and_reads_nested_or_flat_matches(monkeypatch):
    monkeypatch.setattr(radio, 'env', lambda key: '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')

    def fake_subsonic(path, params=None):
        assert path == 'getSonicSimilarTracks' and params['id'] == 'seed'
        return {'sonicMatch': [{'entry': song(2), 'similarity': 0.91}, {**song(3), 'similarity': 0.8},
                               {'entry': song('seed'), 'similarity': 1.0}]}

    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    out = radio.radio_sonic('seed', user=None, count=10)
    assert [s['id'] for s in out['songs']] == ['2', '3']        # the seed itself is dropped
    assert out['scores'] == {'2': 0.91, '3': 0.8} and out['source'] == 'audiomuse-navidrome'


def test_sonic_uses_audiomuse_api_directly_when_configured(monkeypatch):
    monkeypatch.setattr(radio, 'env', lambda key: 'http://audiomuse:8000' if key == 'AUDIOMUSE_URL' else '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')
    monkeypatch.setenv('AUDIOMUSE_API_TOKEN', 'tok')
    seen = {}

    def fake_http_json(url, headers=None, data=None, method=None):
        seen['url'] = url; seen['headers'] = headers
        return [{'item_id': '7', 'title': 'Seven', 'author': 'A', 'distance': 0.25}, {'item_id': 'gone', 'distance': 0.3}]

    def fake_subsonic(path, params=None):
        assert path == 'getSong'
        if params['id'] == 'gone': raise HTTPException(404, 'missing')
        return {'song': song(7)}

    monkeypatch.setattr(radio, 'http_json', fake_http_json)
    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    out = radio.radio_sonic('seed', user=None, count=5)
    assert 'item_id=seed' in seen['url'] and 'n=5' in seen['url'] and '/api/similar_tracks?' in seen['url']
    assert seen['headers']['Authorization'] == 'Bearer tok'
    assert [s['id'] for s in out['songs']] == ['7'] and out['scores']['7'] == pytest.approx(0.8)
    assert out['source'] == 'audiomuse'


def test_sonic_reports_when_audiomuse_is_unavailable(monkeypatch):
    monkeypatch.setattr(radio, 'env', lambda key: '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')

    def no_plugin(path, params=None):
        raise HTTPException(404, 'not found')

    monkeypatch.setattr(radio, 'subsonic', no_plugin)
    with pytest.raises(HTTPException) as exc:
        radio.radio_sonic('seed', user=None)
    assert exc.value.status_code == 503 and 'AudioMuse' in exc.value.detail


def test_artist_radio_tops_up_with_top_songs(monkeypatch):
    def fake_subsonic(path, params=None):
        if path == 'getSimilarSongs2': return {'similarSongs2': {'song': [song(1)]}}
        if path == 'getArtist': return {'artist': {'name': 'A'}}
        if path == 'getTopSongs': return {'topSongs': {'song': [song(1), song(2), song(3)]}}
        raise AssertionError(path)

    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    out = radio.radio_artist('ar1', user=None, count=10)
    assert [s['id'] for s in out['songs']] == ['1', '2', '3']


def test_scrobble_sends_submission_and_time(monkeypatch):
    sent = {}
    monkeypatch.setattr(radio, 'subsonic', lambda path, params=None: sent.update(path=path, **params) or {})
    radio.radio_scrobble('42', user=None, submission=True)
    assert sent['path'] == 'scrobble' and sent['id'] == '42' and sent['submission'] == 'true' and sent['time'] > 0
    with pytest.raises(HTTPException):
        radio.radio_scrobble('../x', user=None)


def test_provider_status_includes_audiomuse(monkeypatch):
    monkeypatch.setattr(providers, 'provider_status', lambda name: {'name': name, 'status': 'not_configured', 'message': ''})
    monkeypatch.setattr(radio, 'audiomuse_status_payload',
                        lambda: {'name': 'audiomuse', 'status': 'connected', 'message': 'ok'})
    names = [p['name'] for p in providers.provider_connections(user=None)['providers']]
    assert names == ['jellyfin', 'seerr', 'navidrome', 'audiomuse']


def test_sonic_falls_back_to_navidromes_audiomuse_agent(monkeypatch):
    """Older plugin versions answer getSimilarSongs from AudioMuse-AI without getSonicSimilarTracks."""
    monkeypatch.setattr(radio, 'env', lambda key: '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')

    def fake_subsonic(path, params=None):
        if path == 'getSonicSimilarTracks': raise HTTPException(404, 'not found')
        if path == 'getSimilarSongs': return {'similarSongs': {'song': [song(5), song(6)]}}
        raise AssertionError(path)

    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    out = radio.radio_sonic('seed', user=None)
    assert [s['id'] for s in out['songs']] == ['5', '6'] and out['source'] == 'navidrome-agent'


def test_status_detects_audiomuse_through_navidrome_without_settings(monkeypatch):
    monkeypatch.setattr(radio, 'env', lambda key: '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')
    calls = []

    def fake_subsonic(path, params=None):
        calls.append(path)
        if path == 'getOpenSubsonicExtensions': return {'openSubsonicExtensions': [{'name': 'songLyrics'}]}
        if path == 'getRandomSongs': return {'randomSongs': {'song': [song(1)]}}
        if path == 'getSonicSimilarTracks': return {'sonicMatch': []}   # endpoint exists only with the plugin
        raise AssertionError(path)

    monkeypatch.setattr(radio, 'subsonic', fake_subsonic)
    radio._status_cache.clear()
    status = radio.audiomuse_status_payload()
    assert status['status'] == 'connected' and 'Navidrome' in status['message']
    assert calls == ['getOpenSubsonicExtensions', 'getRandomSongs', 'getSonicSimilarTracks']
    radio._status_cache.clear()
