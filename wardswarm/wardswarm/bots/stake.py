"""Stake bot -- expands a stake name into the queries most likely to find it.

Singles wards are usually documented on a stake site rather than a ward site,
so one stake name is worth several targeted searches. Deduping in the master
means the same stake discovered from thirty different wards costs one pass.
"""

from __future__ import annotations

from ..models import Result, Task
from .base import Bot, register

TEMPLATES = [
    "{stake} stake YSA ward meeting times",
    "{stake} stake young single adult sacrament",
    "{stake} stake singles ward schedule",
    "{stake} mid singles ward",
]


@register
class StakeBot(Bot):
    name = "stake"
    accepts = {"stake"}

    async def run(self, task: Task) -> Result:
        stake = (task.payload.get("stake") or "").strip()
        if not stake:
            return Result.empty("empty stake name")
        templates = self.ctx.opt("stake.templates", TEMPLATES) or TEMPLATES
        tasks = [
            task.child("query", {"q": t.format(stake=stake), "hint": stake},
                       priority=48, origin=self.name)
            for t in templates
        ]
        return Result(tasks=tasks, note=f"{stake}: {len(tasks)} queries")
