"""Whole-library catalogue and by-ID lookup used by AI recommendations."""
import providers


def _items(start, count):
    return [{'Id': f'i{n}', 'Name': f'Title {n}', 'Type': 'Movie' if n % 2 else 'Series', 'ProductionYear': 2000 + n % 20,
             'Genres': ['Drama', 'Crime', 'Thriller', 'Mystery', 'Extra'], 'CommunityRating': 7.5,
             'UserData': {'Played': n % 3 == 0, 'IsFavorite': n == 5, 'PlayCount': n % 3}}
            for n in range(start, start + count)]


def test_catalog_walks_every_page_and_keeps_play_state(monkeypatch):
    providers._catalog_cache.clear()
    total = 2_350
    calls = []
    def fake(path, params=None):
        calls.append(params)
        start = params['StartIndex']
        return {'Items': _items(start, min(params['Limit'], total - start)), 'TotalRecordCount': total}
    monkeypatch.setattr(providers, 'jellyfin', fake)
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')
    out = providers.native_jellyfin_catalog(user=None)
    assert out['total'] == total and len(calls) == 3                 # 1000 + 1000 + 350
    assert all(c['UserId'] == 'u1' and c['EnableImages'] == 'false' for c in calls)
    first = out['items'][0]
    assert first['id'] == 'i0' and first['played'] is True and first['play_count'] == 0
    assert len(first['genres']) == 4                                  # trimmed to keep the payload small
    assert out['items'][5]['favorite'] is True
    providers.native_jellyfin_catalog(user=None)
    assert len(calls) == 3                                            # served from the cache


def test_items_by_ids_keeps_order_and_rejects_bad_ids(monkeypatch):
    seen = {}
    def fake_in_order(ids, uid):
        seen['ids'] = ids
        return [{'Id': i, 'Name': i} for i in ids]
    monkeypatch.setattr(providers, '_items_in_order', fake_in_order)
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: None)
    out = providers.native_jellyfin_items_by_ids('b2,a1,b2,../etc,', user=None)
    assert seen['ids'] == ['b2', 'a1']
    assert [x['id'] for x in out['items']] == ['b2', 'a1'] and out['total'] == 2


def test_paged_catalog_returns_full_cards_for_iphone_and_ipad(monkeypatch):
    """The iOS app pages with offset/limit and decodes full MediaItem cards; the Apple TV call above is unchanged."""
    providers._catalog_cache.clear()
    calls = []
    def fake(path, params=None):
        calls.append(params)
        start = params['StartIndex']
        items = [{'Id': f'm{start + n}', 'Name': f'Film {start + n}', 'Type': 'Movie', 'Genres': ['Drama'],
                  'UserData': {'Played': n == 0, 'IsFavorite': n == 1, 'PlayCount': 2 if n == 0 else 0},
                  'DateCreated': '2026-01-02T10:00:00Z', 'Overview': 'x' * 600, 'ImageTags': {'Primary': 't'}}
                 for n in range(500 if start == 0 else 3)]
        return {'Items': items, 'TotalRecordCount': 503}
    monkeypatch.setattr(providers, 'jellyfin', fake)
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')
    out = providers.native_jellyfin_catalog(user=None, offset=0, limit=5000)
    assert out['total'] == 503 and len(out['items']) == 503 and out['start_index'] == 0
    assert all(c['EnableUserData'] == 'true' and 'EnableImages' not in c for c in calls)
    first = out['items'][0]
    assert first['played'] is True and first['play_count'] == 2 and out['items'][1]['favorite'] is True
    assert first['added'] == '2026-01-02' and len(first['overview']) == 400
    assert first['image_url'] and 'runtime_minutes' in first            # a full card, unlike the Apple TV rows
    page = providers.native_jellyfin_catalog(user=None, offset=500, limit=2000)
    assert [x['id'] for x in page['items']] == ['m500', 'm501', 'm502'] and page['total'] == 503
    assert len(calls) == 2                                               # second page served from the cache
