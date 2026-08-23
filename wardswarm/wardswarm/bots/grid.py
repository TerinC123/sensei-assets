"""Grid bot -- turns a region into tiles, and knows how to split a hot tile.

Directory endpoints cap how many results they return, so a single query over
"Utah" silently loses most of the state. The fix is spatial: cover the region
with tiles, and whenever a tile comes back saturated (at the cap), split it
into four and re-query. Sparse desert stays one tile; the Provo/Orem corridor
subdivides four or five levels deep on its own. That adaptivity is the whole
reason the swarm is worth having.
"""

from __future__ import annotations

from ..models import Result, Task
from .base import Bot, register


def subdivide(bbox) -> list[list[float]]:
    minlat, minlng, maxlat, maxlng = bbox
    midlat = (minlat + maxlat) / 2
    midlng = (minlng + maxlng) / 2
    return [
        [minlat, minlng, midlat, midlng],
        [minlat, midlng, midlat, maxlng],
        [midlat, minlng, maxlat, midlng],
        [midlat, midlng, maxlat, maxlng],
    ]


def tile_region(bbox, step: float) -> list[list[float]]:
    """Cover ``bbox`` with tiles of at most ``step`` degrees on a side."""
    minlat, minlng, maxlat, maxlng = bbox
    step = max(step, 0.01)
    tiles = []
    lat = minlat
    while lat < maxlat - 1e-9:
        lng = minlng
        top = min(lat + step, maxlat)
        while lng < maxlng - 1e-9:
            right = min(lng + step, maxlng)
            tiles.append([round(lat, 6), round(lng, 6), round(top, 6), round(right, 6)])
            lng = right
        lat = top
    return tiles


@register
class GridBot(Bot):
    name = "grid"
    accepts = {"region"}

    async def run(self, task: Task) -> Result:
        bbox = task.payload.get("bbox")
        if not bbox or len(bbox) != 4:
            return Result.empty("region has no usable bbox")
        step = float(task.payload.get("tile_deg", self.ctx.opt("grid.tile_deg", 0.25)))
        region = task.payload.get("name", "region")
        tiles = tile_region(bbox, step)
        tasks = [
            task.child("tile", {"bbox": t, "region": region}, priority=20, origin=self.name)
            for t in tiles
        ]
        # Region-level text queries run alongside the geographic sweep: some
        # units only ever show up on a stake website, never in a directory.
        for template in self.ctx.opt("grid.region_queries", []) or []:
            tasks.append(task.child("query", {"q": template.format(region=region)},
                                    priority=30, origin=self.name))
        return Result(tasks=tasks, note=f"{region}: {len(tiles)} tiles @ {step}deg")
