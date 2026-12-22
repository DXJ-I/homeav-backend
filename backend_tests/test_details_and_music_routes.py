"""Cast/crew details for films and series, and playlist/genre/artist routes for the music player."""
import pytest
import providers
from fastapi import HTTPException

MOVIE = {
    'Id': 'm1', 'Name': 'Heat', 'Type': 'Movie', 'Overview': 'A heist.', 'ProductionYear': 1995,
    'Genres': ['Crime'], 'ImageTags': {'Primary': 'p1'}, 'RunTimeTicks': 170 * 600_000_000,
    'PremiereDate': '1995-12-15T00:00:00.0000000Z', 'Taglines': ['A Los Angeles crime saga'],
    'Studios': [{'Name': 'Regency'}], 'ProductionLocations': ['United States'],
    'ProviderIds': {'Imdb': 'tt0113277', 'Tmdb': '949', 'Empty': ''},
    'RemoteTrailers': [{'Url': 'https://youtu.be/x'}],
    'People': [
        {'Id': 'a1', 'Name': 'Al Pacino', 'Role': 'Vincent Hanna', 'Type': 'Actor', 'PrimaryImageTag': 't1'},
        {'Id': 'a2', 'Name': 'Robert De Niro', 'Role': 'Neil McCauley', 'Type': 'Actor'},
        {'Id': 'd1', 'Name': 'Michael Mann', 'Type': 'Director'},
        {'Id': 'w1', 'Name': 'Michael Mann', 'Type': 'Writer'},
        {'Id': 'p9', 'Name': 'Art Linson', 'Type': 'Producer'},
    ],
}


def test_details_include_cast_crew_and_extras(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: MOVIE)
    d = providers.native_jellyfin_details('m1', user=None)
    assert d['name'] == 'Heat' and d['runtime_minutes'] == 170
    assert [c['name'] for c in d['cast']] == ['Al Pacino', 'Robert De Niro']
    assert d['cast'][0]['role'] == 'Vincent Hanna'
    assert d['cast'][0]['image_url'] == '/api/v1/providers/jellyfin/items/a1/image?tag=t1'
    assert d['cast'][1]['image_url'] is None
    assert d['directors'] == ['Michael Mann'] and d['writers'] == ['Michael Mann'] and d['producers'] == ['Art Linson']
    assert d['tagline'] == 'A Los Angeles crime saga' and d['premiere_date'] == '1995-12-15'
    assert d['studios'] == ['Regency'] and d['countries'] == ['United States']
    assert d['external_ids'] == {'imdb': 'tt0113277', 'tmdb': '949'}
    assert d['trailer_url'] == 'https://youtu.be/x'
    assert d['status'] is None and d['season_count'] is None


def test_series_details_report_status_and_counts(monkeypatch):
    series = {'Id': 's1', 'Name': 'Show', 'Type': 'Series', 'Status': 'Continuing', 'ChildCount': 3,
              'RecursiveItemCount': 30, 'ImageTags': {}, 'People': []}
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: series)
    d = providers.native_jellyfin_details('s1', user=None)
    assert d['status'] == 'Continuing' and d['season_count'] == 3 and d['episode_count'] == 30
    assert d['cast'] == []


def test_cast_is_capped():
    people = [{'Id': f'a{i}', 'Name': f'Actor {i}', 'Type': 'Actor'} for i in range(80)]
    assert len(providers._media_details({'Id': 'x', 'Name': 'n', 'People': people})['cast']) == providers._CAST_LIMIT


def test_similar_returns_only_films_and_series(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')
    monkeypatch.setattr(providers, 'jellyfin', lambda path, params=None: {'Items': [
        {'Id': 'a', 'Name': 'A', 'Type': 'Movie', 'ImageTags': {}}, {'Id': 'b', 'Name': 'B', 'Type': 'Episode'}]})
    out = providers.native_jellyfin_similar('m1', user=None, limit=5)
    assert [i['id'] for i in out['items']] == ['a']


def test_similar_missing_item_is_empty(monkeypatch):
    def boom(path, params=None): raise HTTPException(404, 'nope')
    monkeypatch.setattr(providers, 'jellyfin', boom)
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: None)
    assert providers.native_jellyfin_similar('m1', user=None)['items'] == []


def test_person_profile_includes_filmography(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: {
        'Id': 'a1', 'Name': 'Al Pacino', 'Overview': 'Actor.', 'PremiereDate': '1940-04-25T00:00:00Z',
        'ProductionLocations': ['New York'], 'ImageTags': {'Primary': 't1'}})
    calls = []
    monkeypatch.setattr(providers, 'jellyfin', lambda path, params=None: calls.append(params) or
                        {'Items': [{'Id': 'm1', 'Name': 'Heat', 'ImageTags': {}}]})
    out = providers.native_jellyfin_person('a1', user=None)
    assert calls[0]['PersonIds'] == 'a1'
    assert out['birth_date'] == '1940-04-25' and out['birth_place'] == 'New York'
    assert out['filmography'][0]['name'] == 'Heat' and out['image_url'].endswith('?tag=t1')


def test_new_routes_registered():
    paths = {r.path for r in providers.router.routes}
    assert {
        '/api/v1/providers/jellyfin/items/{item_id}/details',
        '/api/v1/providers/jellyfin/items/{item_id}/similar',
        '/api/v1/providers/jellyfin/people/{person_id}',
        '/api/v1/providers/navidrome/playlists',
        '/api/v1/providers/navidrome/playlists/{playlist_id}/songs',
        '/api/v1/providers/navidrome/genres',
        '/api/v1/providers/navidrome/genres/albums',
        '/api/v1/providers/navidrome/artists/{artist_id}',
    } <= paths


def test_album_and_song_json_expose_genres():
    album = providers._album_json({'id': 1, 'name': 'A', 'genres': [{'name': 'Soul'}, {'name': 'Jazz'}, {'name': 'Soul'}]})
    assert album['genres'] == ['Soul', 'Jazz'] and album['genre'] == 'Soul'
    legacy = providers._album_json({'id': 2, 'name': 'B', 'genre': 'Rock; Blues'})
    assert legacy['genres'] == ['Rock', 'Blues']
    assert providers._album_json({'id': 3, 'name': 'C'})['genres'] == []
    assert providers._song_json({'id': 4, 'title': 'S', 'genre': 'Pop', 'albumId': 9})['albumId'] == '9'


def test_playlists_are_listed_sorted_and_cached(monkeypatch):
    providers._music_cache.clear()
    monkeypatch.setattr(providers, 'subsonic', lambda path, params=None: {'playlists': {'playlist': [
        {'id': 'p2', 'name': 'Zed', 'songCount': 3, 'coverArt': 'pl-p2', 'owner': 'me', 'public': True},
        {'id': 'p1', 'name': 'alpha', 'songCount': 1}]}})
    out = providers.native_navidrome_playlists(user=None)
    assert [p['name'] for p in out['playlists']] == ['alpha', 'Zed'] and out['total'] == 2
    assert out['playlists'][1]['coverArt'] == 'pl-p2' and out['playlists'][1]['public'] is True


def test_playlist_songs_keep_server_order(monkeypatch):
    monkeypatch.setattr(providers, 'subsonic', lambda path, params=None: {'playlist': {
        'id': 'p1', 'name': 'Mix', 'entry': [{'id': 's9', 'title': 'Z', 'track': 9}, {'id': 's1', 'title': 'A', 'track': 1}]}})
    out = providers.native_navidrome_playlist_songs('p1', user=None)
    assert [s['id'] for s in out['songs']] == ['s9', 's1'] and out['playlist']['name'] == 'Mix'


def test_genres_sorted_by_album_count(monkeypatch):
    providers._music_cache.clear()
    monkeypatch.setattr(providers, 'subsonic', lambda path, params=None: {'genres': {'genre': [
        {'value': 'Jazz', 'albumCount': 2, 'songCount': 20}, {'value': 'Soul', 'albumCount': 9, 'songCount': 90},
        {'value': '  ', 'albumCount': 50}]}})
    out = providers.native_navidrome_genres(user=None)
    assert [g['name'] for g in out['genres']] == ['Soul', 'Jazz']


def test_genre_albums_query_uses_by_genre(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, 'subsonic', lambda path, params=None: calls.append((path, params)) or
                        {'albumList2': {'album': [{'id': 1, 'name': 'A', 'genre': 'Hip-Hop/Rap'}]}})
    out = providers.native_navidrome_genre_albums(name='Hip-Hop/Rap', user=None)
    assert calls[0][1]['type'] == 'byGenre' and calls[0][1]['genre'] == 'Hip-Hop/Rap'
    assert out['albums'][0]['genre'] == 'Hip-Hop/Rap'
    with pytest.raises(HTTPException): providers.native_navidrome_genre_albums(name='  ', user=None)


def test_artist_profile_combines_bio_similar_top_songs_and_genres(monkeypatch):
    providers._artist_cache.clear()
    def fake(path, params=None):
        if path == 'getArtist':
            return {'artist': {'id': 'ar1', 'name': 'Nina Simone', 'coverArt': 'ar-1', 'album': [
                {'id': 'al1', 'name': 'I Put a Spell on You', 'songCount': 12, 'genres': [{'name': 'Jazz'}]},
                {'id': 'al2', 'name': 'Pastel Blues', 'songCount': 8, 'genres': [{'name': 'Jazz'}, {'name': 'Blues'}]}]}}
        if path == 'getArtistInfo2':
            return {'artistInfo2': {'biography': 'Legend &amp; icon. <a href="x">Read more on Last.fm</a>',
                                    'similarArtist': [{'id': 'ar2', 'name': 'Billie Holiday', 'albumCount': 4}]}}
        if path == 'getTopSongs':
            return {'topSongs': {'song': [{'id': 's1', 'title': 'Feeling Good'}]}}
        raise AssertionError(path)
    monkeypatch.setattr(providers, 'subsonic', fake)
    out = providers.native_navidrome_artist('ar1', user=None)
    assert out['biography'] == 'Legend & icon.' and out['genres'] == ['Jazz', 'Blues']
    assert out['similarArtists'][0]['name'] == 'Billie Holiday' and out['topSongs'][0]['title'] == 'Feeling Good'
    assert out['songCount'] == 20 and len(out['albums']) == 2


def test_artist_profile_survives_missing_extras(monkeypatch):
    providers._artist_cache.clear()
    def fake(path, params=None):
        if path == 'getArtist': return {'artist': {'id': 'ar1', 'name': 'X', 'album': []}}
        raise HTTPException(502, 'no extras')
    monkeypatch.setattr(providers, 'subsonic', fake)
    out = providers.native_navidrome_artist('ar1', user=None)
    assert out['biography'] is None and out['topSongs'] == [] and out['similarArtists'] == []


def test_unknown_artist_is_404(monkeypatch):
    providers._artist_cache.clear()
    monkeypatch.setattr(providers, 'subsonic', lambda path, params=None: {})
    with pytest.raises(HTTPException) as exc: providers.native_navidrome_artist('nope', user=None)
    assert exc.value.status_code == 404
