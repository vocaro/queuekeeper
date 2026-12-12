import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import cli, config, offload_host, resources
from queuekeeper_apple import app_builds, device_notifications
from queuekeeper_mobile import devices
from queuekeeper_mac_desktop import reservations
import host_isolation
from test_support import farm as farm_fixture
from host_isolation import stretched
from test_support.devices import (
    PHONE, TABLET, DUO, SANDBOX_EXEC, DENY_PS, PROBE, WRITER, later, live, approval, Later, scratch, Devicectl, LOGS, alive, Watches, BANNER, NO_TESTS, SOME_TESTS
)
from queuekeeper.resources import process_start

# Well-formed, invented identifiers: hardware UDIDs and a simulator UUID.
# A sandbox that refuses to start ps, as an app's sandbox does, and allows the rest.
# Writes the entry it is given, as the record shows it during the run, to a file.













class DeviceRecordTests(unittest.TestCase):
    def setUp(self):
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

    def test_the_default_record_survives_a_restart_and_ignores_a_session_home_or_tmpdir(self):
        account = Path(pwd.getpwuid(os.getuid()).pw_dir)
        with patch.dict(os.environ, {"HOME": str(self.root), "TMPDIR": str(self.root)}):
            del os.environ[devices.OVERRIDE]
            chosen = devices.record_path()
        base = "Library/Application Support" if sys.platform == "darwin" else ".local/state"
        self.assertEqual(chosen, account / base / "queuekeeper/device-handoff.json")
        self.assertFalse(devices.restart_emptied(chosen))
        temporary = [Path(tempfile.gettempdir()).resolve()]
        if sys.platform == "darwin":
            temporary.append(Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()).resolve())
        for directory in temporary:
            self.assertNotIn(directory, chosen.resolve().parents)

    def test_locations_a_restart_empties_are_refused(self):
        for path in ["/private/tmp/shared-device-handoff.json", "/tmp/exampleproject-example-project-device-handoff.json"]:
            with self.subTest(path):
                with self.assertRaisesRegex(ValueError, "emptied by a restart"):
                    devices.Record(path)
                with patch.dict(os.environ, {devices.OVERRIDE: path}):
                    code, _output, error = self.cli("status")
                self.assertEqual(code, 2)
                self.assertIn("emptied by a restart", error)
        self.assertEqual(devices.Record().path, self.path)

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
        return devices.Record(path).load()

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
        with self.assertRaises(devices.Stale):
            self.record.update("iPhone", owner="session-a", revision=first["revision"], run="stale read")
        with self.assertRaises(devices.Stale):
            self.reserve(owner="session-c", revision=0)
        with self.assertRaisesRegex(devices.Refused, "not held by session-b"):
            self.record.update("iPhone", owner="session-b", revision=second["revision"], run="taken")
        with self.assertRaisesRegex(devices.Refused, "held by session-a"):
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
        self.assertEqual(devices.condition(entry), "held")
        with self.assertRaisesRegex(devices.Refused, "held by session-a"):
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
        self.assertEqual(devices.condition(entry), "active")
        with self.assertRaisesRegex(devices.Refused, "active run"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        with self.assertRaisesRegex(devices.Refused, "still running"):
            self.record.recover("iPhone", by="session-b", revision=entry["revision"], verified="nothing yet")
        child.kill()
        child.wait()
        self.assertEqual(devices.condition(entry), "orphan")
        with self.assertRaisesRegex(devices.Refused, "orphan"):
            self.reserve(owner="session-b", revision=entry["revision"])
        released = self.record.recover("iPhone", by="session-b", revision=entry["revision"],
                                       verified="no owned processes on the device; VoiceOver as recorded")
        self.assertEqual((released["state"], released["lastOwnerChatID"]), ("released", "session-a"))
        self.assertEqual(released["recovery"]["condition"], "orphan")
        self.reserve(owner="session-b", revision=released["revision"])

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

    def test_explicit_uncertainty_without_a_known_pid_cannot_be_auto_released(self):
        entry = self.reserve()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"],
                                   uncertain=True, run={"uncertainty": "launch may have completed without its PID"})
        before = self.path.read_bytes()
        with self.assertRaisesRegex(devices.Refused, "unresolved uncertainty"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"],
                                outcome="caller ended", restoration="no PID was observed")
        self.assertEqual(self.path.read_bytes(), before)
        recovered = self.record.recover("iPhone", by="owner", revision=entry["revision"],
                                        verified="exact executable census is empty and request ended")
        self.assertEqual(recovered["state"], "released")
        self.assertNotIn("uncertain", recovered)
        self.assertIn("without its PID", recovered["run"]["uncertainty"])

    def test_foreground_finally_retains_explicit_unknown_launch_uncertainty(self):
        from queuekeeper_mac_desktop import foreground
        from queuekeeper_apple.voiceover import state
        with patch.object(foreground, "farm_mac", return_value=True), \
             patch.object(foreground, "front", return_value="owned control"), \
             patch.object(foreground.offload_host, "mac_name", return_value="test Mac"):
            # Independent positive control: the normal context still releases.
            with foreground.slot("positive", timeout=stretched(1), record=self.record,
                                 ready=lambda: [], voiceover=lambda: False, said=lambda _: None):
                pass
            self.assertEqual(self.record.entry(devices.FOREGROUND)["state"], "released")
            with self.assertRaisesRegex(state.TransitionFailed, "original state was not restored"):
                # The state guard refuses restoration over unrelated process uncertainty.
                with foreground.slot("unknown launch", timeout=stretched(1), record=self.record,
                                     ready=lambda: [], voiceover=lambda: False, said=lambda _: None) as owner:
                    entry = self.record.entry(devices.FOREGROUND)
                    self.record.update(devices.FOREGROUND, owner=owner, revision=entry["revision"],
                                       uncertain=True, run={"uncertainty": "launch completion is unknown"})
            retained = self.record.entry(devices.FOREGROUND)
            self.assertEqual(devices.condition(retained), "uncertain")
            self.assertTrue(retained["activeRun"])
            self.assertTrue(retained["uncertain"])
            self.assertIsNotNone(retained["ownerChatID"])

    def test_unverified_restoration_keeps_the_device_until_its_owner_releases_it(self):
        entry = self.reserve()
        entry = self.record.update("iPhone", owner="session-a", revision=entry["revision"], state="restoration-unverified")
        self.assertEqual(devices.condition(entry), "uncertain")
        with self.assertRaisesRegex(devices.Refused, "uncertain"):
            self.reserve(owner="session-b", revision=entry["revision"])
        for change in [{"uncertain": False}, {"state": "released"}]:
            with self.assertRaises(ValueError):
                self.record.update("iPhone", owner="session-a", revision=entry["revision"], **change)
        with self.assertRaisesRegex(ValueError, "outcome"):
            self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="", restoration="")
        released = self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="Xcode exit 0",
                                       restoration="VoiceOver as recorded; no owned processes")
        self.assertEqual(devices.condition(released), "released")
        self.assertIsNone(released["ownerChatID"])
        self.assertEqual(released["lastOwnerChatID"], "session-a")

    def test_one_device_is_never_held_under_two_keys_or_named_loosely(self):
        self.reserve(device=PHONE)
        with self.assertRaisesRegex(devices.Refused, "same device"):
            self.reserve("Phone alias", owner="session-b", device=PHONE)
        for name in ["booted", PHONE.lower(), "Owner's iPhone"]:
            with self.assertRaisesRegex(ValueError, "UDID"):
                self.reserve("iPad", device=name)
        entry = self.record.entry("iPhone")
        self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")
        self.reserve("Phone alias", owner="session-b", device=PHONE)

    def test_a_hardware_udid_is_physical_and_a_simulators_is_not(self):
        for udid in [PHONE, PHONE.lower(), "A" * 40]:
            self.assertTrue(devices.physical(udid), udid)
        for udid in [DUO, None, "", "booted", "00008130-001A2C3E"]:
            self.assertFalse(devices.physical(udid), udid)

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
                                            device=PHONE.replace("C", "E"))["device"], PHONE.replace("C", "E"))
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
            self.reserve("iPad", device=PHONE.replace("C", "D"))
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

    def test_a_held_lock_refuses_after_its_timeout_without_writing(self):
        self.reserve()
        before = self.path.read_bytes()
        descriptor = os.open(self.record.lock, os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        waiting = devices.Record(self.path, timeout=0.1)  # fixed: the refusal at 0.1 s is the behavior under test
        with self.assertRaisesRegex(TimeoutError, "nothing was changed"):
            waiting.update("iPhone", owner="session-a", revision=1, run="blocked")
        self.assertEqual(self.path.read_bytes(), before)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        self.assertEqual(waiting.update("iPhone", owner="session-a", revision=1, run="after")["revision"], 2)

    def test_an_unreadable_or_foreign_record_is_never_replaced(self):
        for text in ["{not json", json.dumps({"devices": {}})]:
            with self.subTest(text):
                self.path.write_text(text)
                with self.assertRaises(devices.Refused):
                    self.reserve()
                self.assertEqual(self.path.read_text(), text)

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

    def test_status_lists_the_mac_foreground_entry_free_then_with_its_holder_and_window(self):
        self.assertIn(f"{devices.FOREGROUND}: free; agree a window with the owner, then reserve it until the window "
                      "ends", self.cli("status")[1])
        entry = self.foreground()
        self.assertNotIn("device", entry)
        self.assertNotIn("approval", entry)
        code, output, _error = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn(f"{devices.FOREGROUND}: held; owner session-a, state reserved, expected release "
                      f"{entry['expectedReleaseBy']}", output)
        self.assertNotIn("approved by", output)

    def held_by(self, pid, start, due):
        """A reserved simulator whose holder and expected release are these."""
        entry = devices.Record(self.path).reserve("Pool iPhone 1", owner="session-a", revision=0, purpose="tests",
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
            command = devices.offload_host.recover_command(key, revision, host=host, toolkit=config.TOOLKIT_ROOT)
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
        command = devices.offload_host.recover_command(key, 7, shlex.quote(verified), host="worker",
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
        with patch.object(devices.offload_host, "listing", return_value=None):
            self.assertIn("could not be listed", self.cli("status")[1])

    def test_a_second_foreground_reservation_is_refused(self):
        entry = self.foreground()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(devices.Refused, "held by session-a"):
            self.foreground(owner="session-b", revision=entry["revision"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_foreground_reservation_records_no_approval_and_none_can_be_added(self):
        # The owner's decision of 2026-11-06 (#207): mac-foreground is scheduled as the devices are.
        invalid = [({"approval": approval()}, f"a reservation of {devices.FOREGROUND} records no approval"),
                   ({"approval": approval(until="released")}, "records no approval"),
                   ({"device": PHONE}, "names no device")]
        for options, message in invalid:
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.foreground(**options)
        self.assertFalse(self.path.exists())
        code, _output, error = self.cli("reserve", devices.FOREGROUND, "--owner", "s", "--revision", "0", "--purpose",
                                        "p", "--release-by", later(), "--approved-by", "owner", "--approved-at",
                                        later(-1), "--approved-until", later(60), "--approval-words", "until 6")
        self.assertEqual(code, 2)
        self.assertIn("records no approval", error)
        self.assertFalse(self.path.exists())
        code, output, error = self.cli("reserve", devices.FOREGROUND, "--owner", "s", "--revision", "0", "--purpose",
                                       "p", "--release-by", later())
        self.assertEqual(code, 0, error)
        self.assertNotIn("approval", json.loads(output)["entry"])
        self.path.unlink()
        entry = self.foreground(release_by=later(600))
        for change in [{"approval": approval(until=later(600))}, {"ownedProcesses": []}]:
            with self.subTest(change=sorted(change)), self.assertRaisesRegex(ValueError, "itself"):
                self.record.update(devices.FOREGROUND, owner="session-a", revision=entry["revision"], **change)
        code, _output, error = self.cli("update", devices.FOREGROUND, "--owner", "session-a", "--revision",
                                        str(entry["revision"]), "--set", f"approval={json.dumps(approval())}")
        self.assertEqual(code, 2)
        self.assertIn("itself", error)

    def test_a_passed_window_releases_nothing_and_refuses_foreground_work_on_this_mac(self):
        entry = self.foreground()
        self.assertEqual(devices.require_foreground("session-a")["ownerChatID"], "session-a")
        self.assertEqual(self.cli("check", "--owner", "session-a")[1].strip(),
                         f"{devices.FOREGROUND}: held by session-a for attended Mac XCUITest, expected release "
                         f"{entry['expectedReleaseBy']}")
        with patch.object(devices, "datetime", Later), patch.object(reservations, "datetime", Later):
            self.assertEqual(devices.condition(self.record.entry(devices.FOREGROUND)), "held")
            with self.assertRaisesRegex(devices.Refused, f"window agreed for {devices.FOREGROUND} ended at"):
                devices.require_foreground("session-a")
            self.assertEqual(self.cli("check", "--owner", "session-a")[0], 2)
            with self.assertRaisesRegex(devices.Refused, "held by session-a"):
                self.foreground(owner="session-b", revision=entry["revision"], release_by=later(300))
            output = self.cli("status")[1]
        self.assertIn("overdue, which releases nothing", output)
        self.assertIn("its window has ended; foreground actions are refused", output)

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

    def test_an_older_foreground_reservation_stops_once_its_recorded_approval_ends(self):
        self.foreground(release_by=later(120))
        value = json.loads(self.path.read_text())
        value["devices"][devices.FOREGROUND]["approval"] = approval(at=later(-90), until=later(-30))
        self.path.write_text(json.dumps(value))
        with self.assertRaisesRegex(devices.Refused, f"approval of {devices.FOREGROUND} ended at"):
            devices.require_foreground("session-a")
        self.assertIn("approval ended; foreground actions are refused", self.cli("status")[1])

    def test_the_foreground_check_refuses_other_sessions_and_orphans_on_any_runner(self):
        with self.assertRaisesRegex(devices.Refused, "nobody holds"):
            devices.require_foreground("session-a")
        entry = self.foreground()
        for owner, message in [("session-b", "held by session-a"), (None, "name the session")]:
            with self.subTest(owner=owner), self.assertRaisesRegex(devices.Refused, message):
                devices.require_foreground(owner)
        self.assertEqual(self.cli("check", "--owner", "session-a")[0], 0)
        self.assertEqual(self.cli("check", "--owner", "session-b")[0], 2)
        with patch.dict(os.environ, {devices.OWNER: "session-a"}):
            self.assertEqual(self.cli("check")[0], 0)
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.record.update(devices.FOREGROUND, owner="session-a", revision=entry["revision"], state="testing",
                           activeRun=True, hostProcessIdentifier=child.pid)
        self.assertEqual(devices.require_foreground("session-a")["state"], "testing")
        child.kill()
        child.wait()
        with self.assertRaisesRegex(devices.Refused, "orphan"):
            devices.require_foreground("session-a")
        # A GitHub-hosted runner once passed without a reservation; no runner does now.
        with patch.dict(os.environ, {"RUNNER_ENVIRONMENT": "github-hosted"}), \
             self.assertRaisesRegex(devices.Refused, "held by session-a"):
            devices.require_foreground("session-b")

    @unittest.skipUnless(Path(SANDBOX_EXEC).exists(), "no sandbox-exec to deny ps with")
    def test_a_sandboxed_runner_that_may_not_start_ps_still_checks_an_active_runs_foreground(self):
        # As queuekeeper holds another Mac's foreground: the entry's active run is a live process. A
        # sandboxed XCTest runner then checks it, and its sandbox refuses to start ps.
        entry = self.foreground()
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.record.update(devices.FOREGROUND, owner="session-a", revision=entry["revision"], state="testing",
                           activeRun=True, hostProcessIdentifier=child.pid)
        check = ("import subprocess\nfrom queuekeeper_apple import devices\n"
                 "try:\n    subprocess.run(['ps', '-p', '1'], capture_output=True)\n    print('ps ran')\n"
                 "except PermissionError:\n    print('ps refused')\n"
                 "try:\n    print(devices.require_foreground('session-a')['state'])\n"
                 "except devices.Refused as refused:\n    print('refused:', refused)\n")

        def sandboxed():
            environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath(), devices.OVERRIDE: str(self.path)}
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
        with self.assertRaisesRegex(devices.Refused, "not running"):
            self.record.update(devices.FOREGROUND, owner="session-a", revision=entry["revision"], own=[99999999])
        code, output, _error = self.cli("update", devices.FOREGROUND, "--owner", "session-a",
                                        "--revision", str(entry["revision"]), "--own", str(child.pid))
        self.assertEqual(code, 0)
        entry = json.loads(output)["entry"]
        self.assertEqual([item["pid"] for item in entry["ownedProcesses"]], [child.pid])
        with self.assertRaisesRegex(devices.Refused, "still running"):
            self.record.release(devices.FOREGROUND, owner="session-a", revision=entry["revision"], outcome="o",
                                restoration="r", frontmost="restored")
        with self.assertRaisesRegex(devices.Refused, "still running"):
            self.record.recover(devices.FOREGROUND, by="session-b", revision=entry["revision"], verified="v")
        child.kill()
        child.wait()
        with self.assertRaisesRegex(ValueError, "frontmost"):
            self.record.release(devices.FOREGROUND, owner="session-a", revision=entry["revision"], outcome="o",
                                restoration="r")
        code, output, _error = self.cli("release", devices.FOREGROUND, "--owner", "session-a", "--revision",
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
            with patch.dict(os.environ, {devices.OWNER: owner} if owner else {}), \
                 patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.root / "slots"),
                                         "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate")}), \
                 patch.object(cli, "source_identity", return_value={}), \
                 patch.object(cli, "refresh_policy", return_value=None), contextlib.redirect_stderr(StringIO()) as error:
                return cli.main(["--project", str(project), "run", "--here", "ui"]), error.getvalue()
        self.assertEqual(run("session-a"), (2, f"queuekeeper: nobody holds {devices.FOREGROUND}; before foreground work, "
                                               "agree a window with the owner and reserve it until the window ends\n"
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

    def test_while_sessions_wait_only_the_first_in_line_may_reserve(self):
        entry = self.released_tablet()
        first, second = self.waiter(), self.waiter()
        self.assertEqual(self.record.join("iPad", owner="session-b", purpose="first", pid=first.pid), 1)
        self.assertEqual(self.record.join("iPad", owner="session-c", purpose="second", pid=second.pid), 2)
        with self.assertRaisesRegex(devices.Refused, "already waits"):
            self.record.join("iPad", owner="session-c", purpose="again", pid=second.pid)
        # A reservation waits its turn too.
        for owner in ("session-a", "session-c"):
            with self.assertRaisesRegex(devices.Refused, "2 waiting for iPad, first session-b"):
                self.reserve("iPad", owner=owner, revision=entry["revision"], device=TABLET)
        # A waiter whose process is gone drops out of line.
        first.kill()
        first.wait()
        self.assertEqual([item["owner"] for item in devices.waiting(self.record.load(), "iPad")], ["session-c"])
        taken = self.reserve("iPad", owner="session-c", revision=entry["revision"], device=TABLET)
        self.assertEqual(taken["ownerChatID"], "session-c")
        self.assertEqual(devices.waiting(self.record.load(), "iPad"), [])
        self.assertEqual(self.record.load()[devices.QUEUES]["iPad"], [])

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

    def test_a_take_that_waits_too_long_leaves_the_line_and_reserves_nothing(self):
        held = self.reserve("iPad", device=TABLET)
        with self.assertRaisesRegex(TimeoutError, "nothing was reserved"):
            self.record.take("iPad", owner="session-b", purpose="p", release_by=later(), timeout=0.05, poll=0.01,
                             said=lambda _text: None)
        self.assertEqual(devices.waiting(self.record.load(), "iPad"), [])
        self.assertEqual(self.record.entry("iPad")["revision"], held["revision"])
        self.assertEqual(self.record.entry("iPad")["ownerChatID"], "session-a")

    def released_phone(self):
        entry = self.reserve("iPhone", device=PHONE)
        return self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o",
                                   restoration="r")

    def test_the_iphone_is_taken_in_turn_as_the_ipad_is(self):
        # The owner's decision of 2026-11-06: neither take checks an approval; asking the owner before using
        # the iPhone, his personal phone, is between the session and the owner.
        self.released_tablet()
        self.released_phone()
        for key, device in (("iPad", TABLET), ("iPhone", PHONE)):
            taken = self.record.take(key, owner="session-b", purpose="p", release_by=later(), timeout=stretched(5),
                                     poll=0.01, said=lambda _text: None)
            self.assertEqual((taken["ownerChatID"], taken["device"]), ("session-b", device))
            self.assertNotIn("approval", taken)
            self.record.release(key, owner="session-b", revision=taken["revision"], outcome="o", restoration="r")
        code, output, _error = self.cli("take", "iPhone", "--owner", "session-d", "--purpose", "p",
                                        "--release-by", later())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["entry"]["ownerChatID"], "session-d")
        self.assertIn("take it in turn with `devices take iPhone`", self.cli("status")[1])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            devices.main(["take", "iPhone", "--owner", "s", "--purpose", "p", "--release-by", later(),
                          "--approved-by", "owner"])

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
        with self.assertRaisesRegex(devices.Refused, "launched apps com.example.Host.*--apps-quit"):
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
        for line in ("iPhone: held; owner session-a", f"{devices.FOREGROUND}: held; owner session-a",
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
        self.assertNotIn(f"{devices.FOREGROUND}: ", output)
        self.assertNotIn("Duo: released", output)
        # A released entry is held by no one, though it names its last owner.
        output = self.cli("status", "--owner", "session-c")[1]
        self.assertNotIn("Duo: released", output)
        self.assertIn("session-c holds no reservation in this record", output)

    def test_status_mine_lists_what_the_default_owner_holds(self):
        self.owned()
        with patch.dict(os.environ, {devices.OWNER: "session-a"}):
            code, output, error = self.cli("status", "--mine")
        self.assertEqual(code, 0, error)
        self.assertIn("iPhone: held; owner session-a", output)
        self.assertIn(f"{devices.FOREGROUND}: held; owner session-a", output)
        self.assertNotIn("iPad: held", output)
        self.assertNotIn("Duo: released", output)
        # Without $QUEUEKEEPER_DEVICE_OWNER it is the agent session's, as `simulator-pool release --mine` resolves it.
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-b", "CODEX_THREAD_ID": ""}):
            output = self.cli("status", "--mine")[1]
        self.assertIn("iPad: held; owner session-b", output)
        self.assertNotIn("iPhone: held", output)

    def test_status_owner_with_no_match_says_so(self):
        self.owned()
        code, output, error = self.cli("status", "--owner", "session-z")
        self.assertEqual(code, 0, error)
        self.assertIn("session-z holds no reservation in this record", output)
        for key in ("iPhone: held", "iPad: held", "Duo: released", f"{devices.FOREGROUND}: "):
            self.assertNotIn(key, output)

    def test_status_mine_with_no_default_owner_and_both_filters_are_refused(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}):
            code, _output, error = self.cli("status", "--mine")
        self.assertEqual(code, 2)
        self.assertIn("name it with --owner", error)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            devices.main(["status", "--mine", "--owner", "session-a"])


class BoundedRunTests(unittest.TestCase):
    def setUp(self):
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
        self.record._replace(value)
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
        script = ("import os, signal, sys; from queuekeeper_apple import devices\n"
                  "def own(_bounded, pid):\n"
                  f"    open({str(started)!r}, 'w').write(str(pid)); os.kill(os.getpid(), signal.SIGKILL)\n"
                  "devices.BoundedRun.own = own\n"
                  "devices.main(sys.argv[1:])\n")
        launcher = subprocess.run([sys.executable, "-c", script, "run", "iPad", "--owner", "session-a", "--", *self.mark()],
                                  env={**os.environ, "PYTHONPATH": host_isolation.pythonpath()}, capture_output=True, text=True,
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

    def test_a_command_that_names_another_device_is_refused_and_runs_nothing(self):
        self.hold()
        self.hold("iPhone", device=PHONE, owner="session-b")
        self.hold("Example Duo 1", device=DUO, owner="session-b")
        # Another entry's device, by destination or option, a hardware UDID no entry holds, and another
        # entry's simulator are each a device the run does not hold.
        for word, holder in [(f"platform=iOS,id={PHONE}", "iPhone"), (PHONE.lower(), "iPhone"),
                             ("00008020-0011223344556677", None), ("0123456789abcdef0123456789abcdef01234567", None),
                             (DUO, "Example Duo 1")]:
            with self.subTest(word):
                before = self.path.read_bytes()
                code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", *self.mark(word))
                self.assertEqual(code, 2)
                udid = word.upper().rpartition("=")[2]
                self.assertIn(f"the command names {udid}" + (f", {holder}'s device," if holder else " but"), error)
                self.assertIn(f"holds only iPad ({TABLET})", error)
                self.assertFalse(self.marker.exists())
                self.assertEqual(self.path.read_bytes(), before)
        # Positive controls: a UUID no entry holds, such as a store's, and a SHA-256 are not devices.
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--",
                                        *self.mark("C6E2A1F4-1D2B-4E5F-8A9B-0C1D2E3F4A5B", "ab" * 32, TABLET))
        self.assertEqual(code, 0, error)
        self.assertEqual(self.marker.read_text(), "ran")

    def test_a_code_signing_identity_is_no_device_where_a_signing_setting_or_option_takes_it(self):
        # Invented: a signing identity's SHA-1 and an older device's UDID, both forty hex digits (#86).
        identity, older = "96DAB4C8A3D308C37BCC5C7E987AB6FE05F16008", "AB12" * 10
        for words in [["env", f"SIGN_IDENTITY={identity}", "bash", "probe.sh"],
                      ["xcodebuild", f'CODE_SIGN_IDENTITY="{identity.lower()}"'],
                      ["codesign", "--force", "-s", identity, "App.app"], ["codesign", f"--sign={identity}"],
                      ["bash", "-c", f"codesign -f -s '{identity}' App.app"],
                      ["security", "find-certificate", "--identity", identity]]:
            with self.subTest(words):
                self.assertEqual(devices.named(words), set())
        # Negative controls: the same digits anywhere else, -s outside codesign's command, a shorter
        # UDID a signing setting names, and a UDID beside a signing identity.
        for words, udid in [(["echo", identity], identity), (["adb", "-s", identity], identity),
                            (["echo", "codesign;", "tool", "-s", identity], identity),
                            ([f"platform=iOS,id={identity}"], identity), (["IDENTITY", identity], identity),
                            ([f"SIGN_IDENTITY={PHONE}"], PHONE),
                            (["env", f"SIGN_IDENTITY={identity}", "probe", f"id={older}"], older)]:
            with self.subTest(words):
                self.assertEqual(devices.named(words), {udid})
        # A device the record knows is named wherever it appears.
        self.assertEqual(devices.named([f"SIGN_IDENTITY={identity}"], [identity.lower()]), {identity})

    def test_the_path_of_a_pinned_checkout_names_no_device(self):
        # A copy of Queuekeeper, whose commit the project's Git does not know (vocaro/queuekeeper#449).
        pins, commit, absent = self.root / "pins", "ab12" * 10, "cd34" * 10
        copy = pins / "queuekeeper" / commit / "queuekeeper"
        git = self.root / "private"
        git.mkdir()
        (git / "HEAD").write_text(commit + "\n")
        copy.mkdir(parents=True)
        (copy / ".git").write_text(f"gitdir: {git}\n")
        self.hold()
        with patch.dict(os.environ, {offload_host.PINS_DIRECTORY: str(pins)}):
            # What `qk app run` runs on a device, from the copy.
            with patch.object(app_builds, "python_path", lambda module: f"{copy}/src/python:{copy}/plugins/apple/src"):
                command = app_builds.device_command({"app": "/builds/Demo.app", "bundle": "com.example.demo"})
            self.assertIn(commit, " ".join(command))
            command = [word.replace("{udid}", TABLET) for word in command]
            devices.BoundedRun(["iPad"], "session-a", command, record=self.record, root=self.root)
            for words in [[f"{copy}/bin/qk"], ["bash", "-c", f"'{copy}/bin/qk' doctor"], [str(copy)]]:
                with self.subTest(words):
                    self.assertEqual(devices.named(words, root=self.root), set())
            # Any other device the command names is still refused, forty digits or not, whoever knows it.
            for other in [PHONE, absent.upper()]:
                with self.subTest(other), self.assertRaisesRegex(devices.Refused, f"the command names {other}"):
                    devices.BoundedRun(["iPad"], "session-a", [*command, other], record=self.record, root=self.root)
            # The commit anywhere but in the copy's path, and a path that is no such copy's.
            for words, udid in [([str(copy), commit], commit), ([f"id={commit}"], commit),
                                ([f"{copy}-other"], commit), ([f"/elsewhere{copy}"], commit),
                                ([f"{pins}/other/{commit}/other"], commit),
                                ([f"{pins}/queuekeeper/{commit}"], commit),
                                ([f"{pins}/queuekeeper/{absent}/queuekeeper"], absent)]:
                with self.subTest(words):
                    self.assertEqual(devices.named(words, root=self.root), {udid.upper()})
            self.assertEqual(devices.named([str(copy)], known=[commit], root=self.root), {commit.upper()})

    def test_a_declared_commit_exempts_only_its_exact_argument_and_never_a_known_device(self):
        commit = "ab12" * 10
        self.assertEqual(devices.named(["tool", commit], commits=[commit]), set())
        self.assertEqual(devices.named(["tool", commit.upper()], commits=[commit]), set())
        for word in [f"id={commit}", f"--device={commit}", f"tool {commit}"]:
            with self.subTest(word=word):
                self.assertEqual(devices.named([word], commits=[commit]), {commit.upper()})
        self.assertEqual(devices.named(["--device", commit], commits=[commit]), {commit.upper()})
        # Masking a commit must not move the next argument into a signing option's value.
        other = "cd34" * 10
        self.assertEqual(devices.named(["codesign", "-s", commit, other], commits=[commit]), {other.upper()})
        self.assertEqual(devices.named([commit], known=[commit], commits=[commit]), {commit.upper()})
        self.assertEqual(devices.named([commit, PHONE], commits=[commit]), {PHONE})
        self.hold()
        # The bounded leased path shares the same check, including known devices.
        devices.BoundedRun(["iPad"], "session-a", [commit], record=self.record, commits=[commit])
        with self.assertRaises(devices.Refused):
            devices.BoundedRun(["iPad"], "session-a", [f"id={commit}"], record=self.record, commits=[commit])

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

    def test_a_stop_ends_the_command_and_is_recorded_as_the_runs_outcome(self):
        self.hold()
        started = self.root / "started"
        launcher = subprocess.Popen(
            [sys.executable, "-m", "queuekeeper_apple.devices", "run", "iPad", "--owner", "session-a", "--",
             sys.executable, "-c", f"import sys, time; open(sys.argv[1], 'w').close(); time.sleep({stretched(60)})",
             str(started)],
            env={**os.environ, "PYTHONPATH": host_isolation.pythonpath()}, stderr=subprocess.PIPE, text=True,
            preexec_fn=host_isolation.default_signals)
        self.addCleanup(launcher.kill)
        # The command can start before the launcher's record names it, so both are awaited.
        recorded = lambda: started.exists() and "ownedProcesses" in self.record.entry("iPad")
        deadline = time.monotonic() + stretched(30)
        while not recorded() and launcher.poll() is None and time.monotonic() < deadline: time.sleep(0.05)
        self.assertTrue(recorded(), launcher.stderr.read() if launcher.poll() is not None else "not started")
        [command] = self.record.entry("iPad")["ownedProcesses"]
        launcher.send_signal(signal.SIGTERM)
        _output, error = launcher.communicate(timeout=stretched(60))
        self.assertEqual(launcher.returncode, -signal.SIGTERM, error)
        entry = self.record.entry("iPad")
        self.assertEqual(devices.condition(entry), "held")
        self.assertIn("Stopped by SIGTERM", entry["run"]["outcome"])
        # The stop ended the command before the launcher recorded the outcome.
        self.assertNotEqual(process_start(command["pid"]), command["start"])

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




class NotificationTests(unittest.TestCase):
    """The owner's notifications during a run on a paired device (#144)."""

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "device-handoff.json"
        self.record = devices.Record(self.path)
        self.device = Devicectl()
        for patcher in (patch.dict(os.environ, {devices.OVERRIDE: str(self.path)}),
                        patch.object(device_notifications, "run", self.device)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in (devices.OWNER, devices.LEASE, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def first(self, key="iPad", device=TABLET):
        """key's first reservation, which records its device, released again."""
        entry = self.record.reserve(key, owner="first", revision=0, purpose="p", release_by=later(), device=device)
        return self.record.release(key, owner="first", revision=entry["revision"], outcome="o", restoration="r")

    def setup(self, key="iPad"):
        code, output, error = self.cli("notifications", "setup", key, "--by", "owner", "--at", later(-1),
                                       "--words", "the shortcuts are on the iPad")
        self.assertEqual(code, 0, error)
        return json.loads(output)["setup"]

    def take(self, key="iPad", owner="session-a"):
        window = () if key == "iPad" else ("--approved-by", "owner", "--approved-at", later(-1),
                                           "--approved-until", later(60))
        code, output, error = self.cli("take", key, "--owner", owner, "--purpose", "VoiceOver run",
                                       "--release-by", later(), *window)
        self.assertEqual(code, 0, error)
        return json.loads(output)["entry"], error

    def silence_url(self):
        return "shortcuts://run-shortcut?name=Vocaro%20Silence%20Notifications"

    def restore_url(self):
        return "shortcuts://run-shortcut?name=Vocaro%20Restore%20Notifications"

    def test_the_shortcuts_are_run_by_url_through_devicectl_on_the_named_device(self):
        self.assertEqual(device_notifications.url(device_notifications.SILENCE), self.silence_url())
        self.assertEqual(device_notifications.command(TABLET, device_notifications.RESTORE),
                         ["xcrun", "devicectl", "--timeout", str(device_notifications.TIMEOUT), "device", "process",
                          "launch", "--device", TABLET, "--payload-url", self.restore_url(), "com.apple.shortcuts"])
        self.assertEqual(device_notifications.trigger(TABLET, device_notifications.SILENCE)[0], True)
        self.device.answers.append((1, "ERROR: The device has not been unlocked recently"))
        opened, said = device_notifications.trigger(TABLET, device_notifications.SILENCE)
        self.assertFalse(opened)
        self.assertIn("(exit 1): ERROR: The device has not been unlocked recently", said)
        self.device.answers.append((None, "no answer within 150s"))
        self.assertIn("it did not finish", device_notifications.trigger(TABLET, device_notifications.SILENCE)[1])

    def test_custom_shortcuts_are_kept_with_the_pending_restore(self):
        self.first()
        before = self.path.read_bytes()
        code, _, _ = self.cli("notifications", "setup", "iPad", "--by", "owner", "--at", later(-1),
                              "--silence-shortcut", "Silence Testing")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.path.read_bytes(), before)
        code, output, error = self.cli("notifications", "setup", "iPad", "--by", "owner", "--at", later(-1),
                                       "--silence-shortcut", "Silence Testing", "--restore-shortcut", "Restore Testing")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["setup"]["restore"], "Restore Testing")
        entry, _ = self.take()
        self.assertEqual(self.device.shortcuts()[-1][1], device_notifications.url("Silence Testing"))
        self.assertEqual(entry["notifications"]["restoreShortcut"], "Restore Testing")
        self.setup()  # A later setup must not change a restore already pending.
        code, _, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                  "--outcome", "exit 0", "--restoration", "verified", "--apps-quit", "terminated")
        self.assertEqual(code, 0, error)
        self.assertEqual(self.device.shortcuts()[-1][1], device_notifications.url("Restore Testing"))

    def test_a_take_silences_the_device_and_its_release_puts_it_back(self):
        self.first()
        self.setup()
        entry, error = self.take()
        self.assertEqual(self.device.shortcuts(), [(TABLET, self.silence_url(), "com.apple.shortcuts")])
        notifications = entry["notifications"]
        self.assertEqual((notifications["silence"], notifications["restore"], notifications["confirmed"]),
                         ("requested", "pending", False))
        self.assertEqual(entry["launchedApps"], ["com.apple.shortcuts"])
        self.assertIn("not confirmed", error)
        self.assertIn("silencing shortcut run, not confirmed", self.cli("status")[1])
        # A session that releases through the record alone, skipping the restore, is refused.
        with self.assertRaisesRegex(devices.Refused, "not yet put back"):
            self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r",
                                apps_quit="q")
        code, output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                       "--outcome", "exit 0", "--restoration", "verified", "--apps-quit", "terminated")
        self.assertEqual(code, 0, error)
        released = json.loads(output)["entry"]
        self.assertEqual(self.device.shortcuts()[1], (TABLET, self.restore_url(), "com.apple.shortcuts"))
        self.assertEqual((released["state"], released["notifications"]["restore"]), ("released", "done"))
        self.assertNotIn("notifications", self.cli("status")[1].split("iPad: released")[1].split("\n")[0])

    def test_the_release_does_not_ask_the_session_about_the_shortcuts_app_its_take_opened(self):
        """historical issue 292: the session had launched nothing, and its release was refused for Shortcuts."""
        self.first()
        self.setup()
        entry, _error = self.take()
        self.assertEqual(entry["notifications"]["opened"], ["com.apple.shortcuts"])
        code, output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                       "--outcome", "exit 0", "--restoration", "verified")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["entry"]["state"], "released")

    def test_an_app_the_session_launched_still_needs_its_word_at_release(self):
        """Negative controls: beside the app queuekeeper opened, and the same app when the session says it launched it."""
        self.first()
        self.setup()
        entry, _error = self.take()
        for app, named in (("com.example.Host", "launched apps com.example.Host:"),
                           ("com.apple.shortcuts", "launched apps com.apple.shortcuts, com.example.Host:")):
            with self.subTest(app):
                entry = self.record.update("iPad", owner="session-a", revision=entry["revision"], launched=[app])
                code, _output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision",
                                                str(entry["revision"]), "--outcome", "o", "--restoration", "r")
                self.assertNotEqual(code, 0)
                self.assertIn(named, error)
                self.assertIn("--apps-quit", error)
                entry = self.record.entry("iPad")

    def test_a_failed_run_still_puts_the_notifications_back(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        code, _output, _error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c",
                                         "raise SystemExit(3)")
        self.assertEqual(code, 3)
        entry = self.record.entry("iPad")
        self.assertEqual((entry["run"]["outcome"], entry["run"]["notifications"]), ("exit 3", "requested"))
        code, output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                       "--outcome", "exit 3", "--restoration", "r", "--apps-quit", "terminated")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["entry"]["notifications"]["restore"], "done")
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()],
                         [self.silence_url(), self.restore_url()])

    def test_a_held_device_past_its_release_with_its_silencing_pending_is_said_and_within_the_grace_changed_by_nothing(self):
        """vocaro/queuekeeper#174: the iPhone stayed silenced 21 hours past its release, and nothing said so. Past the
        grace Queuekeeper puts them back itself (test_device_upkeep)."""
        from queuekeeper_mobile import doctor
        self.first()
        self.setup()
        entry, _error = self.take()
        self.assertEqual(devices.overdue_silences(self.record.load()["devices"]), [])
        self.assertEqual(doctor.overdue_silences(None, {}, self.record), [])
        value = json.loads(self.path.read_text())
        value["devices"]["iPad"]["expectedReleaseBy"] = later(-5)
        self.path.write_text(json.dumps(value))
        before = self.path.read_bytes()
        warned = doctor.overdue_silences(None, {}, self.record)
        self.assertEqual(len(warned), 1, warned)
        self.assertIn("iPad is held by session-a past its expected release", warned[0])
        self.assertIn("Do Not Disturb may still be on his device", warned[0])
        self.assertIn(f"`qk devices notifications restore iPad --owner session-a --revision {entry['revision']}`",
                      warned[0])
        self.assertIn("Queuekeeper puts them back by itself at", warned[0])
        self.assertIn(f"Overdue silencing: {warned[0]}", self.cli("status")[1])
        # Within the grace, saying so runs no shortcut and changes no entry.
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()], [self.silence_url()])
        # Once its holder puts them back, it is held and overdue but no longer said.
        code, _output, error = self.cli("notifications", "restore", "iPad", "--owner", "session-a", "--revision",
                                        str(entry["revision"]))
        self.assertEqual(code, 0, error)
        self.assertEqual(doctor.overdue_silences(None, {}, self.record), [])
        self.assertNotIn("Overdue silencing", self.cli("status")[1])

    def test_a_run_whose_process_died_is_put_back_at_attended_recovery(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        gone = live()
        entry = self.record.update("iPad", owner="session-a", revision=entry["revision"], activeRun=True,
                                   hostProcessIdentifier=gone.pid)
        gone.kill()
        gone.wait()
        self.assertEqual(devices.condition(entry), "orphan")
        code, output, error = self.cli("recover", "iPad", "--by", "session-b", "--revision", str(entry["revision"]),
                                       "--verified", "no owned processes")
        self.assertEqual(code, 0, error)
        recovered = json.loads(output)["entry"]
        self.assertEqual((recovered["state"], recovered["notifications"]["restore"]), ("released", "done"))
        self.assertEqual(self.device.shortcuts()[-1][1], self.restore_url())

    def test_a_recovery_refused_while_the_run_lives_runs_no_shortcut(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        entry = self.record.update("iPad", owner="session-a", revision=entry["revision"], activeRun=True,
                                   hostProcessIdentifier=child.pid)
        code, _output, error = self.cli("recover", "iPad", "--by", "session-b", "--revision", str(entry["revision"]),
                                        "--verified", "v")
        self.assertEqual(code, 2)
        self.assertIn("still running", error)
        self.assertEqual(len(self.device.shortcuts()), 1)

    def test_a_restore_that_fails_is_recorded_and_said_and_the_release_goes_on(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        self.device.answers.append((1, "ERROR: The device is unavailable"))
        code, output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                       "--outcome", "o", "--restoration", "r", "--apps-quit", "terminated")
        self.assertEqual(code, 0, error)
        released = json.loads(output)["entry"]
        self.assertEqual(released["notifications"]["restore"], "failed")
        self.assertIn("Do Not Disturb may still be on there: tell the owner", error)
        self.assertIn("not put back after the last run", self.cli("status")[1])

    def test_without_the_owners_setup_nothing_runs_and_the_session_is_told_what_to_ask(self):
        self.first()
        entry, error = self.take()
        self.assertEqual(self.device.commands, [])
        # Nothing was done, so the entry records nothing.
        self.assertNotIn("notifications", entry)
        self.assertIn("not silenced: the owner has recorded no notification shortcuts on iPad's device", error)
        self.assertIn("in the same message as the window, to turn on Do Not Disturb", error)
        self.assertIn("notifications: not silenced (nothing was done)", self.cli("status")[1])
        # The run says so before it starts, and records it.
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c", "pass")
        self.assertEqual(code, 0)
        self.assertIn("iPad's notifications are not silenced (nothing was done)", error)
        entry = self.record.entry("iPad")
        self.assertEqual(entry["run"]["notifications"], "nothing was done")
        # The owner turning Do Not Disturb on himself, recorded, lets the run start quietly; release runs nothing.
        code, output, error = self.cli("notifications", "by-owner", "iPad", "--owner", "session-a", "--revision",
                                       str(entry["revision"]), "--by", "owner", "--at", later(-1))
        self.assertEqual(code, 0, error)
        entry = json.loads(output)["entry"]
        code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c", "pass")
        self.assertNotIn("not silenced", error)
        entry = self.record.entry("iPad")
        code, _output, error = self.cli("release", "iPad", "--owner", "session-a", "--revision", str(entry["revision"]),
                                        "--outcome", "o", "--restoration", "r")
        self.assertEqual(code, 0, error)
        self.assertEqual(self.device.commands, [])

    def test_a_silencing_that_fails_is_said_still_put_back_and_can_be_tried_again(self):
        self.first()
        self.setup()
        self.device.answers.append((1, "ERROR: The device has not been unlocked recently"))
        entry, error = self.take()
        self.assertEqual((entry["notifications"]["silence"], entry["notifications"]["restore"]), ("failed", "pending"))
        self.assertIn("not silenced: devicectl could not open Shortcuts", error)
        code, output, error = self.cli("notifications", "silence", "iPad", "--owner", "session-a", "--revision",
                                       str(entry["revision"]))
        self.assertEqual(code, 0, error)
        entry = json.loads(output)["entry"]
        self.assertEqual(entry["notifications"]["silence"], "requested")
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()], [self.silence_url()] * 2)
        # Silenced already, asking again runs nothing.
        code, output, _error = self.cli("notifications", "silence", "iPad", "--owner", "session-a", "--revision",
                                        str(entry["revision"]))
        self.assertEqual((code, len(self.device.commands)), (0, 2))

    def notifications_command(self, action, entry, key="iPad"):
        code, output, error = self.cli("notifications", action, key, "--owner", "session-a", "--revision",
                                       str(entry["revision"]))
        self.assertEqual(code, 0, error)
        return json.loads(output)["entry"]

    def release_cli(self, entry, key="iPad"):
        code, output, error = self.cli("release", key, "--owner", "session-a", "--revision", str(entry["revision"]),
                                       "--outcome", "o", "--restoration", "r", "--apps-quit", "terminated")
        self.assertEqual(code, 0, error)
        return json.loads(output)["entry"]

    def test_take_of_a_named_physical_device_uses_the_same_notification_setup(self):
        key = "iPhone Duo"
        self.first(key, PHONE)
        self.setup(key)
        code, output, error = self.cli("take", key, "--owner", "session-a", "--purpose", "VoiceOver run",
                                       "--release-by", later())
        self.assertEqual(code, 0, error)
        entry = json.loads(output)["entry"]
        self.assertEqual((entry["device"], entry["notifications"]["silence"]), (PHONE, "requested"))
        self.assertEqual(self.device.shortcuts(), [(PHONE, self.silence_url(), "com.apple.shortcuts")])

    def test_a_run_warns_after_restoration_until_notifications_are_silenced_again(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        command = ("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c", "print('ran')")
        code, output, error = self.cli(*command)
        self.assertEqual((code, output), (0, "ran\n"))
        self.assertNotIn("not silenced", error)

        entry = self.notifications_command("restore", self.record.entry("iPad"))
        self.assertEqual(entry["notifications"]["restore"], "done")
        self.assertIn("notifications: not silenced (put back)", self.cli("status")[1])
        code, output, error = self.cli(*command)
        self.assertEqual((code, output), (0, "ran\n"))
        self.assertIn("warning: iPad's notifications are not silenced (put back)", error)
        self.assertLess(error.index("warning:"), error.index("exited with status 0"))
        entry = self.record.entry("iPad")
        self.assertEqual(entry["run"]["notifications"], "put back")

        self.notifications_command("silence", entry)
        code, output, error = self.cli(*command)
        self.assertEqual((code, output), (0, "ran\n"))
        self.assertNotIn("not silenced", error)

    def test_a_silencing_after_a_restore_in_one_hold_is_put_back_again_at_release(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        entry = self.notifications_command("restore", entry)
        self.assertEqual(entry["notifications"]["restore"], "done")
        entry = self.notifications_command("silence", entry)
        self.assertEqual((entry["notifications"]["silence"], entry["notifications"]["restore"]),
                         ("requested", "pending"))
        # Pending again, so the record alone refuses a release that skips the restore.
        with self.assertRaisesRegex(devices.Refused, "not yet put back"):
            self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r",
                                apps_quit="q")
        released = self.release_cli(entry)
        self.assertEqual((released["state"], released["notifications"]["restore"]), ("released", "done"))
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()],
                         [self.silence_url(), self.restore_url(), self.silence_url(), self.restore_url()])

    def test_a_silencing_after_a_restore_in_one_hold_is_put_back_again_at_recovery(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        entry = self.notifications_command("silence", self.notifications_command("restore", entry))
        gone = live()
        entry = self.record.update("iPad", owner="session-a", revision=entry["revision"], activeRun=True,
                                   hostProcessIdentifier=gone.pid)
        gone.kill()
        gone.wait()
        code, output, error = self.cli("recover", "iPad", "--by", "session-b", "--revision", str(entry["revision"]),
                                       "--verified", "no owned processes")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["entry"]["notifications"]["restore"], "done")
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()],
                         [self.silence_url(), self.restore_url(), self.silence_url(), self.restore_url()])

    def test_a_restore_with_no_silencing_after_it_is_not_run_again_at_release(self):
        self.first()
        self.setup()
        entry, _error = self.take()
        entry = self.notifications_command("restore", entry)
        # Restoring again with nothing pending runs nothing.
        entry = self.notifications_command("restore", entry)
        released = self.release_cli(entry)
        self.assertEqual((released["state"], released["notifications"]["restore"]), ("released", "done"))
        self.assertEqual([url for _device, url, _app in self.device.shortcuts()],
                         [self.silence_url(), self.restore_url()])

    def test_the_setup_belongs_to_the_device_it_was_made_on(self):
        with self.assertRaisesRegex(devices.Refused, "records no physical device"):
            self.record.notification_setup("iPad", by="owner", at=later(-1))
        with self.assertRaisesRegex(ValueError, "past ISO 8601"):
            self.record.notification_setup("iPad", by="owner", at=later(5))
        self.first()
        self.assertEqual(self.setup()["device"], TABLET)
        # Another device under the key, as after a replacement, is not covered.
        self.record.load()
        value = json.loads(self.path.read_text())
        value[devices.SETUP]["iPad"]["device"] = PHONE
        self.path.write_text(json.dumps(value))
        entry, error = self.take()
        self.assertEqual(self.device.commands, [])
        self.assertIn("recorded on another device", error)
        self.assertNotIn("notifications", entry)

    def test_a_simulator_or_the_mac_foreground_is_never_silenced(self):
        self.cli("notifications", "setup", "Example Duo 1", "--by", "owner", "--at", later(-1))
        code, output, error = self.cli("reserve", "Example Duo 1", "--owner", "s", "--revision", "0", "--purpose", "p",
                                       "--release-by", later(), "--device", DUO)
        self.assertEqual(code, 0, error)
        self.assertNotIn("notifications", json.loads(output)["entry"])
        self.assertEqual(self.device.commands, [])










class NotificationWatchTests(unittest.TestCase):
    """A notification that reaches the device during a run despite its silencing (#144, item 2)."""

    def setUp(self):
        temp = scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "device-handoff.json"
        self.record = devices.Record(self.path)
        for patcher in (patch.dict(os.environ, {devices.OVERRIDE: str(self.path)}),
                        patch.object(device_notifications, "run", Devicectl())):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in (devices.OWNER, devices.LEASE, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        entry = self.record.reserve("iPad", owner="session-a", revision=0, purpose="p", release_by=later(),
                                    device=TABLET)
        self.revision = entry["revision"]
        self.runs = self.root / "runs"

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def run_with(self, watches, status=0):
        """`devices run` of a command that counts its runs and exits with status, watched by watches."""
        with patch.object(device_notifications, "watch", watches):
            return self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c",
                            f"open({str(self.runs)!r}, 'a').write('x'); raise SystemExit({status})")

    def count(self):
        return len(self.runs.read_text()) if self.runs.exists() else 0

    def test_springboard_presenting_a_banner_is_found_and_nothing_else_is(self):
        banner = (LOGS / "springboard-banner.log").read_text()
        quiet = (LOGS / "springboard-quiet.log").read_text()
        # The owner's iPhone's lines (iOS 27.2): one banner, by the clock it appeared at, and not its posting or
        # its "will appear".
        self.assertEqual(device_notifications.presentations(banner), ["17:03:49"])
        self.assertTrue(device_notifications.lines(banner))
        # A notification Do Not Disturb kept from a banner, though posted to the banner destination, is none.
        self.assertIn("SBNotificationBannerDestination", quiet)
        self.assertIn("do not disturb: 1", quiet)
        self.assertEqual(device_notifications.presentations(quiet), [])
        self.assertTrue(device_notifications.lines(quiet))
        self.assertFalse(device_notifications.lines("[connected:00008130-001A2C3E0C38001C]\n"))
        self.assertFalse(device_notifications.lines(
            "Waiting for device with UDID 00008150-00164DE1342B401C to become available...\n"))
        # Another process saying the same words is none.
        other = banner.replace(" SpringBoard[", " bulletinboard[")
        self.assertEqual(device_notifications.presentations(other), [])
        # A relay that puts the device's name, spaces and all, before the process.
        named = banner.replace(" SpringBoard", " Owner's iPad Pro SpringBoard")
        self.assertEqual(device_notifications.presentations(named), ["17:03:49"])

    def test_a_run_a_notification_reached_is_unmeasured_and_run_once_more(self):
        watches = Watches(BANNER, {"watched": True, "presented": 0})
        code, _output, error = self.run_with(watches, status=0)
        self.assertEqual((code, self.count()), (0, 2))
        self.assertEqual(watches.devices, [TABLET, TABLET])
        self.assertIn("unmeasured: a notification was presented as a banner, the first at 00:52:13", error)
        self.assertIn("the rerun saw no notification; its status 0 is the run's", error)
        run = self.record.entry("iPad")["run"]
        self.assertEqual((run["outcome"], run["notificationWatch"]["presented"]), ("exit 0", 0))
        self.assertEqual((run["rerunOf"]["measured"], run["rerunOf"]["notificationWatch"]), (False, BANNER))
        self.assertEqual(run["rerunOf"]["outcome"], "exit 0")
        self.assertFalse(self.record.entry("iPad")["activeRun"])

    def test_the_reruns_status_is_the_runs(self):
        watches = Watches(BANNER)
        with patch.object(device_notifications, "watch", watches):
            code, _output, error = self.cli("run", "iPad", "--owner", "session-a", "--", sys.executable, "-c",
                                            f"import os; p = {str(self.runs)!r}; first = not os.path.exists(p); "
                                            "open(p, 'a').write('x'); raise SystemExit(0 if first else 1)")
        self.assertEqual((code, self.count()), (1, 2))

    def test_a_rerun_a_notification_reaches_too_is_unmeasured_and_not_run_a_third_time(self):
        code, _output, error = self.run_with(Watches(BANNER, {**BANNER, "presented": 2, "first": "01:02:03"}),
                                             status=0)
        self.assertEqual((code, self.count()), (devices.UNMEASURED, 2))
        self.assertIn("unmeasured again: 2 notifications were presented as a banner, the first at 01:02:03", error)
        self.assertIn("Not run a third time", error)
        self.assertIn("the run is unmeasured; iPad stays reserved", error)
        entry = self.record.entry("iPad")
        self.assertEqual((entry["state"], entry["activeRun"]), (self.record.entry("iPad")["state"], False))
        self.assertNotEqual(devices.condition(entry), "released")

    def test_no_time_left_for_a_rerun_leaves_the_run_unmeasured(self):
        seconds = devices.BoundedRun.seconds
        calls = []

        def once(run):
            calls.append(1)
            if len(calls) > 2: raise devices.Refused("no time left")
            return seconds(run)
        with patch.object(devices.BoundedRun, "seconds", once):
            code, _output, error = self.run_with(Watches(BANNER), status=0)
        self.assertEqual((code, self.count()), (devices.UNMEASURED, 1))
        self.assertIn("unmeasured, not run again: no time left", error)

    def test_a_clean_or_unwatched_run_keeps_its_status_and_runs_once(self):
        code, _output, error = self.run_with(Watches({"watched": True, "presented": 0}), status=4)
        self.assertEqual((code, self.count()), (4, 1))
        self.assertNotIn("notification was presented", error)
        self.assertNotIn("could not be read", error)
        code, _output, error = self.run_with(Watches({"watched": False, "presented": 0, "detail": "why"}), status=0)
        self.assertEqual((code, self.count()), (0, 2))
        self.assertIn("iPad's log could not be read during the run (why)", error)
        self.assertEqual(self.record.entry("iPad")["run"]["notificationWatch"]["watched"], False)

    def test_several_devices_watched_together_count_each_ones_banners(self):
        stopped = lambda seen: type("Watch", (), {"stop": lambda _self: seen})()
        clean = {"watched": True, "presented": 0}
        seen = device_notifications.Together({"iPhone": stopped(clean), "iPad": stopped(BANNER)}).stop()
        self.assertEqual(seen, {"watched": True, "presented": 1, "first": "00:52:13",
                                "devices": {"iPhone": clean, "iPad": BANNER}})
        # The earliest first banner among them; an unread log is unwatched and says which device's it was.
        later = {"watched": True, "presented": 2, "first": "09:00:00"}
        unread = {"watched": False, "presented": 0, "detail": "why"}
        seen = device_notifications.Together({"iPhone": stopped(later), "iPad": stopped(BANNER),
                                              "Duo": stopped(unread)}).stop()
        self.assertEqual((seen["watched"], seen["presented"], seen["first"], seen["detail"]),
                         (False, 3, "00:52:13", "Duo: why"))
        # Nothing presented and every log read is a clean run.
        seen = device_notifications.Together({"iPhone": stopped(clean), "iPad": stopped(clean)}).stop()
        self.assertEqual((seen["watched"], seen["presented"], "first" in seen, "detail" in seen),
                         (True, 0, False, False))

    def test_tests_never_relay_a_devices_log(self):
        self.assertEqual(os.environ.get(device_notifications.WATCH), "off")
        with patch.object(device_notifications.subprocess, "Popen") as started:
            seen = device_notifications.Watch(TABLET).stop()
        started.assert_not_called()
        self.assertEqual(seen, {"watched": False, "presented": 0,
                                "detail": f"{device_notifications.WATCH} is off"})

    def relaying(self, usb=None, network=None, *, ready=None):
        """Launch the real guard with a fake relay for each route, optionally gated by a test-owned file."""
        def after_file(path):
            return ("from pathlib import Path\n"
                    f"deadline = time.monotonic() + {stretched(60)}\n"
                    f"while not Path({str(path)!r}).exists():\n"
                    "    if time.monotonic() >= deadline: sys.exit('relay release never arrived')\n"
                    "    time.sleep(0.01)\n")

        def command(udid, text="", *, after=None, lose_after=None, exits=False):
            # idevicesyslog prints the disconnect marker on SIGTERM too.
            marker = device_notifications.DISCONNECTED.format(udid)
            script = ("import signal, sys, time\n"
                      f"marker = {marker!r}\n"
                      "def end(*_): print(marker, flush=True); sys.exit(0)\n"
                      "signal.signal(signal.SIGTERM, end)\n")
            if isinstance(after, Path):
                script += after_file(after)
            elif after is not None:
                script += f"time.sleep({after})\n"
            script += "print(sys.argv[1], end='', flush=True)\n"
            if lose_after is not None:
                script += after_file(lose_after)
                if not exits:
                    script += "print(marker, flush=True)\n"
            if not exits:
                script += f"time.sleep({stretched(60)})\n"
            return [sys.executable, "-c", script, text]

        def relay(udid, use_network):
            fixture = network if use_network else usb
            if fixture is None:
                return command(udid, exits=True)
            if isinstance(fixture, str):
                return command(udid, fixture)
            return command(udid, **fixture)

        # The child and its guard may take time to start on a loaded test host.
        # A test specifically exercising late attachment supplies its own bound.
        if ready is None:
            ready = stretched(30)
        for patcher in (patch.dict(os.environ, {device_notifications.WATCH: ""}),
                        patch.object(device_notifications, "relay", relay),
                        patch.object(device_notifications.shutil, "which", return_value="/usr/bin/true"),
                        patch.object(device_notifications, "READY", ready)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def await_relay_output(self, watch, path, predicate):
        deadline = time.monotonic() + stretched(30)
        while not predicate(watch._read(path)):
            if time.monotonic() >= deadline:
                self.fail(f"{Path(path).name} relay never produced the expected output")
            time.sleep(0.02)

    def test_a_watch_reads_its_relays_once_says_nothing_of_what_they_said_and_deletes_it(self):
        banner = (LOGS / "springboard-banner.log").read_text()
        self.relaying(banner, banner)
        watch = device_notifications.Watch(TABLET)
        directory = Path(watch.directory)
        self.assertEqual(oct(directory.stat().st_mode & 0o777), "0o700")
        self.assertEqual([oct(Path(path).stat().st_mode & 0o777) for path, _ in watch.relays], ["0o600", "0o600"])
        seen = watch.stop()
        # The same banners over both relays are counted once, and only their device clock is kept.
        self.assertEqual(seen, {"watched": True, "presented": 1, "first": "17:03:49", "transport": "usb+network"})
        self.assertFalse(directory.exists())
        self.assertTrue(all(process.poll() is not None for _path, process in watch.relays))

    def test_a_watch_that_reached_the_device_by_neither_route_says_so(self):
        self.relaying({"text": "[connected]\n", "exits": True})
        self.assertEqual(device_notifications.Watch(TABLET).stop(),
                         {"watched": False, "presented": 0, "detail": f"{device_notifications.RELAY} relayed no line "
                                                                      f"of {TABLET}'s log over USB or the network"})
        quiet = (LOGS / "springboard-quiet.log").read_text()
        self.relaying(network=quiet)
        self.assertEqual(device_notifications.Watch(TABLET).stop(),
                         {"watched": True, "presented": 0, "transport": "network"})

    def test_a_relay_that_ends_or_loses_the_device_during_the_run_leaves_it_unwatched(self):
        quiet = (LOGS / "springboard-quiet.log").read_text()
        for transport, exits in (("usb", True), ("network", False)):
            with self.subTest(transport=transport):
                release = self.root / f"lose-{transport}"
                self.relaying(**{transport: {"text": quiet, "lose_after": release, "exits": exits}})
                watch = device_notifications.Watch(TABLET)
                path, process = watch.relays[int(transport == "network")]
                try:
                    self.assertIn(path, watch.ready)
                    release.touch()
                    if exits:
                        # -x ends the relay when the cable comes out.
                        process.wait(stretched(30))
                    else:
                        # The relay can stay up but report losing the device.
                        marker = device_notifications.DISCONNECTED.format(TABLET)
                        self.await_relay_output(watch, path, lambda text: marker in text)
                finally:
                    seen = watch.stop()
                self.assertEqual((seen["watched"], seen["presented"]), (False, 0), seen)
                self.assertIn(f"its {transport} relay lost", seen["detail"])
                self.assertNotIn("transport", seen)

    def test_a_relay_that_reaches_the_device_only_after_the_run_started_leaves_it_unwatched(self):
        quiet = (LOGS / "springboard-quiet.log").read_text()
        release = Path(self.enterContext(tempfile.TemporaryDirectory())) / "release"
        self.relaying({"text": quiet, "after": release}, ready=0.5)
        watch = device_notifications.Watch(TABLET)
        try:
            # The log reaches USB strictly after the watch took its initial ready snapshot.
            release.touch()
            usb, _ = watch.relays[0]
            self.await_relay_output(watch, usb, device_notifications.lines)
        finally:
            seen = watch.stop()
        self.assertEqual((seen["watched"], seen["presented"]), (False, 0), seen)
        self.assertIn("its usb relay reached", seen["detail"])
        self.assertIn("only after the run had started", seen["detail"])

    def test_a_relay_that_reaches_the_device_a_moment_after_the_other_is_waited_for(self):
        # On the owner's iPhone (2026-11-06) USB answered at once and the network relay 0.42 s later: both read the
        # whole run, and the relays ended at stop() said they disconnected, which is not losing the device.
        # The gap stays fixed, the behavior under test; READY, its bound, stretches with the load (host_isolation).
        quiet = (LOGS / "springboard-quiet.log").read_text()
        connected = f"[connected:{TABLET}]\n{quiet}"
        self.relaying(connected, {"text": connected, "after": 0.5})
        watch = device_notifications.Watch(TABLET)
        self.assertEqual(watch.stop(), {"watched": True, "presented": 0, "transport": "usb+network"})

    def test_one_relay_that_watched_the_whole_run_is_enough_and_is_named(self):
        # The negative control for the two above: the network relay lost the device, but USB read the whole run.
        quiet = (LOGS / "springboard-quiet.log").read_text()
        release = self.root / "lose-network"
        self.relaying(f"[connected:{TABLET}]\n{quiet}", {"text": quiet, "lose_after": release, "exits": True})
        watch = device_notifications.Watch(TABLET)
        network, process = watch.relays[1]
        try:
            self.assertIn(network, watch.ready)
            release.touch()
            process.wait(stretched(30))
        finally:
            seen = watch.stop()
        self.assertEqual(seen, {"watched": True, "presented": 0, "transport": "usb"})

    def test_a_relay_whose_starter_dies_ends_and_deletes_what_it_relayed(self):
        script = (f"import sys, time; sys.path.insert(0, {str(Path(__file__).resolve().parents[2] / 'src/python')!r})\n"
                  "from queuekeeper_apple import device_notifications as d\n"
                  f"d.relay = lambda udid, network: [sys.executable, '-c', 'import time; time.sleep({stretched(60)})']\n"
                  "d.shutil.which = lambda name: '/usr/bin/true'\n"
                  "watch = d.Watch(sys.argv[1])\n"
                  "print(watch.directory, *[process.pid for _path, process in watch.relays], flush=True)\n"
                  "time.sleep(600)\n")
        starter = subprocess.Popen([sys.executable, "-c", script, TABLET], stdout=subprocess.PIPE, text=True,
                                   env={**os.environ, device_notifications.WATCH: ""})
        self.addCleanup(lambda: starter.poll() is None and starter.kill())
        self.addCleanup(starter.stdout.close)
        directory, *guards = starter.stdout.readline().split()
        self.assertTrue(Path(directory).is_dir())
        starter.kill()
        starter.wait()
        deadline = time.monotonic() + stretched(20)
        while time.monotonic() < deadline and (Path(directory).exists() or any(alive(int(pid)) for pid in guards)):
            time.sleep(0.2)
        self.assertFalse(Path(directory).exists())
        self.assertFalse(any(alive(int(pid)) for pid in guards))


# A device run of a prepared .xctestrun whose -only-testing: named a Swift Testing suite (2026-11-11).


class EmptyRunTests(unittest.TestCase):
    """A device run that exits 0 having run no test measures nothing (vocaro/queuekeeper#100)."""

    setUp = NotificationWatchTests.setUp
    cli = NotificationWatchTests.cli

    def run_printing(self, *texts, status=0, options=(), watches=None):
        """`devices run` of a command that prints the next of texts on each run and exits with status."""
        script = (f"import os; p = {str(self.runs)!r}; n = len(open(p).read()) if os.path.exists(p) else 0; "
                  f"open(p, 'a').write('x'); print({list(texts)!r}[n], end=''); raise SystemExit({status})")
        with patch.object(device_notifications, "watch", watches or Watches()):
            return self.cli("run", "iPad", "--owner", "session-a", *options, "--", sys.executable, "-c", script)

    def test_a_run_that_counts_no_executed_test_is_unmeasured_and_still_shows_its_output(self):
        code, output, error = self.run_printing(NO_TESTS)
        self.assertEqual(code, devices.UNMEASURED)
        self.assertEqual(output, NO_TESTS)
        self.assertIn("devices: unmeasured: it reported 0 tests executed, so its selection matched no test", error)
        self.assertNotEqual(devices.condition(self.record.entry("iPad")), "released")

    def test_a_run_whose_every_test_skipped_is_unmeasured(self):
        skipped = SOME_TESTS.replace("with 0 failures", "with 3 tests skipped and 0 failures")
        code, _output, error = self.run_printing(skipped)
        self.assertEqual(code, devices.UNMEASURED)
        self.assertIn("it reported 3 tests executed, 3 of them skipped", error)

    def test_a_run_that_ran_tests_or_counts_none_keeps_its_status(self):
        self.assertEqual(self.run_printing(SOME_TESTS)[0], 0)
        self.runs.unlink()
        self.assertEqual(self.run_printing("installed\n")[0], 0)
        self.runs.unlink()
        # A failure stays a failure.
        self.assertEqual(self.run_printing(NO_TESTS, status=1)[0], 1)

    def test_no_tests_lets_a_run_meant_to_select_none_pass(self):
        code, _output, error = self.run_printing(NO_TESTS, options=("--no-tests",))
        self.assertEqual(code, 0)
        self.assertNotIn("unmeasured", error)

    def test_a_rerun_is_judged_by_its_own_output(self):
        code, _output, _error = self.run_printing(NO_TESTS, SOME_TESTS, watches=Watches(BANNER))
        self.assertEqual(code, 0)
        self.runs.unlink()
        code, _output, _error = self.run_printing(SOME_TESTS, NO_TESTS, watches=Watches(BANNER))
        self.assertEqual(code, devices.UNMEASURED)


class ProcessStartTests(unittest.TestCase):
    """process_start reads a start as ps prints it, and from the kernel where ps cannot be started."""

    def test_the_kernel_gives_each_process_the_start_ps_gives_it(self):
        child = live()
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        for pid in (os.getpid(), os.getppid(), 1, child.pid):
            with self.subTest(pid=pid):
                self.assertIsNotNone(process_start(pid))
                self.assertEqual(resources.kernel_start(pid), process_start(pid))
        child.kill()
        child.wait()
        for pid in (child.pid, 0, -1, "x", None):
            with self.subTest(pid=pid):
                self.assertIsNone(resources.kernel_start(pid))

    def test_a_process_that_may_not_start_ps_reads_the_start_from_the_kernel(self):
        expected = process_start(os.getpid())
        refused = PermissionError(1, "Operation not permitted")
        kernel = resources.kernel_start
        first = {os.getpid(), 99999999}
        def after_refusal(pid):
            if pid in first:
                first.remove(pid)
                raise OSError("try ps before the sandbox's kernel fallback")
            return kernel(pid)
        with patch.object(resources, "kernel_start", side_effect=after_refusal), \
                patch.object(resources.subprocess, "run", side_effect=refused) as run:
            self.assertEqual(process_start(os.getpid()), expected)
            self.assertIsNone(process_start(99999999))
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
