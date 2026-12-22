"""Subtitle timing: the film-clock track, and lining a downloaded subtitle up with an embedded one."""
import random

import stream_clock
import subtitle_sync


MASTER = ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="hvc1.2.4.L153"\nmain.m3u8?a=1\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=2\nmain.m3u8?a=2\n')


def test_clock_track_is_offered_but_never_chosen_by_default():
    out = stream_clock.add_to_master(MASTER, 100)
    assert out.count('#EXT-X-MEDIA:') == 1 and out.count('SUBTITLES="homeav-clock"') == 2
    assert 'DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,URI="clock.m3u8?d=100"' in out
    assert [line for line in out.splitlines() if line.startswith('main')] == ['main.m3u8?a=1', 'main.m3u8?a=2']


def test_clock_leaves_other_playlists_alone():
    assert stream_clock.add_to_master('#EXTM3U\n#EXTINF:3,\n0.mp4\n', 100) == '#EXTM3U\n#EXTINF:3,\n0.mp4\n'
    own = MASTER.replace('#EXT-X-STREAM', '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s"\n#EXT-X-STREAM', 1)
    assert stream_clock.add_to_master(own, 100) == own


def test_clock_text_is_the_film_time():
    track = stream_clock.track(3700)
    assert track.startswith('WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n00:00:00.000 --> 00:00:02.000\n0\n')
    assert '01:01:38.000 --> 01:01:40.000\n3698\n' in track
    assert '#EXTINF:3700.000,\nclock.vtt?d=3700' in stream_clock.playlist(3700)


def test_clock_length_is_bounded():
    assert stream_clock.duration_of({'RunTimeTicks': 72_000_000_000}) == 7260
    assert stream_clock.duration_of({}) == stream_clock.DEFAULT_SECONDS
    assert stream_clock.clamp('999999999') == stream_clock.MAX_SECONDS
    assert stream_clock.clamp('x') == stream_clock.DEFAULT_SECONDS and stream_clock.clamp(-5) == stream_clock.STEP


def test_subtitles_can_travel_in_the_stream():
    out = stream_clock.add_to_master(MASTER, 100, [2, 5])
    assert out.count('#EXT-X-MEDIA:') == 3 and out.count('DEFAULT=NO,AUTOSELECT=NO') == 3
    assert 'NAME="homeav-captions-5"' in out and 'URI="captions-5.m3u8?d=100"' in out
    assert '\ncaptions-5.vtt?d=100\n' in stream_clock.playlist(100, 'captions-5')


def test_stream_subtitles_are_on_the_film_clock():
    text = '\ufeffWEBVTT\r\n\r\n1\r\n00:10.500 --> 01:00:12,000 align:start\r\nAt 10:30.000 sharp\r\n'
    same = stream_clock.captions(text)
    assert same.startswith('WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n')
    assert '00:00:10.500 --> 01:00:12.000 align:start\nAt 10:30.000 sharp' in same
    assert '00:00:08.000 --> 01:00:09.500' in stream_clock.captions(text, offset=-2.5)
    assert '00:00:10.938 --> 01:02:42.500' in stream_clock.captions(text, rate=25 / 24)
    assert '00:00:00.000 -->' in stream_clock.captions(text, offset=-60)


def dialogue(seed, count=700):
    rng, time, cues = random.Random(seed), 40.0, []
    for _ in range(count):
        time += rng.choice([0.1, 0.2, 0.5, 1.5, 4, 9, 20]) * rng.uniform(0.7, 1.3)
        length = rng.uniform(0.9, 4.5)
        cues.append((time, time + length))
        time += length
    return cues


def translated(cues, rate=1.0, offset=0.0, seed=9):
    """The same scenes in another language and release: jittered, some lines dropped, some merged."""
    rng = random.Random(seed)
    moved = (((s - offset) / rate + rng.uniform(-0.08, 0.08), (e - offset) / rate + rng.uniform(-0.4, 0.4))
             for s, e in cues if rng.random() > 0.15)
    return sorted(cue for cue in moved if cue[0] > 0)   # a file has no cues before zero


def test_finds_a_shift():
    film = dialogue(1)
    for offset in (-42.0, -3.7, 1.25, 88.0):
        found = subtitle_sync.align(translated(film, offset=offset), film)
        assert found and found['rate'] == 1.0 and abs(found['offset'] - offset) < 0.06


def test_finds_a_wrong_frame_rate():
    film = dialogue(2)
    for rate in subtitle_sync.RATES[1:]:
        found = subtitle_sync.align(translated(film, rate=rate, offset=2.0), film)
        assert found and abs(found['rate'] - rate) < 1e-6 and abs(found['offset'] - 2.0) < 0.1


def test_leaves_a_good_subtitle_alone():
    film = dialogue(3)
    assert subtitle_sync.align(translated(film), film)['offset'] == 0.0


def test_does_not_guess_between_unrelated_tracks():
    for seed in range(10, 16):
        assert subtitle_sync.align(dialogue(seed), dialogue(seed + 100)) is None
    assert subtitle_sync.align(dialogue(1)[:10], dialogue(1)) is None


def test_reference_is_an_embedded_full_text_track_preferring_the_same_language():
    streams = [(2, 'eng', False, True, True), (3, 'fre', False, False, True), (4, 'eng', False, False, True),
               (5, 'eng', False, False, False), (6, 'eng', True, False, True), (7, 'eng', True, False, True)]
    assert subtitle_sync.reference_tracks(streams, 7) == [4, 3]


def test_parses_srt_and_vtt_times():
    text = 'WEBVTT\n\n00:01.500 --> 00:03.000\nHi\n\n01:00:00,250 --> 01:00:02,000 align:start\nLater\n'
    assert subtitle_sync.parse_times(text) == [(1.5, 3.0), (3600.25, 3602.0)]
