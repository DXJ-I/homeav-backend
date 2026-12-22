"""A hidden "film clock" track for HLS streams, so captions drawn by the apps stay on the picture.

A copied (not re-encoded) film can only be cut at its keyframes, so an HLS segment rarely starts exactly where
the playlist says it does. AVPlayer places the first segment it loads at the playlist's time, so after a resume
or a long seek its clock can be seconds away from the film's own - and captions timed by that clock are late or
early, "only sometimes". Nothing in AVPlayer's API reports the difference.

AVPlayer does get it right for subtitles that belong to the stream: those are tied to the timestamps inside the
segments. So the stream carries a subtitle track whose text is simply the film time in seconds. The app selects
it without displaying it, and each cue says "at this moment on the player's clock, the film is at N seconds".
The track is only added when the app asks for it (`clock=true`), and never for MPEG-TS, whose timestamps carry
an extra offset.

HomeAV draws captions itself, which it cannot do in Picture in Picture or on an AirPlay screen. For those the same
group can also carry the title's own text subtitles (`captions=true`). They are tied to the segments in the same way,
so they stay on the picture without any correction by the app, which selects one only while the picture is elsewhere.
"""
import re

STEP = 2
MAX_SECONDS = 24 * 60 * 60
DEFAULT_SECONDS = 6 * 60 * 60
_GROUP = 'homeav-clock'


def duration_of(item):
    """Whole seconds the track must cover, from Jellyfin's runtime (100 ns ticks), with some to spare."""
    sources = item.get('MediaSources') or [{}]
    ticks = item.get('RunTimeTicks') or sources[0].get('RunTimeTicks') or 0
    try: seconds = int(ticks) // 10_000_000
    except (TypeError, ValueError): seconds = 0
    return clamp(seconds + 60 if seconds > 0 else DEFAULT_SECONDS)


def clamp(seconds):
    try: seconds = int(seconds)
    except (TypeError, ValueError): return DEFAULT_SECONDS
    return max(STEP, min(seconds, MAX_SECONDS))


def add_to_master(master, seconds, captions=()):
    """The master playlist with the clock track, and the subtitle tracks numbered `captions`, offered (never chosen
    by default) on every variant."""
    if 'TYPE=SUBTITLES' in master or '#EXT-X-STREAM-INF:' not in master: return master
    def offer(name, uri):
        return (f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="{_GROUP}",NAME="{name}",LANGUAGE="zxx",'
                f'DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,URI="{uri}?d={clamp(seconds)}"')
    media = '\n'.join([offer(_GROUP, 'clock.m3u8')]
                      + [offer(f'homeav-captions-{int(i)}', f'captions-{int(i)}.m3u8') for i in captions])
    out, added = [], False
    for line in master.splitlines():
        if line.startswith('#EXT-X-STREAM-INF:'):
            if not added: out.append(media); added = True
            line = re.sub(r',?SUBTITLES="[^"]*"', '', line) + f',SUBTITLES="{_GROUP}"'
        out.append(line)
    return '\n'.join(out) + '\n'


def playlist(seconds, name='clock'):
    seconds = clamp(seconds)
    return ('#EXTM3U\n#EXT-X-VERSION:7\n'
            f'#EXT-X-TARGETDURATION:{seconds}\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n'
            f'#EXTINF:{seconds}.000,\n{name}.vtt?d={seconds}\n#EXT-X-ENDLIST\n')


def track(seconds):
    def stamp(t): return f'{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}.000'
    cues = (f'{stamp(t)} --> {stamp(t + STEP)}\n{t}\n' for t in range(0, clamp(seconds), STEP))
    return 'WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n' + '\n'.join(cues)


_STAMP = re.compile(r'(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})')


def captions(text, rate=1.0, offset=0.0):
    """A WebVTT file as a subtitle track of the stream: on the film's clock, and moved by
    `film time = subtitle time * rate + offset` when it was made for another release."""
    def moved(match):
        hours, minutes, seconds, fraction = match.groups()
        time = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction.ljust(3, '0')) / 1000
        ms = max(0, round((time * rate + offset) * 1000))
        return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}'
    out = []
    for line in text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if line.startswith('X-TIMESTAMP-MAP'): continue
        out.append(_STAMP.sub(moved, line) if '-->' in line else line)
    if not out or not out[0].startswith('WEBVTT'): out[:0] = ['WEBVTT', '']
    out.insert(1, 'X-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000')
    return '\n'.join(out)
