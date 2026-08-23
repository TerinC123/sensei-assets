"""Domain parsing: turning prose about a ward into structured fields.

This is where most of the accuracy lives. Meeting times appear in the wild as
"Sacrament Meeting: 9:00 AM", "we meet at 1 p.m.", "Sunday 11-1", "Block starts
1230" and a hundred other shapes, sitting next to times that are *not* the
sacrament meeting (institute, FHE, break-the-fast). So we do not just grab the
first time on the page: every candidate time is scored by the cue nearest to
it, and negative cues subtract.
"""

from __future__ import annotations

import html
import re
import unicodedata

# --- text prep -----------------------------------------------------------

_SCRIPT_STYLE = re.compile(r"<(script|style|noscript)\b.*?</\1>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")


def html_to_text(markup: str) -> str:
    """Cheap, dependency-free HTML flattening that preserves block structure."""
    s = _SCRIPT_STYLE.sub(" ", markup or "")
    s = re.sub(r"<br\s*/?>|</(p|div|li|tr|h[1-6]|section)>", "\n", s, flags=re.I)
    s = re.sub(r"</t[dh]>", " | ", s, flags=re.I)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = unicodedata.normalize("NFKC", s)
    s = _WS.sub(" ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


# --- times ---------------------------------------------------------------

DAYS = {
    "sunday": "Sunday", "sun": "Sunday", "sundays": "Sunday",
    "saturday": "Saturday", "sat": "Saturday",
    "friday": "Friday", "thursday": "Thursday", "wednesday": "Wednesday",
    "tuesday": "Tuesday", "monday": "Monday",
}

_TIME = re.compile(
    r"""(?<![\d:])
        (?P<h>1[0-2]|0?[1-9]|1[3-9]|2[0-3])
        (?:\s*[:.∶]\s*(?P<m>[0-5]\d))?
        \s*(?P<mer>[ap]\s*\.?\s*m\.?|[ap]\.m\.|[ap]m|noon)?
        (?![\d])""",
    re.I | re.X,
)

STRONG_CUES = ("sacrament meeting", "sacrament service", "sacrament")
MEDIUM_CUES = (
    "meeting time", "meets at", "meet at", "we meet", "worship service",
    "church starts", "church begins", "starts at", "begins at", "block",
    "meeting schedule", "sunday services", "schedule", "services",
)
DAY_CUES = ("sunday", "sundays")
NEGATIVE_CUES = (
    "institute", "family home evening", "fhe", "activity", "activities",
    "break the fast", "break-the-fast", "linger longer", "temple", "seminary",
    "office hours", "offices open", "choir practice", "ward council",
    "bishopric", "correlation", "devotional", "fireside", "mission prep",
    "ministering interviews", "temple trip", "basketball", "volleyball",
    "game night", "dinner group", "closed", "open until", "open from",
)

CUE_WEIGHTS = (
    [(c, 0.95) for c in STRONG_CUES]
    + [(c, 0.62) for c in MEDIUM_CUES]
    + [(c, 0.45) for c in DAY_CUES]
    + [(c, -1.0) for c in NEGATIVE_CUES]
)

#: A cue that sits *after* the time is weaker evidence than one before it
#: ("Sacrament meeting 9:00" is the normal order), so push it away.
TRAILING_PENALTY = 25
#: A negative cue vetoes even when a positive cue is slightly nearer -- being
#: wrong about "Ward council meets at 11:30" is worse than missing a time.
VETO_MARGIN = 20

# Sacrament meetings realistically start between these hours.
PLAUSIBLE = (7, 20)

_RANGE_AFTER = re.compile(
    r"^\s*(?:to|until|till|[-\u2010-\u2015])\s*\d{1,2}(?::\d{2})?\s*[ap]\.?\s?m", re.I)
_RANGE_BEFORE = re.compile(
    r"\d{1,2}(?::\d{2})?\s*(?:[ap]\.?\s?m\.?)?\s*(?:to|until|till|[-\u2010-\u2015])\s*$",
    re.I)


def _to_24h(hour: int, minute: int, mer: str | None) -> tuple[int, int] | None:
    if mer:
        m = mer.replace(" ", "").replace(".", "").lower()
        if m == "noon":
            return 12, 0
        if m.startswith("p") and hour != 12:
            hour += 12
        elif m.startswith("a") and hour == 12:
            hour = 0
    else:
        # No meridiem. A church block never starts at 1-6am, so read a bare
        # 1:00-6:00 as afternoon and leave 7-12 alone.
        if 1 <= hour <= 6:
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _nearest_cues(ctx: str, pos: int) -> tuple[tuple[float, float, str] | None,
                                               tuple[float, float, str] | None]:
    """Nearest positive and nearest negative cue as (distance, weight, cue)."""
    low = ctx.lower()
    best_pos = best_neg = None
    for cue, weight in CUE_WEIGHTS:
        idx = low.find(cue)
        while idx != -1:
            end = idx + len(cue)
            if idx <= pos <= end:
                dist = 0.0
            elif end <= pos:
                dist = float(pos - end)
            else:
                dist = float(idx - pos) + TRAILING_PENALTY
            entry = (dist, weight, cue)
            if weight < 0:
                if best_neg is None or dist < best_neg[0]:
                    best_neg = entry
            else:
                # Nearer wins; equal distance goes to the stronger cue.
                if best_pos is None or (dist, -weight) < (best_pos[0], -best_pos[1]):
                    best_pos = entry
            idx = low.find(cue, idx + 1)
    return best_pos, best_neg


def _is_operating_hours(text: str, start: int, end: int) -> bool:
    """"9:00 AM to 5:00 PM" is a door being open, not a meeting starting."""
    return bool(_RANGE_AFTER.match(text[end:end + 24])
                or _RANGE_BEFORE.search(text[max(0, start - 24):start]))


def find_times(text: str, *, window_before: int = 90, window_after: int = 55) -> list[dict]:
    """All plausible meeting times in ``text``, each scored by its nearest cue.

    Scoring is by *proximity*, not mere presence: a page that lists a stake's
    wards has "sacrament meeting" near every time and "fireside" near one of
    them, and only distance tells them apart. An empty list means "this page
    does not state a meeting time", which is a useful answer -- much better
    than guessing at the first number on the page.
    """
    out: list[dict] = []
    for m in _TIME.finditer(text):
        hour = int(m.group("h"))
        minute = int(m.group("m") or 0)
        mer = m.group("mer")
        # A bare integer with no colon and no meridiem is almost always not a
        # time (unit numbers, street numbers, ages).
        if not m.group("m") and not mer:
            continue
        parsed = _to_24h(hour, minute, mer)
        if parsed is None:
            continue
        h24, mi = parsed
        if not (PLAUSIBLE[0] <= h24 <= PLAUSIBLE[1]):
            continue
        if _is_operating_hours(text, m.start(), m.end()):
            continue

        lo = max(0, m.start() - window_before)
        hi = min(len(text), m.end() + window_after)
        ctx = text[lo:hi]
        pos = m.start() - lo
        positive, negative = _nearest_cues(ctx, pos)
        if positive is None:
            continue
        if negative is not None and negative[0] <= positive[0] + VETO_MARGIN:
            continue

        dist, weight, cue = positive
        score = weight - 0.15 * min(dist, 90.0) / 90.0
        # Half-hour boundaries are the norm for a meeting block.
        if mi not in (0, 30):
            score -= 0.15
        if score <= 0:
            continue
        out.append({
            "time": f"{h24:02d}:{mi:02d}",
            "score": round(min(0.99, max(0.05, score)), 3),
            "cue": cue,
            "distance": round(dist, 1),
            "context": " ".join(ctx.split())[:200],
        })
    out.sort(key=lambda d: (-d["score"], d["time"]))
    return out


def best_time(text: str) -> dict | None:
    hits = find_times(text)
    return hits[0] if hits else None


#: A unit name as it appears in running text: "Provo YSA 12th Ward",
#: "Orem Mid-Singles Ward", "Provo Spanish YSA Branch".
UNIT_NAME = re.compile(
    r"\b((?:[A-Z][\w'&.\u2010-\u2015-]*|\d+(?:st|nd|rd|th))"
    r"(?:[ \t](?:of|the|[A-Z0-9][\w'&.\u2010-\u2015-]*|\d+(?:st|nd|rd|th))){0,5}"
    r"[ \t](?:Ward|Branch))\b")


def find_unit_names(text: str) -> list[str]:
    """Every congregation name mentioned in ``text``, in order of appearance."""
    seen, out = set(), []
    for m in UNIT_NAME.finditer(text):
        name = " ".join(m.group(1).split())
        k = norm(name)
        if k and k not in seen:
            seen.add(k)
            out.append(name)
    return out


def find_day(text: str) -> str:
    t = text.lower()
    for word, day in DAYS.items():
        if re.search(rf"\b{word}\b", t):
            return day
    return "Sunday"


# --- congregation kind ---------------------------------------------------

YSA_PAT = re.compile(
    r"\b(ysa|y\.s\.a\.|young single adults?|young singles?|singles? ward|"
    r"singles? branch|university ward|student ward)\b", re.I)
MID_PAT = re.compile(r"\b(mid[\s-]?singles?|mid[\s-]?single adults?)\b", re.I)
SA_PAT = re.compile(r"\b(single adults?|sa ward)\b", re.I)
AGE_PAT = re.compile(r"\bages?\s*(\d{2})\s*(?:[-–—]|to)\s*(\d{2})\b", re.I)
AGE_OPEN = re.compile(r"\bages?\s*(\d{2})\s*\+", re.I)


def classify_kind(text: str) -> tuple[str, float]:
    """Return (kind, confidence). Order matters: 'mid singles' also matches
    'singles', and 'young single adult' also matches 'single adult'."""
    if MID_PAT.search(text):
        return "mid_singles", 0.9
    if YSA_PAT.search(text):
        return "ysa", 0.9
    if SA_PAT.search(text):
        return "single_adult", 0.8
    ages = AGE_PAT.search(text)
    if ages:
        lo, hi = int(ages.group(1)), int(ages.group(2))
        if lo >= 18 and hi <= 31:
            return "ysa", 0.7
        if lo >= 30 and hi <= 55:
            return "mid_singles", 0.65
    return "family", 0.4


def find_age_range(text: str) -> str | None:
    m = AGE_PAT.search(text)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = AGE_OPEN.search(text)
    if m:
        return f"{m.group(1)}+"
    return None


LANG_PAT = re.compile(
    r"\b(spanish|espanol|tongan|samoan|mandarin|chinese|korean|japanese|"
    r"portuguese|french|vietnamese|tagalog|russian|asl|sign language|"
    r"hmong|arabic|farsi|navajo|marshallese)\b", re.I)


def find_language(text: str) -> str | None:
    m = LANG_PAT.search(text)
    return m.group(1).title() if m else None


# --- addresses -----------------------------------------------------------

STATE_ZIP = re.compile(r"\b([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b")


def normalize_address(addr: str) -> str:
    a = " ".join((addr or "").split())
    a = re.sub(r"\bSt\.?\b", "Street", a, flags=re.I)
    a = re.sub(r"\bAve\.?\b", "Avenue", a, flags=re.I)
    a = re.sub(r"\bRd\.?\b", "Road", a, flags=re.I)
    a = re.sub(r"\bBlvd\.?\b", "Boulevard", a, flags=re.I)
    a = re.sub(r"\bN\.?\b", "North", a)
    a = re.sub(r"\bS\.?\b", "South", a)
    a = re.sub(r"\bE\.?\b", "East", a)
    a = re.sub(r"\bW\.?\b", "West", a)
    return a.strip(" ,")


def entity_key(*, unit_number=None, name="", address="", stake="") -> str:
    """Stable identity for a congregation across sources.

    Unit number is authoritative when a source gives one; otherwise fall back
    to normalized name + locality, which the resolver later fuzzy-merges.
    """
    if unit_number:
        return f"unit:{str(unit_number).strip()}"
    base = norm(name)
    loc = norm(address)[:40] or norm(stake)[:40]
    return "n:" + re.sub(r"\s+", "-", f"{base} {loc}".strip())[:80]
