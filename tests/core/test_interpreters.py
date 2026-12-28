"""Which Python a lane ran under, in its receipt and summary, and what a flaky verdict makes of two (vocaro/queuekeeper#700)."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, interpreters, parallel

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


if __name__ == "__main__":
    unittest.main()
