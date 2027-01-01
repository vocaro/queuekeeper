"""RemoteWithdrawalTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Withdrawing a
dispatch's request from another Mac's admission queue."""
import contextlib
import fcntl
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import farm, lane_results, offload_host, remote, resources
from queuekeeper_mobile import devices
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.remote_farm import (RemoteCase, BANNER, DROPPER, PHONE, Watches, commit_all, free_wait,
                                      without_toolkit)

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteWithdrawalTests(RemoteCase):
    """Withdrawing a dispatch's request from another Mac's admission queue."""

    @contextlib.contextmanager
    def dispatched_admit(self, *command, leased=False, provision=None):
        """`qk remote admit -- COMMAND` from a dispatcher process of its own, in this test's session, with the project's
        provision lane left out, or as given, so that only the command asks the other Mac for admission, and its
        dispatch id once the dispatcher has recorded it. The dispatcher is stopped, and the run it sent, at the block's
        end."""
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        if provision is not None: project["lanes"]["provision"] = provision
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

    def left_to_run(self, leased=False):
        marker = Path(self.temp.name) / "running"
        command = (f"import pathlib, time; pathlib.Path({str(marker)!r}).touch(); time.sleep({remote.PAUSE_LOOK * 2}); "
                   "print('work ran')")
        with self.dispatched_admit(sys.executable, "-c", command, leased=leased) as (dispatcher, _journal, log):
            self.wait_for(marker.exists, "the command never started")
            farm.pause("fake", "going away")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
            self.assertIn("work ran", log.read_text())

    def test_pausing_the_mac_leaves_a_dispatch_that_already_runs_there_alone(self):
        self.left_to_run()

    def test_pausing_the_mac_leaves_a_leased_dispatch_that_already_runs_there_alone(self):
        self.hold()
        self.left_to_run(leased=True)

    def test_pausing_the_mac_takes_back_a_dispatch_whose_provision_lane_printed_something(self):
        # The provision lane asks for no admission, as the Mac is busy, and its output is not the work's.
        provision = {"command": [sys.executable, "-c", "print('provisioned here')"], "resource": "self"}
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')",
                                      provision=provision) as (dispatcher, _journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            farm.pause("fake", "going away")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("not run: fake is paused (going away", log.read_text())
            self.assertNotIn("work ran", log.read_text())

    def test_a_dispatch_whose_provision_lane_waits_is_paused_or_withdrawn_not_called_busy(self):
        provision = {"command": [sys.executable, "-c", "pass"]}
        for ends in ("pause", "withdraw"):
            with self.subTest(ends=ends), self.busy_mac(), \
                    self.dispatched_admit(sys.executable, "-c", "print('work ran')",
                                          provision=provision) as (dispatcher, journal, log):
                self.wait_for(self.waiting_there, "the provision lane never waited there")
                if ends == "pause": farm.pause("fake", "going away")
                else: self.assertEqual(self.qk("admissions", "withdraw", journal)[0], 0)
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
                self.assertIn("not run: fake is paused (going away" if ends == "pause" else
                              "withdrawn on fake while its provision lane waited; nothing ran", log.read_text())
                self.assertNotIn("did not take it", log.read_text())
                self.assertNotIn("work ran", log.read_text())
            farm.resume("fake")

    def test_a_mac_paused_while_the_commits_are_sent_has_the_work_taken_back(self):
        send = remote.send
        def paused_meanwhile(*arguments, **options):
            if not farm.resting(): farm.pause("fake", "going away")
            return send(*arguments, **options)
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        settings.write_text(json.dumps(project))
        with self.busy_mac(kind="--whole-host"), patch.object(remote, "PAUSE_LOOK", 0.2), \
                patch.object(remote, "send", side_effect=paused_meanwhile):
            status, output, error = self.qk("remote", "admit", "--timeout", str(stretched(60)), "--", sys.executable,
                                            "-c", "print('work ran')")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("not run: fake is paused (going away", error)
        self.assertNotIn("work ran", output)

    def test_pausing_the_mac_ends_a_waiting_leased_dispatch_whose_session_keeps_the_device(self):
        self.hold()
        # A queue's gate is no session that could withdraw the run by hand, and the pause ends its wait all the same.
        for environment in ({}, {remote.QUEUE_GATE: "1"}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment), \
                    self.busy_mac(kind="--whole-host"):
                command = [str(self.toolkit / "bin/qk"), "--project", str(self.project), "remote", "admit", "--timeout",
                           str(stretched(120)), "--device", "iPhone", "--device-owner", "session-a", "--",
                           sys.executable, "-c", "print('work ran')"]
                log = Path(self.temp.name) / "leased-pause.log"
                with log.open("w") as output:
                    dispatcher = subprocess.Popen([sys.executable, *command], stdout=output, stderr=subprocess.STDOUT)
                try:
                    self.wait_for(lambda: self.waiting_there() or dispatcher.poll() is not None,
                                  "the leased request never waited there")
                    self.assertTrue(devices.running(devices.Record(self.record_here).entry("iPhone")), log.read_text())
                    farm.pause("fake", "going away")
                    self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
                finally:
                    if dispatcher.poll() is None: dispatcher.terminate()
                    dispatcher.wait(timeout=stretched(120))
                    farm.resume("fake")
                self.assertIn("not run: fake is paused (going away", log.read_text())
                self.assertIn("iPhone stays reserved for this session", log.read_text())
                self.assertNotIn("work ran", log.read_text())
                self.wait_for(lambda: not self.waiting_there(), "the request still waits there")
                entry = devices.Record(self.record_here).entry("iPhone")
                self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
                self.assertFalse(devices.running(entry))
                self.assertIn("Paused: fake is paused", entry["run"]["outcome"])

    def screen_holder(self, record):
        """Another run's hold of the other Mac's screen, and what releases it."""
        old = record.entry(devices.FOREGROUND) or {}
        held = record.reserve(devices.FOREGROUND, owner="other foreground run", revision=old.get("revision", 0),
                              purpose="fixture holder",
                              release_by=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        return held, lambda: record.release(devices.FOREGROUND, owner="other foreground run", revision=held["revision"],
                                            outcome="fixture done", restoration="fixture checked", frontmost="restored")

    def assert_dispatch_exit(self, process, log, expected, phase):
        try:
            status = process.wait(timeout=stretched(120))
        except subprocess.TimeoutExpired as error:
            # The fixture removes the log at teardown, even when wait raised before the assertion.
            error.add_note(f"Dispatcher output {phase}\n{log.read_text(errors='replace')}")
            raise
        self.assertEqual(status, expected, log.read_text())

    @without_toolkit
    def test_a_dispatch_timeout_keeps_its_phase_and_log(self):
        process = Mock(spec=subprocess.Popen)
        process.wait.side_effect = subprocess.TimeoutExpired("qk", 120)
        log = Path(self.temp.name) / "dispatcher.log"
        log.write_text("waiting for the foreground\n")
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            self.assert_dispatch_exit(process, log, resources.BUSY, "after pause")
        report = "".join(traceback.format_exception_only(raised.exception))
        self.assertIn("after pause", report)
        self.assertIn("waiting for the foreground", report)

    def test_pausing_the_mac_moves_a_lane_that_waits_for_its_screen_or_ends_it(self):
        record = self.stand_in_foreground()
        line = lambda: devices.waiting(record.load(), devices.FOREGROUND)
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        project["lanes"]["screen"]["command"] = [sys.executable, "-c", "print('work', 'ran')"]
        settings.write_text(json.dumps(project))
        # Both names reach the one stand-in Mac, whose screen a run of the lane sent to the second then waits for.
        for macs in (("fake", "second"), ("fake",)):
            with self.subTest(macs=macs), farm_fixture.only(*macs), patch.dict(os.environ, {"FAKE_ALIASES": "second"}):
                held, release = self.screen_holder(record)
                process, log = self.slot_dispatcher("run", "screen")
                self.await_condition(process, log, lambda: bool(line()))
                waiter = line()[0]["owner"]
                farm.pause("fake", "going away")
                if len(macs) > 1:
                    self.await_condition(process, log, lambda: bool(line()) and line()[0]["owner"] != waiter)
                    self.assertIn("screen looks for another Mac: fake is paused (going away", log.read_text())
                    self.assertNotIn("work ran", log.read_text())
                    self.assertEqual(record.entry(devices.FOREGROUND), held)
                    release()
                    self.assert_dispatch_exit(process, log, 0, "after releasing the screen on the second Mac")
                    self.assertIn("so it runs on second", log.read_text())
                else:
                    self.assert_dispatch_exit(process, log, resources.BUSY, "after pausing the only Mac")
                    self.assertIn("not run: fake is paused (going away", log.read_text())
                    self.assertNotIn("work ran", log.read_text())
                    # The holder keeps the screen, and nobody is left in line for it.
                    self.assertEqual(record.entry(devices.FOREGROUND), held)
                    release()
                self.assertEqual(line(), [])

    @without_toolkit
    def test_only_a_run_that_takes_up_the_question_is_withdrawn_from_its_wait_for_the_screen(self):
        dispatch = "20260101T000000Z-1-abcdef01"
        asked = offload_host.dispatch_withdrawal_path(dispatch).with_suffix(".asked")
        running = type("Step", (), {"poll": lambda self: None})()
        with patch.dict(os.environ, {"QUEUEKEEPER_WITHDRAW_DISPATCH": dispatch}):
            resources.leave_if_asked()
            # A run that waits for no screen never looks: the question is taken back, and a later look finds none.
            with patch.object(offload_host, "SCREEN_WITHDRAW_SECONDS", 0.1):
                offload_host.screen_withdrawal(dispatch, running)
            self.assertFalse(asked.exists())
            resources.leave_if_asked()
            self.assertIsNone(offload_host.dispatch_withdrawal(dispatch))
            # Another dispatch's question is not this run's.
            asked.touch()
            with patch.dict(os.environ, {"QUEUEKEEPER_WITHDRAW_DISPATCH": "20260101T000000Z-1-abcdef02"}):
                resources.leave_if_asked()
            with self.assertRaisesRegex(resources.Withdrawn, "while it waited for the screen"):
                resources.leave_if_asked()
        self.assertFalse(asked.exists())
        self.assertEqual(offload_host.dispatch_withdrawal(dispatch)["dispatch"], dispatch)

    @without_toolkit
    def test_exclusive_work_is_offered_no_more_to_a_mac_paused_between_its_offers(self):
        command = ("remote", "admit", "--exclusive", "--", "true")
        def busy_then_paused(*arguments, **options):
            farm.pause("fake", "going away")
            raise remote.Busy("a slot is in use")
        with patch.object(remote, "OVERFLOW_WAIT", 0.01), patch.object(remote, "EXCLUSIVE_PARK_SECONDS", 1):
            with patch.object(remote, "execute", side_effect=busy_then_paused) as execute:
                status, _output, error = self.qk(*command)
            self.assertEqual((status, execute.call_count), (resources.BUSY, 1), error)
            self.assertIn("not run: fake is paused (going away", error)
            self.assertNotRegex(error, "waits to start on fake .*fake is paused")
            # Sent by name to a Mac already paused, it goes on being offered there.
            with patch.object(remote, "execute", side_effect=[remote.Busy("a slot is in use"), 0]) as execute:
                status, _output, error = self.qk(*command[:2], "--host", "fake", *command[2:])
            self.assertEqual((status, execute.call_count), (0, 2), error)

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

    @contextlib.contextmanager
    def without_dispatch_frames(self):
        marker = Path(self.temp.name) / "drop-offer"
        with self.dropping(marker):
            drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                   "        pass")
            (self.tools / "drop.py").write_text(drop)
            yield

    def test_a_direct_dispatch_recovers_its_receipt_when_the_reply_and_result_are_lost(self):
        marker = Path(self.temp.name) / "ran"
        command = f"from pathlib import Path; Path({str(marker)!r}).touch()"
        with self.without_dispatch_frames(), self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", command) as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            connect = remote.ssh

            def lose_reply(*args, **kwargs):
                answer = remote.final_object(connect(*args, **kwargs))
                self.assertEqual((answer["withdraw"], answer["dispatch"]), ("withdrawn", journal))
                return subprocess.CompletedProcess([], 255, "", "connection lost after withdrawal")

            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("withdrawn on fake", log.read_text())
            self.assertFalse(marker.exists())
            self.assertFalse(self.waiting_there())
            self.assertEqual(self.dispatch_records_here(), [])

    def test_a_withdrawn_offer_recovers_its_receipt_when_all_dispatch_frames_are_lost(self):
        with self.without_dispatch_frames(), self.busy_here(), self.busy_mac(kind="--whole-host"), \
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

    def every_checkout_held(self):
        """Hold every checkout there, as other runs do, and return what releases them."""
        held = [self.hold_slot(slot) for slot in range(remote.CHECKOUTS)]
        return lambda: [release() for release in held]

    def nothing_left(self, journal):
        """Nothing of the dispatch is left on either Mac but its receipt."""
        root = self.home / remote.ROOT
        for folder in (offload_host.JOURNALS, offload_host.DISPATCH_CONTROLS):
            self.wait_for(lambda: not list((root / folder).glob("*")), f"something is left in {folder}")
        self.assertEqual(self.dispatch_records_here(), [])
        self.assertEqual(self.waiting_there(), [])
        # The other Mac keeps the receipt, with its own admission's records.
        with patch.dict(os.environ, {"HEAVY_SLOT_DIR": os.environ["FAKE_SLOTS"]}):
            receipts = offload_host.dispatch_withdrawal_path(journal).parent
            self.assertFalse([path for path in receipts.glob("*") if path.name.endswith((".partial", ".asked"))])
            self.assertEqual(offload_host.dispatch_withdrawal(journal)["dispatch"], journal)

    def withdrawn_before_a_checkout(self, leased):
        release = self.every_checkout_held()
        with self.dispatched_admit(sys.executable, "-c", "print('work', 'ran')", leased=leased) as (dispatcher, journal, log):
            self.until_said(log, "every checkout of example is in use", dispatcher)
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("is not owned by this session", output)
            self.assertIsNone(dispatcher.poll())
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn(f"Withdrawn: fake ended the request of {journal} while it waited for a checkout", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("admit withdrawn on fake while it waited for a checkout", log.read_text())
            self.assertIn(f"remote: until fake admits it, `qk admissions withdraw {journal}` withdraws it", log.read_text())
        release()
        self.assertNotIn("work ran", log.read_text())
        for slot in range(remote.CHECKOUTS): self.assertFalse(self.checkout(slot).exists())
        self.nothing_left(journal)
        # Asked again once everything has ended, by its own session and by another.
        status, output, error = self.qk("admissions", "withdraw", journal)
        self.assertEqual(status, 0, output + error)
        with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
            status, output, error = self.qk("admissions", "withdraw", journal)
        self.assertEqual(status, 1, output + error)
        self.assertIn("is not owned by this session", output)

    def test_a_dispatch_waiting_for_a_checkout_is_withdrawn_and_holds_none(self):
        self.withdrawn_before_a_checkout(leased=False)

    def test_a_leased_dispatch_waiting_for_a_checkout_is_withdrawn_and_its_session_keeps_the_device(self):
        self.hold()
        self.withdrawn_before_a_checkout(leased=True)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
        self.assertFalse(devices.running(entry))
        self.assertEqual(entry["run"]["outcome"], "exit 75 (withdrawn)")

    def test_pausing_the_mac_takes_back_a_dispatch_that_waits_for_a_checkout(self):
        self.every_checkout_held()
        with self.dispatched_admit(sys.executable, "-c", "print('work', 'ran')") as (dispatcher, journal, log):
            self.until_said(log, "every checkout of example is in use", dispatcher)
            farm.pause("fake", "going away")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("not run: fake is paused (going away", log.read_text())
        self.nothing_left(journal)

    def in_the_runs_program(self, old, new):
        """Change offload_host.py as the dispatcher sends it, and the toolkit's commit with it."""
        source = self.toolkit / "src/python/queuekeeper/offload_host.py"
        text = source.read_text()
        self.assertEqual(text.count(old), 1, old)
        source.write_text(text.replace(old, new))
        commit_all(self.toolkit)

    def test_a_dispatch_withdrawn_while_its_checkout_is_prepared_starts_nothing_more(self):
        placing, proceed = (Path(self.temp.name) / name for name in ("placing", "proceed"))
        first = '        place(root / project["repository"], checkout,'
        self.in_the_runs_program(first, f"        Path({str(placing)!r}).touch()\n"
                                        f"        while not Path({str(proceed)!r}).exists(): time.sleep(0.05)\n{first}")
        provision = {"command": [sys.executable, "-c", "print('provision', 'ran')"], "resource": "self"}
        with self.dispatched_admit(sys.executable, "-c", "print('work', 'ran')",
                                   provision=provision) as (dispatcher, journal, log):
            try:
                self.wait_for(placing.exists, "the checkout was never claimed")
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 0, output + error)
                self.assertIn("while its checkout was being prepared, before it was admitted", output)
            finally: proceed.touch()
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
        self.assertNotIn("work ran", log.read_text())
        self.assertNotIn("provision ran", log.read_text())
        # The step under way was finished, and the next one, the toolkit's checkout, never began.
        self.assertTrue(self.checkout(0).exists())
        self.assertEqual([path.name for path in self.checkout(0).parent.iterdir()], [self.checkout(0).name])
        self.nothing_left(journal)
        with (self.checkout(0).parents[1] / "0.lock").open("r+") as lock: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_an_older_run_that_waits_for_a_checkout_is_said_to_take_no_withdrawal_yet(self):
        old = "        question, dispatch, outcome = self.directory / WITHDRAW_FILE, self.directory.name, None\n"
        self.in_the_runs_program(old, "        (self.directory / WITHDRAW_FILE).unlink(missing_ok=True)\n"
            "        found = self.directory.with_name(self.directory.name + '.' + WITHDRAWN_FILE)\n"
            "        found.write_text(json.dumps({'withdraw': 'none', 'message': NOT_STARTED}))\n        return\n" + old)
        release = self.every_checkout_held()
        with self.dispatched_admit(sys.executable, "-c", "print('work', 'ran')") as (dispatcher, journal, log):
            self.until_said(log, "every checkout of example is in use", dispatcher)
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("the older Queuekeeper that sent it cannot withdraw it before it reaches the queue", output)
            self.assertIsNone(dispatcher.poll())
            release()
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        self.assertIn("work ran", log.read_text())

    DISPATCH = "20260101T000000Z-1-abcdef01"

    @contextlib.contextmanager
    def started(self, **options):
        """A run's Start as this process's, with a withdrawal's question, and what answers it."""
        directory = Path(self.temp.name) / "journals" / self.DISPATCH
        directory.mkdir(parents=True)
        question = directory / offload_host.WITHDRAW_FILE
        question.touch()
        with patch.object(offload_host, "_start", offload_host.Start(**options)) as start, patch.object(offload_host, "say"):
            yield start, question, lambda: start.withdraw(self.DISPATCH, question)

    def lock_is_free(self, base):
        with (base / "0.lock").open("r+") as lock: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @without_toolkit
    def test_a_withdrawal_just_before_the_claim_wins_and_the_checkout_is_let_go(self):
        base, take = Path(self.temp.name) / "slots", offload_host.claim_checkout_lock
        with self.started() as (start, question, withdraw):
            def withdrawn_meanwhile(*arguments):
                descriptor = take(*arguments)
                self.assertTrue(withdraw())
                return descriptor
            with patch.object(offload_host, "claim_checkout_lock", side_effect=withdrawn_meanwhile), \
                    self.assertRaises(offload_host.Left):
                offload_host.claim(base, 1, "example")
            self.assertFalse(question.exists())
            self.assertEqual(start.settle()[0], self.DISPATCH)
        self.lock_is_free(base)
        self.assertEqual(offload_host.dispatch_withdrawal(self.DISPATCH)["dispatch"], self.DISPATCH)

    @without_toolkit
    def test_a_claim_just_before_the_withdrawal_wins_and_the_next_part_never_begins(self):
        base = Path(self.temp.name) / "slots"
        with self.started() as (start, _question, withdraw):
            _slot, lock = offload_host.claim(base, 1, "example")
            try:
                with self.assertRaises(BlockingIOError): self.lock_is_free(base)
                self.assertTrue(withdraw())
                self.assertEqual(offload_host.dispatch_withdrawal(self.DISPATCH)["while"],
                                 "while its checkout was being prepared")
                with self.assertRaises(offload_host.Left): start.enter()
                with self.assertRaises(offload_host.Left): start.enter(begun=True)
                self.assertFalse(start.begun)
            finally: os.close(lock)

    @without_toolkit
    def test_once_a_command_was_entered_or_the_run_is_over_only_admission_can_withdraw(self):
        for end in (lambda start: start.enter(begun=True), lambda start: start.settle()):
            with self.started() as (start, question, withdraw):
                end(start)
                self.assertFalse(withdraw())
                # The question stays, for admission or for the run's end to answer.
                self.assertTrue(question.exists())
                self.assertIsNone(start.settle())
                self.assertIsNone(offload_host.dispatch_withdrawal(self.DISPATCH))
            shutil.rmtree(question.parent)
        with self.started(fixed=True) as (_start, _question, withdraw): self.assertFalse(withdraw())

    @without_toolkit
    def test_a_withdrawal_that_cannot_be_recorded_or_was_taken_back_leaves_the_run_going(self):
        with self.started() as (start, question, withdraw):
            with patch.object(offload_host, "publish_withdrawal", side_effect=OSError("disk full")), \
                    self.assertRaisesRegex(OSError, "disk full"):
                withdraw()
            start.enter()
            # The asker took the question back.
            self.assertFalse(question.exists())
            self.assertTrue(withdraw())
            start.enter(begun=True)
            self.assertIsNone(start.settle())
            self.assertIsNone(offload_host.dispatch_withdrawal(self.DISPATCH))

    @without_toolkit
    def test_a_question_between_two_commands_waits_and_one_after_the_last_says_the_run_ended(self):
        class Step:
            pid, ended = 1, None
            def poll(self): return self.ended
        with self.started() as (start, question, _withdraw):
            control = offload_host.DispatchControl.__new__(offload_host.DispatchControl)
            control.directory, control.withdraw_offer = question.parent, True
            answer = question.parent.with_name(f"{self.DISPATCH}.{offload_host.WITHDRAWN_FILE}")
            start.enter(begun=True)
            control.withdraw()
            self.assertTrue(question.exists())
            # A command that was still starting is asked about again, by when it had joined the queue.
            step = Step()
            with patch.object(offload_host, "_step", step), patch.object(offload_host, "screen_withdrawal") as screen, \
                    patch.object(control, "ask_admission", side_effect=[{"withdraw": "none"}, {"withdraw": "admitted"}]):
                control.withdraw()
                self.assertEqual((screen.call_count, json.loads(answer.read_text())), (1, {"withdraw": "admitted"}))
            answer.unlink()
            # One that ended while admission was asked says nothing of a command after it.
            question.touch()
            def ended_meanwhile(*_arguments):
                step.ended = 0
                return {"withdraw": "none"}
            with patch.object(offload_host, "_step", step), patch.object(offload_host, "screen_withdrawal"), \
                    patch.object(control, "ask_admission", side_effect=ended_meanwhile):
                control.withdraw()
            self.assertTrue(question.exists())
            self.assertFalse(answer.exists())
            start.settle()
            control.withdraw()
            self.assertEqual(json.loads(answer.read_text()), {"withdraw": "ended"})
            self.assertFalse(question.exists())

    @contextlib.contextmanager
    def live_journal(self):
        """A run's journal directory, whose lock this block holds until end is called."""
        directory = Path(self.temp.name) / "live" / self.DISPATCH
        directory.mkdir(parents=True)
        with (directory / offload_host.FRAMES).open("ab") as run:
            fcntl.flock(run, fcntl.LOCK_EX)
            yield directory, lambda: fcntl.flock(run, fcntl.LOCK_UN)

    @without_toolkit
    def test_a_run_that_ends_while_its_withdrawal_waits_is_said_to_have_ended_at_once(self):
        with self.live_journal() as (directory, end):
            looks = []
            def ended_meanwhile(_seconds):
                looks.append(1)
                end()
            # The run's process ended before it could answer. The wait ends at the next look, not at its limit.
            with patch.object(offload_host, "WITHDRAW_SECONDS", 5), \
                    patch.object(offload_host, "time", wraps=time, sleep=ended_meanwhile):
                answer = offload_host.withdraw_journal(directory)
            self.assertEqual((answer["withdraw"], len(looks)), ("ended", 1))
            self.assertFalse((directory / offload_host.WITHDRAW_FILE).exists())

    @without_toolkit
    def test_a_journal_removed_as_the_withdrawal_comes_is_a_run_that_ended(self):
        with self.live_journal() as (directory, _end):
            touch = Path.touch
            def removed_meanwhile(path, *arguments, **options):
                if path.name == offload_host.WITHDRAW_FILE: shutil.rmtree(directory)
                return touch(path, *arguments, **options)
            with patch.object(Path, "touch", removed_meanwhile):
                self.assertEqual(offload_host.withdraw_journal(directory)["withdraw"], "ended")
            self.assertFalse(directory.exists())

    @without_toolkit
    def test_a_question_the_run_never_took_is_taken_back_and_one_it_took_is_unanswered(self):
        with self.live_journal() as (directory, _end), patch.object(offload_host, "WITHDRAW_SECONDS", 0):
            self.assertEqual(offload_host.withdraw_journal(directory), {"withdraw": "unheard"})
            self.assertFalse((directory / offload_host.WITHDRAW_FILE).exists())
            touch = Path.touch
            def taken(path, *arguments, **options):
                touch(path, *arguments, **options)
                path.unlink()
            with patch.object(Path, "touch", taken):
                self.assertEqual(offload_host.withdraw_journal(directory)["withdraw"], "unanswered")
            self.assertEqual(offload_host.withdraw_journal(directory, receipt_only=True)["withdraw"], "unanswered")

    @without_toolkit
    def test_only_an_outcome_that_is_unknown_is_called_unknown(self):
        record = remote.remember_dispatch(self.DISPATCH, "fake")
        self.addCleanup(record.unlink, missing_ok=True)
        def said(answer, sent=True):
            if not sent: record.unlink(missing_ok=True)
            with patch.object(remote, "ask_withdrawal", return_value=(answer, None)):
                status, output, error = self.qk("admissions", "withdraw", self.DISPATCH)
            self.assertEqual(status, 1, output + error)
            return output
        for state, phrase in (("ended", "it ended before a withdrawal took effect. Nothing was changed"),
                              ("gone", "it has not started there yet, or has already ended. Nothing was changed"),
                              ("none", "has no request waiting on fake now"),
                              ("unheard", "taken back. Nothing was changed"), ("refused", "Nothing was changed")):
            with self.subTest(state=state):
                output = said({"withdraw": state})
                self.assertIn(phrase, output)
                self.assertNotIn("unknown", output)
        self.assertIn("The outcome is unknown", said({"withdraw": "unanswered", "message": "no reply"}))
        # The dispatcher has ended, its run too, and no receipt was kept.
        output = said({"withdraw": "gone", "message": offload_host.NO_RECEIPT}, sent=False)
        self.assertIn("repeating the withdrawal cannot help", output)
        self.assertNotIn("unknown", output)

    @without_toolkit
    def test_an_offer_that_takes_no_withdrawal_is_not_said_to_take_one_later(self):
        place = resources.Place()
        place.register_remote_wait("work")
        self.addCleanup(place.leave)
        place._offered(True)
        # As an older Queuekeeper leaves the entry, which looks for no withdrawal before it sends the offer.
        queue = resources.slot_directory() / resources.QUEUE
        waiter, = json.loads(queue.read_text())["waiters"]
        del waiter["offerPreparing"]
        resources.record_queue(queue, [waiter])
        for withdraw_offer, phrase in ((False, "Repeating this during the offer cannot help"),
                                       (True, "repeat the withdrawal as the offer progresses")):
            with self.subTest(withdraw_offer=withdraw_offer):
                record = remote.remember_dispatch(self.DISPATCH, "fake", decline=True, withdraw_offer=withdraw_offer)
                self.addCleanup(record.unlink, missing_ok=True)
                status, output, error = self.qk("admissions", "withdraw", place.request)
                self.assertEqual(status, 1, output + error)
                self.assertIn(phrase, output)

    def queued_here(self):
        try: return json.loads((resources.slot_directory() / resources.QUEUE).read_text())["waiters"]
        except FileNotFoundError: return []

    def withdrawn_after_its_first_offer(self, *command, moment, receiver_wait=6, gap=None):
        """Withdraw a request by the id its first offer printed, once that offer was declined and moment(journal, log)
        says that the request has gone on to what is tested."""
        # The first wait here is long enough that the request is still between two offers when it is withdrawn.
        gap = stretched(20) if gap is None else gap
        launch = self.quick_dispatcher(*command, first_wait=gap)
        with patch.object(self, "quick_dispatcher", return_value=launch), \
                self.declining_lane(receiver_wait=receiver_wait) as (dispatcher, journal, log):
            self.wait_for(lambda: not (remote.dispatch_records() / f"{journal}.json").exists(), "the offer never ended")
            self.wait_for(lambda: moment(journal, log), "the request never went on")
            self.assertIsNone(dispatcher.poll(), log.read_text())
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("is not owned by this session", output)
            self.assertIsNone(dispatcher.poll(), log.read_text())
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn(f"{journal} was an earlier offer of this request.", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())
            self.assertEqual((self.queued_here(), self.waiting_there()), ([], []))
            self.assertFalse((self.project / ".build/queuekeeper/check").exists())
            # The request is over now, and the same id says so.
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("no request of it waits", output)

    def test_the_first_offers_id_withdraws_the_request_between_two_offers(self):
        with self.busy_here(), self.busy_mac(kind="--whole-host"):
            self.withdrawn_after_its_first_offer(
                "run", "check", moment=lambda journal, log: any(waiter.get("request") for waiter in self.queued_here()))

    def test_the_first_offers_id_withdraws_the_request_during_its_second_offer(self):
        def offered_again(journal, log):
            return any(waiter.get("offerDispatch") not in (None, journal) for waiter in self.queued_here()) \
                and self.waiting_there()
        with self.busy_here(), self.busy_mac(kind="--whole-host"):
            self.withdrawn_after_its_first_offer("run", "check", moment=offered_again, receiver_wait=stretched(20), gap=1)

    @without_toolkit
    def test_the_first_offers_id_leaves_a_request_admitted_here_alone(self):
        place = resources.Place()
        with remote.dispatch_coordination():
            remote.settle_dispatch(remote.remember_dispatch(self.DISPATCH, "fake", decline=True, withdraw_offer=True,
                                                            wait=place.identity))
        with resources.Admission("work", place=place, timeout=stretched(30)):
            status, output, error = self.qk("admissions", "withdraw", self.DISPATCH)
        self.assertEqual(status, 1, output + error)
        self.assertIn("has since been admitted on this Mac. It was left alone.", output)

    def test_exclusive_work_offered_in_turns_is_withdrawn_between_its_offers_by_its_first_offers_id(self):
        # The retry delay stretched on a busy Mac could outlast the exit timeout set once it was quiet.
        # Hold the real dispatcher between offers until the withdrawal has answered.
        proceed = Path(self.temp.name) / "offer-again"
        with (self.toolkit / "src/python/queuekeeper/remote.py").open("a") as fixture:
            fixture.write("\nfrom .waiting import wait_until\n"
                          "def between_offers(seconds):\n"
                          f"    if not wait_until(Path({str(proceed)!r}).exists, stall=120):\n"
                          "        raise TimeoutError('test never released the next offer')\n"
                          "exclusive_offers = functools.partial(exclusive_offers, sleep=between_offers)\n")
        commit_all(self.toolkit)
        with self.busy_mac(kind=None):
            dispatcher, log = self.slot_dispatcher("remote", "admit", "--exclusive", "--", sys.executable, "-c",
                                                   "print('exclusive', 'ran')")
            try:
                self.until_said(log, "holding no place in its queue", dispatcher)
                journal = re.search(r"qk admissions withdraw (\S+)`", log.read_text())[1]
                status, output, error = self.qk("admissions", "withdraw", journal)
            finally:
                proceed.touch()
            self.assertEqual(status, 0, output + error)
            self.assertIn(f"{journal} was an earlier offer of this request.", output)
            self.assert_dispatch_exit(dispatcher, log, resources.BUSY, "after withdrawing between offers")
            self.assertIn("was withdrawn before it was offered to another Mac; nothing ran", log.read_text())
            self.assertEqual(log.read_text().count("qk admissions withdraw"), 1)
            self.assertNotIn("exclusive ran", log.read_text())
        self.assertEqual(self.queued_here(), [])

    @without_toolkit
    def test_a_withdrawal_accepted_while_an_offer_is_prepared_keeps_it_from_being_sent(self):
        place = resources.Place()
        place.register_remote_wait("work")
        self.addCleanup(place.leave)
        withdraw = lambda: self.qk("admissions", "withdraw", place.request)
        # Once bound, only the dispatch decides; once that was declined, this Mac does again.
        place._offered(True)
        place.bind_offer(self.DISPATCH)
        record = remote.remember_dispatch(self.DISPATCH, "fake", decline=True, withdraw_offer=True, wait=place.identity)
        self.addCleanup(record.unlink, missing_ok=True)
        with patch.object(remote, "ask_withdrawal", return_value=({"withdraw": "admitted"}, None)) as asked:
            status, output, error = withdraw()
        self.assertEqual((status, asked.call_count), (1, 1), output + error)
        self.assertIn("has already been admitted on fake", output)
        with remote.dispatch_coordination():
            remote.settle_dispatch(record)
            place.offer_settled()
        with patch.object(remote, "ask_withdrawal", side_effect=AssertionError("asked another Mac")):
            status, output, error = self.qk("admissions", "withdraw", self.DISPATCH)
        self.assertEqual(status, 0, output + error)
        self.assertIn("Its next offer to another Mac has not been sent", output)
        with self.assertRaisesRegex(resources.Withdrawn, "nothing ran"): place.bind_offer("20260101T000000Z-1-abcdef02")
        self.assertEqual(self.queued_here(), [])

    def declined_while_asked(self, by_request):
        place = resources.Place()
        place.register_remote_wait("work")
        self.addCleanup(place.leave)
        place._offered(True)
        place.bind_offer(self.DISPATCH)
        record = remote.remember_dispatch(self.DISPATCH, "fake", decline=True, withdraw_offer=True, wait=place.identity)
        def declined_meanwhile(*_arguments, **_options):
            with remote.dispatch_coordination():
                remote.settle_dispatch(record)
                place.offer_settled()
            return {"withdraw": "ended"}, None
        with patch.object(remote, "ask_withdrawal", side_effect=declined_meanwhile) as asked, \
                patch.object(remote, "FOLLOW_PAUSE", 0.01):
            status, output, error = self.qk("admissions", "withdraw", place.request if by_request else self.DISPATCH)
        self.assertEqual((status, asked.call_count), (0, 1), output + error)
        self.assertIn("nothing will run", output)
        with self.assertRaises(resources.Withdrawn): place._offered(True)

    @without_toolkit
    def test_an_offer_declined_while_its_withdrawal_is_asked_is_followed_to_its_request(self):
        self.declined_while_asked(by_request=False)

    @without_toolkit
    def test_a_request_whose_offer_is_declined_while_its_withdrawal_is_asked_is_withdrawn_here(self):
        self.declined_while_asked(by_request=True)

    @without_toolkit
    def test_an_earlier_offers_id_never_reaches_another_request_and_says_that_its_own_goes_on(self):
        other = resources.Place()
        other.register_remote_wait("another request of the same process")
        self.addCleanup(other.leave)
        with remote.dispatch_coordination():
            remote.settle_dispatch(remote.remember_dispatch(self.DISPATCH, "fake", decline=True, withdraw_offer=True,
                                                            wait="1" * 32))
        before = self.queued_here()
        with patch.object(remote, "FOLLOW_SECONDS", 0.1), patch.object(remote, "FOLLOW_PAUSE", 0.05):
            status, output, error = self.qk("admissions", "withdraw", self.DISPATCH)
        self.assertEqual(status, 1, output + error)
        self.assertIn("the command that sent it goes on", output)
        self.assertIn(f"Repeat `qk admissions withdraw {self.DISPATCH}`", output)
        self.assertEqual(self.queued_here(), before)
        # Its own request, whose withdrawal the other Mac refuses, is named by the id that works.
        later = "20260101T000000Z-1-abcdef02"
        record = remote.remember_dispatch(later, "second", decline=True, withdraw_offer=True, wait="1" * 32)
        self.addCleanup(record.unlink, missing_ok=True)
        with patch.object(remote, "ask_withdrawal", return_value=({"withdraw": "refused"}, None)) as asked:
            status, output, error = self.qk("admissions", "withdraw", self.DISPATCH)
        self.assertEqual((status, asked.call_args.args[:2]), (1, ("second", later)), output + error)
        self.assertIn("The request has not been withdrawn and may still run", output)
        self.assertIn(f"Repeat `qk admissions withdraw {later}`", output)
        self.assertEqual(self.queued_here(), before)

    def moving_screen_lane(self):
        """The screen lane, on two names of the one stand-in Mac, whose screen another run holds: a pause of the first
        moves the lane to the second."""
        record = self.stand_in_foreground()
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        project["lanes"]["screen"]["command"] = [sys.executable, "-c", "print('work', 'ran')"]
        settings.write_text(json.dumps(project))
        _held, release = self.screen_holder(record)
        self.addCleanup(release)
        return lambda: devices.waiting(record.load(), devices.FOREGROUND)

    def test_a_lane_that_a_pause_moved_is_withdrawn_by_the_id_of_its_first_dispatch(self):
        line = self.moving_screen_lane()
        with farm_fixture.only("fake", "second"), patch.dict(os.environ, {"FAKE_ALIASES": "second"}):
            process, log = self.slot_dispatcher("run", "screen")
            self.await_condition(process, log, lambda: bool(line()))
            waiter = line()[0]["owner"]
            first = re.search(r"qk admissions withdraw (\S+)`", log.read_text())[1]
            farm.pause("fake", "going away")
            self.await_condition(process, log, lambda: bool(line()) and line()[0]["owner"] != waiter)
            status, output, error = self.qk("admissions", "withdraw", first)
            self.assertEqual(status, 0, output + error)
            self.assertIn("Withdrawn: second ended the request", output)
            self.assert_dispatch_exit(process, log, resources.BUSY, "after withdrawing the moved screen lane")
            self.assertNotIn("work ran", log.read_text())

    def test_a_lane_withdrawn_as_a_pause_takes_it_back_goes_to_no_other_mac(self):
        line, took_back = self.moving_screen_lane(), remote.PauseWatch.took_back
        said = []
        def withdrawn_too(watch, result):
            # The pause has taken the run out of the queue there, and its session withdraws it before the lane moves.
            said.append(self.qk("admissions", "withdraw", watch.journal)[:2])
            return took_back(watch, result)
        def pause_once_waiting():
            limit = time.monotonic() + stretched(120)
            while not line() and time.monotonic() < limit: time.sleep(0.1)
            farm.pause("fake", "going away")
        with farm_fixture.only("fake", "second"), patch.dict(os.environ, {"FAKE_ALIASES": "second"}), \
                patch.object(remote, "PAUSE_LOOK", 0.2), patch.object(remote.PauseWatch, "took_back", withdrawn_too):
            pausing = threading.Thread(target=pause_once_waiting)
            pausing.start()
            status, output, error = self.qk("run", "screen")
            pausing.join()
        self.assertEqual([answer[0] for answer in said], [0], said)
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertNotIn("looks for another Mac", error)
        self.assertNotIn("work ran", output + error)

    @without_toolkit
    def test_a_queue_wait_that_was_not_measured_is_not_said_to_be_none(self):
        said = remote.preparing({"seconds": {"send": 1}}, {"claim": 2.0}, None)
        self.assertIn("the wait for a checkout 2.00 s; its wait in the queue was not measured", said)

    def test_a_dispatch_id_this_mac_does_not_know_is_refused_without_asking_another_mac(self):
        with patch.object(remote, "ssh", side_effect=AssertionError("asked another Mac")):
            status, output, error = self.qk("admissions", "withdraw", "20260101T000000Z-1-abcdef01")
        self.assertEqual(status, 1, output + error)
        self.assertIn("is known. Nothing was changed.", output)


if __name__ == "__main__":
    unittest.main()
