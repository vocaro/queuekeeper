"""Placement's decisions (queuekeeper.placement), from supplied readings alone: no survey, SSH, slot or probe."""
import socket
import subprocess
import threading
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import farm, placement, remote
from test_support.environments import FREE, HERE, PEER, lane, reading

IDLE = {"slots": 3, "slotsMax": 6, "busy": [], "cpuBusy": 10.0, "busyLimit": 70.0, "takes": {}, "labels": []}
FULL = {**IDLE, "busy": [0, 1, 2], "sinceAdmission": 1, "settle": 30}
NO_GATES = {**IDLE, "takes": {"wholeHost": False, "foreground": False}}


class Decision(unittest.TestCase):
    def setUp(self):
        # A decision that reached for the Mac or the network would raise here.
        for target, name in ((subprocess, "Popen"), (socket, "socket"), (threading.Thread, "start")):
            self.enterContext(patch.object(target, name, side_effect=AssertionError(f"a decision used {name}")))

    def rank(self, macs, here=None, **needs):
        """The Ranking of macs, {name: reading} in farm order, and here's reading, for work with needs."""
        ranking = placement.Ranking()
        for order, (name, found) in enumerate(macs.items()):
            ranking.judge(placement.spare(found, name, **needs), found, order, name, name)
        if here is not None:
            ranking.here(placement.spare(here, "this Mac", **needs), here, len(macs), "this Mac")
        ranking.order()
        return ranking

    def chosen(self, ranking):
        return [name for _room, _order, _host, name in ranking.roomy]


class Ordinary(Decision):
    def test_the_most_headroom_leads_and_a_missing_cpu_reading_comes_last(self):
        found = self.rank({"unread": {**IDLE, "cpuBusy": None}, "loaded": {**IDLE, "cpuBusy": 60.0},
                           "quiet": IDLE, "over": {**IDLE, "cpuBusy": 90.0}})
        self.assertEqual(self.chosen(found), ["quiet", "loaded", "over", "unread"])
        self.assertIsNone(placement.headroom({**IDLE, "cpuBusy": None}))
        self.assertIsNone(placement.headroom({**IDLE, "cpuBusy": True}))
        # A Mac's own limit counts, so the same load is less room on one with a lower limit.
        self.assertEqual(self.chosen(self.rank({"low": {**IDLE, "busyLimit": 50.0}, "high": IDLE})), ["high", "low"])

    def test_equal_headroom_keeps_the_farm_order_with_this_mac_after_the_farm(self):
        self.assertEqual(self.chosen(self.rank({"second": IDLE, "first": IDLE}, here=IDLE)),
                         ["second", "first", "this Mac"])
        self.assertEqual(self.chosen(self.rank({"second": {**IDLE, "cpuBusy": None}}, here={**IDLE, "cpuBusy": None})),
                         ["second", "this Mac"])

    def test_a_busy_mac_is_kept_apart_from_one_that_declines_and_neither_ranks(self):
        found = self.rank({"busy": FULL, "declines": NO_GATES, "free": IDLE}, here=FULL, whole_host=True)
        self.assertEqual((self.chosen(found), found.full), (["free"], ["busy"]))
        self.assertEqual([type(reason) for reason in found.said], [str, placement.Unfit])
        self.assertIn("declines takes no whole-host gates", found.said[1])

    def test_whole_host_and_foreground_work_need_more_than_a_free_slot(self):
        one_busy = {**IDLE, "busy": [0]}
        self.assertIsNone(placement.spare(one_busy, "mac"))
        self.assertIn("needs every guaranteed slot", placement.spare(one_busy, "mac", whole_host=True))
        kept = {**IDLE, "kept": "gate", "keptAll": True}
        self.assertIn("every slot of mac is kept", placement.spare(kept, "mac"))
        self.assertIsInstance(placement.spare(NO_GATES, "mac", foreground=True), placement.Unfit)
        self.assertIsNone(placement.spare(NO_GATES, "mac"))
        self.assertTrue(placement.takes_foreground({"takes": {"foreground": True}}))
        for silent in ({}, {"takes": None}, {"takes": {}}, {"takes": {"foreground": False}}):
            self.assertFalse(placement.takes_foreground(silent))

    def test_a_retry_names_the_macs_it_could_use_and_why(self):
        macs, why = placement.retry_choice("lane", self.rank({"a": IDLE, "b": {**IDLE, "cpuBusy": 40.0}}), None)
        self.assertEqual(macs, ["a"])
        self.assertTrue(why.startswith("a, where lane would go: a has the most headroom"), why)
        here = placement.spare(FULL, "this Mac")
        macs, why = placement.retry_choice("lane", self.rank({"a": FULL}, here=FULL), here)
        self.assertEqual(macs, ["a", None])
        self.assertIn("since none has spare capacity", why)
        macs, _ = placement.retry_choice("lane", self.rank({"a": FULL}), placement.Unfit("this Mac takes none"))
        self.assertEqual(macs, ["a"])
        macs, why = placement.retry_choice("lane", self.rank({"a": IDLE}), "this Mac is busy")
        self.assertEqual((macs, why), (["a"], "a, the one with spare capacity for lane: this Mac is busy"))
        macs, why = placement.retry_choice("lane", self.rank({"a": FULL}, here=IDLE), None)
        self.assertEqual(macs, [None])
        self.assertTrue(why.startswith("this Mac, the one with spare capacity"), why)

    def test_work_waiting_on_one_mac_takes_the_first_with_room_and_surveys_no_further(self):
        def judged(*pairs):
            for pair in pairs:
                if pair is None: self.fail("surveyed past the Mac with room")
                yield pair
        no = placement.Unfit("declines")
        self.assertEqual(placement.waiting_choice(("a", "b", "c"), judged(("a", "busy"), ("b", None), None)), ("b", []))
        self.assertEqual(placement.waiting_choice(("a", "b", "c"), judged(("b", "busy"), ("c", "busy"))), ("b", []))
        self.assertEqual(placement.waiting_choice(("a", "b"), judged(("a", no), ("b", "busy"))), ("b", []))
        self.assertEqual(placement.waiting_choice(("a", "b"), judged(("b", no))), (None, [no]))
        # None could be reached: the first says why when the work is sent to it.
        self.assertEqual(placement.waiting_choice(("a", "b"), judged()), ("a", []))


class Isolated(Decision):
    MAC = dict(PEER, state=farm.ACTIVE)
    THIS = dict(HERE, ssh=None, state=farm.ACTIVE)

    def place(self, readings, parents=None, lanes=None, **options):
        lanes = lanes or lane()
        parents = [self.MAC, self.THIS] if parents is None else parents
        return placement.isolated(lanes["run"], placement.lane_needs(lanes, "run"), parents, readings, wanted="run",
                                  candidate=remote.environment_candidate, judge=remote.spare, **options)

    def names(self, found):
        return [mac["name"] for _room, _order, mac, _item in found.ready]

    def test_eligible_parents_rank_by_headroom_then_order_with_unread_cpu_last(self):
        worker, here = self.MAC["ssh"], None
        self.assertEqual(self.names(self.place({worker: reading(PEER), here: reading(HERE)})), ["worker", "here"])
        self.assertEqual(self.names(self.place({worker: reading(PEER, cpuBusy=30), here: reading(HERE)})),
                         ["here", "worker"])
        self.assertEqual(self.names(self.place({worker: reading(PEER, cpuBusy=None), here: reading(HERE, cpuBusy=60)})),
                         ["here", "worker"])

    def test_busy_and_unread_parents_are_waited_for_and_ineligible_ones_are_not(self):
        worker = self.MAC["ssh"]
        for found in ("it did not answer in 10s", {"error": "broken"}):
            placed = self.place({worker: found, None: reading(HERE, busy=[0, 1, 2])})
            self.assertEqual((placed.status, placed.waiting), (75, [worker, None]))
            self.assertIn("capacity cannot be read", placed.refusals[0])
        placed = self.place({worker: dict(FREE), None: dict(FREE)})
        self.assertEqual((placed.status, placed.waiting), (78, []))
        placed = self.place({}, parents=[dict(self.MAC, state=farm.PAUSED), dict(self.THIS, id=None)])
        self.assertEqual((placed.status, len(placed.refusals)), (78, 2))
        self.assertEqual(self.place({}, parents=[]).words(), "no configured physical Mac matches run")

    def test_whole_host_and_foreground_constraints(self):
        readings = {self.MAC["ssh"]: reading(PEER, busy=[5]), None: reading(HERE)}
        self.assertEqual(self.names(self.place(readings, lanes=lane(wholeHost=True))), ["here"])
        # A guest's foreground and screen are the guest's own: the physical Mac needs neither.
        readings = {None: reading(HERE, takes={"foreground": False})}
        self.assertEqual(self.names(self.place(readings, [self.THIS], lanes=lane(foreground=True), screen=True)),
                         ["here"])
        self.assertEqual(self.place(readings, [self.THIS], lanes=lane(labels=["license"])).status, 78)

    def test_registration_eligibility_and_conflicting_contracts(self):
        other = reading(PEER)
        item = other["environments"]["registrations"][0]
        item["contract"] = dict(item["contract"], version=2)
        found = self.place({self.MAC["ssh"]: other, None: reading(HERE)}, diagnostic=True)
        self.assertEqual((found.status, found.ready), (78, []))
        self.assertIn("conflicting verified environment contracts on worker, here", found.words())
        self.assertEqual({row["state"] for row in found.observations}, {"unavailable"})

    def test_explicit_targets_the_lane_and_the_vm_policy_narrow_the_parents(self):
        parents = [self.MAC, self.THIS]
        for target, expected in (("WORKER", ["worker"]), (self.MAC["ssh"], ["worker"]), ("here", ["here"]),
                                 ("nobody", []), (None, ["worker", "here"])):
            self.assertEqual([mac["name"] for mac in placement.isolated_targets(parents, target)], expected)
        needs = placement.lane_needs(lane(), "run")
        for policy, expected in (("either", (None, True)), ("local", ((), True)), ("remote", (None, False))):
            self.assertEqual(placement.isolated_scope({}, needs, None, True, policy), expected)
        self.assertEqual(placement.isolated_scope({"here": "owner"}, needs, None, True, "either"), ((), True))
        user = placement.lane_needs(lane("clean-user"), "run")
        self.assertEqual(placement.isolated_scope({}, user, None, True, "local"), (None, True))


if __name__ == "__main__":
    unittest.main()
