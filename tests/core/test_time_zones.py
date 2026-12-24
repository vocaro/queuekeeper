"""A process is still itself after its Mac's time zone changes (vocaro/queuekeeper#667).

`ps -o lstart=` prints a start as local time with no zone, so one process reads differently once the zone has
changed, or to a reader with another zone. Each test records in one zone and reads in another, by TZ and
time.tzset in this process, which ps inherits. Every record is made up, in a throwaway directory, and every process
named is one the test starts."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation
from test_support.zones import CHANGES, EAST, WEST, zone

from queuekeeper import (checkpoint_hold, merge_queue, offload_host, remote, resources, restartable,
                         worktree_ownership)


def collapsed(text):
    return " ".join(text.split())


def shifted(text, **by):
    """A start as another zone prints the same moment."""
    return (datetime.strptime(collapsed(text), offload_host.STARTED) + timedelta(**by)).strftime(offload_host.STARTED)


class Namespace(unittest.TestCase):
    """A private admission namespace of two slots, and a process of this test's own to record."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory, self.guard = self.root / "slots", self.root / "gate.warm-push-guard"
        environment = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.directory), "HEAVY_SLOTS": "2",
                                              "HEAVY_SLOTS_MAX": "3", "HEAVY_POLL_SECONDS": "0.01",
                                              "HEAVY_SETTLE_SECONDS": "0",
                                              "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(resources.TOKEN, None)
        for patcher in [patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)),
                        patch.object(resources, "memory_level", return_value=1)]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.child = subprocess.Popen(["/bin/sleep", "600"])
        self.addCleanup(self.child.wait)
        self.addCleanup(self.child.kill)

    def old(self, pid=None):
        """The record an older version writes of a process: its start's text and nothing else."""
        pid = pid or self.child.pid
        return {"pid": pid, "start": resources.process_start(pid)}

    def owners(self):
        return json.loads(self.guard.read_text())["owners"] if self.guard.exists() else {}

    def other_work(self, zone_name):
        """Admit and release other work from another process, whose zone is zone_name, as admission then judges
        every holder the guard records."""
        program = ("import sys\nfrom queuekeeper import resources\n"
                   "resources.cpu_busy = lambda *a, **k: (10.0, 15.0)\nresources.memory_level = lambda: 1\n"
                   "with resources.Admission('other work'): pass\n")
        environment = {**os.environ, "TZ": zone_name, "PYTHONPATH": str(Path(resources.__file__).parents[1])}
        environment.pop(resources.TOKEN, None)
        done = subprocess.run([sys.executable, "-c", program], env=environment, capture_output=True, text=True,
                              timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stderr


class Admissions(Namespace):
    def test_a_holder_keeps_its_slot_when_later_work_reads_it_in_another_zone(self):
        for written, read in CHANGES:
            with self.subTest(written=written, read=read), zone(written):
                with resources.Admission("held"):
                    before = list(self.owners())
                    said = self.other_work(read)
                    self.assertEqual(list(self.owners()), before, said)
                    self.assertNotIn("reclaimed", said)

    def test_an_older_version_s_holder_keeps_its_slot(self):
        for written, read in CHANGES:
            with self.subTest(written=written, read=read):
                with zone(written):
                    entry = {**self.old(), "label": "older", "exclusive": False}
                self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: entry}}))
                said = self.other_work(read)
                self.assertIn("a" * 32, self.owners(), said)

    def test_nested_work_and_release_after_a_change(self):
        with zone("America/Los_Angeles"):
            outer = resources.Admission("outer")
            outer.__enter__()
        with zone(WEST):
            try:
                with resources.Admission("inner"): pass
            finally:
                outer.__exit__(None, None, None)
        self.assertEqual(self.owners(), {})

    def test_a_reused_pid_is_still_found_and_an_ended_holder_still_freed(self):
        with zone(EAST):
            written = self.old()
            with resources.Admission("held"):
                record = dict(next(iter(self.owners().values())))
        with zone(WEST):
            for name, entry in {
                    "another moment": {**written, "start": shifted(written["start"], hours=5, seconds=7)},
                    "further off than two zones can be": {**written, "start": shifted(written["start"], days=2)},
                    # A process that took this one's PID in the repeated hour of autumn prints the same text.
                    "another process of the same text": {**resources_record(record),
                                                         "born": offload_host.born_of(self.child.pid) - 3600,
                                                         "pid": self.child.pid,
                                                         "start": resources.process_start(self.child.pid)},
            }.items():
                with self.subTest(name):
                    self.assertEqual(resources.liveness(entry)[0], "ended")
                    self.assertFalse(resources.running(entry))
            self.child.kill()
            self.child.wait()
            for entry in [written, {**written, "born": int(time.time())}]:
                self.assertEqual(resources.liveness(entry)[0], "ended")

    def test_a_shift_as_of_daylight_saving_between_two_readers_frees_nothing(self):
        # A start prints in the offset of its own moment, so a change of daylight saving alone leaves it; two zones
        # an hour apart, or one with and one without daylight saving, differ by an hour, either way.
        record = self.old()
        for hours in (1, -1):
            entry = {**record, "start": shifted(record["start"], hours=hours)}
            self.assertFalse(resources.ended(entry), hours)
            self.assertTrue(resources.running(entry), hours)


def resources_record(entry):
    return {key: entry[key] for key in ("pid", "start", "born") if key in entry}


class Waiting(Namespace):
    def waiter(self, written):
        with zone(written):
            return {**self.old(), "identity": "b" * 32, "request": "c" * 32, "label": "waiting", "seen": time.time()}

    def test_a_waiting_request_keeps_its_place(self):
        self.directory.mkdir()
        for written, read in CHANGES:
            with self.subTest(written=written, read=read):
                queue = self.directory / resources.QUEUE
                resources.record_queue(queue, [self.waiter(written)])
                with zone(read):
                    self.assertEqual(len(resources.queued_requests(queue)), 1)
                    self.assertTrue(offload_host.alive(json.loads(queue.read_text())["waiters"][0]))

    def test_its_observation_is_not_swept(self):
        folder = self.directory / resources.WAITS
        folder.mkdir(parents=True)
        with zone(EAST):
            (folder / "c.json").write_text(json.dumps(self.old()))
        with zone(WEST):
            resources.sweep_waits(folder)
        self.assertTrue((folder / "c.json").exists())

    def test_the_session_that_waits_can_withdraw_after_a_change(self):
        for agent in (True, False):
            with self.subTest(agent=agent), patch.dict(os.environ, {"CODEX_THREAD_ID": "waiter"} if agent else {}):
                for variables in resources.CODING_AGENTS.values():
                    for variable in variables:
                        if not agent: os.environ.pop(variable, None)
                for variable in ("QUEUEKEEPER_DISPATCHED_FROM", "QUEUEKEEPER_QUEUE_GATE"):
                    os.environ.pop(variable, None)
                said = []
                with zone("America/Los_Angeles"):
                    admission = resources.Place()
                    admission.register_remote_wait("farm only")
                with zone(WEST):
                    self.assertEqual(resources.withdraw(admission.request, out=said.append), 0, said)
                    self.assertTrue(resources.withdrawal_requested(
                        self.directory, admission.request, admission.identity), said)
                (self.directory / resources.QUEUE).unlink(missing_ok=True)


class Recovery(Namespace):
    """What is left of an ended holder, named by its process record, after a change."""

    def recorded(self, written, born=False):
        """A guard entry whose owner has ended, and its process record naming the child, as a run in the zone
        written leaves them."""
        owner = subprocess.Popen(["/bin/sleep", "600"])
        with zone(written):
            entry = {**self.old(owner.pid), "label": "ended", "exclusive": False}
            left = self.old()
        owner.kill()
        owner.wait()
        identity = "d" * 32
        self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {identity: entry}}))
        resources.record_path(self.guard, identity).write_text(json.dumps(
            {"command": "1", "argv": ["work"], "root": left["pid"], "processes": [[left["pid"], left["start"]]],
             "spaces": []}) + "\n")
        return identity, entry, left

    def test_recovery_keeps_the_entry_while_a_recorded_process_runs(self):
        for written, read in CHANGES:
            with self.subTest(written=written, read=read):
                identity, _entry, left = self.recorded(written)
                said = []
                with zone(read):
                    self.assertEqual(resources.recover(identity, out=said.append), 1, said)
                self.assertIn(f"PID {left['pid']}", " ".join(said))
                self.assertIn(identity, self.owners())

    def test_a_process_recorded_in_another_zone_is_named_and_not_signaled(self):
        identity, entry, left = self.recorded("America/Los_Angeles")
        sent = []
        with zone(WEST):
            stopped = resources.stop_holder(self.guard, identity, entry, "ended",
                                            kill=lambda pid, number: sent.append(pid))
        self.assertEqual(sent, [])
        self.assertIn(str(left["pid"]), stopped.get("unsignaled", ""))

    def test_what_an_owner_started_before_its_first_command_keeps_its_entry(self):
        # An owner recorded three hours to the east: read as printed, every process it started would look older
        # than it. The bound is then when its record was made.
        now = resources.process_start(self.child.pid)
        admission = {"owner": [999999999, shifted(now, hours=3)], "group": os.getpgid(0), "session": 0,
                     "ancestors": []}
        path = self.root / "record.jsonl"
        path.write_text(json.dumps({"admission": "e" * 32, "supervised": True, **admission}) + "\n")
        # Started by a shell that ends at once: recovery leaves its own children out of what it looks at.
        later = int(subprocess.run(["/bin/sh", "-c", "/bin/sleep 600 >/dev/null 2>&1 & echo $!"],
                                   capture_output=True, text=True, check=True).stdout)
        self.addCleanup(os.kill, later, signal.SIGKILL)
        left, *_counts = resources.census(path)
        self.assertIn(later, left)


class OtherRecords(Namespace):
    def test_a_device_run_stays_active(self):
        for written, read in CHANGES:
            with self.subTest(written=written, read=read):
                with zone(written): record = self.old()
                with zone(read):
                    self.assertEqual(offload_host.foreground_run_state(record["pid"], record["start"]), "active")

    def test_a_checkpoint_holder_stays_running(self):
        with zone(EAST): record = self.old()
        with zone(WEST):
            self.assertEqual(offload_host.holder_process(record["pid"], record["start"]), ("running", None))

    def test_a_dispatcher_is_not_dead(self):
        with zone(EAST): record = self.old()
        with zone(WEST):
            self.assertFalse(remote.dispatcher_dead(record["pid"], record["start"]))

    def test_a_scratch_worktree_s_maker_still_runs(self):
        with zone(EAST): record = self.old()
        with zone(WEST):
            self.assertEqual(worktree_ownership.maker_state(record), "running")

    def test_a_push_still_runs(self):
        with zone(EAST):
            attempt = {"pid": self.child.pid, "start": merge_queue.pushing_start(self.child.pid)}
        with zone(WEST):
            self.assertTrue(merge_queue.push_runs(attempt))

    def test_a_restartable_process_stays_registered(self):
        subprocess.run(["git", "init", "--quiet", str(self.root / "kit")], check=True)
        with zone(EAST):
            path = restartable.register(self.root / "kit", "a worker", pid=self.child.pid)
        with zone(WEST):
            self.assertEqual(restartable.passed(self.root / "kit"), {self.child.pid: "a worker"})
        self.assertTrue(path.exists())


class Rewritten(unittest.TestCase):
    def test_a_birth_that_no_zone_prints_as_the_start_recorded_is_not_believed(self):
        born = offload_host.born_of(os.getpid())
        printed = resources.process_start(os.getpid())
        for start, expected in [(printed, born), (shifted(printed, hours=3), born), (shifted(printed, seconds=7), None)]:
            with self.subTest(start=start):
                self.assertEqual(offload_host.stated_birth(born, start), expected)
        # A writer that put another process into a record and left the birth of the one before it.
        record = {"pid": os.getpid(), "start": printed, "born": born - 3600 - 7}
        self.assertIs(offload_host.same_process(record, printed), True)


class OtherLocale(unittest.TestCase):
    """A locale whose ps prints a start in another form, which no text of the kernel's birth matches."""

    def test_a_birth_beside_such_a_start_keeps_its_process_across_a_change(self):
        with patch.dict(os.environ, {"LC_ALL": "en_GB.UTF-8"}):
            with zone(WEST):
                record = {"pid": os.getpid(), "start": resources.process_start(os.getpid()),
                          **offload_host.born_field(os.getpid())}
            with self.assertRaises(ValueError): time.strptime(record["start"], offload_host.STARTED)
            with zone(EAST):
                now = resources.process_start(os.getpid())
                self.assertNotEqual(now, record["start"])
                self.assertIs(offload_host.same_process(record, now), True)
                self.assertEqual(resources.liveness(record), ("running", None))
                # A process born at another moment has taken the PID.
                other = {**record, "born": record["born"] - 3600}
                self.assertIs(offload_host.same_process(other, now), False)
                self.assertEqual(resources.liveness(other)[0], "ended")
                # A text that is no start, or one with other seconds, names another process.
                seconds = record["born"] % 60
                for start in ("another process", "", record["start"].replace(f":{seconds:02} ", f":{(seconds + 7) % 60:02} ")):
                    with self.subTest(start=start):
                        self.assertNotEqual(start, record["start"])
                        self.assertIs(offload_host.same_process({**record, "start": start}, now), False)


if __name__ == "__main__":
    unittest.main()
