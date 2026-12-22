"""Continuous radio: five modes, exclusion, artist spacing, explicit filtering and Sonic Match via Navidrome."""
import pytest
from fastapi import HTTPException

import radio


def song(i, artist='A', genre='Rock', plays=0, explicit=False):
    entry = {'id': f's{i}', 'title': f'T{i}', 'artist': artist, 'artistId': f'ar-{artist}', 'album': 'X',
             'albumId': 'al1', 'genre': genre, 'playCount': plays}
    if explicit: entry['explicitStatus'] = 'explicit'
    return entry


class FakeSubsonic:
    """Answers the Subsonic calls radio makes from a fixed little library."""
    def __init__(self, library):
        self.library = library
        self.similar = library[3:9]
        self.sonic = None          # None: Navidrome without the AudioMuse-AI plugin endpoint
        self.calls = []

    def __call__(self, path, params=None):
        self.calls.append((path, params or {}))
        by_id = {s['id']: s for s in self.library}
        if path == 'getRandomSongs':
            genre = (params or {}).get('genre')
            songs = [s for s in self.library if not genre or s.get('genre') == genre]
            return {'randomSongs': {'song': songs[: params['size']]}}
        if path == 'getSong':
            if params['id'] not in by_id: raise HTTPException(404, 'missing')
            return {'song': by_id[params['id']]}
        if path == 'getStarred2':
            return {'starred2': {'song': self.library[:2]}}
        if path == 'getAlbumList2':
            return {'albumList2': {'album': [{'id': 'al1'}]}}
        if path == 'getAlbum':
            return {'album': {'song': self.library}}
        if path == 'getArtist':
            return {'artist': {'album': [{'id': 'al1'}]}}
        if path == 'getSonicSimilarTracks':
            if self.sonic is None: raise HTTPException(404, 'getSonicSimilarTracks not found')
            return {'sonicMatch': [{'entry': s, 'similarity': 0.9} for s in self.sonic]}
        if path == 'getSimilarSongs2':
            return {'similarSongs2': {'song': self.similar}}
        if path == 'getArtistInfo2':
            return {'artistInfo2': {'similarArtist': [{'id': 'ar-B', 'name': 'B'}, {'name': 'Not in library'}]}}
        if path == 'getTopSongs':
            return {'topSongs': {'song': self.library[:3]}}
        if path == 'getGenres':
            return {'genres': {'genre': [{'value': 'Jazz', 'songCount': 2}, {'value': 'Rock', 'songCount': 40}]}}
        raise AssertionError(path)


@pytest.fixture
def library(monkeypatch):
    songs = [song(i, artist='ABCDEFGH'[i % 8], genre='Jazz' if i % 5 == 0 else 'Rock', plays=i % 3)
             for i in range(40)]
    fake = FakeSubsonic(songs)
    monkeypatch.setattr(radio, 'subsonic', fake)
    monkeypatch.setattr(radio, 'env', lambda key: '')
    monkeypatch.setenv('HOMEAV_AUDIOMUSE_MODE', 'auto')
    return fake


def batch(**kw):
    return radio.radio_batch(radio.RadioRequest(**kw), user=None)


def test_all_five_modes_work_through_navidrome_alone():
    modes = radio.radio_modes(user=None)['modes']
    assert [m['id'] for m in modes] == ['for_you', 'song', 'deep_cuts', 'genre', 'sonic']
    assert all(m['available'] for m in modes)


@pytest.mark.parametrize('mode', ['for_you', 'deep_cuts', 'genre'])
def test_every_mode_returns_a_full_spaced_batch(library, mode):
    out = batch(mode=mode, size=12)
    ids = [s['id'] for s in out['songs']]
    assert len(ids) == 12 and len(set(ids)) == 12
    artists = [s['artist'] for s in out['songs']]
    assert all(a != b for a, b in zip(artists, artists[1:]))   # never the same artist twice in a row


def test_excluded_songs_never_come_back(library):
    excluded = [f's{i}' for i in range(30)]
    out = batch(mode='for_you', size=8, exclude=excluded)
    assert not set(s['id'] for s in out['songs']) & set(excluded)


def test_song_radio_needs_a_seed_and_skips_it(library):
    with pytest.raises(HTTPException):
        batch(mode='song', size=6)
    out = batch(mode='song', seed_song_id='s4', size=6)
    assert 's4' not in [s['id'] for s in out['songs']] and out['seed_song_id'] == 's4'


def test_deep_cuts_prefer_unplayed_tracks(library):
    out = batch(mode='deep_cuts', size=10)
    assert all(s['id'] in {x['id'] for x in library.library if x['playCount'] <= 1} for s in out['songs'])


def test_genre_flow_uses_seed_genre_then_favourite(library):
    seeded = batch(mode='genre', seed_song_id='s5', size=5)     # s5 is Jazz
    assert seeded['genre'] == 'Jazz' and all(s['genre'] == 'Jazz' for s in seeded['songs'])
    favourite = batch(mode='genre', size=5)                        # no seed or history: biggest genre
    assert favourite['genre'] == 'Rock'
    chosen = batch(mode='genre', genre='Jazz', size=5)
    assert chosen['genre'] == 'Jazz'


def test_explicit_tracks_are_removed_for_restricted_profiles(monkeypatch):
    songs = [song(i, artist=str(i), explicit=i % 2 == 0) for i in range(30)]
    monkeypatch.setattr(radio, 'subsonic', FakeSubsonic(songs))
    monkeypatch.setattr(radio, '_clean_music', lambda user, entries: [e for e in entries if not e.get('explicit')])
    out = batch(mode='genre', genre='Rock', size=10)
    assert out['songs'] and not any(s['explicit'] for s in out['songs'])


def test_song_radio_leads_with_similar_artists(library):
    out = batch(mode='song', seed_song_id='s0', size=10)
    paths = [p for p, _ in library.calls]
    assert 'getArtistInfo2' in paths and 'getSimilarSongs2' not in paths   # sonic similarity is Sonic Match's job
    assert out['songs']


def test_sonic_match_uses_navidrome_similar_songs_in_order(library):
    out = batch(mode='sonic', seed_song_id='s1', size=5, exclude=['s4'])
    params = dict(library.calls)['getSimilarSongs2']
    assert params['id'] == 's1'
    assert [s['id'] for s in out['songs']] == ['s3', 's5', 's6', 's7', 's8']    # closest first, excluded dropped


def test_sonic_match_explains_when_navidrome_has_no_sonic_results(library):
    library.similar = []
    with pytest.raises(HTTPException) as err:
        batch(mode='sonic', seed_song_id='s1', size=5)
    assert err.value.status_code == 404 and 'ND_AGENTS' in err.value.detail


def test_sonic_match_without_a_seed_starts_from_a_favourite(library):
    out = batch(mode='sonic', size=5)
    assert out['seed_song_id'] in {'s0', 's1'} and len(out['songs']) == 5


def test_sonic_match_prefers_audiomuse_sonic_similarity_when_navidrome_has_it(library):
    library.sonic = library.library[20:26]
    out = batch(mode='sonic', seed_song_id='s1', size=5)
    paths = [p for p, _ in library.calls]
    assert 'getSonicSimilarTracks' in paths and 'getSimilarSongs2' not in paths
    assert [s['id'] for s in out['songs']] == ['s20', 's21', 's22', 's23', 's24']
