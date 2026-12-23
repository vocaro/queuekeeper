"""RemoteWithdrawalTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Withdrawing a
dispatch's request from another Mac's admission queue."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import farm, lane_results, offload_host, remote, resources
from queuekeeper_mobile import devices
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.remote_farm import RemoteCase, BANNER, DROPPER, PHONE, Watches, commit_all, free_wait

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteWithdrawalTests(RemoteCase):
    """Withdrawing a dispatch's request from another Mac's admission queue."""

    @contextlib.contextmanager
    def dispatched_admit(self, *command, leased=False):
        """`qk remote admit -- COMMAND` from a dispatcher process of its own, in this test's session, with the project's
        provision lane left out so that only the command asks the other Mac for admission, and its dispatch id once
        the dispatcher has recorded it. The dispatcher is stopped, and the run it sent, at the block's end."""
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        settings.write_text(json.dumps(project))
        log = Path(self.temp.name) / "withdraw-dispatch.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "admit", "--timeout", "120",
                                           *(["--device", "iPhone", "--device-owner", "session-a"] if leased else []),
                                           "--", *command],
                                          stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + stretched(120)
            while not self.dispatch_records_here() and dispatcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(self.dispatch_records_here()), 1, log.read_text())
            yield dispatcher, self.dispatch_records_here()[0].stem, log
        finally:
            if dispatcher.poll() is None: dispatcher.terminate()
            try: dispatcher.wait(timeout=stretched(120))
            except subprocess.TimeoutExpired:
                dispatcher.kill()
                dispatcher.wait()

    def dispatch_records_here(self):
        directory = remote.dispatch_records()
        return sorted(directory.glob("*.json")) if directory.exists() else []

    def wait_for(self, condition, what):
        deadline = time.monotonic() + stretched(120)
        while not condition() and time.monotonic() < deadline: time.sleep(0.1)
        self.assertTrue(condition(), what)

    def test_a_dispatch_s_request_waiting_in_another_macs_queue_is_withdrawn_by_its_dispatch_id(self):
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            self.assertIn(f"qk admissions withdraw {journal}", log.read_text())
            # Someone else's: refused, and nothing changes there.
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("is not owned by this session", output)
            # Another Mac that cannot be reached: said, and nothing changes here.
            with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("fake could not be asked", output)
            self.assertIn("Nothing was changed here", output)
            self.assertEqual(len(self.dispatch_records_here()), 1)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual(len(self.waiting_there()), 1)
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("Withdrawn: fake ended the request", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.wait_for(lambda: not self.waiting_there(), "the request still waits there")

    def test_pausing_the_mac_takes_a_waiting_dispatch_out_of_its_queue_and_nothing_runs(self):
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, _journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            farm.pause("fake", "going away")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("not run: fake is paused (going away", log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.wait_for(lambda: not self.waiting_there(), "the request still waits there")

    def test_pausing_the_mac_leaves_a_dispatch_that_already_runs_there_alone(self):
        marker = Path(self.temp.name) / "running"
        command = (f"import pathlib, time; pathlib.Path({str(marker)!r}).touch(); time.sleep({remote.PAUSE_LOOK * 2}); "
                   "print('work ran')")
        with self.dispatched_admit(sys.executable, "-c", command) as (dispatcher, _journal, log):
            self.wait_for(marker.exists, "the command never started")
            farm.pause("fake", "going away")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
            self.assertIn("work ran", log.read_text())

    def test_a_leased_dispatch_can_be_withdrawn_and_its_receipt_recovered_without_a_journal(self):
        self.hold()
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')", leased=True) as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the leased request never waited there")
            control = self.home / remote.ROOT / offload_host.DISPATCH_CONTROLS / journal
            self.assertTrue(control.is_dir())
            self.assertEqual((control / offload_host.FRAMES).stat().st_size, 0)
            self.assertEqual(self.journals(), [])
            self.assertIn(f"qk admissions withdraw {journal}", log.read_text())
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            connect = remote.ssh
            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")
            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.assertFalse(control.exists())
            self.assertEqual(self.journals(), [])
            self.assertEqual(self.dispatch_records_here(), [])
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("Withdrawn: fake ended the request", output)
            entry = devices.Record(self.record_here).entry("iPhone")
            self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
            self.assertFalse(devices.running(entry))
            self.assertEqual(entry["run"]["outcome"], "exit 75 (withdrawn)")

    def test_a_leased_dispatch_already_admitted_is_left_alone(self):
        self.hold()
        marker = Path(self.temp.name) / "admitted-lease.pid"
        command = (f"import os, pathlib, time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); "
                   "time.sleep(600)")
        pid = None
        with self.dispatched_admit(sys.executable, "-c", command, leased=True) as (dispatcher, journal, log):
            try:
                self.wait_for(lambda: marker.exists() and marker.read_text().strip().isdigit(), "the command never ran")
                pid = int(marker.read_text())
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"{journal} has already been admitted on fake. It was left alone.", output)
                os.kill(pid, 0)
                self.assertIsNone(dispatcher.poll())
            finally:
                self.reap(pid)

    def test_a_leased_dispatch_requires_durable_withdrawal_support_from_its_toolkit(self):
        self.hold()
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        old = text.replace('    parser.add_argument("--offer-withdrawal", action="store_true", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')", leased=True) as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the leased request never waited there")
            before = self.waiting_there()
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("--offer-withdrawal", output)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual([row["request"] for row in self.waiting_there()],
                             [row["request"] for row in before])

    def test_a_withdrawn_leased_dispatch_is_never_rerun_after_a_notification(self):
        self.hold()
        watches = Watches(BANNER)
        with patch.object(remote, "execute", side_effect=resources.Withdrawn("withdrawn")) as send:
            status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (resources.BUSY, 0), error)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(watches.devices, [PHONE])
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(entry["run"]["outcome"], "exit 75 (withdrawn)")
        self.assertFalse(devices.running(entry))

    def test_a_lost_withdrawal_reply_is_recovered_after_the_dispatcher_and_journal_end(self):
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            connect = remote.ssh

            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")

            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("withdrawal outcome there is unknown", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.assertEqual(self.dispatch_records_here(), [])
            self.assertFalse((self.home / remote.ROOT / offload_host.JOURNALS / journal).exists())
            # Recovery remains restricted to the original sending session, even after its dispatcher is gone.
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}), \
                    patch.object(remote, "ssh", side_effect=AssertionError("asked another Mac")):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            for _ in range(2):
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 0, output + error)
                self.assertIn("Withdrawn: fake ended the request", output)
            self.assertFalse(self.waiting_there())

    @contextlib.contextmanager
    def declining_lane(self, *flags, expect_journal=True, receiver_wait=3600):
        """Keep the receive-side if-free admission waiting until this test settles its offer."""
        free_wait(self.toolkit, receiver_wait, self.free_wait)
        commit_all(self.toolkit)
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        project["lanes"]["check"]["command"] = [sys.executable, "-c",
                                                 "print('withdrawal-test-work-ran'); print('Ran 2 tests')"]
        settings.write_text(json.dumps(project))
        log = Path(self.temp.name) / "withdraw-offer.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen(self.quick_dispatcher("run", *flags, "check"),
                                          stdout=output, stderr=subprocess.STDOUT)
        try:
            if expect_journal: self.until_said(log, "withdraw ", dispatcher)
            self.wait_for(self.waiting_there, "the offer never waited there")
            record, = self.dispatch_records_here()
            yield dispatcher, record.stem, log
        finally:
            if dispatcher.poll() is None: dispatcher.terminate()
            try: dispatcher.wait(timeout=stretched(120))
            except subprocess.TimeoutExpired:
                dispatcher.kill()
                dispatcher.wait()

    def test_a_withdrawn_first_offer_does_not_run_here_or_offer_again(self):
        with self.busy_here(), self.busy_mac(kind="--whole-host"), self.declining_lane() as (dispatcher, journal, log):
            # A confirmed receiving-side withdrawal is terminal even if this command's reply is lost.
            connect = remote.ssh
            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")
            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("outcome there is unknown", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("no further offer or local admission", log.read_text())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())
            self.assertFalse(self.waiting_there())
            self.assertFalse((self.project / ".build/queuekeeper/check").exists())
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("without making another offer", output)

    def test_a_withdrawn_offer_recovers_its_receipt_when_all_dispatch_frames_are_lost(self):
        marker = Path(self.temp.name) / "drop-offer"
        with self.dropping(marker):
            drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                   "        pass")
            (self.tools / "drop.py").write_text(drop)
            with self.busy_here(), self.busy_mac(kind="--whole-host"), \
                    self.declining_lane(expect_journal=False) as (dispatcher, journal, log):
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
                self.assertIn("no further offer or local admission", log.read_text())
                self.assertNotIn("withdrawal-test-work-ran", log.read_text())
                self.assertFalse(self.waiting_there())

    def test_a_lost_offer_with_an_unresolved_withdrawal_cannot_fall_back(self):
        marker = Path(self.temp.name) / "drop-offer"
        with self.dropping(marker):
            drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                   "        pass")
            (self.tools / "drop.py").write_text(drop)
            with self.busy_here(), self.busy_mac(kind="--whole-host"), \
                    self.declining_lane(expect_journal=False) as (dispatcher, journal, log):
                # Publish an intent but lose the request itself, so the receiver has no binding receipt.
                with patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "lost")):
                    status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                marker.touch()
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), lane_results.UNMEASURED, log.read_text())
                self.assertIn("No result from fake", log.read_text())
                self.assertNotIn("trying the command on this Mac", log.read_text())
                self.assertNotIn("withdrawal-test-work-ran", log.read_text())
                self.wait_for(lambda: not self.waiting_there(), "the lost offer still waits")

    def test_a_confirmed_busy_decline_still_permits_fallback_after_an_unanswered_withdrawal(self):
        with self.busy_mac(kind="--whole-host"), contextlib.ExitStack() as local:
            local.enter_context(self.busy_here())
            with self.declining_lane(receiver_wait=10) as (dispatcher, journal, log):
                # The receiver never gets the withdrawal, and ultimately confirms an ordinary busy decline.
                with patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "lost")):
                    status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                local.close()
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
                self.assertIn("runs on this Mac", log.read_text())
                self.assertIn("withdrawal-test-work-ran", (self.project / ".build/queuekeeper/check/run.log").read_text())
                self.assertFalse(self.waiting_there())

    def test_a_farm_only_wait_can_be_withdrawn_by_its_sender_request_during_an_offer(self):
        with farm_fixture.only("fake", "second"), patch.dict(os.environ, {"FAKE_ALIASES": "second"}), \
                self.busy_mac(kind="--whole-host"), self.declining_lane("--offload-wait") as (dispatcher, journal, log):
            queue = Path(os.environ["HEAVY_SLOT_DIR"]) / resources.QUEUE
            waiter, = json.loads(queue.read_text())["waiters"]
            self.assertEqual(waiter["offerDispatch"], journal)
            observed = [item for item in offload_host.admissions_now()["waiters"] if item["request"] == waiter["request"]]
            self.assertTrue(observed[0]["withdrawable"])
            self.assertEqual(observed[0]["offerDispatch"], journal)
            self.assertFalse(waiter.get("withdrawRequested", False))
            request = waiter["request"]
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", request)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            status, output, error = self.qk("admissions", "withdraw", request)
            self.assertEqual(status, 0, output + error)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("no further offer or local admission", log.read_text())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())
            self.assertFalse(queue.exists())
            self.assertFalse(self.waiting_there())

    def test_a_declining_offer_on_an_older_toolkit_refuses_withdrawal_without_cancelling(self):
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        old = text.replace('    parser.add_argument("--offer-withdrawal", action="store_true", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_here(), self.busy_mac(kind="--whole-host"), self.declining_lane() as (dispatcher, journal, log):
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("--offer-withdrawal", output)
            self.assertIsNone(dispatcher.poll())
            self.assertTrue(self.waiting_there())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())

    def test_a_dispatch_s_older_toolkit_refuses_the_bound_withdrawal_without_stopping_the_run(self):
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        # The earlier receiving toolkit accepts --session-of but does not know --dispatch-id.
        old = text.replace('    parser.add_argument("--dispatch-id", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            before = self.waiting_there()
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("does not withdraw a dispatched run's request", output)
            self.assertIn("--dispatch-id", output)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual([row["request"] for row in self.waiting_there()],
                             [row["request"] for row in before])
            self.assertNotIn("work ran", log.read_text())

    def test_a_dispatch_s_request_already_admitted_there_is_reported_and_left_alone(self):
        marker = Path(self.temp.name) / "admitted.pid"
        command = ["import os, pathlib, time; "
                   f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep({stretched(60)})"]
        pid = None
        with self.dispatched_admit(sys.executable, "-c", *command) as (dispatcher, journal, log):
            try:
                self.wait_for(lambda: marker.exists() and marker.read_text().strip().isdigit(), "the command never ran")
                pid = int(marker.read_text())
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"{journal} has already been admitted on fake. It was left alone.", output)
                os.kill(pid, 0)
                self.assertIsNone(dispatcher.poll())
            finally:
                self.reap(pid)
        # A recorded attempt against admitted work has no acceptance receipt. An ended dispatcher does not
        # acquire one just because the original session asks again.
        status, output, error = self.qk("admissions", "withdraw", journal)
        self.assertEqual(status, 1, output + error)
        self.assertIn("no durable withdrawal receipt was found", output)

    def test_a_dispatch_id_this_mac_does_not_know_is_refused_without_asking_another_mac(self):
        with patch.object(remote, "ssh", side_effect=AssertionError("asked another Mac")):
            status, output, error = self.qk("admissions", "withdraw", "20260101T000000Z-1-abcdef01")
        self.assertEqual(status, 1, output + error)
        self.assertIn("is known. Nothing was changed.", output)


if __name__ == "__main__":
    unittest.main()
