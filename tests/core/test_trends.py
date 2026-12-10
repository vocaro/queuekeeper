"""What the journal says over time, judged in the core so that every UI says the same (queuekeeper.trends). The
journal's own figures, totals, daily and landings, are tested through the dashboard's Trends tab in
tests/visibility/test_dashboard.py."""
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import trends


def day(landed=0, came_back=0, flaky=0, shares=(), seconds=None):
    return {"day": 0.0, "landed": landed, "cameBack": came_back, "flaky": flaky, "gateShares": list(shares),
            "medianGateSeconds": seconds}


class Judgments(unittest.TestCase):
    def test_a_run_ends_passed_unmeasured_or_failed_and_runs_until_it_has_a_status(self):
        self.assertEqual([trends.outcome(status) for status in (0, 3, 1, 70, None)],
                         ["passed", "unmeasured", "failed", "failed", "running"])

    def test_the_middle_is_a_value_that_happened_the_higher_of_two(self):
        self.assertEqual((trends.middle([5, 1, 3]), trends.middle([4, 1, 3, 2]), trends.middle([]), trends.middle([None, 2])),
                         (3, 3, None, 2))

    def test_a_change_is_good_or_bad_by_which_way_is_better(self):
        self.assertEqual(trends.change(5, 3, "more"), {"by": 2, "direction": "up", "tone": "good"})
        self.assertEqual(trends.change(5, 3, "less")["tone"], "bad")
        self.assertEqual(trends.change(1, 3, "less"), {"by": -2, "direction": "down", "tone": "good"})
        self.assertEqual(trends.change(5, 3)["tone"], "flat")
        self.assertEqual(trends.change(3, 3, "more"), {"by": 0, "direction": "same", "tone": "flat"})
        self.assertEqual(trends.change(100.4, 100, "more", close=0.5)["direction"], "same")
        self.assertIsNone(trends.change(None, 3))
        self.assertIsNone(trends.change(3, True))

    def test_a_period_sets_its_days_against_as_many_before(self):
        before = [day(landed=2, came_back=1, flaky=1, shares=[1.0])] * 7
        now = [day(landed=4, came_back=0, flaky=0, shares=[0.8, 0.9])] * 6 + [day(landed=4, shares=[0.9], seconds=270)]
        found = trends.period(before + now, 7)
        self.assertEqual((found["span"], found["days"], found["last"]["medianGateSeconds"]), (7, 7, 270))
        self.assertEqual((found["landed"]["value"], found["landed"]["before"], found["landed"]["total"]), (4, 2, 28))
        self.assertEqual(found["landed"]["change"]["tone"], "good")
        # Came back is a share of what settled, and less is better.
        self.assertEqual((found["cameBack"]["value"], round(found["cameBack"]["before"], 1)), (0, 33.3))
        self.assertEqual(found["cameBack"]["change"]["tone"], "good")
        self.assertEqual(found["cameBack"]["daily"], [0] * 7)
        # Gate time is the middle run's share of its usual: 0.9 of thirteen runs now, against 1.0 before.
        self.assertEqual((round(found["gateTime"]["value"]), found["gateTime"]["before"]), (90, 100))
        self.assertEqual((found["flaky"]["value"], found["flaky"]["before"], found["flaky"]["change"]["direction"]), (0, 7, "down"))

    def test_a_period_with_nothing_before_it_has_no_change_and_one_not_offered_is_a_week(self):
        found = trends.period([day(landed=3)], 12)
        self.assertEqual(found["span"], 7)
        self.assertEqual((found["landed"]["value"], found["landed"]["change"], found["flaky"]["change"]), (3, None, None))
        self.assertIsNone(found["gateTime"]["value"])
        self.assertEqual(trends.period([], 30)["last"], None)

    def test_durations_are_whole_minute_bins_with_the_middle_run(self):
        self.assertIsNone(trends.durations([60, 120]))
        found = trends.durations([61, 130, 190, 200])
        self.assertEqual((found["middle"], found["width"], found["low"], found["count"]), (190, 1, 1, 4))
        self.assertEqual(found["bins"], [{"from": 1, "count": 1}, {"from": 2, "count": 1}, {"from": 3, "count": 2}, {"from": 4, "count": 0}])
        wide = trends.durations([60, 60 * 30, 60 * 60])
        self.assertEqual((wide["width"], len(wide["bins"])), (5, 12))

    def test_this_mac_comes_first_then_the_others_by_name(self):
        self.assertEqual(trends.macs([{"mac": "studio"}, {"mac": None}, {"mac": "attic"}, {"mac": "studio"}]),
                         ["this Mac", "attic", "studio"])

    def test_a_baseline_counts_no_run_before_its_stale_mark_nor_older_than_its_newest(self):
        self.assertEqual([trends.counted([at, 60], stale_since=20, counted_from=30) for at in (10, 20, 25, 30, 40)],
                         [False, False, False, True, True])
        self.assertTrue(trends.counted([5, 60]))
        self.assertEqual(trends.since_stale([[10, 1], [25, 1], [30, 1]], 20), 2)
        self.assertEqual(trends.since_stale([[10, 1]]), 1)

    def test_the_busiest_repository_did_the_most_today(self):
        self.assertEqual(trends.busyness({"landed": 2, "cameBack": 1, "rounds": 3}), 6)
        self.assertEqual(trends.summed([{"landed": 2, "rounds": 1}, {"landed": 1}])["landed"], 3)


if __name__ == "__main__":
    unittest.main()
