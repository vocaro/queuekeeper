"""Which Python a lane ran under, in its receipt and summary, and what a flaky verdict makes of two (vocaro/queuekeeper#700)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # first, as every test module
from queuekeeper import cli, function_map, interpreters, merge_queue, parallel

QK = Path(__file__).resolve().parents[2] / "scripts/qk"
SUITE = "import unittest\nclass Quick(unittest.TestCase):\n    def test_quick(self): {}\n"


def said(version, path="/opt/python/bin/python3"):
    """The end of a qk unittest log that names its Python."""
    return (f"{interpreters.SAID}{version} ({path})\n"
            "queuekeeper unittest: 3 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK\n")


class Words(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)

    def log(self, name, text):
        (self.home / name).write_text(text)
        return self.home / name

    def test_a_log_names_the_python_of_its_last_summary_and_not_one_a_test_printed(self):
        self.assertEqual(interpreters.logged(self.log("a", said("3.14.11") + "== b: OK\n" + said("3.15.2"))), "3.15.2")
        # A run that a test started printed its own; the run around it is an older runner's, which names none.
        old = said("3.15.2").splitlines(keepends=True)[1]
        self.assertIsNone(interpreters.logged(self.log("b", said("3.14.11") + "== b: OK\n" + old)))
        self.assertIsNone(interpreters.logged(self.log("c", "")))
        self.assertIsNone(interpreters.logged(self.home / "missing"))

    def test_only_a_test_that_passed_under_no_version_it_failed_under_is_said_to_differ(self):
        old, new, unsaid = self.log("old", said("3.14.11")), self.log("new", said("3.15.2")), self.log("unsaid", "OK\n")
        self.assertEqual(interpreters.differing([old], [new, new]),
                         {"pythons": {"failed": ["3.14.11"], "passed": ["3.15.2"]}})
        for failed, passed in (([old], [old]), ([old], [new, old]), ([old, new], [new]), ([unsaid], [new]),
                               ([old], [new, unsaid]), ([old], [])):
            with self.subTest(failed=failed, passed=passed):
                self.assertEqual(interpreters.differing(failed, passed), {})

    def test_the_words_show_no_home_folder(self):
        self.assertEqual(interpreters.words({"version": "3.15.2", "path": "/Users/someone/.venv/bin/python3"}),
                         "3.15.2 (~/.venv/bin/python3)")
        self.assertEqual(interpreters.words({"version": "3.15.2", "path": None}), "3.15.2")

    def test_the_summary_line_reads_a_group_and_an_older_receipt(self):
        old, new = {"version": "3.14.11", "path": "/a"}, {"version": "3.15.2", "path": "/b"}
        self.assertEqual(interpreters.line({"pythons": [new]}), "  Python: 3.15.2 (/b)")
        self.assertEqual(interpreters.line({"lanes": {"x": {"pythons": [old]}, "y": {}, "z": {"pythons": [old, new]}}}),
                         "  Python: 3.14.11 (/a) for x, z; 3.15.2 (/b) for z")
        for receipt in ({}, {"pythons": None}, {"pythons": ["3.15"]}, {"lanes": {"x": {}}}):
            with self.subTest(receipt=receipt): self.assertIsNone(interpreters.line(receipt))


class Lanes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "suite").mkdir()
        (self.root / "suite/test_a.py").write_text(SUITE.format("pass"))
        self.unittest = {"command": [sys.executable, str(QK), "unittest", "-s", "suite", "-j", "1"]}
        self.other = {"command": ["/bin/sh", "-c", "exit 0"]}

    def run_lane(self, name, **lanes):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": lanes}))
        stream = StringIO()
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            status = cli.main(["--project", str(self.root), "run", "--here", name])
        folder = self.root / ".build/queuekeeper" / name
        self.assertEqual(status, 0, stream.getvalue())
        return json.loads((folder / "source.json").read_text()), folder, stream.getvalue()

    def test_a_qk_unittest_lane_names_its_python_in_its_log_receipt_and_summary(self):
        receipt, folder, output = self.run_lane("tests", tests=self.unittest)
        self.assertEqual(receipt["pythons"], [interpreters.own()])
        self.assertEqual(interpreters.logged(folder / "run.log"), interpreters.own()["version"])
        self.assertIn(f"\n  Python: {interpreters.words(interpreters.own())}\n", output)

    def test_a_lane_that_queuekeeper_starts_names_its_python_and_one_with_its_own_interpreter_names_none(self):
        receipt, _, _ = self.run_lane("list", list={"command": ["qk", "--version"]})
        self.assertEqual((receipt["command"], receipt["pythons"]), (["qk", "--version"], [interpreters.own()]))
        for command in (self.other["command"], [sys.executable, "-c", "pass"]):
            with self.subTest(command=command):
                receipt, _, output = self.run_lane("other", other={"command": command})
                self.assertNotIn("pythons", receipt)
                self.assertNotIn("  Python: ", output)

    def test_a_group_names_the_python_of_each_lane_that_says_it(self):
        receipt, folder, output = self.run_lane("gate", tests=self.unittest, other=self.other,
                                                gate={"parallel": ["tests", "other"]})
        self.assertEqual(receipt["lanes"]["tests"]["pythons"], [interpreters.own()])
        self.assertEqual(json.loads((folder / "lanes/tests.json").read_text())["pythons"], [interpreters.own()])
        self.assertNotIn("pythons", receipt["lanes"]["other"])
        self.assertIn(f"\n  Python: {interpreters.words(interpreters.own())} for tests\n", output)

    def test_a_run_that_a_test_starts_is_not_the_lanes(self):
        environment = {"PATH": "/usr/bin:/bin", parallel.RESULTS_VARIABLE: str(self.root / "results")}
        for inside, kept in ({parallel.SHARD_VARIABLE: "1"}, 0), ({}, 1):
            with self.subTest(inside=inside):
                done = subprocess.run([sys.executable, str(QK), "unittest", "--unadmitted", "-s", "suite"], cwd=self.root,
                                      env={**environment, **inside}, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(len(list((self.root / "results").glob("unittest/python-*.json"))), kept)


# Writes the interpreter each process runs on, and uses a module that only the environment made for these tests has.
PROJECT = """
import json, os, pathlib, sys, unittest
import only_here
HERE = pathlib.Path(__file__).resolve().parent
(HERE / f"loaded-{os.getpid()}.json").write_text(json.dumps([sys.prefix, sys.version.split()[0]]))
class First(unittest.TestCase):
    def test_one(self): self.assertEqual(only_here.VALUE, 1)
    def test_two(self): pass
class Second(unittest.TestCase):
    def test_three(self): pass
"""


def another_python():
    """A real Python that --python takes, of another version than this one when this Mac has one, else this one."""
    folders = [*os.environ.get("PATH", "").split(os.pathsep), "/opt/homebrew/bin", "/usr/local/bin",
               *map(str, Path.home().glob(".local/share/uv/python/*/bin"))]
    for minor in range(interpreters.OLDEST[1], 30):
        found = shutil.which(f"python3.{minor}", path=os.pathsep.join(folders))
        if found and minor != sys.version_info[1]: return found
    return sys.executable


class ProjectPython(unittest.TestCase):
    """qk unittest --python: the project's own interpreter discovers and runs the tests (vocaro/queuekeeper#721)."""
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        subprocess.run([another_python(), "-m", "venv", "--without-pip", str(cls.root / "env")], check=True, capture_output=True)
        [packages] = (cls.root / "env/lib").glob("python3.*/site-packages")
        (packages / "only_here.py").write_text("VALUE = 1\n")
        cls.python = interpreters.chosen(str(cls.root / "env/bin/python"))

    def setUp(self):
        self.suite = self.root / self.id().rsplit(".", 1)[1]
        self.suite.mkdir()
        (self.suite / "test_a.py").write_text(PROJECT)

    def run_suite(self, *arguments, python="env/bin/python", **variables):
        done = subprocess.run([sys.executable, str(QK), "unittest", "--unadmitted", "-s", str(self.suite),
                               *(["--python", python] if python else []), *arguments], cwd=self.root,
                              env={"PATH": "/usr/bin:/bin", **variables}, capture_output=True, text=True)
        return done.returncode, done.stderr + done.stdout

    def loaded(self):
        return [json.loads(path.read_text()) for path in self.suite.glob("loaded-*.json")]

    def test_the_named_interpreter_discovers_and_runs_every_process_and_the_run_names_it(self):
        results = self.suite / "results"
        status, output = self.run_suite("--split", "class", "--fail-fast", **{parallel.RESULTS_VARIABLE: str(results)})
        self.assertEqual(status, 0, output)
        self.assertEqual(self.loaded(), [[str(self.root / "env"), self.python["version"]]] * 3)  # discovery, two classes
        self.assertIn(f"\n{interpreters.SAID}{interpreters.words(self.python)}\nqueuekeeper unittest: 3 tests (0 skipped) in 2 "
                      "processes", output)
        self.assertEqual(interpreters.of_lane(results, ["qk"]), [self.python])

    def test_without_the_option_the_tests_run_on_queuekeepers_own(self):
        status, output = self.run_suite(python=None)
        self.assertEqual((status, self.loaded()), (1, []), output)
        self.assertIn("No module named 'only_here'", output)
        self.assertIn(interpreters.SAID + interpreters.words(interpreters.own()), output)

    def test_a_command_on_the_path_is_found_there(self):
        status, output = self.run_suite(python="python", PATH=f"{self.root / 'env/bin'}:/usr/bin:/bin")
        self.assertEqual(status, 0, output)
        self.assertEqual(self.loaded()[0][0], str(self.root / "env"))

    def test_an_interpreter_that_cannot_run_the_tests_is_refused_before_any_module_loads(self):
        for name, script in (("old", "printf 3.9.6"), ("other", "echo hello"), ("broken", "exit 4")):
            host_isolation.executable(self.suite / name, f"#!/bin/sh\n{script}\n")
        folder = self.suite.name
        for python, why in ((f"{folder}/gone", f"no interpreter at {self.suite / 'gone'}"),
                            ("no-such-python", "no such command on the PATH"),
                            (f"{folder}/old", "it is Python 3.9.6, and qk unittest needs 3.12 or later"),
                            (f"{folder}/other", "it did not say its version (exit 0)"),
                            (f"{folder}/broken", "it did not say its version (exit 4)"),
                            (f"{folder}/test_a.py", "it did not say its version")):
            with self.subTest(python=python):
                status, output = self.run_suite(python=python)
                self.assertEqual(status, 127, output)
                self.assertIn(f"queuekeeper unittest: --python {python}: {why}", output)
                self.assertIn("; nothing ran\n", output)
                self.assertEqual(self.loaded(), [])
                self.assertNotIn("tests (", output)

    def test_a_selection_and_a_module_that_does_not_import_read_as_on_queuekeepers_own(self):
        status, output = self.run_suite("test_a.First.test_one")
        self.assertEqual(status, 0, output)
        self.assertIn("== test_a: OK (1 tests", output)
        self.assertEqual(self.run_suite("test_a.Gone")[0], parallel.NO_TESTS)
        (self.suite / "test_b.py").write_text("import nowhere\n")
        status, output = self.run_suite("test_a.First.test_one")
        self.assertEqual(status, 0, output)
        self.assertIn("test_b could not be imported, which does not count against this run", output)
        for arguments in (["test_b"], ["test_a.First.test_one", "--require-imports"], ["-k", "test_one"]):
            with self.subTest(arguments=arguments):
                status, output = self.run_suite(*arguments)
                self.assertEqual(status, 1, output)
                self.assertIn("test_b failed to import in discovery, so it is not run", output)
                self.assertIn("No module named 'nowhere'", output)

    def test_a_discovery_that_ends_or_hangs_says_so(self):
        (self.suite / "test_b.py").write_text("import os\nos._exit(0)\n")
        status, output = self.run_suite()
        self.assertEqual(status, 1, output)
        self.assertIn("ended with status 0 before it listed the tests; nothing ran", output)
        (self.suite / "test_b.py").write_text("import time\ntime.sleep(600)\n")
        status, output = self.run_suite("--timeout", "2")
        self.assertEqual(status, 3, output)
        self.assertRegex(output, r"(?m)^Unmeasured: discovery on .* timed out after 2s, so no test ran$")

    def test_the_function_map_is_recorded_on_it(self):
        place = self.suite / "map.json"
        status, output = self.run_suite("--record-map", str(place))
        self.assertEqual(status, 0, output)
        found = function_map.read(place)
        self.assertEqual({name: entry["opaque"] for name, entry in found["classes"].items()},
                         {"test_a.First": False, "test_a.Second": False})
        self.assertIn("First.test_one", [function[1] for function in found["functions"]])

    def test_the_commands_that_run_tests_again_keep_it(self):
        words = ["-s", "tests", "--python", ".venv/bin/python"]
        args = parallel.parse_unittest_args(words)
        self.assertEqual(parallel.rerun(args, ["test_a"])[-5:], [*words, "test_a"])
        lane = ["uv", "run", "--locked", "qk", "unittest", *words, "-j", "8", "--fail-fast"]
        self.assertEqual(merge_queue.rerun_command(lane), [*lane[:-3], "-j", "1", "-v"])
        # A run on another Python is no stand-in for this one.
        self.assertNotEqual(merge_queue.suite_key(args), merge_queue.suite_key(parallel.parse_unittest_args(words[:2])))


if __name__ == "__main__":
    unittest.main()
