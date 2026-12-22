import providers
from fastapi import HTTPException


def test_request_search_uses_seerr_search_endpoint_and_maps_results(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL': 'http://seerr:5055'}.get(key, ''))
    monkeypatch.setenv('SEERR_API_KEY', 'secret')
    calls = []
    def fake_http_json(url, headers):
        calls.append((url, headers))
        return {'results': [
            {'id': 550, 'mediaType': 'movie', 'title': 'Fight Club', 'releaseDate': '1999-10-15', 'overview': 'A film', 'posterPath': '/poster.jpg'},
            {'id': 123, 'mediaType': 'tv', 'name': 'The Bear', 'firstAirDate': '2022-06-23'},
            {'id': 'bad', 'mediaType': 'movie', 'title': 'Invalid ID'},
        ]}
    monkeypatch.setattr(providers, 'http_json', fake_http_json)
    result = providers.search_request_media('Fight Club', user={'id': 'test'})
    assert 'query=Fight+Club' in calls[0][0]
    assert calls[0][1]['X-Api-Key'] == 'secret'
    assert result['results'][0]['id'] == 550
    assert result['results'][0]['media_type'] == 'movie'
    assert result['results'][0]['year'] == '1999'
    assert result['results'][0]['poster_url'] == 'https://image.tmdb.org/t/p/w185/poster.jpg'
    assert result['results'][1]['title'] == 'The Bear'
    assert len(result['results']) == 2


def test_request_search_requires_two_characters(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL': 'http://seerr:5055'}.get(key, ''))
    monkeypatch.setenv('SEERR_API_KEY', 'secret')
    try:
        providers.search_request_media(' x ', user={'id': 'test'})
        assert False, 'Expected validation error'
    except HTTPException as exc:
        assert exc.status_code == 400


def test_request_search_requires_seerr_configuration(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: '')
    monkeypatch.delenv('SEERR_API_KEY', raising=False)
    try:
        providers.search_request_media('Dune', user={'id': 'test'})
        assert False, 'Expected configuration error'
    except HTTPException as exc:
        assert exc.status_code == 503


def test_seerr_discover_maps_rows_and_infers_media_type(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL': 'http://seerr:5055'}.get(key, ''))
    monkeypatch.setenv('SEERR_API_KEY', 'secret')
    calls = []
    def fake_http_json(url, headers):
        calls.append(url)
        # /discover/tv rows carry no mediaType; the route supplies it.
        return {'results': [
            {'id': 1399, 'name': 'Severance', 'firstAirDate': '2022-02-18', 'posterPath': '/sev.jpg',
             'mediaInfo': {'status': 5}},
            {'id': 'bad', 'name': 'Broken'},
        ]}
    monkeypatch.setattr(providers, 'http_json', fake_http_json)
    result = providers.native_seerr_discover('tv', user={'id': 'test'})
    assert calls[0].startswith('http://seerr:5055/api/v1/discover/tv?')
    row = result['results'][0]
    assert row['id'] == 1399 and row['media_type'] == 'tv' and row['name'] == 'Severance'
    assert row['first_air_date'] == '2022-01-01'
    assert row['mediaInfo'] == {'status': 5}
    assert row['poster_url'] == 'https://image.tmdb.org/t/p/w342/sev.jpg'
    assert len(result['results']) == 1


def test_seerr_discover_rejects_unknown_category(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL': 'http://seerr:5055'}.get(key, ''))
    monkeypatch.setenv('SEERR_API_KEY', 'secret')
    try:
        providers.native_seerr_discover('everything', user={'id': 'test'})
        assert False, 'Expected validation error'
    except HTTPException as exc:
        assert exc.status_code == 400
