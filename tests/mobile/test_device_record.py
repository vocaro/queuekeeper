"""What the device record and its bounded runs do for any mobile platform's devices, run over the tests' own
(test_support.fake_platform), so without Apple or Android (vocaro/queuekeeper#622). Moved here from the Apple tests."""
import contextlib
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.devices import Later, approval, later, live, scratch
from test_support.fake_platform import Fake
from queuekeeper import offload_host
from queuekeeper.resources import process_start
from queuekeeper_mac_desktop import reservations
from queuekeeper_mobile import devices, platforms

TESTS = Path(__file__).resolve().parents[1]
# Invented identifiers of the fake platform's: two physical devices and a simulator.
PHONE, TABLET, DUO = "FAKE-1", "FAKE-2", "sim:1"
# Writes the entry it is given, as the record shows it during the run, to a file.
PROBE = ("import json, sys; entry = json.load(open(sys.argv[1]))['devices'][sys.argv[2]]; "
         "open(sys.argv[3], 'w').write(json.dumps(entry))")


class Quiet(Fake):
    """A platform that silences nothing, so that a run or a take changes the entry only as the record itself does."""
    silence = platforms.Platform.silence


def fake_platform(case):
    patcher = patch.object(platforms, "PLATFORMS", [Quiet()])
    patcher.start()
    case.addCleanup(patcher.stop)


class DeviceRecordTests(unittest.TestCase):
    def setUp(self):
        fake_platform(self)
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "device-handoff.json"
        self.record = devices.Record(self.path)
        for patcher in (patch.dict(os.environ, {devices.OVERRIDE: str(self.path)}),
                        patch.object(devices, "LEGACY", str(self.root / "legacy-*device-handoff*.json"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Run as on the owner's Mac, whatever runs the tests.
        for name in ("RUNNER_ENVIRONMENT", devices.OWNER):
            os.environ.pop(name, None)

    def reserve(self, key="iPhone", owner="session-a", revision=0, **options):
        return self.record.reserve(key, owner=owner, revision=revision, purpose="bounded UI test",
                                   release_by=options.pop("release_by", later()), **options)

    def foreground(self, owner="session-a", revision=0, **options):
        return self.record.reserve(devices.FOREGROUND, owner=owner, revision=revision, purpose="attended Mac XCUITest",
                                   release_by=options.pop("release_by", later()), **options)

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def legacy(self, name, value):
        path = self.root / f"legacy-{name}-device-handoff.json"
        path.write_text(json.dumps(value, indent=2))
        return path

    def test_recovering_a_run_sent_to_the_farm_mac_waits_until_nothing_there_may_use_the_device(self):
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        entry = self.reserve(device=PHONE)
        started = devices.now()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], activeRun=True,
                                   hostProcessIdentifier=child.pid, run={"host": "worker", "startedAt": started})
        child.kill()
        child.wait()
        self.assertEqual(devices.condition(entry), "orphan")
        asked = []

        def users(found):
            def census(host, udid, since):
                asked.append((host, udid, since))
                if isinstance(found, Exception): raise found
                return found
            return census

        recover = lambda census, **options: self.record.recover(
            "iPhone", by="owner", revision=entry["revision"], verified="nothing on the device", users=census, **options)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(devices.Refused, "where these may still use its device.*\n  PID 7, names it"):
            recover(users(["PID 7, names it"]))
        with self.assertRaisesRegex(devices.Refused, "could not be checked: worker cannot be reached"):
            recover(users(RuntimeError("worker cannot be reached")))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(asked[0], ("worker", PHONE, devices.moment(started).timestamp()))
        recovered = recover(users([]))
        self.assertEqual(recovered["recovery"]["offload"]["host"], "worker")
        self.assertIn("checkedAt", recovered["recovery"]["offload"])
        # The owner can recover without another Mac, recording why.
        entry = self.reserve(owner="session-b", revision=recovered["revision"])
        entry = self.record.update("iPhone", owner="session-b", revision=entry["revision"], state="uncertain-run",
                                   uncertain=True, run={"host": "worker", "startedAt": started})
        asked.clear()
        code, output, error = self.cli("recover", "iPhone", "--by", "owner", "--revision", str(entry["revision"]),
                                       "--verified", "checked by hand", "--offload-unchecked", "it is gone")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["entry"]["recovery"]["offload"], {"host": "worker",
                                                                              "unchecked": "it is gone"})
        self.assertEqual((error, asked), ("", []))
        # A run that stayed on this Mac asks no other Mac.
        entry = self.reserve(owner="session-c", revision=self.record.entry("iPhone")["revision"])
        entry = self.record.update("iPhone", owner="session-c", revision=entry["revision"], uncertain=True,
                                   run="a local result bundle")
        recovered = self.record.recover("iPhone", by="owner", revision=entry["revision"], verified="v",
                                        users=users(RuntimeError("never asked")))
        self.assertNotIn("offload", recovered["recovery"])
        self.assertEqual(asked, [])

    def test_recovery_refuses_the_old_name_of_offload_unchecked_with_the_new_one_and_hides_it_from_help(self):
        refused = ("devices: --build-host-unchecked was --offload-unchecked's former name, and "
                   "is no longer read: use --offload-unchecked\n")
        entry = self.reserve(device=PHONE)
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], uncertain=True,
                                   run={"host": "worker", "startedAt": devices.now()})
        before = self.path.read_bytes()
        recover = ["recover", "iPhone", "--by", "owner", "--revision", str(entry["revision"]), "--verified",
                   "checked by hand"]
        # Refused alone, with an empty reason, and beside the new name, and the record is unchanged.
        for given in (["--build-host-unchecked", "it is gone"], ["--build-host-unchecked", ""],
                      ["--build-host-unchecked", "old", "--offload-unchecked", "new"]):
            with self.subTest(given):
                self.assertEqual(self.cli(*recover, *given), (2, "", refused))
        self.assertEqual(self.path.read_bytes(), before)
        with contextlib.redirect_stdout(StringIO()) as shown, self.assertRaises(SystemExit):
            devices.main(["recover", "--help"])
        self.assertIn("--offload-unchecked", shown.getvalue())
        self.assertNotIn("build-host", shown.getvalue())
        # The positive control: the new name recovers the entry, recording the owner's reason.
        code, output, error = self.cli(*recover, "--offload-unchecked", "it is gone")
        self.assertEqual((code, error), (0, ""), error)
        self.assertEqual(json.loads(output)["entry"]["recovery"]["offload"], {"host": "worker",
                                                                              "unchecked": "it is gone"})

    def test_one_device_is_never_held_under_two_keys_or_named_loosely(self):
        self.reserve(device=PHONE)
        with self.assertRaisesRegex(devices.Refused, "same device"):
            self.reserve("Phone alias", owner="session-b", device=PHONE)
        for name in ["booted", PHONE.lower(), "Owner's iPhone"]:
            with self.assertRaisesRegex(ValueError, "fake serial"):
                self.reserve("iPad", device=name)
        entry = self.record.entry("iPhone")
        self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        self.reserve("Phone alias", owner="session-b", device=PHONE)

    def test_a_physical_device_is_reserved_with_no_approval(self):
        # The owner's decision of 2026-11-06: the record schedules a device and records no approval, which is
        # between the session and the owner.
        with self.assertRaisesRegex(ValueError, "a reservation of iPhone records no approval"):
            self.reserve(device=PHONE, approval=approval())
        self.assertFalse(self.path.exists())
        code, _output, error = self.cli("reserve", "iPhone", "--owner", "s", "--revision", "0", "--purpose", "p",
                                        "--release-by", later(), "--device", PHONE, "--approved-by", "owner",
                                        "--approved-at", later(-1), "--approved-until", later(60))
        self.assertEqual(code, 2)
        self.assertIn("records no approval", error)
        entry = self.reserve(device=PHONE)
        self.assertNotIn("approval", entry)
        self.assertIs(devices.require_window("iPhone", entry), entry)
        duo = self.reserve("Example Duo 1", device=DUO)
        self.assertIs(devices.require_window("Example Duo 1", duo), duo)
        self.assertEqual(self.record.update("Example Duo 1", owner="session-a", revision=duo["revision"],
                                            device="FAKE-3")["device"], "FAKE-3")
        with patch.object(devices, "datetime", Later), patch.object(reservations, "datetime", Later):
            later_entry = self.record.entry("iPhone")
            self.assertIs(devices.require_window("iPhone", later_entry), later_entry)
        self.assertNotIn("work on the device is refused", self.cli("status")[1])
        # A reservation made before then recorded one, and work stops once it has ended.
        value = json.loads(self.path.read_text())
        value["devices"]["iPhone"]["approval"] = approval(at=later(-90), until=later(-30))
        self.path.write_text(json.dumps(value))
        with self.assertRaisesRegex(devices.Refused, "approval of iPhone ended at"):
            devices.require_window("iPhone", self.record.entry("iPhone"))
        output = self.cli("status")[1]
        self.assertIn("iPhone: held", output)
        self.assertIn("the approval an earlier reservation recorded has ended; work on the device is refused", output)

    def test_a_record_that_defers_physical_devices_refuses_them_and_keeps_its_simulators(self):
        # Before the deferral, the record holds a physical device like any other.
        self.reserve(device=PHONE)
        entry = self.record.entry("iPhone")
        self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        self.assertTrue(self.record.defer("workstation"))
        with self.assertRaisesRegex(devices.Refused, "reserved in workstation's device record.*--device iPhone"):
            self.reserve(revision=self.record.entry("iPhone")["revision"])
        with self.assertRaisesRegex(devices.Refused, "workstation's device record"):
            self.reserve("iPad", device="FAKE-4")
        duo = self.reserve("Example Duo 1", device=DUO)
        with self.assertRaisesRegex(devices.Refused, "workstation's device record"):
            self.record.update("Example Duo 1", owner="session-a", revision=duo["revision"], device=PHONE)
        self.assertEqual(self.record.entry("Example Duo 1")["revision"], duo["revision"])
        self.assertIsNone(self.record.entry("iPad"))
        self.assertIn("Physical devices are reserved in workstation's device record", self.cli("status")[1])
        self.record.defer(None)
        self.reserve(revision=self.record.entry("iPhone")["revision"])
        self.assertNotIn("Physical devices are reserved", self.cli("status")[1])

    def test_which_mac_holds_physical_devices_changes_only_by_the_owners_decision(self):
        code, output, _error = self.cli("defer", "workstation")
        self.assertEqual((code, output.strip()), (0, f"{self.path}: physical devices are reserved in workstation's "
                                                     "device record from now on"))
        revision = self.record.load()["revision"]
        # Deferring to the same Mac again writes nothing and says nothing.
        self.assertEqual(self.cli("defer", "workstation")[:2], (0, ""))
        self.assertEqual(self.record.load()["revision"], revision)
        code, _output, error = self.cli("defer", "laptop")
        self.assertEqual(code, 2)
        self.assertIn("defers physical devices to workstation, not laptop", error)
        self.assertEqual(self.record.load()[devices.DEFERRED], "workstation")
        self.assertEqual(self.cli("defer", "laptop", "--replace")[0], 0)
        self.assertEqual(self.record.load()[devices.DEFERRED], "laptop")
        self.assertIn("reserved here again", self.cli("defer", "--end")[1])
        self.assertNotIn(devices.DEFERRED, self.record.load())
        # A physical device held here is released or recovered before the record defers it.
        self.reserve(device=PHONE)
        with self.assertRaisesRegex(devices.Refused, "iPhone holds a physical device"):
            self.record.defer("workstation")
        self.assertNotIn(devices.DEFERRED, self.record.load())
        entry = self.record.entry("iPhone")
        self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        self.assertTrue(self.record.defer("workstation"))

    def test_import_keeps_every_entry_from_both_records_once(self):
        newer = self.legacy("pair", {"kind": "handoff", "updatedAt": "2026-10-21T06:50:00+00:00", "devices": {
            "iPhone": {"device": PHONE, "ownerChatID": None, "state": "released", "activeRun": False,
                       "leaseRevision": "2026-10-20T16:48:00+00:00", "releasedAt": "2026-10-20T17:00:00+00:00",
                       "run": "newer"},
            "iPad": {"ownerChatID": "session-c", "state": "released", "activeRun": False,
                     "leaseRevision": "2026-10-20T07:26:00+00:00", "releasedAt": "2026-10-20T08:00:00+00:00"},
            "Duo": {"device": DUO, "ownerChatID": "session-d", "state": "reserved", "activeRun": False,
                    "leaseRevision": "2026-10-21T06:37:00+00:00"}},
            "peerReport": {"chatID": "session-c", "completedBothRuns": True}, "preservation": "owner data"})
        older = self.legacy("shared", {"devices": {
            "iPhone": {"device": PHONE, "ownerChatID": "session-b", "state": "released", "activeRun": False,
                       "leaseRevision": "2026-10-20T07:00:00+00:00", "releasedAt": "2026-10-20T07:30:00+00:00",
                       "run": "older"},
            "iPad": {"session": "session-e", "state": "reserved", "activeRun": False,
                     "reservedAt": "2026-10-20T09:00:00+00:00"}}})
        originals = {path: path.read_bytes() for path in (newer, older)}
        # Negative control: the earlier rule, reserving in the record updated last, misses session-e's hold.
        self.assertNotIn("session-e", newer.read_text())
        self.assertEqual(self.cli("status")[1].count("not imported"), 2)
        report = self.record.import_legacy([newer, older], by="session-x")
        self.assertEqual(report, [f"{newer}: 3 added, 0 merged, 0 already present",
                                  f"{older}: 0 added, 2 merged, 0 already present"])
        value = self.record.load()
        entries = value["devices"]
        self.assertEqual(set(entries), {"iPhone", "iPad", "Duo"})
        self.assertEqual(entries["iPhone"]["run"], "newer")
        self.assertEqual([version["run"] for version in entries["iPhone"]["importedVersions"]], ["older"])
        self.assertEqual(entries["iPad"]["session"], "session-e")
        self.assertEqual(entries["iPad"]["importedVersions"][0]["ownerChatID"], "session-c")
        self.assertEqual([devices.condition(entries[key]) for key in ("iPhone", "iPad", "Duo")],
                         ["released", "held", "held"])
        self.assertNotIn("uncertain", entries["iPad"])
        self.assertEqual(value["imports"][0]["fields"]["peerReport"], {"chatID": "session-c", "completedBothRuns": True})
        self.assertEqual({path: path.read_bytes() for path in (newer, older)}, originals)
        self.assertNotIn("not imported", self.cli("status")[1])
        self.assertEqual(self.record.import_legacy([newer, older], by="session-x"),
                         [f"{newer}: already imported", f"{older}: already imported"])
        self.assertEqual(self.record.load()["revision"], value["revision"])
        with self.assertRaisesRegex(devices.Refused, "held by None"):
            self.reserve("iPad", owner="session-y", revision=entries["iPad"]["revision"])

    def test_import_marks_conflicting_holds_uncertain_and_keeps_both(self):
        self.record.import_legacy([self.legacy("first", {"devices": {
            "iPad": {"ownerChatID": "session-e", "state": "reserved", "reservedAt": "2026-10-20T09:00:00+00:00"},
            "Duo": {"device": DUO, "ownerChatID": "session-d", "state": "reserved"}}})], by="session-x")
        second = self.legacy("second", {"devices": {
            "iPad": {"ownerChatID": "session-f", "state": "testing", "reservedAt": "2026-10-20T10:00:00+00:00"},
            "Duo spare": {"device": DUO, "ownerChatID": "session-g", "state": "reserved"}}})
        self.record.import_legacy([second], by="session-x")
        entries = self.record.load()["devices"]
        self.assertEqual(entries["iPad"]["ownerChatID"], "session-f")
        self.assertEqual(entries["iPad"]["importedVersions"][0]["ownerChatID"], "session-e")
        self.assertEqual([devices.condition(entries[key]) for key in ("iPad", "Duo", "Duo spare")], ["uncertain"] * 3)
        self.assertIn("Duo spare", entries["Duo"]["uncertainReason"])
        with self.assertRaisesRegex(devices.Refused, "uncertain"):
            self.reserve("iPad", owner="session-y", revision=entries["iPad"]["revision"])
        released = self.record.recover("iPad", by="session-x", revision=entries["iPad"]["revision"],
                                       verified="both sessions confirmed their runs ended")
        self.assertEqual(released["recovery"]["uncertainReason"], entries["iPad"]["uncertainReason"])
        before = self.path.read_bytes()
        broken = self.legacy("broken", {"devices": ["not", "entries"]})
        with self.assertRaisesRegex(devices.Refused, "nothing was imported"):
            self.record.import_legacy([second, broken], by="session-x")
        self.assertEqual(self.path.read_bytes(), before)

    def test_on_the_farm_mac_a_foreground_run_may_outlast_its_expected_release(self):
        # Another Mac is not a workstation: queuekeeper reserves its foreground per run and no window binds it.
        # Which a Mac's own settings say, and no longer its device record's deferral (vocaro/queuekeeper#211).
        self.assertTrue(self.record.defer("workstation"))
        self.assertIn(f"{devices.FOREGROUND}: free; agree a window with the owner", self.cli("status")[1])
        farm_fixture.takes_foreground(self)
        self.assertIn(f"{devices.FOREGROUND}: free; queuekeeper reserves it for each run", self.cli("status")[1])
        self.foreground()
        with patch.object(devices, "datetime", Later), patch.object(reservations, "datetime", Later):
            self.assertEqual(devices.require_foreground("session-a")["ownerChatID"], "session-a")
            output = self.cli("status")[1]
        self.assertIn("overdue, which releases nothing", output)
        self.assertNotIn("foreground actions are refused", output)

    def waiter(self):
        """A running process to wait in line as, stopped at the test's end."""
        process = live()
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def released_tablet(self):
        entry = self.reserve("iPad", device=TABLET)
        return self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")

    def test_a_paired_device_is_taken_in_turn(self):
        held = self.reserve("iPad", device=TABLET)
        said = []
        result = {}

        def take():
            try:
                result["entry"] = self.record.take("iPad", owner="session-b", purpose="UI tests", release_by=later(),
                                                   timeout=stretched(30), poll=0.01, said=said.append)
            except BaseException as error:
                result["error"] = error
        thread = threading.Thread(target=take)
        thread.start()
        deadline = time.monotonic() + stretched(10)
        while not devices.waiting(self.record.load(), "iPad") and time.monotonic() < deadline:
            time.sleep(0.01)
        # Joining the line leaves the holder's entry, and so its next change, alone.
        self.assertEqual(self.record.entry("iPad")["revision"], held["revision"])
        self.assertIn("waiting: session-b (UI tests)", self.cli("status")[1])
        with self.assertRaisesRegex(devices.Refused, "held by session-a"):
            self.reserve("iPad", owner="session-c", revision=held["revision"])
        self.record.release("iPad", owner="session-a", revision=held["revision"], outcome="o", restoration="r")
        thread.join(stretched(10))
        self.assertNotIn("error", result)
        entry = result["entry"]
        self.assertEqual((entry["ownerChatID"], entry["device"]), ("session-b", TABLET))
        self.assertNotIn("approval", entry)
        self.assertIs(devices.require_window("iPad", entry), entry)
        self.assertTrue(any("held by session-a" in line for line in said))
        self.assertEqual(devices.waiting(self.record.load(), "iPad"), [])

    def test_take_requires_a_recorded_physical_device_before_joining_the_line(self):
        self.reserve("Example Duo 1", device=DUO)
        for key, expected in [("unknown device", "records no physical device yet"),
                              ("iPad", "records no physical device yet"),
                              ("Example Duo 1", "does not name a physical device")]:
            with self.subTest(key=key):
                code, output, error = self.cli("take", key, "--owner", "s", "--purpose", "p",
                                               "--release-by", later())
                self.assertEqual((code, output), (2, ""))
                self.assertIn(expected, error)
                self.assertNotIn("waits", error)
                self.assertEqual(devices.waiting(self.record.load(), key), [])

    def test_the_foreground_is_taken_without_a_device_and_is_always_ask_first(self):
        # vocaro/queuekeeper#681: it was refused as a physical device not yet recorded.
        code, output, error = self.cli("take", devices.FOREGROUND, "--owner", "s", "--purpose", "p",
                                       "--release-by", later(), "--wait", "0")
        self.assertEqual(code, 0, error)
        self.assertIn("always ask-first", error)
        self.assertNotIn("physical device", error)
        self.assertEqual((json.loads(output)["use"], json.loads(output)["entry"]["ownerChatID"]), ("ask", "s"))
        for use in ("standing", "ask"):
            code, _output, error = self.cli("declare", devices.FOREGROUND, "--by", "owner", "--use", use)
            self.assertEqual(code, 2)
            self.assertIn(f"`qk devices take {devices.FOREGROUND} --owner SESSION", error)
            self.assertNotIn("--device", error)

    def test_a_take_that_waits_too_long_leaves_the_line_and_reserves_nothing(self):
        held = self.reserve("iPad", device=TABLET)
        with self.assertRaisesRegex(TimeoutError, "nothing was reserved"):
            self.record.take("iPad", owner="session-b", purpose="p", release_by=later(), timeout=0.05, poll=0.01,
                             said=lambda _text: None)
        self.assertEqual(devices.waiting(self.record.load(), "iPad"), [])
        self.assertEqual(self.record.entry("iPad")["revision"], held["revision"])
        self.assertEqual(self.record.entry("iPad")["ownerChatID"], "session-a")

    def test_either_device_has_one_holder_at_a_time(self):
        for key, device in (("iPad", TABLET), ("iPhone", PHONE)):
            held = self.reserve(key, device=device)
            with self.assertRaisesRegex(devices.Refused, "held by session-a"):
                self.record.reserve(key, owner="session-b", revision=held["revision"], purpose="p",
                                    release_by=later())
            with self.assertRaisesRegex(TimeoutError, "nothing was reserved"):
                self.record.take(key, owner="session-b", purpose="p", release_by=later(), timeout=0.05, poll=0.01,
                                 said=lambda _text: None)
            self.assertEqual(self.record.entry(key), held)
            self.assertEqual(devices.waiting(self.record.load(), key), [])

    def test_an_orphaned_device_is_not_taken_from_its_holder_once_its_run_is_ended(self):
        # vocaro/queuekeeper#230: the run proven gone is ended while waiting, and the reservation stays its holder's.
        held = self.reserve("iPad", device=TABLET)
        gone = self.waiter()
        self.record.update("iPad", owner="session-a", revision=held["revision"], activeRun=True,
                           hostProcessIdentifier=gone.pid)
        gone.kill()
        gone.wait()
        with self.assertRaisesRegex(TimeoutError, "held or claimed by session-a"):
            self.record.take("iPad", owner="session-b", purpose="p", release_by=later(), timeout=stretched(2), poll=0.01,
                             said=lambda _text: None)
        entry = self.record.entry("iPad")
        self.assertEqual((devices.condition(entry), entry["ownerChatID"]), ("held", "session-a"))
        self.assertEqual(devices.waiting(self.record.load(), "iPad"), [])


class BoundedRunTests(unittest.TestCase):
    def setUp(self):
        fake_platform(self)
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "device-handoff.json"
        self.record = devices.Record(self.path)
        self.marker = self.root / "ran"
        patcher = patch.dict(os.environ, {devices.OVERRIDE: str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (devices.OWNER, devices.LEASE, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)

    def hold(self, key="iPad", device=TABLET, owner="session-a", release_by=None, **options):
        """A reservation until release_by."""
        entry = self.record.entry(key)
        release_by = release_by or later()
        return self.record.reserve(key, owner=owner, revision=(entry or {}).get("revision", 0), purpose="bounded run",
                                   release_by=release_by, device=device, **options)

    def mark(self, *words):
        """A command that records that it ran, naming words."""
        return [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write('ran')", str(self.marker), *words]

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def test_window_report_warns_when_admission_wait_consumes_the_budget(self):
        start = datetime(2026, 11, 7, tzinfo=timezone.utc)
        deadline = start + timedelta(seconds=180)
        window = {"devices": {"iPad": TABLET}, "until": deadline.isoformat(),
                  "cleanupSeconds": 60, "budgetSeconds": 120}
        with patch.object(devices, "datetime", wraps=datetime) as clock, contextlib.redirect_stderr(StringIO()) as output:
            clock.now.side_effect = [start, start + timedelta(seconds=20), deadline + timedelta(seconds=1)]
            devices.report_window(window)
            devices.report_window(window, 12)
            devices.report_window({**window, "budgetSeconds": None}, 173)
        before, after, expired = output.getvalue().splitlines()
        self.assertIn("before dispatch: 180s left", before)
        self.assertNotIn("Warning", before)
        self.assertIn("after 12.00s waiting for admission: 160s left", after)
        self.assertIn("the 120s run budget plus cleanup no longer fits", after)
        self.assertIn("0s left", expired)
        self.assertNotIn("Warning", expired)
        for line in (before, after, expired):
            self.assertIn(f"ends {deadline.isoformat()}, 60s reserved for cleanup", line)
            self.assertNotIn(TABLET, line)

    def test_a_run_says_the_devices_declared_use_and_runs_whatever_it_is(self):
        from queuekeeper_mobile import reach
        self.hold()
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", *self.mark())
        self.assertEqual(code, 0, error)
        self.assertIn("iPad: the owner has not declared its use. Ask the owner first, and set --release-by", error)
        value = self.record.load()
        value[reach.USE_KEY] = {"iPad": reach.declared_use("standing", by="owner", at=later())}
        offload_host.replace_record(value, self.record.path)
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", *self.mark())
        self.assertEqual(code, 0, error)
        self.assertIn("iPad: the owner declared standing use", error)
        self.assertNotIn("Ask the owner first", error)

    def test_a_run_on_the_held_device_is_recorded_in_its_entry_which_stays_reserved(self):
        held = self.hold()
        during = self.root / "during.json"
        # The bound is read from the clock when the run begins, between these two readings however slow the host
        # (#119).
        keep = devices.TERMINATION + devices.RESTORATION
        before = (devices.moment(held["expectedReleaseBy"]) - datetime.now(timezone.utc)).total_seconds()
        # The command may name its own device in any case.
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c", PROBE,
                                        str(self.path), "iPad", str(during), f"id={TABLET.lower()}")
        after = (devices.moment(held["expectedReleaseBy"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertEqual(code, 0, error)
        self.assertIn("exited with status 0; iPad stays reserved", error)
        running = json.loads(during.read_text())
        self.assertTrue(running["activeRun"])
        self.assertEqual(running["hostProcessIdentifier"], os.getpid())
        [command] = running["ownedProcesses"]
        self.assertNotEqual(command["pid"], os.getpid())
        entry = self.record.entry("iPad")
        self.assertEqual(devices.condition(entry), "held")
        self.assertEqual((entry["ownerChatID"], entry["state"], entry["run"]["outcome"]), ("session-a", "reserved", "exit 0"))
        self.assertEqual(entry["run"]["command"][:2], [sys.executable, "-c"])
        self.assertLessEqual(entry["run"]["boundSeconds"], before - keep)
        self.assertGreater(entry["run"]["boundSeconds"], after - keep - 1)
        self.assertEqual(entry["revision"], held["revision"] + 3)
        self.assertFalse(devices.running(entry))
        # The command's status is the run's, and the device stays reserved after a failure too.
        code, _output, _error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c",
                                         "raise SystemExit(3)")
        self.assertEqual(code, 3)
        entry = self.record.entry("iPad")
        self.assertEqual((devices.condition(entry), entry["run"]["outcome"]), ("held", "exit 3"))

    def test_a_command_finds_its_process_recorded_however_late_the_record_comes(self):
        self.hold()
        during = self.root / "during.json"
        real = devices.BoundedRun.own
        def late(bounded, pid):
            # As a busy host can delay it: the record waits for the command to have read the entry,
            # which it must not get to do before the record names it (#94).
            deadline = time.monotonic() + stretched(2)
            while not during.exists() and time.monotonic() < deadline: time.sleep(0.01)
            real(bounded, pid)
        with patch.object(devices.BoundedRun, "own", late):
            code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c", PROBE,
                                            str(self.path), "iPad", str(during))
        self.assertEqual(code, 0, error)
        [command] = json.loads(during.read_text())["ownedProcesses"]
        self.assertNotEqual(command["pid"], os.getpid())

    def test_a_launcher_that_dies_before_recording_its_command_leaves_it_unrun(self):
        # Recovery trusts ownedProcesses to know what still runs, so a command nothing records must not run.
        self.hold()
        started = self.root / "root"
        script = ("import os, signal, sys; from queuekeeper_mobile import devices, platforms\n"
                  "from test_support.fake_platform import Fake; platforms.PLATFORMS[:] = [Fake()]\n"
                  "def own(_bounded, pid):\n"
                  f"    open({str(started)!r}, 'w').write(str(pid)); os.kill(os.getpid(), signal.SIGKILL)\n"
                  "devices.BoundedRun.own = own\n"
                  "devices.main(sys.argv[1:])\n")
        launcher = subprocess.run([sys.executable, "-c", script, "run", "iPad", "--owner", "session-a", "--", *self.mark()],
                                  env={**os.environ, "PYTHONPATH": os.pathsep.join((host_isolation.pythonpath(), str(TESTS)))}, capture_output=True, text=True,
                                  timeout=stretched(60))
        self.assertEqual(launcher.returncode, -signal.SIGKILL, launcher.stderr)
        root = int(started.read_text())
        deadline = time.monotonic() + stretched(30)
        while process_start(root) is not None and time.monotonic() < deadline: time.sleep(0.05)
        self.assertIsNone(process_start(root))
        self.assertFalse(self.marker.exists())
        entry = self.record.entry("iPad")
        self.assertNotIn("ownedProcesses", entry)
        self.assertEqual(devices.condition(entry), "orphan")

    def test_only_the_holder_with_no_run_active_may_run(self):
        command = ["--", *self.mark()]
        def refused(message, *arguments, key="iPad", owner="session-a"):
            code, _output, error = self.cli("run", key, *(["--owner", owner] if owner else []), *arguments, *command)
            self.assertEqual(code, 2)
            self.assertRegex(error, message)
            self.assertFalse(self.marker.exists())
        refused("iPad: the device record shows it absent, not held by session-a")
        held = self.hold(owner="session-b")
        refused("shows it held by session-b, not held by session-a")
        refused("name the session that holds iPad", owner=None)
        self.record.release("iPad", owner="session-b", revision=held["revision"], outcome="o", restoration="r")
        refused("shows it released")
        held = self.hold()
        refused("at revision .*, not 1: it changed after the session verified it", "--revision", "1")
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        active = self.record.update("iPad", owner="session-a", revision=held["revision"], activeRun=True,
                                    hostProcessIdentifier=child.pid)
        refused("shows it active by session-a")
        child.kill()
        child.wait()
        # A run proven gone is ended by itself, and the next run goes ahead (test_device_upkeep). One whose end cannot
        # be proven, a live PID with no start recorded to tell it from the run's, stays an orphan.
        value = json.loads(self.path.read_text())
        value["devices"]["iPad"].pop("hostProcessStart")
        value["devices"]["iPad"]["hostProcessIdentifier"] = os.getpid()
        self.path.write_text(json.dumps(value))
        refused("shows it orphan by session-a")
        self.record.recover("iPad", by="session-a", revision=active["revision"], verified="the run ended")
        self.hold("Example Duo 1", device=DUO)
        refused(f"holds {DUO}, not a physical device", key="Example Duo 1")
        self.hold()
        # A reservation made before 2026-11-06 recorded an approval, and once that has ended nothing runs.
        value = json.loads(self.path.read_text())
        value["devices"]["iPad"]["approval"] = approval(at=later(-90), until=later(-30))
        self.path.write_text(json.dumps(value))
        refused("the owner's approval of iPad ended at")
        del value["devices"]["iPad"]["approval"]
        self.path.write_text(json.dumps(value))
        # Positive control: the same reservation, which records no approval, as every one now.
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", *command)
        self.assertEqual(code, 0, error)
        self.assertTrue(self.marker.exists())
        # The session's own name comes from the environment too.
        with patch.dict(os.environ, {devices.OWNER: "session-a"}):
            self.assertEqual(self.cli("run", "iPad", *command)[0], 0)

    def test_the_bound_is_the_reservations_remaining_time_less_the_reserve_and_ends_the_command(self):
        keep = devices.TERMINATION + devices.RESTORATION
        self.hold(release_by=later((keep + 300) / 60))
        bounded = devices.BoundedRun(["iPad"], "session-a", [], record=self.record)
        self.assertAlmostEqual(bounded.seconds(), 300, delta=stretched(5))
        self.assertEqual(devices.BoundedRun(["iPad"], "session-a", [], record=self.record, limit=40).seconds(), 40)
        self.assertAlmostEqual(devices.BoundedRun(["iPad"], "session-a", [], record=self.record,
                                                  restoration=0).seconds(), 300 + devices.RESTORATION, delta=stretched(5))
        with self.assertRaisesRegex(ValueError, "at least 30s"):
            devices.BoundedRun(["iPad"], "session-a", [], record=self.record, limit=10)
        # A later expected release leaves the run within an earlier reservation's recorded approval, which ends first.
        value = json.loads(self.path.read_text())
        value["devices"]["iPad"]["approval"] = approval(until=value["devices"]["iPad"]["expectedReleaseBy"])
        self.path.write_text(json.dumps(value))
        entry = self.record.entry("iPad")
        self.record.update("iPad", owner="session-a", revision=entry["revision"], expectedReleaseBy=later(600))
        self.assertAlmostEqual(devices.BoundedRun(["iPad"], "session-a", [], record=self.record).seconds(), 300, delta=stretched(5))
        del value["devices"]["iPad"]["approval"]
        value["devices"]["iPad"]["expectedReleaseBy"] = later(600)
        value["devices"]["iPad"]["revision"] += 1
        self.path.write_text(json.dumps(value))
        # Too little time left refuses the run, and nothing runs.
        entry = self.record.entry("iPad")
        self.record.update("iPad", owner="session-a", revision=entry["revision"], expectedReleaseBy=later((keep + 10) / 60))
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", *self.mark())
        self.assertEqual(code, 2)
        self.assertRegex(error, r"leaving \d+s for a run after the \d+s kept for its termination and restoration; "
                                r"a run needs 30s")
        # The 10 s left less what passed since it was set, a span stretched by load.
        left = int(re.search(r"leaving (\d+)s", error).group(1))
        self.assertTrue(10 - stretched(1) <= left <= 10, error)
        self.assertFalse(self.marker.exists())
        # A command that outlasts its bound is stopped, and its outcome recorded; the device stays reserved.
        entry = self.record.update("iPad", owner="session-a", revision=self.record.entry("iPad")["revision"],
                                   expectedReleaseBy=later(30))
        with patch.object(devices, "MINIMUM", 1):
            started = datetime.now(timezone.utc)
            code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--limit", "1", "--",
                                            sys.executable, "-c", "import time; time.sleep(60)")
        self.assertEqual(code, devices.TIMED_OUT, error)
        # The 1 s limit is the behavior under test and stays fixed; only the ceiling on the stop stretches.
        self.assertLess((datetime.now(timezone.utc) - started).total_seconds(), stretched(30))
        entry = self.record.entry("iPad")
        self.assertEqual(devices.condition(entry), "held")
        self.assertIn("timed out after 1s", entry["run"]["outcome"])
        self.assertEqual(entry["run"]["boundSeconds"], 1)

    def test_a_command_that_cannot_start_leaves_no_active_run(self):
        self.hold()
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", str(self.root / "missing-tool"))
        self.assertEqual(code, 2)
        self.assertIn("did not start", error)
        entry = self.record.entry("iPad")
        self.assertEqual(devices.condition(entry), "held")
        self.assertIn("did not start", entry["run"]["outcome"])

    def test_an_unconfirmed_end_keeps_the_run_active_and_its_entry_uncertain(self):
        self.hold()
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        def stuck(command, *, cwd, stdout, timeout, env, on_start):
            on_start(child.pid)
            raise RuntimeError("Timed out, but owned descendants have no confirmed terminal result; reservation retained")
        bounded = devices.BoundedRun(["iPad"], "session-a", [], record=self.record)
        with patch.object(devices.processes, "supervise", side_effect=stuck), \
                self.assertRaisesRegex(RuntimeError, "no confirmed terminal result"):
            bounded.execute(["xcodebuild"])
        entry = self.record.entry("iPad")
        self.assertEqual((entry["ownerChatID"], entry["activeRun"], entry["uncertain"]), ("session-a", True, True))
        self.assertEqual(devices.condition(entry), "uncertain")
        self.assertIn("the run stays active for attended recovery", entry["run"]["outcome"])
        self.assertEqual([item["pid"] for item in devices.running(entry)], [child.pid])
        with self.assertRaisesRegex(devices.Refused, "active run"):
            self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        self.assertEqual(bounded.revisions["iPad"], entry["revision"])

    def test_on_the_farm_mac_a_run_takes_its_reservation_from_the_lease_and_changes_no_record(self):
        self.record.defer("workstation")
        lease = {"record": "workstation", "devices": {"iPad": TABLET}, "until": later()}
        def run(*words, key="iPad", carried=lease):
            environment = {devices.LEASE: json.dumps(carried)} if carried is not None else {}
            with patch.dict(os.environ, environment):
                return self.cli("run", key, "--", *self.mark(*words))
        before = self.path.read_bytes()
        refusals = [(run(key="iPhone"), "the run's lease carries iPad, not iPhone"),
                    (run(PHONE), f"the command names {PHONE} but the run holds only iPad"),
                    (run(carried={**lease, "record": "another-mac"}), "lease is from another-mac's record"),
                    (run(carried={**lease, "until": later(2)}), "leaving 0s for a run"),
                    (run(carried=None), "physical devices are reserved in workstation's device record")]
        for (code, _output, error), message in refusals:
            with self.subTest(message):
                self.assertEqual(code, 2)
                self.assertIn(message, error)
        self.assertFalse(self.marker.exists())
        code, _output, error = run(TABLET)
        self.assertEqual(code, 0, error)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.path.read_bytes(), before)
