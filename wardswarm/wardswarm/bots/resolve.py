"""Resolve bot -- turns a pile of independent claims into one row per ward.

Two problems to solve, in order:

1. *Field truth.* Several bots claim a sacrament time for the same unit and
   they disagree. We do not take the newest or the first; we take a
   confidence-weighted vote, and if the runner-up is close we keep it as a
   recorded conflict instead of quietly discarding it.
2. *Entity truth.* The directory calls it "Provo YSA 12th Ward", a stake page
   calls it "12th YSA Ward", and they got different synthetic keys. Units with
   a unit number merge exactly; the rest merge on name similarity plus
   geographic proximity, which is strict enough not to fuse two wards that
   share a building.
"""

from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher

from ..models import Congregation, Result, Task
from ..parsing import norm
from .base import Bot, register

SINGLE_KINDS = {"ysa", "mid_singles", "single_adult"}
NUMERIC = {"lat", "lng"}


def vote(claims):
    """Confidence-weighted vote over (value, confidence, source) claims."""
    weights = defaultdict(float)
    sources = defaultdict(set)
    for value, conf, src in claims:
        if value in (None, ""):
            continue
        weights[value] += max(0.01, float(conf or 0))
        sources[value].add(src)
    if not weights:
        return None, 0.0, []
    ranked = sorted(weights.items(), key=lambda kv: -kv[1])
    winner, top = ranked[0]
    total = sum(weights.values())
    share = top / total if total else 0.0
    conflicts = [
        {"value": v, "weight": round(w, 3), "sources": sorted(sources[v])[:3]}
        for v, w in ranked[1:]
        if w >= 0.4 * top
    ]
    return winner, share, conflicts


def similar(a: str, b: str) -> float:
    """Name similarity that survives reordering.

    "Provo YSA 12th Ward" and "12th YSA Ward (Provo)" are the same unit but
    score badly on character overlap, so take the better of edit-style
    similarity and token-set overlap. Ordinals keep the two 12th/45th wards
    apart, which is the case that actually matters.
    """
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    seq = SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    jaccard = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    return max(seq, jaccard)


def near(c1: Congregation, c2: Congregation, deg: float = 0.02) -> bool:
    if None in (c1.lat, c1.lng, c2.lat, c2.lng):
        return True          # no coordinates -> do not use distance to veto
    return abs(c1.lat - c2.lat) <= deg and abs(c1.lng - c2.lng) <= deg


@register
class ResolveBot(Bot):
    name = "resolve"
    accepts = {"resolve"}

    async def run(self, task: Task) -> Result:
        store = self.ctx.store
        by_key = defaultdict(lambda: defaultdict(list))
        for ev in store.all_evidence():
            by_key[ev.key][ev.field].append((ev.value, ev.confidence, ev.source_url))

        congregations: list[Congregation] = []
        for key, fields in by_key.items():
            c = Congregation(key=key)
            shares = []
            for field, claims in fields.items():
                winner, share, conflicts = vote(claims)
                if winner is None:
                    continue
                if field in NUMERIC:
                    try:
                        winner = float(winner)
                    except (TypeError, ValueError):
                        continue
                if field == "block_minutes":
                    winner = int(float(winner))
                if hasattr(c, field):
                    setattr(c, field, winner)
                    shares.append(share)
                for conf in conflicts:
                    c.conflicts.append({"field": field, **conf})
            c.sources = sorted({s for claims in fields.values() for _, _, s in claims})[:10]
            c.confidence = round(sum(shares) / len(shares), 3) if shares else 0.0
            congregations.append(c)

        merged = self._merge(congregations)
        keep_family = bool(self.ctx.opt("filters.include_family", False))
        kept = 0
        for c in merged:
            if not c.name.strip():
                continue        # evidence that never named a unit is unusable
            if c.kind not in SINGLE_KINDS and not keep_family:
                continue
            store.upsert_congregation(c)
            kept += 1
        return Result(note=f"{len(by_key)} keys -> {len(merged)} entities -> {kept} kept")

    def _merge(self, cs: list[Congregation]) -> list[Congregation]:
        threshold = float(self.ctx.opt("resolve.name_similarity", 0.9))
        out: list[Congregation] = []
        # Records with a unit number lead: they are the authoritative identity,
        # so their name and fields win when a fuzzy duplicate folds into them.
        for c in sorted(cs, key=lambda x: (0 if x.unit_number else 1,
                                           -len(x.sources), x.key)):
            target = None
            for existing in out:
                if c.unit_number and existing.unit_number:
                    if c.unit_number == existing.unit_number:
                        target = existing
                        break
                    continue
                if similar(c.name, existing.name) >= threshold and near(c, existing):
                    target = existing
                    break
            if target is None:
                out.append(c)
                continue
            self._fold(target, c)
        return out

    @staticmethod
    def _fold(into: Congregation, other: Congregation) -> None:
        for field in ("name", "unit_number", "kind", "age_range", "language", "stake",
                      "address", "lat", "lng", "sacrament_time"):
            if getattr(into, field) in (None, "", "unknown") and getattr(other, field):
                setattr(into, field, getattr(other, field))
        if (into.sacrament_time and other.sacrament_time
                and into.sacrament_time != other.sacrament_time):
            into.conflicts.append({"field": "sacrament_time", "value": other.sacrament_time,
                                   "weight": 0.0, "sources": other.sources[:3]})
        into.sources = sorted(set(into.sources) | set(other.sources))[:10]
        into.flags = sorted(set(into.flags) | set(other.flags) | {"merged"})
        into.confidence = max(into.confidence, other.confidence)
