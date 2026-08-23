"""One full run of the swarm against the bundled fixtures.

This is the regression test that matters: it exercises the master, all twelve
side bots, the store, the resolver and every exporter, and asserts the exact
index the fixture data should produce -- including the two family wards that
must be filtered out and the duplicate record that must merge.
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from wardswarm.cli import build_context, load_seeds
from wardswarm.config import load_config
from wardswarm.master import Master

ROOT = Path(__file__).resolve().parent.parent

#: Ground truth, read straight off the fixture pages by a human.
EXPECTED = {
    "Provo YSA 12th Ward": "09:00",           # its own page, and its stake's page
    "Provo YSA 45th Ward": "13:00",           # "We meet at 1:00 p.m."
    "Provo YSA 61st Ward": "13:00",           # directory field, no page
    "Provo YSA 88th Ward": "11:00",           # stake page listing only
    "Provo Spanish YSA Branch": "12:30",      # stake page listing only
    "Orem Mid-Singles Ward": "11:30",         # "begins at 11:30 am"
    "Orem YSA 3rd Ward": "10:00",             # "church starts at 10:00 AM"
    "Springville Single Adult Ward": "14:00",
}
EXCLUDED = {"Riverside 8th Ward", "Sharon Park 2nd Ward"}    # family wards


class Args:
    region_file = str(ROOT / "regions" / "demo.json")
    bbox = name = None
    query = None
    resume = False


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        tmp = Path(cls.dir.name)
        cfg = load_config(ROOT / "config.demo.json")
        cfg["output"]["dir"] = str(tmp / "out")
        ctx = build_context(cfg, str(tmp / "t.db"), offline=True, verbose=False, root=ROOT)
        master = Master(ctx, workers=8, max_tasks=5000, max_fetches=500,
                        deadline_s=120, verbose=False)
        cls.stats = asyncio.run(master.run(load_seeds(Args())))
        cls.congs = {c.name: c for c in ctx.store.congregations()}
        cls.out = Path(cfg["output"]["dir"])
        ctx.store.close()

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_every_expected_ward_is_found(self):
        self.assertEqual(set(self.congs), set(EXPECTED))

    def test_every_meeting_time_is_correct(self):
        got = {name: c.sacrament_time for name, c in self.congs.items()}
        self.assertEqual(got, EXPECTED)

    def test_family_wards_are_excluded(self):
        self.assertEqual(EXCLUDED & set(self.congs), set())

    def test_the_duplicate_record_merged_into_the_unit_numbered_one(self):
        c = self.congs["Provo YSA 12th Ward"]
        self.assertEqual(c.unit_number, "1000012")
        self.assertIn("merged", c.flags)
        self.assertNotIn("12th YSA Ward (Provo)", self.congs)

    def test_kinds_are_classified(self):
        self.assertEqual(self.congs["Orem Mid-Singles Ward"].kind, "mid_singles")
        self.assertEqual(self.congs["Springville Single Adult Ward"].kind, "single_adult")
        self.assertEqual(self.congs["Provo YSA 12th Ward"].kind, "ysa")

    def test_language_and_age_survive_to_the_index(self):
        self.assertEqual(self.congs["Provo Spanish YSA Branch"].language, "Spanish")
        self.assertEqual(self.congs["Orem Mid-Singles Ward"].age_range, "31-45")

    def test_a_ward_seen_by_only_one_source_is_flagged(self):
        self.assertIn("single_source", self.congs["Provo YSA 61st Ward"].flags)

    def test_confidence_never_claims_certainty(self):
        self.assertTrue(all(0.0 < c.confidence <= 0.95 for c in self.congs.values()))

    def test_the_grid_subdivided_saturated_tiles(self):
        # page_limit is 4 in the demo config, so the dense Provo tile has to
        # come back saturated and be re-queried as four smaller tiles. More
        # locator runs than there are base tiles is the proof.
        from wardswarm.bots.grid import tile_region
        region = json.loads((ROOT / "regions" / "demo.json").read_text())
        base = len(tile_region(region["bbox"], region["tile_deg"]))
        self.assertGreater(self.stats["bots"]["locator"]["runs"], base)

    def test_no_bot_failed(self):
        failures = {n: s["failed"] for n, s in self.stats["bots"].items() if s["failed"]}
        self.assertEqual(failures, {})

    def test_the_run_finished_on_its_own(self):
        self.assertEqual(self.stats["stop_reason"], "frontier drained")

    def test_offline_run_made_no_network_requests(self):
        self.assertEqual(self.stats["fetches"], 0)
        self.assertEqual(self.stats["hosts"], {})

    def test_all_four_exports_are_written(self):
        for name in ("wards.json", "wards.csv", "wards.ics", "summary.md"):
            self.assertTrue((self.out / name).exists(), name)

    def test_json_export_matches_the_store(self):
        rows = json.loads((self.out / "wards.json").read_text())
        self.assertEqual({r["name"] for r in rows}, set(EXPECTED))

    def test_ics_has_one_weekly_event_per_ward(self):
        ics = (self.out / "wards.ics").read_text()
        self.assertEqual(ics.count("BEGIN:VEVENT"), len(EXPECTED))
        self.assertEqual(ics.count("RRULE:FREQ=WEEKLY"), len(EXPECTED))
        self.assertIn("Provo YSA 12th Ward", ics)

    def test_csv_has_a_header_and_a_row_per_ward(self):
        lines = (self.out / "wards.csv").read_text().strip().splitlines()
        self.assertEqual(len(lines), len(EXPECTED) + 1)
        self.assertTrue(lines[0].startswith("key,name,unit_number"))


if __name__ == "__main__":
    unittest.main()
