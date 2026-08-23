"""Watch bot -- diffs this run against the last one.

Meeting times get reshuffled every time a stake redraws boundaries, which is
the whole reason to re-run the swarm rather than scrape once. Running in the
validate phase means it reads the resolved index before the export bot
overwrites last run's file.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..models import Result, Task
from .base import Bot, register

TRACKED = ("name", "kind", "sacrament_time", "meeting_day", "address", "stake")


@register
class WatchBot(Bot):
    name = "watch"
    accepts = {"validate"}

    async def run(self, task: Task) -> Result:
        out = Path(self.ctx.opt("output.dir", "out"))
        previous_file = out / "wards.json"
        if not previous_file.exists():
            return Result.empty("no previous snapshot; nothing to diff")

        try:
            previous = {r["key"]: r for r in json.loads(previous_file.read_text())}
        except Exception as e:
            return Result.empty(f"unreadable snapshot: {e}")

        current = {c.key: c.__dict__ for c in self.ctx.store.congregations()}
        added = sorted(set(current) - set(previous))
        removed = sorted(set(previous) - set(current))
        changed = []
        for key in sorted(set(current) & set(previous)):
            deltas = {f: [previous[key].get(f), current[key].get(f)]
                      for f in TRACKED
                      if previous[key].get(f) != current[key].get(f)}
            if deltas:
                changed.append({"key": key, "name": current[key].get("name"),
                                "changes": deltas})

        out.mkdir(parents=True, exist_ok=True)
        (out / "changes.json").write_text(json.dumps(
            {"added": added, "removed": removed, "changed": changed}, indent=2, default=str))
        return Result(note=f"diff vs last run: +{len(added)} -{len(removed)} "
                           f"~{len(changed)} (out/changes.json)")
