"""Contract tests for server-side provider connection diagnostics."""
import providers
from fastapi import HTTPException


def test_jellyfin_reports_missing_configuration(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: '' if key in ('JELLYFIN_URL', 'JELLYFIN_API_KEY') else '')
    result = providers.provider_status('jellyfin')
    assert result['status'] == 'not_configured'
    assert 'JELLYFIN_URL' in result['message']
    assert 'JELLYFIN_API_KEY' in result['message']


def test_jellyfin_checks_authenticated_system_endpoint(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'JELLYFIN_URL':'http://jellyfin:8096', 'JELLYFIN_API_KEY':'secret'}.get(key, ''))
    calls = []
    def fake_http_json(url, headers):
        calls.append((url, headers))
        return {'ServerName':'Jellyfin'}
    monkeypatch.setattr(providers, 'http_json', fake_http_json)
    result = providers.provider_status('jellyfin')
    assert result['status'] == 'connected'
    assert calls[0][0] == 'http://jellyfin:8096/System/Info'
    assert calls[0][1]['X-Emby-Token'] == 'secret'


def test_seerr_reports_bad_api_key_as_actionable_error(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL':'http://seerr:5055'}.get(key, ''))
    monkeypatch.setenv('SEERR_API_KEY', 'bad-key')
    def fake_http_json(url, headers):
        assert url == 'http://seerr:5055/api/v1/status'
        assert headers['X-Api-Key'] == 'bad-key'
        raise HTTPException(502, 'Media provider rejected its configured credentials')
    monkeypatch.setattr(providers, 'http_json', fake_http_json)
    result = providers.provider_status('seerr')
    assert result['status'] == 'error'
    assert 'credentials' in result['message'].lower()


def test_seerr_missing_key_explains_server_side_auth(monkeypatch):
    monkeypatch.setattr(providers, 'env', lambda key: {'SEERR_URL':'http://seerr:5055'}.get(key, ''))
    monkeypatch.delenv('SEERR_API_KEY', raising=False)
    result = providers.provider_status('seerr')
    assert result['status'] == 'not_configured'
    assert 'Jellyfin sign-in' in result['message']
    assert 'API key' in result['message']
