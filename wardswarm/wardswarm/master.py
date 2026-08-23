"""The master bot.

It does not scrape anything itself. It owns the things that must be owned
centrally so that a hundred side bots can be dumb and safe:

  frontier      a deduped priority queue of work
  routing       one task fans out to *every* bot that accepts its kind
  concurrency   an elastic limiter that opens up when the run is healthy and
                halves itself when error rate climbs (AIMD)
  budgets       hard ceilings on tasks, fetches, wall clock and depth
  retries       failed work goes back to the frontier with backoff, then dies
  phases        discovery drains first, then resolve -> validate -> export
  bookkeeping   per-bot stats, checkpointing, resumability

Side bots only ever return facts and more work. Everything else is here.
"""

from __future__ import annotations

import asyncio
import heapq
import time
from dataclasses import dataclass, field

from .bots.base import REGISTRY, Bot, Context, bots_for
from .models import Result, Task
from .politeness import backoff_delay

DISCOVERY_KINDS = {"region", "tile", "query", "page", "parse", "geocode", "stake"}
FINALIZE_PHASES = [("resolve", "resolve"), ("validate", "validate"), ("export", "export")]


@dataclass(order=True)
class WorkItem:
    priority: int
    seq: int
    task: Task = field(compare=False)
    bot_name: str = field(compare=False, default="")
    not_before: float = field(compare=False, default=0.0)

    @property
    def key(self) -> str:
        return f"{self.task.id}:{self.bot_name}"


class Elastic:
    """A semaphore whose capacity moves with observed health.

    Additive increase while things are going well, multiplicative decrease the
    moment errors spike. This is what keeps a wide swarm from turning into an
    accidental flood when a source starts rate-limiting.
    """

    def __init__(self, start: int, lo: int, hi: int):
        self.limit = max(lo, min(start, hi))
        self.lo, self.hi = lo, hi
        self.inflight = 0
        self._cond = asyncio.Condition()
        self._window: list[bool] = []

    async def __aenter__(self):
        async with self._cond:
            while self.inflight >= self.limit:
                await self._cond.wait()
            self.inflight += 1

    async def __aexit__(self, *exc):
        async with self._cond:
            self.inflight -= 1
            self._cond.notify()

    async def observe(self, ok: bool) -> None:
        self._window.append(ok)
        if len(self._window) < 20:
            return
        errors = self._window.count(False) / len(self._window)
        self._window = self._window[-10:]
        async with self._cond:
            if errors > 0.25:
                self.limit = max(self.lo, self.limit // 2)
            elif errors < 0.05:
                self.limit = min(self.hi, self.limit + 1)
                self._cond.notify()


@dataclass
class BotStat:
    runs: int = 0
    ok: int = 0
    failed: int = 0
    evidence: int = 0
    spawned: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {"runs": self.runs, "ok": self.ok, "failed": self.failed,
                "evidence": self.evidence, "spawned": self.spawned,
                "avg_ms": round(1000 * self.seconds / self.runs, 1) if self.runs else 0.0}


class Master:
    def __init__(self, ctx: Context, *, workers: int = 16, max_tasks: int = 20000,
                 max_fetches: int = 5000, max_depth: int = 6, deadline_s: float = 3600.0,
                 max_attempts: int = 3, verbose: bool = True):
        self.ctx = ctx
        self.workers = workers
        self.max_tasks = max_tasks
        self.max_fetches = max_fetches
        self.max_depth = max_depth
        self.deadline_s = deadline_s
        self.max_attempts = max_attempts
        self.verbose = verbose

        self._heap: list[WorkItem] = []
        self._seen: set[str] = set()
        self._seq = 0
        self._done = 0
        self._lock = asyncio.Lock()
        self._idle = asyncio.Event()
        self.limiter = Elastic(start=max(2, workers // 2), lo=2, hi=max(4, workers * 2))
        self.stats: dict[str, BotStat] = {}
        self.started = 0.0
        self.stop_reason = ""
        self._bots: dict[str, Bot] = {name: cls(ctx) for name, cls in REGISTRY.items()}

    # -- frontier ----------------------------------------------------------
    async def submit(self, task: Task, *, force: bool = False) -> int:
        """Expand a task into one work item per accepting bot. Returns how many
        were actually queued after dedupe."""
        if task.depth > self.max_depth:
            return 0
        accepting = [c.name for c in bots_for(task.kind)]
        if not accepting:
            self.log(f"no bot accepts kind={task.kind!r}, dropping")
            return 0
        queued = 0
        async with self._lock:
            for name in accepting:
                key = f"{task.id}:{name}"
                if key in self._seen and not force:
                    continue
                self._seen.add(key)
                self._seq += 1
                heapq.heappush(self._heap, WorkItem(task.priority, self._seq, task, name))
                queued += 1
        if queued:
            self.ctx.store.put_task(task)
            self._idle.set()
        return queued

    async def _next(self) -> WorkItem | None:
        async with self._lock:
            if not self._heap:
                return None
            now = time.time()
            # Respect retry backoff without blocking the whole heap.
            for i, item in enumerate(self._heap):
                if item.not_before <= now:
                    if i == 0:
                        return heapq.heappop(self._heap)
                    self._heap[i] = self._heap[-1]
                    self._heap.pop()
                    if i < len(self._heap):
                        heapq.heapify(self._heap)
                    return item
            return None

    async def _requeue(self, item: WorkItem, delay: float) -> None:
        async with self._lock:
            self._seq += 1
            heapq.heappush(self._heap, WorkItem(item.priority + 5, self._seq, item.task,
                                                item.bot_name, time.time() + delay))
        self._idle.set()

    def _pending(self) -> int:
        return len(self._heap)

    # -- budgets -----------------------------------------------------------
    def _over_budget(self) -> str:
        if self._done >= self.max_tasks:
            return f"task budget reached ({self.max_tasks})"
        if self.ctx.fetch.count >= self.max_fetches:
            return f"fetch budget reached ({self.max_fetches})"
        if time.time() - self.started > self.deadline_s:
            return f"deadline reached ({self.deadline_s:.0f}s)"
        return ""

    # -- execution ---------------------------------------------------------
    async def _execute(self, item: WorkItem) -> None:
        bot = self._bots[item.bot_name]
        stat = self.stats.setdefault(bot.name, BotStat())
        t0 = time.perf_counter()
        ok = True
        try:
            async with self.limiter:
                result = await bot.run(item.task)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            ok = False
            result = Result.empty(note=f"{type(e).__name__}: {e}")
            item.task.attempts += 1
            stat.failed += 1
            if item.task.attempts < self.max_attempts:
                delay = backoff_delay(item.task.attempts, base=2.0, cap=30.0)
                self.log(f"{bot.name} failed on {item.task.kind}: {result.note} "
                         f"(retry {item.task.attempts}/{self.max_attempts} in {delay:.1f}s)")
                await self._requeue(item, delay)
            else:
                self.log(f"{bot.name} gave up on {item.task.kind}: {result.note}")
                self.ctx.store.mark_task(item.task, "failed", result.note)
        finally:
            stat.runs += 1
            stat.seconds += time.perf_counter() - t0
            self._done += 1

        if not ok:
            await self.limiter.observe(False)
            return

        stat.ok += 1
        if result.evidence:
            stat.evidence += self.ctx.store.add_evidence(result.evidence)
        for child in result.tasks:
            stat.spawned += await self.submit(child)
        self.ctx.store.mark_task(item.task, "done")
        await self.limiter.observe(True)
        if result.note and self.verbose:
            self.log(f"{bot.name}: {result.note}")

    async def _worker(self, wid: int) -> None:
        while True:
            reason = self._over_budget()
            if reason:
                self.stop_reason = self.stop_reason or reason
                return
            item = await self._next()
            if item is None:
                if self._pending() == 0:
                    return
                await asyncio.sleep(0.05)   # only retry-delayed work is left
                continue
            await self._execute(item)

    async def drain(self) -> None:
        """Run until the frontier empties or a budget trips."""
        workers = [asyncio.create_task(self._worker(i)) for i in range(self.workers)]
        try:
            await asyncio.gather(*workers)
        finally:
            for w in workers:
                w.cancel()

    async def run(self, seeds: list[Task]) -> dict:
        self.started = time.time()
        run_id = self.ctx.store.start_run({
            "workers": self.workers, "max_tasks": self.max_tasks,
            "max_fetches": self.max_fetches, "seeds": [s.kind for s in seeds],
        })
        for s in seeds:
            await self.submit(s)

        self.log(f"discovery: {len(self._bots)} side bots registered, "
                 f"{self._pending()} work items seeded")
        await self.drain()

        # Finalize phases run strictly in order: each needs the previous one's
        # output to exist, so they cannot be part of the discovery frontier.
        for kind, label in FINALIZE_PHASES:
            if not bots_for(kind):
                continue
            self.log(f"phase: {label}")
            await self.submit(Task(kind=kind, payload={}, priority=1, origin="master"))
            await self.drain()

        stats = self.report()
        self.ctx.store.finish_run(run_id, stats)
        return stats

    # -- reporting ---------------------------------------------------------
    def report(self) -> dict:
        return {
            "elapsed_s": round(time.time() - self.started, 1),
            "work_items_done": self._done,
            "work_items_left": self._pending(),
            "stop_reason": self.stop_reason or "frontier drained",
            "fetches": self.ctx.fetch.count,
            "cache_hits": self.ctx.fetch.cache_hits,
            "robots_blocked": self.ctx.fetch.robots_blocked,
            "concurrency_final": self.limiter.limit,
            "bots": {name: s.as_dict() for name, s in sorted(self.stats.items())},
            "hosts": self.ctx.gov.stats(),
        }

    def log(self, msg: str) -> None:
        if self.verbose:
            self.ctx.log(f"[master] {msg}")
