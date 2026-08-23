"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from . import __version__
from .adapters import build_all
from .bots import REGISTRY, Context
from .config import load_config
from .fetch import Fetcher
from .master import Master
from .models import Task
from .parsing import find_times, html_to_text
from .politeness import Governor, HostPolicy
from .store import Store

ROOT = Path(__file__).resolve().parent.parent


def make_logger(verbose: bool):
    start = time.time()

    def log(msg: str) -> None:
        if verbose:
            print(f"{time.time() - start:7.2f}s {msg}", flush=True)
    return log


def build_context(cfg: dict, db: str, *, offline: bool, verbose: bool, root: Path):
    store = Store(db)
    pol = cfg["politeness"]
    governor = Governor(
        HostPolicy(rate_per_sec=pol["rate_per_sec"], burst=pol["burst"],
                   max_inflight=pol["max_inflight"], obey_robots=pol["obey_robots"],
                   breaker_threshold=pol["breaker_threshold"],
                   breaker_cooldown=pol["breaker_cooldown"]),
        overrides=pol.get("per_host", {}),
        user_agent=cfg["fetch"]["user_agent"].split("/")[0],
    )
    fixture_pages = {}
    pages_index = cfg["fetch"].get("fixture_pages")
    if pages_index:
        index_path = root / pages_index
        if index_path.exists():
            mapping = json.loads(index_path.read_text())
            for url, rel in mapping.items():
                page = index_path.parent / rel
                if page.exists():
                    fixture_pages[url] = page.read_text()

    fetcher = Fetcher(store, governor, user_agent=cfg["fetch"]["user_agent"],
                      timeout=cfg["fetch"]["timeout"],
                      max_attempts=cfg["fetch"]["max_attempts"],
                      cache_ttl=cfg["fetch"]["cache_ttl_s"],
                      offline=offline or cfg["fetch"]["offline"],
                      fixture_pages=fixture_pages)
    adapters = build_all(cfg, fetcher, root)
    return Context(store, fetcher, governor, cfg, make_logger(verbose), adapters)


def load_seeds(args) -> list[Task]:
    seeds: list[Task] = []
    if args.region_file:
        data = json.loads(Path(args.region_file).read_text())
        regions = data if isinstance(data, list) else [data]
        for r in regions:
            seeds.append(Task(kind="region", payload=r, priority=10, origin="cli"))
    if args.bbox:
        minlat, minlng, maxlat, maxlng = [float(x) for x in args.bbox.split(",")]
        seeds.append(Task(kind="region",
                          payload={"name": args.name or "bbox",
                                   "bbox": [minlat, minlng, maxlat, maxlng]},
                          priority=10, origin="cli"))
    for q in args.query or []:
        seeds.append(Task(kind="query", payload={"q": q}, priority=15, origin="cli"))
    return seeds


async def run_swarm(args) -> int:
    cfg = load_config(args.config)
    if args.workers:
        cfg["master"]["workers"] = args.workers
    if args.out:
        cfg["output"]["dir"] = args.out
    root = Path(args.root) if args.root else ROOT
    ctx = build_context(cfg, args.db, offline=args.offline, verbose=not args.quiet, root=root)

    seeds = load_seeds(args)
    if args.resume:
        pending = ctx.store.pending_tasks()
        ctx.log(f"[cli] resuming {len(pending)} pending tasks")
        seeds.extend(pending)
    if not seeds:
        print("nothing to do: pass --region-file, --bbox or --query", file=sys.stderr)
        return 2

    m = cfg["master"]
    master = Master(ctx, workers=m["workers"], max_tasks=m["max_tasks"],
                    max_fetches=m["max_fetches"], max_depth=m["max_depth"],
                    deadline_s=m["deadline_s"], max_attempts=m["max_attempts"],
                    verbose=not args.quiet)
    stats = await master.run(seeds)
    print(json.dumps(stats, indent=2))
    ctx.store.close()
    return 0


def cmd_bots(args) -> int:
    from .bots import REGISTRY as R
    width = max(len(n) for n in R)
    for name, cls in sorted(R.items()):
        kinds = ",".join(sorted(cls.accepts))
        net = "net" if cls.networked else "   "
        module = sys.modules.get(cls.__module__)
        doc = (cls.__doc__ or getattr(module, "__doc__", "") or "").strip()
        doc = doc.splitlines()[0] if doc else cls.__module__
        print(f"{name:<{width}}  {net}  accepts[{kinds}]  {doc}")
    print(f"\n{len(R)} side bots registered.")
    return 0


def cmd_report(args) -> int:
    store = Store(args.db)
    congs = store.congregations()
    print(f"{len(congs)} congregations in {args.db}\n")
    for c in congs:
        print(f"{c.sacrament_time or '  ?  '}  {c.name:<40} {c.kind:<13} "
              f"conf={c.confidence:<5} {','.join(c.flags)}")
    store.close()
    return 0


def cmd_extract(args) -> int:
    """Dry-run the time extractor against a file or stdin -- how you tune it."""
    text = Path(args.path).read_text() if args.path != "-" else sys.stdin.read()
    if "<" in text[:2000]:
        text = html_to_text(text)
    hits = find_times(text)
    if not hits:
        print("no meeting time found")
        return 1
    for h in hits:
        print(f"{h['time']}  score={h['score']:<6} cue={h['cue']!r}\n    {h['context']}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="wardswarm", description=__doc__)
    p.add_argument("--version", action="version", version=f"wardswarm {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the swarm")
    r.add_argument("--region-file", help="JSON file with name/bbox (see regions/)")
    r.add_argument("--bbox", help="minlat,minlng,maxlat,maxlng")
    r.add_argument("--name", help="label for --bbox")
    r.add_argument("--query", action="append", help="seed a free-text query (repeatable)")
    r.add_argument("--config", help="JSON config file")
    r.add_argument("--db", default="state.db")
    r.add_argument("--out", help="output directory")
    r.add_argument("--root", help="directory fixtures are resolved against")
    r.add_argument("--workers", type=int)
    r.add_argument("--offline", action="store_true", help="cache/fixtures only, no network")
    r.add_argument("--resume", action="store_true", help="re-queue unfinished tasks")
    r.add_argument("--quiet", action="store_true")

    d = sub.add_parser("demo", help="end-to-end offline run on bundled fixtures")
    d.add_argument("--db", default="demo.db")
    d.add_argument("--out", default="out")
    d.add_argument("--quiet", action="store_true")

    b = sub.add_parser("bots", help="list registered side bots")

    rep = sub.add_parser("report", help="print the resolved index")
    rep.add_argument("--db", default="state.db")

    ex = sub.add_parser("extract", help="test the time extractor on a file ('-' for stdin)")
    ex.add_argument("path")

    args = p.parse_args(argv)

    if args.cmd == "bots":
        return cmd_bots(args)
    if args.cmd == "report":
        return cmd_report(args)
    if args.cmd == "extract":
        return cmd_extract(args)
    if args.cmd == "demo":
        Path(args.db).unlink(missing_ok=True)
        demo_args = argparse.Namespace(
            region_file=str(ROOT / "regions" / "demo.json"), bbox=None, name=None,
            query=None, config=str(ROOT / "config.demo.json"), db=args.db, out=args.out,
            root=str(ROOT), workers=8, offline=True, resume=False, quiet=args.quiet)
        return asyncio.run(run_swarm(demo_args))
    return asyncio.run(run_swarm(args))
