"""Command parsing, limits and receipts for qk admit."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import sys
import time
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, lane_results, processes, resources
from test_support.admission import AdmissionCase


class AdmitTests(AdmissionCase):
    def admit(self, *arguments):
        root = Path(self.temp.name)
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Admit"}))
        receipt = root / ".build/queuekeeper/admit/source.json"
        receipt.unlink(missing_ok=True)
        with patch.object(cli, "refresh_policy", return_value="policy") as policy, patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
            result = cli.main(["--project", str(root), "admit", *arguments])
        if policy.called:
            # The policy goes to stderr, leaving stdout to the command.
            self.assertEqual(policy.call_args.args, (root.resolve(), error))
        return result, policy, json.loads(receipt.read_text()) if receipt.exists() else None

    def test_admit_refuses_a_bare_word_that_asks_qk_before_any_request_is_made(self):
        # `qk admit status` is a slip for `qk admissions now`, not a command named status (vocaro/queuekeeper#537).
        for words in (["status"], ["now"], ["queue", "status"], ["admissions", "now"]):
            with self.subTest(words=words), patch.object(cli, "admit_report") as reported, \
                    patch.object(resources, "Admission") as requested, contextlib.redirect_stderr(StringIO()) as said:
                root = Path(self.temp.name)
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Admit"}))
                with self.assertRaises(SystemExit) as stopped: cli.main(["--project", str(root), "admit", *words])
                self.assertEqual(stopped.exception.code, cli.USAGE)
                self.assertFalse(reported.called or requested.called)
                self.assertIn("qk admissions now", said.getvalue())
                self.assertIn(f"qk admit -- {shlex.join(words)}", said.getvalue())

    def test_admit_still_runs_a_command_named_status_after_the_separator_and_a_bare_real_executable(self):
        self.assertIsNone(cli.admit_slip([sys.executable, "-c", "pass"], {"status", "queue"}))
        self.assertIsNone(cli.admit_slip(["./status"], {"status"}))
        self.assertIsNone(cli.admit_slip(["ls"], {"ls"}))
        self.assertIsNone(cli.admit_slip(["build-it"], {"status"}))
        with patch.object(cli, "admit_report", return_value=0) as reported:
            self.assertEqual(self.admit("--", "status")[0], 0)
        self.assertTrue(reported.called)

    def test_admit_stops_a_command_at_its_time_limit_and_leaves_it_unmeasured(self):
        hung = ["--", sys.executable, "-c", "import time; time.sleep(60)"]
        # Its own limit, then queuekeeper's default for a command that declares none.
        for arguments, default in ((["--time-limit", "1"], processes.DEFAULT_LIMIT), ([], 1)):
            with self.subTest(arguments=arguments), patch.object(processes, "DEFAULT_LIMIT", default):
                began = time.monotonic()
                result, _policy, receipt = self.admit(*arguments, *hung)
                self.assertEqual(result, lane_results.UNMEASURED)
                # The 1 s limit is the behavior under test and stays fixed; only the ceiling on the stop stretches.
                self.assertLess(time.monotonic() - began, stretched(30))
                self.assertEqual((receipt["outcome"], receipt["timeLimit"]), ("unmeasured", 1))
                self.assertIn("timed out after 1s", receipt["error"])
        # The positive control: a command that ends within its limit keeps its status.
        # Its limit stretches by load, so that a command that ends at once on an idle host ends within it.
        limit = round(stretched(60))
        result, _policy, receipt = self.admit("--time-limit", str(limit), "--", sys.executable, "-c", "raise SystemExit(7)")
        self.assertEqual((result, receipt["exitStatus"], receipt["timeLimit"]), (7, 7, limit))
        self.assertEqual(self.admit("--time-limit", "0", "--", "true")[0], 2)

    def test_admit_runs_a_command_in_the_current_directory_inside_admission(self):
        work = Path(self.temp.name) / "work"
        work.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(work)
        probe = ("from pathlib import Path\nfrom queuekeeper import resources\n"
                 "assert resources.inherited()\nheld = []\n"
                 "for kind in ['exclusive', 'model']:\n"
                 "    try: resources.inherited(**{kind: True})\n    except RuntimeError: pass\n    else: held.append(kind)\n"
                 "Path('admitted').write_text(' '.join(held) or 'shared')\nraise SystemExit(7)")
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        for options, held in [([], "shared"), (["--model"], "model"), (["--exclusive"], "exclusive model")]:
            with self.subTest(held), patch.dict(os.environ, {"PYTHONPATH": host_isolation.pythonpath()}):
                result, policy, receipt = self.admit(*options, "--", sys.executable, "-c", probe)
                self.assertEqual(result, 7)
                self.assertEqual((work / "admitted").read_text(), held)
                policy.assert_called_once()
                self.assertEqual(receipt["command"], [sys.executable, "-c", probe])
                self.assertEqual((receipt["exitStatus"], receipt["policy"], receipt["exclusive"], receipt["model"]),
                                 (7, "policy", options == ["--exclusive"], options == ["--model"]))
                self.assertEqual(Path(receipt["directory"]).resolve(), work.resolve())
                self.assertFalse(guard.exists())
                self.assertIsNone(os.environ.get(resources.TOKEN))

    def test_admit_passes_a_later_separator_to_its_command(self):
        for arguments in [["--", sys.executable, "-c", "pass", "--", "x"], [sys.executable, "-c", "pass", "--", "x"]]:
            with self.subTest(arguments):
                result, _policy, receipt = self.admit(*arguments)
                self.assertEqual(result, 0)
                self.assertEqual(receipt["command"], [sys.executable, "-c", "pass", "--", "x"])

    def test_admit_without_a_command_refreshes_and_admits_nothing(self):
        result, policy, receipt = self.admit("--exclusive")
        self.assertEqual(result, 2)
        policy.assert_not_called()
        self.assertIsNone(receipt)
        self.assertFalse(resources.slot_directory().exists())

    def test_a_command_that_cannot_start_releases_admission(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        unexecutable = Path(self.temp.name) / "check-all.sh"
        unexecutable.write_text("#!/bin/sh\nexit 0\n")
        for command in [str(Path(self.temp.name) / "swfit-typo"), str(unexecutable)]:
            with self.subTest(command):
                # A retained guard would make every later admission wait; fail instead.
                result, _policy, receipt = self.admit("--timeout", "0", "--", command, "test")
                self.assertEqual(result, 2)
                self.assertEqual(receipt["outcome"], "failed-or-interrupted")
                self.assertIn("did not start", receipt["error"])
                self.assertFalse(guard.exists())
                with contextlib.redirect_stderr(StringIO()):
                    with self.assertRaises(processes.NotStarted):
                        resources.main(["--timeout", "0", "--", command])
                self.assertFalse(guard.exists())
                with contextlib.redirect_stderr(StringIO()):
                    with resources.Admission("next", timeout=0): pass
