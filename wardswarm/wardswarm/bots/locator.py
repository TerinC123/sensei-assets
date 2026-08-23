"""Locator bot -- queries the congregation directory for one tile.

Two jobs. First, record what the directory says about every unit in the tile
(name, address, coordinates, and a meeting time when the source carries one).
Second, notice when the tile came back saturated and hand four smaller tiles
back to the master, which is how the swarm auto-focuses on dense areas.
"""

from __future__ import annotations

from ..models import Evidence, Result, Task
from ..parsing import classify_kind, entity_key, find_age_range, find_language, normalize_address
from .base import Bot, register
from .grid import subdivide

FIELD_CONFIDENCE = 0.85     # a directory is a strong source


@register
class LocatorBot(Bot):
    name = "locator"
    accepts = {"tile"}
    networked = True

    async def run(self, task: Task) -> Result:
        bbox = task.payload["bbox"]
        limit = int(self.ctx.opt("locator.page_limit", 200))
        adapter = self.ctx.adapters["locator"]
        records, saturated = await adapter.search_bbox(bbox, limit=limit)

        evidence: list[Evidence] = []
        tasks: list[Task] = []
        singles = 0

        for rec in records:
            name = (rec.get("name") or "").strip()
            if not name:
                continue
            address = normalize_address(rec.get("address") or "")
            key = entity_key(unit_number=rec.get("unit_number"), name=name, address=address)
            blob = " ".join(str(v) for v in rec.values() if isinstance(v, str))
            kind, kind_conf = classify_kind(f"{name} {blob}")

            keep_family = bool(self.ctx.opt("filters.include_family", False))
            if kind == "family" and not keep_family:
                continue
            singles += 1

            src = rec.get("_raw_url") or adapter.name
            def ev(field, value, conf=FIELD_CONFIDENCE, note=""):
                evidence.append(Evidence(key=key, field=field, value=value, source_url=src,
                                         bot=self.name, confidence=conf, note=note))

            ev("name", name)
            ev("kind", kind, kind_conf)
            if rec.get("unit_number"):
                ev("unit_number", str(rec["unit_number"]), 0.99)
            if address:
                ev("address", address)
            if rec.get("stake"):
                ev("stake", rec["stake"])
            if rec.get("lat") is not None and rec.get("lng") is not None:
                ev("lat", rec["lat"], 0.9)
                ev("lng", rec["lng"], 0.9)
            age = rec.get("age_range") or find_age_range(f"{name} {blob}")
            if age:
                ev("age_range", age, 0.75)
            lang = rec.get("language") or find_language(f"{name} {blob}")
            if lang:
                ev("language", lang, 0.7)
            if rec.get("sacrament_time"):
                ev("sacrament_time", rec["sacrament_time"], 0.9, note="directory field")
            if rec.get("meeting_day"):
                ev("meeting_day", rec["meeting_day"], 0.9)

            # Enrichment fan-out: the directory rarely has the *current* time,
            # so send the unit to the search and stake bots.
            if not rec.get("sacrament_time"):
                tasks.append(task.child("query", {
                    "q": f"{name} sacrament meeting time",
                    "key": key, "hint": name,
                }, priority=40, origin=self.name))
            if rec.get("stake"):
                tasks.append(task.child("stake", {"stake": rec["stake"], "key": key},
                                        priority=45, origin=self.name))
            if rec.get("url"):
                tasks.append(task.child("page", {"url": rec["url"], "key": key},
                                        priority=35, origin=self.name))
            if address and (rec.get("lat") is None or rec.get("lng") is None):
                tasks.append(task.child("geocode", {"address": address, "key": key},
                                        priority=60, origin=self.name))

        note = f"tile {bbox}: {len(records)} records, {singles} singles-type"
        if saturated:
            for quad in subdivide(bbox):
                tasks.append(task.child("tile", {"bbox": quad,
                                                 "region": task.payload.get("region", "")},
                                        priority=max(5, task.priority - 1), origin=self.name))
            note += " -- SATURATED, split into 4"

        return Result(evidence=evidence, tasks=tasks, note=note)
