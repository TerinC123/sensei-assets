"""Classify bot -- decides what *kind* of unit a page is describing.

Runs on the same parse task as the extractor. A YSA ward, a mid-singles ward
and a family ward all publish times the same way; telling them apart is the
difference between the index being useful and being noise.
"""

from __future__ import annotations

from ..models import Evidence, Result, Task
from ..parsing import (classify_kind, entity_key, find_age_range, find_language,
                       html_to_text)
from .base import Bot, register


@register
class ClassifyBot(Bot):
    name = "classify"
    accepts = {"parse"}

    async def run(self, task: Task) -> Result:
        url = task.payload["url"]
        row = self.ctx.store.cached(url)
        if not row or not row["body"]:
            return Result.empty(f"no cached body for {url}")
        text = html_to_text(row["body"])[:20000]
        hint = task.payload.get("hint", "")
        key = task.payload.get("key") or entity_key(name=hint or url)

        kind, conf = classify_kind(f"{hint} {text}")
        evidence = [Evidence(key=key, field="kind", value=kind, source_url=url,
                             bot=self.name, confidence=conf)]
        age = find_age_range(text)
        if age:
            evidence.append(Evidence(key=key, field="age_range", value=age, source_url=url,
                                     bot=self.name, confidence=0.7))
        lang = find_language(f"{hint} {text[:2000]}")
        if lang:
            evidence.append(Evidence(key=key, field="language", value=lang, source_url=url,
                                     bot=self.name, confidence=0.6))
        return Result(evidence=evidence, note=f"{url}: kind={kind} ({conf:.2f})")
