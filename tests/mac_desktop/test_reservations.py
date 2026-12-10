"""`qk devices` from the Mac desktop plugin alone: the foreground's actions, in a project with no device plugin
(vocaro/queuekeeper#48)."""
import contextlib
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from host_isolation import stretched
from queuekeeper_mac_desktop import reservations


def scratch():
    """A test directory outside /private/tmp, which the record refuses, even when TMPDIR is there."""
    base = Path(tempfile.gettempdir())
    if reservations.restart_emptied(base) and sys.platform == "darwin":
        base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
    return tempfile.TemporaryDirectory(dir=base)


def later(minutes=30):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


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
