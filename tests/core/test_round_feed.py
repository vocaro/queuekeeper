"""What a queue did, round by round, judged in the core so that every UI says the same (queuekeeper.round_feed). The
feed from a journal is tested through the dashboard's Activity tab in tests/visibility/test_dashboard.py."""
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import round_feed


class Rounds(unittest.TestCase):
    def test_a_round_came_back_when_an_entry_failed_or_conflicted_and_landed_when_one_landed(self):
        round_ = lambda *states: {"entries": [{"state": state} for state in states]}
        self.assertEqual([(round_feed.came_back(one), round_feed.landed(one)) for one in
                          (round_("landed", "back"), round_("conflict"), round_("testing"), round_("removed", "landed"), {})],
                         [(True, True), (True, False), (False, False), (False, True), (False, False)])

    def test_a_notice_keeps_what_its_event_said_and_a_hold_is_a_warning(self):
        journal = [{"kind": "round.began", "time": 1.0, "round": "r1", "entries": []},
                   {"kind": "queue.held", "time": 2.0, "why": "for a session"}, {"kind": "queue.closed", "time": 3.0, "by": "owner"}]
        found = round_feed.feed(journal, 10.0)
        self.assertEqual([(one["kind"], one.get("notice"), one.get("level")) for one in found],
                         [("notice", "queue.closed", "plain"), ("notice", "queue.held", "warning"), ("round", None, None)])
        self.assertEqual((found[0]["by"], found[1]["why"]), ("owner", "for a session"))


if __name__ == "__main__":
    unittest.main()
