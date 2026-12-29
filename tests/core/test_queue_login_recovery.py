"""The live verifier refuses a same-boot rehearsal and incomplete or changed recovery evidence."""
import contextlib
import fcntl
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("login_recovery", ROOT / "tools/probes/queue-login-recovery.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class RecoveryEvidence(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        held = {"entries": [{"id": "held", "state": "testing"}], "hold": "keep held"}
        entries = self.directory / "mixed/.git/queuekeeper-queue/entries"
        entries.mkdir(parents=True)
        for name in ("a", "b"):
            probe.write_json(entries / f"{name}.json", {"id": name, "state": "landed", "landedAs": name})
        manifest = {"preparedBoot": "{ sec = 100, usec = 0 }", "sourceRevision": "abc", "cases": {
            "held": held, "mixed": {"queue": str(entries.parent), "ids": ["a", "b"]}}}
        probe.write_json(self.directory / "manifest.json", manifest)
        self.samples = []
        for at in (205, 450):
            self.samples.append({"boot": "{ sec = 200, usec = 0 }", "time": at, "cases": {
                "held": {**held, "serviceStatus": 0, "service": "runs = 3"},
                "mixed": {"entries": [{"id": name, "state": "landed", "landedAs": name} for name in ("a", "b")],
                          "serviceStatus": 0, "service": "runs = 1"}}})
        (self.directory / "mixed-gates.jsonl").write_text(json.dumps({"time": 210}) + "\n")
        self.command = self.enterContext(patch.object(probe, "command", return_value=subprocess.CompletedProcess([], 0)))

    def verify(self):
        (self.directory / "observations.jsonl").write_text("".join(json.dumps(s) + "\n" for s in self.samples))
        with contextlib.redirect_stdout(io.StringIO()):
            status = probe.verify(self.directory)
        return status, json.loads((self.directory / "verification.json").read_text())

    def test_complete_post_login_evidence_confirms_both_origin_landings(self):
        status, result = self.verify()
        self.assertEqual(status, 0, result)
        self.assertTrue(result["qualified"])
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual([call.args[5] for call in self.command.call_args_list], ["a", "b"])

    def test_same_boot_rehearsal_does_not_qualify_a_reboot(self):
        for sample in self.samples: sample["boot"] = "{ sec = 100, usec = 0 }"
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("no post-reboot login observation", result["failures"][0])
        self.command.assert_not_called()

    def test_changed_hold_or_entry_and_unobserved_periodic_check_are_refused(self):
        self.samples[-1]["cases"]["held"] = {"hold": None, "entries": [], "serviceStatus": 0, "service": "runs = 1"}
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("held control changed or could not be read", result["failures"])
        self.assertIn("held control has no observed periodic launchd check after RunAtLoad", result["failures"])

    def test_preboot_gate_or_too_short_observation_is_refused(self):
        (self.directory / "mixed-gates.jsonl").write_text(json.dumps({"time": 190}) + "\n")
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("mixed gate did not run once after this reboot", result["failures"])
        self.samples[-1]["time"] = 220
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("need at least four minutes of post-login observation for the held interval control",
                      result["failures"])

    def test_prompt_startup_can_wait_for_admission_but_late_startup_does_not_qualify(self):
        # The observer can finish while the admitted gate still waits. Verification reads the eventual entries,
        # without starting a worker, and still proves that launchd started the original worker promptly.
        for sample in self.samples: sample["cases"]["mixed"]["entries"] = [{"state": "testing"}]
        (self.directory / "mixed-gates.jsonl").write_text(json.dumps({"time": 900}) + "\n")
        status, result = self.verify()
        self.assertEqual(status, 0, result)
        self.samples[0]["cases"]["mixed"]["service"] = "runs = 0"
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("mixed launcher did not run within three minutes of login observation", result["failures"])

    def test_entries_marked_landed_without_origin_evidence_are_refused(self):
        self.command.return_value = subprocess.CompletedProcess([], 1)
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertTrue(any("landing not confirmed" in failure for failure in result["failures"]))

    def test_missing_observations_and_corrupt_gate_receipts_are_unqualified(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(probe.verify(self.directory), 1)
        self.assertFalse(json.loads((self.directory / "verification.json").read_text())["qualified"])
        (self.directory / "mixed-gates.jsonl").write_text("broken receipt\n")
        status, result = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("recovery evidence could not be verified", result["failures"][0])

    def test_observer_holds_only_the_pre_reboot_fixture_lock_until_it_is_stopped(self):
        lock_path = self.directory / "mixed/.git/queuekeeper-queue/worker.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        class Stopped(Exception): pass

        def stop():
            with lock_path.open("w") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise Stopped()

        with patch.object(probe, "boot", return_value="{ sec = 100, usec = 0 }"), \
                patch.object(probe.time, "time", side_effect=[205, 506]), \
                patch.object(probe, "command", return_value=subprocess.CompletedProcess([], 0, "guard identity")), \
                patch.object(probe.signal, "pause", side_effect=stop), self.assertRaises(Stopped):
            probe.observe(self.directory)
        self.assertTrue((self.directory / "guard-ready.json").exists())

    def test_post_reboot_observer_never_takes_a_worker_lock(self):
        with patch.object(probe, "boot", return_value="{ sec = 200, usec = 0 }"), \
                patch.object(probe.time, "time", side_effect=[205, 506]), \
                patch.object(probe.signal, "pause") as hold:
            probe.observe(self.directory)
        hold.assert_not_called()
        self.assertFalse((self.directory / "mixed/.git/queuekeeper-queue/worker.lock").exists())
