"""Core data types passed between the master bot and the side bots."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, asdict
from typing import Any


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(order=True)
class Task:
    """A unit of work the master hands to whichever side bot accepts its kind.

    ``priority`` is a min-heap key: lower numbers run first. ``depth`` is how
    many hops from the seed task this is, and doubles as the recursion guard
    for bots that fan out (the grid bot subdividing a saturated tile, the
    search bot following pagination).
    """

    priority: int = field(default=100)
    kind: str = field(default="", compare=False)
    payload: dict = field(default_factory=dict, compare=False)
    depth: int = field(default=0, compare=False)
    parent: str | None = field(default=None, compare=False)
    origin: str = field(default="seed", compare=False)
    attempts: int = field(default=0, compare=False)
    created_at: float = field(default_factory=time.time, compare=False)

    @property
    def id(self) -> str:
        """Stable identity used for dedupe. Two tasks with the same kind and
        payload are the same work no matter who queued them."""
        digest = hashlib.sha1(f"{self.kind}|{_canonical(self.payload)}".encode()).hexdigest()
        return digest[:16]

    def child(self, kind: str, payload: dict, *, priority: int | None = None,
              origin: str = "") -> "Task":
        return Task(
            kind=kind,
            payload=payload,
            priority=self.priority + 1 if priority is None else priority,
            depth=self.depth + 1,
            parent=self.id,
            origin=origin or self.origin,
        )

    def to_row(self) -> dict:
        d = asdict(self)
        d["payload"] = _canonical(self.payload)
        d["id"] = self.id
        return d


@dataclass
class Evidence:
    """One claim about one congregation, from one source.

    Nothing in this system overwrites a fact. Bots only ever append evidence,
    and the resolver decides what the truth is at the end. That is what makes
    a hundred bots writing concurrently safe.
    """

    key: str                 # entity key this claim attaches to
    field: str               # "sacrament_time", "name", "address", ...
    value: Any
    source_url: str
    bot: str
    confidence: float = 0.5
    observed_at: float = field(default_factory=time.time)
    note: str = ""

    def to_row(self) -> dict:
        d = asdict(self)
        d["value"] = _canonical(self.value) if not isinstance(self.value, str) else self.value
        return d


@dataclass
class Congregation:
    """A resolved unit, assembled from evidence by the resolver."""

    key: str
    name: str = ""
    unit_number: str | None = None
    kind: str = "unknown"          # ysa | mid_singles | single_adult | family | unknown
    age_range: str | None = None
    language: str | None = None
    stake: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    meeting_day: str = "Sunday"
    sacrament_time: str | None = None   # "HH:MM", 24h local
    block_minutes: int = 120
    confidence: float = 0.0
    conflicts: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    flags: list = field(default_factory=list)

    def to_row(self) -> dict:
        d = asdict(self)
        for k in ("conflicts", "sources", "flags"):
            d[k] = _canonical(d[k])
        return d


@dataclass
class Result:
    """What a side bot hands back: facts it learned, work it discovered."""

    evidence: list = field(default_factory=list)
    tasks: list = field(default_factory=list)
    note: str = ""
    fetches: int = 0

    @classmethod
    def empty(cls, note: str = "") -> "Result":
        return cls(note=note)
