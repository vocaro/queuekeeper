"""Direct screen-capture approvals: one launch path per capturing runner, and when they lapse (#209)."""
import contextlib
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from host_isolation import stretched
from queuekeeper import remote
from queuekeeper_mac_desktop import capture_approvals, foreground_report, readiness

RUNNER = "AppForegroundTests-Runner.app"


def make_runner(root, marker):
    runner = Path(root) / "Debug" / RUNNER
    (runner / "Contents/MacOS").mkdir(parents=True)
    (runner / "Contents/Info.plist").write_text("<plist/>")
    (runner / "Contents/MacOS/runner").write_text(marker)
    (runner / "Contents/Frameworks").mkdir()
    os.symlink("../MacOS/runner", runner / "Contents/Frameworks/link")
    return runner


class StableRunnerTests(unittest.TestCase):
    def test_path_is_per_project_outside_checkouts(self):
        self.assertEqual(capture_approvals.stable_runner_path("App", RUNNER, "/Users/someone"),
                         Path("/Users/someone/Library/Application Support/queuekeeper/foreground-runners/App")
                         / RUNNER)

    def test_rebind_moves_the_runner_and_its_contents_only(self):
        built = "/slot/3/derived-abc/Build/Products/Debug/" + RUNNER
        plan = {"TestHostPath": built, "DependentProductPaths": ["/slot/3/Debug/App.app", built, built + "/Contents/PlugIns/T.xctest"],
                "TestBundlePath": "__TESTHOST__/Contents/PlugIns/T.xctest",
                "Env": {"DYLD_FRAMEWORK_PATH": "/slot/3/derived-abc/Build/Products/Debug"}, "Sibling": built + "-other.app"}
        bound = capture_approvals.rebind(plan, built, "/stable/" + RUNNER)
        self.assertEqual(bound["TestHostPath"], "/stable/" + RUNNER)
        self.assertEqual(bound["DependentProductPaths"], ["/slot/3/Debug/App.app", "/stable/" + RUNNER,
                                                          "/stable/" + RUNNER + "/Contents/PlugIns/T.xctest"])
        for key in ["TestBundlePath", "Env", "Sibling"]:  # negative controls
            self.assertEqual(bound[key], plan[key])

    def test_stage_replaces_the_previous_copy(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            stable = capture_approvals.stable_runner_path("App", RUNNER, home)
            for slot, marker in enumerate(("first", "second")):
                built = make_runner(Path(root) / "checkouts" / str(slot), marker)
                bound = capture_approvals.rebind({"TestHostPath": str(built)},
                                                built, capture_approvals.stage(built, stable, []))
                self.assertEqual(bound["TestHostPath"], str(stable))
                self.assertEqual((stable / "Contents/MacOS/runner").read_text(), marker)
            self.assertTrue((stable / "Contents/Frameworks/link").is_symlink())
            self.assertEqual([path.name for path in stable.parent.iterdir()], [RUNNER])

    def test_stage_keeps_a_codesigned_bundle_valid(self):
        with tempfile.TemporaryDirectory() as root:
            built = make_runner(Path(root) / "a", "unused")
            (built / "Contents/MacOS/runner").unlink()
            (built / "Contents/Frameworks/link").unlink()
            subprocess.run(["cp", "/usr/bin/true", str(built / "Contents/MacOS/runner")], check=True)
            (built / "Contents/Info.plist").write_bytes(plistlib.dumps(
                {"CFBundleExecutable": "runner", "CFBundleIdentifier": "test.stable.runner"}))
            subprocess.run(["codesign", "-s", "-", "--force", str(built)], check=True, capture_output=True)
            stable = capture_approvals.stage(built, Path(root) / "stable" / RUNNER, [])
            verified = subprocess.run(["codesign", "--verify", "--strict", str(stable)], capture_output=True)
            self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_stage_refuses_while_a_runner_runs_from_the_stable_path(self):
        with tempfile.TemporaryDirectory() as root:
            stable = Path(root) / "stable" / RUNNER
            capture_approvals.stage(make_runner(Path(root) / "a", "first"), stable, [])
            with self.assertRaisesRegex(RuntimeError, "still running"):
                capture_approvals.stage(make_runner(Path(root) / "b", "second"), stable, [{"pid": 1}])
            self.assertEqual((stable / "Contents/MacOS/runner").read_text(), "first")

    def test_stage_refuses_a_missing_build(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(RuntimeError, "missing"):
                capture_approvals.stage(Path(root) / RUNNER, Path(root) / "stable" / RUNNER, [])
            self.assertFalse((Path(root) / "stable").exists())


def approval(alerted, hint):
    return {"kScreenCaptureAlertableUsageCount": 3, "kScreenCaptureApprovalLastAlerted": alerted,
            "kScreenCaptureApprovalLastUsed": alerted, "kScreenCapturePrivacyHintDate": hint,
            "kScreenCapturePrivacyHintPolicy": 2592000}


class LapseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.record = self.home / readiness.CAPTURE_APPROVALS
        self.record.parent.mkdir(parents=True)
        stable = (self.home / readiness.CAPTURE_RUNNERS / "App" / RUNNER).as_uri() + "/"
        self.entries = {
            stable: approval(datetime(2026, 11, 7, 2, 46, 41), datetime(2026, 12, 7, 2, 46, 41)),
            "/usr/libexec/sshd-keygen-wrapper": approval(datetime(2026, 10, 30, 18, 36), datetime(2026, 11, 29, 18, 36)),
            # Negative controls: a checkout slot's old runner, another app, and a malformed entry.
            "file:///Users/x/checkouts/App/0/.build/Debug/" + RUNNER + "/": approval(datetime(2026, 10, 1), datetime(2026, 10, 31)),
            "com.example.other": approval(datetime(2026, 10, 1), datetime(2026, 10, 31)),
            (self.home / readiness.CAPTURE_RUNNERS / "Bad" / RUNNER).as_uri() + "/": {"kScreenCapturePrivacyHintDate": "soon"}}

    def write(self, value):
        self.record.write_bytes(plistlib.dumps(value))

    def test_lists_only_the_stable_runners_and_the_ssh_host_soonest_first(self):
        self.write(self.entries)
        found = readiness.screen_capture_approvals(home=self.home)
        self.assertEqual(found, [
            {"app": "/usr/libexec/sshd-keygen-wrapper", "allowed": "2026-10-30T18:36:00+00:00",
             "lapses": "2026-11-29T18:36:00+00:00"},
            {"app": str(self.home / readiness.CAPTURE_RUNNERS / "App" / RUNNER), "allowed": "2026-11-07T02:46:41+00:00",
             "lapses": "2026-12-07T02:46:41+00:00"}])
        self.assertIs(capture_approvals.lapses, readiness.screen_capture_approvals)

    def test_an_unreadable_record_is_none_and_an_unrelated_one_empty(self):
        self.assertIsNone(readiness.screen_capture_approvals(home=self.home))
        self.record.write_text("not a plist")
        self.assertIsNone(readiness.screen_capture_approvals(home=self.home))
        self.write({"com.example.other": self.entries["com.example.other"]})
        self.assertEqual(readiness.screen_capture_approvals(home=self.home), [])

    def test_report_says_lapsed_or_lapses_and_when_it_cannot_read(self):
        found = [{"app": "/usr/libexec/sshd-keygen-wrapper", "allowed": "2026-10-30T18:36:00+00:00",
                  "lapses": "2026-11-29T18:36:00+00:00"}]
        before, after = (capture_approvals.report(found, datetime(2026, 11, day, tzinfo=timezone.utc)) for day in (6, 30))
        self.assertIn("sshd-keygen-wrapper lapses 2026-11-29 18:36 UTC", before[0])
        self.assertIn("sshd-keygen-wrapper lapsed 2026-11-29 18:36 UTC", after[0])
        for line in (*before, *after):
            self.assertIn("macOS may extend it without asking, or may raise", line)
        self.assertIn("cannot be read", capture_approvals.report(None)[0])
        self.assertEqual(capture_approvals.report([]), [])

    def test_remote_foreground_preflight_checks_only_the_requested_stable_runner(self):
        self.write(self.entries)
        found = readiness.screen_capture_approvals(home=self.home)
        runner = str(capture_approvals.stable_runner_path("App", RUNNER, self.home))
        other_runner = str(capture_approvals.stable_runner_path("Another", RUNNER, self.home))
        before = datetime(2026, 11, 10, tzinfo=timezone.utc)
        lapse = datetime(2026, 12, 7, 2, 46, 41, tzinfo=timezone.utc)
        cases = (
            (found, runner, before, 0, "Ready for foreground work"),
            # macOS may extend a lapsed approval without asking (vocaro/queuekeeper#225), so it is said and passes.
            (found, runner, lapse, 0, "lapsed 2026-12-07 02:46 UTC"),
            (found, runner, lapse, 0, "Ready for foreground work"),
            (found, other_runner, before, remote.MISCONFIGURED, "no direct screen-capture approval"),
            (found, "/usr/libexec/sshd-keygen-wrapper", before, remote.MISCONFIGURED, "exact absolute stable runner"),
            (None, runner, before, remote.MISCONFIGURED, "cannot read the direct screen-capture approval"),
        )
        for records, path, now, status, message in cases:
            answer = {"mac": "Second", "problems": [], "entry": None, "alertLines": [], "blocked": None,
                      "captureApprovals": records}
            with self.subTest(path=path, date=now, records=records is not None), \
                 patch.object(remote, "ask", return_value=answer) as ask, \
                 patch.object(capture_approvals, "datetime", wraps=datetime) as clock, \
                 contextlib.redirect_stdout(StringIO()) as output:
                clock.now.return_value = now
                self.assertEqual(foreground_report.report("worker", path), status)
            self.assertEqual(ask.call_args_list[0].args, ("worker", {"foreground": True}))
            self.assertIn(message, output.getvalue())

    def test_cli_preflight_blocks_remote_run_before_its_build(self):
        toolkit = Path(__file__).resolve().parents[2]
        launcher = toolkit / "bin/qk"
        project = self.home / "project"
        project.mkdir()
        built = self.home / "build-started"
        reply = self.home / "foreground.json"
        (project / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "App", "plugins": ["queuekeeper_mac_desktop"],
            "lanes": {"capture": {"command": ["/usr/bin/touch", str(built)],
                                  "resource": "heavy", "foreground": True}},
        }))
        # Both shell commands enter the real CLI. Only the receiver reply and build dispatch are synthetic.
        harness = self.home / "qk_with_fake_receiver.py"
        harness.write_text("""import json
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

launcher, reply, *words = sys.argv[1:]
sys.path.insert(0, str(Path(launcher).parents[1] / "src/python"))
from queuekeeper import remote

def build(_root, config, _host, work, **options):
    return subprocess.call(config["lanes"][work[-1]]["command"])

sys.argv = [launcher, *words]
with patch.object(remote, "ask", return_value=json.loads(Path(reply).read_text())), \
     patch.object(remote, "execute", side_effect=build), \
     patch.object(remote, "offering_here", side_effect=lambda _name, send: send()), \
     patch.object(remote, "ssh", side_effect=AssertionError("unexpected connection")):
    runpy.run_path(launcher, run_name="__main__")
""")
        runner = str(capture_approvals.stable_runner_path("App", RUNNER, self.home))
        command = (
            '"$1" "$2" "$3" "$4" --project "$5" remote foreground --host fake --capture-runner "$6" && '
            '"$1" "$2" "$3" "$4" --project "$5" remote run --host fake capture'
        )
        before = "2000-01-01T00:00:00+00:00"
        after = "2100-01-01T00:00:00+00:00"
        for lapse in (None, before, after):
            with self.subTest(lapse=lapse):
                approvals = [] if lapse is None else [{"app": runner, "allowed": before, "lapses": lapse}]
                reply.write_text(json.dumps({"mac": "Fake", "problems": [], "entry": None, "alertLines": [], "blocked": None,
                                             "captureApprovals": approvals}))
                result = subprocess.run(
                    ["/bin/sh", "-c", command, "preflight", sys.executable, str(harness), str(launcher), str(reply),
                     str(project), runner], capture_output=True, text=True, timeout=stretched(30),
                )
                ready = lapse is not None  # a lapsed record passes
                self.assertEqual(result.returncode, 0 if ready else remote.MISCONFIGURED, result.stderr)
                self.assertEqual(built.exists(), ready)
                if not ready:
                    self.assertEqual(result.stdout.count("Plan an attended capture"), 1, result.stdout)

    def test_eng_remote_foreground_lists_them_without_changing_its_verdict(self):
        found = [{"app": "/usr/libexec/sshd-keygen-wrapper", "allowed": "2026-10-30T18:36:00+00:00",
                  "lapses": "2026-11-29T18:36:00+00:00"}]
        for approvals in (found, []):
            answer = {"mac": "Second", "problems": [], "entry": None, "alertLines": [], "blocked": None,
                      "captureApprovals": approvals}
            with self.subTest(approvals), patch.object(remote, "ask", return_value=answer), \
                 contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(foreground_report.report("worker"), 0)
            self.assertEqual("direct screen-capture approval for /usr/libexec/sshd-keygen-wrapper" in output.getvalue(),
                             bool(approvals))


if __name__ == "__main__":
    unittest.main()
