"""Pluggable data-source adapters.

Endpoints are configuration, never hardcoded. Two reasons:

1. The official meetinghouse locator is a private JSON API behind a web app.
   Its exact path and response shape are not published and do change, so the
   honest thing is to make it a config value you fill in from the live site,
   with a field map that adapts whatever it returns to our schema.
2. It keeps the swarm testable. Every adapter has a fixture implementation,
   so the entire pipeline runs end to end offline.
"""

from .locator import build_locator          # noqa: F401
from .search import build_search            # noqa: F401
from .geocode import build_geocoder         # noqa: F401


def build_all(ctx_config, fetcher, root):
    return {
        "locator": build_locator(ctx_config.get("locator", {}), fetcher, root),
        "search": build_search(ctx_config.get("search", {}), fetcher, root),
        "geocode": build_geocoder(ctx_config.get("geocode", {}), fetcher, root),
    }


def dig(obj, path: str, default=None):
    """Walk a dotted path through nested dicts/lists. ``''`` returns obj."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
                continue
            except (ValueError, IndexError):
                return default
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur if cur is not None else default
