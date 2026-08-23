"""Extract bot -- pulls meeting times out of a fetched page.

The interesting case is a stake page that lists a dozen wards and a dozen
times. Attaching all of those to whichever ward happened to trigger the search
is how a scraper quietly poisons its own index, so this bot attributes each
time to the unit named nearest it and only falls back to the task's unit when
no name is in range. Pages like that are then a *cross-check* -- the same time
arriving from the ward's own page and its stake's page is what pushes a row's
confidence up.

Every plausible time is recorded with its score and the sentence it came from,
not just the winner: the resolver needs the alternatives to detect conflicts,
and a human auditing a surprising row needs the quote.
"""

from __future__ import annotations

from ..models import Evidence, Result, Task
from ..parsing import (entity_key, find_day, find_times, find_unit_names,
                       html_to_text, norm)
from .base import Bot, register


@register
class ExtractBot(Bot):
    name = "extract"
    accepts = {"parse"}

    async def run(self, task: Task) -> Result:
        url = task.payload["url"]
        row = self.ctx.store.cached(url)
        if not row or not row["body"]:
            return Result.empty(f"no cached body for {url}")

        text = html_to_text(row["body"])
        hint = task.payload.get("hint", "")
        default_key = task.payload.get("key") or entity_key(name=hint or url)
        hits = find_times(text)
        if not hits:
            return Result.empty(f"{url}: no meeting time stated")

        min_score = float(self.ctx.opt("extract.min_score", 0.4))
        page_units = find_unit_names(text)
        day = find_day(text)

        evidence: list[Evidence] = []
        attributed: dict[str, list[str]] = {}
        unattributed = 0

        for hit in hits:
            if hit["score"] < min_score:
                continue
            owner_name = None
            if page_units:
                owner_name = (self._owner(hit["context"], page_units)
                              if len(page_units) > 1 else page_units[0])
            if owner_name:
                key = entity_key(name=owner_name)
                # A page that names the unit next to the time is also decent
                # evidence for the unit's name itself.
                evidence.append(Evidence(key=key, field="name", value=owner_name,
                                         source_url=url, bot=self.name, confidence=0.5))
                label = owner_name
            elif page_units:
                # The page names units but none is near this time; attaching it
                # to the unit whose query happened to surface the page is how a
                # scraper poisons its own index. Drop it.
                unattributed += 1
                continue
            else:
                key, label = default_key, hint or "task unit"

            evidence.append(Evidence(
                key=key, field="sacrament_time", value=hit["time"], source_url=url,
                bot=self.name, confidence=hit["score"],
                note=f"cue={hit['cue']!r} :: {hit['context']}"))
            evidence.append(Evidence(key=key, field="meeting_day", value=day,
                                     source_url=url, bot=self.name, confidence=0.6))
            attributed.setdefault(label, []).append(hit["time"])
            if len(attributed) >= 40:      # a page this big is a directory dump
                break

        if not evidence:
            return Result.empty(
                f"{url}: {len(hits)} times found but none attributable "
                f"({unattributed} unowned, {len(page_units)} units named)")

        shown = ", ".join(f"{k}={'/'.join(v)}" for k, v in list(attributed.items())[:4])
        more = "" if len(attributed) <= 4 else f" (+{len(attributed) - 4} more)"
        return Result(evidence=evidence, note=f"{url}: {shown}{more}")

    @staticmethod
    def _owner(context: str, page_units: list[str]) -> str | None:
        """Which unit does this time belong to?

        The context window is centred on the time, so a unit name inside it is
        the one being discussed. When several appear, take the one whose name
        ends closest to the middle -- list items read "<name> ... <time>".
        """
        ctx_norm = norm(context)
        mid = len(ctx_norm) / 2
        best, best_dist = None, None
        for unit in page_units:
            pos = ctx_norm.find(norm(unit))
            if pos < 0:
                continue
            dist = abs((pos + len(norm(unit))) - mid)
            if best_dist is None or dist < best_dist:
                best, best_dist = unit, dist
        return best
