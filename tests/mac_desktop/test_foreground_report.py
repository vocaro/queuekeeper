"""`qk remote foreground` and the foreground options, which the Mac desktop plugin adds to the core's commands."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, offload_host, parameters, plugins, remote
import queuekeeper_mac_desktop
from queuekeeper_mac_desktop import foreground_report, readiness

READY = {"problems": [], "alertLines": [], "blocked": None, "captureApprovals": []}


class ReportTests(unittest.TestCase):
    def observed(self, **changes):
        return {"user": "user", "consoleUser": "user", "frontApp": '"Safari" ASN', "accessibilityTrusted": True,
                "systemEventsAccessibility": True, "screenCaptureAllowed": True, **changes}

    def test_remote_foreground_has_the_other_mac_read_and_judge_its_screen_with_the_plugins_probe(self):
        held = {"state": "reserved", "ownerChatID": "queuekeeper 7", "purpose": "P", "expectedReleaseBy": "later"}
        settings = {"automationMode": "DOES NOT REQUIRE", "voiceOverSkipsWelcome": "1", "dictationOffer": "0"}
        for entry, expected in ((None, False), ({"state": "released"}, False), ({"error": "unreadable"}, False), (held, True)):
            asked = []
            def ask(host, request, program=None):
                asked.append((request, program))
                if program is None: return {"mac": "Second", "entry": entry, "condition": "released"}
                with patch.object(readiness, "observations", return_value=self.observed(consoleUser="other")), \
                        patch.object(readiness, "settings", return_value=settings), \
                        patch.object(readiness, "crash_dialogs", return_value={"value": None, "record": None,
                                                                               "alerts": [], "windows": []}), \
                        patch.object(readiness, "screen_capture_approvals", return_value=[]):
                    return readiness.report(**request["foreground"])
            with self.subTest(entry), patch.object(remote, "ask", ask), \
                    contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(foreground_report.report("worker"), remote.MISCONFIGURED)
                self.assertEqual(asked, [({"foreground": True}, None),
                                         ({"foreground": {"held": expected}}, Path(readiness.__file__))])
                self.assertIn("- other is logged in on the screen, not user: log in as user", output.getvalue())

    def test_remote_foreground_reports_the_owner_fixes_and_the_holder(self):
        answers = [{**READY, "mac": "Second", "problems": [["the screen is locked", "unlock it"]],
                    "entry": None},
                   {**READY, "mac": "Second", "entry": {"state": "reserved", "ownerChatID": "queuekeeper 7 on Second",
                                                                "purpose": "P lane", "expectedReleaseBy": "later",
                                                                "activeRun": True, "hostProcessIdentifier": 7,
                                                                "hostProcessStart": "Tue Nov 17 08:00:00 2026"}}]
        for answer, status, words in zip(answers, [remote.MISCONFIGURED, 0],
                                         ["no run holds it\n- the screen is locked: unlock it",
                                          "queuekeeper 7 on Second holds it for P lane, expected release later\n"
                                          "Configured for foreground work started over SSH. New runs wait"]):
            with self.subTest(status), patch.object(remote, "ask", return_value=answer), \
                 contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(foreground_report.report("worker"), status)
            self.assertIn(words, output.getvalue())

    def test_remote_foreground_reports_waiting_order(self):
        response = {**READY, "mac": "Second", "condition": "released", "entry": None,
                    "waiters": [{"owner": "old", "purpose": "ad hoc", "joinedAt": "first", "process": "running"},
                                {"owner": "new", "purpose": "lane", "joinedAt": "second", "process": "unknown"}]}
        with patch.object(remote, "ask", return_value=response), contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(foreground_report.report("worker"), 0)
        self.assertIn("foreground place 1: old for ad hoc, joined first", output.getvalue())
        self.assertIn("foreground place 2: new for lane, joined second; process unverified", output.getvalue())

    def test_remote_foreground_refuses_when_healthy_ssh_and_screen_have_a_lease_needing_recovery(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "device-handoff.json"
        held = {"state": "reserved", "ownerChatID": "queuekeeper 7 on Second", "purpose": "P lane",
                "expectedReleaseBy": "later", "revision": 19, "activeRun": True,
                "hostProcessIdentifier": 7, "hostProcessStart": "Tue Nov 17 08:00:00 2026"}
        cases = (
            (None, {}, "released", 0, "Ready for foreground work started over SSH."),
            (held, {7: held["hostProcessStart"]}, "active", 0, "New runs wait for the holder"),
            ({**held, "uncertain": True, "voiceOverRestoration": {"verified": False,
             "reason": "[Errno 32] Broken pipe"}}, {}, "uncertain", 2,
             "mac-foreground is uncertain"),
            ({**held, "state": "restoration-unverified"}, {}, "uncertain", 2, "mac-foreground is uncertain"),
            (held, {}, "orphan", 2, "mac-foreground is orphan"),
            (held, None, "unknown", 2, "the recorded run's process could not be verified"),
        )
        for entry, processes, condition, status, words in cases:
            with self.subTest(condition=condition, entry=entry):
                record = json.dumps({"vocaroDeviceHandoff": 1, "devices": {} if entry is None else {"mac-foreground": entry}})
                path.write_text(record)
                with patch.object(offload_host, "record_path", return_value=path), \
                     patch.object(offload_host, "mac_name", return_value="Second"), \
                     patch.object(offload_host, "census", return_value=processes) as census, \
                     patch.object(remote, "ask", side_effect=lambda _host, request, program=None:
                                  READY if program else offload_host.answer(request)), \
                     contextlib.redirect_stdout(StringIO()) as output:
                    self.assertEqual(foreground_report.report("worker"), status)
                said = output.getvalue()
                self.assertIn(words, said)
                self.assertEqual(path.read_text(), record)
                if condition in ("orphan", "uncertain"):
                    self.assertIn("the next foreground run there recovers it by itself", said)
                    self.assertIn("only if it cannot, after checking what the run left", said)
                    self.assertIn("devices recover --host worker mac-foreground --by SESSION --revision 19", said)
                    self.assertNotIn("Ready for foreground", said)
                if condition == "uncertain":
                    census.assert_not_called()


class OptionTests(unittest.TestCase):
    def setUp(self):
        for registry in (plugins.COMMAND_OPTIONS, plugins.OPERATIONS):
            patcher = patch.dict(registry, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        queuekeeper_mac_desktop.command_options.register()

    def read(self, *words):
        return parameters.read(*cli.command_parser(True), list(words), Path.cwd())

    def test_admit_takes_the_foreground_and_passes_the_same_words_on(self):
        for command in (["admit"], ["remote", "admit"]):
            args = self.read(*command, "--foreground", "--app", "One", "--app", "Two", "--hold-reason", "a long suite")
            self.assertEqual(plugins.asked(args), plugins.Work(foreground=True, apps=("One", "Two"), hold_reason="a long suite"))
            self.assertEqual(plugins.forwarded(args),
                             ["--foreground", "--app", "One", "--app", "Two", "--hold-reason", "a long suite"])
            self.assertEqual(plugins.asked(self.read(*command)), plugins.Work())
            self.assertEqual(plugins.forwarded(self.read(*command)), [])

    def test_an_app_needs_foreground_work(self):
        with self.assertRaisesRegex(ValueError, "add --foreground"): plugins.asked(self.read("admit", "--app", "One"))

    def test_remote_foreground_reports_on_the_host_it_names(self):
        args = self.read("remote", "foreground", "--host", "studio", "--capture-runner", "/a.app")
        with patch.object(remote, "chosen", side_effect=lambda host: f"chosen {host}"), \
                patch.object(foreground_report, "report", return_value=3) as report:
            self.assertEqual(plugins.OPERATIONS["remote", "foreground"].execute(Path.cwd(), args, {}), 3)
        report.assert_called_once_with("chosen studio", "/a.app")


if __name__ == "__main__":
    unittest.main()
