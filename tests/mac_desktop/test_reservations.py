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
import pwd
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from host_isolation import stretched
from test_support import desktop_host  # noqa: F401  The foreground lane test runs the registered plugin.
from test_support.devices import DUO, PHONE, TABLET, Later, approval, live
from queuekeeper import cli, config, offload_host
from queuekeeper.resources import process_start
from queuekeeper_mac_desktop import reservations


def scratch():
    """A test directory outside /private/tmp, which the record refuses, even when TMPDIR is there."""
    base = Path(tempfile.gettempdir())
    if reservations.restart_emptied(base) and sys.platform == "darwin":
        base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
    return tempfile.TemporaryDirectory(dir=base)


def later(minutes=30):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


SOURCE = Path(__file__).resolve().parents[2] / "src/python"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DENY_PS = '(version 1)(allow default)(deny process-exec (literal "/bin/ps"))'

# A writer of one entry, in a process of its own; "unlocked" is the negative control.
WRITER = r"""
import contextlib, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from queuekeeper_mac_desktop import reservations
path, key, ready, count, mode, release_by, window, wait = sys.argv[2:10]
record = reservations.Record(path, timeout=float(wait))
if mode == "unlocked":
    record.locked = contextlib.nullcontext
load = record.load
def composing():
    value = load()
    time.sleep(float(window))
    return value
record.load = composing
Path(ready, key).touch()
while len(list(Path(ready).iterdir())) < int(count):
    time.sleep(0.005)
record.reserve(key, owner=key, revision=0, purpose="concurrent claim", release_by=release_by)
"""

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

    def test_a_subclass_says_what_it_needs_to_by_its_hooks(self):
        class Kinds(reservations.Record):
            def check_device(self, device): raise ValueError(f"no {device}")

            def check_placement(self, key, identifier, record): raise reservations.Refused(f"elsewhere: {key}")

            def classify(self, current, entry): return {**entry, "marked": current is None}

        with self.assertRaisesRegex(ValueError, "no X"):
            Kinds(self.path).reserve("phone", owner="a", revision=0, purpose="p", release_by=later(), device="X")
        with self.assertRaisesRegex(reservations.Refused, "elsewhere: phone"):
            Kinds(self.path).reserve("phone", owner="a", revision=0, purpose="p", release_by=later())
        entry = Kinds(self.path).modify("phone", 0, lambda *_: {"state": "released"})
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


class RecordTests(unittest.TestCase):
    """The record and its command line with no device plugin's help: it takes any name for a device. Moved here from
    the Apple tests (vocaro/queuekeeper#622).

    Its reservation of a physical device is what a record that operates the device keeps, so these stand in for that
    plugin's word (cannot_operate). The base record's own refusal is PhysicalDeviceRefusalTests'."""

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "device-handoff.json"
        self.record = reservations.Record(self.path)
        for patcher in (patch.dict(os.environ, {reservations.OVERRIDE: str(self.path)}),
                        patch.object(reservations.Record, "cannot_operate", lambda self, key, entry: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Run as on the owner's Mac, whatever runs the tests.
        for name in ("RUNNER_ENVIRONMENT", reservations.OWNER):
            os.environ.pop(name, None)

    def reserve(self, key="iPhone", owner="session-a", revision=0, **options):
        return self.record.reserve(key, owner=owner, revision=revision, purpose="bounded UI test",
                                   release_by=options.pop("release_by", later()), **options)

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = reservations.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def foreground(self, owner="session-a", revision=0, **options):
        return self.record.reserve(reservations.FOREGROUND, owner=owner, revision=revision, purpose="attended Mac XCUITest",
                                   release_by=options.pop("release_by", later()), **options)

    def test_the_default_record_survives_a_restart_and_ignores_a_session_home_or_tmpdir(self):
        # The account's real home, which a restart leaves alone: only the path is made, and nothing there is read.
        account = Path(host_isolation.GETPWUID(os.getuid()).pw_dir)
        with patch.dict(os.environ, {"HOME": str(self.root), "TMPDIR": str(self.root)}), \
                patch.object(pwd, "getpwuid", host_isolation.GETPWUID):
            del os.environ[reservations.OVERRIDE]
            chosen = reservations.record_path()
        base = "Library/Application Support" if sys.platform == "darwin" else ".local/state"
        self.assertEqual(chosen, account / base / "queuekeeper/device-handoff.json")
        self.assertFalse(reservations.restart_emptied(chosen))
        temporary = [Path(tempfile.gettempdir()).resolve()]
        if sys.platform == "darwin":
            temporary.append(Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()).resolve())
        for directory in temporary:
            self.assertNotIn(directory, chosen.resolve().parents)

    def test_locations_a_restart_empties_are_refused(self):
        for path in ["/private/tmp/shared-device-handoff.json", "/tmp/exampleproject-example-project-device-handoff.json"]:
            with self.subTest(path):
                with self.assertRaisesRegex(ValueError, "emptied by a restart"):
                    reservations.Record(path)
                with patch.dict(os.environ, {reservations.OVERRIDE: path}):
                    code, _output, error = self.cli("status")
                self.assertEqual(code, 2)
                self.assertIn("emptied by a restart", error)
        self.assertEqual(reservations.Record().path, self.path)

    def concurrent_claims(self, mode, count=4):
        ready = self.root / f"ready-{mode}"
        ready.mkdir()
        path = self.root / f"{mode}.json"
        # The window in which a writer composes its change stretches by load, so that unlocked writers still overlap.
        window = stretched(0.3)
        # Locked writers take turns, so the last waits out every other's window: its lock timeout, which only catches
        # a hang, is all of them plus a stretched margin, not Record's fixed 30 s, which a loaded host outlasts (#230).
        wait = count * window + stretched(30)
        writers = [subprocess.Popen([sys.executable, "-c", WRITER, str(SOURCE), str(path), f"device-{index}",
                                     str(ready), str(count), mode, later(), str(window), str(wait)],
                                    stderr=subprocess.PIPE, text=True)
                   for index in range(count)]
        errors = [writer.communicate(timeout=stretched(60))[1] for writer in writers]
        self.assertEqual([writer.returncode for writer in writers], [0] * count, errors)
        return reservations.Record(path).load()

    def test_concurrent_writers_keep_every_entry_and_without_the_lock_lose_some(self):
        record = self.concurrent_claims("locked")
        self.assertEqual(sorted(record["devices"]), [f"device-{index}" for index in range(4)])
        self.assertEqual(record["revision"], 4)
        # Negative control: the same claims without the lock overwrite each other, so a loss is visible.
        self.assertLess(len(self.concurrent_claims("unlocked")["devices"]), 4)

    def test_a_stale_revision_or_another_owner_changes_nothing(self):
        peer = self.reserve("iPad", owner="session-b")
        first = self.reserve(device=PHONE)
        second = self.record.update("iPhone", owner="session-a", revision=first["revision"], run="smallest case")
        before = self.path.read_bytes()
        with self.assertRaises(reservations.Stale):
            self.record.update("iPhone", owner="session-a", revision=first["revision"], run="stale read")
        with self.assertRaises(reservations.Stale):
            self.reserve(owner="session-c", revision=0)
        with self.assertRaisesRegex(reservations.Refused, "not held by session-b"):
            self.record.update("iPhone", owner="session-b", revision=second["revision"], run="taken")
        with self.assertRaisesRegex(reservations.Refused, "held by session-a"):
            self.reserve(owner="session-b", revision=second["revision"])
        with self.assertRaisesRegex(ValueError, "ownerChatID"):
            self.record.update("iPhone", owner="session-a", revision=second["revision"], ownerChatID="session-b")
        self.assertEqual(self.path.read_bytes(), before)
        third = self.record.update("iPhone", owner="session-a", revision=second["revision"], run="current read")
        self.assertEqual(third["revision"], second["revision"] + 1)
        self.assertEqual(self.record.entry("iPad"), peer)

    def test_a_passed_deadline_releases_nothing(self):
        entry = self.reserve()
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], expectedReleaseBy=past)
        self.assertEqual(reservations.condition(entry), "held")
        with self.assertRaisesRegex(reservations.Refused, "held by session-a"):
            self.reserve(owner="session-b", revision=entry["revision"])
        code, output, _error = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("overdue, which releases nothing", output)
        with self.assertRaisesRegex(ValueError, "future"):
            self.reserve("iPad", release_by=past)

    def test_a_vanished_run_is_an_orphan_that_an_attended_recovery_releases(self):
        # Status and take would end such a run by themselves, keeping the reservation (test_device_upkeep); the
        # record's own recover releases it.
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        entry = self.reserve(device=PHONE)
        with self.assertRaisesRegex(ValueError, "hostProcessIdentifier"):
            self.record.update("iPhone", owner="session-a", revision=entry["revision"], activeRun=True)
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], state="testing",
                                   activeRun=True, hostProcessIdentifier=child.pid)
        self.assertEqual(reservations.condition(entry), "active")
        with self.assertRaisesRegex(reservations.Refused, "active run"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        with self.assertRaisesRegex(reservations.Refused, "still running"):
            self.record.recover("iPhone", by="session-b", revision=entry["revision"], verified="nothing yet")
        child.kill()
        child.wait()
        self.assertEqual(reservations.condition(entry), "orphan")
        with self.assertRaisesRegex(reservations.Refused, "orphan"):
            self.reserve(owner="session-b", revision=entry["revision"])
        released = self.record.recover("iPhone", by="session-b", revision=entry["revision"],
                                       verified="no owned processes on the device; VoiceOver as recorded")
        self.assertEqual((released["state"], released["lastOwnerChatID"]), ("released", "session-a"))
        self.assertEqual(released["recovery"]["condition"], "orphan")
        self.reserve(owner="session-b", revision=released["revision"])

    def test_explicit_uncertainty_without_a_known_pid_cannot_be_auto_released(self):
        entry = self.reserve()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"],
                                   uncertain=True, run={"uncertainty": "launch may have completed without its PID"})
        before = self.path.read_bytes()
        with self.assertRaisesRegex(reservations.Refused, "unresolved uncertainty"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"],
                                outcome="caller ended", restoration="no PID was observed")
        self.assertEqual(self.path.read_bytes(), before)
        recovered = self.record.recover("iPhone", by="owner", revision=entry["revision"],
                                        verified="exact executable census is empty and request ended")
        self.assertEqual(recovered["state"], "released")
        self.assertNotIn("uncertain", recovered)
        self.assertIn("without its PID", recovered["run"]["uncertainty"])

    def test_unverified_restoration_keeps_the_device_until_its_owner_releases_it(self):
        entry = self.reserve()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], state="restoration-unverified")
        self.assertEqual(reservations.condition(entry), "uncertain")
        with self.assertRaisesRegex(reservations.Refused, "uncertain"):
            self.reserve(owner="session-b", revision=entry["revision"])
        for change in [{"uncertain": False}, {"state": "released"}]:
            with self.assertRaises(ValueError):
                self.record.update("iPhone", owner="session-a", revision=entry["revision"], **change)
        with self.assertRaisesRegex(ValueError, "outcome"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="", restoration="")
        released = self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="Xcode exit 0",
                                       restoration="VoiceOver as recorded; no owned processes")
        self.assertEqual(reservations.condition(released), "released")
        self.assertIsNone(released["ownerChatID"])
        self.assertEqual(released["lastOwnerChatID"], "session-a")

    def test_a_held_lock_refuses_after_its_timeout_without_writing(self):
        self.reserve()
        before = self.path.read_bytes()
        descriptor = os.open(self.record.lock, os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        waiting = reservations.Record(self.path, timeout=0.1)  # fixed: the refusal at 0.1 s is the behavior under test
        with self.assertRaisesRegex(TimeoutError, "nothing was changed"):
            waiting.update("iPhone", owner="session-a", revision=1, run="blocked")
        self.assertEqual(self.path.read_bytes(), before)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        self.assertEqual(waiting.update("iPhone", owner="session-a", revision=1, run="after")["revision"], 2)

    def test_an_unreadable_or_foreign_record_is_never_replaced(self):
        for text in ["{not json", json.dumps({"devices": {}})]:
            with self.subTest(text):
                self.path.write_text(text)
                with self.assertRaises(reservations.Refused):
                    self.reserve()
                self.assertEqual(self.path.read_text(), text)

    def test_status_lists_the_mac_foreground_entry_free_then_with_its_holder_and_window(self):
        self.assertIn(f"{reservations.FOREGROUND}: free; agree a window with the owner, then reserve it until the window "
                      f"ends: `qk devices take {reservations.FOREGROUND} --owner SESSION", self.cli("status")[1])
        entry = self.foreground()
        self.assertNotIn("device", entry)
        self.assertNotIn("approval", entry)
        code, output, _error = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn(f"{reservations.FOREGROUND}: held; owner session-a, state reserved, expected release "
                      f"{entry['expectedReleaseBy']}", output)
        self.assertNotIn("approved by", output)

    def held_by(self, pid, start, due):
        """A reserved simulator whose holder and expected release are these."""
        entry = reservations.Record(self.path).reserve("Pool iPhone 1", owner="session-a", revision=0, purpose="tests",
                                                  release_by=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), device=DUO)
        record = json.loads(self.path.read_text())
        record["devices"]["Pool iPhone 1"].update(holderProcess={"pid": pid, "start": start}, expectedReleaseBy=due)
        self.path.write_text(json.dumps(record))
        return entry

    def test_status_names_a_held_entry_whose_process_is_gone_and_whose_release_has_passed(self):
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        entry = self.held_by(gone.pid, "Thu Jan  1 00:00:00 2026", "2026-01-01T00:00:00+00:00")
        before = self.path.read_bytes()
        output = self.cli("status")[1]
        self.assertIn(f"Recoverable: Pool iPhone 1 stays held for owner session-a, though its process {gone.pid} is gone",
                      output)
        self.assertIn(f"python3 {shlex.quote(str(config.TOOLKIT_ROOT / 'bin/qk'))} "
                      f"--project {shlex.quote(str(config.TOOLKIT_ROOT))} devices recover "
                      f"'Pool iPhone 1' --by SESSION --revision {entry['revision']} --verified 'WHAT YOU CHECKED'", output)
        self.assertEqual(self.path.read_bytes(), before, "status changes nothing")

    def test_a_recovery_with_a_host_runs_in_that_macs_login_shell_and_never_here(self):
        # As `qk admissions recover --host` does (vocaro/queuekeeper#145): a command given to ssh itself finds the
        # system's python3, which is too old to start qk (vocaro/queuekeeper#167).
        from queuekeeper import remote
        entry = self.reserve("Pool iPhone 1")
        before = self.path.read_bytes()
        arguments = ("recover", "--host", "worker", "Pool iPhone 1", "--by", "session-b", "--revision",
                     str(entry["revision"]), "--verified", "its simulator; is shut down")
        for status in (0, 2):
            with self.subTest(status=status), patch.object(remote.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], status, stdout="the entry there\n", stderr="devices: said there\n")) as run:
                self.assertEqual(self.cli(*arguments), (status, "the entry there\n", "devices: said there\n"))
                command = run.call_args.args[0]
                self.assertEqual(command[-2], "worker")
                self.assertEqual(command[-1], remote.login(
                    'case "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}" in /*) ;; '
                    '*) echo "QUEUEKEEPER_CHECKOUTS_DIR must be absolute" >&2; exit 1 ;; esac; '
                    'python3 "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper"/bin/qk '
                    '--project "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper" devices '
                    f"recover 'Pool iPhone 1' --by session-b --revision {entry['revision']} "
                    "--verified 'its simulator; is shut down'"))
                self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        for failure in (OSError("no ssh"), subprocess.TimeoutExpired("ssh", 180)):
            with self.subTest(failure=failure), patch.object(remote, "ssh", side_effect=failure):
                code, _output, error = self.cli(*arguments)
                self.assertEqual(code, 2)
                self.assertIn("devices:", error)
        self.assertEqual(self.path.read_bytes(), before, "nothing is recovered in this Mac's record")

    def test_recovery_hints_pass_an_option_like_reservation_key_to_either_macs_parser(self):
        from queuekeeper import remote

        key = "-phone"
        code, output, error = self.cli("reserve", "--owner", "session-a", "--revision", "0", "--purpose", "test",
                                       "--release-by", later(), "--", key)
        self.assertEqual(code, 0, error)
        revision = json.loads(output)["entry"]["revision"]
        before = self.path.read_bytes()

        def arguments(host=None):
            command = offload_host.recover_command(key, revision, host=host, toolkit=config.TOOLKIT_ROOT)
            words = shlex.split(command)
            return words[words.index("devices") + 1:]

        def assert_recovery_arguments(args):
            self.assertEqual((args.action, args.key, args.by, args.revision, args.verified, args.host),
                             ("recover", key, "SESSION", revision, "WHAT YOU CHECKED", None))

        with patch.object(reservations, "act", return_value=0) as act:
            code, _output, error = self.cli(*arguments())
            self.assertEqual(code, 0, error)
            assert_recovery_arguments(act.call_args.args[0])

        def receive(host, words, **_options):
            self.assertEqual((host, words[0]), ("worker", "devices"))
            with patch.object(reservations, "act", return_value=0) as act:
                status, _output, error = self.cli(*(str(word) for word in words[1:]))
                self.assertEqual(status, 0, error)
                assert_recovery_arguments(act.call_args.args[0])
            return status

        with patch.object(remote, "toolkit_qk", side_effect=receive) as send:
            code, _output, error = self.cli(*arguments("worker"))
            self.assertEqual(code, 0, error)
            send.assert_called_once()
        self.assertEqual(self.path.read_bytes(), before)

    def test_remote_recovery_preserves_dash_leading_values_and_a_quoted_key(self):
        from queuekeeper import remote

        key = "-Owner's iPad (Wi-Fi)"
        by = "-owner"
        verified = "- owner verified shutdown; device is offline"
        unchecked = "- Mac's connection is gone"
        command = offload_host.recover_command(key, 7, shlex.quote(verified), host="worker",
                                                       toolkit=config.TOOLKIT_ROOT)
        words = shlex.split(command)
        arguments = words[words.index("devices") + 1:]
        arguments[arguments.index("--by"):arguments.index("--by") + 2] = [f"--by={by}"]
        arguments[arguments.index("--verified"):arguments.index("--verified") + 2] = [f"--verified={verified}"]
        arguments.insert(arguments.index("--"), f"--offload-unchecked={unchecked}")

        def receive(host, script, **_options):
            self.assertEqual(host, "worker")
            words = shlex.split(script)
            with patch.object(reservations, "act", return_value=0) as act:
                status, output, error = self.cli(*words[words.index("devices") + 1:])
                self.assertEqual(status, 0, error)
                args = act.call_args.args[0]
                self.assertEqual((args.action, args.key, args.by, args.revision, args.verified, args.offload_unchecked,
                                  args.host), ("recover", key, by, 7, verified, unchecked, None))
            return subprocess.CompletedProcess([], status, stdout=output, stderr=error)

        with patch.object(remote, "ssh", side_effect=receive) as send:
            self.assertEqual(self.cli(*arguments), (0, "", ""))
            send.assert_called_once()

    def test_status_does_not_name_a_live_holder_or_a_release_not_yet_due(self):
        start = process_start(os.getpid())
        self.held_by(os.getpid(), start, "2026-01-01T00:00:00+00:00")
        self.assertNotIn("Recoverable", self.cli("status")[1])
        self.path.unlink()
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.held_by(gone.pid, "Thu Jan  1 00:00:00 2026", due)
        self.assertNotIn("Recoverable", self.cli("status")[1])

    def test_status_says_when_it_cannot_tell(self):
        with patch.object(reservations.offload_host, "listing", return_value=None):
            self.assertIn("could not be listed", self.cli("status")[1])

    def test_a_second_foreground_reservation_is_refused(self):
        entry = self.foreground()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(reservations.Refused, "held by session-a"):
            self.foreground(owner="session-b", revision=entry["revision"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_the_foreground_is_taken_with_one_command_that_names_no_device(self):
        # vocaro/queuekeeper#681: first when it was never reserved, then from a released entry.
        for revision in (1, 3):
            with self.subTest(revision=revision):
                until = later()
                code, output, error = self.cli("take", reservations.FOREGROUND, "--owner", "session-a", "--purpose",
                                               "file a report", "--release-by", until, "--wait", "0")
                self.assertEqual(code, 0, error)
                self.assertIn("always ask-first", error)
                self.assertIn("set --release-by to the end of the time agreed", error)
                self.assertNotIn("--device", error)
                said = json.loads(output)
                self.assertEqual((said["use"], said["revision"], said["entry"]["ownerChatID"],
                                  said["entry"]["expectedReleaseBy"]), ("ask", revision, "session-a", until))
                self.assertNotIn("device", said["entry"])
                self.assertEqual(self.cli("check", "--owner", "session-a")[0], 0)
                code, _output, error = self.cli("take", reservations.FOREGROUND, "--owner", "session-b", "--purpose", "p",
                                                "--release-by", later(), "--wait", "0")
                self.assertEqual(code, 2)
                self.assertIn("stayed held or claimed by session-a", error)
                self.assertEqual(reservations.waiting(self.record.load(), reservations.FOREGROUND), [])
                self.record.release(reservations.FOREGROUND, owner="session-a", revision=revision, outcome="o",
                                    restoration="r", frontmost="restored")
        self.assertIn(f"`qk devices take {reservations.FOREGROUND} --owner SESSION", self.cli("status")[1])

    def test_a_foreground_take_past_the_agreed_window_reserves_nothing(self):
        code, _output, error = self.cli("take", reservations.FOREGROUND, "--owner", "s", "--purpose", "p",
                                        "--release-by", later(-1), "--wait", "0")
        self.assertEqual(code, 2)
        self.assertIn("must be a future", error)
        self.assertIsNone(self.record.entry(reservations.FOREGROUND))
        self.assertEqual(reservations.waiting(self.record.load(), reservations.FOREGROUND), [])

    def test_a_foreground_reservation_records_no_approval_and_none_can_be_added(self):
        # The owner's decision of 2026-11-06 (#207): mac-foreground is scheduled as the devices are.
        invalid = [({"approval": approval()}, f"a reservation of {reservations.FOREGROUND} records no approval"),
                   ({"approval": approval(until="released")}, "records no approval"),
                   ({"device": PHONE}, "names no device")]
        for options, message in invalid:
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.foreground(**options)
        self.assertFalse(self.path.exists())
        code, _output, error = self.cli("reserve", reservations.FOREGROUND, "--owner", "s", "--revision", "0", "--purpose",
                                        "p", "--release-by", later(), "--approved-by", "owner", "--approved-at",
                                        later(-1), "--approved-until", later(60), "--approval-words", "until 6")
        self.assertEqual(code, 2)
        self.assertIn("records no approval", error)
        self.assertFalse(self.path.exists())
        code, output, error = self.cli("reserve", reservations.FOREGROUND, "--owner", "s", "--revision", "0", "--purpose",
                                       "p", "--release-by", later())
        self.assertEqual(code, 0, error)
        self.assertNotIn("approval", json.loads(output)["entry"])
        self.path.unlink()
        entry = self.foreground(release_by=later(600))
        for change in [{"approval": approval(until=later(600))}, {"ownedProcesses": []}]:
            with self.subTest(change=sorted(change)), self.assertRaisesRegex(ValueError, "itself"):
                self.record.update(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], **change)
        code, _output, error = self.cli("update", reservations.FOREGROUND, "--owner", "session-a", "--revision",
                                        str(entry["revision"]), "--set", f"approval={json.dumps(approval())}")
        self.assertEqual(code, 2)
        self.assertIn("itself", error)

    def test_a_passed_window_releases_nothing_and_refuses_foreground_work_on_this_mac(self):
        entry = self.foreground()
        self.assertEqual(reservations.require_foreground("session-a")["ownerChatID"], "session-a")
        self.assertEqual(self.cli("check", "--owner", "session-a")[1].strip(),
                         f"{reservations.FOREGROUND}: held by session-a for attended Mac XCUITest, expected release "
                         f"{entry['expectedReleaseBy']}")
        with patch.object(reservations, "datetime", Later):
            self.assertEqual(reservations.condition(self.record.entry(reservations.FOREGROUND)), "held")
            with self.assertRaisesRegex(reservations.Refused, f"window agreed for {reservations.FOREGROUND} ended at"):
                reservations.require_foreground("session-a")
            self.assertEqual(self.cli("check", "--owner", "session-a")[0], 2)
            with self.assertRaisesRegex(reservations.Refused, "held by session-a"):
                self.foreground(owner="session-b", revision=entry["revision"], release_by=later(300))
            output = self.cli("status")[1]
        self.assertIn("overdue, which releases nothing", output)
        self.assertIn("its window has ended; foreground actions are refused", output)

    def test_an_older_foreground_reservation_stops_once_its_recorded_approval_ends(self):
        self.foreground(release_by=later(120))
        value = json.loads(self.path.read_text())
        value["devices"][reservations.FOREGROUND]["approval"] = approval(at=later(-90), until=later(-30))
        self.path.write_text(json.dumps(value))
        with self.assertRaisesRegex(reservations.Refused, f"approval of {reservations.FOREGROUND} ended at"):
            reservations.require_foreground("session-a")
        self.assertIn("approval ended; foreground actions are refused", self.cli("status")[1])

    def test_the_foreground_check_refuses_other_sessions_and_orphans_on_any_runner(self):
        with self.assertRaisesRegex(reservations.Refused, "nobody holds"):
            reservations.require_foreground("session-a")
        entry = self.foreground()
        for owner, message in [("session-b", "held by session-a"), (None, "name the session")]:
            with self.subTest(owner=owner), self.assertRaisesRegex(reservations.Refused, message):
                reservations.require_foreground(owner)
        self.assertEqual(self.cli("check", "--owner", "session-a")[0], 0)
        self.assertEqual(self.cli("check", "--owner", "session-b")[0], 2)
        with patch.dict(os.environ, {reservations.OWNER: "session-a"}):
            self.assertEqual(self.cli("check")[0], 0)
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.record.update(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], state="testing",
                           activeRun=True, hostProcessIdentifier=child.pid)
        self.assertEqual(reservations.require_foreground("session-a")["state"], "testing")
        child.kill()
        child.wait()
        with self.assertRaisesRegex(reservations.Refused, "orphan"):
            reservations.require_foreground("session-a")
        # A GitHub-hosted runner once passed without a reservation; no runner does now.
        with patch.dict(os.environ, {"RUNNER_ENVIRONMENT": "github-hosted"}), \
             self.assertRaisesRegex(reservations.Refused, "held by session-a"):
            reservations.require_foreground("session-b")

    @unittest.skipUnless(Path(SANDBOX_EXEC).exists(), "no sandbox-exec to deny ps with")
    def test_a_sandboxed_runner_that_may_not_start_ps_still_checks_an_active_runs_foreground(self):
        # As queuekeeper holds another Mac's foreground: the entry's active run is a live process. A
        # sandboxed XCTest runner then checks it, and its sandbox refuses to start ps.
        entry = self.foreground()
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.record.update(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], state="testing",
                           activeRun=True, hostProcessIdentifier=child.pid)
        check = ("import subprocess\nfrom queuekeeper_mac_desktop import reservations\n"
                 "try:\n    subprocess.run(['ps', '-p', '1'], capture_output=True)\n    print('ps ran')\n"
                 "except PermissionError:\n    print('ps refused')\n"
                 "try:\n    print(reservations.require_foreground('session-a')['state'])\n"
                 "except reservations.Refused as refused:\n    print('refused:', refused)\n")

        def sandboxed():
            environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath(), reservations.OVERRIDE: str(self.path)}
            return subprocess.run([SANDBOX_EXEC, "-p", DENY_PS, sys.executable, "-c", check], env=environment,
                                  capture_output=True, text=True, timeout=stretched(60))

        found = sandboxed()
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertEqual(found.stdout.splitlines(), ["ps refused", "testing"])
        child.kill()
        child.wait()
        found = sandboxed()
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertEqual(found.stdout.splitlines()[0], "ps refused")
        self.assertRegex(found.stdout.splitlines()[1], "^refused: .*orphan")

    def test_release_waits_for_owned_processes_and_records_the_frontmost_restoration(self):
        entry = self.foreground()
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with self.assertRaisesRegex(reservations.Refused, "not running"):
            self.record.update(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], own=[99999999])
        code, output, _error = self.cli("update", reservations.FOREGROUND, "--owner", "session-a",
                                        "--revision", str(entry["revision"]), "--own", str(child.pid))
        self.assertEqual(code, 0)
        entry = json.loads(output)["entry"]
        self.assertEqual([item["pid"] for item in entry["ownedProcesses"]], [child.pid])
        with self.assertRaisesRegex(reservations.Refused, "still running"):
            self.record.release(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], outcome="o",
                                restoration="r", frontmost="restored")
        with self.assertRaisesRegex(reservations.Refused, "still running"):
            self.record.recover(reservations.FOREGROUND, by="session-b", revision=entry["revision"], verified="v")
        child.kill()
        child.wait()
        with self.assertRaisesRegex(ValueError, "frontmost"):
            self.record.release(reservations.FOREGROUND, owner="session-a", revision=entry["revision"], outcome="o",
                                restoration="r")
        code, output, _error = self.cli("release", reservations.FOREGROUND, "--owner", "session-a", "--revision",
                                        str(entry["revision"]), "--outcome", "UI tests passed", "--restoration",
                                        "Keyboard Navigation and VoiceOver as recorded", "--frontmost", "not-ours")
        self.assertEqual(code, 0)
        released = json.loads(output)["entry"]
        self.assertEqual((released["state"], released["frontmost"]), ("released", "not-ours"))

    def test_a_foreground_lane_runs_only_for_the_session_holding_mac_foreground(self):
        project = self.root / "project"
        project.mkdir()
        (project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Project", "lanes": {
            "ui": {"command": [sys.executable, "-c", "open('ran', 'a').write('ran')"], "resource": "heavy",
                   "foreground": True}}}))
        def run(owner):
            # On this Mac, only with --here: otherwise a foreground lane goes to another Mac (test_foreground).
            with patch.dict(os.environ, {reservations.OWNER: owner} if owner else {}), \
                 patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.root / "slots"),
                                         "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate")}), \
                 patch.object(cli, "source_identity", return_value={}), \
                 patch.object(cli, "refresh_policy", return_value=None), contextlib.redirect_stderr(StringIO()) as error:
                return cli.main(["--project", str(project), "run", "--here", "ui"]), error.getvalue()
        self.assertEqual(run("session-a"), (2, f"queuekeeper: nobody holds {reservations.FOREGROUND}; before foreground work, "
                                               "agree a window with the owner, then reserve it until the window ends: "
                                               f"`qk devices take {reservations.FOREGROUND} --owner session-a "
                                               "--purpose 'WHAT FOR' --release-by END_OF_WINDOW`\n"
                                               "qk run ui: not run (exit 2); no tests ran\n"))
        self.foreground()
        for owner in ["session-b", None]:
            with self.subTest(owner=owner):
                self.assertEqual(run(owner)[0], 2)
        self.assertFalse((project / "ran").exists())
        self.assertEqual(run("session-a")[0], 0)
        self.assertEqual((project / "ran").read_text(), "ran")

    def test_command_line_reports_revisions_and_refusals(self):
        code, output, _error = self.cli("reserve", "iPhone", "--owner", "session-a", "--revision", "0",
            "--purpose", "smoke", "--release-by", later(), "--device", PHONE,
            "--set", 'originalSettings={"voiceoverEnabled": false}', "--set", "preservation=owner apps and data")
        self.assertEqual(code, 0)
        shown = json.loads(output)
        self.assertEqual((shown["revision"], shown["condition"]), (1, "held"))
        self.assertEqual(shown["entry"]["originalSettings"], {"voiceoverEnabled": False})
        self.assertEqual(shown["entry"]["preservation"], "owner apps and data")
        code, _output, error = self.cli("release", "iPhone", "--owner", "session-b", "--revision", "1",
                                        "--outcome", "o", "--restoration", "r")
        self.assertEqual(code, 2)
        self.assertIn("nothing was changed", error)
        code, output, _error = self.cli("release", "iPhone", "--owner", "session-a", "--revision", "1",
                                        "--outcome", "Xcode exit 0", "--restoration", "verified")
        self.assertEqual(json.loads(output)["condition"], "released")
        self.assertIn("iPhone: released; last owner session-a", self.cli("status")[1])
        self.assertEqual(json.loads(self.cli("show", "iPad")[1])["revision"], 0)
        self.assertEqual(self.cli("path")[1].strip(), str(self.path))

    def waiter(self):
        """A running process to wait in line as, stopped at the test's end."""
        process = live()
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def released_tablet(self):
        entry = self.reserve("iPad", device=TABLET)
        return self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")

    def test_while_sessions_wait_only_the_first_in_line_may_reserve(self):
        entry = self.released_tablet()
        first, second = self.waiter(), self.waiter()
        self.assertEqual(self.record.join("iPad", owner="session-b", purpose="first", pid=first.pid), 1)
        self.assertEqual(self.record.join("iPad", owner="session-c", purpose="second", pid=second.pid), 2)
        with self.assertRaisesRegex(reservations.Refused, "already waits"):
            self.record.join("iPad", owner="session-c", purpose="again", pid=second.pid)
        # A reservation waits its turn too.
        for owner in ("session-a", "session-c"):
            with self.assertRaisesRegex(reservations.Refused, "2 waiting for iPad, first session-b"):
                self.reserve("iPad", owner=owner, revision=entry["revision"], device=TABLET)
        # A waiter whose process is gone drops out of line.
        first.kill()
        first.wait()
        self.assertEqual([item["owner"] for item in reservations.waiting(self.record.load(), "iPad")], ["session-c"])
        taken = self.reserve("iPad", owner="session-c", revision=entry["revision"], device=TABLET)
        self.assertEqual(taken["ownerChatID"], "session-c")
        self.assertEqual(reservations.waiting(self.record.load(), "iPad"), [])
        self.assertEqual(self.record.load()[reservations.QUEUES]["iPad"], [])

    def test_a_release_says_how_the_apps_the_session_launched_were_quit(self):
        entry = self.reserve("iPad", device=TABLET)
        code, output, _error = self.cli("update", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                        "--launched", "com.example.Host", "--launched", "com.example.Host")
        self.assertEqual(code, 0)
        entry = json.loads(output)["entry"]
        self.assertEqual(entry["launchedApps"], ["com.example.Host"])
        self.assertIn("launched apps: com.example.Host", self.cli("status")[1])
        with self.assertRaisesRegex(ValueError, "writes launchedApps itself"):
            self.record.update("iPad", owner="session-a", revision=entry["revision"], launchedApps=[])
        with self.assertRaisesRegex(reservations.Refused, "launched apps com.example.Host.*--apps-quit"):
            self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        released = self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o",
                                       restoration="r", apps_quit="devicectl terminated com.example.Host")
        self.assertEqual(released["appsQuit"], "devicectl terminated com.example.Host")
        # The next holder's entry starts without them, and keeps them in its previous lease.
        taken = self.reserve("iPad", owner="session-b", revision=released["revision"])
        self.assertNotIn("launchedApps", taken)
        self.assertEqual(taken["previousLease"]["launchedApps"], ["com.example.Host"])

    def owned(self):
        """session-a holds the iPhone and the foreground, session-b the iPad; session-c released the Duo."""
        self.reserve("iPhone", device=PHONE)
        self.foreground()
        self.reserve("iPad", owner="session-b", device=TABLET)
        duo = self.reserve("Duo", owner="session-c")
        self.record.release("Duo", owner="session-c", revision=duo["revision"], outcome="o", restoration="r")

    def test_status_without_an_owner_lists_every_entry(self):
        self.owned()
        code, output, error = self.cli("status")
        self.assertEqual(code, 0, error)
        for line in ("iPhone: held; owner session-a", f"{reservations.FOREGROUND}: held; owner session-a",
                     "iPad: held; owner session-b", "Duo: released; last owner session-c"):
            self.assertIn(line, output)
        self.assertNotIn("holds no reservation", output)

    def test_status_owner_lists_only_what_that_owner_holds(self):
        # vocaro/queuekeeper#372: Closeout finds a session's reservations without reading every line.
        self.owned()
        code, output, error = self.cli("status", "--owner", "session-b")
        self.assertEqual(code, 0, error)
        self.assertIn("Device record", output)
        self.assertIn("iPad: held; owner session-b", output)
        self.assertNotIn("session-a", output)
        self.assertNotIn(f"{reservations.FOREGROUND}: ", output)
        self.assertNotIn("Duo: released", output)
        # A released entry is held by no one, though it names its last owner.
        output = self.cli("status", "--owner", "session-c")[1]
        self.assertNotIn("Duo: released", output)
        self.assertIn("session-c holds no reservation in this record", output)

    def test_status_mine_lists_what_the_default_owner_holds(self):
        self.owned()
        with patch.dict(os.environ, {reservations.OWNER: "session-a"}):
            code, output, error = self.cli("status", "--mine")
        self.assertEqual(code, 0, error)
        self.assertIn("iPhone: held; owner session-a", output)
        self.assertIn(f"{reservations.FOREGROUND}: held; owner session-a", output)
        self.assertNotIn("iPad: held", output)
        self.assertNotIn("Duo: released", output)
        # Without $QUEUEKEEPER_DEVICE_OWNER it is the agent session's, as `apple simulator-pool release --mine` resolves it.
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-b", "CODEX_THREAD_ID": ""}):
            output = self.cli("status", "--mine")[1]
        self.assertIn("iPad: held; owner session-b", output)
        self.assertNotIn("iPhone: held", output)

    def test_status_owner_with_no_match_says_so(self):
        self.owned()
        code, output, error = self.cli("status", "--owner", "session-z")
        self.assertEqual(code, 0, error)
        self.assertIn("session-z holds no reservation in this record", output)
        for key in ("iPhone: held", "iPad: held", "Duo: released", f"{reservations.FOREGROUND}: "):
            self.assertNotIn(key, output)

    def test_status_mine_with_no_default_owner_and_both_filters_are_refused(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}):
            code, _output, error = self.cli("status", "--mine")
        self.assertEqual(code, 2)
        self.assertIn("name it with --owner", error)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            reservations.main(["status", "--mine", "--owner", "session-a"])


class PhysicalDeviceRefusalTests(unittest.TestCase):
    """The base record operates no devices, so it reserves no physical one (vocaro/queuekeeper#664)."""

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.record = reservations.Record(Path(temp.name) / "device-handoff.json")

    def reserve(self, key, revision=0, **options):
        return self.record.reserve(key, owner="session-a", revision=revision, purpose="p", release_by=later(),
                                   **options)

    def refused(self, key, **options):
        before = self.record.path.read_bytes() if self.record.path.exists() else None
        with self.assertRaisesRegex(reservations.Refused, "no plugin that can operate it.*Nothing was changed"):
            self.reserve(key, **options)
        self.assertEqual(self.record.path.read_bytes() if self.record.path.exists() else None, before)

    def test_it_refuses_a_marked_entry_and_apple_hardware_however_named(self):
        self.refused("iPhone", device=PHONE)
        entry = {"revision": 1, "state": "released", "device": "zzz9absent0017ab", "physicalDevice": True}
        self.record.path.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {"phone": entry}}))
        self.refused("phone", revision=1)

    def test_it_judges_the_device_being_reserved_not_the_one_the_entry_held(self):
        entry = {"revision": 1, "state": "released", "device": "zzz9absent0017ab", "physicalDevice": True}
        self.record.path.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {"phone": entry}}))
        self.assertEqual(self.reserve("phone", revision=1, device="Pool device")["device"], "Pool device")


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
            reservations.main(["declare", "iPhone"])
        self.assertIn("invalid choice: 'declare'", error.getvalue())
        with contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(reservations.main(["take", "iPhone", "--owner", "s", "--purpose", "p", "--release-by",
                                                later()]), 2)
        self.assertIn(f"reserves only {reservations.FOREGROUND} here", error.getvalue())
        self.assertIsNone(reservations.Record().entry("iPhone"))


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
