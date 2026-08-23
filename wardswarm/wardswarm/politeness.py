"""Politeness layer.

This is the part that makes "tons of bots" defensible. The swarm is wide by
design, but width is spread *across* hosts, never aimed at one. Every outbound
request from every bot passes through a single per-host gate:

  * robots.txt is fetched once per host and obeyed (including crawl-delay),
  * a token bucket caps requests/second per host,
  * a semaphore caps in-flight requests per host,
  * 429/503 with Retry-After parks that host for the whole swarm,
  * repeated failures trip a circuit breaker for that host.

So 200 worker coroutines against one host behave exactly like one polite
client; the parallelism only pays off when the frontier spans many hosts.
"""

from __future__ import annotations

import asyncio
import random
import time
import urllib.robotparser
from dataclasses import dataclass, field
from urllib.parse import urlparse


@dataclass
class HostPolicy:
    rate_per_sec: float = 0.5      # steady-state requests/second per host
    burst: int = 2                 # tokens the bucket may accumulate
    max_inflight: int = 2          # concurrent requests per host
    obey_robots: bool = True
    crawl_delay_floor: float = 0.0
    breaker_threshold: int = 6     # consecutive failures before the host is cut
    breaker_cooldown: float = 300.0


class TokenBucket:
    def __init__(self, rate: float, burst: int):
        self.rate = max(rate, 0.01)
        self.burst = max(burst, 1)
        self.tokens = float(self.burst)
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()

    async def take(self) -> float:
        """Block until a token is available. Returns the seconds waited."""
        waited = 0.0
        async with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return waited
                need = (1.0 - self.tokens) / self.rate
                waited += need
                await asyncio.sleep(need)


@dataclass
class HostState:
    bucket: TokenBucket
    sem: asyncio.Semaphore
    robots: urllib.robotparser.RobotFileParser | None = None
    robots_loaded: bool = False
    robots_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    parked_until: float = 0.0
    consecutive_failures: int = 0
    requests: int = 0
    blocked_by_robots: int = 0


class Governor:
    """Owns per-host state for the entire run. Shared by every side bot."""

    def __init__(self, policy: HostPolicy | None = None,
                 overrides: dict | None = None,
                 user_agent: str = "wardswarm"):
        self.default = policy or HostPolicy()
        self.overrides = overrides or {}
        self.user_agent = user_agent
        self._hosts: dict[str, HostState] = {}
        self._lock = asyncio.Lock()

    def policy_for(self, host: str) -> HostPolicy:
        o = self.overrides.get(host)
        if not o:
            return self.default
        merged = HostPolicy(**{**self.default.__dict__, **o})
        return merged

    async def state(self, host: str) -> HostState:
        async with self._lock:
            st = self._hosts.get(host)
            if st is None:
                p = self.policy_for(host)
                st = HostState(bucket=TokenBucket(p.rate_per_sec, p.burst),
                               sem=asyncio.Semaphore(p.max_inflight))
                self._hosts[host] = st
            return st

    async def allowed(self, url: str, robots_body_loader) -> bool:
        """robots.txt check. ``robots_body_loader`` is an async callable that
        returns the text of a URL without going through the governor (so we do
        not recurse while fetching robots.txt itself)."""
        host = urlparse(url).netloc
        p = self.policy_for(host)
        if not p.obey_robots:
            return True
        st = await self.state(host)
        async with st.robots_lock:
            if not st.robots_loaded:
                rp = urllib.robotparser.RobotFileParser()
                scheme = urlparse(url).scheme or "https"
                try:
                    body = await robots_body_loader(f"{scheme}://{host}/robots.txt")
                    rp.parse((body or "").splitlines())
                except Exception:
                    rp.parse([])          # unreachable robots.txt -> allow, but stay slow
                st.robots = rp
                st.robots_loaded = True
                delay = None
                try:
                    delay = rp.crawl_delay(self.user_agent)
                except Exception:
                    delay = None
                if delay:
                    # Crawl-delay wins whenever it is stricter than our default.
                    st.bucket.rate = min(st.bucket.rate, 1.0 / float(delay))
                    st.bucket.burst = 1
        ok = True
        if st.robots is not None:
            try:
                ok = st.robots.can_fetch(self.user_agent, url)
            except Exception:
                ok = True
        if not ok:
            st.blocked_by_robots += 1
        return ok

    async def acquire(self, host: str):
        st = await self.state(host)
        now = time.monotonic()
        if st.parked_until > now:
            await asyncio.sleep(st.parked_until - now)
        await st.bucket.take()
        await st.sem.acquire()
        st.requests += 1
        return st

    def release(self, st: HostState) -> None:
        st.sem.release()

    def park(self, st: HostState, seconds: float) -> None:
        """Back the whole swarm off this host (Retry-After, or a 429 burst)."""
        st.parked_until = max(st.parked_until, time.monotonic() + seconds)

    def record(self, st: HostState, ok: bool) -> None:
        p = self.default
        if ok:
            st.consecutive_failures = 0
        else:
            st.consecutive_failures += 1
            if st.consecutive_failures >= p.breaker_threshold:
                self.park(st, p.breaker_cooldown)
                st.consecutive_failures = 0

    def tripped(self, host: str) -> bool:
        st = self._hosts.get(host)
        return bool(st and st.parked_until > time.monotonic())

    def stats(self) -> dict:
        return {
            h: {"requests": s.requests, "robots_blocked": s.blocked_by_robots,
                "parked": round(max(0.0, s.parked_until - time.monotonic()), 1)}
            for h, s in sorted(self._hosts.items())
        }


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 60.0) -> float:
    """Exponential backoff with full jitter."""
    return random.uniform(0, min(cap, base * (2 ** max(0, attempt - 1))))
