"""Congregation-directory adapters.

``fixture``  reads canned JSON from disk -- used by tests and ``demo``.
``http``     calls a configured JSON endpoint and maps its fields onto ours.

The http adapter is intentionally generic: you give it a URL template, the
dotted path to the record list, and a field map. Point it at whatever
directory endpoint you are entitled to query.
"""

from __future__ import annotations

import json
from pathlib import Path


class Locator:
    name = "base"

    async def search_bbox(self, bbox, limit: int = 200) -> tuple[list[dict], bool]:
        """Return (records, saturated). ``saturated`` True means the source
        truncated the answer and the caller should subdivide the tile."""
        raise NotImplementedError


class FixtureLocator(Locator):
    name = "fixture"

    def __init__(self, root: Path, path: str = "fixtures/congregations.json"):
        self.file = Path(root) / path
        self._records: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._records is None:
            if self.file.exists():
                data = json.loads(self.file.read_text())
                # Accept either a bare list or {"_note": ..., "records": [...]}
                self._records = data["records"] if isinstance(data, dict) else data
            else:
                self._records = []
        return self._records

    async def search_bbox(self, bbox, limit: int = 200):
        minlat, minlng, maxlat, maxlng = bbox
        hits = [
            r for r in self._load()
            if r.get("lat") is not None and r.get("lng") is not None
            and minlat <= r["lat"] <= maxlat and minlng <= r["lng"] <= maxlng
        ]
        return hits[:limit], len(hits) > limit


class HttpLocator(Locator):
    name = "http"

    def __init__(self, cfg: dict, fetcher):
        self.cfg = cfg
        self.fetch = fetcher
        self.endpoint = cfg.get("endpoint", "")
        self.records_path = cfg.get("records_path", "")
        self.fieldmap = cfg.get("fieldmap", {})
        self.limit_param = cfg.get("limit_param", "")

    async def search_bbox(self, bbox, limit: int = 200):
        if not self.endpoint:
            raise RuntimeError(
                "locator.endpoint is not configured. Set it in config.json "
                "(see README: 'Pointing the locator bot at a real source')."
            )
        minlat, minlng, maxlat, maxlng = bbox
        url = self.endpoint.format(
            minlat=minlat, minlng=minlng, maxlat=maxlat, maxlng=maxlng,
            lat=(minlat + maxlat) / 2, lng=(minlng + maxlng) / 2,
            radius=max(abs(maxlat - minlat), abs(maxlng - minlng)) * 69.0 / 2,
            limit=limit,
        )
        res = await self.fetch.get(url)
        if not res.ok:
            raise RuntimeError(f"locator {res.status} {res.error} for {url}")
        data = res.json()
        if data is None:
            raise RuntimeError(f"locator returned non-JSON for {url}")
        from . import dig
        raw = dig(data, self.records_path, []) or []
        if isinstance(raw, dict):
            raw = list(raw.values())
        out = []
        for rec in raw:
            mapped = {ours: dig(rec, theirs) for ours, theirs in self.fieldmap.items()}
            mapped["_raw_url"] = url
            out.append(mapped)
        return out, len(out) >= limit


def build_locator(cfg: dict, fetcher, root):
    kind = (cfg or {}).get("provider", "fixture")
    if kind == "http":
        return HttpLocator(cfg, fetcher)
    return FixtureLocator(root, (cfg or {}).get("file", "fixtures/congregations.json"))
