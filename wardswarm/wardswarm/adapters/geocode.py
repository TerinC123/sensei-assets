"""Geocoding adapters. Off by default -- most records already carry coords."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote_plus


class Geocoder:
    name = "base"

    async def geocode(self, address: str):
        raise NotImplementedError


class NullGeocoder(Geocoder):
    name = "null"

    async def geocode(self, address: str):
        return None


class FixtureGeocoder(Geocoder):
    name = "fixture"

    def __init__(self, root: Path, path: str = "fixtures/geocode.json"):
        self.file = Path(root) / path
        self._idx = None

    async def geocode(self, address: str):
        if self._idx is None:
            self._idx = json.loads(self.file.read_text()) if self.file.exists() else {}
        hit = self._idx.get(address)
        if hit:
            return float(hit["lat"]), float(hit["lng"])
        return None


class HttpGeocoder(Geocoder):
    name = "http"

    def __init__(self, cfg: dict, fetcher):
        self.fetch = fetcher
        self.endpoint = cfg.get("endpoint", "")
        self.lat_field = cfg.get("lat_field", "0.lat")
        self.lng_field = cfg.get("lng_field", "0.lon")

    async def geocode(self, address: str):
        if not self.endpoint:
            return None
        res = await self.fetch.get(self.endpoint.format(q=quote_plus(address)))
        if not res.ok:
            return None
        from . import dig
        data = res.json()
        lat, lng = dig(data, self.lat_field), dig(data, self.lng_field)
        if lat is None or lng is None:
            return None
        return float(lat), float(lng)


def build_geocoder(cfg: dict, fetcher, root):
    provider = (cfg or {}).get("provider", "null")
    if provider == "http":
        return HttpGeocoder(cfg, fetcher)
    if provider == "fixture":
        return FixtureGeocoder(root, (cfg or {}).get("file", "fixtures/geocode.json"))
    return NullGeocoder()
