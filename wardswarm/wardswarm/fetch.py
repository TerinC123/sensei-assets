"""The single outbound HTTP door. Every side bot goes through this.

Uses only the standard library (urllib) run on a thread pool, so the project
has no install step. Conditional GETs (ETag / Last-Modified) mean a re-run of
the swarm costs a fraction of the first run.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from .politeness import Governor, backoff_delay
from .store import Store

DEFAULT_UA = (
    "wardswarm/0.1 (LDS singles-ward meeting-time index; "
    "contact: set fetch.contact in config)"
)


@dataclass
class FetchResult:
    url: str
    status: int
    body: str
    from_cache: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 or self.from_cache

    def json(self):
        try:
            return json.loads(self.body)
        except Exception:
            return None


class Fetcher:
    def __init__(self, store: Store, governor: Governor, *, user_agent: str = DEFAULT_UA,
                 timeout: float = 20.0, max_attempts: int = 3, max_bytes: int = 4_000_000,
                 offline: bool = False, cache_ttl: float = 86400.0,
                 fixture_pages: dict | None = None):
        self.store = store
        self.gov = governor
        self.ua = user_agent
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.max_bytes = max_bytes
        self.offline = offline
        self.cache_ttl = cache_ttl
        self.fixture_pages = fixture_pages or {}
        self.count = 0
        self.cache_hits = 0
        self.robots_blocked = 0

    # -- raw ---------------------------------------------------------------
    def _blocking_get(self, url: str, headers: dict) -> tuple[int, str, dict]:
        req = urllib.request.Request(url, headers={"User-Agent": self.ua, **headers})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(self.max_bytes)
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.status, raw.decode(charset, "replace"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(self.max_bytes).decode("utf-8", "replace")
            except Exception:
                pass
            return e.code, body, dict(e.headers or {})

    async def _raw(self, url: str) -> str:
        """Fetch bypassing the governor. Only used for robots.txt."""
        if self.offline:
            return ""
        try:
            status, body, _ = await asyncio.to_thread(self._blocking_get, url, {})
            return body if status == 200 else ""
        except Exception:
            return ""

    # -- governed ----------------------------------------------------------
    async def get(self, url: str, *, revalidate: bool = True) -> FetchResult:
        host = urlparse(url).netloc

        # Fixture pages short-circuit everything: this is what lets the whole
        # pipeline, network bots included, run in tests and in `demo`.
        if url in self.fixture_pages:
            body = self.fixture_pages[url]
            self.store.cache_put(url, 200, body)
            self.cache_hits += 1
            return FetchResult(url, 200, body, from_cache=True)

        cached = self.store.cached(url)

        if cached and (time.time() - (cached["fetched_at"] or 0)) < self.cache_ttl:
            self.cache_hits += 1
            return FetchResult(url, cached["status"], cached["body"] or "", from_cache=True)

        if self.offline:
            if cached:
                self.cache_hits += 1
                return FetchResult(url, cached["status"], cached["body"] or "", from_cache=True)
            return FetchResult(url, 0, "", error="offline and not cached")

        if not await self.gov.allowed(url, self._raw):
            self.robots_blocked += 1
            return FetchResult(url, 999, "", error="disallowed by robots.txt")

        headers: dict = {}
        if cached and revalidate:
            if cached["etag"]:
                headers["If-None-Match"] = cached["etag"]
            if cached["last_modified"]:
                headers["If-Modified-Since"] = cached["last_modified"]

        last_err = ""
        for attempt in range(1, self.max_attempts + 1):
            st = await self.gov.acquire(host)
            try:
                status, body, resp_headers = await asyncio.to_thread(
                    self._blocking_get, url, headers)
                self.count += 1
            except Exception as e:                       # network/DNS/timeout
                last_err = f"{type(e).__name__}: {e}"
                self.gov.record(st, False)
                await asyncio.sleep(backoff_delay(attempt))
                continue
            finally:
                self.gov.release(st)

            if status == 304 and cached:
                self.store.cache_touch(url)
                self.gov.record(st, True)
                self.cache_hits += 1
                return FetchResult(url, cached["status"], cached["body"] or "", from_cache=True)

            if status in (429, 503):
                retry_after = resp_headers.get("Retry-After")
                delay = backoff_delay(attempt, base=5.0)
                if retry_after:
                    try:
                        delay = max(delay, float(retry_after))
                    except ValueError:
                        pass
                self.gov.park(st, delay)
                self.gov.record(st, False)
                last_err = f"HTTP {status}, backing off {delay:.0f}s"
                await asyncio.sleep(min(delay, 30.0))
                continue

            if 500 <= status < 600:
                self.gov.record(st, False)
                last_err = f"HTTP {status}"
                await asyncio.sleep(backoff_delay(attempt))
                continue

            self.gov.record(st, True)
            if 200 <= status < 300:
                self.store.cache_put(url, status, body,
                                     resp_headers.get("ETag", ""),
                                     resp_headers.get("Last-Modified", ""))
            return FetchResult(url, status, body)

        return FetchResult(url, 0, "", error=last_err or "exhausted retries")
