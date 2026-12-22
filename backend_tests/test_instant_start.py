"""Instant-start playback: per-ticket stream sessions, HLS warm-up, explicit stop, first-byte relay."""
import io
import urllib.parse

import pytest
from fastapi import HTTPException

import backend_downloads as bd
import providers


def _item(container='matroska,webm', path='/m/a.mkv'):
    streams = [{'Type': 'Video', 'Index': 0, 'Codec': 'h264', 'Height': 1080},
               {'Type': 'Audio', 'Index': 1, 'Codec': 'aac', 'Channels': 2}]
    return {'Id': 'abc', 'Type': 'Movie',
            'MediaSources': [{'Id': 's1', 'MediaStreams': streams, 'Container': container, 'Path': path,
                              'DefaultAudioStreamIndex': 1}]}


class U:
    id = 'u1'


class Req:
    def __init__(self, query=''):
        self.url = type('url', (), {'query': query})
        self.headers = {}


class Upstream(io.BytesIO):
    status = 200

    def __init__(self, body=b'', ctype='application/vnd.apple.mpegurl'):
        super().__init__(body)
        self.headers = {'Content-Type': ctype}

    def __enter__(self): return self
    def __exit__(self, *a): self.close()


MASTER = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmain.m3u8?PlaySessionId=p&api_key=SECRET\n'
MEDIA = ('#EXTM3U\n#EXT-X-MAP:URI="hls1/main/-1.mp4?x=1"\n'
         '#EXTINF:6.0,\nhls1/main/0.mp4?x=1\n#EXTINF:6.0,\nhls1/main/1.mp4?x=1\n#EXTINF:4.5,\nhls1/main/2.mp4?x=1\n#EXT-X-ENDLIST\n')


def test_segment_at_picks_the_segment_containing_the_resume_point():
    assert providers._segment_at(MEDIA, 0) == 'hls1/main/0.mp4?x=1'
    assert providers._segment_at(MEDIA, 5.9) == 'hls1/main/0.mp4?x=1'
    assert providers._segment_at(MEDIA, 6.0) == 'hls1/main/1.mp4?x=1'
    assert providers._segment_at(MEDIA, 13) == 'hls1/main/2.mp4?x=1'
    assert providers._segment_at(MEDIA, 9999) == 'hls1/main/2.mp4?x=1'   # past the end: last segment
    assert providers._segment_at('#EXTM3U\n', 0) is None


def test_master_playlist_reuses_the_ticket_session_without_another_lookup(monkeypatch):
    lookups = []
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: lookups.append(i) or _item())
    ticket = providers.native_jellyfin_playback_ticket('abc', user=U(), quality='1080p')
    assert ticket.mode == 'hls' and lookups == ['abc']
    query = ticket.stream_url.split('?', 1)[1]
    seen = []

    def fake_open(path, query, headers, attempts=3):
        seen.append(dict(urllib.parse.parse_qsl(query)))
        return Upstream(MASTER.encode())
    monkeypatch.setattr(providers, '_open_stream_upstream', fake_open)
    monkeypatch.setattr(providers, 'env', lambda k: 'http://jf:8096' if k == 'JELLYFIN_URL' else '')
    first = providers.jellyfin_hls_stream(ticket.playback_token, 'abc', 'master.m3u8', Req(query))
    providers.jellyfin_hls_stream(ticket.playback_token, 'abc', 'master.m3u8', Req(query))
    assert lookups == ['abc']                                      # no second Jellyfin item lookup
    assert seen[0]['PlaySessionId'] == seen[1]['PlaySessionId']    # one session per ticket
    assert seen[0]['MaxHeight'] == '1080'
    assert b'SECRET' not in first.body
    # Different preferences on the same token are honoured, not answered from the stored session.
    providers.jellyfin_hls_stream(ticket.playback_token, 'abc', 'master.m3u8', Req('quality=720p'))
    assert seen[2]['MaxHeight'] == '720' and lookups == ['abc']


def test_warm_start_walks_to_the_resume_segment(monkeypatch):
    opened = []

    def fake_open(path, params=None, extra_headers=None, timeout=30, method='GET'):
        opened.append((path, params))
        if path.endswith('master.m3u8'): return Upstream(MASTER.encode())
        if path.endswith('main.m3u8'): return Upstream(MEDIA.encode())
        return Upstream(b'x' * 10, 'video/mp4')
    monkeypatch.setattr(providers, 'jellyfin_open', fake_open)
    assert providers._warm_hls('abc', {'PlaySessionId': 'p', 'DeviceId': 'd'}, start=7.0) is True
    assert [p for p, _ in opened] == ['/Videos/abc/master.m3u8', '/Videos/abc/main.m3u8', '/Videos/abc/hls1/main/1.mp4']
    assert opened[0][1]['PlaySessionId'] == 'p' and opened[2][1] == 'x=1'


def test_warm_start_failures_are_swallowed(monkeypatch):
    def boom(*a, **k): raise OSError('down')
    monkeypatch.setattr(providers, 'jellyfin_open', boom)
    assert providers._warm_hls('abc', {'PlaySessionId': 'p', 'DeviceId': 'd'}) is False


def test_ticket_warm_flag_starts_the_session_at_the_resume_point(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: _item())
    warmed = []
    monkeypatch.setattr(providers, '_warm_hls_async', lambda item_id, params, start=0.0: warmed.append((item_id, params, start)))
    providers.native_jellyfin_playback_ticket('abc', user=U())
    assert warmed == []
    ticket = providers.native_jellyfin_playback_ticket('abc', user=U(), start=1234.5, warm=True)
    assert warmed[0][0] == 'abc' and warmed[0][2] == 1234.5
    assert providers._stream_session(ticket.playback_token)['params'] is warmed[0][1]
    # A direct-play file needs no warming: there is no transcode session to start.
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: _item('mov,mp4', '/m/a.mp4'))
    direct = providers.native_jellyfin_playback_ticket('abc', user=U(), warm=True)
    assert direct.mode == 'direct' and len(warmed) == 1


def test_stop_ends_the_jellyfin_session_for_this_ticket_only(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: _item())
    ticket = providers.native_jellyfin_playback_ticket('abc', user=U())
    params = providers._stream_session(ticket.playback_token)['params']
    stopped = []
    monkeypatch.setattr(providers, '_stop_hls_session', lambda p: stopped.append(p) or True)
    with pytest.raises(HTTPException) as exc:
        providers.jellyfin_stop_stream('not-a-token', 'abc')
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException):
        providers.jellyfin_stop_stream(ticket.playback_token, 'other')
    assert providers.jellyfin_stop_stream(ticket.playback_token, 'abc').status_code == 204
    assert stopped == [params]
    providers.jellyfin_stop_stream(ticket.playback_token, 'abc')       # idempotent
    assert len(stopped) == 1


def test_subtitles_use_the_ticket_item(monkeypatch):
    lookups = []
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: lookups.append(i) or _item())
    ticket = providers.native_jellyfin_playback_ticket('abc', user=U())
    paths = []
    # A file without any lines counts as not ready yet, and the next address is tried.
    vtt = b'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n'
    monkeypatch.setattr(providers, 'jellyfin_open',
                        lambda path, *a, **k: paths.append(path) or Upstream(vtt, 'text/vtt'))
    out = providers.jellyfin_hls_stream(ticket.playback_token, 'abc', 'subtitles/3.vtt', Req())
    assert b'00:00:01.000 --> 00:00:02.000\nHello' in out.body and paths == ['/Videos/abc/s1/Subtitles/3/0/Stream.vtt'] and lookups == ['abc']


def test_relay_passes_the_first_bytes_on_immediately():
    class Slow:
        def __init__(self): self.calls = []; self.closed = False
        def read1(self, n): self.calls.append(('read1', n)); return b'head'
        def read(self, n):
            self.calls.append(('read', n))
            return b'body' if len(self.calls) == 2 else b''
        def close(self): self.closed = True
    up = Slow()
    assert b''.join(providers._relay(up, 1000)) == b'headbody'
    assert up.calls[0][0] == 'read1' and up.closed


def test_session_store_is_bounded(monkeypatch):
    providers._stream_sessions.clear()
    for n in range(providers._STREAM_SESSION_LIMIT + 20):
        providers._remember_stream_session(f't{n}', {'Id': n})
    assert len(providers._stream_sessions) == providers._STREAM_SESSION_LIMIT
    assert providers._stream_session('t0') is None and providers._stream_session(f't{providers._STREAM_SESSION_LIMIT + 19}')
