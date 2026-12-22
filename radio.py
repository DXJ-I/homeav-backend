"""Music radio for both HomeAV apps, from the Navidrome library.

Apple TV: server-built stations
    The Apple TV asks for one batch at a time (``POST /providers/navidrome/radio``) and appends it to the
    queue as the current batch runs low, so a station plays for as long as the viewer listens. Five modes:

    * ``for_you``    favourites, most-played and recently played albums, and the profile's recent artists
    * ``song``       Song Radio from a seed track: similar artists, the artist's own songs, the same genre
    * ``deep_cuts``  tracks in the library that have never (or hardly ever) been played
    * ``genre``      a continuous flow through one genre (chosen, the seed's, or the profile's favourite)
    * ``sonic``      sonic analysis: tracks that *sound* like the seed (tempo, timbre, mood), with the seed
                     rolling forward so the station drifts naturally

iPhone and iPad: radio sources the app mixes itself
    The iOS app builds its five stations on the device from the listener's history, so it asks for raw
    material: the whole song library (``/library/songs``), random songs, similar songs, artist radio,
    AudioMuse-AI sonic neighbours (``/songs/{id}/sonic``) and scrobbling. Both apps share the AudioMuse
    status route.

AudioMuse-AI is reached through the Navidrome connection HomeAV already has: Navidrome's OpenSubsonic
``getSonicSimilarTracks`` (AudioMuse-AI-NV-plugin), then its similar-songs agents (``audiomuseai`` first in
``ND_AGENTS``). ``AUDIOMUSE_URL`` is only needed to call AudioMuse-AI's own API directly. Credentials stay on
this server, and every song passes the profile's music policy (explicit tracks are dropped for kids and teens).
"""
from __future__ import annotations

import os
import random
import time
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import auth
import providers
from providers import _TTLCache, _clean_music, _song_json, env, http_json, music_user, subsonic

router = APIRouter(prefix='/api/v1', tags=['radio'])

RadioMode = Literal['for_you', 'song', 'deep_cuts', 'genre', 'sonic']

MODES: list[dict] = [
    {'id': 'for_you', 'title': 'For You', 'subtitle': 'Favourites, most-played albums and the artists you have been listening to'},
    {'id': 'song', 'title': 'Song Radio', 'subtitle': 'Similar artists and the same genre as the song you choose'},
    {'id': 'deep_cuts', 'title': 'Deep Cuts', 'subtitle': 'Tracks in your library you have never played'},
    {'id': 'genre', 'title': 'Genre Flow', 'subtitle': 'A continuous stream through one genre'},
    {'id': 'sonic', 'title': 'Sonic Match', 'subtitle': 'Songs that sound alike, from AudioMuse-AI sonic analysis in Navidrome'},
]


class RadioRequest(BaseModel):
    mode: RadioMode
    seed_song_id: str | None = Field(default=None, max_length=256)
    genre: str | None = Field(default=None, max_length=120)
    # Songs already played or queued on this station and in the profile's recent history.
    exclude: list[str] = Field(default_factory=list, max_length=600)
    # The profile's recent listening, kept on the device per profile (Navidrome has one shared account).
    recent_artist_ids: list[str] = Field(default_factory=list, max_length=40)
    recent_genres: list[str] = Field(default_factory=list, max_length=12)
    size: int = Field(default=20, ge=5, le=50)


# ---------------------------------------------------------------- helpers

def _songs(entries) -> list[dict]:
    return [_song_json(x) for x in entries or [] if x.get('id') and not x.get('isVideo')]


def _random_songs(size: int, genre: str | None = None) -> list[dict]:
    params = {'size': min(max(size, 1), 500)}
    if genre: params['genre'] = genre
    return _songs((subsonic('getRandomSongs', params).get('randomSongs') or {}).get('song'))


def _album_songs(album_id: str) -> list[dict]:
    return _songs((subsonic('getAlbum', {'id': album_id}).get('album') or {}).get('song'))


def _album_ids(kind: str, size: int) -> list[str]:
    albums = (subsonic('getAlbumList2', {'type': kind, 'size': size}).get('albumList2') or {}).get('album') or []
    return [str(a['id']) for a in albums if a.get('id')]


def _artist_album_ids(artist_id: str) -> list[str]:
    albums = (subsonic('getArtist', {'id': artist_id}).get('artist') or {}).get('album') or []
    return [str(a['id']) for a in albums if a.get('id')]


def _starred_songs() -> list[dict]:
    return _songs((subsonic('getStarred2').get('starred2') or {}).get('song'))


def _song(song_id: str) -> dict | None:
    try:
        raw = subsonic('getSong', {'id': song_id}).get('song')
    except HTTPException:
        return None
    return _song_json(raw) if raw else None


def _parallel(fn, items, workers: int = 6) -> list:
    if not items: return []
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


def _safe(fn, *args, default=None):
    """Optional sources (similar songs, top songs, starred) must not fail a whole batch."""
    try:
        return fn(*args)
    except HTTPException:
        return [] if default is None else default


def _spread(songs: list[dict], size: int, exclude: set[str], rng: random.Random) -> list[dict]:
    """De-duplicated, excluded and spaced out: the same artist never plays twice in a row and appears at
    most three times per batch, so a station keeps moving."""
    seen: set[str] = set(exclude)
    unique = []
    for s in songs:
        if s['id'] in seen: continue
        seen.add(s['id']); unique.append(s)
    rng.shuffle(unique)
    out: list[dict] = []
    per_artist: Counter = Counter()
    deferred: list[dict] = []
    for s in unique:
        artist = (s.get('artistId') or s.get('artist') or '').lower()
        if artist and ((out and artist == (out[-1].get('artistId') or out[-1].get('artist') or '').lower()) or per_artist[artist] >= 3):
            deferred.append(s); continue
        out.append(s)
        if artist: per_artist[artist] += 1
        if len(out) >= size: return out
    for s in deferred:  # small libraries: fill with what is left rather than ending the station
        out.append(s)
        if len(out) >= size: break
    return out


def _seed(seed_id: str | None) -> dict | None:
    return _song(seed_id) if seed_id else None


# ---------------------------------------------------------------- modes

def _for_you(req: RadioRequest, rng: random.Random) -> list[dict]:
    sources = _parallel(
        lambda fn: fn(),
        [
            lambda: _safe(_starred_songs),
            lambda: _safe(_album_ids, 'frequent', 40),
            lambda: _safe(_album_ids, 'recent', 30),
            lambda: _safe(_album_ids, 'starred', 30),
        ],
    )
    starred = sources[0] if len(sources) > 0 else []
    albums = list(dict.fromkeys((sources[1] if len(sources) > 1 else []) + (sources[2] if len(sources) > 2 else []) + (sources[3] if len(sources) > 3 else [])))
    artist_albums = list(dict.fromkeys(a for ids in _parallel(lambda i: _safe(_artist_album_ids, i), req.recent_artist_ids[:8]) for a in ids))
    picks = rng.sample(albums, min(6, len(albums))) + rng.sample(artist_albums, min(5, len(artist_albums)))
    pool = list(starred) + [s for songs in _parallel(lambda i: _safe(_album_songs, i), list(dict.fromkeys(picks))) for s in songs]
    if len(pool) < req.size * 2:
        pool += _random_songs(req.size * 3)
    return pool


def _similar_artist_ids(artist_id: str, count: int = 8) -> list[str]:
    """Similar artists that are in the library (Navidrome only returns IDs for those)."""
    info = subsonic('getArtistInfo2', {'id': artist_id, 'count': count, 'includeNotPresent': 'false'}).get('artistInfo2') or {}
    return [str(a['id']) for a in info.get('similarArtist') or [] if a.get('id')]


def _song_radio(req: RadioRequest, rng: random.Random, seed: dict | None) -> list[dict]:
    """Artist- and genre-led, so it complements Sonic Match (which follows how songs actually sound)."""
    if not seed: raise HTTPException(400, 'Song Radio needs a song to start from.')
    artist_id = seed.get('artistId')
    similar_artists = _safe(_similar_artist_ids, artist_id) if artist_id else []
    def one_album_from(aid):
        albums = _safe(_artist_album_ids, aid)
        return _safe(_album_songs, rng.choice(albums)) if albums else []
    from_similar = [s for songs in _parallel(one_album_from, similar_artists[:6]) for s in songs]
    own = [s for a in (_safe(_artist_album_ids, artist_id)[:3] if artist_id else []) for s in _safe(_album_songs, a)]
    genre = _safe(_random_songs, req.size * 3, seed.get('genre')) if seed.get('genre') else []
    # Similar artists lead; the seed artist is a smaller share so it doesn't turn into an artist station.
    pool = from_similar + rng.sample(own, min(len(own), 6)) + genre
    return pool or _random_songs(req.size * 3)


def _deep_cuts(req: RadioRequest, rng: random.Random) -> list[dict]:
    raw = (subsonic('getRandomSongs', {'size': 500}).get('randomSongs') or {}).get('song') or []
    liked = {g.lower() for g in req.recent_genres}
    def score(x):
        plays = int(x.get('playCount') or 0)
        genre_bonus = 1 if liked and (x.get('genre') or '').lower() in liked else 0
        return (plays > 1, plays, -genre_bonus, rng.random())
    exclude = set(req.exclude)
    ranked = sorted((x for x in raw if x.get('id') and str(x.get('id')) not in exclude), key=score)
    unplayed = [x for x in ranked if int(x.get('playCount') or 0) <= 1]
    # Played tracks only join when the library has too few unplayed ones to fill a batch.
    pool = unplayed if len(unplayed) >= req.size else ranked
    return _songs(pool[: max(req.size * 3, 40)])


def _favourite_genre(req: RadioRequest) -> str | None:
    if req.recent_genres: return req.recent_genres[0]
    genres = (subsonic('getGenres').get('genres') or {}).get('genre') or []
    genres = [g for g in genres if (g.get('value') or '').strip()]
    return max(genres, key=lambda g: g.get('songCount') or 0)['value'] if genres else None


def _genre_flow(req: RadioRequest, seed: dict | None) -> tuple[list[dict], str | None]:
    genre = (req.genre or '').strip() or (seed or {}).get('genre') or _favourite_genre(req)
    if not genre: return _random_songs(req.size * 3), None
    songs = _random_songs(req.size * 4, genre)
    return (songs or _random_songs(req.size * 3)), genre


def _sonic_neighbours(seed_id: str, count: int) -> list[dict]:
    """Songs that sound like one track, closest first. Tries AudioMuse-AI's sonic similarity first (through
    Navidrome, or directly when AUDIOMUSE_URL is set), then Navidrome's similar songs (``getSimilarSongs2``,
    what Instant Mix uses, answered by AudioMuse-AI when ``audiomuseai`` is first in ND_AGENTS)."""
    count = min(max(count, 1), 200)
    mode = audiomuse_mode()
    sources = {'navidrome': [_sonic_via_navidrome, _sonic_via_audiomuse],
               'direct': [_sonic_via_audiomuse, _sonic_via_navidrome]}.get(mode, [])
    for source in sources:
        try:
            found = source(seed_id, count)
        except HTTPException:
            found = None
        if found and found[0]:
            return [s for s in found[0] if s['id'] != seed_id]
    raw = (subsonic('getSimilarSongs2', {'id': seed_id, 'count': count}).get('similarSongs2') or {}).get('song')
    return [s for s in _songs(raw) if s['id'] != seed_id]


def _sonic(req: RadioRequest, rng: random.Random, seed: dict | None, user=None) -> tuple[list[dict], dict | None]:
    """Returns the songs and the seed actually used (a favourite when the app sent none)."""
    if not seed:
        starred = _clean_music(user, _safe(_starred_songs)) if user is not None else _safe(_starred_songs)
        if starred:
            seed = rng.choice(starred)
        else:
            random_pool = _clean_music(user, _safe(_random_songs, 20)) if user is not None else _safe(_random_songs, 1)
            seed = random_pool[0] if random_pool else None
    if not seed: return [], None
    try:
        songs = _sonic_neighbours(seed['id'], req.size * 3)
    except HTTPException:
        songs = []
    if not songs:
        raise HTTPException(404, "Navidrome found no sonically similar songs for this track. Check that the AudioMuse-AI "
                                 "plugin is enabled with audiomuseai first in ND_AGENTS, and that AudioMuse-AI has analysed "
                                 "this song, or try another song.")
    return songs, seed


# ---------------------------------------------------------------- routes

@router.get('/providers/navidrome/radio/modes')
def radio_modes(user=Depends(music_user)):
    """The five Apple TV stations. All of them work through the Navidrome connection; Sonic Match gets its
    sonic analysis from AudioMuse-AI through Navidrome (or directly when AUDIOMUSE_URL is set)."""
    return {'modes': [{**mode, 'available': True, 'reason': None} for mode in MODES]}


@router.post('/providers/navidrome/radio')
def radio_batch(req: RadioRequest, user=Depends(music_user)):
    rng = random.Random()
    seed = _seed(req.seed_song_id)
    if seed and not providers.policy_for(user).allows_song({'explicit': seed.get('explicit')}):
        seed = None
    genre = None
    if req.mode == 'for_you':
        pool = _for_you(req, rng)
    elif req.mode == 'song':
        pool = _song_radio(req, rng, seed)
    elif req.mode == 'deep_cuts':
        pool = _deep_cuts(req, rng)
    elif req.mode == 'genre':
        pool, genre = _genre_flow(req, seed)
    else:
        pool, seed = _sonic(req, rng, seed, user=user)
    pool = _clean_music(user, pool)
    exclude = set(req.exclude) | ({seed['id']} if seed else set())
    if req.mode == 'sonic':
        # Sonic order matters: nearest neighbours first, only de-duplicated.
        songs = [s for s in dict((s['id'], s) for s in pool if s['id'] not in exclude).values()][: req.size]
    else:
        songs = _spread(pool, req.size, exclude, rng)
    if not songs:
        # A station never ends silently: top up from the whole library before giving up.
        songs = _spread(_clean_music(user, _random_songs(req.size * 3)), req.size, exclude, rng)
    return {'mode': req.mode, 'songs': songs, 'seed_song_id': seed['id'] if seed else None, 'genre': genre}


# ================================================================ iPhone / iPad radio sources

_SONG_PAGE = 500            # search3 page size
_SONG_CAP = 200_000         # safety valve for very large libraries
_INDEX_TTL = 600
_song_index_cache = _TTLCache(_INDEX_TTL)


def _clamp(value, low, high):
    return max(low, min(high, int(value)))


def _indexed_song(x):
    """A song for library-wide ranking: the normal song fields plus listening signals."""
    song = _song_json(x)
    try:
        song['playCount'] = max(0, int(x.get('playCount') or 0))
    except (TypeError, ValueError):
        song['playCount'] = 0
    song['starred'] = bool(x.get('starred'))
    song['played'] = x.get('played')            # ISO date of the last play (OpenSubsonic)
    return song


# ---------------------------------------------------------------- Whole song library

def _all_songs():
    """Every song in the library. Navidrome answers an empty search3 query with the full library, paged."""
    songs = []; offset = 0
    while offset < _SONG_CAP:
        page = subsonic('search3', {'query': '', 'songCount': _SONG_PAGE, 'songOffset': offset,
                                    'albumCount': 0, 'artistCount': 0}).get('searchResult3', {}).get('song', []) or []
        songs.extend(_indexed_song(x) for x in page)
        if len(page) < _SONG_PAGE: break
        offset += _SONG_PAGE
    return songs


@router.get('/providers/navidrome/library/songs')
def library_songs(user=Depends(music_user), offset: int = 0, limit: int = 5000):
    """The whole song library in pages of up to 5,000 (cached for ten minutes on the server)."""
    songs = _clean_music(user, _song_index_cache.get('songs', _all_songs))
    offset = max(0, int(offset)); limit = _clamp(limit, 1, 5000)
    return {'songs': songs[offset:offset + limit], 'total': len(songs), 'offset': offset}


# ---------------------------------------------------------------- Radio sources

@router.get('/providers/navidrome/radio/random')
def radio_random(user=Depends(music_user), count: int = 50, genre: str | None = None,
                 from_year: int | None = None, to_year: int | None = None):
    params = {'size': _clamp(count, 1, 500)}
    if genre and genre.strip(): params['genre'] = genre.strip()[:100]
    if from_year: params['fromYear'] = int(from_year)
    if to_year: params['toYear'] = int(to_year)
    songs = subsonic('getRandomSongs', params).get('randomSongs', {}).get('song', []) or []
    return {'songs': _clean_music(user, [_indexed_song(x) for x in songs])}


@router.get('/providers/navidrome/songs/{song_id}/similar')
def radio_similar_songs(song_id: str, user=Depends(music_user), count: int = 50):
    """Songs like this one from Navidrome's agents (Last.fm, Deezer, or AudioMuse-AI when installed).
    Empty when no agent knows the song; the app then falls back to library matching."""
    _check_id(song_id)
    try:
        songs = subsonic('getSimilarSongs', {'id': song_id, 'count': _clamp(count, 1, 200)}) \
            .get('similarSongs', {}).get('song', []) or []
    except HTTPException as exc:
        if exc.status_code == 503: raise
        songs = []
    return {'songs': _clean_music(user, [_indexed_song(x) for x in songs])}


@router.get('/providers/navidrome/artists/{artist_id}/radio')
def radio_artist(artist_id: str, user=Depends(music_user), count: int = 50):
    """Artist radio: this artist and similar artists (getSimilarSongs2), topped up with the artist's top songs."""
    _check_id(artist_id)
    count = _clamp(count, 1, 200)
    songs = []
    try:
        songs = subsonic('getSimilarSongs2', {'id': artist_id, 'count': count}) \
            .get('similarSongs2', {}).get('song', []) or []
    except HTTPException as exc:
        if exc.status_code == 503: raise
    if len(songs) < count // 2:
        try:
            artist = subsonic('getArtist', {'id': artist_id}).get('artist') or {}
            if artist.get('name'):
                top = subsonic('getTopSongs', {'artist': artist['name'], 'count': count}) \
                    .get('topSongs', {}).get('song', []) or []
                seen = {str(s.get('id')) for s in songs}
                songs += [s for s in top if str(s.get('id')) not in seen]
        except HTTPException as exc:
            if exc.status_code == 503: raise
    return {'songs': _clean_music(user, [_indexed_song(x) for x in songs])[:count]}


# ---------------------------------------------------------------- AudioMuse-AI sonic similarity

def _audiomuse_headers():
    headers = {'Accept': 'application/json'}
    token = os.getenv('AUDIOMUSE_API_TOKEN', '').strip()
    if token:
        headers['Authorization'] = 'Bearer ' + token
        headers['X-API-Key'] = token
    return headers


def _sonic_via_navidrome(song_id, count):
    """OpenSubsonic sonicSimilarity extension (AudioMuse-AI-NV-plugin). Returns (songs, scores) or None."""
    try:
        result = subsonic('getSonicSimilarTracks', {'id': song_id, 'count': count})
    except HTTPException:
        return None  # plugin not installed (404) or the server lacks the extension
    matches = result.get('sonicMatch') or (result.get('sonicSimilarTracks') or {}).get('sonicMatch') or []
    songs = []; scores = {}
    for match in matches:
        # The spec nests the track under `entry`; some servers flatten it into the match.
        entry = match.get('entry') if isinstance(match.get('entry'), dict) else match
        if not entry or not entry.get('id'): continue
        song = _indexed_song(entry)
        songs.append(song)
        if isinstance(match.get('similarity'), (int, float)) and match['similarity'] >= 0:
            scores[song['id']] = round(float(match['similarity']), 4)
    return songs, scores


def _sonic_via_navidrome_agent(song_id, count):
    """Navidrome's similar-songs agent. With AudioMuse-AI first in ND_AGENTS (the usual plugin setup),
    Navidrome answers getSimilarSongs from AudioMuse-AI's sonic analysis, so this works with no HomeAV
    settings even on plugin versions that don't expose getSonicSimilarTracks."""
    try:
        songs = subsonic('getSimilarSongs', {'id': song_id, 'count': count}).get('similarSongs', {}).get('song', []) or []
    except HTTPException:
        return None
    return [_indexed_song(x) for x in songs], {}


def _sonic_via_audiomuse(song_id, count):
    """AudioMuse-AI's own API. Its item IDs are the media server's IDs, so results map back to Navidrome songs."""
    base = env('AUDIOMUSE_URL')
    if not base: return None
    query = urllib.parse.urlencode({'item_id': song_id, 'n': count, 'eliminate_duplicates': 'true'})
    rows = http_json(base + '/api/similar_tracks?' + query, _audiomuse_headers())
    if isinstance(rows, dict): rows = rows.get('results') or rows.get('tracks') or []
    valid_rows = [(str(r.get('item_id') or ''), r.get('distance')) for r in (rows or []) if r.get('item_id')]
    indexed_by_id = {}
    with _song_index_cache._lock:
        hit = _song_index_cache._data.get('songs')
        if hit and time.time() - hit[0] < _song_index_cache.ttl:
            indexed_by_id = {s['id']: s for s in hit[1]}
    missing_ids = list(dict.fromkeys(iid for iid, _ in valid_rows if iid not in indexed_by_id))
    def _fetch_one(iid):
        try:
            entry = subsonic('getSong', {'id': iid}).get('song') or {}
            return iid, (_indexed_song(entry) if entry else None)
        except HTTPException:
            return iid, None
    fetched = dict(_parallel(_fetch_one, missing_ids, workers=6)) if missing_ids else {}
    songs = []; scores = {}
    for item_id, distance in valid_rows:
        song = indexed_by_id.get(item_id) or fetched.get(item_id)
        if not song: continue
        songs.append(song)
        if isinstance(distance, (int, float)):
            scores[song['id']] = round(1 / (1 + max(0.0, float(distance))), 4)
    return songs, scores


def audiomuse_mode():
    """How AudioMuse-AI is reached: 'navidrome' (plugin), 'direct' (AUDIOMUSE_URL) or None."""
    mode = os.getenv('HOMEAV_AUDIOMUSE_MODE', 'auto').strip().lower()
    if mode == 'off': return None
    if mode in ('navidrome', 'direct'): return mode
    return 'direct' if env('AUDIOMUSE_URL') else 'navidrome'


@router.get('/providers/navidrome/songs/{song_id}/sonic')
def radio_sonic(song_id: str, user=Depends(music_user), count: int = 30):
    """Songs that sound like this one, from AudioMuse-AI's analysis of the audio."""
    _check_id(song_id)
    count = _clamp(count, 1, 100)
    mode = audiomuse_mode()
    attempts = {'navidrome': [_sonic_via_navidrome, _sonic_via_audiomuse, _sonic_via_navidrome_agent],
                'direct': [_sonic_via_audiomuse, _sonic_via_navidrome, _sonic_via_navidrome_agent]}.get(mode, [])
    for attempt in attempts:
        try:
            found = attempt(song_id, count)
        except HTTPException:
            continue
        if found is None: continue
        songs, scores = found
        if not songs: continue
        allowed = [s for s in _clean_music(user, songs) if s['id'] != song_id]
        source = {_sonic_via_navidrome: 'audiomuse-navidrome', _sonic_via_audiomuse: 'audiomuse'}.get(attempt, 'navidrome-agent')
        return {'songs': allowed, 'scores': {s['id']: scores[s['id']] for s in allowed if s['id'] in scores},
                'source': source}
    raise HTTPException(503, 'AudioMuse-AI sonic analysis is not available. Install the AudioMuse-AI plugin in '
                             'Navidrome, or set AUDIOMUSE_URL, and run a full analysis in AudioMuse-AI.')


@router.get('/providers/audiomuse/status')
def audiomuse_status(user=Depends(auth.get_current_user)):
    return audiomuse_status_payload()


_status_cache = _TTLCache(600)


def audiomuse_status_payload():
    result = _status_cache.get('audiomuse', _audiomuse_status)
    # Don't pin transient error/not_configured states for the full 10-minute TTL.
    if result.get('status') != 'connected':
        _status_cache.clear()
    return result


def _audiomuse_status():
    mode = audiomuse_mode()
    if mode is None:
        return {'name': 'audiomuse', 'status': 'not_configured', 'message': 'AudioMuse-AI is turned off (HOMEAV_AUDIOMUSE_MODE=off).'}
    if mode == 'direct':
        base = env('AUDIOMUSE_URL')
        if not base:
            return {'name': 'audiomuse', 'status': 'not_configured', 'message': 'HOMEAV_AUDIOMUSE_MODE=direct requires AUDIOMUSE_URL to be set.'}
        try:
            http_json(base + '/api/config', _audiomuse_headers())
        except HTTPException as exc:
            if exc.status_code != 404:
                return {'name': 'audiomuse', 'status': 'error', 'message': 'AudioMuse-AI did not answer at AUDIOMUSE_URL. Check the URL, token and Docker network.'}
        return {'name': 'audiomuse', 'status': 'connected', 'message': 'AudioMuse-AI API reachable; sonic radio uses it directly.'}
    # Through Navidrome: no HomeAV settings needed when Navidrome is connected to AudioMuse-AI.
    try:
        extensions = subsonic('getOpenSubsonicExtensions').get('openSubsonicExtensions') or []
    except HTTPException as exc:
        if exc.status_code == 503:
            return {'name': 'audiomuse', 'status': 'not_configured', 'message': exc.detail}
        extensions = []
    names = {str(e.get('name', '')).lower().replace('_', '').replace('-', '') for e in extensions if isinstance(e, dict)}
    if 'sonicsimilarity' in names:
        return {'name': 'audiomuse', 'status': 'connected', 'message': 'AudioMuse-AI via Navidrome (sonic similarity).'}
    # Not every plugin version advertises the extension: ask Navidrome directly with one library song.
    try:
        probe = subsonic('getRandomSongs', {'size': 1}).get('randomSongs', {}).get('song', []) or []
    except HTTPException:
        probe = []
    if probe:
        try:
            subsonic('getSonicSimilarTracks', {'id': probe[0].get('id'), 'count': 1})
            return {'name': 'audiomuse', 'status': 'connected', 'message': 'AudioMuse-AI via Navidrome (sonic similarity).'}
        except HTTPException:
            pass
        try:
            similar = subsonic('getSimilarSongs', {'id': probe[0].get('id'), 'count': 1}).get('similarSongs', {}).get('song', []) or []
            if similar:
                return {'name': 'audiomuse', 'status': 'connected',
                        'message': "Via Navidrome's similar-songs agents (AudioMuse-AI when it is first in ND_AGENTS)."}
        except HTTPException:
            pass
    return {'name': 'audiomuse', 'status': 'not_configured',
            'message': 'Navidrome did not return sonic matches. Check the AudioMuse-AI plugin (ND_AGENTS=audiomuseai,…) and that AudioMuse-AI has finished analysing the library.'}


# ---------------------------------------------------------------- Scrobbling

@router.post('/providers/navidrome/songs/{song_id}/scrobble')
def radio_scrobble(song_id: str, user=Depends(music_user), submission: bool = True):
    """`submission=false` marks "now playing"; `true` records a play (sent after half the song or 4 minutes)."""
    _check_id(song_id)
    params = {'id': song_id, 'submission': 'true' if submission else 'false'}
    if submission: params['time'] = int(time.time() * 1000)
    subsonic('scrobble', params)
    return {'status': 'ok'}


def _check_id(value):
    if not value or len(value) > 256 or any(c in value for c in '/\\?#'):
        raise HTTPException(400, 'Invalid identifier')
