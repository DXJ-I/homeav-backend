"""Rating parsing and profile content rules (pure Python, no server needed)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from content_policy import ContentPolicy, MATURITY_LEVELS, maturity_key, policy_from_profile, rating_age


@pytest.mark.parametrize("rating, age", [
    ("G", 0), ("PG", 8), ("PG-13", 13), ("PG13", 13), ("R", 17), ("NC-17", 18),
    ("TV-Y", 0), ("TV-Y7", 7), ("TV-Y7-FV", 7), ("TV-G", 0), ("TV-PG", 8), ("TV-14", 14), ("TV-MA", 17), ("TVMA", 17),
    ("U", 0), ("12A", 12), ("15", 15), ("18", 18), ("GB-15", 15), ("GB-12A", 12), ("US-PG-13", 13),
    ("DE-FSK12", 12), ("FSK 16", 16), ("FSK-0", 0), ("DE-0", 0), ("NL-6", 6), ("FR--12", 12), ("12+", 12),
    ("MA15+", 15), ("R18+", 18), ("M", 15), ("16 ans", 16), ("L", 0), ("Approved", 0),
])
def test_known_ratings(rating, age):
    assert rating_age(rating) == age


@pytest.mark.parametrize("rating", [None, "", "NR", "Unrated", "Not Rated", "N/A", "something odd", "99"])
def test_unknown_ratings_are_unrated(rating):
    assert rating_age(rating) is None


def test_little_kids_profile_blocks_pg_and_unrated():
    policy = ContentPolicy(max_age=MATURITY_LEVELS["little_kids"], allow_unrated=False)
    assert policy.allows_rating("G") and policy.allows_rating("TV-Y")
    assert not policy.allows_rating("PG")
    assert not policy.allows_rating(None)


def test_older_kids_and_teens_thresholds():
    older = ContentPolicy(max_age=MATURITY_LEVELS["older_kids"])
    teens = ContentPolicy(max_age=MATURITY_LEVELS["teens"])
    assert older.allows_rating("PG") and older.allows_rating("12A") and not older.allows_rating("PG-13")
    assert teens.allows_rating("PG-13") and teens.allows_rating("TV-14") and not teens.allows_rating("R")
    assert not teens.allows_rating("TV-MA")


def test_episode_inherits_the_stricter_series_rating():
    policy = ContentPolicy(max_age=12, allow_unrated=False)
    assert not policy.allows_rating(None, "TV-MA")      # unrated episode of an adult series
    assert policy.allows_rating(None, "TV-Y7")         # unrated episode of a kids series
    assert not policy.allows_rating("TV-14", "TV-Y7")  # episode rated higher than its series


def test_unrestricted_policy_allows_everything():
    policy = ContentPolicy()
    assert policy.allows_rating("NC-17") and policy.allows_rating(None)
    assert policy.allows_song({"explicitStatus": "explicit"})


def test_policy_from_kids_profile_blocks_explicit_music():
    policy = policy_from_profile({"is_kids": True, "max_age": 12, "allow_unrated": False,
                                  "allow_music": True, "allow_requests": False})
    assert policy.is_kids and policy.restricts_video and not policy.allow_requests
    assert not policy.allows_song({"explicitStatus": "explicit"})
    assert policy.allows_song({"explicitStatus": "clean"})
    assert policy_from_profile(None) == ContentPolicy()


def test_maturity_keys_round_trip():
    for key, limit in MATURITY_LEVELS.items():
        assert maturity_key(limit) == key
