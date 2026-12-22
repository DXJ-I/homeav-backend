"""Seerr requests: series carry their seasons, duplicates and Seerr's bare 500s become clear answers."""
import io
import json
import urllib.error

import pytest
from fastapi import HTTPException

import providers


class Resp(io.BytesIO):
    def __init__(self, body=b'{}', status=201):
        super().__init__(body); self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): self.close()


@pytest.fixture
def seerr(monkeypatch):
    monkeypatch.setenv('SEERR_API_KEY', 'k')
    monkeypatch.setattr(providers, 'env', lambda k: 'http://seerr' if k == 'SEERR_URL' else '')
    state = {'details': {}, 'sent': [], 'reply': lambda req: Resp(b'{"id": 7}')}
    monkeypatch.setattr(providers, 'http_json', lambda url, headers=None, **k: state['details'])

    def urlopen(req, timeout=None):
        state['sent'].append(json.loads(req.data.decode()))
        return state['reply'](req)
    monkeypatch.setattr(providers.urllib.request, 'urlopen', urlopen)
    return state


def http_error(code, body):
    return urllib.error.HTTPError('http://seerr/api/v1/request', code, 'x', {}, io.BytesIO(json.dumps(body).encode()))


def test_movie_request_is_sent(seerr):
    assert providers.seerr_request('movie', '603') == {'id': 7}
    assert seerr['sent'] == [{'mediaType': 'movie', 'mediaId': 603, 'is4k': False}]


def test_series_request_carries_unrequested_seasons_and_tvdb_id(seerr):
    seerr['details'] = {'externalIds': {'tvdbId': 81189},
                        'seasons': [{'seasonNumber': 0}, {'seasonNumber': 1}, {'seasonNumber': 2}, {'seasonNumber': 3}],
                        'mediaInfo': {'status': 4, 'seasons': [{'seasonNumber': 1, 'status': 5}],
                                      'requests': [{'status': 2, 'seasons': [{'seasonNumber': 2}]},
                                                   {'status': 3, 'seasons': [{'seasonNumber': 3}]}]}}
    providers.seerr_request('tv', '1396')
    assert seerr['sent'] == [{'mediaType': 'tv', 'mediaId': 1396, 'is4k': False, 'seasons': [3], 'tvdbId': 81189}]


def test_series_without_details_asks_for_all_seasons(seerr):
    seerr['details'] = None
    providers.seerr_request('tv', '1396')
    assert seerr['sent'][0]['seasons'] == 'all'


@pytest.mark.parametrize('status', [2, 3, 5])
def test_movie_already_requested_or_available_is_409_without_posting(seerr, status):
    seerr['details'] = {'mediaInfo': {'status': status}}
    with pytest.raises(HTTPException) as exc:
        providers.seerr_request('movie', '1')
    assert exc.value.status_code == 409 and seerr['sent'] == []


def test_series_with_every_season_taken_is_409(seerr):
    seerr['details'] = {'seasons': [{'seasonNumber': 1}],
                        'mediaInfo': {'status': 2, 'requests': [{'status': 1, 'seasons': [{'seasonNumber': 1}]}]}}
    with pytest.raises(HTTPException) as exc:
        providers.seerr_request('tv', '5')
    assert exc.value.status_code == 409 and seerr['sent'] == []


@pytest.mark.parametrize('code,message,expected', [
    (500, 'Request for this media already exists.', 409),
    (500, 'No seasons available to request', 409),
    (403, 'Quota exceeded', 429),
    (403, 'Media is blacklisted', 403),
    (403, 'You do not have permission to make this request', 403),
    (401, '', 502),
    (500, 'Radarr: root folder not found', 502),
])
def test_seerr_failures_are_explained(seerr, code, message, expected):
    def reply(req): raise http_error(code, {'message': message})
    seerr['reply'] = reply
    with pytest.raises(HTTPException) as exc:
        providers.seerr_request('movie', '9')
    assert exc.value.status_code == expected
    if code == 500 and expected == 502:
        assert 'root folder' in exc.value.detail


def test_202_no_new_seasons_is_409(seerr):
    seerr['reply'] = lambda req: Resp(b'', status=202)
    with pytest.raises(HTTPException) as exc:
        providers.seerr_request('tv', '9')
    assert exc.value.status_code == 409


def test_bad_ids_are_rejected(seerr):
    for bad in ('abc', '0', '-4'):
        with pytest.raises(HTTPException) as exc:
            providers.seerr_request('movie', bad)
        assert exc.value.status_code == 400
