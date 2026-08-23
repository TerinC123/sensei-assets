"""Side-bot contract and registry.

A side bot is deliberately tiny: it declares which task kinds it accepts and
implements one coroutine. It owns no state, no connections and no schedule --
the master owns all of that. Adding the 30th bot is a 20-line file plus a
``@register`` decorator; the master needs no changes.
"""

from __future__ import annotations

from ..models import Result, Task

REGISTRY: dict[str, type["Bot"]] = {}


def register(cls: type["Bot"]) -> type["Bot"]:
    REGISTRY[cls.name] = cls
    return cls


class Context:
    """Everything a side bot is allowed to touch."""

    def __init__(self, store, fetcher, governor, config, log, adapters):
        self.store = store
        self.fetch = fetcher
        self.gov = governor
        self.config = config
        self.log = log
        self.adapters = adapters

    def opt(self, path: str, default=None):
        node = self.config
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


class Bot:
    name: str = "bot"
    accepts: set[str] = set()
    #: cost hint used by the master's scheduler; network bots cost more
    weight: int = 1
    #: bots that never touch the network can run at unlimited concurrency
    networked: bool = False

    def __init__(self, ctx: Context):
        self.ctx = ctx

    async def run(self, task: Task) -> Result:      # pragma: no cover - interface
        raise NotImplementedError

    # convenience --------------------------------------------------------
    def log(self, msg: str) -> None:
        self.ctx.log(f"[{self.name}] {msg}")


def bots_for(kind: str) -> list[type[Bot]]:
    return [c for c in REGISTRY.values() if kind in c.accepts]
