"""`qk devices` from the Mac desktop plugin alone: the foreground's actions, in a project with no device plugin
(vocaro/queuekeeper#48)."""
import ast
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
from io import StringIO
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
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from host_isolation import stretched
from queuekeeper import offload_host
from queuekeeper_mac_desktop import reservations


def scratch():
    """A test directory outside /private/tmp, which the record refuses, even when TMPDIR is there."""
    base = Path(tempfile.gettempdir())
    if reservations.restart_emptied(base) and sys.platform == "darwin":
        base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
    return tempfile.TemporaryDirectory(dir=base)


def later(minutes=30):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


class Local:
    """The record as reservations.Record keeps it."""
    unreadable = (reservations.Refused, OSError)
    busy = TimeoutError

    def __init__(self, path, timeout=30):
        self.record = reservations.Record(path, timeout=timeout)

    def load(self):
        return self.record.load()

    @contextlib.contextmanager
    def writing(self):
        """The record read under its lock, and what replaces it."""
        with self.record.transaction() as opened:
            yield opened


class Standalone:
    """The record as the host program keeps it, at the path QUEUEKEEPER_DEVICE_RECORD names."""
    unreadable = busy = offload_host.ReapProblem

    def __init__(self, path, timeout=30):
        self.timeout = timeout

    def load(self):
        return offload_host.device_record_whole()

    @contextlib.contextmanager
    def writing(self):
        with patch.object(offload_host, "REAP_LOCK_SECONDS", self.timeout), offload_host.record_lock():
            value = offload_host.device_record_whole()
            yield value, lambda: offload_host.replace_record(value)


class RecordContractTests(unittest.TestCase):
    """What both implementations of the device record's persistence keep: the plugin's and the host program's
    (vocaro/queuekeeper#621). Only temporary records."""
    IMPLEMENTATIONS = (Local, Standalone)

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "state"
        self.path = self.folder / "device-handoff.json"
        patcher = patch.dict(os.environ, {reservations.OVERRIDE: str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def each(self):
        """Run the body once for each implementation, from an empty folder."""
        for implementation in self.IMPLEMENTATIONS:
            for item in self.folder.glob("*"):
                item.unlink()
            with self.subTest(implementation.__name__):
                yield implementation

    def seed(self, **fields):
        self.folder.mkdir(exist_ok=True)
        value = {"vocaroDeviceHandoff": 1, "revision": 4, "devices": {"phone": {"revision": 3, "state": "reserved",
                 "ownerChatID": "a", "note": "caf\u00e9"}}, "queues": {}, "unknownSection": [1], **fields}
        self.path.write_text(json.dumps(value, indent=2) + "\n")
        return value

    def files(self):
        return sorted(item.name for item in self.folder.iterdir())

    def test_a_missing_record_reads_empty_and_the_first_write_makes_it_and_its_lock_private(self):
        for implementation in self.each():
            if self.folder.exists(): self.folder.rmdir()
            record = implementation(self.path)
            value = record.load()
            self.assertEqual((value["vocaroDeviceHandoff"], value["revision"], value["devices"]), (1, 0, {}))
            self.assertFalse(self.folder.exists(), "reading writes nothing")
            with record.writing() as (value, write):
                write()
            self.assertEqual(record.load()["revision"], 1)
            self.assertEqual(self.files(), ["device-handoff.json", "device-handoff.json.lock"])
            self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
            for item in self.folder.iterdir():
                self.assertEqual(item.stat().st_mode & 0o777, 0o600, item.name)

    def test_a_write_replaces_the_whole_record_and_keeps_what_it_did_not_change(self):
        for implementation in self.each():
            seeded = self.seed()
            with implementation(self.path).writing() as (value, write):
                value["devices"]["phone"].update(revision=4, state="testing")
                write()
            text = self.path.read_text()
            written = json.loads(text)
            updated = written.pop("updatedAt")
            self.assertIsNotNone(reservations.moment(updated))
            seeded["devices"]["phone"].update(revision=4, state="testing")
            self.assertEqual(written, {**seeded, "revision": 5})
            self.assertEqual(text, json.dumps({**written, "updatedAt": updated}, indent=2) + "\n")

    def test_a_write_syncs_the_staged_file_before_moving_it_and_its_folder_after(self):
        for implementation in self.each():
            self.seed()
            calls = []
            sync, move = os.fsync, os.replace

            def fsync(descriptor):
                calls.append("folder" if os.path.samestat(os.fstat(descriptor), self.folder.stat()) else "file")
                sync(descriptor)

            def replace(source, target):
                self.assertEqual(Path(source).parent, self.folder)
                self.assertTrue(Path(source).name.startswith(".device-handoff-"))
                calls.append("replace")
                move(source, target)
            with patch.object(os, "fsync", fsync), patch.object(os, "replace", replace):
                with implementation(self.path).writing() as (_value, write):
                    write()
            self.assertEqual(calls, ["file", "replace", "folder"])

    def test_an_interrupted_write_leaves_the_former_record_whole_and_nothing_staged(self):
        interruptions = {"sync": patch.object(os, "fsync", side_effect=OSError("interrupted")),
                         "move": patch.object(os, "replace", side_effect=OSError("interrupted")),
                         "stop": patch.object(os, "replace", side_effect=KeyboardInterrupt("interrupted"))}
        for implementation in self.each():
            for step, interruption in interruptions.items():
                with self.subTest(step=step):
                    self.seed()
                    before = self.path.read_bytes()
                    record = implementation(self.path)
                    with record.writing() as (value, write):
                        value["devices"]["phone"].update(revision=4, state="released")
                        with interruption, self.assertRaisesRegex((OSError, KeyboardInterrupt), "interrupted"):
                            write()
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual(self.files(), ["device-handoff.json", "device-handoff.json.lock"])
                    with record.writing() as (_value, write):  # The lock was let go.
                        write()

    def test_an_unreadable_or_foreign_record_is_refused_and_never_replaced(self):
        damaged = [b"{not json", b"\xff\xfe", b"[]", b'{"devices": {}}', b'{"vocaroDeviceHandoff": 2, "devices": {}}',
                   b'{"vocaroDeviceHandoff": 1, "devices": []}']
        for implementation in self.each():
            self.folder.mkdir(exist_ok=True)
            for data in damaged:
                with self.subTest(data=data):
                    self.path.write_bytes(data)
                    with self.assertRaises(implementation.unreadable):
                        implementation(self.path).load()
                    with self.assertRaises(implementation.unreadable), implementation(self.path).writing():
                        self.fail("a damaged record was opened for a change")
                    self.assertEqual(self.path.read_bytes(), data)
            self.path.unlink()
            self.path.mkdir()
            with self.assertRaises(implementation.unreadable):
                implementation(self.path).load()
            self.path.rmdir()

    def test_a_lock_held_past_the_timeout_refuses_without_writing(self):
        for implementation in self.each():
            self.seed()
            before = self.path.read_bytes()
            descriptor = os.open(self.folder / "device-handoff.json.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                record = implementation(self.path, timeout=0.05)  # fixed: the refusal is the behavior under test
                with self.assertRaisesRegex(implementation.busy, "stayed locked for 0.05s"), record.writing():
                    self.fail("the lock was held")
                self.assertEqual(record.load()["revision"], 4, "reading takes no lock")
            finally:
                os.close(descriptor)
            self.assertEqual(self.path.read_bytes(), before)

    def test_each_implementations_lock_keeps_the_other_out(self):
        self.seed()
        for holder, other in ((Local, Standalone), (Standalone, Local)):
            with self.subTest(holder.__name__), holder(self.path).writing():
                with self.assertRaises(other.busy), other(self.path, timeout=0.05).writing():
                    self.fail("both held the lock")

    def test_of_two_changes_at_one_revision_only_the_first_is_written(self):
        # An update and a release that both read revision 3, from either implementation, wait on the same lock.
        def change(implementation, state, results):
            with implementation(self.path).writing() as (value, write):
                entry = value["devices"]["phone"]
                if entry["revision"] != 3:
                    results[state] = False
                    return
                value["devices"]["phone"] = {**entry, "revision": 4, "state": state}
                write()
                results[state] = True

        for first in self.IMPLEMENTATIONS:
            for second in self.IMPLEMENTATIONS:
                with self.subTest(update=first.__name__, release=second.__name__):
                    self.seed()
                    results = {}
                    with first(self.path).writing():
                        threads = [threading.Thread(target=change, args=(first, "testing", results)),
                                   threading.Thread(target=change, args=(second, "released", results))]
                        for thread in threads: thread.start()
                    for thread in threads: thread.join(stretched(30))
                    self.assertEqual(sorted(results.values()), [False, True], results)
                    written = json.loads(self.path.read_text())
                    self.assertEqual((written["revision"], written["devices"]["phone"]["revision"]), (5, 4))
                    self.assertTrue(results[written["devices"]["phone"]["state"]])


def own_persistence(source):
    """The modules source imports to lock or replace a file of its own."""
    nodes = ast.walk(ast.parse(source))
    names = {name.name for node in nodes if isinstance(node, ast.Import) for name in node.names}
    return sorted(names & {"fcntl", "tempfile"})


class SupportedOperationTests(unittest.TestCase):
    """What a client of the record uses, rather than a private name (vocaro/queuekeeper#621)."""

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "device-handoff.json"
        self.record = reservations.Record(self.path)

    def put(self, key="phone", owner="a", revision=0):
        return self.record.modify(key, revision, lambda _current, _record: {"ownerChatID": owner,
                                                                            "state": "reserved"})

    def test_a_change_is_written_only_at_the_revision_the_caller_read(self):
        self.assertEqual(self.put()["revision"], 1)
        before = self.path.read_bytes()
        for stale in (0, 2):
            with self.assertRaisesRegex(reservations.Stale, f"at revision 1, not {stale}"):
                self.put(revision=stale)
        self.assertEqual(self.path.read_bytes(), before)

        def change(current, record):
            record["beside"] = True
            return {**current, "revision": 99, "purpose": "tests"}
        entry = self.record.modify("phone", 1, change)
        self.assertEqual((entry["revision"], entry["ownerChatID"], self.record.load()["beside"]), (2, "a", True))

    def test_ownership_is_refused_to_another_session_and_after_release(self):
        entry = self.put()
        reservations.require_owner("phone", entry, "a")
        for other, owner in ((entry, "b"), (None, "a"), ({**entry, "state": "released"}, "a")):
            with self.assertRaisesRegex(reservations.Refused, "nothing was changed"):
                reservations.require_owner("phone", other, owner)

    def test_an_update_and_a_release_at_one_revision_cannot_both_be_written(self):
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                key = f"phone{attempt}"
                entry = self.put(key)
                results = []

                def attempting(change):
                    try: change()
                    except reservations.Stale: results.append("stale")
                    else: results.append("written")
                changes = (lambda: self.record.update(key, owner="a", revision=entry["revision"], purpose="more"),
                           lambda: self.record.release(key, owner="a", revision=entry["revision"], outcome="o",
                                                       restoration="r"))
                with self.record.locked():
                    threads = [threading.Thread(target=attempting, args=(change,)) for change in changes]
                    for thread in threads: thread.start()
                for thread in threads: thread.join(stretched(30))
                self.assertEqual(sorted(results), ["stale", "written"])
                self.assertEqual(self.record.entry(key)["revision"], 2)

    def test_the_lock_refuses_after_the_records_timeout(self):
        waiting = reservations.Record(self.path, timeout=0.05)  # fixed: the refusal is the behavior under test
        with self.record.locked(), self.assertRaisesRegex(TimeoutError, "stayed locked for 0.05s; nothing was"):
            waiting.modify("phone", 0, lambda *_: {})
        self.assertFalse(self.path.exists())

    def test_a_transaction_writes_only_when_told_to(self):
        self.put()
        before = self.path.read_bytes()
        with self.record.transaction() as (record, write):
            record["declarations"] = {"phone": {}}
        self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaisesRegex(RuntimeError, "lock was let go"):
            write()
        with self.assertRaises(KeyError), self.record.transaction() as (record, write):
            record["declarations"] = record["missing"]
        self.assertEqual(self.path.read_bytes(), before)
        with self.record.transaction() as (record, write):
            record["declarations"] = {"phone": {}}
            record["devices"]["phone"].update(revision=2, uncertain=True)
            record["devices"]["tablet"] = {"revision": 1}
            write()
        self.assertEqual(self.record.load()["declarations"], {"phone": {}})
        self.assertEqual(self.record.entry("phone")["revision"], 2)

    def test_a_transaction_refuses_to_change_an_entry_behind_its_holders_revision(self):
        self.put()
        before = self.path.read_bytes()
        changes = {"changed": lambda entries: entries["phone"].update(state="released"),
                   "removed": lambda entries: entries.pop("phone"),
                   "set back": lambda entries: entries["phone"].update(revision=0)}
        for name, change in changes.items():
            with self.subTest(name), self.record.transaction() as (record, write):
                change(record["devices"])
                with self.assertRaisesRegex(reservations.Refused, "without advancing its revision"):
                    write()
            self.assertEqual(self.path.read_bytes(), before)

    def test_a_subclass_says_what_it_needs_to_by_the_public_or_the_former_name(self):
        class Public(reservations.Record):
            def check_device(self, device): raise ValueError(f"no {device}")

            def check_placement(self, key, identifier, record): raise reservations.Refused(f"elsewhere: {key}")

            def classify(self, current, entry): return {**entry, "marked": current is None}

        class Former(reservations.Record):
            def _named(self, device): raise ValueError(f"no {device}")

        for subclass in (Public, Former):
            with self.subTest(subclass.__name__), self.assertRaisesRegex(ValueError, "no X"):
                subclass(self.path).reserve("phone", owner="a", revision=0, purpose="p", release_by=later(),
                                            device="X")
        with self.assertRaisesRegex(reservations.Refused, "elsewhere: phone"):
            Public(self.path).reserve("phone", owner="a", revision=0, purpose="p", release_by=later())
        entry = Public(self.path).modify("phone", 0, lambda *_: {"state": "released"})
        self.assertTrue(entry["marked"])

    def test_the_record_has_one_lock_and_replacement_the_host_programs(self):
        message = ("reservations.py imports {} to persist the record itself: use offload_host.record_lock and "
                   "replace_record, which the standalone reaper takes too")
        found = own_persistence(Path(reservations.__file__).read_text())
        self.assertEqual(found, [], message.format(", ".join(found)))
        self.assertEqual(own_persistence("import json\nimport fcntl\n"), ["fcntl"])

    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "needs the system Python")
    def test_the_host_programs_persistence_runs_alone_on_the_system_python(self):
        program = ("import importlib.util, pathlib, sys\n"
                   "spec = importlib.util.spec_from_file_location('host', sys.argv[1])\n"
                   "host = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(host)\n"
                   "path = pathlib.Path(sys.argv[2])\n"
                   "with host.record_lock(path, 1): host.replace_record({'devices': {}}, path)\n"
                   "assert not any(name.startswith('queuekeeper') for name in sys.modules)\n")
        done = subprocess.run(["/usr/bin/python3", "-I", "-c", program, offload_host.__file__, str(self.path)],
                              capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.path.read_text())["revision"], 1)


class ForegroundCommandTests(unittest.TestCase):
    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "device-handoff.json"
        patcher = patch.dict(os.environ, {reservations.OVERRIDE: str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(reservations.OWNER, None)

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = reservations.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def test_a_project_with_only_the_desktop_plugin_has_the_command(self):
        # Unity builds on the Mac desktop plugin and on no device plugin, so `qk devices` is this plugin's.
        program = ("import json, sys\nfrom queuekeeper import plugins\nplugins.load(['queuekeeper_unity'])\n"
                   "code = plugins.COMMANDS['devices'][1](['status'], None)\n"
                   "print(json.dumps({'code': code, 'mobile': 'queuekeeper_mobile' in sys.modules}))\n")
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        found = subprocess.run([sys.executable, "-c", program], env=environment, capture_output=True, text=True,
                               timeout=stretched(60))
        self.assertEqual(found.returncode, 0, found.stderr)
        *printed, last = found.stdout.splitlines()
        self.assertEqual(json.loads(last), {"code": 0, "mobile": False})
        self.assertIn(f"Device record {self.path}", printed[0])
        self.assertTrue(any(line.startswith(f"{reservations.FOREGROUND}: free") for line in printed), printed)

    def test_status_filters_by_owner(self):
        # vocaro/queuekeeper#372, in a project with no device plugin.
        code, _output, error = self.cli("reserve", reservations.FOREGROUND, "--owner", "session-a", "--revision", "0",
                                        "--purpose", "attended Unity play mode test", "--release-by", later())
        self.assertEqual(code, 0, error)
        self.assertIn(f"{reservations.FOREGROUND}: held; owner session-a",
                      self.cli("status", "--owner", "session-a")[1])
        with patch.dict(os.environ, {reservations.OWNER: "session-a"}):
            self.assertIn(f"{reservations.FOREGROUND}: held; owner session-a", self.cli("status", "--mine")[1])
        output = self.cli("status", "--owner", "session-b")[1]
        self.assertNotIn(f"{reservations.FOREGROUND}:", output)
        self.assertIn("session-b holds no reservation in this record", output)

    def test_the_foreground_is_reserved_checked_and_released(self):
        code, output, error = self.cli("reserve", reservations.FOREGROUND, "--owner", "session-a", "--revision", "0",
                                       "--purpose", "attended Unity play mode test", "--release-by", later())
        self.assertEqual(code, 0, error)
        revision = json.loads(output)["revision"]
        code, output, error = self.cli("check", "--owner", "session-a")
        self.assertEqual(code, 0, error)
        self.assertIn("held by session-a for attended Unity play mode test", output)
        code, output, _error = self.cli("status")
        self.assertIn(f"{reservations.FOREGROUND}: held; owner session-a", output)
        code, output, error = self.cli("release", reservations.FOREGROUND, "--owner", "session-a", "--revision",
                                       str(revision), "--outcome", "passed", "--restoration", "verified",
                                       "--frontmost", "restored")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["condition"], "released")
        code, _output, error = self.cli("check", "--owner", "session-a")
        self.assertEqual(code, 2)
        self.assertIn(f"nobody holds {reservations.FOREGROUND}", error)

    def test_a_held_foreground_is_recovered_by_the_owner(self):
        entry = reservations.Record().reserve(reservations.FOREGROUND, owner="session-a", revision=0,
                                              purpose="attended test", release_by=later())
        code, output, error = self.cli("recover", reservations.FOREGROUND, "--by", "owner", "--revision",
                                       str(entry["revision"]), "--verified", "the screen was checked")
        self.assertEqual(code, 0, error)
        recovered = json.loads(output)
        self.assertEqual(recovered["condition"], "released")
        self.assertEqual(recovered["entry"]["recovery"]["verified"], "the screen was checked")

    def test_a_window_is_recorded_only_on_the_creators_foreground_revision(self):
        record = reservations.Record()
        key = reservations.FOREGROUND
        entry = record.reserve(key, owner="creator", revision=0, purpose="window test", release_by=later())
        revision = str(entry["revision"])
        window = ("--pid", "42", "--start", "observed start", "--token", "window-7")
        with patch.object(reservations, "process_start", return_value="other start"):
            code, _output, error = self.cli("record-window", "--owner", "creator", "--revision", revision, *window)
            self.assertEqual(code, 2)
            self.assertIn("no longer has the recorded process start", error)
        self.assertEqual(record.entry(key), entry)
        with patch.object(reservations, "process_start", return_value="observed start"):
            code, _output, error = self.cli("record-window", "--owner", "another-run", "--revision", revision, *window)
            self.assertEqual(code, 2)
            self.assertIn("is held by creator", error)
            self.assertEqual(record.entry(key), entry)
            code, output, error = self.cli("record-window", "--owner", "creator", "--revision", revision, *window)
            self.assertEqual(code, 0, error)
            recorded = json.loads(output)["entry"]
        self.assertEqual(recorded["openedWindows"], [{"pid": 42, "start": "observed start", "token": "window-7"}])
        released = record.release(key, owner="creator", revision=recorded["revision"], outcome="passed",
                                  restoration="verified", frontmost="restored")
        next_lease = record.reserve(key, owner="creator", revision=released["revision"],
                                    purpose="new window test", release_by=later())
        code, _output, error = self.cli("record-window", "--owner", "creator", "--revision", revision, *window)
        self.assertEqual(code, 2)
        self.assertIn("is at revision", error)
        self.assertNotIn("openedWindows", record.entry(key))
        self.assertEqual(record.entry(key), next_lease)

    def test_general_record_changes_cannot_forge_a_window_record(self):
        record = reservations.Record()
        key = reservations.FOREGROUND
        with self.assertRaisesRegex(ValueError, "the record writes openedWindows itself"):
            record.reserve(key, owner="creator", revision=0, purpose="window test", release_by=later(),
                           details={"openedWindows": []})
        entry = record.reserve(key, owner="creator", revision=0, purpose="window test", release_by=later())
        with self.assertRaisesRegex(ValueError, "the record writes openedWindows itself"):
            record.update(key, owner="creator", revision=entry["revision"], openedWindows=[])
        self.assertEqual(record.entry(key), entry)

    def test_device_actions_are_not_offered_without_a_device_plugin(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()) as error:
            reservations.main(["take", "iPhone"])
        self.assertIn("invalid choice: 'take'", error.getvalue())


class AbandonedTests(unittest.TestCase):
    """What an automatic recovery of a run's foreground needs proven before it acts (vocaro/queuekeeper#496)."""
    OWNER = "queuekeeper 4242 on Second"

    def setUp(self):
        for patcher in (patch.object(reservations, "takes_foreground", return_value=True),
                        patch.object(reservations.offload_host, "mac_name", return_value="Second"),
                        patch.object(reservations, "process_start", side_effect=lambda pid: {
                            os.getpid(): "now", 99: "Wed Dec  9 17:00:00 2026"}.get(pid)),
                        patch.object(reservations, "carriers", return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.entry = {"ownerChatID": self.OWNER, "state": "reserved", "activeRun": True, "hostProcessIdentifier": 4242,
                      "hostProcessStart": "Wed Dec  9 17:17:42 2026", "reservedAt": "2026-12-10T01:17:44+00:00",
                      "uncertain": True}

    def test_a_queuekeeper_run_whose_work_stopped_is_abandoned(self):
        self.assertIsNone(reservations.abandoned(self.entry))

    def test_each_thing_its_work_may_still_do_keeps_it(self):
        cases = [
            ({}, {"takes_foreground": False}, "workstation"),
            ({"activeRun": False}, {}, "no run whose process can be checked"),
            ({"ownerChatID": "a session"}, {}, "not by a queuekeeper run on this Mac"),
            ({"uncertainReason": "termination unconfirmed"}, {}, "not only a restoration"),
            ({"hostProcessIdentifier": os.getpid(), "hostProcessStart": "now",
              "ownerChatID": f"queuekeeper {os.getpid()} on Second"}, {}, "still runs"),
            ({"ownedProcesses": [{"pid": 99, "start": "Wed Dec  9 17:00:00 2026"}]}, {}, "own processes 99 still run"),
            ({}, {"carriers": [7, 8]}, "processes 7, 8 still carry its lease"),
            ({}, {"carriers": None}, "environments could not be read"),
            ({"automaticRecovery": {"failed": "VoiceOver did not reach off", "identity": [
                "2026-12-10T01:17:44+00:00", 4242, "Wed Dec  9 17:17:42 2026"]}}, {}, "recovery failed: VoiceOver"),
            ({"automaticRecovery": {"pid": 99, "start": "Wed Dec  9 17:00:00 2026", "identity": [
                "2026-12-10T01:17:44+00:00", 4242, "Wed Dec  9 17:17:42 2026"]}}, {}, "process 99 is recovering it"),
            ({"automaticRecovery": {"pid": 98, "start": "gone", "identity": [
                "2026-12-10T01:17:44+00:00", 4242, "Wed Dec  9 17:17:42 2026"]}}, {}, "ended without a result"),
        ]
        for change, patched, words in cases:
            with self.subTest(words), contextlib.ExitStack() as stack:
                for name, value in patched.items():
                    stack.enter_context(patch.object(reservations, name, return_value=value))
                self.assertIn(words, reservations.abandoned({**self.entry, **change}) or "")
        # A claim for another holding of the entry says nothing of this one.
        self.assertIsNone(reservations.abandoned({**self.entry, "automaticRecovery": {"failed": "x", "identity": []}}))

    def test_only_a_processs_environment_carries_the_lease_never_its_words(self):
        marker = f"{reservations.OWNER}={self.OWNER}"
        me = os.getpid()
        plain = f"{me} python3 -m unittest\n10 grep {marker}\n11 sleep 60\n12 sleep 60\n13 sleep 60\n"
        shown = (f"{me} python3 -m unittest {reservations.OWNER}=mine\n10 grep {marker} HOME=/Users/x\n"
                 f"11 sleep 60 HOME=/Users/x {marker} PATH=/bin\n12 sleep 60 {marker}x PATH=/bin\n13 sleep 60 {marker}\n")
        with patch.object(reservations.offload_host, "listing", side_effect=[plain, shown]):
            self.assertEqual(CARRIERS(self.OWNER), [11, 13])
        # A listing that failed, or showed nothing, proves nothing.
        for failed in (None, ""):
            with self.subTest(failed=failed), patch.object(reservations.offload_host, "listing",
                                                           side_effect=[plain, failed]):
                self.assertIsNone(CARRIERS(self.OWNER))


# setUp stands carriers in for every other test of this class.
CARRIERS = reservations.carriers


if __name__ == "__main__":
    unittest.main()
