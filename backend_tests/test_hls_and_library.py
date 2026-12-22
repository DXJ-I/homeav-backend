"""Regression tests for thumbnails, full-library pagination and HLS playback."""
import pytest
import providers
import backend_downloads as bd
from fastapi import HTTPException


def test_media_item_artwork_url_uses_primary_tag_and_series_fallback():
    movie = providers._media_item({'Id': 'abc', 'Name': 'Dune', 'ImageTags': {'Primary': 't1'}})
    assert movie['image_url'] == '/api/v1/providers/jellyfin/items/abc/image?tag=t1'
    episode = providers._media_item({'Id': 'e1', 'Name': 'Pilot', 'ImageTags': {}, 'SeriesId': 's1', 'SeriesPrimaryImageTag': 'st'})
    assert episode['image_url'] == '/api/v1/providers/jellyfin/items/s1/image?tag=st'
    assert providers._media_item({'Id': 'x', 'Name': 'n', 'ImageTags': {}})['image_url'] is None


def test_library_filters_and_sorts_on_the_server(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, 'jellyfin', lambda path, params=None: calls.append(params) or {'Items': [], 'TotalRecordCount': 0})
    monkeypatch.setattr(providers, 'jellyfin_user_id', lambda: 'u1')
    providers.native_jellyfin_items(user=None, search=None, limit=50, start_index=100, type='series')
    assert calls[0]['IncludeItemTypes'] == 'Series' and calls[0]['StartIndex'] == 100 and calls[0]['SortBy'] == 'SortName'


def test_navidrome_albums_walk_every_page(monkeypatch):
    sizes = {0: 500, 500: 500, 1000: 137}
    def fake(path, params=None):
        n = sizes.get(params['offset'], 0)
        return {'albumList2': {'album': [{'id': str(params['offset'] + i), 'name': 'a'} for i in range(n)]}}
    monkeypatch.setattr(providers, 'subsonic', fake)
    providers._music_cache.clear()
    assert providers.native_navidrome_albums(user=None, sort='name', offset=0, limit=None)['total'] == 1137


def test_playlist_rewrite_strips_provider_credentials():
    text = '#EXTM3U\n#EXT-X-MAP:URI="http://jf:8096/Videos/abc/init.mp4?api_key=SECRET"\nhls1/main/0.mp4?api_key=SECRET&a=1\n'
    out = providers.rewrite_playlist(text, 'abc', 'http://jf:8096')
    assert 'SECRET' not in out and 'http://' not in out and 'hls1/main/0.mp4?a=1' in out


def test_playback_tokens_outlive_download_tickets():
    store = bd.TicketStore()
    store.issue('u', 'm'); store.issue('u', 'm', ttl=bd.PLAYBACK_TTL_SECONDS)
    expiries = sorted(v[2] for v in store._tickets.values())
    assert expiries[1] - expiries[0] > 3600


def test_stream_route_requires_matching_capability(monkeypatch):
    token = bd.tickets.issue('u1', 'abc', ttl=600)
    class Req:
        class url: query = ''
        headers = {}
    with pytest.raises(HTTPException) as exc:
        providers.jellyfin_hls_stream(token, 'other-item', 'master.m3u8', Req())
    assert exc.value.status_code == 403
    for bad in ('../x', 'a b', '/etc/passwd'):
        with pytest.raises(HTTPException) as exc:
            providers.jellyfin_hls_stream(token, 'abc', bad, Req())
        assert exc.value.status_code == 400


def test_master_params_apply_quality_audio_and_burned_subtitles():
    item = {'Id': 'abc', 'MediaSources': [{'Id': 's1'}]}
    q = providers.hls_master_params(item, 'dev', '720p', audio=2, subtitle=5, burn=True)
    assert q['MaxStreamingBitrate'] == '4000000' and q['MaxHeight'] == '720'
    assert q['AudioStreamIndex'] == '2' and q['SubtitleStreamIndex'] == '5' and q['SubtitleMethod'] == 'Encode'
    plain = providers.hls_master_params(item, 'dev', 'auto', subtitle=5, burn=False)
    assert 'SubtitleStreamIndex' not in plain and 'MaxHeight' not in plain
    compatible = providers.hls_master_params(item, 'dev', '720p', force_transcode=True)
    assert compatible['VideoCodec'] == 'h264' and compatible['AudioCodec'] == 'aac'
    assert compatible['SegmentContainer'] == 'ts' and compatible['VideoProfile'] == 'main'
    assert compatible['AllowVideoStreamCopy'] == 'false'
    assert compatible['AllowAudioStreamCopy'] == 'false' and compatible['EnableAutoStreamCopy'] == 'false'
    assert compatible['TranscodingMaxAudioChannels'] == '2'


def test_playback_options_split_audio_and_text_vs_image_subtitles(monkeypatch):
    streams = [{'Type': 'Audio', 'Index': 1, 'Language': 'eng', 'DisplayTitle': 'English'},
               {'Type': 'Subtitle', 'Index': 2, 'Language': 'eng', 'IsTextSubtitleStream': True},
               {'Type': 'Subtitle', 'Index': 3, 'Language': 'fre', 'Codec': 'pgs', 'IsTextSubtitleStream': False}]
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: {'Id': i, 'MediaSources': [{'Id': 's1', 'MediaStreams': streams}]})
    out = providers.native_jellyfin_playback_options('abc', user=None)
    assert len(out['audio']) == 1
    assert [t['text_based'] for t in out['subtitles']] == [True, False]
    assert out['qualities'][0]['id'] == 'auto'


def test_playback_ticket_carries_preferences_in_stream_url(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: {'Id': i, 'Type': 'Movie'})
    class U: id = 'u1'
    t = providers.native_jellyfin_playback_ticket('abc', user=U(), quality='720p', audio=1, subtitle=3, burn=True)
    assert t.stream_url.endswith('master.m3u8?quality=720p&audio=1&subtitle=3&burn=1')
    t = providers.native_jellyfin_playback_ticket('abc', user=U(), quality='nonsense', audio=None, subtitle=3, burn=False)
    assert t.stream_url.endswith('?quality=auto')
    t = providers.native_jellyfin_playback_ticket('abc', user=U(), quality='720p', compatibility=True)
    assert t.stream_url.endswith('master.m3u8?quality=720p&compatibility=1')


def test_4k_hdr_quality_presets_keep_high_resolution_and_request_hdr():
    item = {'Id': 'abc', 'MediaSources': [{'Id': 's1'}]}
    q4k = providers.hls_master_params(item, 'dev', '4k')
    assert q4k['MaxHeight'] == '2160' and int(q4k['MaxStreamingBitrate']) >= 100_000_000
    assert 'VideoRange' not in q4k
    hdr = providers.hls_master_params(item, 'dev', '4khdr')
    assert hdr['MaxHeight'] == '2160' and hdr['VideoRange'] == 'HDR'
    assert hdr['AllowVideoStreamCopy'] == 'true'
    dv = providers.hls_master_params(item, 'dev', '4kdv')
    assert dv['MaxHeight'] == '2160' and dv['VideoRange'] == 'DOVI' and dv['AllowVideoStreamCopy'] == 'true'


def test_playback_options_expose_4k_hdr_quality(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: {'Id': i, 'MediaSources': [{'Id': 's1', 'MediaStreams': []}]})
    options = providers.native_jellyfin_playback_options('abc', user=None)
    ids = {x['id'] for x in options['qualities']}
    assert {'4k', '4khdr', '4kdv', 'original'} <= ids


def test_playback_segments_normalize_jellyfin_ticks(monkeypatch):
    monkeypatch.setattr(providers, 'jellyfin_item', lambda item_id, fields=None: {'Id': item_id})
    monkeypatch.setattr(providers, 'jellyfin', lambda path: {'Items': [
        {'Type': 'Intro', 'StartTicks': 100_000_000, 'EndTicks': 250_000_000},
        {'Type': 'Credits', 'StartTicks': 8_000_000_000, 'EndTicks': 9_000_000_000},
        {'Type': 'Unknown', 'StartTicks': 1, 'EndTicks': 2},
    ]})
    result = providers.native_jellyfin_playback_segments('movie-1', user=None)
    assert result['segments'] == [
        {'kind': 'intro', 'start': 10.0, 'end': 25.0},
        {'kind': 'outro', 'start': 800.0, 'end': 900.0},
    ]


# ---- Source analysis, fallback tiers and audio planning -------------------------------------------------

def _item(video=None, audio=None, **source):
    streams = []
    if video: streams.append({'Type': 'Video', 'Index': 0, **video})
    if audio: streams.append({'Type': 'Audio', 'Index': 1, **audio})
    return {'Id': 'abc', 'MediaSources': [{'Id': 's1', 'MediaStreams': streams, **source}]}


def test_hi10_h264_is_never_copied():
    item = _item({'Codec': 'h264', 'Profile': 'High 10', 'BitDepth': 10, 'Height': 1080}, {'Codec': 'aac', 'Channels': 2})
    assert providers.video_copy_blockers(item)
    p = providers.hls_master_params(item, 'dev')
    assert p['AllowVideoStreamCopy'] == 'false' and p['MaxVideoBitDepth'] == '8'


def test_plain_hevc_hdr_is_copied_and_dolby_vision_p7_is_not():
    hevc = _item({'Codec': 'hevc', 'Profile': 'Main 10', 'BitDepth': 10, 'Height': 2160, 'VideoRangeType': 'HDR10'},
                 {'Codec': 'eac3', 'Channels': 6})
    assert providers.video_copy_blockers(hevc) == []
    p = providers.hls_master_params(hevc, 'dev')
    assert p['AllowVideoStreamCopy'] == 'true' and p['MaxVideoBitDepth'] == '10'
    dv7 = _item({'Codec': 'hevc', 'Profile': 'Main 10', 'BitDepth': 10, 'DvProfile': 7, 'VideoRangeType': 'DOVIWithEL'})
    assert providers.video_copy_blockers(dv7)
    assert providers.hls_master_params(dv7, 'dev')['AllowVideoStreamCopy'] == 'false'


def test_surround_audio_that_needs_encoding_becomes_eac3_not_aac():
    item = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'truehd', 'Channels': 8})
    p = providers.hls_master_params(item, 'dev')
    assert p['AudioCodec'].split(',')[0] == 'eac3' and p['AudioBitRate'] == '640000'
    stereo = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'flac', 'Channels': 2})
    q = providers.hls_master_params(stereo, 'dev')
    assert q['AudioCodec'].split(',')[0] == 'aac' and q['AudioBitRate'] == '256000'
    copyable = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'eac3', 'Channels': 6})
    assert 'AudioBitRate' not in providers.hls_master_params(copyable, 'dev')


def test_mp3_is_not_a_pass_through_audio_codec():
    assert 'mp3' not in providers.hls_master_params(_item(), 'dev')['AudioCodec'].split(',')


def test_fallback_tiers_step_down_in_quality():
    item = _item({'Codec': 'hevc', 'Height': 2160}, {'Codec': 'dts', 'Channels': 6})
    t1 = providers.hls_master_params(item, 'dev', 'auto', fallback=1)
    assert t1['VideoCodec'] == 'h264' and t1['SegmentContainer'] == 'ts' and t1['MaxHeight'] == '1080'
    assert t1['AllowVideoStreamCopy'] == 'false' and t1['TranscodingMaxAudioChannels'] == '6'
    assert int(t1['MaxStreamingBitrate']) == 20_000_000
    t2 = providers.hls_master_params(item, 'dev', 'auto', fallback=2)
    assert t2['MaxHeight'] == '720' and t2['TranscodingMaxAudioChannels'] == '2'
    assert int(t2['MaxStreamingBitrate']) <= 8_000_000
    assert providers.hls_master_params(item, 'dev', 'compat')['VideoCodec'] == 'h264'


def test_auto_quality_default_allows_uhd_remux_bitrates():
    assert int(providers.hls_master_params(_item(), 'dev')['MaxStreamingBitrate']) >= 100_000_000


def test_ticket_reports_plan_and_fallback_tier(monkeypatch):
    item = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'dts', 'Channels': 6}, Bitrate=8_000_000)
    item['Type'] = 'Movie'
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: item)
    class U: id = 'u1'
    t = providers.native_jellyfin_playback_ticket('abc', user=U())
    assert t.plan == 'Direct video · converting audio'
    t = providers.native_jellyfin_playback_ticket('abc', user=U(), quality='1080p', fallback=1)
    assert t.stream_url.endswith('master.m3u8?quality=1080p&fallback=1') and 'Compatibility' in t.plan


def test_source_summary_reads_like_a_spec_line():
    item = _item({'Codec': 'hevc', 'Width': 3840, 'Height': 2160, 'VideoRangeType': 'HDR10'}, {'Codec': 'eac3', 'Channels': 6})
    assert providers.source_summary(item) == '4K · HEVC · HDR10 · Dolby Digital+ 5.1'


def test_transcodes_always_carry_an_explicit_video_bitrate():
    item = _item({'Codec': 'hevc', 'Height': 2160}, {'Codec': 'dts', 'Channels': 6})
    t1 = providers.hls_master_params(item, 'dev', 'auto', fallback=1)
    assert int(t1['VideoBitRate']) < 20_000_000
    t2 = providers.hls_master_params(item, 'dev', 'auto', fallback=2)
    assert int(t2['VideoBitRate']) < 8_000_000
    assert 'VideoBitRate' not in providers.hls_master_params(_item({'Codec': 'hevc', 'Height': 2160, 'Profile': 'Main 10', 'BitDepth': 10}), 'dev')
    capped = providers.hls_master_params(_item({'Codec': 'h264', 'Height': 1080}), 'dev', '720p')
    assert int(capped['VideoBitRate']) < 4_000_000
    hi10 = providers.hls_master_params(_item({'Codec': 'h264', 'Profile': 'High 10', 'BitDepth': 10, 'Height': 2160}), 'dev')
    assert int(hi10['VideoBitRate']) <= 40_000_000


def test_mp4_with_apple_codecs_is_direct_played(monkeypatch):
    item = _item({'Codec': 'h264', 'Height': 1080, 'CodecTag': 'avc1'}, {'Codec': 'aac', 'Channels': 2},
                 Container='mov,mp4,m4a,3gp,3g2,mj2', Path='/media/Film.mp4', Bitrate=8_000_000,
                 DefaultAudioStreamIndex=1)
    item['Type'] = 'Movie'
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: item)
    class U: id = 'u1'
    t = providers.native_jellyfin_playback_ticket('abc', user=U())
    assert t.mode == 'direct' and t.plan == 'Direct play'
    assert t.stream_url.endswith('/abc/stream.mp4') and t.audio_index == 1
    # Asking for HLS explicitly (the client's fallback) or a lower quality goes through Jellyfin.
    assert providers.native_jellyfin_playback_ticket('abc', user=U(), direct=False).mode == 'hls'
    assert providers.native_jellyfin_playback_ticket('abc', user=U(), quality='720p').mode == 'hls'


def test_direct_play_blockers_send_files_to_jellyfin():
    mkv = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'aac'}, Container='matroska,webm', Path='/m/a.mkv')
    assert providers.direct_play_blocker(mkv) == 'container is not MP4/M4V/MOV'
    dts = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'dts', 'Channels': 6}, Container='mp4', Path='/m/a.mp4')
    assert 'DTS' in providers.direct_play_blocker(dts)
    hev1 = _item({'Codec': 'hevc', 'Height': 2160, 'CodecTag': 'hev1'}, {'Codec': 'eac3'}, Container='mp4', Path='/m/a.mp4')
    assert 'hev1' in providers.direct_play_blocker(hev1)
    hvc1 = _item({'Codec': 'hevc', 'Height': 2160, 'CodecTag': 'hvc1', 'BitDepth': 10}, {'Codec': 'eac3'}, Container='mp4', Path='/m/a.m4v')
    assert providers.direct_play_blocker(hvc1) is None
    assert providers._direct_container(hvc1) == 'm4v'
    # Untagged HEVC and interlaced video play as sound over a black picture in AVPlayer (iOS and tvOS).
    untagged = _item({'Codec': 'hevc', 'Height': 1080}, {'Codec': 'aac'}, Container='mp4', Path='/m/a.mp4')
    assert 'HEVC' in providers.direct_play_blocker(untagged)
    interlaced = _item({'Codec': 'h264', 'Height': 480, 'IsInterlaced': True}, {'Codec': 'aac'}, Container='mp4', Path='/m/a.mp4')
    assert providers.direct_play_blocker(interlaced) == 'interlaced video'


def test_audio_language_preference_picks_track_and_keeps_direct_only_for_default(monkeypatch):
    streams = [{'Type': 'Video', 'Index': 0, 'Codec': 'h264', 'Height': 1080},
               {'Type': 'Audio', 'Index': 1, 'Codec': 'aac', 'Language': 'eng'},
               {'Type': 'Audio', 'Index': 2, 'Codec': 'aac', 'Language': 'fre'}]
    item = {'Id': 'abc', 'Type': 'Movie', 'MediaSources': [{'Id': 's1', 'MediaStreams': streams, 'Container': 'mp4',
                                                           'Path': '/m/a.mp4', 'DefaultAudioStreamIndex': 1}]}
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: item)
    class U: id = 'u1'
    english = providers.native_jellyfin_playback_ticket('abc', user=U(), audio_language='en')
    assert english.mode == 'direct' and english.audio_index == 1
    french = providers.native_jellyfin_playback_ticket('abc', user=U(), audio_language='fr')
    assert french.mode == 'hls' and french.audio_index == 2 and 'audio=2' in french.stream_url


def test_direct_stream_proxies_byte_ranges_without_ffmpeg(monkeypatch):
    item = _item({'Codec': 'h264', 'Height': 1080}, {'Codec': 'aac'}, Container='mp4', Path='/m/a.mp4')
    lookups = []
    monkeypatch.setattr(providers, 'jellyfin_item', lambda i, f=None: lookups.append(i) or item)
    providers._direct_sources.clear()
    calls = []
    class Upstream:
        status = 206
        headers = {'Content-Type': 'video/mp4', 'Content-Length': '100', 'Content-Range': 'bytes 0-99/5000'}
        def read(self, n): return b''
        def close(self): pass
    def fake_open(path, query, headers, attempts=3):
        calls.append((path, query, headers)); return Upstream()
    monkeypatch.setattr(providers, '_open_stream_upstream', fake_open)
    token = bd.tickets.issue('u1', 'abc', ttl=600)
    class Req:
        class url: query = ''
        headers = {'range': 'bytes=0-99'}
    providers.jellyfin_hls_stream(token, 'abc', 'stream.mp4', Req())
    providers.jellyfin_hls_stream(token, 'abc', 'stream.mp4', Req())
    path, query, headers = calls[0]
    assert path == '/Videos/abc/stream' and query['Static'] == 'true' and query['MediaSourceId'] == 's1'
    assert headers == {'Range': 'bytes=0-99'}
    assert lookups == ['abc']   # the media source is cached between range requests
