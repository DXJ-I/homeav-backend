"""Remote subtitle search/download contract tests."""
import io
import urllib.error
import pytest
import providers
from fastapi import HTTPException


def test_remote_subtitle_search_normalizes_provider_results(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: {'Id': item_id})
    monkeypatch.setattr(providers, 'jellyfin', lambda path, params=None: calls.append(path) or [{
        'Id': 'provider-id', 'Name': 'English WEB-DL', 'Language': 'eng',
        'Format': 'srt', 'ProviderName': 'OpenSubtitles', 'IsHashMatch': True,
        'DownloadCount': 42, 'CommunityRating': 9.1
    }])
    result = providers.native_jellyfin_remote_subtitles('item-1', 'eng', user=object())
    assert calls == ['/Items/item-1/RemoteSearch/Subtitles/eng']
    assert result['subtitles'][0] == {
        'id': 'provider-id', 'name': 'English WEB-DL', 'language': 'eng', 'format': 'SRT',
        'provider': 'OpenSubtitles', 'download_count': 42, 'is_hash_match': True,
        'community_rating': 9.1
    }


def test_remote_subtitle_search_rejects_invalid_language(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda *args, **kwargs: pytest.fail('must validate first'))
    with pytest.raises(HTTPException) as exc:
        providers.native_jellyfin_remote_subtitles('item-1', '../eng', user=object())
    assert exc.value.status_code == 400


def test_remote_subtitle_download_uses_jellyfin_post_and_refreshes_item(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: {'Id': item_id})
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return b''
    def fake_open(path, params=None, extra_headers=None, timeout=30, method='GET'):
        calls.append((path, params, method))
        return Response()
    monkeypatch.setattr(providers, 'jellyfin_open', fake_open)
    result = providers.native_jellyfin_download_remote_subtitle('item-1', 'sub-1', user=object())
    assert result['success'] is True and result['refreshed'] is True
    assert calls[0] == ('/Items/item-1/RemoteSearch/Subtitles/sub-1', None, 'POST')
    assert calls[1][0] == '/Items/item-1/Refresh'
    assert calls[1][2] == 'POST'
    assert calls[1][1]['ReplaceAllMetadata'] == 'false'


def test_remote_subtitle_download_reports_jellyfin_failure(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: {'Id': item_id})
    def fake_open(*args, **kwargs):
        raise urllib.error.HTTPError('https://jellyfin.invalid', 404, 'missing', {}, io.BytesIO())
    monkeypatch.setattr(providers, 'jellyfin_open', fake_open)
    with pytest.raises(HTTPException) as exc:
        providers.native_jellyfin_download_remote_subtitle('item-1', 'sub-1', user=object())
    assert exc.value.status_code == 502
    assert 'could not download' in exc.value.detail.lower()


def test_subtitle_normalization_handles_utf16_bom_srt_and_ass():
    srt = "1\r\n00:00:01,250 --> 00:00:03,500\r\nHello world!\r\n\r\n"
    utf16_raw = srt.encode('utf-16')
    decoded = providers._decode_subtitle_bytes(utf16_raw)
    vtt = providers._normalize_to_webvtt(decoded)
    assert vtt.startswith('WEBVTT\n\n')
    assert '00:00:01.250 --> 00:00:03.500' in vtt
    assert 'Hello world!' in vtt

    ass = "[Events]\nDialogue: 0,0:00:02.10,0:00:04.50,Default,,0,0,0,,{\\an8}Line one\\NLine two\n"
    vtt_ass = providers._normalize_to_webvtt(ass)
    assert '00:00:02.100 --> 00:00:04.500' in vtt_ass
    assert 'Line one\nLine two' in vtt_ass


def test_track_json_recognizes_downloaded_external_text_subtitles():
    srt_stream = {'Type': 'Subtitle', 'Index': 4, 'Language': 'eng', 'Codec': 'subrip', 'IsExternal': True, 'IsTextSubtitleStream': False}
    pgs_stream = {'Type': 'Subtitle', 'Index': 5, 'Language': 'eng', 'Codec': 'pgssub', 'IsTextSubtitleStream': False}
    assert providers._track_json(srt_stream)['text_based'] is True
    assert providers._track_json(srt_stream)['external'] is True
    assert providers._track_json(pgs_stream)['text_based'] is False


def test_subtitle_vtt_falls_back_to_srt_when_vtt_fails_or_is_empty(monkeypatch):
    item = {'Id': 'item-1', 'MediaSources': [{'Id': 'src-1', 'MediaStreams': [
        {'Type': 'Subtitle', 'Index': 4, 'Codec': 'srt', 'IsExternal': True, 'IsTextSubtitleStream': True}
    ]}]}
    calls = []
    class FakeResp:
        def __init__(self, payload): self._payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self._payload
    def fake_open(path, *args, **kwargs):
        calls.append(path)
        if path.endswith('Stream.vtt'):
            raise urllib.error.HTTPError('https://jf.invalid', 404, 'not found', {}, io.BytesIO())
        return FakeResp(b'1\n00:00:05,000 --> 00:00:08,000\nDownloaded subtitle\n')
    monkeypatch.setattr(providers, 'jellyfin_open', fake_open)
    resp = providers._subtitle_vtt('item-1', 4, item)
    assert b'WEBVTT' in resp.body
    assert b'00:00:05.000 --> 00:00:08.000' in resp.body
    assert b'Downloaded subtitle' in resp.body
    assert any(p.endswith('Stream.srt') for p in calls)
