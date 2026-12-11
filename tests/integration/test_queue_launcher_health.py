"""Login recovery diagnostics never start an agent and do not mistake an idle service for an absent one."""
import contextlib
import io
import json
from pathlib import Path
import plistlib
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import merge_queue as mq
import host_isolation
from test_support.queue import Fixture

shard_by = "class"


class LauncherHealth(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(mq.Path, "home", return_value=self.base))
        self.enterContext(patch.object(mq.sys, "platform", "darwin"))
        self.signed = self.enterContext(patch.object(mq, "signed_launcher", return_value=True))
        self.queue = mq.Queue(self.repo)
        self.path = self.queue.launcher_file()
        app = self.base / "Queuekeeper.app"
        executable = app / "Contents/MacOS/QueueLauncher"
        executable.parent.mkdir(parents=True)
        executable.touch()
        self.agent = {
            "Label": self.queue.launcher_label(),
            "WorkingDirectory": str(self.queue.main_checkout),
            "AssociatedBundleIdentifiers": [mq.LAUNCHER_BUNDLE],
            "RunAtLoad": True, "StartInterval": mq.LAUNCHER_INTERVAL,
            "ProgramArguments": [str(executable), *self.queue.command(self.base, if_waiting=True)]}
        self.calls = []
        self.lookup = subprocess.CompletedProcess([], 0, "state = not running\n", "")
        self.overrides = subprocess.CompletedProcess([], 0, "disabled services = {}\n", "")
        actual_run = subprocess.run

        def run(command, *args, **kwargs):
            if command[0] == mq.LAUNCHCTL:
                self.calls.append(command)
                if command[1] == "print-disabled":
                    if isinstance(self.overrides, Exception): raise self.overrides
                    return self.overrides
                if isinstance(self.lookup, Exception): raise self.lookup
                return self.lookup
            return actual_run(command, *args, **kwargs)
        self.enterContext(patch.object(mq.subprocess, "run", side_effect=run))

    def install(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(plistlib.dumps(self.agent))

    def doctor(self, working):
        with patch.object(mq.Queue, "working", return_value=working), contextlib.redirect_stdout(io.StringIO()) as said:
            status = mq.doctor(self.repo, as_json=True)
        return status, json.loads(said.getvalue())

    def test_missing_opt_in_is_reported_even_with_a_worker_but_does_not_fail_the_doctor(self):
        status, result = self.doctor(working=True)
        self.assertEqual(status, 0)
        self.assertEqual(result["launcher"]["status"], "not-installed")
        self.assertIn("automatic login recovery is not installed", "\n".join(result["hints"]))
        self.assertEqual(self.calls, [])
        self.signed.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_registered_idle_service_is_ready_and_nothing_is_started(self):
        self.install()
        before = self.path.read_bytes()
        status, result = self.doctor(working=False)
        self.assertEqual(status, 0, result)
        self.assertEqual(result["launcher"]["status"], "registered")
        self.assertEqual(self.calls, [[mq.LAUNCHCTL, "print", f"gui/{mq.os.getuid()}/{self.agent['Label']}"],
                                     [mq.LAUNCHCTL, "print-disabled", f"gui/{mq.os.getuid()}"]])
        self.assertEqual(self.path.read_bytes(), before)

    def test_unloaded_service_is_a_finding_even_with_a_running_worker_and_gives_the_bootstrap_command(self):
        self.install()
        self.lookup = subprocess.CompletedProcess([], 113, "", "Could not find service")
        status, result = self.doctor(working=True)
        self.assertEqual(status, 1)
        finding, = result["findings"]
        self.assertEqual(finding["signal"], "launcher")
        self.assertIn("bootstrap", finding["remedy"])
        self.assertIn(str(self.path), finding["remedy"])
        self.assertIn("enable", finding["remedy"])
        self.assertEqual(result["launcher"]["status"], "unavailable")

    def test_unreadable_or_invalid_plists_are_findings_and_never_query_launchd(self):
        self.install()
        for data in (b"broken", plistlib.dumps([])):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                status, result = self.doctor(working=True)
                self.assertEqual(status, 1)
                self.assertEqual(result["launcher"]["status"], "invalid")
        self.assertEqual(self.calls, [])

    def test_misconfigured_agents_are_findings_before_launchd_is_queried(self):
        for key, value in (("Label", "another.queue"), ("WorkingDirectory", "/another/project"),
                           ("RunAtLoad", False), ("StartInterval", 0), ("StartInterval", True),
                           ("StartInterval", 3600), ("AssociatedBundleIdentifiers", 7),
                           ("ProgramArguments", ["not-a-worker", "--if-waiting"])):
            with self.subTest(key=key, value=value), patch.dict(self.agent, {key: value}):
                self.install()
                self.assertEqual(mq.launcher_health(self.repo)["status"], "invalid")
        self.assertEqual(self.calls, [])

    def test_missing_binary_or_interpreter_and_bad_signature_are_findings(self):
        self.install()
        self.signed.return_value = False
        self.assertIn("Apple signing identity", mq.launcher_health(self.repo)["message"])
        self.signed.return_value = True
        Path(self.agent["ProgramArguments"][0]).unlink()
        self.assertIn("executable is missing", mq.launcher_health(self.repo)["message"])
        self.agent["ProgramArguments"][1] = str(self.base / "missing-python")
        self.install()
        self.assertIn("Python interpreter is missing", mq.launcher_health(self.repo)["message"])
        self.assertEqual(self.calls, [])

    def test_launchctl_timeout_is_unknown_and_never_claims_the_agent_is_unloaded(self):
        self.install()
        self.lookup = subprocess.TimeoutExpired([mq.LAUNCHCTL], 10)
        result = mq.launcher_health(self.repo)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("print", result["remedy"])
        self.assertNotIn("bootstrap", result["remedy"])

    def test_disabled_override_is_reported_even_when_the_service_is_registered(self):
        self.install()
        self.overrides = subprocess.CompletedProcess([], 0, f'"{self.agent["Label"]}" => true\n', "")
        status, result = self.doctor(working=True)
        self.assertEqual(status, 1)
        self.assertEqual(result["launcher"]["status"], "disabled")
        self.assertIn("enable", result["launcher"]["remedy"])

    def test_another_services_disabled_override_is_not_this_queues(self):
        self.install()
        self.overrides = subprocess.CompletedProcess([], 0, '"another.service" => true\n', "")
        self.assertEqual(mq.launcher_health(self.repo)["status"], "registered")

    def test_unknown_disabled_override_is_not_reported_as_ready(self):
        self.install()
        for outcome in (subprocess.CompletedProcess([], 1, "", "not permitted"),
                        subprocess.TimeoutExpired([mq.LAUNCHCTL], 10)):
            with self.subTest(outcome=outcome):
                self.overrides = outcome
                self.assertEqual(mq.launcher_health(self.repo)["status"], "unknown")

    def test_other_platforms_do_not_read_macos_setup(self):
        with patch.object(mq.sys, "platform", "linux"):
            self.assertIsNone(mq.launcher_health(self.repo))
        self.assertEqual(self.calls, [])
