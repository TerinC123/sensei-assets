"""Search bot -- turns a unit or a region into candidate pages to read."""

from __future__ import annotations

from urllib.parse import urlparse

from ..models import Result, Task
from .base import Bot, register


@register
class SearchBot(Bot):
    name = "search"
    accepts = {"query"}
    networked = True

    async def run(self, task: Task) -> Result:
        q = task.payload["q"]
        limit = int(self.ctx.opt("search.limit", 8))
        urls = await self.ctx.adapters["search"].query(q, limit=limit)

        allow = set(self.ctx.opt("search.allow_hosts", []) or [])
        deny = set(self.ctx.opt("search.deny_hosts", []) or [])
        tasks: list[Task] = []
        kept = 0
        for u in urls:
            host = urlparse(u).netloc.lower()
            if deny and any(host.endswith(d) for d in deny):
                continue
            if allow and not any(host.endswith(a) for a in allow):
                continue
            kept += 1
            # Deliberately no key/hint in the payload: the same URL found by
            # thirty different queries must collapse to one fetch and one
            # parse in the master's dedupe, and the extractor works out which
            # unit the page is about from the page itself.
            tasks.append(task.child("page", {"url": u}, priority=50, origin=self.name))
        return Result(tasks=tasks, note=f"{q!r}: {len(urls)} hits, {kept} in scope")
