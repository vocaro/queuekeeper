"""A whole run's executed-test count held against the lane's last passing whole run on main (count_history)."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, count_history, merge_queue, remote

HERE = "this Mac"


def git(directory, *arguments):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                           *arguments], check=True, capture_output=True, text=True).stdout.strip()


class CountHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.store = Path(temp.name) / "store"
        git(Path(temp.name), "init", "-q", "-b", "main", str(self.root))

    def commit(self, message="state"):
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def keep(self, commit, executed, mac="mac-a", lane="gate", status=0, outcome="passed", ran_on=HERE, skipped=0,
             **keys):
        """A run kept by commit as remote.keep_here keeps one; executed None records no count, as before counts were."""
        inner = {"mac": mac, "outcome": outcome, "project": {"revision": commit}}
        if executed is not None: inner["tests"] = {"executed": executed, "skipped": skipped}
        kept = {"ranOn": ran_on, "mac": mac, "commit": commit, "head": commit, "lane": lane, "arguments": [],
                "result": {"exitStatus": status, "outcome": outcome, "stopped": False, "receipt": inner}, **keys}
        (self.store / commit).mkdir(parents=True, exist_ok=True)
        (self.store / commit / f"{lane}.json").write_text(json.dumps(kept))

    def run_at(self, commit, executed, mac="mac-a", skipped=0):
        receipt = {"mac": mac, "project": {"revision": commit}}
        if executed is not None: receipt["tests"] = {"executed": executed, "skipped": skipped}
        said = []
        return count_history.dropped(self.root, self.store, "gate", receipt, HERE, say=said.append), said

    def test_isolated_counts_follow_the_stable_parent_and_profile_generation(self):
        first = self.commit()
        self.keep(first, 100, skipped=10)
        path = self.store / first / 'gate.json'
        record = json.loads(path.read_text())
        environment = {'parentId': 'physical-a', 'provider': 'tart', 'profile': 'cli-v1', 'profileRevision': 1,
                       'attempt': 'old', 'state': 'released', 'cleanup': 'confirmed', 'outcome': 'passed',
                       'requested': 'clean-vm:cli-v1', 'actual': 'clean-vm:cli-v1'}
        record['result']['receipt']['isolation'] = environment
        path.write_text(json.dumps(record))
        head = self.commit()
        receipt = {'mac': 'renamed', 'project': {'revision': head}, 'tests': {'executed': 95, 'skipped': 15},
                   'isolation': {**environment, 'attempt': 'new'}}
        self.assertIn('5 fewer than the 100', count_history.dropped(self.root, self.store, 'gate', receipt, HERE))
        receipt['isolation']['parentId'] = 'physical-b'
        self.assertIsNone(count_history.dropped(self.root, self.store, 'gate', receipt, HERE))
        receipt['tests']['executed'] = 94
        self.assertIn('1 fewer than the 95', count_history.dropped(self.root, self.store, 'gate', receipt, HERE))
        del receipt['isolation']
        self.assertIsNone(count_history.dropped(self.root, self.store, 'gate', receipt, HERE))

    def test_separate_environments_keep_their_own_counts_at_the_same_commit(self):
        first = self.commit()
        self.keep(first, 120)
        path = self.store / first / 'gate.json'
        kept = json.loads(path.read_text())
        for parent, executed in [('physical-a', 100), ('physical-b', 80)]:
            environment = {'parentId': parent, 'provider': 'tart', 'profile': 'cli-v1', 'profileRevision': 1,
                           'state': 'released', 'cleanup': 'confirmed', 'outcome': 'passed',
                           'requested': 'clean-vm:cli-v1', 'actual': 'clean-vm:cli-v1'}
            kept['result']['receipt']['isolation'] = environment
            kept['result']['receipt']['tests'] = {'executed': executed, 'skipped': 0}
            remote.keep(self.store / first, 'gate', kept)
        head = self.commit()
        receipt = {'mac': 'mac-a', 'project': {'revision': head}, 'tests': {'executed': 99, 'skipped': 0},
                   'isolation': {**environment, 'parentId': 'physical-a'}}
        self.assertIn('1 fewer than the 100', count_history.dropped(self.root, self.store, 'gate', receipt, HERE))
        self.assertIn('20 fewer than the 120', self.run_at(head, 100)[0])

    def test_a_run_that_executed_fewer_than_its_last_pass_on_main_fails_naming_that_run(self):
        first = self.commit()
        self.keep(first, 120)
        head = self.commit()
        why, _ = self.run_at(head, 100)
        self.assertIn(f"gate executed 100 tests, 20 fewer than the 120 its last passing whole run on mac-a executed at "
                      f"{first[:12]} ({self.store / first / 'gate.json'})", why)
        self.assertIn(f"add the trailer `Tests-Removed: gate` to a commit after {first[:12]}", why)
        # Additions and an equal count need nothing.
        self.assertEqual(self.run_at(head, 120), (None, []))
        self.assertEqual(self.run_at(head, 500), (None, []))

    def parted(self, devices, skipped=0):
        """A receipt's `tests` for devices that count apart: {device: executed}."""
        return {"executed": sum(devices.values()), "skipped": skipped * len(devices),
                "parts": {device: {"executed": ran, "skipped": skipped} for device, ran in devices.items()}}

    def keep_parted(self, commit, devices, mac="mac-a", skipped=0, group=None):
        self.keep(commit, 1, mac=mac, lane=group or "gate")
        path = self.store / commit / f"{group or 'gate'}.json"
        kept = json.loads(path.read_text())
        tests = self.parted(devices, skipped)
        if group is None: kept["result"]["receipt"]["tests"] = tests
        else:
            del kept["result"]["receipt"]["tests"]
            kept["result"]["receipt"]["lanes"] = {"gate": {
                "status": 0, "outcome": "passed", "executedTests": tests["executed"], "skippedTests": tests["skipped"],
                "testsByPart": tests["parts"]}}
        path.write_text(json.dumps(kept))

    def run_parted(self, commit, devices, mac="mac-a", skipped=0, tests=None, group=None):
        receipt = {"mac": mac, "project": {"revision": commit}, "tests": tests or self.parted(devices, skipped)}
        said = []
        return count_history.dropped(self.root, self.store, "gate", receipt, HERE, say=said.append, group=group), said

    def test_a_test_lost_on_one_device_is_not_hidden_by_one_gained_on_another(self):
        """vocaro/queuekeeper#663: devices with selections of their own share a lane's total."""
        first = self.commit()
        self.keep_parted(first, {"phone": 100, "pad": 40})
        head = self.commit()
        self.assertEqual(self.run_parted(head, {"phone": 100, "pad": 40}), (None, []))
        self.assertEqual(self.run_parted(head, {"phone": 101, "pad": 40}), (None, []))
        # The totals are equal, and then higher, and each device's loss is found all the same.
        for devices, what in (({"phone": 99, "pad": 41}, "gate on phone executed 99 tests, 1 fewer than the 100"),
                              ({"phone": 150, "pad": 38}, "gate on pad executed 38 tests, 2 fewer than the 40"),
                              ({"phone": 140}, "gate on pad executed 0 tests, 40 fewer than the 40")):
            with self.subTest(devices):
                why, _ = self.run_parted(head, devices)
                self.assertIn(what, why)
                self.assertIn("add the trailer `Tests-Removed: gate`", why)
                self.assertEqual(merge_queue.short_counts(f"queuekeeper: {why}"), [why])
        # A lower total is told once, of the lane.
        self.assertIn("gate executed 139 tests, 1 fewer than the 140", self.run_parted(head, {"phone": 99, "pad": 40})[0])
        # A new device beside them is no loss.
        self.assertIsNone(self.run_parted(head, {"phone": 100, "pad": 40, "mini": 3})[0])

    def test_every_device_that_lost_tests_is_named(self):
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40, "mini": 10})
        why, _ = self.run_parted(self.commit(), {"phone": 99, "pad": 39, "mini": 20})
        self.assertIn("gate on phone executed 99", why)
        self.assertIn("gate on pad executed 39", why)
        self.assertNotIn("on mini", why)

    def test_a_trailer_acknowledges_a_loss_on_one_device(self):
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40})
        head = self.commit("Drop a phone test\n\nTests-Removed: gate")
        why, said = self.run_parted(head, {"phone": 99, "pad": 41})
        self.assertIsNone(why)
        self.assertIn("gate on phone executed 99 tests", said[0])

    def test_a_mac_with_no_pass_of_its_own_is_held_to_each_devices_selection_on_another(self):
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40}, mac="mac-b", skipped=2)
        head = self.commit()
        # Each device selected 102 and 42 there: a skip here in place of a run there is no loss.
        self.assertIsNone(self.run_parted(head, {"phone": 99, "pad": 39}, skipped=3)[0])
        self.assertIn("gate on pad executed 38 tests, 1 fewer than the 39",
                      self.run_parted(head, {"phone": 100, "pad": 38}, skipped=3)[0])

    def test_a_later_pass_on_another_mac_explains_a_loss_on_the_device_it_shows_and_no_other(self):
        # mac-b's pass below mac-a's shows that both Macs select the same tests.
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40}, mac="mac-b")
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40})
        self.keep_parted(self.commit("Move a test"), {"phone": 98, "pad": 42}, mac="mac-b")
        head = git(self.root, "rev-parse", "HEAD")
        git(self.root, "update-ref", "refs/remotes/origin/main", head)
        why, said = self.run_parted(head, {"phone": 98, "pad": 42})
        self.assertIsNone(why)
        self.assertIn("gate on phone executed 98 tests", said[0])
        self.assertIn("gate on phone executed 97 tests, 3 fewer than the 100",
                      self.run_parted(head, {"phone": 97, "pad": 43})[0])

    def test_a_run_that_counts_no_parts_or_follows_one_that_did_not_is_held_to_the_total(self):
        self.keep(self.commit(), 140)
        head = self.commit()
        self.assertIsNone(self.run_parted(head, {"phone": 99, "pad": 41})[0])
        self.assertIn("gate executed 139 tests, 1 fewer than the 140", self.run_parted(head, {"phone": 99, "pad": 40})[0])
        self.keep_parted(head, {"phone": 100, "pad": 40})
        after = self.commit()
        self.assertIsNone(self.run_at(after, 140)[0])
        self.assertIsNotNone(self.run_at(after, 139)[0])
        # A part with no whole pair of counts is no evidence of one.
        self.assertEqual(count_history.part_tests({"parts": {"a": {"executed": 3}, "b": 4, "c": {"executed": 1, "skipped": 0}}}),
                         {"c": {"executed": 1, "skipped": 0}})
        self.assertEqual([count_history.part_tests(found) for found in (None, {}, {"parts": 3})], [{}, {}, {}])

    def test_a_groups_member_is_held_device_by_device_too(self):
        self.keep_parted(self.commit(), {"phone": 100, "pad": 40}, group="all")
        head = self.commit()
        self.assertIsNone(self.run_parted(head, {"phone": 100, "pad": 40}, group="all")[0])
        self.assertIn("gate on phone executed 99 tests", self.run_parted(head, {"phone": 99, "pad": 41}, group="all")[0])
        member = {"status": 0, "outcome": "passed", "executedTests": 140, "skippedTests": 0,
                  "testsByPart": self.parted({"phone": 99, "pad": 41})["parts"]}
        inner = {"mac": "mac-a", "lanes": {"gate": member}}
        config = {"lanes": {"all": {"parallel": ["gate"]}, "gate": {}}}
        self.assertEqual(remote.group_held_to_history(self.root, config, self.store, "all", inner, head), ["gate"])
        self.assertIn("gate on phone executed 99 tests", inner["error"])

    def test_a_log_that_reports_no_count_after_one_that_did_executed_none(self):
        first = self.commit()
        self.keep(first, 3)
        why, _ = self.run_at(self.commit(), None)
        self.assertIn("gate executed 0 tests, 3 fewer than the 3", why)

    def test_only_a_pass_of_the_whole_lane_on_the_same_mac_with_a_count_is_a_baseline(self):
        oldest = self.commit()
        self.keep(oldest, 50)
        cases = [{"executed": 90, "mac": "mac-b"},  # another Mac's tests may skip apart
                 {"executed": 90, "status": 2, "outcome": "failed"},
                 {"executed": 90, "outcome": "failed"},  # a zero exit judged short here
                 {"executed": 90, "arguments": ["-k", "x"]},
                 {"executed": 90, "snapshot": True},
                 {"executed": None}]  # kept before counts were recorded
        for keys in cases:
            with self.subTest(keys):
                commit = self.commit()
                self.keep(commit, **keys)
        # Every newer run is passed over for the oldest, whose 50 this run reaches.
        self.assertEqual(self.run_at(self.commit(), 50), (None, []))
        self.assertIsNotNone(self.run_at("HEAD", 49)[0])
        # Another Mac's pass, kept by its dispatch, is judged by its exit status, and so by the Mac it ran on.
        commit = self.commit()
        self.keep(commit, 70, mac="mac-a", ran_on="fake", outcome=None)
        self.assertIn(f"the 70 its last passing whole run on mac-a executed at {commit[:12]}",
                      self.run_at(self.commit(), 60)[0])
        # A Mac with no pass of its own is held to the newest on any Mac (vocaro/queuekeeper#300).
        self.assertIn(f"the 70 its last passing whole run on main on any Mac selected, less the 0 this run skipped: "
                      f"mac-c has no passing whole run on main with a count, so it is held to mac-a's at {commit[:12]}",
                      self.run_at("HEAD", 1, mac="mac-c")[0])

    def test_a_mac_with_no_pass_of_its_own_is_held_to_the_tests_another_macs_pass_selected(self):
        """On 2026-11-19 a bisect's half that deleted 15 tests passed on the workstation, which had no count of its
        own, while worker's last pass on main had executed 3200 and skipped 1 (vocaro/queuekeeper#300)."""
        base = self.commit()
        self.keep(base, 3200, mac="worker", skipped=1)
        head = self.commit()
        why, _ = self.run_at(head, 3186, mac="workstation")
        self.assertIn(f"gate executed 3186 tests, 15 fewer than the 3201 its last passing whole run on main on any Mac "
                      f"selected, less the 0 this run skipped: workstation has no passing whole run on main with a "
                      f"count, so it is held to worker's at {base[:12]}, which executed 3200 and skipped 1 "
                      f"({self.store / base / 'gate.json'})", why)
        self.assertIn(f"add the trailer `Tests-Removed: gate` to a commit after {base[:12]}", why)
        # The merge queue reads the fall as a gate that ran too few (Worker.weigh_passed).
        from queuekeeper import merge_queue
        self.assertEqual(merge_queue.short_counts(f"queuekeeper: {why}"), [why])
        # The negative control: a test that skips on worker and runs here, or skips here and runs there, is no fall.
        self.assertEqual(self.run_at(head, 3201, mac="workstation"), (None, []))
        self.assertEqual(self.run_at(head, 3199, mac="workstation", skipped=2), (None, []))
        self.assertIsNotNone(self.run_at(head, 3198, mac="workstation", skipped=2)[0])
        # A trailer after the other Mac's pass lets the count fall there too.
        trailer = self.commit("Remove the hardware tests\n\nTests-Removed: gate")
        why, said = self.run_at(trailer, 3186, mac="workstation")
        self.assertIsNone(why)
        self.assertIn("held to worker's", said[0])
        self.assertIn("which a commit since says with Tests-Removed: gate", said[0])
        self.assertEqual(merge_queue.short_counts(f"queuekeeper: {said[0]}"), [])  # vocaro/queuekeeper#727

    def test_a_macs_own_pass_is_its_baseline_however_old_or_short_beside_another_macs(self):
        own = self.commit()
        self.keep(own, 100, mac="mac-a", skipped=5)
        newer = self.commit()
        # A newer pass on a Mac whose tests skip apart, by more than this Mac's would allow.
        self.keep(newer, 150, mac="mac-b", skipped=0)
        why, _ = self.run_at(self.commit(), 100, mac="mac-a", skipped=5)
        self.assertIsNone(why)
        why, _ = self.run_at("HEAD", 99, mac="mac-a", skipped=5)
        self.assertIn(f"1 fewer than the 100 its last passing whole run on mac-a executed at {own[:12]}", why)
        self.assertNotIn("any Mac", why)
        # A Mac with none of its own is held to the newest pass on any Mac, passing over one that kept no skipped count.
        self.assertIn("than the 150 its last passing whole run on main on any Mac selected",
                      self.run_at("HEAD", 1, mac="mac-c")[0])
        self.keep(newer, 150, mac="mac-b", skipped=None)
        self.assertIn(f"than the 105 its last passing whole run on main on any Mac selected, less the 0 this run "
                      f"skipped: mac-c has no passing whole run on main with a count, so it is held to mac-a's at "
                      f"{own[:12]}", self.run_at("HEAD", 1, mac="mac-c")[0])

    def test_a_branch_not_yet_on_main_sets_no_baseline(self):
        landed = self.commit()
        self.keep(landed, 10)
        git(self.root, "checkout", "-q", "-b", "topic")
        unlanded = self.commit()
        # A pass on the branch that fell, kept as a pass, must not lower what the next run is held to.
        self.keep(unlanded, 4)
        self.assertIn(f"than the 10 its last passing whole run on mac-a executed at {landed[:12]}",
                      self.run_at(self.commit(), 4)[0])
        # Once origin's main holds the branch, its runs are main's.
        git(self.root, "update-ref", "refs/remotes/origin/main", unlanded)
        self.assertEqual(self.run_at("HEAD", 4), (None, []))

    def test_a_trailer_after_the_baseline_lets_the_count_fall(self):
        first = self.commit()
        self.keep(first, 30)
        for message, lane, falls in [("Remove the old parser's tests\n\nTests-Removed: unit, gate", "gate", True),
                                     ("Remove tests\n\nTests-Removed: *", "gate", True),
                                     ("Remove tests\n\nTests-Removed: unit", "gate", False),
                                     ("Mention Tests-Removed: gate in prose", "gate", False)]:
            with self.subTest(message):
                git(self.root, "reset", "-q", "--hard", first)
                head = self.commit(message)
                why, said = self.run_at(head, 25)
                self.assertEqual(why is None, falls, why)
                if falls: self.assertIn("which a commit since says with Tests-Removed: gate", said[0])
        # A trailer before the baseline's run says nothing of a fall since it.
        git(self.root, "reset", "-q", "--hard", first)
        acknowledged = self.commit("Remove tests\n\nTests-Removed: gate")
        self.keep(acknowledged, 25)
        self.assertIsNotNone(self.run_at(self.commit(), 20)[0])

    def test_one_trailer_settles_a_count_that_every_kept_pass_has_too_high(self):
        # A skip whose reason spans lines counted as executed in every pass until it was read (vocaro/queuekeeper#674):
        # retiring the newest leaves the one below it, which is as wrong, and one trailer covers them all.
        first, second = self.commit(), self.commit()
        for commit in (first, second): self.keep(commit, 30, skipped=1)
        git(self.root, "update-ref", "refs/remotes/origin/main", second)
        self.assertIn("1 fewer than the 30", self.run_at(self.commit(), 29, skipped=2)[0])
        path, record = count_history.retirement_plan(self.root, self.store, "gate", second, "mac-a", HERE, "Reviewed")
        self.assertEqual((record["following"]["revision"], record["following"]["executed"]), (first, 30))
        count_history.record_retirement(path, record)
        self.assertIn("1 fewer than the 30", self.run_at(self.commit(), 29, skipped=2)[0])
        settled = self.commit("Count the skips\n\nTests-Removed: gate")
        self.assertIsNone(self.run_at(settled, 29, skipped=2)[0])
        # Once landed, that pass is the baseline, so a test lost after it is caught.
        self.keep(settled, 29, skipped=2)
        git(self.root, "update-ref", "refs/remotes/origin/main", settled)
        self.assertIn("1 fewer than the 29", self.run_at(self.commit(), 28, skipped=2)[0])

    def test_a_skip_no_longer_counted_as_executed_is_excused_by_another_macs_later_pass(self):
        # The tests selected, executed plus skipped, stay the same, so such a pass explains the fall and no larger one.
        first, second, third = self.commit(), self.commit(), self.commit()
        self.keep(first, 30, mac="mac-b", skipped=1)
        self.keep(second, 30, skipped=1)
        self.keep(third, 30, mac="mac-b", skipped=1)
        head = self.commit()
        why, said = self.run_at(head, 29, skipped=2)
        self.assertIsNone(why)
        self.assertIn("which main's own count explains", said[0])
        self.assertEqual(merge_queue.short_counts(f"queuekeeper: {said[0]}"), [])  # vocaro/queuekeeper#727
        self.assertIn("2 fewer than the 30", self.run_at(head, 28, skipped=2)[0])
        # The Mac with the newest pass has no later one to explain it.
        self.assertIn("1 fewer than the 30", self.run_at(head, 29, mac="mac-b", skipped=2)[0])

    def test_a_tests_removed_line_outside_the_trailer_block_is_named_and_still_counts_for_nothing(self):
        """vocaro/queuekeeper#389: a blank line before Co-Authored-By left the line out of Git's trailers."""
        first = self.commit()
        self.keep(first, 30)
        head = self.commit("Remove tests\n\nTests-Removed: gate\n\nCo-Authored-By: Someone <a@example.com>")
        why, said = self.run_at(head, 25)
        self.assertIsNotNone(why)
        self.assertEqual(said, [])
        self.assertIn(f"{head[:7]} has a Tests-Removed line that is not in the final paragraph of its message", why)
        self.assertIn("move it beside the other trailers", why)
        # A line naming only another lane, a line in prose and a true trailer draw no such advice.
        for message in ("Remove tests\n\nTests-Removed: unit\n\nCo-Authored-By: Someone <a@example.com>",
                        "Mention Tests-Removed: gate in prose", "Remove tests"):
            with self.subTest(message):
                git(self.root, "reset", "-q", "--hard", first)
                why, _ = self.run_at(self.commit(message), 25)
                self.assertIsNotNone(why)
                self.assertNotIn("final paragraph", why)
        git(self.root, "reset", "-q", "--hard", first)
        self.assertEqual(self.run_at(self.commit("Remove tests\n\nTests-Removed: gate"), 25)[0], None)

    def moved_history(self, paired=5314, paired_skipped=0, skipped=0):
        """mac-b's pass, then mac-a's last pass, then a commit that removed 18 tests with no trailer, which mac-b passed with 5296, then
        an unrelated commit that is main's base. Returns (mac-a's baseline, the removing commit, the base)."""
        before = self.commit("Add more tests")
        self.keep(before, paired, mac="mac-b", skipped=paired_skipped)
        old = self.commit("Add tests")
        self.keep(old, 5314 - (skipped or 0), mac="mac-a", skipped=skipped)
        removing = self.commit("Remove nine test functions")
        self.keep(removing, 5296, mac="mac-b")
        return old, removing, self.commit("An unrelated change")

    def test_a_fall_that_a_later_pass_on_main_on_another_mac_shows_is_not_held_against_a_run(self):
        """vocaro/queuekeeper#446: 18 tests removed on main with no trailer, and the next unrelated entry on a Mac whose
        last pass preceded them ran 18 fewer."""
        old, removing, base = self.moved_history()
        why, said = self.run_at(base, 5296, mac="mac-a")
        self.assertIsNone(why)
        self.assertIn(f"which main's own count explains: mac-b's whole run passed at {removing[:12]}", said[0])
        self.assertIn(f"after {base[:12]} An unrelated change, {removing[:12]} Remove nine test functions", said[0])
        self.assertIn("18 fewer than the 5314", said[0])
        # The tests that run selected, less those this run skipped, are the count: skips differ between Macs.
        self.assertIsNone(self.run_at(base, 5290, mac="mac-a", skipped=6)[0])
        self.assertIsNotNone(self.run_at(base, 5289, mac="mac-a", skipped=6)[0])

    def test_a_run_below_the_later_pass_still_fails_and_names_the_commits_main_took(self):
        """The negative controls: an entry that removes more, or a run that skips some, is not excused, and without a
        later pass no count can tell the entry's removal from main's."""
        old, removing, base = self.moved_history()
        why, said = self.run_at(base, 5295, mac="mac-a")
        self.assertEqual(said, [])
        self.assertIn(f"gate executed 5295 tests, 19 fewer than the 5314 its last passing whole run on mac-a executed "
                      f"at {old[:12]}", why)
        self.assertIn(f"Since that run main took 2 commits ({base[:12]} An unrelated change, "
                      f"{removing[:12]} Remove nine test functions), none of which says Tests-Removed: gate", why)
        self.assertIn(f"add the trailer `Tests-Removed: gate` to a commit after {old[:12]}", why)
        self.assertTrue(merge_queue.COUNT_SHORT_MAIN_MOVED.search(why))
        # A run that skips more than its tests selected falls short of main's selection.
        self.assertIsNotNone(self.run_at(base, 5290, mac="mac-a", skipped=5)[0])
        # Without a passing run after the baseline the fall stands, with the commits named, and no entry is blamed.
        self.keep(removing, 5296, mac="mac-b", outcome="failed", status=2)
        why, _ = self.run_at(base, 5296, mac="mac-a")
        self.assertIn("18 fewer than the 5314", why)
        self.assertTrue(merge_queue.COUNT_SHORT_MAIN_MOVED.search(why))

    def test_a_mac_that_selects_fewer_or_unpaired_excuses_nothing(self):
        """A Mac with one simulator, or no bundle, passes with fewer tests: only a Mac whose own pass at or below the
        baseline selected exactly what the baseline selected can show what main removed since."""
        for label, arguments, skipped in (("a smaller selection", {"paired": 5000}, 0),
                                          ("a larger selection", {"paired": 5400}, 0),
                                          ("no skipped count of its own", {"paired_skipped": None}, 0),
                                          ("no skipped count in the baseline", {"skipped": None}, None)):
            with self.subTest(label):
                old, removing, base = self.moved_history(**arguments)
                self.assertIsNotNone(self.run_at(base, 5296, mac="mac-a")[0], label)
        # The same selection, split differently between executed and skipped, pairs.
        old, removing, base = self.moved_history(paired=5300, paired_skipped=14)
        self.assertIsNone(self.run_at(base, 5296, mac="mac-a")[0])
        # The newest eligible later pass is used: a smaller-selecting Mac's run after it excuses nothing, and a third
        # Mac that pairs excuses what it shows.
        newest = self.commit("Remove more")
        self.keep(newest, 5000, mac="mac-c")
        self.assertIsNone(self.run_at(newest, 5296, mac="mac-a")[0])
        self.assertIsNotNone(self.run_at(newest, 5295, mac="mac-a")[0])

    def test_only_a_later_whole_pass_with_both_counts_on_another_mac_at_a_commit_of_main_explains_a_fall(self):
        old, removing, base = self.moved_history()
        cases = [{"arguments": ["-k", "x"]}, {"snapshot": True}, {"skipped": None}, {"executed": None}]
        for keys in cases:
            with self.subTest(keys):
                self.keep(removing, **{"executed": 5296, "mac": "mac-b", **keys})
                self.assertIsNotNone(self.run_at(base, 5296, mac="mac-a")[0])
        self.keep(removing, 5296, mac="mac-b")
        self.assertIsNone(self.run_at(base, 5296, mac="mac-a")[0])
        # A pass on a branch not yet on main is no evidence of what main has: an entry's own pass lowers nothing.
        git(self.root, "checkout", "-q", "-b", "entry", base)
        head = self.commit("The entry removes more tests")
        self.keep(head, 5200, mac="mac-b")
        self.assertIsNotNone(self.run_at(head, 5200, mac="mac-a")[0])
        # A trailer still acknowledges a fall, as before.
        trailer = self.commit("Remove more\n\nTests-Removed: gate")
        self.assertIsNone(self.run_at(trailer, 5200, mac="mac-a")[0])

    def test_no_history_holds_a_run_to_nothing(self):
        self.assertEqual(self.run_at(self.commit(), 0), (None, []))
        # Nor does a checkout with no main to read history on.
        git(self.root, "checkout", "-q", "-b", "other")
        git(self.root, "branch", "-q", "-D", "main")
        self.keep(git(self.root, "rev-parse", "HEAD"), 9)
        self.assertEqual(self.run_at(self.commit(), 1), (None, []))

    def test_counts_record_the_executed_apart_from_the_skipped(self):
        self.assertEqual(count_history.counts((10, 3)), {"executed": 7, "skipped": 3})
        self.assertIsNone(count_history.counts(None))

    def correction_receipts(self, revision, ran_on="mac-a", mac="mac-a", executed=4232, skipped=92):
        for name in ("gate", "unit"):
            self.keep(revision, None, mac=mac, lane=name, ran_on=ran_on)
            path = self.store / revision / f"{name}.json"
            data = json.loads(path.read_text())
            receipt = count_history.lane_receipt(data)
            receipt["project"]["workingChangesSHA256"] = remote.CLEAN
            receipt.update(toolkit={"workingChangesSHA256": remote.CLEAN}, exitStatus=0)
            if name == "gate":
                member = {"status": 0, "outcome": "passed", "executedTests": executed, "skippedTests": skipped}
                receipt.update(parallel=["unit", "other"], lanes={"unit": member, "other": member})
            else:
                receipt.update(command=["test"], arguments=[], tests={"executed": 4226, "skipped": 98})
            path.write_text(json.dumps(data))

    def plan_correction(self, revision, mac="mac-a"):
        return count_history.correction_plan(self.root, self.store, "gate", "unit", revision, mac, HERE,
                                             "Reviewed evidence", lambda *_: (["unit", "other"], ["test"]),
                                             remote.CLEAN)

    def test_correction_applies_to_the_exact_member_and_mac_via_the_normal_group_judge(self):
        first = self.commit()
        git(self.root, "update-ref", "refs/remotes/origin/main", first)
        self.correction_receipts(first)
        historical = self.store / first / "gate.json"
        original = historical.read_bytes()
        path, record = self.plan_correction(first)
        self.assertFalse(path.parent.exists())
        count_history.record_correction(path, record)
        with self.assertRaisesRegex(ValueError, "a correction already exists"):
            count_history.record_correction(path, record)
        self.assertEqual(historical.read_bytes(), original)
        self.assertEqual(json.loads(path.read_bytes())["baseline"]["receipt"], json.loads(original))
        self.assertEqual(record["evidence"]["receipt"]["result"]["receipt"]["tests"], record["after"])
        commit = self.commit()
        config = {"lanes": {"gate": {"parallel": ["unit", "other"]}, "unit": {}, "other": {}}}

        def judge(executed, skipped):
            inner = {"mac": "mac-a", "lanes": {
                "unit": {"status": 0, "outcome": "passed", "executedTests": executed, "skippedTests": skipped},
                "other": {"status": 0, "outcome": "passed", "executedTests": 4232, "skippedTests": 92}}}
            failed = remote.group_held_to_history(self.root, config, self.store, "gate", inner, commit)
            return failed, inner

        self.assertEqual(judge(4226, 98)[0], [])
        failed, inner = judge(4225, 99)
        self.assertEqual(failed, ["unit"])
        self.assertIn("1 fewer than the 4226", inner["error"])
        self.assertIn(str(path), inner["error"])
        self.assertEqual(count_history.baseline(self.root, self.store, "other", "mac-a", commit, HERE,
                                                group="gate").executed, 4232)
        self.assertEqual(count_history.baseline(self.root, self.store, "unit", "mac-b", commit, HERE,
                                                group="gate").executed, 4232)
        self.assertEqual(count_history.baseline(self.root, self.store, "unit", "mac-a", commit, HERE).executed, 4226)
        another = json.loads(original)
        another["lane"] = "another-group"
        historical.with_name("another-group.json").write_text(json.dumps(another))
        self.assertEqual(count_history.baseline(self.root, self.store, "unit", "mac-a", commit, HERE,
                                                group="another-group").executed, 4232)
        # Replacing the receipt at the same commit invalidates the correction's binding.
        historical.write_bytes(original + b"\n")
        self.assertEqual(judge(4226, 98)[0], ["unit"])
        self.assertTrue(path.exists())
        historical.write_bytes(original)
        self.correction_receipts(commit, executed=4235)
        git(self.root, "update-ref", "refs/remotes/origin/main", commit)
        self.assertEqual(count_history.baseline(self.root, self.store, "unit", "mac-a", commit, HERE,
                                                group="gate").executed, 4235)

    def test_correction_refuses_incompatible_or_stale_receipts(self):
        first = self.commit()
        git(self.root, "update-ref", "refs/remotes/origin/main", first)
        for changes, refused in (
            ({"mac": "mac-b"}, "passing whole run on mac-a"),
            ({"macId": "other-mac"}, "different execution Mac identities"),
            ({"arguments": ["filter"]}, "passing whole run"),
            ({"snapshot": True}, "passing whole run"),
            ({"expect": 4226}, "passing whole run"),
            ({"command": ["different"]}, "command must match"),
            ({"tests": {"executed": 4225, "skipped": 98}}, "select the same total"),
            ({"tests": {"executed": 0, "skipped": 4324}}, "select the same total"),
        ):
            with self.subTest(changes):
                self.correction_receipts(first)
                base = self.store / first
                group = json.loads((base / "gate.json").read_bytes())
                group["macId"] = "original-mac"
                (base / "gate.json").write_text(json.dumps(group))
                evidence = json.loads((base / "unit.json").read_bytes())
                updated = count_history.lane_receipt(evidence) if changes.keys() & {"command", "tests"} else evidence
                updated.update(changes)
                (base / "unit.json").write_text(json.dumps(evidence))
                with self.assertRaisesRegex(ValueError, refused):
                    self.plan_correction(first)
        second = self.commit()
        self.correction_receipts(second)
        with self.assertRaisesRegex(ValueError, "not in the recent first-parent history of origin/main"):
            self.plan_correction(second)
        git(self.root, "update-ref", "refs/remotes/origin/main", second)
        with self.assertRaisesRegex(ValueError, "is not the current"):
            self.plan_correction(first)
        self.assertFalse((self.store / "count-corrections").exists())

    def test_a_retired_baseline_is_passed_over_for_the_run_below_it(self):
        # vocaro/queuekeeper#504: one gate ran a whole bundle its selection leaves out and passed with 7252.
        first = self.commit()
        self.keep(first, 5456, skipped=52)
        inflated = self.commit()
        self.keep(inflated, 7252, skipped=64)
        git(self.root, "update-ref", "refs/remotes/origin/main", inflated)
        head = self.commit()
        why, _ = self.run_at(head, 5460, skipped=52)
        self.assertIn("1792 fewer than the 7252", why)
        kept = self.store / inflated / "gate.json"
        original = kept.read_bytes()
        path, record = count_history.retirement_plan(self.root, self.store, "gate", inflated, "mac-a", HERE,
                                                     "Reviewed: ran EPUBViewingTests unfiltered")
        self.assertFalse(path.parent.exists())
        self.assertEqual((record["tests"], record["following"]["revision"], record["following"]["executed"]),
                         ({"executed": 7252, "skipped": 64}, first, 5456))
        count_history.record_retirement(path, record)
        with self.assertRaisesRegex(ValueError, "a retirement already exists"):
            count_history.record_retirement(path, record)
        self.assertEqual(kept.read_bytes(), original)
        self.assertEqual(self.run_at(head, 5460, skipped=52), (None, []))
        why, _ = self.run_at(head, 5400, skipped=52)
        self.assertIn(f"56 fewer than the 5456 its last passing whole run on mac-a executed at {first[:12]}", why)
        # The retirement names its Mac: the run read as another Mac's is retired with it, as it is the same run.
        self.assertEqual(count_history.baseline(self.root, self.store, "gate", "mac-b", head, HERE).executed, 5456)
        # A receipt replaced at the commit is a different run, and the retirement no longer binds it.
        kept.write_bytes(original + b"\n")
        self.assertIn("1792 fewer than the 7252", self.run_at(head, 5460, skipped=52)[0])
        kept.write_bytes(original)
        # The retired run excuses no fall as a later pass on main either.
        self.assertIsNone(count_history.read_run(self.store, inflated, "gate", HERE))

    def test_a_retirement_with_no_run_below_says_the_next_pass_sets_the_count(self):
        only = self.commit()
        self.keep(only, 7252)
        git(self.root, "update-ref", "refs/remotes/origin/main", only)
        path, record = count_history.retirement_plan(self.root, self.store, "gate", only, "mac-a", HERE, "Reviewed")
        self.assertIsNone(record["following"])
        count_history.record_retirement(path, record)
        self.assertEqual(self.run_at(self.commit(), 10), (None, []))

    def test_qk_test_count_retire_shows_a_dry_run_and_then_records_it(self):
        first = self.commit()
        self.keep(first, 5456, skipped=52)
        inflated = self.commit()
        self.keep(inflated, 7252, skipped=64)
        git(self.root, "update-ref", "refs/remotes/origin/main", inflated)
        parsed = argparse.Namespace(operation="retire", lane="gate", group=None, baseline=inflated, mac="mac-a",
                                    reason="Reviewed", dry_run=True)
        printed = io.StringIO()
        with mock.patch.object(remote, "store", return_value=self.store), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.correct_test_count(self.root, parsed), 0)
            self.assertFalse((self.store / "count-retirements").exists())
            parsed.dry_run = False
            self.assertEqual(cli.correct_test_count(self.root, parsed), 0)
        said = printed.getvalue()
        self.assertIn(f"Would retire the gate count baseline on mac-a at {inflated}: 7252 executed and 64 skipped",
                      said)
        self.assertIn(f"Held to next: {first[:12]} on mac-a, which executed 5456 and skipped 52", said)
        self.assertIn("Retired the gate count baseline", said)
        self.assertEqual(len(list((self.store / "count-retirements").iterdir())), 1)

    def test_a_group_members_baseline_is_retired_apart_from_the_others(self):
        first = self.commit()
        git(self.root, "update-ref", "refs/remotes/origin/main", first)
        self.correction_receipts(first)
        path, _ = count_history.retirement_plan(self.root, self.store, "unit", first, "mac-a", HERE, "Reviewed",
                                                group="gate")
        count_history.record_retirement(path, _)
        head = self.commit()
        self.assertIsNone(count_history.baseline(self.root, self.store, "unit", "mac-a", head, HERE, group="gate"))
        self.assertEqual(count_history.baseline(self.root, self.store, "other", "mac-a", head, HERE,
                                                group="gate").executed, 4232)

    def test_retirement_refuses_what_is_not_the_current_published_baseline(self):
        first = self.commit()
        self.keep(first, 100)
        second = self.commit()
        self.keep(second, 120)
        with self.assertRaisesRegex(ValueError, "has no origin/main"):
            count_history.retirement_plan(self.root, self.store, "gate", second, "mac-a", HERE, "Reviewed")
        git(self.root, "update-ref", "refs/remotes/origin/main", first)
        for revision, mac, reason, refused in (
            (second, "mac-a", "Reviewed", f"{second} is not in the recent first-parent history of origin/main"),
            ("17c2e950e0ae46900ce586c397acf04e0d0a01cc", "mac-a", "Reviewed",
             "is not a commit of the repository at .*name it with qk --project PATH"),
            ("FULL_17c2e950_SHA", "mac-a", "Reviewed", "is not a commit of the repository"),
            (second[:12], "mac-a", "Reviewed", f"give the baseline as its full revision, {second}"),
        ):
            with self.subTest(refused):
                with self.assertRaisesRegex(ValueError, refused):
                    count_history.retirement_plan(self.root, self.store, "gate", revision, mac, HERE, reason)
        git(self.root, "update-ref", "refs/remotes/origin/main", second)
        for revision, mac, reason, refused in (
            (first, "mac-a", "Reviewed", "is not the current gate baseline on mac-a"),
            (second, "mac-b", "Reviewed", "is not the current gate baseline on mac-b"),
            (second, "mac-a", "  ", "give the reviewed reason"),
        ):
            with self.subTest(refused):
                with self.assertRaisesRegex(ValueError, refused):
                    count_history.retirement_plan(self.root, self.store, "gate", revision, mac, HERE, reason)
        with self.assertRaisesRegex(ValueError, "lane and group must be lane names"):
            count_history.retirement_plan(self.root, self.store, "../gate", second, "mac-a", HERE, "Reviewed")
        self.assertFalse((self.store / "count-retirements").exists())


class DeclaredFallTests(unittest.TestCase):
    """A fall of a lane's total that the trailers of the lanes within it explain (count_history.explaining)."""
    setUp, commit, keep = CountHistoryTests.setUp, CountHistoryTests.commit, CountHistoryTests.keep

    def run_gate(self, commit, executed, declared, parts=None):
        tests = {"executed": executed, "skipped": 0, **({"parts": parts} if parts else {})}
        said, falls = [], []
        why = count_history.dropped(self.root, self.store, "gate", {"mac": "mac-a", "project": {"revision": commit},
                                                                    "tests": tests},
                                    HERE, say=said.append, declared=declared, falls=falls)
        return why, said, falls

    def test_declared_lanes_explain_a_fall_of_the_total_no_larger_than_theirs(self):
        """2026-12-26: three lanes each ran 10 fewer tests, each with its trailer, and tests added elsewhere left the
        gate 18 short, which failed for want of a fourth trailer naming the gate."""
        first = self.commit()
        self.keep(first, 3113)
        head = self.commit("Remove duplicated tests\n\nTests-Removed: debug, optimized, ios")
        declared = [count_history.fall(lane, None, 10, first) for lane in ("debug", "optimized", "ios")]
        why, said, falls = self.run_gate(head, 3095, declared)
        self.assertIsNone(why)
        self.assertIn("gate executed 3095 tests, 18 fewer than the 3113", said[0])
        self.assertIn("which the lanes within it explain, each with a commit since that says Tests-Removed: "
                      "debug (10 fewer), optimized (10 fewer), ios (10 fewer)", said[0])
        self.assertEqual(merge_queue.short_counts(f"queuekeeper: {said[0]}"), [])  # vocaro/queuekeeper#727
        # The gate's own fall is told on, to a lane around it, as one fall and not its lanes' again.
        self.assertEqual(falls, [count_history.fall("gate", None, 18, first)])
        # As much as they lost together is explained, and nothing fell at all with no lane named.
        self.assertIsNone(self.run_gate(head, 3083, declared)[0])
        self.assertEqual(self.run_gate(head, 3113, [])[1:], ([], []))

    def test_a_fall_larger_than_the_declared_lanes_fails_and_says_what_is_unexplained(self):
        first = self.commit()
        self.keep(first, 3113)
        head = self.commit("Remove duplicated tests\n\nTests-Removed: debug, ios")
        declared = [count_history.fall("debug", None, 10, first), count_history.fall("ios", None, 10, first)]
        why, said, falls = self.run_gate(head, 3088, declared)
        self.assertIn("gate executed 3088 tests, 25 fewer than the 3113", why)
        self.assertIn("The lanes within it explain 20 of these, each with a commit since that says Tests-Removed: "
                      "debug (10 fewer), ios (10 fewer), which leaves 5 unexplained", why)
        self.assertIn(f"add the trailer `Tests-Removed: gate` to a commit after {first[:12]}", why)
        self.assertEqual(merge_queue.short_counts(f"queuekeeper: {why}"), [why])
        self.assertEqual((said, falls), ([], []))
        # With no lane declared the message is the one it was.
        self.assertNotIn("unexplained", self.run_gate(head, 3088, [])[0])
        # The gate's own trailer still covers any fall of its total.
        own = self.commit("Remove the gate's own tests\n\nTests-Removed: gate")
        why, said, falls = self.run_gate(own, 3088, declared)
        self.assertIsNone(why)
        self.assertIn("which a commit since says with Tests-Removed: gate", said[0])
        self.assertEqual(falls, [count_history.fall("gate", None, 25, first)])

    def test_main_moving_is_still_said_beside_what_the_lanes_leave_unexplained(self):
        first = self.commit()
        self.keep(first, 100)
        git(self.root, "update-ref", "refs/remotes/origin/main", self.commit("Remove a test\n\nTests-Removed: unit"))
        why, _, _ = self.run_gate(self.commit(), 97, [count_history.fall("unit", None, 1, first)])
        self.assertIn("which leaves 2 unexplained. Since that run main took 1 commit", why)
        self.assertTrue(merge_queue.COUNT_SHORT_MAIN_MOVED.search(why), why)

    def test_a_fall_measured_from_before_the_gates_baseline_explains_nothing(self):
        older = self.commit()
        first = self.commit("Remove a unit test\n\nTests-Removed: unit")
        self.keep(first, 100)
        newer = self.commit()
        git(self.root, "update-ref", "refs/remotes/origin/main", newer)
        head = self.commit()
        # The gate's baseline already counted what the lane lost since an older run of its own.
        self.assertIn("gate executed 99 tests, 1 fewer than the 100",
                      self.run_gate(head, 99, [count_history.fall("unit", None, 1, older)])[0])
        # One measured from a run main has taken since the baseline is a fall since the baseline too.
        self.assertIsNone(self.run_gate(head, 99, [count_history.fall("unit", None, 1, newer)])[0])
        # The lane's own name explains nothing of itself, nor does a device's fall explain the total.
        for other in (count_history.fall("gate", None, 1, first), count_history.fall("unit", "phone", 1, first)):
            self.assertIsNotNone(self.run_gate(head, 99, [other])[0])

    def test_a_device_is_explained_by_the_lanes_that_declare_a_fall_on_it(self):
        first = self.commit()
        self.keep(first, 140)
        path = self.store / first / "gate.json"
        kept = json.loads(path.read_text())
        kept["result"]["receipt"]["tests"]["parts"] = {"phone": {"executed": 100, "skipped": 0},
                                                       "pad": {"executed": 40, "skipped": 0}}
        path.write_text(json.dumps(kept))
        head = self.commit("Move a test to the pad\n\nTests-Removed: ios")
        parts = {"phone": {"executed": 99, "skipped": 0}, "pad": {"executed": 41, "skipped": 0}}
        self.assertIn("gate on phone executed 99 tests, 1 fewer than the 100", self.run_gate(head, 140, [], parts)[0])
        self.assertIn("gate on phone", self.run_gate(head, 140, [count_history.fall("ios", "pad", 1, first)], parts)[0])
        why, said, falls = self.run_gate(head, 140, [count_history.fall("ios", "phone", 1, first)], parts)
        self.assertIsNone(why)
        self.assertIn("gate on phone executed 99 tests, 1 fewer than the 100", said[0])
        self.assertIn("Tests-Removed: ios (1 fewer)", said[0])
        self.assertEqual(falls, [count_history.fall("gate", "phone", 1, first)])

    def test_a_lane_run_within_another_here_tells_it_of_its_declared_fall(self):
        first = self.commit()
        self.keep(first, 100)
        self.keep(first, 40, lane="unit")
        head = self.commit("Remove unit tests\n\nTests-Removed: unit")
        outer = self.root.parent / "results"
        receipt = lambda executed: {"mac": "mac-a", "project": {"revision": head},
                                    "tests": {"executed": executed, "skipped": 0}}
        environment = {key: value for key, value in os.environ.items() if key != remote.DISPATCHER}
        with mock.patch.object(remote, "store", return_value=self.store), \
                mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stderr(io.StringIO()) as said:
            # Outside another run nothing is written, and the gate wants its own trailer.
            cli.held_to_history(self.root, "unit", {}, receipt(37))
            with self.assertRaisesRegex(ValueError, "add the trailer `Tests-Removed: gate`"):
                cli.held_to_history(self.root, "gate", {}, receipt(97), results=outer)
            with mock.patch.dict(os.environ, {count_history.lane_record.RESULTS_VARIABLE: str(outer)}):
                cli.held_to_history(self.root, "unit", {}, receipt(37))
            self.assertEqual(count_history.declared_in(outer), [count_history.fall("unit", None, 3, first)])
            cli.held_to_history(self.root, "gate", {}, receipt(97), results=outer)
            with self.assertRaisesRegex(ValueError, "explain 3 of these.*which leaves 1 unexplained"):
                cli.held_to_history(self.root, "gate", {}, receipt(96), results=outer)
        self.assertIn("gate executed 97 tests, 3 fewer than the 100", said.getvalue())
        self.assertIn("which the lanes within it explain", said.getvalue())
        # What is no declared fall is left out.
        (outer / count_history.DECLARED_FOLDER / "other.json").write_text(json.dumps(
            [{"lane": "other", "part": None, "fewer": 0, "since": first}, {"lane": 3}, "words"]))
        (outer / count_history.DECLARED_FOLDER / "torn.json").write_text("{")
        self.assertEqual(count_history.declared_in(outer), [count_history.fall("unit", None, 3, first)])
        self.assertEqual(count_history.declared_in(None), [])

    def dispatched(self, head, executed, members):
        """A gate's dispatch that ran the group `suites` within it, as remote.execute judges it once it is back."""
        staging = self.root.parent / "staging"
        nested = staging / "results/suites" / f"{count_history.GROUP_RECEIPT_PREFIX}1.json"
        nested.parent.mkdir(parents=True, exist_ok=True)
        lanes = {name: {"status": 0, "outcome": "passed", "executedTests": count, "skippedTests": 0}
                 for name, count in members.items()}
        nested.write_text(json.dumps({"serial": False, "receipt": {"mac": "mac-a", "project": {"revision": head},
                                                                   "lanes": lanes}}))
        receipt = {"lane": "gate", "commit": head, "result": {"exitStatus": 0, "stage": "work", "receipt": {
            "mac": "mac-a", "tests": {"executed": executed, "skipped": 0}}}}
        config = {"lanes": {"gate": {}, "suites": {"parallel": list(members)}, **{name: {} for name in members}}}
        declared = []
        with mock.patch.object(remote, "store", return_value=self.store), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            remote.dispatched_lanes(self.root, config, self.store, receipt, staging,
                                    [str(nested.relative_to(staging))], falls=declared)
            remote.held_to_history(self.root, "gate", receipt, declared=declared)
        return receipt["result"], declared, said.getvalue()

    def test_a_dispatched_gate_is_explained_by_the_members_of_the_group_it_ran(self):
        first = self.commit()
        self.keep(first, 3113)
        self.keep(first, 1, lane="suites")
        path = self.store / first / "suites.json"
        kept = json.loads(path.read_text())
        del kept["result"]["receipt"]["tests"]
        kept["result"]["receipt"]["lanes"] = {
            name: {"status": 0, "outcome": "passed", "executedTests": count, "skippedTests": 0}
            for name, count in {"debug": 785, "optimized": 748, "ios": 748, "other": 100}.items()}
        path.write_text(json.dumps(kept))
        head = self.commit("Remove duplicated tests\n\nTests-Removed: debug, optimized, ios")
        members = {"debug": 775, "optimized": 738, "ios": 738, "other": 112}
        result, declared, said = self.dispatched(head, 3095, members)
        self.assertEqual(result["exitStatus"], 0, said)
        self.assertEqual(declared, [count_history.fall(name, None, 10, first) for name in ("debug", "optimized", "ios")])
        self.assertIn("remote: gate executed 3095 tests, 18 fewer than the 3113", said)
        self.assertIn("which the lanes within it explain", said)
        result, _, said = self.dispatched(head, 3080, members)
        self.assertEqual(result["exitStatus"], 2)
        self.assertIn("explain 30 of these", result["receipt"]["error"])
        self.assertIn("which leaves 3 unexplained", result["receipt"]["error"])
        # A member that fell with no trailer fails by itself, whatever the gate's total.
        result, _, said = self.dispatched(head, 3095, {**members, "other": 99})
        self.assertEqual(result["exitStatus"], 1)
        self.assertIn("other executed 99 tests, 1 fewer than the 100", result["receipt"]["error"])


if __name__ == "__main__":
    unittest.main()
