"""Master, politeness, store and resolver -- the machinery around the bots."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from wardswarm.bots.base import Bot, Context, REGISTRY, register
from wardswarm.bots.grid import subdivide, tile_region
from wardswarm.bots.resolve import ResolveBot, similar, vote
from wardswarm.master import Elastic, Master
from wardswarm.models import Congregation, Evidence, Task
from wardswarm.politeness import Governor, HostPolicy, TokenBucket, backoff_delay
from wardswarm.store import Store


class TestGrid(unittest.TestCase):
    def test_tiles_cover_the_region(self):
        tiles = tile_region([40.0, -112.0, 40.4, -111.6], 0.2)
        self.assertEqual(len(tiles), 4)
        self.assertEqual(min(t[0] for t in tiles), 40.0)
        self.assertEqual(max(t[2] for t in tiles), 40.4)

    def test_ragged_edges_are_clipped_not_dropped(self):
        tiles = tile_region([40.0, -112.0, 40.25, -111.9], 0.2)
        self.assertEqual(max(t[2] for t in tiles), 40.25)
        self.assertEqual(max(t[3] for t in tiles), -111.9)

    def test_subdivide_quarters_a_tile(self):
        quads = subdivide([0, 0, 2, 2])
        self.assertEqual(len(quads), 4)
        self.assertIn([0, 0, 1, 1], quads)
        self.assertIn([1, 1, 2, 2], quads)


class TestVote(unittest.TestCase):
    def test_confidence_weighted_winner(self):
        winner, share, conflicts = vote([("09:00", 0.5, "a"), ("13:00", 0.95, "b")])
        self.assertEqual(winner, "13:00")
        self.assertGreater(share, 0.5)
        self.assertEqual(conflicts[0]["value"], "09:00")

    def test_agreement_beats_a_single_confident_claim(self):
        winner, _, _ = vote([("09:00", 0.6, "a"), ("09:00", 0.6, "b"), ("13:00", 0.95, "c")])
        self.assertEqual(winner, "09:00")

    def test_a_distant_runner_up_is_not_recorded_as_a_conflict(self):
        _, _, conflicts = vote([("09:00", 0.95, "a"), ("13:00", 0.1, "b")])
        self.assertEqual(conflicts, [])

    def test_empty_claims(self):
        self.assertEqual(vote([])[0], None)


class TestSimilarity(unittest.TestCase):
    def test_reordered_name_matches(self):
        self.assertGreaterEqual(similar("Provo YSA 12th Ward", "12th YSA Ward (Provo)"), 0.9)

    def test_different_ordinals_do_not_match(self):
        self.assertLess(similar("Provo YSA 12th Ward", "Provo YSA 45th Ward"), 0.9)


class TestStore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "t.db")

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def test_task_dedupe(self):
        t = Task(kind="tile", payload={"bbox": [1, 2, 3, 4]})
        same = Task(kind="tile", payload={"bbox": [1, 2, 3, 4]}, priority=99)
        self.assertTrue(self.store.put_task(t))
        self.assertFalse(self.store.put_task(same))

    def test_identical_claims_are_only_counted_once(self):
        ev = Evidence(key="unit:1", field="sacrament_time", value="09:00",
                      source_url="http://x", bot="extract", confidence=0.9)
        self.store.add_evidence([ev])
        self.store.add_evidence([ev])
        rows = [e for e in self.store.evidence_for("unit:1") if e.field == "sacrament_time"]
        self.assertEqual(len(rows), 1)

    def test_differing_sources_are_separate_claims(self):
        for url in ("http://a", "http://b"):
            self.store.add_evidence([Evidence(key="unit:1", field="sacrament_time",
                                              value="09:00", source_url=url,
                                              bot="extract", confidence=0.9)])
        self.assertEqual(len(self.store.evidence_for("unit:1")), 2)

    def test_congregation_round_trip(self):
        c = Congregation(key="unit:1", name="Provo YSA 12th Ward", kind="ysa",
                         sacrament_time="09:00", flags=["merged"], sources=["http://a"])
        self.store.upsert_congregation(c)
        got = self.store.congregations()[0]
        self.assertEqual((got.name, got.sacrament_time, got.flags), (c.name, "09:00", ["merged"]))

    def test_pending_tasks_survive_for_resume(self):
        self.store.put_task(Task(kind="tile", payload={"bbox": [1, 2, 3, 4]}))
        self.assertEqual(len(self.store.pending_tasks()), 1)


class TestPoliteness(unittest.IsolatedAsyncioTestCase):
    async def test_token_bucket_enforces_a_rate(self):
        bucket = TokenBucket(rate=20.0, burst=1)
        started = time.monotonic()
        for _ in range(4):
            await bucket.take()
        # 1 free token then 3 refills at 20/s = ~0.15s.
        self.assertGreater(time.monotonic() - started, 0.10)

    async def test_a_hundred_callers_share_one_host_budget(self):
        gov = Governor(HostPolicy(rate_per_sec=50.0, burst=1, max_inflight=2))

        async def hit():
            st = await gov.acquire("example.org")
            gov.release(st)

        started = time.monotonic()
        await asyncio.gather(*[hit() for _ in range(20)])
        elapsed = time.monotonic() - started
        self.assertGreater(elapsed, 0.3)          # 19 refills at 50/s
        self.assertEqual(gov.stats()["example.org"]["requests"], 20)

    async def test_repeated_failures_trip_the_breaker(self):
        gov = Governor(HostPolicy(rate_per_sec=1000.0, breaker_threshold=3,
                                  breaker_cooldown=60.0))
        st = await gov.state("example.org")
        for _ in range(3):
            gov.record(st, False)
        self.assertTrue(gov.tripped("example.org"))

    async def test_success_resets_the_failure_count(self):
        gov = Governor(HostPolicy(rate_per_sec=1000.0, breaker_threshold=3))
        st = await gov.state("example.org")
        gov.record(st, False)
        gov.record(st, False)
        gov.record(st, True)
        gov.record(st, False)
        self.assertFalse(gov.tripped("example.org"))

    def test_backoff_is_bounded_and_jittered(self):
        values = [backoff_delay(5, base=1.0, cap=10.0) for _ in range(50)]
        self.assertTrue(all(0 <= v <= 10.0 for v in values))
        self.assertGreater(len(set(values)), 1)


class TestElastic(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_runs_open_up(self):
        e = Elastic(start=4, lo=2, hi=16)
        for _ in range(20):
            await e.observe(True)
        self.assertGreater(e.limit, 4)

    async def test_errors_halve_the_limit(self):
        e = Elastic(start=8, lo=2, hi=16)
        for i in range(20):
            await e.observe(i % 2 == 0)
        self.assertLessEqual(e.limit, 4)

    async def test_limit_never_falls_below_the_floor(self):
        e = Elastic(start=4, lo=2, hi=16)
        for _ in range(200):
            await e.observe(False)
        self.assertEqual(e.limit, 2)


def make_ctx(tmp: Path):
    class NullFetch:
        count = 0
        cache_hits = 0
        robots_blocked = 0
    return Context(Store(tmp / "m.db"), NullFetch(), Governor(), {}, lambda m: None, {})


class TestMaster(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.saved = dict(REGISTRY)
        REGISTRY.clear()

    def tearDown(self):
        REGISTRY.clear()
        REGISTRY.update(self.saved)
        self.dir.cleanup()

    async def test_one_task_fans_out_to_every_accepting_bot(self):
        seen = []

        @register
        class A(Bot):
            name, accepts = "a", {"x"}

            async def run(self, task):
                seen.append("a")
                from wardswarm.models import Result
                return Result.empty()

        @register
        class B(Bot):
            name, accepts = "b", {"x"}

            async def run(self, task):
                seen.append("b")
                from wardswarm.models import Result
                return Result.empty()

        m = Master(make_ctx(Path(self.dir.name)), workers=4, verbose=False)
        await m.run([Task(kind="x", payload={"n": 1})])
        self.assertEqual(sorted(seen), ["a", "b"])

    async def test_duplicate_work_is_only_run_once(self):
        runs = []

        @register
        class Spammer(Bot):
            name, accepts = "spam", {"x"}

            async def run(self, task):
                from wardswarm.models import Result
                runs.append(task.payload["n"])
                # Every call re-emits the same child task.
                return Result(tasks=[task.child("x", {"n": 2})])

        m = Master(make_ctx(Path(self.dir.name)), workers=4, verbose=False)
        await m.run([Task(kind="x", payload={"n": 1})])
        self.assertEqual(sorted(runs), [1, 2])

    async def test_task_budget_stops_a_runaway_bot(self):
        @register
        class Forever(Bot):
            name, accepts = "forever", {"x"}
            _n = 0

            async def run(self, task):
                from wardswarm.models import Result
                Forever._n += 1
                return Result(tasks=[task.child("x", {"n": Forever._n})])

        m = Master(make_ctx(Path(self.dir.name)), workers=4, max_tasks=25,
                   max_depth=1000, verbose=False)
        stats = await m.run([Task(kind="x", payload={"n": 0})])
        self.assertIn("task budget", stats["stop_reason"])
        self.assertLessEqual(stats["work_items_done"], 25 + m.workers)

    async def test_depth_limit_stops_unbounded_recursion(self):
        @register
        class Deep(Bot):
            name, accepts = "deep", {"x"}

            async def run(self, task):
                from wardswarm.models import Result
                return Result(tasks=[task.child("x", {"n": task.depth + 1})])

        m = Master(make_ctx(Path(self.dir.name)), workers=2, max_depth=3, verbose=False)
        stats = await m.run([Task(kind="x", payload={"n": 0})])
        self.assertEqual(stats["stop_reason"], "frontier drained")
        self.assertEqual(stats["bots"]["deep"]["runs"], 4)   # depths 0..3

    async def test_a_failing_bot_is_retried_then_given_up_on(self):
        attempts = []

        @register
        class Flaky(Bot):
            name, accepts = "flaky", {"x"}

            async def run(self, task):
                attempts.append(1)
                raise RuntimeError("boom")

        m = Master(make_ctx(Path(self.dir.name)), workers=2, max_attempts=3, verbose=False)
        stats = await m.run([Task(kind="x", payload={})])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(stats["bots"]["flaky"]["failed"], 3)

    async def test_one_broken_bot_does_not_stop_the_others(self):
        from wardswarm.models import Result

        @register
        class Broken(Bot):
            name, accepts = "broken", {"x"}

            async def run(self, task):
                raise RuntimeError("boom")

        @register
        class Fine(Bot):
            name, accepts = "fine", {"x"}

            async def run(self, task):
                return Result(evidence=[Evidence(key="k", field="name", value="v",
                                                 source_url="s", bot="fine")])

        m = Master(make_ctx(Path(self.dir.name)), workers=2, max_attempts=2, verbose=False)
        stats = await m.run([Task(kind="x", payload={})])
        self.assertEqual(stats["bots"]["fine"]["ok"], 1)
        self.assertEqual(stats["bots"]["broken"]["failed"], 2)


class TestResolver(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ctx = make_ctx(Path(self.dir.name))
        self.ctx.config = {"filters": {"include_family": False},
                           "resolve": {"name_similarity": 0.9}}

    def tearDown(self):
        self.ctx.store.close()
        self.dir.cleanup()

    async def _resolve(self, evidence):
        self.ctx.store.add_evidence(evidence)
        await ResolveBot(self.ctx).run(Task(kind="resolve"))
        return self.ctx.store.congregations()

    async def test_two_keys_for_one_ward_are_merged(self):
        ev = []
        for key, name in [("unit:1000012", "Provo YSA 12th Ward"),
                          ("n:12th-ysa-ward-provo", "12th YSA Ward (Provo)")]:
            ev += [
                Evidence(key=key, field="name", value=name, source_url=key, bot="t",
                         confidence=0.9),
                Evidence(key=key, field="kind", value="ysa", source_url=key, bot="t",
                         confidence=0.9),
                Evidence(key=key, field="sacrament_time", value="09:00", source_url=key,
                         bot="t", confidence=0.9),
            ]
        ev.append(Evidence(key="unit:1000012", field="unit_number", value="1000012",
                           source_url="dir", bot="t", confidence=0.99))
        congs = await self._resolve(ev)
        self.assertEqual(len(congs), 1)
        self.assertEqual(congs[0].name, "Provo YSA 12th Ward")   # unit number wins
        self.assertIn("merged", congs[0].flags)

    async def test_two_different_wards_are_not_merged(self):
        ev = []
        for key, name in [("unit:1", "Provo YSA 12th Ward"), ("unit:2", "Provo YSA 45th Ward")]:
            ev += [Evidence(key=key, field="name", value=name, source_url=key, bot="t",
                            confidence=0.9),
                   Evidence(key=key, field="unit_number", value=key[-1], source_url=key,
                            bot="t", confidence=0.99),
                   Evidence(key=key, field="kind", value="ysa", source_url=key, bot="t",
                            confidence=0.9)]
        self.assertEqual(len(await self._resolve(ev)), 2)

    async def test_family_wards_are_filtered_out(self):
        ev = [Evidence(key="unit:9", field="name", value="Riverside 8th Ward",
                       source_url="d", bot="t", confidence=0.9),
              Evidence(key="unit:9", field="kind", value="family", source_url="d",
                       bot="t", confidence=0.9)]
        self.assertEqual(await self._resolve(ev), [])

    async def test_evidence_that_never_names_a_unit_is_dropped(self):
        ev = [Evidence(key="n:some-stake", field="sacrament_time", value="09:00",
                       source_url="d", bot="t", confidence=0.9),
              Evidence(key="n:some-stake", field="kind", value="ysa", source_url="d",
                       bot="t", confidence=0.9)]
        self.assertEqual(await self._resolve(ev), [])

    async def test_disagreement_is_recorded_not_hidden(self):
        ev = [Evidence(key="unit:5", field="name", value="Provo YSA 61st Ward",
                       source_url="a", bot="t", confidence=0.9),
              Evidence(key="unit:5", field="kind", value="ysa", source_url="a", bot="t",
                       confidence=0.9),
              Evidence(key="unit:5", field="sacrament_time", value="13:00",
                       source_url="a", bot="t", confidence=0.9),
              Evidence(key="unit:5", field="sacrament_time", value="09:00",
                       source_url="b", bot="t", confidence=0.7)]
        c = (await self._resolve(ev))[0]
        self.assertEqual(c.sacrament_time, "13:00")
        self.assertTrue(any(x["field"] == "sacrament_time" and x["value"] == "09:00"
                            for x in c.conflicts))


if __name__ == "__main__":
    unittest.main()
