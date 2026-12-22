"""RemoteDeviceTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Physical devices across
Macs: reservations, leases, records and notifications."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import offload_host
from queuekeeper_mobile import devices, leases
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, ANDROID_PHONE, BANNER, DUO, PHONE, Watches, git

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


# An invented code-signing identity's SHA-1, forty hex digits as an older device's UDID is.
IDENTITY = "96DAB4C8A3D308C37BCC5C7E987AB6FE05F16008"

TABLET = "00008120-0016A4C21E8B401E"


class RemoteDeviceTests(RemoteCase):
    """Physical devices across Macs: reservations, leases, records and notifications."""

    def test_every_run_makes_the_farm_macs_record_defer_physical_devices_to_this_mac(self):
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        there = devices.Record(self.record_there)
        self.assertEqual(there.load()[devices.DEFERRED], offload_host.mac_name())
        revision = there.load()["revision"]
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass")[0], 0)
        self.assertEqual(there.load()["revision"], revision)
        self.assertNotIn(devices.DEFERRED, devices.Record(self.record_here).load())
        # A run there cannot reserve a physical device in another Mac's own record, even one its command
        # spells in two parts, which the dispatch here does not see as a hardware UDID.
        udid = PHONE.replace("C", "D")
        helper = ("import os, runpy, sys; sys.path.insert(0, os.path.join(os.environ['QUEUEKEEPER_ROOT'], "
                  f"'src/python')); from queuekeeper.checkout import activate; activate(os.environ['QUEUEKEEPER_ROOT']); sys.argv[-1] = {udid[:9]!r} + {udid[9:]!r}; "
                  "runpy.run_module('queuekeeper_apple.devices', run_name='__main__')")
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", helper,
            "reserve", "iPhone", "--owner", "there", "--revision", "0", "--purpose", "p",
            "--release-by", "2099-01-01T00:00:00Z", "--device", "UDID")
        self.assertNotEqual(status, 0)
        self.assertIn(f"reserved in {offload_host.mac_name()}'s device record", error)
        self.assertIsNone(there.entry("iPhone"))

    def test_a_farm_mac_record_that_defers_elsewhere_or_holds_a_physical_device_stops_the_run(self):
        devices.platforms.discover()
        there = devices.Record(self.record_there)
        there.defer("another-mac")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("cannot defer physical devices", error)
        self.assertIn("defers physical devices to another-mac", error)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        there.defer(None)
        for key, identifier in (("iPhone", PHONE), ("AndroidPhone", ANDROID_PHONE)):
            with self.subTest(key=key):
                entry = there.reserve(key, owner="there", revision=0, purpose="p",
                                      release_by="2099-01-01T00:00:00Z", device=identifier)
                status, _output, error = self.qk("remote", "run", "check")
                self.assertEqual(status, 2)
                self.assertIn(f"{key} holds a physical device", error)
                self.assertNotIn(devices.DEFERRED, there.load())
                there.release(key, owner="there", revision=entry["revision"], outcome="o", restoration="r")

    def test_a_toolkit_without_the_senders_device_setup_module_is_refused_as_a_version_mismatch(self):
        # vocaro/queuekeeper#155: a sender from before the plugins left the core ran this module in a toolkit that
        # holds queuekeeper_apple.devices, and the refusal blamed a device record that nothing had read.
        old = lambda _self, mac: ["-m", "queuekeeper.apple.devices", "defer", mac]
        with patch("queuekeeper_mobile.lane.Devices.remote_setup", old):
            status, _output, error = self.qk("remote", "run", "check")
            said = " ".join(error.split())
            self.assertEqual(status, 2)
            head = git(self.toolkit, "rev-parse", "HEAD")
            self.assertIn(f"fake refused it: the toolkit sent at {head[:12]} has no module queuekeeper.apple.devices, "
                          "which the sending Mac's device setup runs (`python3 -m queuekeeper.apple.devices defer "
                          f"{offload_host.mac_name()}`): the sending Mac's Queuekeeper and the toolkit it sent are "
                          "different versions, and no device record was read or changed", said)
            self.assertIn("bring the sending Mac's Queuekeeper checkout to the toolkit it sends", said)
            # A checkout that is behind sent origin/main's toolkit, which the refusal names beside its own commit.
            upstream, head = self.landed_ahead()
            status, _output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 2)
            self.assertIn(f"the toolkit sent at {upstream[:12]}, origin/main's, from a checkout at {head[:12]} has no "
                          "module queuekeeper.apple.devices", " ".join(error.split()))
            said += " ".join(error.split())
        # Neither refusal is the record's, and neither sends the owner to it.
        self.assertNotIn("cannot defer physical devices", said)
        self.assertNotIn("decide which Mac's record holds physical devices", said)
        self.assertNotIn(devices.DEFERRED, devices.Record(self.record_there).load())
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        # The negative control: the same Macs with this toolkit's own setup defer and run.
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        self.assertEqual(devices.Record(self.record_there).load()[devices.DEFERRED], offload_host.mac_name())

    def test_a_device_setup_that_fails_otherwise_than_by_its_records_refusal_does_not_blame_the_record(self):
        crash = "import sys; print('RuntimeError: no such table', file=sys.stderr); raise SystemExit(1)"
        with patch("queuekeeper_mobile.lane.Devices.remote_setup", lambda _self, _mac: ["-c", crash]):
            status, _output, error = self.qk("remote", "run", "check")
        said = " ".join(error.split())
        self.assertEqual(status, 2)
        self.assertIn("failed with status 1, which is not its device record's refusal: RuntimeError: no such table", said)
        self.assertIn("nothing here says that its device record is misconfigured", said)
        self.assertNotIn("cannot defer physical devices", said)
        self.assertNotIn("decide which Mac's record holds physical devices", said)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())

    def test_a_run_carries_a_reservation_held_here_and_records_its_run_in_the_entry(self):
        held = self.hold()
        # During the run the entry here is active, with the dispatcher's process as the run's.
        probe = ("import json, os, sys; lease = json.loads(os.environ['QUEUEKEEPER_DEVICE_LEASE']); "
                 "entry = json.load(open(sys.argv[1]))['devices']['iPhone']; "
                 "print('lease', lease['record'], lease['devices'], lease['until']); "
                 "print('entry', entry['activeRun'], entry['hostProcessIdentifier'], len(entry['ownedProcesses']))")
        status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                         "--", sys.executable, "-c", probe, str(self.record_here))
        self.assertEqual(status, 0, error)
        self.assertIn(f"lease {offload_host.mac_name()} {{'iPhone': '{PHONE}'}} {held['expectedReleaseBy']}", output)
        self.assertIn(f"entry True {os.getpid()} 1", output)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
        self.assertEqual((entry["run"]["host"], entry["run"]["outcome"]), ("fake", "exit 0"))
        self.assertEqual(entry["run"]["work"][:2], ["admit", "--"])
        self.assertFalse(devices.running(entry))
        self.assertEqual(entry["revision"], held["revision"] + 3)
        # A failing run's status is its outcome, and the device stays held for the session to release.
        os.environ[devices.OWNER] = "session-a"
        self.assertEqual(self.qk("remote", "run", "fail", "--device", "iPhone")[0], 3)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual((devices.condition(entry), entry["run"]["outcome"]), ("held", "exit 3"))

    def test_a_leased_run_a_notification_reached_is_unmeasured_and_sent_once_more(self):
        held = self.hold()
        watches = Watches(BANNER, {"watched": True, "presented": 0})
        status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (0, 2), error)
        # The relay runs here, on the Mac whose record holds the reservation, once for each run.
        self.assertEqual(watches.devices, [PHONE, PHONE])
        self.assertIn("devices: unmeasured: a notification was presented as a banner, the first at 00:52:13", error)
        self.assertIn("the rerun saw no notification; its status 0 is the run's", error)
        # The rerun offers the commits the first run sent, without a snapshot or a push.
        self.assertEqual(error.count("remote: sending "), 1, error)
        self.assertIn(f"remote: offering {self.commit[:12]} to fake again", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertFalse(devices.running(entry))
        self.assertEqual((entry["run"]["outcome"], entry["run"]["notificationWatch"]), ("exit 0",
                                                                                         {"watched": True, "presented": 0}))
        self.assertEqual(entry["run"]["host"], "fake")
        first = entry["run"]["rerunOf"]
        self.assertEqual((first["measured"], first["notificationWatch"], first["outcome"]), (False, BANNER, "exit 0"))
        self.assertEqual(first["work"][:2], ["admit", "--"])
        # Two runs, each marked active, given its connection and ended.
        self.assertEqual(entry["revision"], held["revision"] + 6)

    def test_leased_admit_reports_the_declared_budget_before_dispatch_and_after_admission(self):
        held = self.hold()
        marker = "device command started"
        watches = Watches({"watched": True, "presented": 0})
        status, output, error, _runs = self.leased(watches, 0, "admit", "--time-limit", "3600",
                                                  "--device", "iPhone", "--device-owner", "session-a",
                                                  "--", sys.executable, "-c", f"print({marker!r})")
        self.assertEqual(status, 0, output + error)
        before = next(line for line in error.splitlines() if "iPhone before dispatch" in line)
        lines = error.splitlines()
        after, = [line for line in lines if "iPhone after" in line]
        self.assertRegex(after, r"after [0-9.]+s waiting for admission: [0-9]+s left")
        for line in (before, after):
            self.assertIn(held["expectedReleaseBy"], line)
            self.assertIn("the 3600s run budget plus cleanup no longer fits", line)
        # The command's own output is on standard output, the Mac's status lines on standard error.
        self.assertIn(marker, output.splitlines())
        self.assertNotIn(PHONE, before + after)

    def test_a_leased_run_no_notification_reached_runs_once_with_its_status(self):
        self.hold()
        watches = Watches({"watched": True, "presented": 0})
        status, _output, error, runs = self.leased(watches, 4)
        self.assertEqual((status, runs), (4, 1), error)
        self.assertEqual(watches.devices, [PHONE])
        self.assertNotIn("notification was presented", error)
        self.assertNotIn("could not be read", error)
        self.assertNotIn("again", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual((entry["run"]["outcome"], entry["run"]["notificationWatch"]["presented"]), ("exit 4", 0))
        self.assertNotIn("rerunOf", entry["run"])
        # A log this Mac could not read, as without the device's cable here, is said and keeps the run's status.
        status, _output, error, runs = self.leased(Watches({"watched": False, "presented": 0, "detail": "why"}), 0)
        self.assertEqual((status, runs), (0, 2), error)
        self.assertIn("devices: iPhone's log could not be read during the run (why)", error)
        self.assertFalse(devices.Record(self.record_here).entry("iPhone")["run"]["notificationWatch"]["watched"])

    def test_a_leased_rerun_a_notification_reaches_too_is_unmeasured_and_not_sent_a_third_time(self):
        self.hold()
        watches = Watches(BANNER, {**BANNER, "presented": 2, "first": "01:02:03"}, BANNER)
        status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (devices.UNMEASURED, 2), error)
        self.assertEqual(len(watches.devices), 2)
        self.assertIn("unmeasured again: 2 notifications were presented as a banner, the first at 01:02:03", error)
        self.assertIn("Not run a third time: ask the owner to check Do Not Disturb on iPhone", error)
        self.assertIn("remote: the run is unmeasured; iPhone stays reserved", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertFalse(devices.running(entry))
        self.assertEqual(entry["run"]["rerunOf"]["measured"], False)

    def test_a_run_without_a_device_watches_nothing(self):
        self.hold()
        watches = Watches(BANNER)
        runs = Path(self.temp.name) / "runs"
        status, _output, error, count = self.leased(watches, 0, "admit", "--", sys.executable, "-c",
                                                    f"open({str(runs)!r}, 'a').write('x')")
        self.assertEqual((status, count, watches.devices), (0, 1, []), error)
        self.assertNotIn("notification", error)
        self.assertNotIn("left in the reservation", _output + error)

    def test_a_leased_lane_and_every_leased_device_are_watched(self):
        self.hold()
        self.hold("iPad", device=TABLET)
        os.environ[devices.OWNER] = "session-a"
        # A banner on either device makes the run unmeasured, and the lane is sent once more.
        watches = Watches({"watched": True, "presented": 0}, BANNER)
        status, output, error, _runs = self.leased(watches, 0, "run", "check", "--device", "iPhone", "--device", "iPad")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(watches.devices, [PHONE, TABLET, PHONE, TABLET])
        self.assertEqual(error.count("iPhone and iPad before dispatch"), 2)
        self.assertEqual(error.count("iPhone and iPad after"), 2)
        self.assertIn("devices: unmeasured: a notification was presented as a banner, the first at 00:52:13", error)
        self.assertIn(f"remote: offering {self.commit[:12]} to fake again", error)
        for key in ("iPhone", "iPad"):
            run = devices.Record(self.record_here).entry(key)["run"]
            self.assertEqual(run["rerunOf"]["notificationWatch"]["devices"],
                             {"iPhone": {"watched": True, "presented": 0}, "iPad": BANNER})
            self.assertEqual((run["outcome"], run["notificationWatch"]["presented"]), ("exit 0", 0))

    def test_a_device_the_session_does_not_hold_idle_is_refused_before_anything_is_sent(self):
        record = devices.Record(self.record_here)
        arguments = ["remote", "admit", "--device", "iPhone", "--device-owner", "session-a", "--",
                     sys.executable, "-c", "pass"]
        status, _output, error = self.qk(*arguments)
        self.assertEqual(status, 2)
        self.assertIn("shows it absent", error)
        self.hold(owner="session-b")
        self.assertIn("shows it held by session-b", self.qk(*arguments)[2])
        entry = record.entry("iPhone")
        record.update("iPhone", owner="session-b", revision=entry["revision"], activeRun=True,
                      hostProcessIdentifier=os.getpid())
        self.assertIn("shows it active by session-b", self.qk(*arguments)[2])
        self.hold("Example Duo 1", device=DUO)
        status, _output, error = self.qk("remote", "admit", "--device", "Example Duo 1", "--device-owner",
                                          "session-a", "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 2)
        self.assertIn("not a physical device", error)
        status, _output, error = self.qk("remote", "admit", "--device", "Example Duo 1", "--", sys.executable, "-c", "pass")
        self.assertIn("name the session whose reservations --device carries", error)
        # Once the approval a reservation made before 2026-11-06 recorded has ended, it sends nothing.
        self.hold("iPad", device=PHONE.replace("C", "D"))
        value = json.loads(Path(self.record_here).read_text())
        ended = lambda minutes: (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        value["devices"]["iPad"]["approval"] = {"by": "owner", "at": ended(-90), "until": ended(-30)}
        Path(self.record_here).write_text(json.dumps(value))
        status, _output, error = self.qk("remote", "admit", "--device", "iPad", "--device-owner", "session-a",
                                          "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 2)
        self.assertIn("the owner's approval of iPad ended at", error)
        self.assertTrue(self.nothing_sent())
        self.assertEqual(record.entry("iPhone")["ownerChatID"], "session-b")
        self.assertEqual(devices.condition(record.entry("iPad")), "held")

    def test_a_command_that_names_a_physical_device_no_reservation_covers_is_refused(self):
        self.hold()
        name = ["--", sys.executable, "-c", "import sys; print('named', sys.argv[1])", f"id={PHONE.lower()}"]
        status, _output, error = self.qk("remote", "admit", *name)
        self.assertEqual(status, 2)
        self.assertIn(f"names iPhone's device {PHONE}, which no --device covers", error)
        self.assertTrue(self.nothing_sent())
        # A simulator's UDID needs no reservation here, and a covered device runs.
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass", DUO)[0], 0)
        status, output, _error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a", *name)
        self.assertEqual(status, 0)
        self.assertIn(f"named id={PHONE.lower()}", output)
        # qk run keeps a lane that would go to another Mac on this Mac when it names a physical device.
        status, output, error = self.run_here("gate", "--", PHONE)
        self.assertEqual(status, 0, error)
        self.assertIn("another Mac uses only under a reservation", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (self.project / ".build/queuekeeper/gate/run.log").read_text())

    def test_a_command_that_names_a_hardware_udid_no_entry_holds_is_refused_without_a_device(self):
        # Another Mac reaches a paired device whether or not this Mac's record has an entry for it.
        self.hold()
        older = "ab12" * 10
        # Forty hex digits that the checkout's Git does not know, even another repository's commit, may be
        # an older device's UDID.
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        for words, udid in [(["admit", "--", sys.executable, "-c", "pass", "id=00008020-0011223344556677"],
                             "00008020-0011223344556677"),
                            (["run", "check", "--", f"platform=iOS,id={older}"], older.upper()),
                            (["admit", "--", "git", "show", elsewhere], elsewhere.upper()),
                            # Declared, but inside a shell string, as historical issue 67's checkout was (#91).
                            (["admit", "--git-commit", f"{self.toolkit}={elsewhere}", "--", "bash", "-c",
                              f"git -C dependency checkout -q --detach {elsewhere}"], elsewhere.upper()),
                            # A signing identity's setting covers only the digits it takes (#86).
                            (["admit", "--", "env", f"SIGN_IDENTITY={IDENTITY}", sys.executable, "-c", "pass", older],
                             older.upper())]:
            with self.subTest(words):
                status, _output, error = self.qk("remote", *words)
                self.assertEqual(status, 2)
                self.assertIn(f"names the hardware UDID {udid}, which no entry of this Mac's record holds and no "
                              "--device covers: reserve its device here under a key and add --device KEY. ", error)
                self.assertIn("Nothing was sent", error)
                # Forty hex digits may be another repository's commit, which --git-commit declares only as an
                # argument of its own; the 8-16 form never is one (#91).
                foreign = ("If it is instead a commit of another repository, which this checkout's Git lacks, "
                           "declare it with `qk remote admit --git-commit REPOSITORY=SHA` and pass the hash as a "
                           "separate argument: the option never exempts a hash inside a shell string")
                if len(udid) == 40: self.assertIn(foreign, error)
                else: self.assertNotIn("--git-commit", error)
                self.assertTrue(self.nothing_sent())
        # Positive controls: nothing named, a simulator's UUID, the checkout's commit by its whole hash and
        # abbreviated, and a SHA-256.
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass")[0], 0)
        named = [DUO, self.commit, self.commit[:12], "ab" * 32]
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                         "import sys; print('named', *sys.argv[1:])", *named)
        self.assertEqual(status, 0, error)
        self.assertIn(f"named {' '.join(named)}", output)
        # A code-signing identity's SHA-1, which has an older UDID's shape, where a signing setting or
        # codesign's option takes it (#86).
        status, output, error = self.qk(
            "remote", "admit", "--", "env", f"SIGN_IDENTITY={IDENTITY}", sys.executable, "-c",
            "import os, sys; print('signed', os.environ['SIGN_IDENTITY'], *sys.argv[1:])",
            f"CODE_SIGN_IDENTITY={IDENTITY.lower()}", "codesign -f -s", IDENTITY)
        self.assertEqual(status, 0, error)
        self.assertIn(f"signed {IDENTITY} CODE_SIGN_IDENTITY={IDENTITY.lower()} codesign -f -s {IDENTITY}", output)

    def test_a_verified_foreign_commit_argument_runs_without_a_device_reservation(self):
        # A real commit in another repository, absent from the caller and from another Mac's checkout.
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        self.assertFalse(devices.git_object(elsewhere, self.project))
        declaration = f"{self.toolkit}={elsewhere}"
        status, output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c",
            "import sys; print('foreign', sys.argv[1])", elsewhere)
        self.assertEqual(status, 0, error)
        self.assertIn(f"foreign {elsewhere}", output)
        self.assertFalse(devices.git_object(elsewhere, self.checkout(0)))

    def test_foreign_commit_declarations_preserve_hardware_checks_and_require_a_commit(self):
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        declaration = f"{self.toolkit}={elsewhere}"
        for word in [f"platform=iOS,id={elsewhere}", "ab12" * 10, PHONE]:
            with self.subTest(word=word):
                status, _output, error = self.qk(
                    "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c", "pass", word)
                self.assertEqual(status, 2)
                self.assertIn("hardware UDID", error)
                self.assertTrue(self.nothing_sent())
        status, _output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", "tool", "--device", elsewhere)
        self.assertEqual(status, 2)
        self.assertIn("hardware UDID", error)
        self.assertTrue(self.nothing_sent())
        # A known device stays a device, even when its identifier is also a real commit.
        self.hold(device=elsewhere.upper())
        status, _output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c", "pass", elsewhere)
        self.assertEqual(status, 2)
        self.assertIn("which no --device covers", error)
        self.assertTrue(self.nothing_sent())
        tree = git(self.toolkit, "rev-parse", "HEAD^{tree}")
        # Replacement refs can make an arbitrary forty-digit identifier look like a commit.
        # The declaration must verify the object itself, not a replacement for it.
        forged = "ab12" * 10
        git(self.toolkit, "replace", "-f", forged, elsewhere)
        self.assertEqual(git(self.toolkit, "cat-file", "-t", forged), "commit")
        for invalid in [str(self.toolkit), f"{self.toolkit}=HEAD", f"{self.project}={elsewhere}",
                        f"{self.toolkit}={tree}", f"{self.toolkit}={'ab12' * 10}"]:
            with self.subTest(invalid=invalid):
                status, _output, error = self.qk(
                    "remote", "admit", "--git-commit", invalid, "--", sys.executable, "-c", "pass", elsewhere)
                self.assertEqual(status, 2)
                self.assertIn("--git-commit", error)
                self.assertTrue(self.nothing_sent())

    def test_a_device_run_names_only_its_devices_and_is_bounded(self):
        held = self.hold()
        # A hardware UDID the record holds under no key, in either form, is a device the run does not hold, as
        # is another entry's simulator; the record's own device, in any case, a UUID it does not know, a commit
        # of the checkout by its whole hash and a SHA-256 are not.
        self.hold("Example Duo 1", device=DUO, owner="session-b")
        device = ["--device", "iPhone", "--device-owner", "session-a", "--", sys.executable, "-c", "pass"]
        for other in ["00008020-0011223344556677", "AB12" * 10, DUO]:
            with self.subTest(other):
                status, _output, error = self.qk("remote", "admit", *device, f"id={other}")
                self.assertEqual(status, 2)
                self.assertIn(f"the command names {other}", error)
                self.assertTrue(self.nothing_sent())
        status, _output, error = self.qk("remote", "admit", *device, f"id={PHONE.lower()}",
                                          "C6E2A1F4-1D2B-4E5F-8A9B-0C1D2E3F4A5B", self.commit, "ab" * 32)
        self.assertEqual(status, 0, error)
        self.assertEqual(devices.condition(devices.Record(self.record_here).entry("iPhone")), "held")
        # The dispatch stops the run there once the reservation leaves no more than its reserve.
        entry = devices.Record(self.record_here).entry("iPhone")
        remaining = (devices.moment(entry["expectedReleaseBy"]) - datetime.now(timezone.utc)).total_seconds()
        # The sleeper says in a file, as well as on its output, that it has started.
        marker = self.project.parent / "sleeping"
        sleeper = ["--device", "iPhone", "--device-owner", "session-a", "--", sys.executable, "-c",
                   "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); print('sleeping', flush=True); "
                   "time.sleep(120)", str(marker)]
        # The bound is what the reservation leaves when the run begins, less its reserve: the reserve is taken
        # then, so no wait under load uses the bound up before it starts. The bound may pass while the dispatch
        # still sends, provisions or starts the command, a run that is no pass either (the next test); here the
        # dispatch sees it pass only once the command runs, so that what it stops is the command (#317).
        begin, expired = leases.Lease.begin, leases.Lease.expired
        def beginning(lease, run):
            lease.keep = (lease.deadline - datetime.now(timezone.utc)).total_seconds() - 6
            return begin(lease, run)
        with patch.object(devices, "MINIMUM", 1), \
                patch.object(devices, "TERMINATION", remaining - devices.RESTORATION - 6), \
                patch.object(leases.Lease, "begin", beginning), \
                patch.object(leases.Lease, "expired", lambda lease: marker.exists() and expired(lease)):
            started = time.monotonic()
            status, output, error = self.qk("remote", "admit", *sleeper)
        # The run's few seconds are the behavior under test; only this ceiling on its stop stretches by load.
        self.assertLess(time.monotonic() - started, stretched(60), error)
        self.assertIn("sleeping", output)
        self.assertNotEqual(status, 0)
        self.assertIn("bound, which its device reservations set; asking fake to stop it", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertRegex(entry["run"]["outcome"], r"^stopped at its [1-5]s bound, then exit [1-9]")
        self.assertGreater(entry["revision"], held["revision"])

    def test_a_bounded_run_on_the_farm_mac_takes_its_reservation_from_the_lease(self):
        self.hold()
        helper = ("import os, runpy, sys; sys.path.insert(0, os.path.join(os.environ['QUEUEKEEPER_ROOT'], "
                  "'src/python')); from queuekeeper.checkout import activate; activate(os.environ['QUEUEKEEPER_ROOT']); runpy.run_module('queuekeeper_apple.devices', run_name='__main__')")
        launch = [sys.executable, "-c", helper, "run"]
        # The checkout there knows the commit's whole hash too, so it names no device there either.
        ran = [sys.executable, "-c", "print('ran there')", self.commit]
        status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a", "--",
                                         *launch, "iPhone", "--", *ran)
        self.assertEqual(status, 0, output + error)
        self.assertIn("ran there", output)
        self.assertIn("exited with status 0; iPhone stays reserved", error)
        # Without the reservation it carries, another Mac's record refuses the device.
        status, output, error = self.qk("remote", "admit", "--", *launch, "iPhone", "--", *ran)
        self.assertNotEqual(status, 0)
        self.assertIn(f"physical devices are reserved in {offload_host.mac_name()}'s device record", error)
        self.assertNotIn("ran there", output)


if __name__ == "__main__":
    unittest.main()
