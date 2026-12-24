"""RemoteCheckoutTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Another Mac's checkout
slots: which a run takes, waits for, stops in or leaves alone."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import offload_host, remote, resources
from queuekeeper_mobile import devices
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, git, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteCheckoutTests(RemoteCase):
    """Another Mac's checkout slots: which a run takes, waits for, stops in or leaves alone."""

    @patch.object(remote, "CHECKOUTS", 2)
    def test_a_checkout_a_run_left_changed_is_kept_and_passed_over(self):
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        (self.checkout(0) / "stray.txt").write_text("left by a run\n")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0)
        self.assertIn("passing over", error)
        self.assertTrue((self.checkout(0) / "stray.txt").exists())
        self.assertEqual(git(self.checkout(1), "rev-parse", "HEAD"), self.commit)
        (self.checkout(1) / "stray.txt").write_text("left by a run\n")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("inspect and remove them", error)

    @patch.object(remote, "CHECKOUTS", 3)
    def test_a_run_takes_the_free_slot_whose_last_tree_is_nearest_its_commit(self):
        """A slot whose builds last ran on another tree rebuilds what differs, 400 to 700 s on another Mac
        (#183), so a run takes the free slot whose checkout last held the tree nearest its commit's."""
        results = self.project / ".build/queuekeeper/remote/check"
        slot = lambda: json.loads((results / "source.json").read_text())["result"]["slot"]
        run = lambda: self.qk("remote", "run", "check")
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: no checkout yet, so its builds are cold", error)
        first = self.commit
        # Slot 1 at a commit two files from the first, while a stray file keeps slot 0 out of the way.
        (self.checkout(0) / "stray.txt").write_text("left by a run\n")
        (self.project / "one.txt").write_text("one\n")
        (self.project / "two.txt").write_text("two\n")
        second = commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 1), output + error)
        (self.checkout(0) / "stray.txt").unlink()
        self.assertEqual([git(self.checkout(index), "rev-parse", "HEAD") for index in (0, 1)], [first, second])
        # The second commit's tree is slot 1's, so it goes there, not to slot 0 first in index order.
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 1), output + error)
        self.assertIn("slot 1: its last tree is the commit's, so its builds are warm", error)
        # Nearness is the tree's, not ancestry's: a later commit with the first's tree goes to slot 0.
        for name in ("one.txt", "two.txt"): (self.project / name).unlink()
        commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: its last tree is the commit's, so its builds are warm", error)
        # One file from slot 0's tree and three from slot 1's: the nearer one, and the log counts what differs.
        (self.project / "three.txt").write_text("three\n")
        commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: 1 file differs from its last tree", error)
        # A busy nearest slot leaves the next nearest: slot 1, three files away, before slot 2, which has none.
        lock = os.open(self.checkout(0).parents[1] / "0.lock", os.O_RDWR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.project / "four.txt").write_text("four\n")
            commit_all(self.project)
            status, output, error = run()
        finally:
            os.close(lock)
        self.assertEqual((status, slot()), (0, 1), output + error)
        self.assertIn("slot 1: 4 files differ from its last tree", error)

    @without_toolkit
    def test_slots_are_ordered_by_the_files_that_differ_and_then_by_index(self):
        base = Path(self.temp.name) / "slots"
        repository = base / "repository"
        repository.mkdir(parents=True)
        git(repository, "init", "-q")
        (repository / "a.txt").write_text("a\n")
        first = commit_all(repository)
        (repository / "b.txt").write_text("b\n")
        second = commit_all(repository)
        for index, commit in [(0, first), (1, second), (2, first)]:
            git(repository, "worktree", "add", "-q", "--detach", str(base / str(index) / "example"), commit)
        self.assertEqual(offload_host.nearest(base, 4, "example", second), ([1, 0, 2, 3], {0: 1, 1: 0, 2: 1, 3: None}))
        self.assertEqual(offload_host.nearest(base, 4, "example", first)[0], [0, 2, 1, 3])
        # The negative controls: without a commit, or with one no slot can compare, index order.
        self.assertEqual(offload_host.nearest(base, 4, "example", None), ([0, 1, 2, 3], dict.fromkeys(range(4))))
        self.assertEqual(offload_host.nearest(base, 4, "example", "0" * 40)[0], [0, 1, 2, 3])
        self.assertEqual(offload_host.nearness(None, base / "0" / "example"),
                         "its last tree could not be compared with the commit's")

    @without_toolkit
    def test_a_decline_says_which_checkouts_are_passed_over_and_what_a_run_changed_in_them(self):
        # As on worker (vocaro/queuekeeper#44): two checkouts a run left with a changed sample.epub, two busy.
        base = Path(self.temp.name) / "slots"
        repository = base / "repository"
        (repository / "Resources").mkdir(parents=True)
        git(repository, "init", "-q")
        (repository / "Resources/sample.epub").write_text("epub\n")
        commit = commit_all(repository)
        for index in range(4):
            git(repository, "worktree", "add", "-q", "--detach", str(base / str(index) / "example"), commit)
        locks = [os.open(base / f"{index}.lock", os.O_RDWR | os.O_CREAT, 0o644) for index in (2, 3)]
        try:
            for lock in locks: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(offload_host, "say"):
                # The positive control: while they are clean, the two free checkouts are claimed, each by a run
                # that leaves it changed.
                for index in (0, 1):
                    claimed, lock = offload_host.claim(base, 4, "example", wait=False)
                    os.close(lock)
                    self.assertEqual(claimed, index)
                    (base / str(index) / "example/Resources/sample.epub").write_text("rewritten by a run\n")
                with self.assertRaises(offload_host.Refusal) as caught:
                    offload_host.claim(base, 4, "example", wait=False)
        finally:
            for lock in locks: os.close(lock)
        self.assertTrue(caught.exception.busy)
        self.assertEqual(str(caught.exception), "2 of 4 checkouts of example are in use and 2 are passed over, "
                                                "changed by a run (sample.epub)")
        self.assertEqual(offload_host.unusable(4, "example", 3, [["a.txt", "b.txt"], ["b.txt", "c", "d"]]),
                         "3 of 4 checkouts of example are in use and 2 are passed over, changed by a run "
                         "(a.txt, b.txt, c and 1 more)")
        self.assertEqual(offload_host.changed_files(' M Resources/sample.epub\n?? scripts/__pycache__/\n'
                                                    'R  old.txt -> new/name.txt\n?? "with space.txt"\n'),
                         ["sample.epub", "__pycache__", "name.txt", "with space.txt"])

    @without_toolkit
    def test_a_held_coordination_lock_passes_no_free_checkout_over(self):
        # Admission takes its queue's coordination lock for a moment at every poll, and a checkout is claimed under
        # it. A claim that found it held read the checkout as in use and went on to the next, so that a warm
        # checkout was passed over for a cold one, or offered work was declined with every checkout free
        # (vocaro/queuekeeper#651). Here the lock is let go as soon as the claim has found it held, so often.
        base = Path(self.temp.name) / "slots"
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        flock = fcntl.flock
        for held in (1, 2 * offload_host.CHECKOUTS):
            with self.subTest(held=held):
                bridge = os.open(directory / "coordination.lock", os.O_RDWR | os.O_CREAT, 0o644)
                refused = []
                def observed(descriptor, operation):
                    try: return flock(descriptor, operation)
                    except BlockingIOError:
                        refused.append(descriptor)
                        if len(refused) == held: flock(bridge, fcntl.LOCK_UN)
                        raise
                try:
                    flock(bridge, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with patch.object(offload_host.fcntl, "flock", observed), patch.object(offload_host, "say"):
                        claimed, lock = offload_host.claim(base, offload_host.CHECKOUTS, "example", wait=False)
                    os.close(lock)
                finally: os.close(bridge)
                self.assertEqual((claimed, len(refused)), (0, held))
        # A lock that stays held ends the claim as busy, naming it rather than a checkout.
        bridge = os.open(directory / "coordination.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            flock(bridge, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(offload_host, "COORDINATION_SECONDS", 0.1), patch.object(offload_host, "say"), \
                    self.assertRaises(offload_host.Refusal) as caught:
                offload_host.claim(base, offload_host.CHECKOUTS, "example", wait=False)
        finally: os.close(bridge)
        self.assertTrue(caught.exception.busy)
        self.assertEqual(str(caught.exception), "the heavy-work queue's coordination lock stayed held, so no checkout "
                                                "of example could be claimed")

    def test_a_named_free_slot_is_taken_over_a_nearer_one_and_the_receipt_says_so(self):
        # Slot 0 holds the commit's own tree, so with no option a run takes it again.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "2")
        self.assertEqual(status, 0, output + error)
        receipt = self.slot_receipt()
        self.assertEqual(receipt["result"]["slot"], 2)
        named = receipt["checkoutSlot"]
        self.assertEqual((named["requested"], named["assigned"], named["path"]), (2, 2, str(self.checkout(2))))
        self.assertIsInstance(named["waitSeconds"], float)
        self.assertEqual(named["waitSeconds"], receipt["result"]["phases"]["claim"])
        self.assertIn(f"checkout slot 2, as requested, at {self.checkout(2)}", error)
        self.assertIn("slot 2: no checkout yet", error)
        # qk remote admit takes the option too, and runs its command there.
        command = [sys.executable, "-c", "import os; print('in', os.getcwd())"]
        status, output, error = self.qk("remote", "admit", "--checkout-slot", "3", "--", *command)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt("admit")["checkoutSlot"]["assigned"], 3)
        self.assertIn(f"in {self.checkout(3).resolve()}", output)
        # The negative control: with no option, the nearest free slot, and a receipt with nothing of a request.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = self.slot_receipt()
        self.assertEqual(receipt["result"]["slot"], 0)
        self.assertNotIn("checkoutSlot", receipt)
        self.assertNotIn("as requested", error)

    def test_a_named_busy_slot_is_waited_for_with_another_free_and_taken_once_released(self):
        release = self.hold_slot(1)
        process, log = self.slot_dispatcher("remote", "run", "check", "--checkout-slot", "1")
        said = "checkout slot 1 of example is in use, held by PID 4242, started Sat Nov 7 00:00:00 2026"
        self.await_condition(process, log, lambda: said in log.read_text())
        # Another slot is free the whole while, and is not taken: nothing is placed in any of them.
        self.assertIsNone(process.poll(), log.read_text())
        for slot in range(remote.CHECKOUTS):
            self.assertFalse(self.checkout(slot).exists(), slot)
        # Waiting holds no heavy-work slot of another Mac's. A process listing that a loaded Mac makes slow is logged
        # in the same folder (offload_host.log_slow_listing), which is a record, not a slot (vocaro/queuekeeper#303), and
        # so are the CPU samples that its readings keep there (offload_host.cpu_busy). The coordination
        # lock serializes checkout claims with maintenance and is not a heavy-work slot either.
        slots = Path(os.environ["FAKE_SLOTS"])
        logs = {offload_host.SLOW_LISTING_LOG, offload_host.PREVIOUS_SLOW_LISTING_LOG, offload_host.CPU_SAMPLES,
                "coordination.lock"}
        self.assertEqual(sorted(path.name for path in slots.glob("*") if path.name not in logs)
                         if slots.exists() else [], [])
        release()
        self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
        named = self.slot_receipt()["checkoutSlot"]
        self.assertEqual((named["requested"], named["assigned"]), (1, 1))
        self.assertGreater(named["waitSeconds"], 0)
        self.assertTrue((self.checkout(1) / ".build/provisioned").exists())
        self.assertFalse(self.checkout(0).exists())

    def test_a_wait_for_a_named_slot_that_runs_out_is_busy_and_runs_nothing(self):
        self.hold_slot(1)
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", "1")
        self.assertEqual(status, resources.BUSY, output + error)
        said = " ".join(error.split())
        self.assertIn("queuekeeper: check not run on fake: fake did not take it: checkout slot 1 of example did not "
                      "come free in 1s, held by PID 4242", said)
        self.assertFalse(self.checkout(0).exists())
        self.assertFalse(self.checkout(1).exists())
        # Nor does it take the foreground to wait for the checkout: another Mac's record is never touched.
        status, output, error = self.qk("remote", "admit", "--foreground", "--checkout-slot", "1", "--checkout-wait",
                                         "0", "--", sys.executable, "-c", "pass")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: the command not run on fake:", error)
        self.assertFalse(self.record_there.exists())
        # The negative control: with no option the same held slot is passed over for a free one, at once.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)

    def test_a_slot_that_does_not_exist_is_refused_before_anything_is_sent(self):
        for value in ("4", "99", "-1", "1.5", "two", "", "٢"):
            with self.subTest(value=value):
                status, output, error = self.qk("remote", "run", "check", "--checkout-slot", value)
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"--checkout-slot {value} names no checkout: another Mac keeps slots 0 to 3", error)
        for wait in ("-1", "nan", "inf"):
            with self.subTest(wait=wait):
                status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", wait)
                self.assertEqual(status, 2, output + error)
                self.assertIn("--checkout-wait needs a number of seconds", error)
        status, output, error = self.qk("remote", "run", "check", "--checkout-wait", "5")
        self.assertEqual(status, 2, output + error)
        self.assertIn("add --checkout-slot", error)
        # The range is the pool's.
        with patch.object(remote, "CHECKOUTS", 2):
            status, output, error = self.qk("remote", "admit", "--checkout-slot", "2", "--", "true")
        self.assertEqual(status, 2, output + error)
        self.assertIn("slots 0 to 1", error)
        self.assertNotIn("remote: sending", error)
        self.assertFalse((self.home / remote.ROOT).exists())
        # The positive control: the top of the range is a slot.
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "3")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 3)

    def test_a_named_slot_with_changes_is_refused_and_no_other_stands_in(self):
        self.assertEqual(self.qk("remote", "run", "check", "--checkout-slot", "1")[0], 0)
        left = self.checkout(1) / "left.txt"
        left.write_text("a run left this\n")
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", "600")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"checkout slot 1 of example, {self.checkout(1)}, has changes a run left:", error)
        self.assertIn("?? left.txt", error)
        self.assertIn(f"worktree remove --force {self.checkout(1)}", error)
        self.assertNotIn("not run on another Mac", error)
        self.assertTrue(left.exists())
        self.assertFalse(self.checkout(0).exists())
        # The negative control: with no option a checkout with changes is passed over, and a run goes to another.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"passing over {self.checkout(1)}", error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)

    def test_automatic_checkout_selection_retries_past_a_dirty_checkout(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)
        left = self.checkout(0) / "left.txt"
        left.write_text("a run left this\n")
        release = self.hold_slot(1)
        for slot in range(2, remote.CHECKOUTS):
            self.hold_slot(slot)

        process, log = self.slot_dispatcher("remote", "run", "check")
        # The checkout a run left changed is passed over, not busy, and the wait says so (vocaro/queuekeeper#44).
        waiting = (f"{remote.CHECKOUTS - 1} of {remote.CHECKOUTS} checkouts of example are in use and 1 is passed "
                   "over, changed by a run (left.txt)")
        self.await_condition(process, log, lambda: waiting in log.read_text())
        release()
        self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
        self.assertEqual(self.slot_receipt()["result"]["slot"], 1)
        self.assertEqual(log.read_text().count(f"passing over {self.checkout(0)}"), 1)
        self.assertEqual(left.read_text(), "a run left this\n")

    def test_two_requests_for_one_slot_run_there_in_turn(self):
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        # Fails if the other request's run is in the checkout, and holds it until the test says so.
        project["lanes"]["turn"] = {"resource": "self", "command": [sys.executable, "-c", (
            "import os, pathlib, time\n"
            "held = os.open('.build/turn.running', os.O_CREAT | os.O_EXCL)\n"
            "go = pathlib.Path('.build/turn.go')\n"
            f"deadline = time.monotonic() + {stretched(120)}\n"
            "while not go.exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
            "os.close(held); os.unlink('.build/turn.running'); print('Ran 1 tests')\n")]}
        settings.write_text(json.dumps(project))
        commit_all(self.project)
        running = self.checkout(1) / ".build/turn.running"
        first, first_log = self.slot_dispatcher("remote", "run", "turn", "--checkout-slot", "1")
        self.await_condition(first, first_log, running.exists)
        second, second_log = self.slot_dispatcher("remote", "run", "turn", "--checkout-slot", "1")
        self.await_condition(second, second_log, lambda: "checkout slot 1 of example is in use, held by PID"
                             in second_log.read_text())
        self.assertIsNone(second.poll(), second_log.read_text())
        self.assertFalse(self.checkout(0).exists())
        (self.checkout(1) / ".build/turn.go").touch()
        self.assertEqual(first.wait(stretched(120)), 0, first_log.read_text())
        self.assertEqual(second.wait(stretched(120)), 0, second_log.read_text())
        for log in (first_log, second_log):
            self.assertIn(f"checkout slot 1, as requested, at {self.checkout(1)}", log.read_text())
        self.assertFalse(self.checkout(2).exists())

    def test_a_stop_while_waiting_for_a_named_slot_ends_the_wait_and_runs_nothing(self):
        self.hold_slot(1)
        process, log = self.slot_dispatcher("remote", "run", "check", "--checkout-slot", "1")
        self.await_condition(process, log, lambda: "checkout slot 1 of example is in use" in log.read_text())
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(stretched(60)), -signal.SIGTERM, log.read_text())
        self.assertIn("asking fake to stop the run", log.read_text())
        receipt = self.slot_receipt()
        self.assertTrue(receipt["result"]["stopped"])
        self.assertIsNone(receipt["result"]["exitStatus"])
        self.assertEqual((receipt["checkoutSlot"]["requested"], receipt["checkoutSlot"]["assigned"]), (1, None))
        self.assertFalse(self.checkout(1).exists())
        self.assertFalse(self.checkout(0).exists())

    def test_a_foreground_dispatch_can_be_canceled_while_waiting_without_touching_the_holder(self):
        waiter = Path(self.temp.name) / "foreground-waiter.pid"
        record = self.stand_in_foreground(waiter)
        marker = self.checkout(1) / ".build/foreground-command-started"
        command = [sys.executable, "-c", "from pathlib import Path; "
                   "Path('.build/foreground-command-started').touch()"]
        # Cancellation is the regression. The same dispatch subsequently taking the released lease
        # is the independent positive control; neither uses the real foreground on any Mac.
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                old = record.entry(devices.FOREGROUND) or {}
                held = record.reserve(devices.FOREGROUND, owner="other foreground run",
                                      revision=old.get("revision", 0), purpose="fixture holder",
                                      release_by=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
                process, log = self.slot_dispatcher("remote", "admit", "--foreground", "--checkout-slot", "1",
                                                    "--", *command)
                self.await_condition(process, log, lambda: f"waiting for {offload_host.mac_name()}'s foreground, held by "
                                     "other foreground run" in log.read_text())
                waiter_pid = int(waiter.read_text())
                self.assertEqual(record.entry(devices.FOREGROUND), held)
                self.assertFalse(marker.exists())
                self.assertFalse(Path(os.environ["FAKE_GATE"] + ".warm-push-guard").exists())
                if cancel:
                    process.send_signal(signal.SIGTERM)
                    self.assertEqual(process.wait(stretched(60)), -signal.SIGTERM, log.read_text())
                    self.assertIn("asking fake to stop the run", log.read_text())
                    self.assertTrue(self.slot_receipt("admit")["result"]["stopped"])
                    self.assertEqual(record.entry(devices.FOREGROUND), held)
                    self.assertFalse(marker.exists())
                else:
                    record.release(devices.FOREGROUND, owner="other foreground run", revision=held["revision"],
                                   outcome="fixture done", restoration="fixture checked", frontmost="restored")
                    self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
                    self.assertTrue(marker.exists())
                    self.assertEqual(record.entry(devices.FOREGROUND)["state"], "released")
                with self.assertRaises(ProcessLookupError): os.kill(waiter_pid, 0)
                # The canceled waiter and the completed control both release their checkout.
                lock = os.open(self.checkout(1).parents[1] / "1.lock", os.O_RDWR)
                try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally: os.close(lock)
                if cancel:
                    record.release(devices.FOREGROUND, owner="other foreground run", revision=held["revision"],
                                   outcome="fixture done", restoration="fixture checked", frontmost="restored")

    @patch.object(remote, "CHECKOUTS", 2)
    def test_work_on_the_farm_mac_leaves_no_bytecode_in_its_checkout(self):
        # The project's .gitignore names no __pycache__, as many projects' do not.
        (self.project / "scripts").mkdir()
        (self.project / "scripts/helper.py").write_text("NAME = 'helper'\n")
        commit_all(self.project)
        command = json.loads((self.project / "queuekeeper.json").read_text())["lanes"]["imports"]["command"]
        results = lambda name: self.project / ".build/queuekeeper/remote" / name
        slot = lambda name: json.loads((results(name) / "source.json").read_text())["result"]["slot"]
        # A lane's output is in its log, and a command's in its output.
        for operation, name, said in [(["run", "imports"], "imports", "run.log"),
                                      (["admit", "--", *command], "admit", "output.log")]:
            with self.subTest(operation):
                status, output, error = self.qk("remote", *operation)
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"bytecode aside in {self.home / offload_host.BYTECODE_CACHE}",
                              (results(name) / said).read_text())
                self.assertNotIn("passing over", output)
                self.assertEqual(slot(name), 0)
                self.assertFalse((self.checkout(0) / "scripts/__pycache__").exists())
                self.assertEqual(git(self.checkout(0), "status", "--porcelain", "--untracked-files=all"), "")
        # The negative control: another Mac that lets the work's Python write bytecode leaves it in the
        # checkout, and the next run passes that checkout over.
        sent = Path(self.temp.name) / "offload_host.py"
        text = Path(offload_host.__file__).read_text()
        sent.write_text(text.replace('environment.setdefault("PYTHONPYCACHEPREFIX", ', 'environment.setdefault("UNUSED", ', 1))
        self.assertNotEqual(sent.read_text(), text)
        with patch.object(remote.offload_host, "__file__", str(sent)):
            status, output, error = self.qk("remote", "run", "imports")
        self.assertEqual(status, 0, output + error)
        self.assertIn("bytecode on", (results("imports") / "run.log").read_text())
        self.assertTrue(list((self.checkout(0) / "scripts/__pycache__").glob("helper.*.pyc")))
        status, output, error = self.qk("remote", "run", "imports")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"passing over {self.checkout(0)}, which a run left with changes:", error)
        self.assertIn("?? scripts/__pycache__/", error)
        self.assertEqual(slot("imports"), 1)


if __name__ == "__main__":
    unittest.main()
