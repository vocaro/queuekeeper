"""What the queue's worker makes of a failed gate (merge_queue.Worker.rerun and blame), one attempt at a time, with
Git, the queue, the reruns and the settle wait stood in (vocaro/queuekeeper#625)."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import merge_queue as mq

COMMAND = ["qk", "unittest", "-s", "tests"]
ONE, TWO = "test_a.A.test_one", "test_a.A.test_two"
# As qk run prints a fall that nothing explains (count_history.fallen).
SHORT = ("queuekeeper: gate executed 2 tests, 1 fewer than the 3 its last passing whole run on Fixture-Mac executed at "
         "0123456789ab (run.log). If tests were removed on purpose, add the trailer `Tests-Removed: gate` to a commit "
         "after 0123456789ab; otherwise find what stopped running")


def failed_log(*tests, stopped=False):
    """A qk unittest log that names tests as failed."""
    blocks = "".join(f"FAIL: {test.rsplit('.', 1)[1]} ({test})\n" for test in tests)
    note = f"; {mq.parallel.STOPPED}a failure repeated" if stopped else ""
    return (f"== one: tests ({len(tests)} tests, 0.1s)\n{blocks}"
            f"queuekeeper unittest: 3 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: FAILED: one (failures=1)"
            f"{note}\n")


PASSED_LOG = "queuekeeper unittest: 3 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK\n"
REFUSED = "queuekeeper unittest: tests/test_a.py must import host_isolation first; nothing ran"


class Attempts(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        queue = mock.MagicMock()
        queue.checkout = queue.main_checkout = queue.logs = self.home
        queue.locked.side_effect = contextlib.nullcontext
        queue.read.return_value = None
        self.queue = queue
        # What each test's rerun alone exits with, by test; every other one passes.
        self.exits, self.changes, self.isolated, self.count_removers = {}, [], False, {}
        self.added, self.imports, self.busy, self.gone = {}, set(), None, []
        removal = mock.MagicMock()
        type(removal).gone = mock.PropertyMock(side_effect=lambda: self.gone)
        removal.look.side_effect = lambda: bool(self.gone)

        def text(directory, *arguments):
            return "\n".join(self.changes) if "--name-only" in arguments else ""

        for target, name, value in (
                (mq, "text", text), (mq, "git_paths", lambda *arguments: list(self.changes)),
                (mq, "Removal", lambda *arguments, **options: removal),
                (mq, "added_test", lambda checkout, top, test, base: self.added.get(test)),
                (mq, "imported_files", lambda checkout, top, test: list(self.imports)),
                (mq.processes, "run", lambda command, **options: self.exits.get(command[-1], 0)),
                (mq, "hardening", lambda *arguments, **options: (None, "no tracker here")),
                (mq.offload_host, "mac_name", lambda: "Fixture-Mac"),
                (mq.isolation, "working_tree", lambda checkout: {}),
                (mq.Worker, "isolation_for", lambda worker, candidate, lanes: self.isolated),
                (mq.Worker, "settle", lambda worker, *arguments, **options: self.busy),
                (mq.Worker, "head", lambda worker: "head"), (mq.Worker, "reset", lambda worker, commit: None),
                (mq.Worker, "toolkit_root", lambda worker: self.home),
                (mq.Worker, "changer", lambda worker, *arguments: None),
                (mq.Worker, "owners", lambda worker, applied, added, changed:
                    {test: applied[0]["id"] for test in [*added, *changed]}),
                (mq.Worker, "removers", lambda worker, *arguments: self.count_removers),
                (mq.Worker, "receipt_error", lambda worker: None),
                (mq.Worker, "say", lambda worker, words: self.said.append(words))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.worker, self.said = mq.Worker(queue), []

    def entries(self, count):
        return [{"id": f"e{number}", "tip": f"tip{number}", "commits": [f"c{number}"]} for number in range(count)]

    def attempt(self, log, entries=1, head="head", altered=None, cut=(), lane="gate"):
        """One look at a failed gate whose log says log: (the outcome's name, what it carries)."""
        path = self.home / "gate.log"
        path.write_text(log)
        worker = self.worker
        worker.failed_lane, worker.altered_files = lane, altered
        worker.group_failed, worker.group_cut, worker.failed_results = [], list(cut), self.home
        config = {"lanes": {"gate": {"command": COMMAND}, "other": {"command": ["make"]}}}
        self.found = worker.rerun(config, self.entries(entries), "base", head, path, "round")
        return outcome(self.found)

    def test_a_lone_entry_stops_at_its_first_confirmed_failure(self):
        self.exits = {ONE: 1}
        name, confirmed = self.attempt(failed_log(ONE, TWO))
        # Which its caller tries on origin/main before it sends the entry back.
        self.assertEqual((name, list(confirmed["tests"])), ("confirmed", [ONE]))
        self.assertEqual((self.worker_repeated(), self.worker_passed_alone()), (True, False))
        self.assertEqual(len([line for line in self.said if "failed again alone" in line]), 1)

    def test_a_batch_carries_confirmed_failures_and_the_flakes_beside_them(self):
        self.exits = {ONE: 1}
        name, confirmed = self.attempt(failed_log(ONE, TWO), entries=2)
        self.assertEqual(name, "confirmed")
        self.assertEqual((list(confirmed["tests"]), [flake["test"] for flake in confirmed["flakes"]],
                          confirmed["allConfirmed"], confirmed["owners"]), ([ONE], [TWO], False, {}))
        self.assertIn(f"{TWO} passed alone beside the real failure", " ".join(self.said))

    def test_reruns_with_no_verdict_confirm_nothing(self):
        self.exits = {ONE: mq.lane_results.UNMEASURED}
        for entries in (1, 2):
            with self.subTest(entries=entries):
                self.assertEqual(self.attempt(failed_log(ONE), entries), ("bisect", None))
                self.assertFalse(self.worker_repeated() or self.worker_passed_alone())
        self.assertIn("no rerun confirmed a failure, so no commit is blamed: bisecting", self.said)

    def test_mixed_flakes_land_only_when_the_batch_cannot_reach_them(self):
        name, flakes = self.attempt(failed_log(ONE, TWO), entries=2)
        self.assertEqual((name, [flake["test"] for flake in flakes]), ("land", [ONE, TWO]))
        self.assertTrue(self.worker_passed_alone())
        self.changes, self.imports = ["lib.py"], {"lib.py"}
        self.assertEqual(self.attempt(failed_log(ONE)), ("bisect", None))
        self.assertIn("but the batch reaches", self.said[-1])

    def under(self, version, log):
        """log as a qk unittest that ran under the Python version wrote it."""
        return log.replace("queuekeeper unittest: ", f"{mq.interpreters.SAID}{version} (/python)\nqueuekeeper unittest: ")

    def test_a_flake_says_when_it_failed_and_passed_only_under_different_pythons(self):
        # vocaro/queuekeeper#700: the gate ran here under 3.14 and the reruns on another Mac under 3.15, and the
        # failure, which 3.14 gives every time, was filed as flaky.
        def ran(command, **options):
            Path(options["log_path"]).write_text(self.under("3.15.2", PASSED_LOG))
            return 0
        self.enterContext(mock.patch.object(mq.processes, "run", ran))
        name, [flake] = self.attempt(self.under("3.14.11", failed_log(ONE)))
        self.assertEqual((name, flake["pythons"]), ("land", {"failed": ["3.14.11"], "passed": ["3.15.2"]}))
        said = "it failed only under Python 3.14.11 and passed only under 3.15.2, so it may depend on the version"
        self.assertIn(said, " ".join(self.said))
        self.assertIn(said, mq.flake_words(flake))
        _, [flake] = self.attempt(self.under("3.15.2", failed_log(ONE)))
        self.assertNotIn("pythons", flake)

    def flaky(self, *tests):
        """Have each of tests pass its first rerun of an attempt and fail its second."""
        runs = {}

        def ran(command, **options):
            runs[command[-1]] = runs.get(command[-1], 0) + 1
            return int(command[-1] in tests and runs[command[-1]] % 2 == 0)
        self.enterContext(mock.patch.object(mq.processes, "run", ran))

    def test_a_test_that_passes_and_fails_alone_gates_again_once_even_where_the_batch_reaches_it(self):
        self.flaky(ONE)
        self.changes, self.imports = ["lib.py"], {"lib.py"}
        for entries in (1, 2):
            with self.subTest(entries=entries):
                self.queue.read.return_value = None
                self.assertEqual(self.attempt(failed_log(ONE), entries), ("regate", None))
                self.assertEqual((self.worker_repeated(), self.worker_passed_alone()), (False, True))
                [flake] = self.queue.record.call_args.kwargs["flakes"]
                self.assertEqual((flake["test"], len(flake["rerunLogs"])), (ONE, 1))
                self.assertIn("-rerun-1-2.log", flake["failedRerun"])
                # The next gate's commits are new ones, so the entry's own record says that it gated again.
                self.queue.read.return_value = {"id": "e0", "flakes": [flake]}
                self.assertEqual(self.attempt(failed_log(ONE), entries, head="new"), ("bisect", None))

    def test_another_flake_on_an_entrys_record_does_not_stop_it_from_gating_again(self):
        self.flaky(ONE)
        self.queue.read.return_value = {"id": "e0", "flakes": [{"test": TWO, "failedRerun": "/r"}, {"test": ONE}]}
        self.assertEqual(self.attempt(failed_log(ONE)), ("regate", None))

    def test_a_flaky_test_beside_a_confirmed_failure_is_a_flake_and_not_blamed(self):
        self.flaky(TWO)
        ran = mq.processes.run
        with mock.patch.object(mq.processes, "run", lambda command, **options:
                               1 if command[-1] == ONE else ran(command, **options)):
            name, confirmed = self.attempt(failed_log(ONE, TWO), entries=2)
        self.assertEqual((name, list(confirmed["tests"]), [flake["test"] for flake in confirmed["flakes"]]),
                         ("confirmed", [ONE], [TWO]))

    def test_a_flaky_test_that_an_entry_adds_sends_it_back(self):
        self.flaky(ONE)
        self.added = {ONE: ("tests/test_a.py", ["A", "test_one"])}
        name, (entry, why) = self.attempt(failed_log(ONE), entries=2)
        self.assertEqual((name, entry["id"]), ("named", "e0"))
        self.assertIn("failed the gate and then passed alone before failing alone on that commit", why)

    def test_an_added_test_names_its_entry_unless_an_old_one_flaked_beside_it(self):
        self.added = {ONE: ("tests/test_a.py", ["A", "test_one"])}
        with mock.patch.object(mq.Worker, "adder", lambda worker, *arguments: ("entry", "why")):
            self.assertEqual(self.attempt(failed_log(ONE)), ("named", ("entry", "why")))
            self.assertEqual(self.attempt(failed_log(ONE, TWO), entries=2), ("bisect", None))

    def test_a_refusal_is_read_and_not_rerun(self):
        name, refusal = self.attempt(REFUSED + "\n", entries=2)
        self.assertEqual((name, refusal[:2]), ("refused", ("gate", REFUSED)))

    def test_a_gate_whose_tests_passed_gives_no_verdict_names_an_entry_or_holds(self):
        name, voided = self.attempt(PASSED_LOG)
        self.assertEqual((name, voided[1]), ("voided", False))
        name, voided = self.attempt(f"{SHORT}\n{PASSED_LOG}", entries=2)
        self.assertEqual((name, voided[1]), ("voided", True))
        self.assertIn("no entry of the batch's 2 removes tests", voided[0])
        self.count_removers = {"e1": "2 test definitions"}
        name, (entry, why) = self.attempt(f"{SHORT}\n{PASSED_LOG}", entries=2)
        self.assertEqual((name, entry["id"]), ("named", "e1"))
        self.assertIn("only e1 removes tests", why)

    def test_logs_that_name_nothing_to_rerun_bisect(self):
        many = [f"test_a.A.test_{number}" for number in range(mq.RERUN_MOST + 1)]
        for log in ("nothing\n", failed_log(*many),
                    "queuekeeper unittest: 3 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: UNMEASURED: x\n"):
            with self.subTest(log=log[:40]): self.assertEqual(self.attempt(log), ("bisect", None))

    def test_a_changed_tree_bisects_and_an_isolated_lane_regates_once_for_its_entries(self):
        self.assertEqual(self.attempt(failed_log(ONE), altered="changed"), ("bisect", None))
        self.isolated = True
        # Each round gives the same entries another commit, and a half of them is a batch of its own.
        self.assertEqual([self.attempt("x\n", entries, head=head)[0]
                          for entries, head in ((2, "h1"), (2, "h2"), (3, "h3"), (1, "h4"), (1, "h5"))],
                         ["regate", "bisect", "bisect", "regate", "bisect"])

    def test_a_gate_cut_short_by_fail_fast_regates_once_and_then_bisects(self):
        log = failed_log(ONE, stopped=True)
        self.assertEqual([self.attempt(log, 2, head=head)[0] for head in ("h1", "h2")], ["regate", "bisect"])
        self.assertEqual(self.attempt(failed_log(ONE), 1, head="h3", cut=["other"])[0], "regate")

    def test_reruns_stop_when_an_entry_leaves_or_the_mac_does_not_settle(self):
        self.busy = "the Mac stayed busy"
        self.assertEqual(self.attempt(failed_log(ONE)), ("bisect", None))
        self.gone = ["e0"]
        self.assertEqual(self.attempt(failed_log(ONE)), ("withdrawn", None))
        self.assertEqual(self.worker.withdrawn, ["e0"])

    def test_blame_reads_only_the_evidence_it_is_handed(self):
        added = {ONE: ("tests/test_a.py", ["A", "test_one"])}
        self.added = added
        with mock.patch.object(mq.Worker, "adder", lambda worker, *arguments: ("entry", "why")):
            self.attempt(failed_log(ONE))
        named = self.found
        self.added = {}
        self.attempt(failed_log(ONE))
        landing = self.found
        self.assertEqual(self.worker.blame(self.entries(1), named), (("entry", "why", {}), None))
        self.assertEqual(self.worker.blame(self.entries(1), landing), (None, None))
        # Asking again gives the same answer: nothing was consumed.
        self.assertEqual(self.worker.blame(self.entries(1), named), (("entry", "why", {}), None))

    def test_successive_attempts_carry_no_evidence_over(self):
        self.exits = {ONE: 1}
        self.assertEqual(self.attempt(failed_log(ONE, TWO), entries=2)[0], "confirmed")
        self.exits = {}
        self.assertEqual(self.attempt(REFUSED + "\n", entries=2)[0], "refused")
        self.assertFalse(self.worker_repeated() or self.worker_passed_alone())
        self.assertEqual(self.attempt(PASSED_LOG)[0], "voided")
        self.assertEqual(self.attempt(failed_log(TWO), entries=2)[0], "land")
        self.assertFalse(self.worker_repeated())

    def newer_half(self, found, unstarted=lambda *arguments: None):
        """A bisect's newer half of two entries whose gate failed, its rerun finding found."""
        beside = mq.Beside(self.worker)
        beside.newer, beside.result, beside.tip = self.entries(2), (1, self.home / "gate.log"), "head"
        for target, name, value in ((mq.Worker, "slept_split", lambda *arguments: False),
                                    (mq.Beside, "unstarted", unstarted),
                                    (mq.Beside, "rerun", lambda *arguments: found)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return beside

    def test_a_newer_half_queues_again_without_blame_when_its_rerun_says_to(self):
        for name in (mq.failure_evidence.WITHDRAWN, mq.failure_evidence.REGATE):
            with self.subTest(outcome=name):
                beside = self.newer_half(mq.Evidence(name))
                with mock.patch.object(mq.Beside, "blame", side_effect=AssertionError("blamed")):
                    beside.weigh({}, "base", older_landed=False)
                self.assertEqual(beside.outcome, mq.QUEUED)
                self.queue.mark.assert_called_with(beside.newer, mq.QUEUED)

    def test_a_newer_half_asked_twice_whether_its_lane_started_keeps_its_first_look(self):
        answers = iter(["it could not start", None])
        beside = self.newer_half(mq.Evidence(mq.failure_evidence.LAND, flakes=[]), lambda *arguments: next(answers))
        self.assertIsNone(beside.counted({}, "base"))
        beside.weigh({}, "base", older_landed=False)
        self.assertEqual(beside.outcome, mq.BISECT)

    def test_a_probe_whose_rerun_sees_an_entry_leave_is_unsettled(self):
        probe = mq.Probe(self.worker)
        with mock.patch.object(mq.Probe, "rerun", lambda *arguments: mq.Evidence(mq.failure_evidence.WITHDRAWN)):
            with self.assertRaises(mq.Unsettled):
                probe.confirm({}, self.entries(2), "base", "head", self.home / "gate.log", "round")

    def test_a_probe_whose_first_lane_flakes_is_judged_by_the_lanes_after_it(self):
        landing = mq.Evidence(mq.failure_evidence.LAND, flakes=[], passed_alone=True)
        for status, second, verdict in ((0, None, None), (1, mq.Evidence(repeated=True), True),
                                        (mq.lane_results.UNMEASURED, None, mq.Unsettled)):
            with self.subTest(status=status):
                probe = mq.Probe(self.worker)
                probe.failed_lane, probe.unrun, looks = "first", ["second"], iter([landing, second])
                def gate(lanes, round_name, **options):
                    probe.unrun, probe.failed_lane = [], "second"
                    return status, self.home / "second.log"
                with mock.patch.object(probe, "gate", gate), \
                        mock.patch.object(probe, "rerun", lambda *arguments: next(looks)):
                    arguments = {}, self.entries(2), "base", "head", self.home / "first.log", "round"
                    if verdict is mq.Unsettled:
                        with self.assertRaises(mq.Unsettled) as raised: probe.confirm(*arguments)
                        self.assertEqual(raised.exception.result, status)
                    else:
                        log = self.home / ("second.log" if status else "first.log")
                        self.assertEqual(probe.confirm(*arguments), (verdict, log))

    def test_a_declared_lane_cut_short_regates_once_and_then_bisects(self):
        (self.home / "junit.xml").write_text(
            "<testsuite><testcase classname='a.B' name='one'><failure/></testcase></testsuite>")
        (self.home / "gate.log").write_text("x\n")
        worker = self.worker
        worker.failed_lane, worker.altered_files = "gate", None
        worker.group_failed, worker.group_cut, worker.failed_results = [], ["other"], self.home
        config = {"lanes": {"gate": {"command": ["make"], "failedTests": {
            "results": "junit.xml", "rerun": ["t", "{test}"], "paths": ["src/"]}}}}
        found = [worker.rerun(config, self.entries(1), "base", "head", self.home / "gate.log", "round").outcome
                 for _ in range(2)]
        self.assertEqual(found, ["regate", "bisect"])

    def test_a_newer_halfs_refusal_repeats_only_one_the_older_half_has_now(self):
        self.attempt(REFUSED + "\n")
        older, unblamed = self.found, {"key": mq.refusal_key(REFUSED), "line": REFUSED}
        beside = mq.Beside(self.worker)
        with mock.patch.object(mq.Worker, "refused_again") as refused_again:
            # An older half that passed has no evidence, whatever an earlier attempt of it was refused for.
            self.assertFalse(beside.repeats(self.home / "gate.log", unblamed, None))
            self.assertTrue(beside.repeats(self.home / "gate.log", unblamed, older))
        refused_again.assert_called_once()

    # The adapter below reads the attempt's evidence; only it changed when the evidence moved off the worker.
    def worker_repeated(self): return self.found.repeated

    def worker_passed_alone(self): return self.found.passed_alone


def outcome(found):
    value = {"withdrawn": None, "bisect": None, "regate": None, "land": found.flakes,
             "voided": (found.cause, found.at_once), "named": found.named, "refused": found.refusal,
             "confirmed": found.confirmed}[found.outcome]
    return found.outcome, value


if __name__ == "__main__":
    unittest.main()
