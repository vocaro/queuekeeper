"""checkpoint_hold: one checkpoint of a project at a time across the farm (vocaro/queuekeeper#507).

Each fake Mac keeps its own copy of the holds in a folder of its own, changed by offload_host.checkpoint_hold under
its real lock, as each Mac's would be; only the ssh between them is left out. Holders are real processes."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- isolates this module's host state as every test module's
from queuekeeper import checkpoint_hold, cli, offload_host, waiting

ALPHA = {"name": "Alpha", "id": "AAAA-1", "ssh": "alpha.local"}
BRAVO = {"name": "Bravo", "id": "BBBB-2", "ssh": "bravo.local"}


class FakeFarm:
    """Macs whose copies are folders under root; unreachable names those that answer nothing, broken those whose
    copy answers an error."""

    def __init__(self, root):
        self.root, self.unreachable, self.broken, self.asked = Path(root), set(), set(), []

    def folder(self, mac):
        return self.root / mac["name"]

    def ask(self, mac, request):
        self.asked.append((mac["name"], request["op"]))
        if mac["name"] in self.unreachable: raise checkpoint_hold.Unreachable(f"{mac['name']} could not be reached")
        if mac["name"] in self.broken and request["op"] != "alive":
            raise checkpoint_hold.Misconfigured(mac, "its copy cannot be read", "correct it")
        answered = offload_host.checkpoint_hold(request, directory=self.folder(mac))
        if answered.get("error"): raise checkpoint_hold.Misconfigured(mac, answered["error"], "correct it")
        return answered

    def holds(self, here):
        return checkpoint_hold.Holds([{**ALPHA, "here": here is ALPHA}, {**BRAVO, "here": here is BRAVO}], ask=self.ask)

    def copy(self, mac, project="Book"):
        return offload_host.checkpoint_hold({"op": "list"}, directory=self.folder(mac))["holds"].get(project)


class HoldCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        environment = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(Path(folder.name) / "slots")})
        environment.start()
        self.addCleanup(environment.stop)
        self.farm = FakeFarm(Path(folder.name) / "macs")

    def holder(self):
        """A running process to hold a hold, ended when the test does."""
        process = subprocess.Popen(["sleep", "300"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def ended(self):
        """A process that has ended, by the PID and start it had."""
        process = subprocess.Popen(["sleep", "300"])
        start = offload_host.kernel_start(process.pid)
        process.kill()
        process.wait()
        return process.pid, start

    def hold(self, attempt, mac=ALPHA, process=None, commit="c0ffee1234567890"):
        process = process or self.holder()
        return checkpoint_hold.new_hold(attempt, process.pid, commit, mac=mac)


class SimultaneousTakes(HoldCase):
    def race(self, rounds=20):
        """Two takes of one project at once, one from each Mac, rounds times: the results of each round."""
        found = []
        for round in range(rounds):
            holds = {"one": self.farm.holds(ALPHA), "two": self.farm.holds(BRAVO)}
            mine = {"one": self.hold(f"one-{round}", ALPHA), "two": self.hold(f"two-{round}", BRAVO)}
            barrier, results = threading.Barrier(2), {}
            def take(name):
                barrier.wait()
                results[name] = holds[name].take("Book", mine[name])
            threads = [threading.Thread(target=take, args=(name,)) for name in holds]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            found.append((results, [self.farm.copy(ALPHA), self.farm.copy(BRAVO)]))
            for name, result in results.items():
                if result["result"] == "taken": holds[name].release("Book", result["attempt"])
        return found

    def test_of_two_takes_at_once_exactly_one_wins_and_only_its_hold_is_written(self):
        for results, copies in self.race():
            outcomes = sorted(result["result"] for result in results.values())
            self.assertEqual(outcomes, ["held", "taken"])
            winner = next(result for result in results.values() if result["result"] == "taken")
            loser = next(result for result in results.values() if result["result"] == "held")
            self.assertEqual([copy["attempt"] for copy in copies], [winner["attempt"]] * 2)
            self.assertEqual(loser["holder"]["attempt"], winner["attempt"])
            self.assertEqual(loser["holder"]["process"], "running")

    def test_negative_control_without_the_copy_lock_two_takes_at_once_can_both_win(self):
        """The race test can see a lost race: with the lock made a no-op, and both takes made to read each copy
        before either writes it, both are answered taken."""
        reading, reads, barriers = offload_host.read_holds, {}, {}
        def interleaved(path):
            found = reading(path)
            reads[path] = reads.get(path, 0) + 1
            if reads[path] <= 2: barriers.setdefault(path, threading.Barrier(2)).wait(timeout=waiting.stretched(30))
            return found
        with patch.object(offload_host.fcntl, "flock"), patch.object(offload_host, "read_holds", interleaved):
            [(results, _)] = self.race(rounds=1)
        self.assertEqual(sorted(result["result"] for result in results.values()), ["taken", "taken"])

    def test_positive_control_takes_of_two_projects_both_win(self):
        holds = self.farm.holds(ALPHA)
        self.assertEqual(holds.take("Book", self.hold("a"))["result"], "taken")
        self.assertEqual(holds.take("Album", self.hold("b"))["result"], "taken")
        self.assertEqual(self.farm.copy(BRAVO, "Album")["attempt"], "b")

    def test_every_mac_takes_the_macs_in_one_order_whichever_mac_takes(self):
        self.farm.holds(BRAVO).take("Book", self.hold("first", BRAVO))
        self.farm.holds(ALPHA).take("Album", self.hold("second"))
        self.assertEqual([name for name, op in self.farm.asked if op == "take"], ["Alpha", "Bravo", "Alpha", "Bravo"])

    def test_a_later_take_that_meets_a_live_hold_takes_back_what_it_wrote(self):
        """A take whose first Mac is free but whose second holds another attempt writes nothing in the end."""
        offload_host.checkpoint_hold({"op": "take", "project": "Book", "hold": self.hold("there", BRAVO)},
                                     directory=self.farm.folder(BRAVO))
        result = self.farm.holds(ALPHA).take("Book", self.hold("here"))
        self.assertEqual((result["result"], result["foundOn"]), ("held", "Bravo"))
        self.assertIsNone(self.farm.copy(ALPHA))
        self.assertEqual(self.farm.copy(BRAVO)["attempt"], "there")

    def test_the_same_attempt_takes_its_hold_again(self):
        holds, mine = self.farm.holds(ALPHA), self.hold("again")
        self.assertEqual(holds.take("Book", mine)["result"], "taken")
        self.assertEqual(holds.take("Book", mine)["result"], "taken")


class StaleHolders(HoldCase):
    def stale(self, attempt="old", mac=BRAVO):
        """A hold of Book on both Macs whose holder on mac has ended."""
        pid, start = self.ended()
        hold = {**self.hold(attempt, mac), "pid": pid, "start": start}
        for each in (ALPHA, BRAVO):
            offload_host.checkpoint_hold({"op": "take", "project": "Book", "hold": hold}, directory=self.farm.folder(each))
        return hold

    def test_a_hold_whose_holder_has_ended_is_recovered_by_the_next_take(self):
        self.stale()
        result = self.farm.holds(ALPHA).take("Book", self.hold("new"))
        self.assertEqual(result["result"], "taken")
        self.assertEqual([each["attempt"] for each in result["recovered"]], ["old"])
        self.assertEqual([self.farm.copy(ALPHA)["attempt"], self.farm.copy(BRAVO)["attempt"]], ["new", "new"])

    def test_a_pid_now_naming_another_process_is_no_holder(self):
        live = self.holder()
        hold = {**self.hold("reused", BRAVO, process=live), "start": "Mon Jan 1 00:00:00 2001"}
        offload_host.checkpoint_hold({"op": "take", "project": "Book", "hold": hold}, directory=self.farm.folder(ALPHA))
        self.assertEqual(self.farm.holds(ALPHA).take("Book", self.hold("new"))["result"], "taken")

    def test_negative_control_a_hold_whose_holder_runs_is_never_recovered(self):
        offload_host.checkpoint_hold({"op": "take", "project": "Book", "hold": self.hold("live", BRAVO)},
                                     directory=self.farm.folder(ALPHA))
        result = self.farm.holds(ALPHA).take("Book", self.hold("new"))
        self.assertEqual((result["result"], result["recovered"]), ("held", []))
        self.assertEqual(self.farm.copy(ALPHA)["attempt"], "live")

    def test_a_hold_whose_holders_mac_cannot_be_asked_stays_until_the_owner_recovers_it(self):
        hold = self.stale(mac=BRAVO)
        self.farm.unreachable.add("Bravo")
        result = self.farm.holds(ALPHA).take("Book", self.hold("new"))
        self.assertEqual((result["result"], result["holder"]["process"]), ("held", "unknown"))
        said = "\n".join(checkpoint_hold.lines(result))
        self.assertIn("qk checkpoint-hold recover Book --attempt old --unchecked REASON", said)
        holds = self.farm.holds(ALPHA)
        self.assertEqual(holds.recover("Book", "old")["result"], "held")
        self.assertEqual(self.farm.copy(ALPHA)["attempt"], "old")
        recovered = holds.recover("Book", "old", unchecked="Bravo is off for repair; owner checked")
        self.assertEqual((recovered["result"], recovered["uncheckedBecause"]), ("recovered", "Bravo is off for repair; owner checked"))
        self.assertIsNone(self.farm.copy(ALPHA))
        self.assertEqual(self.farm.copy(BRAVO)["attempt"], hold["attempt"])  # Bravo's own copy waits for it to answer

    def test_recover_refuses_a_holder_that_runs_even_with_a_reason(self):
        self.farm.holds(BRAVO).take("Book", self.hold("live", BRAVO))
        self.assertEqual(self.farm.holds(ALPHA).recover("Book", "live", unchecked="sure")["result"], "held")
        self.assertEqual(self.farm.copy(ALPHA)["attempt"], "live")


class Releases(HoldCase):
    def test_a_release_naming_another_attempt_frees_nothing(self):
        holds = self.farm.holds(ALPHA)
        holds.take("Book", self.hold("mine"))
        result = holds.release("Book", "someone-else")
        self.assertEqual([(each["released"], each["heldBy"]) for each in result["macs"]], [(False, "mine")] * 2)
        self.assertEqual([self.farm.copy(ALPHA)["attempt"], self.farm.copy(BRAVO)["attempt"]], ["mine", "mine"])

    def test_a_late_release_of_an_earlier_attempt_leaves_the_next_attempts_hold(self):
        holds = self.farm.holds(ALPHA)
        holds.take("Book", self.hold("first"))
        holds.release("Book", "first")
        holds.take("Book", self.hold("second"))
        holds.release("Book", "first")
        self.assertEqual([self.farm.copy(ALPHA)["attempt"], self.farm.copy(BRAVO)["attempt"]], ["second", "second"])

    def test_positive_control_the_attempt_that_took_it_releases_it_everywhere(self):
        holds = self.farm.holds(ALPHA)
        holds.take("Book", self.hold("mine"))
        result = holds.release("Book", "mine")
        self.assertEqual([each["released"] for each in result["macs"]], [True, True])
        self.assertEqual([self.farm.copy(ALPHA), self.farm.copy(BRAVO)], [None, None])
        self.assertEqual(holds.take("Book", self.hold("next"))["result"], "taken")


class UnreachableMacs(HoldCase):
    def test_a_take_passes_over_a_mac_that_cannot_be_reached_and_names_it(self):
        self.farm.unreachable.add("Bravo")
        result = self.farm.holds(ALPHA).take("Book", self.hold("mine"))
        self.assertEqual((result["result"], result["checked"]), ("taken", ["Alpha"]))
        self.assertEqual([each["why"] for each in result["unchecked"]], ["Bravo could not be reached"])
        self.assertIsNone(self.farm.copy(BRAVO))

    def test_once_it_answers_again_a_take_there_meets_the_hold(self):
        self.farm.unreachable.add("Bravo")
        self.farm.holds(ALPHA).take("Book", self.hold("mine"))
        self.farm.unreachable.clear()
        result = self.farm.holds(BRAVO).take("Book", self.hold("theirs", BRAVO))
        self.assertEqual((result["result"], result["holder"]["attempt"], result["foundOn"]), ("held", "mine", "Alpha"))

    def test_negative_control_with_every_mac_reached_nothing_is_unchecked(self):
        result = self.farm.holds(ALPHA).take("Book", self.hold("mine"))
        self.assertEqual((result["checked"], result["unchecked"]), (["Alpha", "Bravo"], []))

    def test_a_release_that_cannot_reach_a_mac_says_so_and_its_copy_is_recovered_once_the_holder_ends(self):
        process = self.holder()
        holds = self.farm.holds(ALPHA)
        holds.take("Book", self.hold("mine", process=process))
        self.farm.unreachable.add("Bravo")
        self.assertEqual([each["mac"] for each in holds.release("Book", "mine")["unchecked"]], ["Bravo"])
        self.farm.unreachable.clear()
        process.kill()
        process.wait()
        result = holds.take("Book", self.hold("next"))
        self.assertEqual((result["result"], [each["attempt"] for each in result["recovered"]]), ("taken", ["mine"]))

    def test_a_mac_whose_copy_cannot_be_read_stops_the_take_and_takes_back_what_was_written(self):
        (self.farm.folder(BRAVO)).mkdir(parents=True)
        (self.farm.folder(BRAVO) / offload_host.CHECKPOINT_HOLDS).write_text("not json")
        with self.assertRaises(checkpoint_hold.Misconfigured) as raised:
            self.farm.holds(ALPHA).take("Book", self.hold("mine"))
        self.assertEqual(raised.exception.mac["name"], "Bravo")
        self.assertIsNone(self.farm.copy(ALPHA))


class Refusals(HoldCase):
    def running_checkpoint(self, lane, index, count):
        """A checkpoint record of Book that its writer holds, as a checkpoint workflow keeps it."""
        folder = Path(os.environ["HEAVY_SLOT_DIR"]) / "checkpoints"
        folder.mkdir(parents=True)
        (folder / "Book.json").write_text(json.dumps({"project": "Book", "commit": "c0ffee1234567890", "runsIn": None,
                                                      "lane": lane, "index": index, "count": count}))
        lock = open(folder / "Book.lock", "w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)

    def test_a_refusal_names_the_mac_commit_and_lane_of_the_running_checkpoint(self):
        self.running_checkpoint("unit", 2, 5)
        self.farm.holds(BRAVO).take("Book", self.hold("theirs", BRAVO))
        result = self.farm.holds(ALPHA).take("Book", self.hold("mine"))
        said = checkpoint_hold.lines(result)[0]
        self.assertIn("a checkpoint of Book holds it on Bravo at commit c0ffee123456, in lane unit (2 of 5), attempt theirs", said)

    def test_a_checkpoint_before_its_first_lane_is_said_so(self):
        self.running_checkpoint(None, 0, 5)
        self.farm.holds(BRAVO).take("Book", self.hold("theirs", BRAVO))
        self.assertIn("before its first lane", checkpoint_hold.lines(self.farm.holds(ALPHA).take("Book", self.hold("mine")))[0])

    def test_without_a_record_the_lane_is_unknown_not_none(self):
        self.farm.holds(BRAVO).take("Book", self.hold("theirs", BRAVO))
        self.assertIn("its lane is unknown", checkpoint_hold.lines(self.farm.holds(ALPHA).take("Book", self.hold("mine")))[0])


class CommandLine(HoldCase):
    def run_main(self, *argv, here=ALPHA):
        out = []
        status = checkpoint_hold.main(list(argv), holds=self.farm.holds(here), out=out.append)
        return status, "\n".join(out)

    def test_take_release_and_status_with_their_exit_statuses(self):
        mine, theirs = self.holder(), self.holder()
        status, said = self.run_main("take", "Book", "--commit", "abc", "--attempt", "a1", "--pid", str(mine.pid), "--json")
        self.assertEqual((status, json.loads(said)["result"]), (0, "taken"))
        status, said = self.run_main("take", "Book", "--attempt", "b1", "--pid", str(theirs.pid), here=BRAVO)
        self.assertEqual(status, 75)
        self.assertIn("a checkpoint of Book holds it on Alpha at commit abc", said)
        status, said = self.run_main("status", "--json")
        self.assertEqual([host["holds"]["Book"]["attempt"] for host in json.loads(said)["hosts"]], ["a1", "a1"])
        self.assertEqual(self.run_main("release", "Book", "--attempt", "b1")[0], 0)
        self.assertEqual(self.farm.copy(ALPHA)["attempt"], "a1")
        self.assertEqual(self.run_main("release", "Book", "--attempt", "a1")[0], 0)
        self.assertIsNone(self.farm.copy(ALPHA))

    def test_an_attempt_is_made_when_not_given_and_the_holder_defaults_to_the_caller(self):
        status, said = self.run_main("take", "Book", "--json")
        found = json.loads(said)
        self.assertEqual((status, found["hold"]["pid"]), (0, os.getppid()))
        self.assertRegex(found["attempt"], r"^[0-9a-f]{32}$")

    def test_a_misconfigured_mac_exits_78(self):
        self.farm.broken.add("Bravo")
        self.assertEqual(self.run_main("take", "Book", "--attempt", "a1", "--pid", str(self.holder().pid))[0], 78)

    def test_a_project_that_is_no_word_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            self.run_main("take", "../Book")
        self.assertEqual(stopped.exception.code, 2)

    def test_qk_dispatches_the_command(self):
        with patch.object(checkpoint_hold, "main", return_value=0) as main:
            self.assertEqual(cli.main(["checkpoint-hold", "status"]), 0)
        main.assert_called_once_with(["status"])


class AnotherMacsSide(HoldCase):
    def test_offload_host_answers_a_checkpoint_hold_request_as_another_mac_runs_it(self):
        """remote.ask runs offload_host.py with the request as its one argument and reads the last line."""
        hold = self.hold("mine")
        source = Path(offload_host.__file__)
        for request, key, expected in [({"op": "take", "project": "Book", "hold": hold}, "taken", True),
                                       ({"op": "take", "project": "Book", "hold": {**hold, "attempt": "other"}}, "taken", False),
                                       ({"op": "list"}, "holds", {"Book": hold})]:
            found = subprocess.run([sys.executable, str(source), json.dumps({"checkpointHold": request})],
                                   capture_output=True, text=True, timeout=waiting.stretched(60), env=os.environ)
            self.assertEqual(json.loads(found.stdout.splitlines()[-1])[key], expected, found.stderr)

    def test_a_copy_that_is_no_copy_is_an_error_and_is_left_as_it_is(self):
        folder = self.farm.folder(ALPHA)
        folder.mkdir(parents=True)
        (folder / offload_host.CHECKPOINT_HOLDS).write_text('{"schemaVersion": 1, "holds": {"Book": {"attempt": 1}}}')
        answered = offload_host.checkpoint_hold({"op": "take", "project": "Book", "hold": self.hold("mine")}, directory=folder)
        self.assertIn("is no version 1 copy", answered["error"])
        self.assertIn('"attempt": 1', (folder / offload_host.CHECKPOINT_HOLDS).read_text())


if __name__ == "__main__":
    unittest.main()
