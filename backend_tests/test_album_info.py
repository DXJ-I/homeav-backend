"""Album page details: notes, label, release type, discs; optional extras never break the page."""
import pytest
from fastapi import HTTPException

import providers


ALBUM = {'id': 'al1', 'name': 'Kind of Blue', 'artist': 'Miles Davis', 'artistId': 'ar1', 'year': 1997,
         'songCount': 6, 'duration': 2760, 'playCount': 12, 'genre': 'Jazz',
         'originalReleaseDate': {'year': 1959}, 'recordLabels': [{'name': 'Columbia'}, {'name': 'Columbia'}],
         'releaseTypes': ['Album'], 'isCompilation': False,
         'song': [{'id': 's1', 'discNumber': 1}, {'id': 's2', 'discNumber': 2}]}


@pytest.fixture(autouse=True)
def clear_cache():
    providers._artist_cache._data.clear() if hasattr(providers._artist_cache, '_data') else None
    yield


def fake_subsonic(album=ALBUM, notes='<p>A landmark.</p> <a href="x">Read more on Last.fm</a>', info_error=False):
    def call(path, params=None):
        if path == 'getAlbum': return {'album': album}
        if path == 'getAlbumInfo2':
            if info_error: raise HTTPException(502, 'no info')
            return {'albumInfo': {'notes': notes, 'lastFmUrl': 'https://last.fm/x'}}
        raise AssertionError(path)
    return call


class User: id = 'u'


def test_album_profile_shape(monkeypatch):
    monkeypatch.setattr(providers, 'subsonic', fake_subsonic())
    out = providers._album_profile('al1')
    assert out['originalYear'] == 1959 and out['recordLabels'] == ['Columbia'] and out['releaseTypes'] == ['Album']
    assert out['notes'] == 'A landmark.' and out['discCount'] == 2 and out['playCount'] == 12
    assert out['artistId'] == 'ar1' and out['genres'] == ['Jazz']


def test_missing_notes_do_not_fail(monkeypatch):
    monkeypatch.setattr(providers, 'subsonic', fake_subsonic(info_error=True))
    out = providers._album_profile('al1')
    assert out['notes'] is None and out['name'] == 'Kind of Blue'


def test_unknown_album_is_404(monkeypatch):
    monkeypatch.setattr(providers, 'subsonic', fake_subsonic(album={}))
    with pytest.raises(HTTPException) as exc:
        providers._album_profile('nope')
    assert exc.value.status_code == 404


def test_song_json_carries_disc_number():
    assert providers._song_json({'id': 1, 'title': 'So What', 'discNumber': 2, 'track': 1})['discNumber'] == 2
