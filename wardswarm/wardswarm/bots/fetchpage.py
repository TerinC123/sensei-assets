"""Fetch bot -- the only side bot that pulls a page, then hands it to readers.

It deliberately does not parse. Fetching and parsing are split so that one
fetch can feed several reader bots (times, classification, links) without
re-downloading, and so a re-run reads straight from cache.
"""

from __future__ import annotations

from ..models import Result, Task
from .base import Bot, register


@register
class FetchPageBot(Bot):
    name = "fetch"
    accepts = {"page"}
    networked = True

    async def run(self, task: Task) -> Result:
        url = task.payload["url"]
        res = await self.ctx.fetch.get(url)
        if not res.ok:
            return Result.empty(f"{url} -> {res.status} {res.error}")
        parse = task.child("parse", {"url": url, "key": task.payload.get("key"),
                                     "hint": task.payload.get("hint", "")},
                           priority=55, origin=self.name)
        src = "cache" if res.from_cache else f"{res.status}"
        return Result(tasks=[parse], fetches=0 if res.from_cache else 1,
                      note=f"{url} ({src}, {len(res.body)}b)")
