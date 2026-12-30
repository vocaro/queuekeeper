import concurrent.futures
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch
SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import cli, lane_results, lane_timing, merge_queue, parallel, plugin_approval, processes, resources
from queuekeeper.parallel import SPLITS
import host_isolation
from host_isolation import stretched

ENG = Path(__file__).resolve().parents[2] / "scripts/qk"

# Waits until the file named by its second argument exists, writing the first: two such commands
# end only when both run at once. The third argument bounds the wait in seconds.
RENDEZVOUS = textwrap.dedent("""
    import pathlib, sys, time
    mine, theirs, limit = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), float(sys.argv[3])
    mine.touch()
    deadline = time.monotonic() + limit
    while not theirs.exists():
        if time.monotonic() > deadline: sys.exit(f"{theirs.name} never appeared")
        time.sleep(0.05)
    print("Ran 1 test")
""")


def is_open(fd):
    try: os.fstat(fd)
    except OSError: return False
    return True


def module(name, body):
    return name, textwrap.dedent("""
        import os, pathlib, sys, time, unittest
        HERE = pathlib.Path(__file__).resolve().parent
    """) + textwrap.dedent(body)


# A unittest module that meets another at a rendezvous, as RENDEZVOUS does.
def meeting(mine, theirs, group=None):
    return textwrap.dedent(f"""
        {f'serial_group = "{group}"' if group else ''}
        class Meet(unittest.TestCase):
            def test_meet(self):
                (HERE / "{mine}.pid").write_text(str(os.getpid()))
                (HERE / "{mine}").touch()
                deadline = time.monotonic() + float(os.environ["MEET_LIMIT"])
                while not (HERE / "{theirs}").exists():
                    if time.monotonic() > deadline: self.fail("{theirs} never appeared")
                    time.sleep(0.05)
    """)


class SkipArtifactTests(unittest.TestCase):
    def test_the_group_artifact_size_limit_leaves_no_partial_file(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(parallel, "SKIP_ARTIFACT_BYTES", 1), \
                contextlib.redirect_stderr(StringIO()) as error:
            self.assertIsNone(parallel.keep_skip_evidence(Path(folder), {"tests": {"reported": 1}}))
            self.assertEqual(list(Path(folder).iterdir()), [])
            self.assertIn("exceeds the artifact size limit", error.getvalue())


class UnittestRunnerTests(unittest.TestCase):
    def suite(self, *modules):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for name, source in modules:
            (root / f"{name}.py").write_text(source)
        return root

    def run_suite(self, root, *arguments, limit=None, cwd=None, **variables):
        # A meeting's limit stretches by load where the modules should meet; a negative control's 1 s stays
        # fixed, since load only makes a module that cannot meet the other fail surer.
        limit = stretched(60) if limit is None else limit
        # In the suite's own directory by default, where a failing run's kept output goes with the suite.
        finished = subprocess.run([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(root), *arguments],
                                  capture_output=True, text=True, cwd=root if cwd is None else cwd,
                                  env={"MEET_LIMIT": str(limit), "PATH": "/usr/bin:/bin", **variables})
        # Standard error first: queuekeeper's line about a toolkit copy behind origin/main is not what a run prints last.
        return finished.returncode, finished.stderr + finished.stdout

    def test_the_run_keeps_its_bytecode_in_a_cache_of_its_own_whatever_the_environment_says_and_deletes_it(self):
        # What each test process, and a Python it starts from a copy, says of its cache.
        source = """
            import json, subprocess
            class Cache(unittest.TestCase):
                def test_cache(self):
                    copy = HERE / "copy"
                    copy.mkdir(exist_ok=True)
                    (copy / "copied.py").write_text("")
                    subprocess.run([sys.executable, "-c", "import copied"], cwd=copy, check=True)
                    prefix = pathlib.Path(sys.pycache_prefix)
                    kept = [str(path) for path in prefix.rglob("copied.*.pyc")]
                    (HERE / f"{pathlib.Path(__file__).stem}.json").write_text(
                        json.dumps([str(prefix), sys.dont_write_bytecode, len(kept)]))
        """
        for variables in ({}, {"PYTHONDONTWRITEBYTECODE": "1"}, {"PYTHONPYCACHEPREFIX": "outlasting"}):
            with self.subTest(variables=variables):
                root = self.suite(module("test_one", source), module("test_two", source))
                outlasting = root / "outlasting"
                variables = {name: str(outlasting) if value == "outlasting" else value for name, value in variables.items()}
                status, output = self.run_suite(root, **variables)
                self.assertEqual(status, 0, output)
                one, two = (json.loads((root / f"{name}.json").read_text()) for name in ("test_one", "test_two"))
                self.assertEqual(one, two)      # one cache for all the run's processes
                self.assertEqual(one[1:], [False, 1])
                self.assertFalse(Path(one[0]).exists())
                self.assertEqual(list(outlasting.rglob("copied.*")), [])
                self.assertFalse((root / "copy/__pycache__").exists())

    def version_suite(self, root):
        (root / ".gitignore").write_text(".build/\n__pycache__/\nignored/\n")

        def git(*words):
            subprocess.run(["git", "-C", str(root), *words], check=True, capture_output=True)

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Example", "-c", "user.email=example@example.invalid", "commit", "-qm", "Suite")

    def test_checkout_check_fails_a_passing_suite_and_names_discovery_and_test_writes(self):
        root = self.suite(module("test_changes", """
            (HERE / "added during discovery").touch()
            class Changes(unittest.TestCase):
                def test_write(self):
                    (HERE / "NOTICE").write_text("changed again")
                    (HERE / "untracked folder" / "new file").touch()
        """))
        (root / "NOTICE").write_text("original")
        self.version_suite(root)
        (root / "NOTICE").write_text("changed before tests")
        (root / "untracked folder").mkdir()
        (root / "untracked folder" / "old file").touch()
        output_map = root / "function-map.json"

        status, output = self.run_suite(root, "--check-clean", "--record-map", str(output_map))

        self.assertEqual(status, 1, output)
        self.assertIn("== test_changes: OK (1 tests", output)
        self.assertIn("FAILED: checkout cleanliness", output)
        for name in ("NOTICE", "added during discovery", "untracked folder/new file"):
            self.assertIn(f"    {name!r}\n", output)
        self.assertNotIn("old file", output)
        self.assertEqual((root / "NOTICE").read_text(), "changed again")
        self.assertTrue((root / "untracked folder" / "new file").exists())
        self.assertFalse(output_map.exists())
        self.assertEqual(merge_queue.failed_tests(output), (None, "qk unittest's checkout check failed"))

    def test_checkout_check_accepts_existing_edits_and_ignored_outputs(self):
        root = self.suite(module("test_ignored", """
            class Build(unittest.TestCase):
                def test_build(self):
                    ignored = HERE / "ignored"
                    ignored.mkdir()
                    (ignored / "artifact").touch()
        """))
        (root / "NOTICE").write_text("original")
        self.version_suite(root)
        (root / "NOTICE").write_text("work in progress")
        (root / "untracked work").touch()

        status, output = self.run_suite(root, "--check-clean")

        self.assertEqual(status, 0, output)
        self.assertIn("== test_ignored: OK (1 tests", output)
        self.assertEqual((root / "NOTICE").read_text(), "work in progress")
        self.assertTrue((root / "untracked work").exists())
        self.assertTrue((root / "ignored" / "artifact").exists())

    def test_checkout_check_fails_discovery_writes_even_when_no_test_was_selected(self):
        root = self.suite(module("test_changes", """
            (HERE / "discovery artifact").touch()
            class Changes(unittest.TestCase):
                def test_did_not_run(self):
                    self.fail("not selected")
        """))
        self.version_suite(root)

        status, output = self.run_suite(root, "--check-clean", "test_changes.missing")

        self.assertEqual(status, 1, output)
        self.assertIn("no test discovered", output)
        self.assertIn("    'discovery artifact'", output)
        self.assertNotIn("== test_changes:", output)

    def test_modules_run_side_by_side_and_one_job_runs_them_one_after_another(self):
        root = self.suite(module("test_left", meeting("left", "right")), module("test_right", meeting("right", "left")))
        status, output = self.run_suite(root, "-j", "2")
        self.assertEqual(status, 0, output)
        self.assertNotEqual((root / "left.pid").read_text(), (root / "right.pid").read_text())
        self.assertIn("queuekeeper unittest: 2 tests (0 skipped) in 2 processes, 2 at a time", output)
        # The negative control: one at a time, neither module can meet the other.
        for marker in ("left", "right", "left.pid", "right.pid"): (root / marker).unlink()
        status, output = self.run_suite(root, "-j", "1", limit=1)
        self.assertEqual(status, 1, output)
        self.assertIn("right never appeared", output)

    def test_a_test_process_has_sigint_and_sigquit_at_their_defaults_though_its_runner_ignores_them(self):
        # A background job's shell ignores both, and a test that stops its child by SIGINT inherited that through
        # qk unittest (historical issue 47); the owner chose to reset them in the test processes alone (#385).
        root = self.suite(module("test_dispositions", """
            import signal, subprocess
            NAMES = {signal.SIG_IGN: "ignored", signal.SIG_DFL: "default", signal.default_int_handler: "python"}
            PROBE = ("import signal; print(' '.join('ignored' if signal.getsignal(n) == signal.SIG_IGN else 'not'"
                     " for n in (signal.SIGINT, signal.SIGQUIT)))")
            class D(unittest.TestCase):
                def test_record(self):
                    child = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True).stdout.split()
                    mine = [NAMES.get(signal.getsignal(n), "other") for n in (signal.SIGINT, signal.SIGQUIT)]
                    (HERE / "dispositions").write_text(" ".join(mine + child))
        """))
        def ignoring():
            for number in (signal.SIGINT, signal.SIGQUIT): signal.signal(number, signal.SIG_IGN)
        environment = {"PATH": "/usr/bin:/bin"}
        finished = subprocess.run([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(root)], capture_output=True,
                                  text=True, cwd=root, env=environment, preexec_fn=ignoring)
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout)
        # The test process has Python's own SIGINT handler and the default SIGQUIT, and its children both defaults.
        self.assertEqual((root / "dispositions").read_text().split(), ["python", "default", "not", "not"])
        # The negative control: run by unittest itself from the same runner, the test inherits both ignores.
        finished = subprocess.run([sys.executable, "-m", "unittest", "test_dispositions"], capture_output=True,
                                  text=True, cwd=root, env=environment, preexec_fn=ignoring)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual((root / "dispositions").read_text().split(), ["ignored", "ignored", "ignored", "ignored"])

    def test_a_suite_with_host_isolation_runs_no_module_that_skips_it(self):
        # The merge queue's full suite found a new module without the import (#209's capture_approvals); qk unittest,
        # which a change's own modules run under, now refuses it before discovery imports anything.
        passing = "import unittest\nclass P(unittest.TestCase):\n    def test_p(self): pass\n"
        root = self.suite(("host_isolation", ""), ("test_isolated", "import host_isolation\n" + passing),
                          ("test_forgot", passing))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("test_forgot.py must import host_isolation at its top level", output)
        self.assertIn("nothing ran", output)
        self.assertNotIn("==", output)
        status, output = self.run_suite(root, "-p", "test_isolated.py", "-p", "test_forgot.py")
        self.assertEqual(status, 1, output)
        self.assertIn("test_forgot.py must import host_isolation", output)
        # Controls: selecting only isolated modules runs, and a suite without host_isolation.py is not checked.
        status, output = self.run_suite(root, "-p", "test_isolated.py", cwd=root)
        self.assertEqual(status, 0, output)
        for name in ("host_isolation.py", "test_isolated.py"): (root / name).unlink()
        status, output = self.run_suite(root)
        self.assertEqual(status, 0, output)
        self.assertIn("== test_forgot: OK (1 tests", output)

    def test_a_module_that_does_not_parse_refuses_the_run_with_a_line_not_a_traceback(self):
        # A gate it ended with a traceback printed no summary and no refusal line, and bisected blind (#290).
        passing = "import unittest\nimport host_isolation\nclass P(unittest.TestCase):\n    def test_p(self): pass\n"
        root = self.suite(("host_isolation", ""), ("test_isolated", passing), ("test_broken", "def (:\n"),
                          ("test_forgot", "import unittest\n"))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("queuekeeper unittest: test_broken.py does not parse (invalid syntax, line 1); nothing ran", output)
        self.assertIn("queuekeeper unittest: test_forgot.py must import host_isolation", output)
        self.assertNotIn("test_broken.py, ", output)
        self.assertNotIn("Traceback", output)
        self.assertNotIn("==", output)
        # The control: without it, the rest runs.
        for name in ("test_broken.py", "test_forgot.py"): (root / name).unlink()
        status, output = self.run_suite(root)
        self.assertEqual(status, 0, output)

    def test_a_process_past_its_timeout_is_stopped_and_leaves_the_run_unmeasured(self):
        # Stretched by load: the quick module and the failing one run under the same limit as the hung one, which
        # sleeps twelve times as long, so it is still stopped.
        limit = round(stretched(5))
        modules = (module("test_hung", f"class H(unittest.TestCase):\n    def test_hung(self): time.sleep({12 * limit})\n"),
                   module("test_quick", "class Q(unittest.TestCase):\n    def test_quick(self): pass\n"))
        root = self.suite(*modules)
        # A failure beside it still fails the run. Both runs wait out the hung module's limit, so they run at once.
        failing = self.suite(*modules, ("test_fail", "import unittest\nclass F(unittest.TestCase):\n"
                                                     "    def test_f(self): self.fail('planted')\n"))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            alone, beside = [pool.submit(self.run_suite, suite, "--timeout", str(limit)) for suite in (root, failing)]
            (status, output), failed = alone.result(), beside.result()
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertIn(f"== test_hung: timed out after {limit}s (0 tests", output)
        self.assertIn("== test_quick: OK (1 tests", output)
        self.assertIn(f"UNMEASURED: test_hung (timed out after {limit}s)", output)
        # After the summary, with no failure, no reasons and no kept output: only what did not finish, and the command
        # that runs it alone (vocaro/queuekeeper#37). Checked on this run, since another would wait out the limit again.
        after = self.after_summary(output)
        self.assertRegex(after[0], r"^Not reached or not finished, 1 of 2 tests in 1 modules \(timed out\); "
                                   r"the whole list is in .*/unreached\.txt:$")
        self.assertEqual(after[1:], ["    test_hung: all 1 tests",
                                     f"Run only these: python3 {os.path.relpath(ENG, root.resolve())} unittest -s {root} test_hung"])
        listing = Path(after[0].split("the whole list is in ", 1)[1][:-1])
        self.assertTrue(listing.is_relative_to((root / parallel.UNREACHED_RUNS).resolve()), listing)
        self.assertIn("    test_hung.H.test_hung", listing.read_text())
        self.assertFalse((root / parallel.FAILED_RUNS).exists())
        status, output = failed
        self.assertEqual(status, 1, output)
        self.assertRegex(output, r"FAILED: test_fail .*; UNMEASURED: test_hung")
        self.assertEqual(self.run_suite(root, "--timeout", "0")[0], 2)

    def test_a_serial_group_runs_its_modules_in_one_process(self):
        root = self.suite(module("test_left", meeting("left", "right", group="shared")),
                          module("test_right", meeting("right", "left", group="shared")),
                          module("test_alone", "class Alone(unittest.TestCase):\n    def test_alone(self): pass\n"))
        status, output = self.run_suite(root, "-j", "3", limit=1)
        # The group's modules never run at once, so the first cannot meet the second.
        self.assertEqual(status, 1, output)
        self.assertIn("== group:shared: FAILED (failures=1) (2 tests", output)
        self.assertIn("== test_alone: OK (1 tests", output)
        self.assertEqual((root / "left.pid").read_text(), (root / "right.pid").read_text())

    def test_each_test_counts_once_and_failures_and_import_errors_fail_the_run(self):
        root = self.suite(
            module("test_pass", "class P(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"),
            module("test_fail", "class F(unittest.TestCase):\n    def test_a(self): self.fail('planted')\n"),
            module("test_broken", "import a_module_that_does_not_exist\n"))
        status, output = self.run_suite(root, "-v")
        self.assertEqual(status, 1, output)
        self.assertIn("FAILED: test_broken (FAILED (errors=1), status 1), test_fail (FAILED (failures=1), status 1)", output)
        self.assertIn("No module named 'a_module_that_does_not_exist'", output)
        # The runner's own summary is not a "Ran N tests" line, so a lane counts each test once.
        self.assertEqual(lane_results.executed_tests(output), 4)

    def test_a_passing_suite_reports_its_unmeasured_skips_and_its_count(self):
        root = self.suite(module("test_mixed", """
            class M(unittest.TestCase):
                def test_measured(self): pass
                def test_busy(self): self.skipTest("Unmeasured: the host was busy")
        """))
        status, output = self.run_suite(root, "-v")
        self.assertEqual(status, 0, output)
        # The skipped test ran nothing, so only the measured one counts.
        self.assertEqual((lane_results.executed_tests(output), lane_results.skipped_tests(output)), (1, 1))
        self.assertIn("queuekeeper unittest: 2 tests (1 skipped) in 1 processes", output)
        self.assertEqual(len(lane_results.unmeasured_tests(output)), 1, output)

    def after_summary(self, output):
        """The lines qk unittest prints after its summary, which comes once, without those that mark what tests printed
        (lane_results.marked)."""
        lines = [line for line in output.splitlines() if not line.startswith(lane_results.PRINTED)]
        summaries = [number for number, line in enumerate(lines) if line.startswith("queuekeeper unittest: ")]
        self.assertEqual(len(summaries), 1, output)
        return lines[summaries[0] + 1:]

    def test_the_last_lines_of_a_failed_run_say_why_each_test_failed_and_where_the_whole_output_is(self):
        root = self.suite(
            module("test_pass", "class P(unittest.TestCase):\n    def test_a(self): pass\n"),
            module("test_fail", """
                class F(unittest.TestCase):
                    def test_planted(self): self.fail('the planted reason')
                    def test_chained(self):
                        try: raise KeyError('first')
                        except KeyError as error: raise ValueError('the last of the chain') from error
                    def test_lines(self): self.fail('its first line\\nits second line')
                    def test_cases(self):
                        for case in (1, 2):
                            with self.subTest(case=case): self.assertEqual(case, 0)
            """),
            module("test_broken", "import a_module_that_does_not_exist\n"),
            module("test_dies", """
                class D(unittest.TestCase):
                    def test_dies(self):
                        print("the last it said", flush=True)
                        os._exit(7)
            """))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        after = self.after_summary(output)
        self.assertRegex(after[0], r"^Why each failed, the first line of each reason; the whole output is in .*\.log:$")
        self.assertEqual(sorted(after[1:]), sorted([
            "    test_broken: ModuleNotFoundError: No module named 'a_module_that_does_not_exist'",
            "    test_dies: its output ends: the last it said",
            "    test_fail.F.test_cases (case=1): AssertionError: 1 != 0",
            "    test_fail.F.test_cases (case=2): AssertionError: 2 != 0",
            "    test_fail.F.test_chained: ValueError: the last of the chain",
            "    test_fail.F.test_lines: AssertionError: its first line",
            "    test_fail.F.test_planted: AssertionError: the planted reason"]))
        # The rest can be read afterwards, in a record the kept-failure rule prunes.
        log = Path(after[0].split("the whole output is in ", 1)[1][:-1])
        self.assertTrue(log.is_relative_to((root / parallel.FAILED_RUNS).resolve()), log)
        saved = log.read_text()
        self.assertIn("its second line", saved)
        self.assertIn("queuekeeper unittest: ", saved)
        self.assertIn("Failed: test_fail.F.test_planted", (log.parent / "failures.txt").read_text())

    def test_a_passing_run_adds_nothing_after_its_summary_and_keeps_nothing(self):
        root = self.suite(module("test_pass", "class P(unittest.TestCase):\n    def test_a(self): pass\n"))
        status, output = self.run_suite(root)
        self.assertEqual(status, 0, output)
        self.assertEqual(self.after_summary(output), [])
        # No failure record and no list of tests not reached; only the progress folder every run keeps (#22).
        self.assertEqual([path.name for path in (root / ".build/queuekeeper").iterdir()], ["runs"])

    def stopped_run(self, root, *arguments, also_the_process=False):
        """qk unittest on root, with its results in root/results as a lane's are, stopped by SIGTERM once the test that
        writes hung.pid has started, as supervise stops a lane's command at its timeout: (status, output, the hung
        test's PID). also_the_process sends the hung test's process SIGTERM too, as supervise does each process it
        observed."""
        environment = {"PATH": "/usr/bin:/bin", "HANG": "1", parallel.RESULTS_VARIABLE: str(root / "results")}
        with tempfile.TemporaryFile("w+") as output:
            runner = subprocess.Popen([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(root), *arguments],
                                      cwd=root, stdout=output, stderr=subprocess.STDOUT, env=environment,
                                      start_new_session=True)
            self.addCleanup(lambda: runner.poll() is None and runner.kill())
            deadline = time.monotonic() + stretched(60)
            while not (root / "hung.pid").exists() or not (root / "hung.pid").read_text():
                self.assertLess(time.monotonic(), deadline, "the hung test never started")
                self.assertIsNone(runner.poll(), "qk unittest ended before the hung test started")
                time.sleep(0.05)
            hung = int((root / "hung.pid").read_text())
            os.killpg(runner.pid, signal.SIGTERM)
            if also_the_process:
                with contextlib.suppress(ProcessLookupError): os.kill(hung, signal.SIGTERM)
            # supervise's KILL_AFTER bounds the stop: SIGKILL would follow it.
            status = runner.wait(timeout=processes.KILL_AFTER)
            output.seek(0)
            return status, output.read(), hung

    def test_a_run_stopped_by_sigterm_names_what_it_did_not_reach_and_how_to_run_only_that(self):
        """A gate stopped at its timeout said only its counts, and its log stopped mid-run as if it had crashed
        (vocaro/queuekeeper#37). The stop now ends each process, and then the run with its summary, what it did not
        finish by module and the command that runs those tests alone, before it ends by the signal."""
        hangs = """
            class A2(unittest.TestCase):
                def test_hang(self):
                    if os.environ.get("HANG"):
                        (HERE / "hung.pid").write_text(str(os.getpid()))
                        time.sleep(600)
        """
        for also_the_process in (False, True):
            with self.subTest(also_the_process=also_the_process):
                root = self.suite(
                    module("test_a", "class A1(unittest.TestCase):\n    def test_quick(self): pass\n" + textwrap.dedent(hangs)),
                    module("test_b", "class B1(unittest.TestCase):\n    def test_one(self): pass\n"
                                     "class B2(unittest.TestCase):\n    def test_two(self): pass\n    def test_three(self): pass\n"))
                status, output, hung = self.stopped_run(root, "-j", "1", "--split", "class",
                                                        also_the_process=also_the_process)
                self.assertEqual(status, -signal.SIGTERM, output)
                # The test's process ended with the run, which waited for it.
                with self.assertRaises(ProcessLookupError): os.kill(hung, 0)
                self.assertIn("== test_a.A1: OK (1 tests", output)
                self.assertIn("== test_a.A2: stopped by SIGTERM (0 tests", output)
                # A process the pool started in the moment before this process saw the stop is stopped too.
                self.assertNotRegex(output, r"== test_b\S*: (?!stopped by SIGTERM)")
                self.assertRegex(output, r"queuekeeper unittest: 1 tests \(0 skipped\) in [23] processes, 1 at a time, ")
                self.assertTrue(output.splitlines()[[number for number, line in enumerate(output.splitlines())
                                                     if line.startswith("queuekeeper unittest: ")][0]].endswith(
                    ": UNMEASURED: 3 of 4 processes not run or not finished (stopped by SIGTERM)"), output)
                results = root / "results/unittest"
                self.assertEqual(self.after_summary(output), [
                    f"Not reached or not finished, 4 of 5 tests in 2 modules (stopped by SIGTERM); "
                    f"the whole list is in {results / parallel.UNREACHED_FILE}:",
                    "    test_a: 1 of 2 tests, in A2",
                    "    test_b: all 3 tests",
                    f"Run only these: python3 {os.path.relpath(ENG, root.resolve())} unittest -s {root} test_a.A2 test_b"])
                record = json.loads((results / parallel.UNREACHED_RECORD).read_text())
                self.assertEqual(record["names"], ["test_a.A2", "test_b"])
                self.assertEqual(record["tests"], ["test_a.A2.test_hang", "test_b.B1.test_one", "test_b.B2.test_three",
                                                   "test_b.B2.test_two"])
                self.assertIn("test_b: 3 of 3 tests\n    test_b.B1.test_one\n", (results / parallel.UNREACHED_FILE).read_text())
                # The names run exactly what was not finished, and nothing that was.
                status, output = self.run_suite(root, *record["names"])
                self.assertEqual(status, 0, output)
                self.assertIn("queuekeeper unittest: 4 tests (0 skipped) in 2 processes", output)
                self.assertNotIn("test_a.A1", output)

    def test_a_selection_carries_into_the_command_that_runs_what_was_not_reached(self):
        root = self.suite(module("test_hung", """
            class H(unittest.TestCase):
                def test_hang(self):
                    (HERE / "hung.pid").write_text(str(os.getpid()))
                    time.sleep(600)
                def test_left_out(self): pass
            class Later(unittest.TestCase):
                def test_hang_later(self): pass
        """))
        status, output, _hung = self.stopped_run(root, "-j", "1", "--split", "test", "-k", "hang")
        self.assertEqual(status, -signal.SIGTERM, output)
        # Every selected test was unreached, so the module names them, and -k keeps test_left_out out.
        self.assertEqual(self.after_summary(output)[-1],
                         f"Run only these: python3 {os.path.relpath(ENG, root.resolve())} unittest -s {root} -k hang test_hung")
        status, output = self.run_suite(root, "-k", "hang", "test_hung.Later")
        self.assertEqual(status, 0, output)

    def test_the_reasons_after_the_summary_are_bounded_and_say_what_was_cut(self):
        count, width = parallel.REASONS_SHOWN + 5, parallel.REASON_WIDTH
        methods = "".join(f"    def test_{number:02}(self): self.fail('words ' * 1000)\n" for number in range(count))
        root = self.suite(("test_many", f"import unittest\nclass M(unittest.TestCase):\n{methods}"))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        after = self.after_summary(output)
        self.assertEqual(len(after), 2 + parallel.REASONS_SHOWN, output)
        for line in after[1:-1]:
            self.assertLess(len(line), 2 * width, line)
            self.assertRegex(line, r"AssertionError: words words.* \[cut: \d+ more characters\]$")
        self.assertEqual(after[-1], f"    [cut: 5 more failures of {count}; the whole output has them]")
        # The control: as many failures as are shown, each within its width, are shown whole.
        self.assertEqual(parallel.clipped("a b", 3), "a b")
        reasons = [(f"test_{number}", "why") for number in range(parallel.REASONS_SHOWN)]
        self.assertEqual(len(parallel.reason_lines(reasons, "kept")), 1 + parallel.REASONS_SHOWN)
        self.assertNotIn("[cut", "".join(parallel.reason_lines(reasons, "kept")))

    def test_a_cut_reason_ends_at_a_word_so_no_path_is_shortened_into_another(self):
        # Cut at the width, this reason would end in src/longer/name.py, a path the queue could blame a change for.
        path, width = "src/longer/name.pyi", parallel.REASON_WIDTH
        text = "x" * (width - len(path)) + " " + path + " the rest"
        self.assertTrue(merge_queue.named_in("src/longer/name.py", text[:width] + " [cut]"))
        cut = parallel.clipped(text, width)
        self.assertFalse(merge_queue.named_in("src/longer/name.py", cut), cut)
        self.assertIn("[cut: ", cut)
        self.assertEqual(parallel.clipped("x" * (width + 1), width), f"[cut: {width + 1} more characters]")

    def test_a_failure_message_that_quotes_another_runs_failures_gives_one_reason(self):
        quoted = "\n" + "=" * 70 + "\nFAIL: test_inner (test_other.O.test_inner)\n" + "-" * 70 + "\nAssertionError: inner"
        root = self.suite(module("test_outer", f"""
            class O(unittest.TestCase):
                def test_outer(self): self.assertEqual(1, 2, {quoted!r})
        """))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("AssertionError: inner", output)
        self.assertEqual(self.after_summary(output)[1:], ["    test_outer.O.test_outer: AssertionError: 1 != 2 : "])
        # The control: with no test of the process named, as a load_tests module's, each failure read is kept.
        self.assertEqual(len(parallel.failure_reasons(output, ["test_elsewhere"])), 2)

    def test_a_failure_message_that_quotes_an_ok_line_does_not_name_the_process_ok(self):
        # A failure message that quotes another run's output can hold its OK line, before the process's own (#242).
        root = self.suite(module("test_quotes", """
            class Q(unittest.TestCase):
                def test_quotes(self): self.fail("inner run said:\\nOK\\n")
        """))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("\nOK\n", output)
        self.assertRegex(output, r"(?m)^== test_quotes: FAILED \(failures=1\) ")
        self.assertIn(": FAILED: test_quotes (FAILED (failures=1), status 1)", output)
        self.assertEqual(parallel.own_result("OK\nRan 1 test in 0s\n\nFAILED (failures=1)\n").group(0),
                         "FAILED (failures=1)")
        self.assertIsNone(parallel.own_result("Ran 1 test in 0s\n"))

    def test_a_failure_message_that_quotes_a_ran_line_does_not_add_to_the_count(self):
        # A quoted run's "Ran N tests" line comes before the process's own, and is not its tests (#242).
        root = self.suite(module("test_quotes_count", """
            class Q(unittest.TestCase):
                def test_quotes(self): self.fail("inner run said:\\nRan 4 tests in 0.1s\\n\\nOK\\n")
        """), module("test_plain", """
            class P(unittest.TestCase):
                def test_plain(self): pass
        """))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("\nRan 4 tests in 0.1s\n", output)
        self.assertRegex(output, r"queuekeeper unittest: 2 tests ")
        self.assertEqual(parallel.own_count("Ran 4 tests in 0.1s\n\nOK\nRan 1 test in 0s\n\nFAILED (failures=1)\n"), 1)
        self.assertEqual(parallel.own_count("Ran 3 tests in 0s\n\nOK\n"), 3)
        self.assertEqual(parallel.own_count("no summary\n"), 0)

    def test_the_queue_reads_a_failed_run_with_its_reasons_as_it_reads_one_without_them(self):
        # Each reason quotes a line the queue reads, from the start of a line; the block must not start any of them.
        decoys = ["FAIL: test_decoy (test_decoy.D.test_decoy)", "ERROR: test_decoy (test_decoy.D.test_decoy)",
                  "== test_decoy: FAILED (failures=1) (1 tests, 0.1s)",
                  "queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK",
                  "queuekeeper unittest: test_decoy.py does not parse; nothing ran"]
        methods = "".join(f"    def test_{number}(self): raise RuntimeError({decoy!r})\n"
                          for number, decoy in enumerate(decoys))
        root = self.suite(("test_real", f"import unittest\nclass R(unittest.TestCase):\n{methods}"),
                          module("test_pass", "class P(unittest.TestCase):\n    def test_a(self): pass\n"))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        after = self.after_summary(output)
        self.assertEqual(len(after), 1 + len(decoys), output)
        lines = output.splitlines()
        without = "\n".join(lines[:len(lines) - len(after)]) + "\n"
        ids = [f"test_real.R.test_{number}" for number in range(len(decoys))]
        for name, log in (("without the reasons", without), ("with them", output)):
            with self.subTest(name):
                self.assertEqual(merge_queue.failed_tests(log), (ids, None))
                self.assertEqual(merge_queue.UNITTEST_SUMMARY.findall(log), merge_queue.UNITTEST_SUMMARY.findall(without))
                self.assertEqual(merge_queue.REFUSAL.findall(log), [])
                self.assertEqual(lane_results.counted(log), lane_results.counted(without))
        # The negative control: the same lines not indented do change what the queue reads, so the test can fail.
        unindented = without + "\n".join(decoys) + "\n"
        self.assertNotEqual(merge_queue.failed_tests(unindented), (ids, None))

    LATER = module("test_z", "class Z(unittest.TestCase):\n    def test_later(self): (HERE / 'later').touch()\n")

    def test_fail_fast_stops_the_run_once_a_failed_test_fails_again_alone(self):
        """A failing gate ran its whole 15 to 25 minutes before the merge queue weighed the failure. With --fail-fast,
        a failed test that fails again alone stops the run, which the queue reads as any failed run's, but cut short."""
        modules = (module("test_a", "class A(unittest.TestCase):\n    def test_broken(self): self.assertEqual(1, 2)\n"),
                   self.LATER)
        root = self.suite(*modules)
        status, output = self.run_suite(root, "-j", "1", "--fail-fast")
        self.assertEqual(status, 1, output)
        self.assertIn("-- test_a.A.test_broken failed again alone (FAILED (failures=1)", output)
        self.assertIn(f"; {parallel.STOPPED}1 of 2 processes not run or not finished ({parallel.HALTED})", output)
        self.assertNotIn("UNMEASURED", output)
        self.assertFalse((root / "later").exists(), output)
        self.assertIn(f"Not reached or not finished, 1 of 2 tests in 1 modules ({parallel.HALTED})", output)
        self.assertEqual(merge_queue.failed_tests(output), (["test_a.A.test_broken"], None))
        self.assertTrue(merge_queue.cut_short(output))
        # The negative control: without --fail-fast the same suite runs to its end.
        root = self.suite(*modules)
        status, output = self.run_suite(root, "-j", "1")
        self.assertEqual(status, 1, output)
        self.assertTrue((root / "later").exists(), output)
        self.assertNotIn(parallel.STOPPED, output)
        self.assertFalse(merge_queue.cut_short(output))

    def test_fail_fast_goes_on_after_a_failure_that_passes_alone_or_that_no_test_id_can_run_alone(self):
        once = """
            class A(unittest.TestCase):
                def test_once(self):
                    mark = HERE / "failed once"
                    if not mark.exists():
                        mark.touch()
                        self.fail("the first run only")
        """
        root = self.suite(module("test_a", once), self.LATER)
        status, output = self.run_suite(root, "-j", "1", "--fail-fast")
        self.assertEqual(status, 1, output)
        self.assertIn("-- test_a.A.test_once run alone: OK", output)
        self.assertTrue((root / "later").exists(), output)
        self.assertNotIn(parallel.STOPPED, output)
        # The queue reruns it as it would any failure, and lands the batch when it is a flake.
        self.assertEqual(merge_queue.failed_tests(output), (["test_a.A.test_once"], None))
        self.assertFalse(merge_queue.cut_short(output))
        # A module that did not load names no test to run alone: the run goes on, and the queue bisects as before.
        root = self.suite(("test_a", "import no_such_module_anywhere\n"), self.LATER)
        status, output = self.run_suite(root, "-j", "1", "--fail-fast")
        self.assertEqual(status, 1, output)
        self.assertTrue((root / "later").exists(), output)
        self.assertNotIn(parallel.STOPPED, output)

    def test_fail_fast_runs_first_the_classes_that_failed_in_the_repositorys_recent_runs(self):
        writes = ("class {0}(unittest.TestCase):\n    def test_{1}(self):\n        (HERE / 'order').open('a').write('{1}')\n"
                  "        if (HERE / 'break {1}').exists(): self.fail('planted')\n")
        root = self.suite(module("test_a", writes.format("A", "a")), module("test_z", writes.format("Z", "z")))
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        history = root / ".git" / parallel.HISTORY_FILE

        def order(*arguments):
            (root / "order").unlink(missing_ok=True)
            status, output = self.run_suite(root, "-j", "1", *arguments)
            return status, (root / "order").read_text(), output

        # No history: discovery order. test_z fails, alone too, and its failure is recorded.
        (root / "break z").touch()
        status, found, output = order("--fail-fast")
        self.assertEqual((status, found), (1, "azz"), output)
        self.assertEqual(list(json.loads(history.read_text())["."]), ["test_z.Z.test_z"])
        # Now its class runs first.
        (root / "break z").unlink()
        status, found, output = order("--fail-fast")
        self.assertEqual((status, found), (0, "za"), output)
        self.assertIn("qk unittest --fail-fast: 1 of 2 processes run first, as a class of each failed", output)
        # Negative controls: without --fail-fast, and with the failure older than the history keeps.
        self.assertEqual(order()[:2], (0, "az"))
        old = time.time() - parallel.HISTORY_DAYS * 86400 - 60
        history.write_text(json.dumps({".": {"test_z.Z.test_z": old}}))
        self.assertEqual(order("--fail-fast")[:2], (0, "az"))

    def test_a_failed_run_that_cannot_save_its_output_says_so_and_keeps_its_result(self):
        root = self.suite(module("test_fail", "class F(unittest.TestCase):\n    def test_a(self): self.fail('planted')\n"))
        (root / ".build").write_text("a file where the folder would go")
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        after = self.after_summary(output)
        self.assertRegex(after[0], r"^Why each failed, the first line of each reason; the whole output was not saved: ")
        self.assertEqual(after[1:], ["    test_fail.F.test_a: AssertionError: planted"])

    def test_a_process_that_ends_before_its_tests_have_run_fails(self):
        root = self.suite(module("test_exits", """
            class E(unittest.TestCase):
                def test_exits(self): os._exit(0)
                def test_never_runs(self): pass
        """))
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("FAILED: test_exits (ran 0 of 2 tests)", output)

    def test_a_class_or_test_split_runs_each_in_its_own_process(self):
        root = self.suite(module("test_split", """
            class A(unittest.TestCase):
                def test_one(self): (HERE / f"one").write_text(str(os.getpid()))
                def test_two(self): (HERE / f"two").write_text(str(os.getpid()))
            class B(unittest.TestCase):
                def test_three(self): (HERE / f"three").write_text(str(os.getpid()))
        """))
        pids = lambda: [(root / name).read_text() for name in ("one", "two", "three")]
        self.assertEqual(self.run_suite(root, "--split", "class")[0], 0)
        one, two, three = pids()
        self.assertEqual(one, two)
        self.assertNotEqual(one, three)
        self.assertEqual(self.run_suite(root, "--split", "test")[0], 0)
        self.assertEqual(len(set(pids())), 3)
        # The negative control: by default the module is one process.
        self.assertEqual(self.run_suite(root)[0], 0)
        self.assertEqual(len(set(pids())), 1)

    def test_a_module_that_sets_shard_by_is_split_that_finely_and_never_more_coarsely_than_split(self):
        source = """
            class A(unittest.TestCase):
                def test_one(self): (HERE / f"one").write_text(str(os.getpid()))
                def test_two(self): (HERE / f"two").write_text(str(os.getpid()))
            class B(unittest.TestCase):
                def test_three(self): (HERE / f"three").write_text(str(os.getpid()))
            class Grouped(unittest.TestCase):
                serial_group = "kept"
                def test_four(self): (HERE / f"four").write_text(str(os.getpid()))
            class AlsoGrouped(unittest.TestCase):
                serial_group = "kept"
                def test_five(self): (HERE / f"five").write_text(str(os.getpid()))
        """
        root = self.suite(module("test_split", 'shard_by = "class"\n' + textwrap.dedent(source)),
                          module("test_whole", "class W(unittest.TestCase):\n"
                                               "    def test_six(self): (HERE / 'six').write_text(str(os.getpid()))\n"
                                               "    def test_seven(self): (HERE / 'seven').write_text(str(os.getpid()))\n"))
        names = ("one", "two", "three", "four", "five", "six", "seven")
        pids = lambda: dict(zip(names, ((root / name).read_text() for name in names)))
        status, output = self.run_suite(root)
        self.assertEqual(status, 0, output)
        self.assertIn("7 tests (0 skipped) in 4 processes", output)
        seen = pids()
        # Its classes apart, and a class serial_group still together; the module that sets none stays whole.
        self.assertEqual(seen["one"], seen["two"])
        self.assertEqual(len({seen["one"], seen["three"], seen["four"], seen["six"]}), 4)
        self.assertEqual((seen["four"], seen["six"]), (seen["five"], seen["seven"]))
        # A finer --split still splits it by test, and the group stays one process.
        self.assertEqual(self.run_suite(root, "--split", "test")[0], 0)
        seen = pids()
        self.assertEqual(seen["four"], seen["five"])
        self.assertEqual(len(set(seen.values())), 6)

    def test_class_batches_keep_the_selected_tests_and_respect_finer_or_serial_shards(self):
        root = self.suite(module("test_batched", """
            class A(unittest.TestCase):
                def test_one(self): pass
                def test_two(self): pass
                def test_three(self): pass
            class Serial(A):
                serial_group = "kept"
        """), module("test_fine", """
            shard_by = "test"
            class F(unittest.TestCase):
                def test_one(self): pass
                def test_two(self): pass
        """))
        batch = ["--split", "class", "--batch-size", "2"]
        status, output = self.run_suite(root, *batch)
        self.assertEqual(status, 0, output)
        self.assertIn("== test_batched.A[1]: OK (2 tests", output)
        self.assertIn("== test_batched.A[2]: OK (1 tests", output)
        self.assertIn("== group:kept: OK (3 tests", output)
        self.assertIn("8 tests (0 skipped) in 5 processes", output)
        status, output = self.run_suite(root, *batch, "test_batched.A.test_three", "-v")
        self.assertEqual(status, 0, output)
        self.assertIn("test_batched.A.test_three", output)
        self.assertIn("1 tests (0 skipped) in 1 processes", output)
        self.assertEqual(self.run_suite(root, "--batch-size", "2")[0], 2)
        self.assertEqual(self.run_suite(root, "--split", "class", "--batch-size", "0")[0], 2)

    def test_a_module_loaded_under_a_name_no_process_can_import_runs_whole_in_its_loaders_process(self):
        root = self.suite(module("test_loader", """
            import importlib.util
            class Own(unittest.TestCase):
                def test_own(self): (HERE / "own").write_text(str(os.getpid()))
            def load_tests(loader, tests, pattern):
                spec = importlib.util.spec_from_file_location("loaded_tests", HERE / "probes" / "check.py")
                loaded = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(loaded)
                tests.addTests(loader.loadTestsFromModule(loaded))
                return tests
        """), module("test_other", "class Other(unittest.TestCase):\n    def test_other(self): pass\n"))
        (root / "probes").mkdir()
        (root / "probes/check.py").write_text(module("check", """
            class Loaded(unittest.TestCase):
                def test_one(self): (HERE.parent / "one").write_text(str(os.getpid()))
                def test_two(self): pass
        """)[1])
        # Every split runs the loader module's tests, its loaded module's among them, in one process.
        for split in ("module", "class", "test"):
            status, output = self.run_suite(root, "--split", split)
            self.assertEqual(status, 0, output)
            self.assertIn("== test_loader: OK (3 tests", output)
            self.assertIn("queuekeeper unittest: 4 tests (0 skipped) in 2 processes", output)
            self.assertEqual((root / "own").read_text(), (root / "one").read_text())

    def selectable(self):
        """Two modules whose tests each touch a marker named for themselves when they run."""
        return self.suite(
            module("test_alpha", """
                class Landing(unittest.TestCase):
                    def test_add(self): (HERE / "alpha.Landing.add").touch()
                    def test_drop(self): (HERE / "alpha.Landing.drop").touch()
                class LandingTail(unittest.TestCase):
                    def test_add(self): (HERE / "alpha.LandingTail.add").touch()
                class Other(unittest.TestCase):
                    def test_add(self): (HERE / "alpha.Other.add").touch()
            """),
            module("test_beta", """
                class Landing(unittest.TestCase):
                    def test_keep(self): (HERE / "beta.Landing.keep").touch()
            """))

    def ran(self, root):
        found = sorted(path.name for path in root.iterdir() if path.name.count(".") == 2)
        for name in found: (root / name).unlink()
        return found

    def test_k_selects_tests_as_unittests_k_does_under_every_split(self):
        root = self.selectable()
        for split in SPLITS:
            with self.subTest(split=split):
                # A pattern without a * matches as a substring of the test id, in every module.
                status, output = self.run_suite(root, "--split", split, "-k", "Landing")
                self.assertEqual(status, 0, output)
                self.assertIn("queuekeeper unittest: 4 tests (0 skipped)", output)
                self.assertEqual(self.ran(root), ["alpha.Landing.add", "alpha.Landing.drop", "alpha.LandingTail.add",
                                                  "beta.Landing.keep"])
                # One with a * is an fnmatch pattern on the whole id, and -k repeats as an or.
                status, output = self.run_suite(root, "--split", split, "-k", "*.Landing.test_drop",
                                                "-k", "test_beta.*")
                self.assertEqual(status, 0, output)
                self.assertEqual(self.ran(root), ["alpha.Landing.drop", "beta.Landing.keep"])

    def test_a_name_selects_a_module_class_or_test_and_what_it_holds(self):
        root = self.selectable()
        for split in SPLITS:
            with self.subTest(split=split):
                # A class name is not a prefix of the next class's: Landing leaves LandingTail out.
                status, output = self.run_suite(root, "--split", split, "test_alpha.Landing")
                self.assertEqual(status, 0, output)
                self.assertIn("queuekeeper unittest: 2 tests (0 skipped)", output)
                self.assertEqual(self.ran(root), ["alpha.Landing.add", "alpha.Landing.drop"])
                status, output = self.run_suite(root, "--split", split, "test_beta", "test_alpha.Other.test_add")
                self.assertEqual(status, 0, output)
                self.assertEqual(self.ran(root), ["alpha.Other.add", "beta.Landing.keep"])
                # With -k, a test must be under a name and match a pattern.
                status, output = self.run_suite(root, "--split", split, "-k", "add", "test_alpha")
                self.assertEqual(status, 0, output)
                self.assertEqual(self.ran(root), ["alpha.Landing.add", "alpha.LandingTail.add", "alpha.Other.add"])

    def test_a_selection_that_matches_nothing_fails_and_runs_nothing(self):
        root = self.selectable()
        for arguments, words in ((["-k", "NoSuchTest"], "is selected by -k NoSuchTest"),
                                 (["-k", "keep", "test_alpha"], "is selected by -k keep and test_alpha"),
                                 # A name that matches nothing fails the run though another matches.
                                 (["test_alpha.Landing", "test_alpha.Landng"], "is or is under test_alpha.Landng"),
                                 (["test_alpha.Land"], "is or is under test_alpha.Land"),
                                 # Two names in one argument, as zsh passes an unquoted $var, are named as such.
                                 ([" test_alpha.Landing test_beta"], "1 NAME held several words in one argument, "
                                  "such as 'test_alpha.Landing' and 'test_beta'")):
            with self.subTest(arguments=arguments):
                status, output = self.run_suite(root, *arguments)
                self.assertEqual(status, 5, output)
                self.assertIn(words, output)
                self.assertNotIn("queuekeeper unittest: 0 tests", output)
                self.assertEqual(self.ran(root), [])

    def test_a_selection_reaches_a_module_that_runs_whole(self):
        root = self.suite(module("test_loader", """
            import importlib.util
            class Own(unittest.TestCase):
                def test_own(self): (HERE / "loader.Own.own").touch()
            def load_tests(loader, tests, pattern):
                spec = importlib.util.spec_from_file_location("loaded_tests", HERE / "probes" / "check.py")
                loaded = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(loaded)
                tests.addTests(loader.loadTestsFromModule(loaded))
                return tests
        """))
        (root / "probes").mkdir()
        (root / "probes/check.py").write_text(module("check", """
            class Loaded(unittest.TestCase):
                def test_one(self): (HERE.parent / "loaded.Loaded.one").touch()
                def test_two(self): (HERE.parent / "loaded.Loaded.two").touch()
        """)[1])
        for split in SPLITS:
            with self.subTest(split=split):
                # Its process runs only the selected test, so its count matches discovery's.
                status, output = self.run_suite(root, "--split", split, "-k", "test_one")
                self.assertEqual(status, 0, output)
                self.assertIn("== test_loader: OK (1 tests", output)
                self.assertEqual(self.ran(root), ["loaded.Loaded.one"])
                status, output = self.run_suite(root, "--split", split, "loaded_tests.Loaded.test_two")
                self.assertEqual(status, 0, output)
                self.assertEqual(self.ran(root), ["loaded.Loaded.two"])

    def test_a_module_that_failed_to_import_says_so_under_a_selection_and_is_not_run_to_select_nothing(self):
        # Its shard once ran with the selection, selected none of its tests and said only "no result" (#240).
        root = self.suite(module("test_broken", "import no_such_module\nclass B(unittest.TestCase):\n    def test_b(self): pass\n"),
                          module("test_ok", "class O(unittest.TestCase):\n    def test_o(self): pass\n"))
        status, output = self.run_suite(root, "-k", "test_o")
        self.assertEqual(status, 1, output)
        self.assertIn("== test_broken: FAILED (failed to import in discovery) (0 tests", output)
        self.assertIn("test_broken failed to import in discovery, so it is not run", output)
        self.assertIn("No module named 'no_such_module'", output)
        self.assertIn("== test_ok: OK (1 tests", output)
        self.assertNotIn("no result", output)
        # The control: without a selection its own process runs it and reports the import error itself.
        status, output = self.run_suite(root)
        self.assertEqual(status, 1, output)
        self.assertIn("== test_broken: FAILED", output)
        self.assertNotIn("failed to import in discovery", output)
        self.assertIn("No module named 'no_such_module'", output)

    def partly_broken(self):
        """A suite with a module and a package that import and, beside each, a module that does not."""
        good = "class O(unittest.TestCase):\n    def test_o(self): pass\n    def test_p(self): pass\n"
        root = self.suite(module("test_broken", "import no_such_module\n"), module("test_ok", good))
        for package, source in (("nested", ""), ("lost", "import no_such_package\n")):
            (root / package).mkdir()
            (root / package / "__init__.py").write_text(source)
            (root / package / "test_ok.py").write_text(module("test_ok", good)[1])
        (root / "nested/test_broken.py").write_text("import no_such_nested\n")
        return root

    def test_a_module_no_name_is_in_that_cannot_be_imported_is_noted_and_does_not_fail_the_run(self):
        """A run of one module failed on a Mac that lacked what another imports (vocaro/queuekeeper#730)."""
        root = self.partly_broken()
        for options in ([], ["--split", "class", "-j", "2"], ["--split", "test", "-j", "1"], ["--fail-fast"]):
            for names, count in ((["test_ok"], 2), (["test_ok.O"], 2), (["test_ok.O.test_p"], 1),
                                 (["nested.test_ok.O"], 2), (["test_ok.O.test_o", "nested.test_ok"], 3),
                                 (["-k", "test_p", "test_ok"], 1)):
                with self.subTest(options=options, names=names):
                    status, output = self.run_suite(root, *options, *names)
                    self.assertEqual(status, 0, output)
                    self.assertIn(f"queuekeeper unittest: {count} tests (0 skipped)", output)
                    self.assertRegex(output, r"(?m)^queuekeeper unittest: test_broken could not be imported, which does not "
                                             r"count .*: ModuleNotFoundError: No module named 'no_such_module'$")
                    self.assertNotIn("== test_broken", output)
                    self.assertEqual(lane_results.executed_tests(output), count)

    def test_a_name_that_needs_a_module_that_cannot_be_imported_fails_with_the_imports_error(self):
        root = self.partly_broken()
        for options in ([], ["--split", "class", "-j", "2"], ["--split", "test", "-j", "1"], ["--fail-fast"]):
            for names, failed, why in (
                    (["test_broken"], "test_broken", "no_such_module"),
                    (["test_broken.B.test_b"], "test_broken", "no_such_module"),
                    (["test_ok", "test_broken"], "test_broken", "no_such_module"),
                    (["nested"], "nested.test_broken", "no_such_nested"),
                    (["nested.test_broken.B"], "nested.test_broken", "no_such_nested"),
                    (["-k", "nothing", "nested"], "nested.test_broken", "no_such_nested"),
                    # A package that cannot be imported hides its modules from discovery.
                    (["lost.test_ok.O"], "lost", "no_such_package")):
                with self.subTest(options=options, names=names):
                    status, output = self.run_suite(root, *options, *names)
                    self.assertEqual(status, 1, output)
                    self.assertIn(f"== {failed}: FAILED (failed to import in discovery)", output)
                    self.assertIn(f"No module named '{why}'", output)
        # Neither a name that matches nothing nor a pattern passes, nor a run asked to need every import.
        for arguments, expected in ((["test_ok.Gone"], 5), (["O"], 5), (["test_ok", "Gone"], 5), (["-k", "test_o"], 1),
                                    (["-k", "nothing", "test_ok"], 5), (["test_ok", "--require-imports"], 1), ([], 1)):
            with self.subTest(arguments=arguments):
                status, output = self.run_suite(root, *arguments)
                self.assertEqual(status, expected, output)

    def test_a_name_only_discovery_can_place_fails_when_a_module_that_may_hold_it_cannot_be_imported(self):
        root = self.suite(module("test_broken", "import no_such_module\n"), module("test_loader", """
            import importlib.util
            def load_tests(loader, tests, pattern):
                spec = importlib.util.spec_from_file_location("loaded_tests", HERE / "check.py")
                loaded = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(loaded)
                return loader.loadTestsFromModule(loaded)
        """), module("check", "class L(unittest.TestCase):\n    def test_l(self): pass\n"))
        status, output = self.run_suite(root, "loaded_tests.L")
        self.assertEqual(status, 1, output)
        self.assertIn("== test_loader: OK (1 tests", output)
        self.assertIn("== test_broken: FAILED (failed to import in discovery)", output)
        (root / "test_broken.py").unlink()
        self.assertEqual(self.run_suite(root, "loaded_tests.L")[0], 0)

    def test_a_nested_module_that_failed_to_import_reports_its_dependency(self):
        root = self.suite()
        package = root / "nested"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "test_broken.py").write_text("import missing_nested_dependency\n")
        status, output = self.run_suite(root, "--split", "test")
        self.assertEqual(status, 1, output)
        self.assertIn("== nested.test_broken: FAILED", output)
        self.assertIn("No module named 'missing_nested_dependency'", output)

    def test_a_module_imports_from_and_runs_in_the_directory_eng_runs_in(self):
        root = self.suite(module("test_invoked", """
            from helpers import VALUE
            class Invoked(unittest.TestCase):
                def test_value(self): self.assertEqual(VALUE, 7)
                def test_directory(self): self.assertTrue(pathlib.Path("marker").exists())
        """))
        invoked = root / "project"
        (invoked / "helpers").mkdir(parents=True)
        (invoked / "helpers/__init__.py").write_text("VALUE = 7\n")
        (invoked / "marker").touch()
        status, output = self.run_suite(root, cwd=invoked)
        self.assertEqual(status, 0, output)
        self.assertIn("queuekeeper unittest: 2 tests (0 skipped) in 1 processes", output)
        # The negative control: from another directory the package is not there to import.
        status, output = self.run_suite(root, cwd=root)
        self.assertEqual(status, 1, output)
        self.assertIn("No module named 'helpers'", output)

    def test_each_pattern_adds_the_modules_it_matches_and_a_module_two_match_runs_once(self):
        """A second -p once replaced the first without a word: a run meant for three modules ran one."""
        root = self.suite(
            module("test_alpha", "class A(unittest.TestCase):\n    def test_a(self): pass\n"),
            module("test_beta", "class B(unittest.TestCase):\n    def test_b(self): pass\n    def test_c(self): pass\n"),
            module("test_gamma", "class G(unittest.TestCase):\n    def test_g(self): self.fail('not asked for')\n"))
        status, output = self.run_suite(root, "-p", "test_alpha.py", "-p", "test_beta.py")
        self.assertEqual(status, 0, output)
        self.assertEqual(lane_results.executed_tests(output), 3)
        self.assertIn("3 tests (0 skipped) in 2 processes", output)
        # Overlapping patterns run a module once.
        status, output = self.run_suite(root, "-p", "test_beta.py", "-p", "test_b*.py")
        self.assertEqual((status, lane_results.executed_tests(output)), (0, 2), output)
        # Negative controls: one pattern alone is as before, and the default still finds every module.
        self.assertEqual(lane_results.executed_tests(self.run_suite(root, "-p", "test_alpha.py")[1]), 1)
        status, output = self.run_suite(root)
        self.assertEqual((status, lane_results.executed_tests(output)), (1, 4), output)
        # A pattern that matches nothing names every pattern asked for.
        status, output = self.run_suite(root, "-p", "test_none.py", "-p", "test_nada.py")
        self.assertEqual(status, 5, output)
        self.assertIn("matching test_none.py or test_nada.py", output)

    def test_a_suite_without_tests_is_not_a_pass(self):
        root = self.suite(module("helper", "VALUE = 1\n"))
        status, output = self.run_suite(root)
        self.assertEqual(status, 5, output)
        self.assertIn("no tests found", output)

    def test_jobs_needs_at_least_one(self):
        root = self.suite()
        self.assertEqual(self.run_suite(root, "-j", "0")[0], 2)


# A unittest module that records the file its process holds at each number PROBE_FDS names, by
# inode or None for none, and whether it inherits an admission: True, False or why it is refused.
class PluginCopyTests(unittest.TestCase):
    """A linked worktree's plugins load from its main checkout, and so did its package where a plugin is in
    it: discovery then imported the main checkout's copy, a test module that imports what only the worktree has
    failed to import there though it imports in its own process, and the run failed with "ran 2 of 1" or, under a
    selection, "no result" (vocaro/queuekeeper#240)."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.main, self.linked = self.root / "main", self.root / "linked"
        self.git(self.root, "init", "-q", "-b", "main", str(self.main))
        (self.main / "queuekeeper.json").write_text(json.dumps({"plugins": [{"module": "kit.hooks", "path": "src/python"}]}))
        package = self.main / "src/python/kit"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("WHERE = 'main'\n")
        (package / "hooks.py").write_text(textwrap.dedent("""
            from queuekeeper import plugins
            import kit
            def where(argv, project):
                print("kit from", kit.WHERE)
                return 0
            def register(): plugins.COMMANDS["kit-where"] = ("say which checkout kit loaded from", where)
        """))
        # The project's own launcher, which names its checkout as the project, run with this Queuekeeper.
        (self.main / "scripts").mkdir()
        shutil.copy(ENG, self.main / "scripts/qk")
        (self.main / "tests").mkdir()
        (self.main / "tests/test_other.py").write_text("import unittest\nclass O(unittest.TestCase):\n    def test_o(self): pass\n")
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-q", "-m", "First")
        self.git(self.main, "worktree", "add", "-q", "-b", "work", str(self.linked))
        plugin_approval.Approvals(self.main).keep([("kit.hooks", "src/python")], True)
        # The worktree's change: a module its package and its tests have and the main checkout's do not.
        (self.linked / "src/python/kit/__init__.py").write_text("WHERE = 'linked'\n")
        (self.linked / "src/python/kit/fresh.py").write_text("VALUE = 'fresh'\n")
        (self.linked / "tests/test_fresh.py").write_text(textwrap.dedent("""
            import pathlib, sys, unittest
            sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src/python"))
            import kit
            from kit import fresh
            class Fresh(unittest.TestCase):
                def test_value(self): self.assertEqual(fresh.VALUE, "fresh")
                def test_where(self): self.assertEqual(kit.WHERE, "linked")
        """))

    def git(self, cwd, *arguments):
        identity = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
                    "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test",
                    "GIT_COMMITTER_EMAIL": "test@example.com", "PATH": "/usr/bin:/bin"}
        subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True, env=identity)

    def qk(self, *arguments):
        finished = subprocess.run([sys.executable, str(self.linked / "scripts/qk"), *arguments], capture_output=True,
                                  text=True, cwd=self.linked,
                                  env={**os.environ, "QUEUEKEEPER_ROOT": str(ENG.parents[1])})
        return finished.returncode, finished.stderr + finished.stdout

    def test_discovery_imports_the_worktrees_own_copy_of_a_package_a_plugin_loads_from_the_main_checkout(self):
        status, output = self.qk("unittest", "--unadmitted", "-s", "tests")
        self.assertEqual(status, 0, output)
        self.assertIn("queuekeeper unittest: 3 tests (0 skipped) in 2 processes", output)
        self.assertNotIn("_FailedTest", output)
        # Under a name selection, as a docs lane runs, the worktree's module is not a shard that selects nothing.
        status, output = self.qk("unittest", "--unadmitted", "-s", "tests", "test_other")
        self.assertEqual(status, 0, output)
        self.assertIn("queuekeeper unittest: 1 tests (0 skipped) in 1 processes", output)
        self.assertNotIn("test_fresh", output)
        status, output = self.qk("unittest", "--unadmitted", "-s", "tests", "test_fresh.Fresh.test_value")
        self.assertEqual(status, 0, output)
        self.assertIn("== test_fresh: OK (1 tests", output)

    def test_the_plugin_still_loads_from_the_main_checkout_and_works(self):
        status, output = self.qk("kit-where")
        self.assertEqual(status, 0, output)
        self.assertIn("kit from main", output)

    def test_discovery_sets_the_plugins_copy_aside_and_puts_it_back_for_its_hooks(self):
        folder = str(self.main / "src/python")
        tree = self.linked / "src/python"
        self.enterContext(patch.object(parallel.plugins, "FOLDERS", [folder]))
        self.enterContext(patch.object(sys, "path", [folder, *sys.path]))
        self.enterContext(patch.dict(sys.modules))
        import kit.hooks
        loaded = sys.modules["kit"]
        self.assertEqual(loaded.WHERE, "main")
        with parallel.tree_imports([self.linked]):
            self.assertNotIn(folder, sys.path)
            self.assertNotIn("kit", sys.modules)
            sys.path.insert(0, str(tree))
            from kit import fresh
            import kit as discovered
            self.assertEqual((discovered.WHERE, fresh.VALUE), ("linked", "fresh"))
        # The plugin's own modules are back, and the worktree's copies are gone, its new module too.
        self.assertIs(sys.modules["kit"], loaded)
        self.assertIs(sys.modules["kit.hooks"], kit.hooks)
        self.assertNotIn("kit.fresh", sys.modules)
        self.assertEqual(sys.path[0], folder)
        # The control: a run from the main checkout itself, where the folder is the tree's own, sets nothing aside.
        with parallel.tree_imports([self.main]):
            self.assertIn(folder, sys.path)
            self.assertIs(sys.modules["kit"], loaded)


PROBE = textwrap.dedent("""
    import json, os, pathlib, unittest
    from queuekeeper import resources

    class Probe(unittest.TestCase):
        def test_probe(self):
            held = {}
            for number in os.environ["PROBE_FDS"].split(","):
                try: held[number] = os.fstat(int(number)).st_ino
                except OSError: held[number] = None
            try: admission = resources.inherited()
            except RuntimeError as error: admission = str(error)
            found = {"held": held, "inherited": admission}
            (pathlib.Path(__file__).resolve().parent / "probe.json").write_text(json.dumps(found))
""")


class ShardAdmissionTests(unittest.TestCase):
    """qk unittest passes each module's process the admission lock descriptors that it holds itself
    and no other descriptor, so a nested admission in a test reuses the admission, as it does under
    `python3 -m unittest discover`. Each module's process used to have the token without its
    descriptor, and a nested admission there was refused (#70)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.here = Path(temporary.name)
        (self.here / "suite").mkdir()
        (self.here / "suite/test_probe.py").write_text(PROBE)
        # Admission here and in the module's process uses these slots and this guard, never the host's.
        self.isolated = {"HEAVY_SLOT_DIR": str(self.here / "slots"), "QUEUEKEEPER_GATE_LOCK_FILE": str(self.here / "gate")}
        variables = patch.dict(os.environ, self.isolated)
        variables.start()
        self.addCleanup(variables.stop)
        # The caller's own token is restored afterward.
        os.environ.pop(resources.TOKEN, None)
        (self.here / "unrelated").write_text("not a lock\n")
        self.unrelated = self.held_at(self.here / "unrelated")

    def held_at(self, path):
        """A number above those Popen's own pipes take, open here on path until the test ends."""
        number = next(fd for fd in range(200, 1000) if not is_open(fd))
        opened = os.open(path, os.O_RDWR)
        os.dup2(opened, number)
        os.close(opened)
        self.addCleanup(os.close, number)
        return number

    def run_suite(self, token, held, probed):
        """Run qk unittest holding these descriptors, as qk admit starts a command, under this token
        or none. Returns its status, its output and what its module's process found."""
        environment = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(SOURCE), **self.isolated,
                       "PROBE_FDS": ",".join(str(fd) for fd in probed), **({resources.TOKEN: token} if token else {})}
        finished = subprocess.run([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(self.here / "suite")],
                                  capture_output=True, text=True, env=environment, pass_fds=held)
        output, probe = finished.stdout + finished.stderr, self.here / "suite/probe.json"
        found = json.loads(probe.read_text()) if probe.exists() else None
        probe.unlink(missing_ok=True)
        # Nothing fails to start: the module's process ran its one test.
        self.assertIn("queuekeeper unittest: 1 tests (0 skipped) in 1 processes", output)
        return finished.returncode, output, found

    def test_a_module_holds_the_admission_eng_unittest_holds_and_reuses_it(self):
        with contextlib.redirect_stderr(StringIO()), resources.Admission("outer", timeout=0):
            token = os.environ[resources.TOKEN]
            (item,) = json.loads(token)["locks"]
            fd, lock = item["fd"], os.stat(item["path"]).st_ino
            # The lock reaches the module's process as the lock file itself, and a nested admission
            # there reuses it; another descriptor qk unittest holds does not.
            status, output, found = self.run_suite(token, (fd, self.unrelated), (fd, self.unrelated))
            self.assertEqual(status, 0, output)
            self.assertEqual(found, {"held": {str(fd): lock, str(self.unrelated): None}, "inherited": True})
            # Started without the descriptor, as a plain subprocess call starts its child, qk unittest
            # has the token alone and passes on nothing: a nested admission is refused, not given a slot.
            status, output, found = self.run_suite(token, (), (fd,))
            self.assertEqual(status, 0, output)
            self.assertNotEqual(found["held"][str(fd)], lock)
            self.assertRegex(found["inherited"], "^Invalid inherited resource admission: ")
            # With no token, qk unittest holds the lock and passes on nothing.
            status, output, found = self.run_suite(None, (fd, self.unrelated), (fd, self.unrelated))
            self.assertEqual(status, 0, output)
            self.assertNotEqual(found["held"][str(fd)], lock)
            self.assertEqual((found["held"][str(self.unrelated)], found["inherited"]), (None, False))

    def test_a_module_gets_no_descriptor_that_is_not_the_lock_of_the_tokens_owner(self):
        lock = self.here / "lock"
        lock.write_text(f"{os.getpid()} forged label\n")
        number = self.held_at(lock)
        token = lambda fd, nonce: json.dumps({"schemaVersion": 1, "exclusive": False, "model": False,
            "guard": str(self.here / "gate.warm-push-guard"), "locks": [{"fd": fd, "path": str(lock), "nonce": nonce}]})
        closed = next(fd for fd in range(200, 1000) if not is_open(fd))
        # Closed in qk unittest's process, open there on another file, or open on the lock without
        # the token's owner in it, the token's number is not passed on: passed, a closed one stops
        # the module's process from starting with EBADF. The positive control: open on the lock that
        # names the owner, it is passed.
        cases = [("closed", closed, "forged", None), ("another file", self.unrelated, "forged", None),
                 ("another owner", number, "another", None), ("the owner's lock", number, "forged", os.stat(lock).st_ino)]
        for case, fd, nonce, expected in cases:
            with self.subTest(case):
                status, output, found = self.run_suite(token(fd, nonce), (self.unrelated, number), (fd,))
                self.assertEqual(status, 0, output)
                self.assertEqual(found["held"], {str(fd): expected})
                # This guard records no such owner, so even the passed lock admits nothing.
                self.assertRegex(found["inherited"], "^Invalid inherited resource admission: ")


class LaneGroupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def configure(self, lanes):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Group", "lanes": lanes}))

    def run_lane(self, *arguments):
        with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stdout(StringIO()) as output, \
                contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.root), "run", *arguments])
        return status, output.getvalue() + error.getvalue()

    def test_standalone_and_group_members_receive_their_own_lane_name(self):
        inspect = "import os, sys\nassert os.environ[sys.argv[1]] == sys.argv[2]\nprint('Ran 1 test')"
        names = ["first", "second"]
        lanes = {name: {"command": [sys.executable, "-c", inspect, parallel.LANE_VARIABLE, name]} for name in names}
        self.configure({**lanes, "group": {"parallel": names}})
        with patch.dict(os.environ, {parallel.LANE_VARIABLE: "enclosing"}):
            for lane in ("first", "group"):
                with self.subTest(lane=lane):
                    status, output = self.run_lane("--here", lane)
                    self.assertEqual(status, 0, output)
                    self.assertEqual(os.environ[parallel.LANE_VARIABLE], "enclosing")

    def meet(self, mine, theirs, limit):
        return {"command": [sys.executable, "-c", RENDEZVOUS, str(self.root / mine), str(self.root / theirs), str(limit)],
                "minimumTests": 1}

    def schedule(self, members, jobs, history, *arguments):
        lanes = {name: {"command": [sys.executable, "-c", "print('Ran 1 test')"]} for name in members}
        self.configure({**lanes, "group": {"parallel": members, "jobs": jobs}})
        submitted = []
        executor = parallel.ThreadPoolExecutor

        @contextlib.contextmanager
        def watch_submissions(max_workers):
            with executor(max_workers=max_workers) as pool, patch.object(pool, "submit", wraps=pool.submit) as submit:
                yield pool
                submitted.extend(call.args[1] for call in submit.call_args_list)

        with patch.object(parallel, "ThreadPoolExecutor", watch_submissions), \
                patch.object(lane_timing, "read", side_effect=history if isinstance(history, Exception) else None,
                             return_value=history):
            status, output = self.run_lane("--here", *arguments)
        self.assertEqual(status, 0, output)
        receipt = json.loads((self.root / ".build/queuekeeper/group/source.json").read_text())
        self.assertEqual(receipt["parallel"], members)
        self.assertEqual(receipt["startOrder"], submitted)
        return submitted

    def samples(self, **lanes):
        return [{"event": "run", "project": "Group", "lane": lane, "seconds": seconds, "time": index + 1}
                for lane, times in lanes.items()
                for index, seconds in enumerate(times)]

    def test_a_bounded_group_schedules_its_longest_member_first_and_clears_the_tail(self):
        seconds = {"first": 4, "second": 4, "long": 10}
        members = list(seconds)
        history = self.samples(**{name: [duration] * lane_timing.FEWEST for name, duration in seconds.items()})

        def finish_at(order):
            # Advance the first available slot by the simulated duration of the next submitted member.
            slots = [0, 0]
            for name in order:
                slots[slots.index(min(slots))] += seconds[name]
            return max(slots)

        listed = self.schedule(members, 2, [], "group")
        measured = self.schedule(members, 2, history, "group")
        self.assertEqual(listed, members)
        self.assertEqual(measured, ["long", "first", "second"])
        self.assertEqual((finish_at(listed), finish_at(measured)), (14, 10))

    def test_unmeasured_members_go_first_and_equal_medians_keep_list_order(self):
        members = ["short", "new", "long", "stale", "also-long"]
        history = self.samples(short=[2] * (lane_timing.FEWEST - 1) + [100], long=[8] * lane_timing.FEWEST,
                               stale=[1] * lane_timing.FEWEST, **{"also-long": [8] * lane_timing.FEWEST})
        history.append({"event": "stale", "project": "Group", "lane": "stale", "time": lane_timing.FEWEST + 1})
        self.assertEqual(self.schedule(members, 1, history, "group"), ["new", "stale", "long", "also-long", "short"])

    def test_serial_keeps_list_order_with_measured_members(self):
        members = ["short", "long"]
        history = self.samples(short=[2] * lane_timing.FEWEST, long=[8] * lane_timing.FEWEST)
        self.assertEqual(self.schedule(members, 1, history, "--serial", "group"), members)

    def test_selection_is_ordered_only_when_it_exceeds_the_group_width(self):
        history = self.samples(short=[2] * lane_timing.FEWEST, medium=[3] * lane_timing.FEWEST,
                               long=[8] * lane_timing.FEWEST)
        members = ["short", "medium", "long"]
        self.assertEqual(self.schedule(members, 3, history, "group"), members)
        self.assertEqual(self.schedule(members, 2, history, "group", "--", "long", "short"), ["short", "long"])
        self.assertEqual(self.schedule(members, 1, history, "group", "--", "short", "long"), ["long", "short"])

    def test_unreadable_timing_history_keeps_list_order(self):
        members = ["short", "long"]
        self.assertEqual(self.schedule(members, 1, OSError("unreadable history"), "group"), members)

    def test_a_group_runs_its_lanes_side_by_side_and_serial_runs_them_in_turn(self):
        self.configure({"left": self.meet("left", "right", stretched(60)), "right": self.meet("right", "left", stretched(60)),
                        "both": {"parallel": ["left", "right"]}})
        status, output = self.run_lane("both")
        self.assertEqual(status, 0, output)
        self.assertIn("PASS left", output)
        self.assertIn("PASS right", output)
        receipt = json.loads((self.root / ".build/queuekeeper/both/source.json").read_text())
        self.assertEqual((receipt["exitStatus"], receipt["jobs"], sorted(receipt["lanes"])), (0, 2, ["left", "right"]))
        self.assertIn("Ran 1 test", (self.root / ".build/queuekeeper/both/lanes/left.log").read_text())
        # Each lane's receipt sits beside its log, with the tests its log counts.
        own = json.loads((self.root / ".build/queuekeeper/both/lanes/left.json").read_text())
        self.assertEqual({key: own[key] for key in ("lane", "status", "outcome", "executedTests", "skippedTests", "log")},
                         {"lane": "left", "status": 0, "outcome": "passed", "executedTests": 1, "skippedTests": 0,
                          "log": "left.log"})
        self.assertEqual(receipt["lanes"]["right"]["executedTests"], 1)
        # The negative control: in turn, the first lane cannot meet the second. Its 1 s stays fixed: load only
        # makes a lane that cannot meet the other fail surer.
        self.configure({"left": self.meet("late", "never", 1), "right": self.meet("never", "late", 1),
                        "both": {"parallel": ["left", "right"]}})
        status, output = self.run_lane("--serial", "both")
        self.assertEqual(status, 1, output)
        self.assertIn("never never appeared", output)
        self.assertEqual(json.loads((self.root / ".build/queuekeeper/both/source.json").read_text())["jobs"], 1)

    def test_any_failure_fails_the_group_and_otherwise_any_unmeasured_lane_leaves_it_unmeasured(self):
        say = lambda text, status=0, **lane: {"command": [sys.executable, "-c", f"print({text!r}); raise SystemExit({status})"],
                                              **lane}
        unmeasured = "/p/T.swift:5: -[P.T testA] : Test skipped - Unmeasured: busy\nRan 1 test"
        lanes = {"pass": say("Ran 2 tests", minimumTests=2), "fail": say("Ran 2 tests", 1),
                 "unmeasured": say(unmeasured), "short": say("Ran 1 test", minimumTests=2),
                 # Fixed: the slow lane's 1 s timeout is the behavior under test; the others have none.
                 "slow": {"command": [sys.executable, "-c", "import time; time.sleep(60)"], "timeout": 1}}
        lanes["notrun"] = say("queuekeeper: notrun not run on this Mac: its screen is locked", resources.BUSY)
        # A lane not run for its Mac's reason, exit 75, says nothing of the commits: the group is not run, and no
        # failure, rather than failed (vocaro/queuekeeper#200). The short lane's case stays last, read after the loop.
        cases = {("pass",): 0, ("pass", "unmeasured"): 3, ("pass", "slow"): 3, ("pass", "unmeasured", "fail"): 1,
                 ("pass", "notrun"): 75, ("pass", "notrun", "unmeasured"): 75, ("pass", "notrun", "fail"): 1,
                 ("pass", "short"): 1}
        for members, expected in cases.items():
            with self.subTest(members):
                self.configure({**lanes, "group": {"parallel": list(members)}})
                status, output = self.run_lane("group")
                self.assertEqual(status, expected, output)
                receipt = json.loads((self.root / ".build/queuekeeper/group/source.json").read_text())
                # Every lane runs to its own end, whatever the others did.
                self.assertEqual(sorted(receipt["lanes"]), sorted(members))
                self.assertEqual(receipt["outcome"], {0: "passed", 1: "failed", 3: "unmeasured", 75: "not-run"}[expected])
                for member in members:
                    own = json.loads((self.root / f".build/queuekeeper/group/lanes/{member}.json").read_text())
                    self.assertEqual(own["outcome"], {"pass": "passed", "fail": "failed", "short": "failed",
                                                      "unmeasured": "unmeasured", "slow": "unmeasured",
                                                      "notrun": "not run"}[member])
                if expected == 75:
                    self.assertIn("NOT RUN notrun (", output)
                    self.assertIn("qk run group: not run (exit 75)", output)
                    self.assertRegex(output, r"lanes: 1 passed, 0 failed, [01] unmeasured( \(unmeasured\))?, 1 not run \(notrun\)")
                    self.assertIn("queuekeeper: notrun not run on this Mac: its screen is locked", output)
        self.assertIn("Expected at least 2 executed tests; observed 1", output)
        self.assertIn("FAIL short", output)
        # A lane too short for its minimum, and one its timeout ended, say why beside their counts.
        short = json.loads((self.root / ".build/queuekeeper/group/lanes/short.json").read_text())
        self.assertEqual((short["status"], short["executedTests"], short["error"]),
                         (2, 1, "Expected at least 2 executed tests; observed 1"))
        slow = json.loads((self.root / ".build/queuekeeper/group/lanes/slow.json").read_text())
        self.assertEqual((slow["status"], slow["executedTests"]), (3, None))
        self.assertIn("timed out after 1s", slow["error"])

    def test_a_fail_fast_group_ends_at_its_first_failed_lane_and_reports_the_rest_cut_short(self):
        # vocaro/queuekeeper#256: a docs lane failing in 1 s waited out a 20-minute gate.
        began = self.root / "began"
        hangs = {"command": [sys.executable, "-c", f"import pathlib, time; pathlib.Path({str(began)!r}).touch(); "
                             "time.sleep(600)"]}
        fails = {"command": [sys.executable, "-c", f"import pathlib, time\nwhile not pathlib.Path({str(began)!r}).exists(): "
                             "time.sleep(0.05)\nprint('planted failure'); raise SystemExit(1)"]}
        never = {"command": [sys.executable, "-c", f"import pathlib; pathlib.Path({str(self.root / 'later')!r}).touch()"]}
        lanes = {"hangs": hangs, "fails": fails, "later": never}
        self.configure({**lanes, "group": {"parallel": ["hangs", "fails", "later"], "jobs": 2, "failFast": True}})
        started = time.monotonic()
        status, output = self.run_lane("group")
        self.assertEqual(status, 1, output)
        # Stopped at once, not at the hanging lane's end, and the lane after them never started.
        self.assertLess(time.monotonic() - started, stretched(120), output)
        self.assertFalse((self.root / "later").exists(), output)
        receipt = json.loads((self.root / ".build/queuekeeper/group/source.json").read_text())
        self.assertEqual((receipt["outcome"], receipt["failFast"], receipt["stoppedAt"], receipt["cutShort"]),
                         ("failed", True, "fails", ["hangs", "later"]))
        for member, outcome in [("fails", "failed"), ("hangs", parallel.CUT_SHORT), ("later", parallel.CUT_SHORT)]:
            own = json.loads((self.root / f".build/queuekeeper/group/lanes/{member}.json").read_text())
            self.assertEqual(own["outcome"], outcome, member)
            self.assertEqual(own["status"] is None, outcome == parallel.CUT_SHORT, member)
        self.assertIn("FAIL fails", output)
        self.assertIn("CUT SHORT hangs", output)
        self.assertIn("CUT SHORT later", output)
        self.assertIn(f"{parallel.GROUP_STOPPED}fails's failure; not run or not finished: hangs, later", output)
        self.assertIn("fails failed first", (self.root / ".build/queuekeeper/group/lanes/later.log").read_text())
        # The negative controls: the serial reference, and a group without failFast, run every lane to its end.
        lanes["hangs"] = {"command": [sys.executable, "-c", "print('done')"]}
        lanes["fails"] = {"command": [sys.executable, "-c", "raise SystemExit(1)"]}
        for arguments, group in [(["--serial"], {"failFast": True}), ([], {})]:
            with self.subTest(arguments=arguments, group=group):
                (self.root / "later").unlink(missing_ok=True)
                self.configure({**lanes, "group": {"parallel": ["fails", "hangs", "later"], "jobs": 1, **group}})
                status, output = self.run_lane(*arguments, "group")
                self.assertEqual(status, 1, output)
                self.assertTrue((self.root / "later").exists(), output)
                receipt = json.loads((self.root / ".build/queuekeeper/group/source.json").read_text())
                self.assertNotIn("cutShort", receipt)
                self.assertNotIn("CUT SHORT", output)
        # failFast is true or false.
        self.configure({**lanes, "group": {"parallel": ["fails"], "failFast": "yes"}})
        status, output = self.run_lane("group")
        self.assertEqual(status, 2, output)
        self.assertIn("group.failFast must be true or false", output)

    def test_lanes_start_under_an_admission_token_whose_descriptor_this_process_does_not_hold(self):
        # A process can hold the admission's token without its descriptor, as each module's process
        # qk unittest started under qk admit did. Passed on, that closed descriptor stopped a lane
        # from starting.
        closed = next(fd for fd in range(200, 1000) if not is_open(fd))
        token = json.dumps({"schemaVersion": 1, "locks": [{"fd": closed, "path": str(self.root / "slot0"), "nonce": "outer"}]})
        # Unadmitted, as the lanes were before every lane was admitted (2026-11-07): an admitted lane checks the token.
        self.configure({"one": {"command": [sys.executable, "-c", "print('Ran 1 test')"], "minimumTests": 1,
                                "resource": "self"},
                        "two": {"command": [sys.executable, "-c", "print('Ran 1 test')"], "minimumTests": 1}})
        for lane in ["one"]:
            with self.subTest(lane), patch.dict(os.environ, {"QUEUEKEEPER_RESOURCE_TOKEN": token}):
                status, output = self.run_lane(lane)
                self.assertEqual(status, 0, output)
                self.assertNotIn("did not start", output)

    def test_a_groups_arguments_name_the_lanes_of_it_to_run_and_the_rest_are_recorded_as_not_selected(self):
        """vocaro/queuekeeper#289: the merge queue runs only the lanes of a group whose inputs a batch changes."""
        ran = self.root / "ran"
        def touch(name): return {"command": [sys.executable, "-c", f"open({str(ran)!r}, 'a').write({name!r})"]}
        self.configure({"left": touch("L"), "right": touch("R"), "both": {"parallel": ["left", "right"], "jobs": 2}})
        folder = self.root / ".build/queuekeeper/both"
        # An earlier whole run's log of the lane left out must not stand beside this run's receipt.
        self.assertEqual(self.run_lane("both")[0], 0)
        self.assertEqual(sorted(ran.read_text()), ["L", "R"])
        ran.unlink()
        status, output = self.run_lane("both", "--", "right")
        self.assertEqual(status, 0, output)
        self.assertEqual(ran.read_text(), "R")
        self.assertIn("NOT SELECTED left", output)
        self.assertIn("PASS right", output)
        receipt = json.loads((folder / "source.json").read_text())
        self.assertEqual((receipt["notSelected"], receipt["jobs"], receipt["parallel"]), (["left"], 1, ["left", "right"]))
        own = json.loads((folder / "lanes/left.json").read_text())
        self.assertEqual((own["status"], own["outcome"]), (0, parallel.NOT_SELECTED))
        self.assertIn("left not run: this run of the group selects right alone", (folder / "lanes/left.log").read_text())
        # Naming them all is the whole group.
        ran.unlink()
        status, output = self.run_lane("both", "--", "left", "right")
        self.assertEqual((status, sorted(ran.read_text())), (0, ["L", "R"]), output)
        self.assertNotIn("notSelected", json.loads((folder / "source.json").read_text()))

    def test_a_group_takes_no_arguments_and_serial_needs_a_group(self):
        self.configure({"one": {"command": [sys.executable, "-c", "pass"]}, "group": {"parallel": ["one"]}})
        for arguments in (["group", "--", "x"], ["--expect", "1", "group"], ["--serial", "one"]):
            with self.subTest(arguments):
                self.assertEqual(self.run_lane(*arguments)[0], 2)
        self.assertFalse((self.root / ".build/queuekeeper/group").exists())

    def test_a_group_names_runnable_lanes_and_holds_their_heaviest_resource(self):
        command = {"command": ["true"]}
        lanes = {"one": command, "two": command, "heavy": {**command, "resource": "heavy"},
                 "screen": {**command, "resource": "heavy", "foreground": True}}
        invalid = [{"parallel": []}, {"parallel": ["one", "one"]}, {"parallel": ["missing"]},
                   {"parallel": ["one", "inner"]}, {"parallel": ["one"], "resource": "self"},
                   {"parallel": ["heavy"], "resource": "heavy", "foreground": True},
                   {"parallel": ["screen"], "resource": "heavy"}, {"parallel": ["one", "two"], "jobs": 0},
                   {"parallel": ["one", "two"], "jobs": 3}, {"parallel": ["one"], "command": ["true"]},
                   {"parallel": ["one"], "buildHost": True}, {"parallel": ["one"], "minimumTests": 1}]
        for group in invalid:
            with self.subTest(group):
                self.configure({**lanes, "inner": {"parallel": ["one"]}, "group": group})
                self.assertEqual(self.run_lane("group")[0], 2)
        # A group that gives buildHost, which has been removed, is refused for it, true or false.
        for value in [True, False]:
            with self.subTest(buildHost=value):
                self.configure({**lanes, "group": {"parallel": ["heavy", "one"], "resource": "exclusive",
                                                   "buildHost": value}})
                status, said = self.run_lane("group")
                self.assertEqual(status, 2, said)
                self.assertIn("queuekeeper.json gives group \"buildHost\", which has been removed", said)
        # The positive controls, the second the group above without buildHost.
        # A group that gives no resource is heavy, as its lanes are (the owner's decision, 2026-11-07).
        for group in ({"parallel": ["one", "two"], "jobs": 1}, {"parallel": ["heavy", "one"], "resource": "exclusive"},
                      {"parallel": ["heavy"]}):
            with self.subTest(group), contextlib.redirect_stderr(StringIO()) as error:
                self.configure({**lanes, "group": group})
                cli.load(self.root)
            self.assertEqual(error.getvalue(), "")


class HandUpTests(unittest.TestCase):
    """A lane nested in another copies its results/ into the outer lane's."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inner, self.outer = self.root / "suites/results", self.root / "gate/results"
        (self.inner / "ios-tests/simulator-tests").mkdir(parents=True)
        (self.inner / "ios-tests/simulator-tests/iPhone-1.log").write_text("✔ Test \"t\" passed after 0.7 seconds.\n")
        self.outer.mkdir(parents=True)

    def hand_up(self, results=None, outer=None):
        environment = {} if outer is False else {parallel.RESULTS_VARIABLE: str(outer or self.outer)}
        return parallel.hand_up(results or self.inner, "suites", environment)

    def test_a_nested_lanes_results_go_into_the_outer_lanes_under_its_name(self):
        self.assertEqual(self.hand_up(), self.outer / "suites")
        self.assertIn("passed after 0.7", (self.outer / "suites/ios-tests/simulator-tests/iPhone-1.log").read_text())
        # Again, over what an earlier copy left, as a gate that runs its suites twice would.
        (self.inner / "ios-tests/simulator-tests/iPhone-2.log").write_text("second\n")
        self.assertEqual(self.hand_up(), self.outer / "suites")
        self.assertEqual(sorted(p.name for p in (self.outer / "suites/ios-tests/simulator-tests").iterdir()),
                         ["iPhone-1.log", "iPhone-2.log"])

    def test_nothing_is_copied_outside_a_lane_from_an_empty_results_or_into_its_own(self):
        self.assertIsNone(self.hand_up(outer=False))
        empty = self.root / "empty/results"
        empty.mkdir(parents=True)
        self.assertIsNone(self.hand_up(results=empty))
        self.assertIsNone(self.hand_up(results=self.root / "absent"))
        # The lane's own results/, or a group's lane's folder inside them, is not another lane's.
        self.assertIsNone(self.hand_up(outer=self.inner))
        self.assertIsNone(self.hand_up(outer=self.inner / "ios-tests"))
        self.assertEqual(list(self.outer.iterdir()), [])


if __name__ == "__main__":
    unittest.main()


class Options(unittest.TestCase):
    """qk unittest's options are defined once, in its parser, and each has a role that tells the worker's flake rerun
    and lane coverage what to make of it (vocaro/queuekeeper#259)."""
    def test_every_option_of_the_parser_has_a_role_and_every_role_an_option(self):
        dests = [action.dest for action in parallel.unittest_options()]
        self.assertEqual(sorted(dests), sorted(parallel.UNITTEST_ROLES),
                         "give each new option of qk unittest its role in parallel.UNITTEST_ROLES")
        self.assertLessEqual(set(parallel.UNITTEST_ROLES.values()), {"suite", "shape", "pace", "selection"})

    def test_the_runner_parses_with_the_parser_the_readers_read(self):
        args = parallel.unittest_parser().parse_args(["-s", "tests", "--fail-fast", "-k", "x", "test_a"])
        self.assertEqual((args.start_directory, args.fail_fast, args.selectors, args.names), ("tests", True, ["x"], ["test_a"]))
        self.assertEqual(merge_queue.rerun_command(["qk", "unittest", "-s", "tests", "--check-clean"]),
                         ["qk", "unittest", "-s", "tests", "--check-clean", "-j", "1", "-v"])
        self.assertNotIn("-h", [option for action in parallel.unittest_options() for option in action.option_strings])


class RecursivePreflightTests(unittest.TestCase):
    def test_nested_modules_are_checked_before_import_with_distinct_relative_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "host_isolation.py").touch()
            for owner in ("apple", "unity"):
                folder = root / owner
                folder.mkdir()
                (folder / "__init__.py").touch()
                (folder / "test_same.py").write_text("raise RuntimeError('must never import')\n")
            lines = parallel.refusals(root)
            self.assertEqual(len(lines), 1)
            self.assertIn("apple/test_same.py, unity/test_same.py must import host_isolation", lines[0])
            self.assertIn("apple/test_same.py must import host_isolation", parallel.refusals(root / "apple")[0])
            self.assertEqual(parallel.refusals(root, ["test_other.py"]), [])
            (root / "apple/test_same.py").write_text("def broken(:\n")
            self.assertIn("apple/test_same.py does not parse", parallel.refusals(root)[0])

    def test_a_nested_isolated_suite_runs_in_shards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "host_isolation.py").touch()
            (root / "component").mkdir()
            (root / "component/__init__.py").touch()
            (root / "component/test_nested.py").write_text(
                "import host_isolation\nimport unittest\nclass Passing(unittest.TestCase):\n    def test_ok(self): pass\n")
            done = subprocess.run([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(root),
                                   "component.test_nested"], cwd=root, capture_output=True, text=True,
                                  env=host_isolation.reduced(), timeout=stretched(60))
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            self.assertIn("1 tests (0 skipped)", done.stdout)
            # Starting directly in a component still imports its suite package and the shared bootstrap.
            done = subprocess.run([sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(root / "component"),
                                   "component.test_nested"], cwd=root, capture_output=True, text=True,
                                  env=host_isolation.reduced(), timeout=stretched(60))
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            self.assertIn("1 tests (0 skipped)", done.stdout)
