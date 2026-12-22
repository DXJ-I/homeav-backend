"""One server for both apps: the Apple TV and iPhone/iPad routes are all mounted, and none collide."""
from collections import Counter

import providers
import radio

APPLE_TV = {
    ('POST', '/api/v1/providers/navidrome/radio'),
    ('GET', '/api/v1/providers/navidrome/radio/modes'),
    ('GET', '/api/v1/providers/jellyfin/items-by-ids'),
}
IPHONE_IPAD = {
    ('GET', '/api/v1/providers/navidrome/library/songs'),
    ('GET', '/api/v1/providers/navidrome/radio/random'),
    ('GET', '/api/v1/providers/navidrome/songs/{song_id}/similar'),
    ('GET', '/api/v1/providers/navidrome/artists/{artist_id}/radio'),
    ('GET', '/api/v1/providers/navidrome/songs/{song_id}/sonic'),
    ('POST', '/api/v1/providers/navidrome/songs/{song_id}/scrobble'),
}
SHARED = {
    ('GET', '/api/v1/providers/jellyfin/catalog'),
    ('GET', '/api/v1/providers/jellyfin/studios'),
    ('GET', '/api/v1/providers/jellyfin/studios/items'),
    ('GET', '/api/v1/providers/audiomuse/status'),
    ('GET', '/api/v1/providers/status'),
}


def _routes():
    rows = []
    for router in (providers.router, radio.router):
        for route in router.routes:
            for method in getattr(route, 'methods', None) or ():
                if method != 'HEAD': rows.append((method, route.path))
    return rows


def test_every_route_both_apps_call_is_mounted():
    assert APPLE_TV | IPHONE_IPAD | SHARED <= set(_routes())


def test_no_route_is_registered_twice():
    duplicates = [key for key, count in Counter(_routes()).items() if count > 1]
    assert duplicates == []
