"""Validate bot -- the swarm's own critic.

Everything upstream is optimistic. This bot is the one that says "you have a
ward with no stated time", "two sources disagree", "that time is not on a
Sunday", "this came from exactly one page so do not trust it". Rows keep their
flags in the output; nothing is silently dropped.
"""

from __future__ import annotations

from ..models import Result, Task
from .base import Bot, register

SINGLE_KINDS = {"ysa", "mid_singles", "single_adult"}
#: Provenance markers, not quality problems -- they should not make a row look
#: suspect in the summary.
INFORMATIONAL = {"merged"}
#: Nothing here is ever certain: a ward can change its time next Sunday and no
#: source we can read will say so until someone updates a page.
CEILING = 0.95
COMMON_STARTS = {"09:00", "09:30", "10:00", "10:30", "11:00", "11:30",
                 "12:30", "13:00", "13:30", "14:00", "14:30"}


@register
class ValidateBot(Bot):
    name = "validate"
    accepts = {"validate"}

    async def run(self, task: Task) -> Result:
        store = self.ctx.store
        counts = {"ok": 0, "flagged": 0}
        for c in store.congregations():
            flags = set(c.flags)
            penalty = 0.0

            if not c.sacrament_time:
                flags.add("no_time")
                penalty += 0.4
            else:
                hh, _, mm = c.sacrament_time.partition(":")
                try:
                    hour = int(hh)
                except ValueError:
                    hour = -1
                if not 7 <= hour <= 20:
                    flags.add("implausible_time")
                    penalty += 0.3
                elif c.sacrament_time not in COMMON_STARTS:
                    flags.add("unusual_start")
                    penalty += 0.05

            if c.meeting_day != "Sunday":
                flags.add("non_sunday")
                penalty += 0.1
            if c.kind not in SINGLE_KINDS:
                flags.add("kind_uncertain")
                penalty += 0.15
            if [x for x in c.conflicts if x.get("field") == "sacrament_time"]:
                flags.add("conflicting_times")
                penalty += 0.25
            if len(c.sources) <= 1:
                flags.add("single_source")
                penalty += 0.15
            if c.lat is None or c.lng is None:
                flags.add("no_coordinates")
                penalty += 0.05

            c.flags = sorted(flags)
            c.confidence = round(max(0.0, min(CEILING, c.confidence - penalty)), 3)
            store.upsert_congregation(c)
            counts["flagged" if (flags - INFORMATIONAL) else "ok"] += 1

        return Result(note=f"{counts['ok']} clean, {counts['flagged']} flagged")
