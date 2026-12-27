"""Admission's guard is only ever this account's own file: /tmp, where it is by default, is every account's to write in
(offload_host.guard_file)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module

from queuekeeper import lane_progress, lane_wait, offload_host, processes, resources

IDENTITY = "a" * 32


class Fixture(unittest.TestCase):
    """The default namespace, as no QUEUEKEEPER_GATE_LOCK_FILE names another, in a folder of the test's own. A file in
    self.foreign reads as another account's; everything else about it is real."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root.chmod(0o1777)  # as /tmp is
        self.slots = self.root / "slots"
        self.slots.mkdir()
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.slots), "HEAVY_POLL_SECONDS": "0.01"}))
        # HEAVY_SLOT_DIR keeps the slots and the log here; the guard's places are chosen as without it.
        self.enterContext(patch.dict(offload_host._slot_folders, default=self.slots))
        self.places = offload_host.guard_places
        self.enterContext(patch.object(offload_host, "guard_places", lambda environment, lock=None: self.places(
            {name: value for name, value in environment.items() if name != "HEAVY_SLOT_DIR"}, lock)))
        os.environ.pop("QUEUEKEEPER_GATE_LOCK_FILE")
        os.environ.pop(resources.TOKEN, None)
        for module in (resources, offload_host):
            self.enterContext(patch.object(module, "GATE_LOCK", str(self.root / "gate")))
        self.usual, self.aside = self.root / "gate.warm-push-guard", self.slots / "gate.warm-push-guard"
        self.foreign = set()
        for name in ("lstat", "fstat"):
            self.enterContext(patch.object(os, name, self.read(getattr(os, name))))

    def read(self, real):
        def reading(*arguments, **options):
            found = real(*arguments, **options)
            if found.st_ino not in self.foreign: return found
            values = list(found)
            values[4] = os.geteuid() + 1
            return os.stat_result(values)
        return reading

    def plant(self, path, text=None):
        if text is None: path.mkdir()
        else: path.write_text(text)
        self.foreign.add(os.stat(path).st_ino)
        return path

    def ended(self):
        """An owner whose process has ended, as an entry."""
        child = subprocess.Popen(["true"])
        started = resources.process_start(child.pid) or resources.process_start(os.getpid())
        child.wait()
        return {"pid": child.pid, "start": started, "label": "planted", "exclusive": False}

    def guard(self, owner, identity=IDENTITY):
        return json.dumps({"vocaroEngineering": 1, "owners": {identity: owner}})

    def sleeping(self):
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    @contextlib.contextmanager
    def admitted(self):
        self.said = StringIO()
        with contextlib.redirect_stderr(self.said), resources.heavy_slot("work", timeout=10): yield


class Places(Fixture):
    def test_the_usual_path_is_used_while_it_is_free_or_this_accounts(self):
        with self.admitted():
            self.assertTrue(self.usual.is_file())
            self.assertEqual(resources.guard_path(os.environ), self.usual)
        self.assertFalse(self.usual.exists())
        self.assertFalse(self.aside.exists())
        self.assertNotIn("keeps its guard", self.said.getvalue())

    def test_another_accounts_guard_stops_no_process_and_no_admission(self):
        child = self.sleeping()
        planted = self.guard(self.ended())
        self.plant(self.usual, planted)
        self.plant(resources.record_path(self.usual, IDENTITY),
                   json.dumps({"processes": [[child.pid, resources.process_start(child.pid)]]}) + "\n")
        with self.admitted():
            self.assertEqual(resources.guard_path(os.environ), self.aside)
            self.assertIn((os.getpid(), " ".join(resources.process_start(os.getpid()).split())),
                          resources.guard_owners(os.environ))
            self.assertEqual([owner["label"] for owner in offload_host.guard_entries()], ["work"])
            reading = offload_host.admissions_now()
            self.assertEqual([holder["label"] for holder in reading["holders"]], ["work"])
            self.assertTrue(resources.inherited(False))
        self.assertIsNone(child.poll())
        self.assertEqual(self.usual.read_text(), planted)
        self.assertFalse(self.aside.exists())
        self.assertIn(f"keeps its guard at {self.aside}", self.said.getvalue())

    def test_the_guard_stays_aside_until_its_last_entry_goes(self):
        self.plant(self.usual, "{}")
        with self.admitted():
            self.usual.unlink()
            self.assertEqual(resources.guard_path(os.environ), self.aside)
        self.assertEqual(resources.guard_path(os.environ), self.usual)

    def test_owners_in_both_places_are_read(self):
        """An older Queuekeeper admits work at the usual path, once it is free, whatever is aside."""
        mine = {**self.ended(), "pid": os.getpid(), "start": "Mon Jan  1 00:00:00 2024"}
        self.usual.write_text(self.guard(mine))
        self.aside.write_text(self.guard({**mine, "pid": 4}))
        self.assertEqual({pid for pid, _start in resources.guard_owners(os.environ)}, {os.getpid(), 4})
        self.assertEqual({pid for pid, _start in offload_host.guard_owners()}, {os.getpid(), 4})
        self.aside.write_text(self.guard({**mine, "pid": 4}, "b" * 32))
        self.assertEqual({holder["pid"] for holder in offload_host.admissions_now()["holders"]}, {os.getpid(), 4})

    def test_a_file_of_this_accounts_that_was_moved_there_is_no_guard(self):
        for text in ("not a guard", json.dumps({"vocaroEngineering": 1, "owners": {"x": {"pid": 0}}})):
            with self.subTest(text):
                self.usual.write_text(text)
                with self.admitted(): self.assertEqual(resources.guard_path(os.environ), self.aside)
                self.assertEqual(self.usual.read_text(), text)

    def replay(self, **changed):
        """The guard and record of an admission that has ended, put back as another account could: it links them while
        the admission runs and moves the links in once the names are free."""
        kept = self.root / "kept"
        kept.mkdir(exist_ok=True)
        child = self.sleeping()
        with self.admitted():
            admission, = resources._held.values()
            admission.observe({"command": "c", "processes": [[child.pid, resources.process_start(child.pid)]]})
            record = admission.process_record
            for path in (self.usual, record): os.link(path, kept / path.name)
        for name in (self.usual.name, record.name): (kept / name).rename(self.root / name)
        state = json.loads(self.usual.read_text())
        next(iter(state["owners"].values())).update(changed)
        self.usual.write_text(json.dumps(state))
        return child, record

    def test_an_old_guard_put_back_stops_nothing_once_its_owner_has_ended(self):
        child, record = self.replay(**self.ended())
        with self.admitted(): self.assertEqual(resources.guard_path(os.environ), self.usual)
        self.assertIsNone(child.poll())
        self.assertFalse(record.exists())
        self.assertNotIn("signaled PID", self.said.getvalue())

    def test_an_old_guard_put_back_holds_nothing_while_its_owner_runs(self):
        for changed in ({"exclusive": True}, {"uncertain": True}):
            with self.subTest(changed):
                self.replay(**changed)
                with self.admitted(): pass
                self.assertIn("dropped an entry", self.said.getvalue())

    def test_what_an_admission_left_running_is_still_stopped(self):
        """The control: the same guard and record with no end in the log, as when the owner was killed."""
        child, _record = self.replay(**self.ended())
        log = resources.log_path()
        log.write_text("".join(line for line in log.read_text().splitlines(True) if '"ended"' not in line))
        with self.admitted(): pass
        self.assertIsNotNone(child.wait(timeout=10))

    def test_a_log_that_was_not_written_changes_neither(self):
        """An entry that a slot's file names is still an admission, though the log could not be written."""
        child, _record = self.replay(**self.ended())
        resources.log_path().unlink()
        with self.admitted(): pass
        self.assertIsNotNone(child.wait(timeout=10))
        with patch.object(resources, "append_log"), self.admitted():
            admission, = resources._held.values()
            admission.interrupted()
            admission.vouched.clear()
            self.assertTrue(admission._genuine(admission.identity))
            other = resources.Admission("other", timeout=10)
            other._place_guard()
            self.assertIn(admission.identity, other._guard()["owners"])

    def test_an_entry_nothing_names_holds_nothing_though_its_process_runs(self):
        self.usual.write_text(self.guard({"pid": os.getpid(), "start": resources.process_start(os.getpid()),
                                          "label": "made up", "exclusive": True}))
        with self.admitted(): pass
        self.assertIn("dropped an entry", self.said.getvalue())

    def test_an_uncertain_end_leaves_its_entry_genuine(self):
        with contextlib.suppress(RuntimeError), self.admitted(): raise RuntimeError("the command's end is unknown")
        identity, = json.loads(self.usual.read_text())["owners"]
        self.assertEqual(resources.logged(identity), "open")
        log = resources.log_path()
        log.write_text("".join(line for line in log.read_text().splitlines(True) if '"admitted"' not in line))
        self.assertEqual(resources.logged(identity), "open")
        self.assertIsNone(resources.logged("b" * 32))

    def test_a_guard_that_was_also_linked_elsewhere_stays_the_guard(self):
        with self.admitted():
            os.link(self.usual, self.root / "link")
            self.assertEqual(resources.guard_path(os.environ), self.usual)
            self.assertTrue(resources.inherited(False))

    def test_a_link_is_not_followed(self):
        target = self.root / "target"
        target.write_text(self.guard(self.ended()))
        self.usual.symlink_to(target)
        self.assertEqual(resources.guard_path(os.environ), self.aside)

    def test_a_name_taken_as_the_entry_is_written_is_tried_again_aside(self):
        real = resources.publish_guard
        for error in (PermissionError("sticky"), IsADirectoryError("a folder")):
            for record in (False, True):
                with self.subTest(error=error, record=record):
                    refused = []

                    def publish(path, state):
                        # The name is free again by the time anyone looks.
                        if path.parent == self.root and path.name.endswith(".jsonl") is record:
                            refused.append(path)
                            raise error
                        real(path, state)
                    with patch.object(resources, "publish_guard", publish), self.admitted():
                        self.assertTrue(self.aside.is_file())
                    self.assertEqual(len(refused), 1)
                    self.assertEqual([path.name for path in self.root.glob("gate.*.jsonl")], [])

    def test_a_failure_that_is_not_the_usual_paths_ends_the_request(self):
        real, tried = resources.publish_guard, []

        def publish(path, state):
            if not path.name.startswith("gate."): return real(path, state)  # the queue
            tried.append(path.parent)
            raise OSError(28, "No space left on device")
        with patch.object(resources, "publish_guard", publish), \
                self.assertRaises(resources.AdmissionRecordError), self.admitted(): pass
        self.assertEqual(tried, [self.root, self.slots])

    def test_a_guard_named_by_the_environment_has_no_other_place(self):
        named = self.plant(self.root / "named.warm-push-guard", "{}")
        self.assertEqual(resources.guard_path({**os.environ, "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "named")}), named)

    def test_a_slot_directory_of_its_own_keeps_its_guard_there(self):
        """Its slots and its log vouch for no other admission's entry, so it must see none."""
        self.assertEqual(self.places({"HEAVY_SLOT_DIR": str(self.slots)}), (self.aside, None))

    def test_the_namespace_keeps_its_name_wherever_the_guard_is(self):
        self.plant(self.usual, "{}")
        with patch.dict(os.environ, {lane_wait.VARIABLE: str(self.root / "wait.json")}):
            self.assertEqual(lane_wait.matching_guard(None), str(self.usual))


class Records(Fixture):
    def test_only_a_record_of_this_accounts_for_this_admission_counts(self):
        child = self.sleeping()
        processes_line = json.dumps({"processes": [[child.pid, resources.process_start(child.pid)]]}) + "\n"
        entry, path = self.ended(), resources.record_path(self.usual, IDENTITY)
        path.write_text(json.dumps({"admission": IDENTITY}) + "\n" + processes_line)
        os.link(path, self.root / "link")  # which another account may add, and which changes nothing
        self.assertIn(child.pid, resources.held_processes(self.usual, IDENTITY, entry))
        path.write_text(json.dumps({"admission": "b" * 32}) + "\n" + processes_line)
        self.assertNotIn(child.pid, resources.held_processes(self.usual, IDENTITY, entry))
        path.write_text(json.dumps({"admission": IDENTITY}) + "\n" + processes_line)
        self.foreign.add(os.stat(path).st_ino)
        self.assertNotIn(child.pid, resources.held_processes(self.usual, IDENTITY, entry))

    def test_a_record_that_has_gone_is_not_written_through_what_took_its_name(self):
        target = self.root / "target"
        target.write_text("mine")
        with self.admitted():
            admission, = resources._held.values()
            admission.process_record.unlink()
            admission.process_record.symlink_to(target)
            admission.observe({"command": "c"})
            self.assertTrue(admission.unrecorded)
        self.assertEqual(target.read_text(), "mine")


class Folders(Fixture):
    def test_another_accounts_folder_beside_the_guard_is_not_used(self):
        for suffix, chosen in ((".supervising", processes.supervisor_directory), (".testing", processes.testing_directory),
                               (".self-stopping", processes.self_stop_directory)):
            with self.subTest(suffix):
                usual = Path(f"{self.usual}{suffix}")
                self.assertEqual(chosen(os.environ), usual)
                self.plant(usual)
                self.assertEqual(chosen(os.environ), Path(f"{self.aside}{suffix}"))

    def test_a_process_registers_where_its_supervisor_looks(self):
        self.plant(Path(f"{self.usual}.self-stopping"))
        me = {os.getpid(): resources.process_start(os.getpid())}
        with processes.self_stopping():
            self.assertEqual(processes.self_stoppers(me, os.environ), {os.getpid()})
            # The name comes free, and an older version makes its folder there.
            Path(f"{self.usual}.self-stopping").rmdir()
            Path(f"{self.usual}.self-stopping").mkdir()
            self.foreign.clear()
            self.assertEqual(processes.self_stoppers(me, os.environ), {os.getpid()})
        self.assertEqual(processes.self_stoppers(me, os.environ), set())
        self.assertEqual(list(Path(f"{self.usual}.self-stopping").iterdir()), [])

    def test_progress_is_neither_written_to_nor_read_from_another_accounts_folder(self):
        with self.admitted():
            self.assertEqual(len(lane_progress.destinations("run")), 1)
            folder = Path(f"{self.usual}.progress")
            self.foreign.add(os.stat(folder).st_ino)
            self.assertEqual(lane_progress.destinations("run"), [])
            self.assertEqual(lane_progress.blockers(self.usual, {}), [])
            self.assertEqual(offload_host.holder_progress(self.usual, IDENTITY, 0), [])
