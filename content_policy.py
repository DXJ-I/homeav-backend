"""Profile content rules: what a viewing profile may see and play.

Pure Python with no framework imports, so the rules can be unit-tested on their own and reused by
every route. The HomeAV backend is the enforcement point: a kids profile's limits are applied on the
server, never only hidden in an app.

Ratings are reduced to a minimum viewer age. Jellyfin stores whatever the metadata provider supplied
(``PG-13``, ``TV-Y7``, ``GB-15``, ``DE-FSK12``, ``12A``, ``MA15+``...), so the parser understands the
common film and television systems and the usual country prefixes. Anything it cannot place is
treated as *unrated*, which each profile decides to allow or block.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Maturity levels offered by the apps. The value is the oldest rating age the profile may watch.
MATURITY_LEVELS: dict[str, int | None] = {
    "little_kids": 6,    # G, U, TV-Y, TV-G, FSK 0/6
    "older_kids": 12,    # PG, TV-Y7, TV-PG, 12/12A
    "teens": 15,         # PG-13, TV-14, 15
    "all": None,         # no limit
}
MATURITY_LABELS = {
    "little_kids": "Little kids",
    "older_kids": "Older kids",
    "teens": "Teens",
    "all": "All maturity ratings",
}


def maturity_key(max_age: int | None) -> str:
    """The level that a stored ``max_age`` corresponds to (custom values snap to the nearest level below)."""
    if max_age is None:
        return "all"
    for key in ("little_kids", "older_kids", "teens"):
        limit = MATURITY_LEVELS[key]
        if limit is not None and max_age <= limit:
            return key
    return "teens"


# Exact codes (after normalisation: upper case, no spaces). Ages follow each system's own guidance.
_EXACT: dict[str, int] = {
    # United States, film (MPA) and television
    "G": 0, "PG": 8, "PG-13": 13, "R": 17, "NC-17": 18, "X": 18,
    "TV-Y": 0, "TV-G": 0, "TV-Y7": 7, "TV-Y7-FV": 7, "TV-PG": 8, "TV-14": 14, "TV-MA": 17,
    # United Kingdom (BBFC)
    "U": 0, "UC": 0, "12A": 12, "R18": 18,
    # Ireland
    "15A": 15, "16A": 16,
    # Canada
    "C": 0, "C8": 8, "14A": 14, "18A": 18, "E": 0,
    # Australia / New Zealand
    "M": 15, "MA15+": 15, "R18+": 18, "X18+": 18, "RP13": 13, "RP16": 16, "R13": 13, "R15": 15, "R16": 16,
    # France
    "TP": 0, "TOUSPUBLICS": 0,
    # Netherlands / Belgium / Brazil / misc. "all audiences"
    "AL": 0, "ALL": 0, "L": 0, "KT": 0, "KT/EA": 0, "APPROVED": 0,
    # India (CBFC)
    "IN-U": 0, "IN-UA": 12, "IN-A": 18, "U/A": 12,
    # Japan (Eirin)
    "PG12": 12, "R15+": 15,
    # Common "adult only" spellings
    "ADULT": 18, "XXX": 18, "NC17": 18,
}
# The same codes without punctuation, so "PG13", "TVMA" and "TV Y7" resolve too.
_LOOSE: dict[str, int] = {re.sub(r"[^A-Z0-9+]", "", k): v for k, v in _EXACT.items()}
_UNRATED = {"", "NR", "UR", "UNRATED", "NOTRATED", "NOT RATED", "N/A", "NA", "UNKNOWN", "NONE", "-"}
_COUNTRY_PREFIX = re.compile(r"^[A-Z]{2}[-:/ ](.+)$")
# FSK 12, FSK-12, MG6, -12, +12, 12+, AGE 12, 12, 16 ANS ...
_NUMERIC = re.compile(r"^(?:FSK|MG|AGE|K|PEGI|ICAA|INCAA|CNC|NICAM)?[-+ ]?(\d{1,2})(?:\+|A|ANS|YRS|J)?$")


def _normalise(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().upper())


def rating_age(rating: object) -> int | None:
    """Minimum viewer age for an official rating, or ``None`` when the title is unrated or unknown."""
    if rating is None:
        return None
    text = _normalise(str(rating))
    if text in _UNRATED:
        return None
    text = re.sub(r"^(TV-(?:Y7|Y|G|PG|14|MA))(?:-[DLSVF]+)+$", r"\1", text)
    for candidate in (text, text.replace(" ", "")):
        if candidate in _EXACT:
            return _EXACT[candidate]
    loose = re.sub(r"[^A-Z0-9+]", "", text)
    if loose in _LOOSE and not loose.isdigit():
        return _LOOSE[loose]
    prefixed = _COUNTRY_PREFIX.match(text)
    if prefixed:
        rest = prefixed.group(1).strip()
        found = rating_age(rest)
        if found is not None:
            return found
    numeric = _NUMERIC.match(text.replace(" ", ""))
    if numeric:
        age = int(numeric.group(1))
        return age if age <= 21 else None
    return None


def combined_age(*ages: int | None) -> int | None:
    """The strictest known age (an episode inherits its series rating, whichever is higher wins)."""
    known = [a for a in ages if a is not None]
    return max(known) if known else None


@dataclass(frozen=True)
class ContentPolicy:
    """What one profile may see. The default instance places no limits (the account owner)."""
    max_age: int | None = None
    allow_unrated: bool = True
    allow_music: bool = True
    allow_requests: bool = True
    block_explicit_music: bool = False
    is_kids: bool = False

    @property
    def restricts_video(self) -> bool:
        return self.max_age is not None or not self.allow_unrated

    def allows_age(self, age: int | None) -> bool:
        if age is None:
            return self.allow_unrated
        if self.max_age is None:
            return True
        return age <= self.max_age

    def allows_rating(self, rating: object, *inherited: object) -> bool:
        return self.allows_age(combined_age(rating_age(rating), *(rating_age(r) for r in inherited)))

    def allows_song(self, song: dict) -> bool:
        if not self.block_explicit_music:
            return True
        return not is_explicit(song)


UNRESTRICTED = ContentPolicy()


def is_explicit(entry: dict) -> bool:
    """OpenSubsonic reports ``explicitStatus`` as ``explicit``, ``clean`` or empty."""
    status = str(entry.get("explicitStatus") or entry.get("explicit_status") or "").strip().lower()
    return status in {"explicit", "e"} or entry.get("explicit") is True


def policy_from_profile(profile: object | None) -> ContentPolicy:
    """Builds a policy from a stored profile row/record. ``None`` (ticket redemption, tests) is unrestricted."""
    if profile is None:
        return UNRESTRICTED
    get = (lambda k, d=None: profile.get(k, d)) if isinstance(profile, dict) else (lambda k, d=None: getattr(profile, k, d))
    is_kids = bool(get("is_kids", False))
    max_age = get("max_age", None)
    max_age = int(max_age) if max_age is not None else None
    return ContentPolicy(
        max_age=max_age,
        allow_unrated=bool(get("allow_unrated", True)),
        allow_music=bool(get("allow_music", True)),
        allow_requests=bool(get("allow_requests", True)),
        block_explicit_music=is_kids or (max_age is not None and max_age < 18),
        is_kids=is_kids,
    )
