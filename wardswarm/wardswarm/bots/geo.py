"""Geo bot -- fills in coordinates for units the directory gave as text only."""

from __future__ import annotations

from ..models import Evidence, Result, Task
from .base import Bot, register


@register
class GeoBot(Bot):
    name = "geo"
    accepts = {"geocode"}
    networked = True

    async def run(self, task: Task) -> Result:
        address = task.payload["address"]
        key = task.payload["key"]
        hit = await self.ctx.adapters["geocode"].geocode(address)
        if not hit:
            return Result.empty(f"no geocode for {address!r}")
        lat, lng = hit
        return Result(evidence=[
            Evidence(key=key, field="lat", value=lat, source_url="geocoder",
                     bot=self.name, confidence=0.6),
            Evidence(key=key, field="lng", value=lng, source_url="geocoder",
                     bot=self.name, confidence=0.6),
        ], note=f"{address!r} -> {lat:.4f},{lng:.4f}")
