import providers


def test_watch_history_returns_recent_played_items(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'user-123')
    def fake_jellyfin(path, params=None):
        calls.append((path, params))
        return {'Items': [{'Id': 'movie-1', 'Name': 'Arrival', 'Type': 'Movie', 'Genres': ['Sci-Fi'], 'ProductionYear': 2016}], 'TotalRecordCount': 1}
    monkeypatch.setattr(providers, 'jellyfin', fake_jellyfin)
    result = providers.native_jellyfin_watch_history(user={'username': 'test'}, limit=100)
    assert result['total'] == 1
    assert result['items'][0]['name'] == 'Arrival'
    assert calls[0][0] == '/Users/user-123/Items'
    assert calls[0][1]['Filters'] == 'IsPlayed'
    assert calls[0][1]['Limit'] == 50


def test_watch_history_without_resolved_jellyfin_user_is_empty(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: None)
    result = providers.native_jellyfin_watch_history(user={'username': 'test'})
    assert result == {'items': [], 'total': 0, 'start_index': 0}
