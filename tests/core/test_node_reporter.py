"""The reporter for Node's own test runner that Queuekeeper ships (node_test_reporter.mjs): that a lane is given it, and,
where this Mac has a Node that can run it, that its record says what Node ran and that losing tests is noticed."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, lane_record, lane_results, parallel, remote
from queuekeeper.waiting import stretched

ROOT = Path(__file__).resolve().parents[2]
# The lane the user guide gives ("A Node test lane").
COMMAND = ["sh", "-c", 'exec node --test --test-reporter=spec --test-reporter-destination=stdout '
           '--test-reporter="$QUEUEKEEPER_NODE_REPORTER" --test-reporter-destination=stderr "$@"', "node-tests"]
# The first Node whose runner reports a summary of the whole run (test:summary).
OLDEST = (22, 10)
IMPORT = "import test, { suite, describe, it } from 'node:test';\n"
# Totals in the words of Node's spec and TAP reporters, unittest, pytest and cargo test.
SAMPLES = ("ℹ tests 99", "ℹ pass 99", "# tests 98", "Ran 50 tests in 0.1s", "OK", "===== 40 passed in 0.10s =====",
           "test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s")


def node_missing():
    """Why the tests that run Node are skipped here, or None."""
    if shutil.which("node") is None: return "Node is not installed, and Queuekeeper does not need it"
    said = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=stretched(60)).stdout
    version = re.match(r"v(\d+)\.(\d+)", said)
    if version and tuple(map(int, version.groups())) >= OLDEST: return None
    return f"Node {said.strip() or 'of an unknown version'} is older than {'.'.join(map(str, OLDEST))}"


MISSING = node_missing()


class Shipped(unittest.TestCase):
    """What needs no Node."""

    def test_a_lane_is_given_the_reporter_of_the_queuekeeper_that_runs_it(self):
        with tempfile.TemporaryDirectory() as folder:
            given = parallel.results_environment(folder, base={"QUEUEKEEPER_NODE_REPORTER": "file:///another"})
        self.assertEqual(Path.from_uri(given["QUEUEKEEPER_NODE_REPORTER"]), parallel.NODE_REPORTER)
        self.assertEqual(parallel.NODE_REPORTER, Path(parallel.__file__).resolve().parent / "node_test_reporter.mjs")
        self.assertTrue(parallel.NODE_REPORTER.is_file())

    def test_an_installed_package_holds_the_reporter(self):
        packaged = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]
        self.assertIn(parallel.NODE_REPORTER.name, packaged["queuekeeper"])

    def test_the_reporter_writes_the_record_this_queuekeeper_reads(self):
        source = parallel.NODE_REPORTER.read_text()
        for words in (f"schema: '{lane_record.SCHEMA}', schemaVersion: {lane_record.VERSION},",
                      f"'{lane_record.FOLDER}'", lane_record.RESULTS_VARIABLE, lane_record.RUN_VARIABLE):
            self.assertIn(words, source)


@unittest.skipIf(MISSING, MISSING)
class Node(unittest.TestCase):
    """node --test, run as the guide's lane runs it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "a project"
        self.root.mkdir()
        self.results = self.root.parent / "results"

    def start(self, *arguments, **files):
        """The lane's command, started on test files NAME.test.mjs."""
        for name, body in files.items(): (self.root / f"{name}.test.mjs").write_text(IMPORT + body)
        self.environment = parallel.results_environment(self.results, base={
            name: value for name, value in os.environ.items() if name not in ("NODE_OPTIONS", "NODE_TEST_CONTEXT")})
        process = subprocess.Popen([*COMMAND, *arguments], cwd=self.root, env=self.environment, text=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def run_node(self, *arguments, **files):
        """(the command's status, its log, its one record)."""
        process = self.start(*arguments, **files)
        log, _ = process.communicate(timeout=stretched(120))
        records, problems = lane_record.read(self.results)
        self.assertEqual(problems, [])
        self.assertEqual([record["run"] for record in records], [self.environment[lane_record.RUN_VARIABLE]], log)
        return process.returncode, log, records[0]

    def judged(self, status, log):
        """qk run's status for the lane, without what judge prints: the gate that runs this reads its own log."""
        with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            return cli.judge({}, status, log, results=self.results)[0]

    def assert_counts(self, record, log, **expected):
        """The record's counts, which are also the totals Node printed last."""
        self.assertTrue(record["complete"])
        self.assertEqual(record["counts"], {"passed": 0, "failed": 0, "skipped": 0, "unmeasured": 0, **expected}, log)
        said = {word: int(count) for word, count in re.findall(r"^ℹ (\w+) (\d+)$", log, re.M)}
        self.assertEqual(said["tests"], sum(record["counts"].values()))
        self.assertEqual((said["pass"], said["fail"] + said["cancelled"], said["skipped"] + said["todo"]),
                         tuple(record["counts"][outcome] for outcome in ("passed", "failed", "skipped")))

    def test_nested_tests_of_several_files_count_as_node_counts_them_and_failures_are_named(self):
        status, log, record = self.run_node(a="""
suite('s', () => { it('a', () => {}); describe('inner', () => { it('b', () => {}); it('same', () => { throw Error(); }); }); });
test('parent', async t => { await t.test('kid', () => {}); await t.test('bad', () => { throw Error(); }); });
""", b="suite('t', () => { it('same', () => {}); });")
        self.assertEqual(status, 1)
        self.assert_counts(record, log, passed=4, failed=3)
        self.assertEqual([(failure["name"], failure["location"]) for failure in record["failures"]],
                         [("s > inner > same", "a.test.mjs:3"), ("parent > bad", "a.test.mjs:4"),
                          ("parent", "a.test.mjs:4")])
        self.assertEqual(lane_record.measure(log, self.results).counted, (7, 0))
        self.assertEqual(self.judged(status, log), 1)

    def test_skipped_and_todo_tests_count_as_skipped_even_when_a_todo_fails(self):
        status, log, record = self.run_node(a="""
test('runs', () => {}); test('skip', { skip: true }, () => {}); test('later', t => { t.skip('why'); });
test.todo('todo'); test('failing todo', { todo: 'soon' }, () => { throw Error(); });
""")
        self.assertEqual(status, 0)
        self.assert_counts(record, log, passed=1, skipped=4)
        self.assertEqual(record["failures"], [])
        self.assertEqual(self.judged(status, log), 0)

    def test_a_file_that_crashes_counts_a_failure(self):
        status, log, record = self.run_node(a="test('a', () => {});\nthrow Error('crash');", b="test('b', () => {});")
        self.assertEqual(status, 1)
        self.assertGreaterEqual(record["counts"]["failed"], 1)
        self.assertEqual(len(record["failures"]), record["counts"]["failed"])
        self.assertEqual(self.judged(status, log), 1)

    def test_what_a_test_prints_counts_nothing(self):
        status, log, record = self.run_node(a=f"test('a', () => {{ console.log({json.dumps('\n'.join(SAMPLES))}); }});")
        self.assertTrue(all(line in log for line in SAMPLES))
        self.assertEqual(record["counts"], {"passed": 1, "failed": 0, "skipped": 0, "unmeasured": 0})
        self.assertEqual(lane_record.measure(log, self.results).counted, (1, 0))

    def test_no_tests_at_all_fails_the_lane(self):
        _, log, record = self.run_node()
        self.assert_counts(record, log)
        # Node exits 0 here, which must not pass.
        with self.assertRaisesRegex(ValueError, "observed 0"): self.judged(0, log)

    def test_a_run_that_is_killed_partway_does_not_pass(self):
        for name in ("SIGKILL", "SIGTERM", "SIGINT"):
            with self.subTest(name):
                shutil.rmtree(self.results, ignore_errors=True)
                (self.root / "started").unlink(missing_ok=True)
                process = self.start(a="import { writeFileSync } from 'node:fs';\ntest('a', () => {});\n"
                                       "test('b', async () => { writeFileSync('started', ''); await new Promise(done => "
                                       "setTimeout(done, 20000)); });")
                until = time.monotonic() + stretched(60)
                while not (self.root / "started").exists() and time.monotonic() < until: time.sleep(0.05)
                process.send_signal(getattr(signal, name))
                log, _ = process.communicate(timeout=stretched(120))
                self.assertNotEqual(process.returncode, 0)
                # A script around it that hides its status does not make it pass.
                self.assertEqual(self.judged(0, log), lane_results.UNMEASURED)

    def test_each_run_in_one_lane_counts(self):
        self.run_node(a="test('a', () => {}); test('b', () => {});")
        first = lane_record.measure("", self.results).counted
        with patch.object(lane_record, "run_token", return_value=self.environment[lane_record.RUN_VARIABLE]):
            log, _ = self.start().communicate(timeout=stretched(120))
        self.assertEqual((first, lane_record.measure(log, self.results).counted), ((2, 0), (4, 0)))


@unittest.skipIf(MISSING, MISSING)
class FewerTests(unittest.TestCase):
    """A project with the guide's lane, run by qk run at one commit and then another."""

    def test_a_change_with_fewer_node_tests_than_main_fails(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve() / "project"
        root.mkdir()

        def git(*arguments):
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            *arguments], check=True, capture_output=True)

        identity = cli.source_identity

        def clean(directory, *arguments, **options):
            # A run is kept by commit only when Queuekeeper's own checkout has no changes, which one being edited has.
            found = identity(directory, *arguments, **options)
            return found if Path(directory).resolve() == root else {**found, "workingChangesSHA256": remote.CLEAN}

        def run(tests, *checkout):
            """qk run of the lane at a new commit with these tests, whose bodies are passing."""
            if checkout: git("checkout", "-q", *checkout)
            (root / "some.test.mjs").write_text(IMPORT + "".join(f"test('{name}', () => {{}});\n" for name in tests))
            git("add", "-A")
            git("commit", "-q", "--allow-empty", "-m", "Change the tests")
            stream = StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream), \
                    patch.object(cli, "refresh_policy", return_value="policy"), \
                    patch.object(cli, "source_identity", side_effect=clean):
                status = cli.main(["--project", str(root), "run", "--here", "unit"])
            return status, stream.getvalue()

        git("init", "-q", "-b", "main")
        (root / ".gitignore").write_text(".build/\n")
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                           "lanes": {"unit": {"command": COMMAND}}}))
        status, said = run(("a", "b", "c"))
        self.assertEqual(status, 0, said)
        self.assertIn("tests: 3 passed, 0 failed, 0 skipped, 0 unmeasured", said)
        status, said = run(("a", "b"), "-b", "change")
        self.assertEqual(status, 2, said)
        self.assertIn("unit executed 2 tests, 1 fewer than the 3", said)


if __name__ == "__main__":
    unittest.main()
