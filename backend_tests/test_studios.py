"""Watch: films grouped by studio and series grouped by network, built from the cached catalogue."""
import providers


def _catalog(monkeypatch, rows):
    providers._catalog_cache.clear()
    def fake(path, params=None):
        assert 'Studios' in params['Fields']
        start = params['StartIndex']
        return {'Items': rows[start:start + params['Limit']], 'TotalRecordCount': len(rows)}
    monkeypatch.setattr(providers, 'jellyfin', fake)
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')


def _row(n, kind, studios, added='2026-01-01'):
    return {'Id': f'{kind[0].lower()}{n}', 'Name': f'{kind} {n}', 'Type': kind, 'DateCreated': added,
            'ImageTags': {'Primary': 't'}, 'Studios': [{'Name': s, 'Id': s} for s in studios]}


def test_studios_group_films_and_skip_series(monkeypatch):
    _catalog(monkeypatch, [
        _row(1, 'Movie', ['A24']), _row(2, 'Movie', ['a24 ', 'Plan B']), _row(3, 'Movie', ['Plan B'], added='2026-05-01'),
        _row(4, 'Movie', ['Solo Studio']), _row(5, 'Series', ['A24']), _row(6, 'Movie', ['Plan B']),
    ])
    out = providers.native_jellyfin_studios(user=None, type='movie')
    assert out['kind'] == 'studio'
    names = [(s['name'], s['count']) for s in out['studios']]
    assert names == [('Plan B', 3), ('A24', 2)]                   # case-insensitive, one-title studios dropped
    assert out['studios'][0]['items'][0]['id'] == 'm3'             # newest first for the artwork


def test_networks_and_full_listing(monkeypatch):
    _catalog(monkeypatch, [_row(1, 'Series', ['HBO']), _row(2, 'Series', ['HBO', 'HBO']), _row(3, 'Movie', ['HBO'])])
    out = providers.native_jellyfin_studios(user=None, type='network')
    assert out['kind'] == 'network' and out['studios'] == [{'name': 'HBO', 'count': 2, 'items': out['studios'][0]['items']}]
    page = providers.native_jellyfin_studio_items('hbo', user=None, type='series', sort='name')
    assert [x['id'] for x in page['items']] == ['s1', 's2'] and page['total'] == 2
    assert providers.native_jellyfin_studio_items('Nobody', user=None, type='series')['total'] == 0
