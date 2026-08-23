"""Configuration: defaults, file overrides, deep merge."""

from __future__ import annotations

import copy
import json
from pathlib import Path

DEFAULTS = {
    "fetch": {
        "user_agent": ("wardswarm/0.1 (singles-ward meeting-time index; "
                       "contact: you@example.com)"),
        "timeout": 20.0,
        "max_attempts": 3,
        "cache_ttl_s": 86400,
        "offline": False,
    },
    "politeness": {
        "rate_per_sec": 0.5,
        "burst": 2,
        "max_inflight": 2,
        "obey_robots": True,
        "breaker_threshold": 6,
        "breaker_cooldown": 300.0,
        "per_host": {},
    },
    "master": {
        "workers": 16,
        "max_tasks": 20000,
        "max_fetches": 5000,
        "max_depth": 6,
        "deadline_s": 3600,
        "max_attempts": 3,
    },
    "grid": {
        "tile_deg": 0.25,
        "region_queries": [
            "{region} YSA ward sacrament meeting time",
            "{region} young single adult ward schedule",
            "{region} mid singles ward meeting time",
            "{region} stake singles ward times",
        ],
    },
    "locator": {"provider": "fixture", "file": "fixtures/congregations.json",
                "page_limit": 200},
    "search": {"provider": "fixture", "file": "fixtures/search.json", "limit": 8,
               "allow_hosts": [], "deny_hosts": []},
    "geocode": {"provider": "null"},
    "extract": {"min_score": 0.4},
    "resolve": {"name_similarity": 0.9},
    "filters": {"include_family": False},
    "output": {"dir": "out", "min_confidence": 0.0},
}


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None) -> dict:
    if not path:
        return copy.deepcopy(DEFAULTS)
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"config not found: {p}")
    return deep_merge(DEFAULTS, json.loads(p.read_text()))
