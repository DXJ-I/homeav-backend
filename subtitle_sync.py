"""Lines a downloaded subtitle up with a track that is known to fit the film.

Subtitles embedded in a file were timed for that exact file. A downloaded one often was not: it may start
seconds earlier or later, or have been timed at another frame rate and drift further out as the film goes on.
People speak at the same moments whatever the language, so comparing *when* the two tracks show text gives the
shift and the speed. Each track becomes one long integer (a bit per tenth of a second), which makes trying
thousands of shifts a matter of milliseconds with no extra dependencies.
"""
import bisect
import re

BIN = 0.1
MAX_SHIFT = 120.0
_FILM = 24000 / 1001
RATES = (1.0, 25 / _FILM, _FILM / 25, 24 / _FILM, _FILM / 24, 25 / 24, 24 / 25)
MIN_CUES = 20
MIN_SCORE = 0.40       # correlation of the two on/off patterns; unrelated tracks score about 0.1
MIN_MARGIN = 0.12      # how far the best shift must stand above the best shift elsewhere
_TIMING = re.compile(r'(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})')


def parse_times(vtt):
    """[(start, end)] of every cue, sorted."""
    def seconds(h, m, s, f): return int(h or 0) * 3600 + int(m) * 60 + int(s) + int((f + '00')[:3]) / 1000
    times = []
    for match in _TIMING.finditer(vtt or ''):
        g = match.groups()
        start, end = seconds(*g[:4]), seconds(*g[4:])
        # Karaoke, credits and signs can stay up for minutes and would drown out the dialogue.
        if 0 < end - start <= 12: times.append((start, end))
    return sorted(times)


def _count(value):
    return value.bit_count() if hasattr(value, 'bit_count') else bin(value).count('1')


def _mask(times, rate=1.0, lead=0):
    value = 0
    for start, end in times:
        first = int(round(start * rate / BIN)) + lead
        if first < 0: continue
        last = max(first + 1, int(round(end * rate / BIN)) + lead)
        value |= ((1 << (last - first)) - 1) << first
    return value


def _refine(times, reference, rate, offset):
    """Median distance between matching cue starts: the 0.1 s answer sharpened to about a frame."""
    starts = [s for s, _ in reference]
    residuals = []
    for start, _ in times:
        expected = start * rate + offset
        at = bisect.bisect_left(starts, expected)
        near = min(starts[max(0, at - 1):at + 1], key=lambda s: abs(s - expected), default=None)
        if near is not None and abs(near - expected) <= 0.6: residuals.append(near - expected)
    if len(residuals) < max(8, len(times) // 5): return offset
    residuals.sort()
    return offset + residuals[len(residuals) // 2]


def align(times, reference):
    """{'rate', 'offset', 'score'} such that `film time = subtitle time * rate + offset`, or None if unsure."""
    if len(times) < MIN_CUES or len(reference) < MIN_CUES: return None
    lead = int(MAX_SHIFT / BIN)
    shifts = 2 * lead + 1
    target = _mask(reference, lead=lead)
    target_count = _count(target)
    best = []
    for rate in RATES:
        source = _mask(times, rate)
        source_count = _count(source)
        total = max(target.bit_length(), source.bit_length() + shifts)
        spread = (source_count * (total - source_count) * target_count * (total - target_count)) ** 0.5
        if not spread: continue
        scores = [(total * _count((source << k) & target) - source_count * target_count) / spread for k in range(shifts)]
        peak = max(range(shifts), key=scores.__getitem__)
        rival = max((s for k, s in enumerate(scores) if abs(k - peak) > 1.5 / BIN), default=0.0)
        best.append((scores[peak], scores[peak] - rival, rate, (peak - lead) * BIN))
    if not best: return None
    score, margin, rate, offset = max(best)
    # The natural speed wins unless another is clearly better.
    natural = next((b for b in best if b[2] == 1.0), None)
    if natural and natural[0] >= score - 0.03: score, margin, rate, offset = natural
    if score < MIN_SCORE or margin < MIN_MARGIN: return None
    offset = _refine(times, reference, rate, offset)
    if rate == 1.0 and abs(offset) < 0.08: offset = 0.0
    return {'rate': round(rate, 7), 'offset': round(offset, 3), 'score': round(score, 3)}


def reference_tracks(streams, index):
    """Embedded text tracks of the same file that can serve as the reference, best first. `streams` are
    (index, language, is_external, is_forced, is_text)."""
    wanted = next((s[1] for s in streams if s[0] == index), None)
    usable = [s for s in streams if s[0] != index and not s[2] and not s[3] and s[4]]
    return [s[0] for s in sorted(usable, key=lambda s: (not wanted or s[1] != wanted, s[0]))]
