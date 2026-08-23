"""Web-search adapters used by the search bot to find ward/stake pages."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote_plus


class Search:
    name = "base"

    async def query(self, q: str, limit: int = 10) -> list[str]:
        raise NotImplementedError


class FixtureSearch(Search):
    name = "fixture"

    def __init__(self, root: Path, path: str = "fixtures/search.json"):
        self.file = Path(root) / path
        self._index: dict | None = None

    def _load(self) -> dict:
        if self._index is None:
            self._index = json.loads(self.file.read_text()) if self.file.exists() else {}
        return self._index

    async def query(self, q: str, limit: int = 10):
        idx = self._load()
        tokens = set(re.findall(r"[a-z0-9]+", q.lower()))
        scored = []
        for pattern, urls in idx.items():
            if pattern.startswith("_") or not isinstance(urls, list):
                continue
            pt = set(re.findall(r"[a-z0-9]+", pattern.lower()))
            if not pt:
                continue
            coverage = len(tokens & pt) / len(pt)
            if coverage >= 0.6:
                scored.append((coverage, urls))
        scored.sort(reverse=True, key=lambda t: t[0])
        out: list[str] = []
        for _, urls in scored:
            for u in urls:
                if u not in out:
                    out.append(u)
        return out[:limit]


class HttpSearch(Search):
    name = "http"

    def __init__(self, cfg: dict, fetcher):
        self.cfg = cfg
        self.fetch = fetcher
        self.endpoint = cfg.get("endpoint", "")
        self.results_path = cfg.get("results_path", "")
        self.url_field = cfg.get("url_field", "url")

    async def query(self, q: str, limit: int = 10):
        if not self.endpoint:
            raise RuntimeError("search.endpoint is not configured")
        res = await self.fetch.get(self.endpoint.format(q=quote_plus(q), limit=limit))
        if not res.ok:
            raise RuntimeError(f"search {res.status} {res.error}")
        from . import dig
        data = res.json() or {}
        rows = dig(data, self.results_path, []) or []
        urls = [dig(r, self.url_field) for r in rows if isinstance(r, dict)]
        return [u for u in urls if u][:limit]


def build_search(cfg: dict, fetcher, root):
    if (cfg or {}).get("provider") == "http":
        return HttpSearch(cfg, fetcher)
    return FixtureSearch(root, (cfg or {}).get("file", "fixtures/search.json"))
