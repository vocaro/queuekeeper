import contextlib
from io import StringIO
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

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import offload_host, resources
from queuekeeper_apple import app_builds, device_notifications
from queuekeeper_mobile import devices
import host_isolation
from host_isolation import stretched
from test_support.devices import (
    PHONE, TABLET, DUO, later, live, scratch, Devicectl, LOGS, alive, Watches, BANNER, NO_TESTS, SOME_TESTS
)
from queuekeeper.resources import process_start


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

    def cli(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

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

    def test_a_hardware_udid_is_physical_and_a_simulators_is_not(self):
        for udid in [PHONE, PHONE.lower(), "A" * 40]:
            self.assertTrue(devices.physical(udid), udid)
        for udid in [DUO, None, "", "booted", "00008130-001A2C3E"]:
            self.assertFalse(devices.physical(udid), udid)

    def released_tablet(self):
        entry = self.reserve("iPad", device=TABLET)
        return self.record.release("iPad", owner="session-a", revision=entry["revision"], outcome="o", restoration="r")

    def released_phone(self):
        entry = self.reserve("iPhone", device=PHONE)
        return self.record.release("iPhone", owner="session-a", revision=entry["revision"], outcome="o",
                                   restoration="r")

    def test_scheduled_device_refuses_take_and_direct_reservation(self):
        entry = self.released_phone()
        args = ("downtime", "iPhone")
        self.assertEqual(self.cli(*args, "add", "work", "--zone", "UTC", "--days", "mon,tue,wed,thu,fri,sat,sun",
                                  "--start", "00:00", "--end", "00:00")[0], 0)
        with self.assertRaisesRegex(devices.Refused, "scheduled downtime"):
            self.reserve(revision=entry["revision"])
        with self.assertRaisesRegex(devices.Refused, "scheduled downtime"):
            self.record.take("iPhone", owner="second", purpose="check", release_by=later(), timeout=1)
        self.assertEqual(self.cli(*args, "remove", "work")[0], 0)
        self.reserve(revision=entry["revision"])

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
            # What `qk apple app run` runs on a device, from the copy.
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
