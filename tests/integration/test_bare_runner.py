"""A runner started outside an admission, such as a bare `qk unittest`: it is admitted and placed first, as
`qk admit -- COMMAND` admits any command, unless the caller writes --unadmitted. Every admission here is taken
on the tests' own host (host_isolation), never on this Mac's."""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module

from queuekeeper import cli, plugins, resources

# Their runners' names, read by one test in a process of its own
USES = ("queuekeeper_android", "queuekeeper_apple", "queuekeeper_unity")

# A suite of one test, which passes only inside an admission.
INSIDE = ("import os, unittest\n"
          "class T(unittest.TestCase):\n"
          f"    def test_it_runs_inside_an_admission(self): self.assertTrue(os.environ.get({resources.TOKEN!r}))\n")


class Folder(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        # No test here runs inside the admission of the lane the suite runs in.
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(resources.TOKEN, None)

    def suite(self):
        # A module name of its own: the run with no project discovers the suite in this process, which keeps it.
        (self.root / "tests").mkdir()
        (self.root / f"tests/test_inside_{self.root.name}.py").write_text(INSIDE)

    def project(self):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": {}}))

    def main(self, *arguments):
        """(status, what it printed) of the command line's arguments. What the commands it starts print is kept
        too, by descriptor: a stand-in suite's own `Ran 1 test` among this module's output would be counted as
        this module's by the runner the suite runs under."""
        said = io.StringIO()
        with tempfile.TemporaryFile("w+") as kept:
            sys.stdout.flush(), sys.stderr.flush()
            saved = os.dup(1), os.dup(2)
            os.dup2(kept.fileno(), 1), os.dup2(kept.fileno(), 2)
            try:
                with patch.object(cli, "refresh_policy", return_value=None), contextlib.redirect_stderr(said), \
                        contextlib.redirect_stdout(said):
                    status = cli.main(list(arguments))
            finally:
                for descriptor, number in zip(saved, (1, 2)):
                    os.dup2(descriptor, number)
                    os.close(descriptor)
            kept.seek(0)
            return status, said.getvalue() + kept.read()


class WhichCommands(Folder):
    def bare(self, *arguments, first=0):
        return cli.bare_runner(list(arguments), first)

    def test_a_runner_with_no_admission_is_bare_and_other_commands_are_not(self):
        self.assertEqual(self.bare("unittest", "-s", "tests"), (["unittest", "-s", "tests"], True))
        self.assertEqual(self.bare("--project", "p", "unittest", first=2)[1], True)
        for command in (["doctor"], ["run", "gate"], ["admit", "--", "python3", "scripts/qk", "unittest"], []):
            with self.subTest(command): self.assertEqual(self.bare(*command), (command, False))

    def test_a_plugins_runner_is_bare_and_its_other_commands_are_not(self):
        with patch.object(plugins, "RUNNERS", {("unity", "test"), ("apple", "xctest")}):
            self.assertTrue(self.bare("unity", "test", "--platform", "PlayMode")[1])
            self.assertTrue(self.bare("apple", "xctest", "-j", "4")[1])
            self.assertFalse(self.bare("apple", "results", "history")[1])
            self.assertFalse(self.bare("unity", "open")[1])
            self.assertFalse(self.bare("unity")[1])

    def test_the_shipped_plugins_name_their_runners(self):
        # Loaded in a child, as registering adds to hooks that would stay for this process's later tests.
        program = (f"from queuekeeper import plugins; plugins.load({list(USES)}); "
                   "print(sorted(plugins.RUNNERS))")
        done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                              timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({("apple", "xctest"), ("apple", "simulator-tests"), ("unity", "test"), ("android", "emulator-tests"),
                          ("android", "gradle-tests"), ("android", "cargo")}, set(ast.literal_eval(done.stdout)))

    def test_a_runner_inside_an_admission_is_not_bare(self):
        with patch.dict(os.environ, {resources.TOKEN: "{}"}):
            self.assertEqual(self.bare("unittest", "-s", "tests"), (["unittest", "-s", "tests"], False))

    def test_unadmitted_is_taken_out_and_the_runner_is_not_bare(self):
        self.assertEqual(self.bare("unittest", "--unadmitted", "-s", "tests"), (["unittest", "-s", "tests"], False))
        self.assertEqual(self.bare("--project", "p", "unittest", "-s", "tests", "--unadmitted", first=2),
                         (["--project", "p", "unittest", "-s", "tests"], False))

    def test_unadmitted_after_the_separator_belongs_to_the_command_there(self):
        with patch.object(plugins, "RUNNERS", {("wrap",)}):
            command = ["wrap", "--", "tool", "--unadmitted"]
            self.assertEqual(self.bare(*command), (command, True))

    def test_a_request_for_help_is_not_bare(self):
        for option in ("-h", "--help"):
            self.assertFalse(self.bare("unittest", option)[1])


class CommandSent(Folder):
    def test_unittest_repeats_its_result_after_admission_notes_without_counting_it_twice(self):
        summary = "queuekeeper unittest: 7 tests (0 skipped) in 1 processes, 4 at a time, 1.0s: OK"
        for note in ("Verified cached artifact: https://example.com/artifact.zip",
                     "queuekeeper: the command ran on another Mac, so its build products stayed there"):
            for status in (0, 73):
                with self.subTest(note=note, status=status):
                    said, output = self.repeated("unittest", summary, note, status)
                    self.assertEqual(said.splitlines()[-1], f"  {summary} (command exit {status})")
                    self.assertEqual(cli.merge_queue.UNITTEST_SUMMARY.findall(output + said), ["OK"])

    def test_xctest_repeats_its_result_after_admission_notes_as_unittest_does(self):
        """qk apple xctest prints the summary qk unittest does, and a run another Mac ran ends with the note that its
        build products stayed there (#206)."""
        summary = "queuekeeper xctest: 7 tests (1 skipped) in 2 processes, 4 at a time, 3.0s: OK"
        said, _ = self.repeated("apple xctest", summary, "queuekeeper: the command ran on another Mac, so its build "
                                "products stayed there", 0)
        self.assertEqual(said.splitlines()[-1], f"  {summary} (command exit 0)")

    def test_a_runner_with_no_such_summary_adds_nothing(self):
        said, _ = self.repeated("apple simulator-tests", "queuekeeper unittest: 7 tests (0 skipped) in 1 processes, 4 at a "
                                "time, 1.0s: OK", "a note", 0)
        self.assertEqual(said, "")

    def repeated(self, runner, summary, note, status):
        """(what the runner's admission printed on standard error once it ran, the runner's output)."""
        output = self.root / "output.log"
        output.write_text(summary + "\n" + note + "\n")
        @contextlib.contextmanager
        def admitted(command):
            yield {"status": None, "output": output}
        said = io.StringIO()
        with patch.object(plugins, "RUNNERS", {("apple", "xctest"), ("apple", "simulator-tests")}), \
                patch.object(cli.run_progress, "admitted", admitted), \
                patch.object(cli, "admitted_run", return_value=status), contextlib.redirect_stderr(said):
            self.assertEqual(cli.admitted_runner(self.root, runner.split(), 0), status)
        return said.getvalue(), output.read_text()

    def test_a_project_with_a_launcher_is_run_again_by_its_path_from_here(self):
        (self.root / "scripts").mkdir()
        (self.root / "scripts/qk").write_text("")
        self.assertEqual(cli.runner_command(self.root, ["unittest", "-s", "tests"]),
                         ["python3", "scripts/qk", "unittest", "-s", "tests"])
        (self.root / "tests").mkdir()
        os.chdir(self.root / "tests")
        self.assertEqual(cli.runner_command(self.root, ["unittest"]), ["python3", "../scripts/qk", "unittest"])

    def test_a_project_with_no_launcher_is_run_again_by_the_toolkits_command(self):
        self.assertEqual(cli.runner_command(self.root, ["apple", "xctest"]),
                         ["python3", str(cli.TOOLKIT_ROOT / "bin/qk"), "--project", ".", "apple", "xctest"])

    def test_in_a_project_the_runner_goes_to_admit_with_the_project(self):
        self.project()
        with patch.object(cli, "main", return_value=7) as main:
            self.assertEqual(cli.admitted_runner(self.root, ["--project", str(self.root), "unittest", "-s", "tests"], 2), 7)
        main.assert_called_once_with(["--project", str(self.root), "admit", "--", "python3",
                                      str(cli.TOOLKIT_ROOT / "bin/qk"), "--project", ".", "unittest", "-s", "tests"])

    def test_only_the_runner_run_again_changes_its_python3_on_this_mac(self):
        self.project()
        again = cli.runner_command(self.root, ["unittest", "-s", "tests"])
        self.assertEqual(cli.here_command(again), again)
        def main(argv):
            command = argv[argv.index("--") + 1:]
            self.assertEqual(command, again)
            self.assertEqual(cli.here_command(command), [sys.executable, *again[1:]])
            self.assertEqual(cli.here_command(["python3", "build.py"]), ["python3", "build.py"])
            return 7
        with patch.object(cli, "main", main):
            self.assertEqual(cli.admitted_runner(self.root, ["unittest", "-s", "tests"], 0), 7)
        self.assertEqual(cli.here_command(again), again)


class SentQk(Folder):
    """A bare `qk` in a command another Mac sent here runs as the toolkit sent with it, not as the PATH's
    (vocaro/queuekeeper#480)."""
    def test_a_dispatched_bare_qk_runs_the_toolkit_in_the_project(self):
        self.project()
        os.environ["QUEUEKEEPER_DISPATCHED_FROM"] = "Another-Mac"
        self.assertEqual(cli.here_command(["qk", "timing", "runs", "x", "--json"], self.root),
                         [sys.executable, str(cli.TOOLKIT_ROOT / "bin/qk"), "--project", str(self.root),
                          "timing", "runs", "x", "--json"])
        self.assertEqual(cli.here_command(["python3", "qk"], self.root), ["python3", "qk"])

    def test_doctor_notes_a_farm_mac_with_no_qk_on_its_path(self):
        from queuekeeper import remote
        report = lambda there: {"host": "worker", "remote": there}
        self.assertEqual(len(remote.qk_path_notes(report({"qkOnPath": None}))), 1)
        self.assertEqual(remote.qk_path_notes(report({"qkOnPath": "/opt/homebrew/bin/qk"})), [])
        # A toolkit too old to say, and a Mac not reached, are not noted.
        self.assertEqual(remote.qk_path_notes(report({})), [])
        self.assertEqual(remote.qk_path_notes({"host": "worker"}), [])

    def test_a_command_started_here_keeps_its_qk(self):
        self.project()
        os.environ.pop("QUEUEKEEPER_DISPATCHED_FROM", None)
        self.assertEqual(cli.here_command(["qk", "doctor"], self.root), ["qk", "doctor"])


class PlacedByLanes(Folder):
    """A runner started by hand takes the placement of the lanes that select its tests (vocaro/queuekeeper#464)."""
    def placed(self, lanes, *words, selects=None, labels=None, toolchains=None):
        """(the argv admit got, what was said) for the runner's words in a project with lanes and one test file."""
        (self.root / "tools/tests").mkdir(parents=True)
        (self.root / "tools/tests/test_book.py").write_text(INSIDE)
        config = {"schemaVersion": 1, "name": "Example", "lanes": lanes}
        if selects is not None: config["testLanes"] = {"selects": selects}
        if labels is not None: config["labels"] = labels
        if toolchains is not None: config["toolchains"] = toolchains
        (self.root / "queuekeeper.json").write_text(json.dumps(config))
        said, got = io.StringIO(), []
        with patch.object(cli.lane_coverage, "tracked_files", return_value=["tools/tests/test_book.py"]), \
                patch.object(cli, "main", side_effect=lambda argv: got.append(argv) or 0), \
                contextlib.redirect_stderr(said):
            cli.admitted_run(self.root, list(words), 0)
        return got[0], said.getvalue()

    def test_a_lane_with_here_that_selects_the_tests_keeps_the_runner_here_and_says_why(self):
        lanes = {"code": {"command": ["python3", "scripts/test.sh"], "here": "Quarto is installed here only"}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests", selects={"code": ["tools/tests/"]})
        self.assertEqual(argv[:3], ["admit", "--here", "--"])
        self.assertIn("qk unittest stays here: the `code` lane, which selects `tools/tests/`, runs here "
                      "(Quarto is installed here only)", said)

    def test_a_lane_with_labels_that_selects_the_tests_gives_them_to_the_admission(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "labels": ["quarto", "tex"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:6], ["admit", "--label", "quarto", "--label", "tex", "--"])
        self.assertIn("the `code` lane", said)
        self.assertIn("`quarto`, `tex`", said)

    def test_a_lane_that_needs_a_declared_toolchain_gives_it_to_the_admission(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "labels": ["quarto", "unity-license"]}}
        tools = {"quarto": {"tools": {"quarto": {"verify": {"command": ["quarto", "--version"]}}}}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests", toolchains=tools)
        self.assertEqual(argv[:6], ["admit", "--label", "unity-license", "--label", "quarto", "--"])
        self.assertIn("needs a Mac labeled `unity-license` and that passes the check of `quarto`", said)

    def test_lanes_that_disagree_give_the_strictest_placement_and_the_line_names_the_others(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "here": "Quarto"},
                 "full": {"command": ["qk", "unittest", "-s", "tools/tests"], "labels": ["tex"]},
                 "other": {"command": ["qk", "unittest", "-s", "tools/tests"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:5], ["admit", "--here", "--label", "tex", "--"])
        self.assertIn("ask for less: the strictest placement is taken", said)
        self.assertIn("`other`", said)

    def test_the_projects_labels_go_to_the_admission_with_those_of_the_lanes_and_the_line_says_so(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "labels": ["tex"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests", labels=["quarto"])
        self.assertEqual(argv[:6], ["admit", "--label", "quarto", "--label", "tex", "--"])
        self.assertIn("placed for the project's labels: quarto", said)
        self.assertIn("the `code` lane, which runs a command that selects them, needs a Mac labeled `tex`", said)
        self.assertNotIn("`quarto`", said)

    def test_the_projects_labels_place_a_runner_that_no_lane_selects(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "elsewhere"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests", labels=["quarto"])
        self.assertEqual(argv[:4], ["admit", "--label", "quarto", "--"])
        self.assertIn("qk unittest placed for the project's labels: quarto", said)
        self.assertNotIn("its lanes", said)

    def test_a_project_without_labels_places_a_runner_as_it_did(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:2], ["admit", "--"])
        self.assertNotIn("placed for", said)

    def test_no_selecting_lane_leaves_the_placement_as_it_was(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "elsewhere"], "here": "Quarto"},
                 "plain": {"command": ["qk", "unittest", "-s", "tools/tests"]}}
        argv, said = self.placed(lanes, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:2], ["admit", "--"])
        self.assertNotIn("stays here", said)

    def test_a_variable_the_runner_reads_from_the_shell_keeps_it_here_and_the_line_names_it(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "labels": ["tex"]}}
        reads = lambda config, environ: [name for name in environ if name.startswith("EXAMPLE_FONT")]
        with patch.object(plugins, "CALLER_VARIABLES", {("unittest",): reads}), \
                patch.dict(os.environ, {"EXAMPLE_FONTS": "/private/fonts"}):
            argv, said = self.placed(lanes, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:5], ["admit", "--here", "--label", "tex", "--"])
        self.assertIn("stays here: it reads EXAMPLE_FONTS from this shell", said)
        self.assertIn("needs a Mac labeled `tex`", said)
        self.assertNotIn("/private/fonts", said)

    def test_it_keeps_a_runner_here_whose_lanes_cannot_be_told(self):
        with patch.object(plugins, "CALLER_VARIABLES", {("unittest",): lambda config, environ: ["EXAMPLE_FONTS"]}), \
                patch.object(cli.lane_coverage, "placement", side_effect=OSError("no git")):
            argv, _ = self.placed({}, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:3], ["admit", "--here", "--"])

    def test_a_variable_that_is_not_set_leaves_the_placement_as_it_was(self):
        with patch.object(plugins, "CALLER_VARIABLES", {("unittest",): lambda config, environ: []}):
            argv, said = self.placed({}, "unittest", "-s", "tools/tests")
        self.assertEqual(argv[:2], ["admit", "--"])
        self.assertNotIn("stays here", said)

    def test_a_runner_whose_selection_is_not_read_leaves_the_placement_as_it_was(self):
        lanes = {"code": {"command": ["qk", "unittest", "-s", "tools/tests"], "here": "Quarto"}}
        argv, _ = self.placed(lanes, "unittest", "-k", "book")
        self.assertEqual(argv[:2], ["admit", "--"])


class Runs(Folder):
    def test_bad_unittest_arguments_are_refused_before_admission(self):
        self.project()
        cases = [
            (["test_first", "-k", "test", "test_second"], "unrecognized arguments: test_second"),
            (["--jobs", "0"], "--jobs needs at least 1"),
            (["--batch-size", "2"], "--batch-size needs a positive count and --split class"),
            (["--timeout", "0"], "--timeout needs a positive number of seconds"),
        ]
        for arguments, error in cases:
            with self.subTest(arguments=arguments):
                said = io.StringIO()
                with patch.object(cli, "admitted_runner") as admit, contextlib.redirect_stderr(said):
                    with self.assertRaises(SystemExit) as stopped:
                        cli.main(["--project", str(self.root), "unittest", *arguments])
                admit.assert_not_called()
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn("usage: qk unittest ", said.getvalue())
                self.assertIn(f"qk unittest: error: {error}\n", said.getvalue())

    def test_a_bare_unittest_in_a_project_runs_inside_an_admission(self):
        self.project()
        self.suite()
        status, said = self.main("--project", str(self.root), "unittest", "-s", "tests")
        self.assertEqual(status, 0, said)

    def test_what_preparing_the_command_prints_comes_before_the_run_and_its_result_last(self):
        """A project's artifact check prints as it prepares the command (plugins.PREPARE_LANE). Its line waited in
        this process's buffer for standard output, a pipe into `tail` for one, and came out after the run's summary
        (vocaro/queuekeeper#139, #206)."""
        self.project()
        self.suite()
        note = "Verified cached artifact: https://example.com/artifact.zip"
        with tempfile.TemporaryFile("w+") as kept:
            sys.stdout.flush(), sys.stderr.flush()
            saved = os.dup(1), os.dup(2)
            os.dup2(kept.fileno(), 1), os.dup2(kept.fileno(), 2)
            # Buffered as standard output is when it is a pipe.
            buffered = io.TextIOWrapper(io.BufferedWriter(io.FileIO(1, "w", closefd=False), 1 << 16))
            try:
                with patch.object(cli, "refresh_policy", return_value=None), \
                        patch.object(plugins, "PREPARE_LANE", [lambda root, config: print(note)]), \
                        patch.object(sys, "stdout", buffered), patch.object(sys, "stderr", buffered):
                    status = cli.main(["--project", str(self.root), "unittest", "-s", "tests"])
                buffered.flush()
            finally:
                for descriptor, number in zip(saved, (1, 2)):
                    os.dup2(descriptor, number)
                    os.close(descriptor)
            kept.seek(0)
            said = kept.read()
        self.assertEqual(status, 0, said)
        lines = said.splitlines()
        self.assertLess(lines.index(note), next(at for at, line in enumerate(lines)
                                                if line.startswith("queuekeeper unittest: 1 tests ")), said)
        self.assertRegex(lines[-1], r"^  queuekeeper unittest: 1 tests .* \(command exit 0\)$")

    def runs_under_this_python(self, *arguments):
        """Run the bare runner in the project while the first python3 on PATH is too old for Queuekeeper, as Xcode's
        Python 3.9 was on 2026-11-14 (vocaro/queuekeeper#152): a stand-in that runs nothing and exits 2, as the
        launcher does under such an interpreter. Another Mac is offered the command that names python3, and this
        Mac runs it under this interpreter: the suite's one test runs, is counted once and passes."""
        self.project()
        self.suite()
        tools = self.root / "older"
        tools.mkdir()
        host_isolation.executable(tools / "python3", "#!/bin/sh\necho 'the older python3 ran' >&2\nexit 2\n")
        os.environ["PATH"] = f"{tools}{os.pathsep}{os.environ['PATH']}"
        with patch.object(cli.remote, "first_command", wraps=cli.remote.first_command) as offered:
            status, said = self.main(*arguments, "unittest", "-s", "tests")
        self.assertEqual(status, 0, said)
        self.assertNotIn("the older python3 ran", said)
        self.assertRegex(said, r"(?m)^queuekeeper unittest: 1 tests ")
        self.assertEqual(cli.merge_queue.UNITTEST_SUMMARY.findall(said), ["OK"], said)
        command = offered.call_args.args[2]
        if (self.root / "scripts/qk").is_file():
            self.assertEqual(command[:2], ["python3", "scripts/qk"])
        else:
            self.assertEqual(command[0], "/bin/sh")
            self.assertEqual(command[4:6], ["--project", "."])

    def test_a_bare_unittest_runs_under_the_python_that_started_it_whatever_python3_the_path_finds(self):
        self.runs_under_this_python("--project", str(self.root))

    def test_a_launchers_bare_unittest_runs_under_the_python_that_started_it(self):
        (self.root / "scripts").mkdir()
        (self.root / "scripts/qk").write_text((cli.TOOLKIT_ROOT / "scripts/qk").read_text())
        os.environ["QUEUEKEEPER_ROOT"] = str(cli.TOOLKIT_ROOT)
        self.runs_under_this_python()

    def test_a_bare_unittest_in_a_folder_with_no_project_runs_inside_an_admission(self):
        self.suite()
        status, said = self.main("unittest", "-s", "tests")
        self.assertEqual(status, 0, said)
        self.assertIsNone(os.environ.get(resources.TOKEN))

    def test_unadmitted_runs_it_with_no_admission(self):
        self.suite()
        status, said = self.main("unittest", "--unadmitted", "-s", "tests")
        self.assertEqual(status, 1, said)
        self.assertIn("test_it_runs_inside_an_admission", said)

    def test_with_no_project_and_no_slot_nothing_runs_and_the_status_is_busy(self):
        self.suite()
        with patch.object(resources.Admission, "__enter__", side_effect=TimeoutError("no slot came in 0s")):
            status, said = self.main("unittest", "-s", "tests")
        self.assertEqual(status, cli.BUSY)
        self.assertIn("unittest not run on", said)
        self.assertIn("no slot came in 0s", said)
        self.assertNotIn("Ran 1 test", said)


if __name__ == "__main__":
    unittest.main()
