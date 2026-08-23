"""Export bot -- writes the index out in the shapes people actually use.

JSON for programs, CSV for spreadsheets, ICS so someone can subscribe to the
times in a calendar, and a short markdown digest for reading.
"""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from ..models import Result, Task
from .base import Bot, register

FIELDS = ["key", "name", "unit_number", "kind", "age_range", "language", "stake",
          "address", "lat", "lng", "meeting_day", "sacrament_time", "block_minutes",
          "confidence", "flags", "sources"]

WEEKDAY = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3,
           "Friday": 4, "Saturday": 5, "Sunday": 6}


def _next_weekday(day: str, today: date | None = None) -> date:
    today = today or date.today()
    target = WEEKDAY.get(day, 6)
    return today + timedelta(days=(target - today.weekday()) % 7)


def _ics(congs, calname: str = "Singles ward meeting times") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//wardswarm//EN",
             f"X-WR-CALNAME:{calname}"]
    for c in congs:
        if not c.sacrament_time:
            continue
        hh, _, mm = c.sacrament_time.partition(":")
        try:
            start = datetime.combine(_next_weekday(c.meeting_day),
                                     datetime.min.time()).replace(hour=int(hh), minute=int(mm))
        except ValueError:
            continue
        end = start + timedelta(minutes=c.block_minutes or 120)
        fmt = "%Y%m%dT%H%M%S"
        summary = f"{c.name} ({c.kind})".replace(",", "\\,")
        where = (c.address or "").replace(",", "\\,")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{c.key}@wardswarm",
            f"DTSTART;TZID=America/Denver:{start.strftime(fmt)}",
            f"DTEND;TZID=America/Denver:{end.strftime(fmt)}",
            "RRULE:FREQ=WEEKLY",
            f"SUMMARY:{summary}",
            f"LOCATION:{where}",
            f"DESCRIPTION:confidence={c.confidence} flags={'|'.join(c.flags)}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


@register
class ExportBot(Bot):
    name = "export"
    accepts = {"export"}

    async def run(self, task: Task) -> Result:
        out = Path(self.ctx.opt("output.dir", "out"))
        out.mkdir(parents=True, exist_ok=True)
        congs = self.ctx.store.congregations()
        min_conf = float(self.ctx.opt("output.min_confidence", 0.0))
        congs = [c for c in congs if c.confidence >= min_conf]
        congs.sort(key=lambda c: (c.sacrament_time or "99:99", c.name))

        rows = []
        for c in congs:
            d = c.__dict__.copy()
            d["flags"] = "|".join(c.flags)
            d["sources"] = "|".join(c.sources[:3])
            rows.append({k: d.get(k) for k in FIELDS})

        (out / "wards.json").write_text(
            json.dumps([c.__dict__ for c in congs], indent=2, default=str))
        with (out / "wards.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        (out / "wards.ics").write_text(_ics(congs))
        (out / "summary.md").write_text(self._summary(congs))
        return Result(note=f"wrote {len(congs)} rows to {out}/ (json, csv, ics, summary.md)")

    @staticmethod
    def _summary(congs) -> str:
        by_kind: dict[str, int] = {}
        by_time: dict[str, int] = {}
        for c in congs:
            by_kind[c.kind] = by_kind.get(c.kind, 0) + 1
            if c.sacrament_time:
                by_time[c.sacrament_time] = by_time.get(c.sacrament_time, 0) + 1
        lines = [f"# Singles ward index ({len(congs)} units)", "",
                 "## By kind", ""]
        for k, n in sorted(by_kind.items(), key=lambda kv: -kv[1]):
            lines.append(f"- {k}: {n}")
        lines += ["", "## By start time", ""]
        for t, n in sorted(by_time.items()):
            lines.append(f"- {t}: {n} " + "#" * min(n, 40))
        from .validate import INFORMATIONAL
        with_time = sum(1 for c in congs if c.sacrament_time)
        flagged = sum(1 for c in congs if set(c.flags) - INFORMATIONAL)
        lines += ["", "## Quality", "",
                  f"- with a stated time: {with_time}/{len(congs)}",
                  f"- carrying at least one flag: {flagged}/{len(congs)}",
                  "", "## Units", ""]
        for c in congs:
            t = c.sacrament_time or "  ?  "
            lines.append(f"- `{t}` **{c.name}** ({c.kind}) "
                         f"conf={c.confidence} {' '.join('`'+f+'`' for f in c.flags)}")
        return "\n".join(lines) + "\n"
