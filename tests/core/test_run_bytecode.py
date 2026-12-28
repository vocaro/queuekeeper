"""The bytecode folder of a `qk unittest` run goes when the run ends, and that of a killed run with the next one
(vocaro/queuekeeper#717)."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module
from host_isolation import stretched

from queuekeeper import offload_host, parallel, processes

QK = Path(__file__).resolve().parents[2] / "scripts/qk"


class Folder(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.suite, self.temporary = base / "suite", base / "temporary"
        self.suite.mkdir()
        self.temporary.mkdir()

    def left(self):
        return sorted(path.name for path in self.temporary.glob(f"{parallel.BYTECODE_PREFIX}*"))

    def folder(self, name):
        path = self.temporary / name
        path.mkdir()
        (path / "module.pyc").touch()
        return path


class Runs(Folder):
    def start(self, body):
        """qk unittest on one module whose test runs body, in a session and a temporary directory of its own."""
        (self.suite / "test_one.py").write_text(
            "import os, pathlib, time, unittest\nHERE = pathlib.Path(__file__).resolve().parent\n"
            "class One(unittest.TestCase):\n    def test_one(self):\n" +
            textwrap.indent(textwrap.dedent(body), " " * 8))
        runner = subprocess.Popen([sys.executable, str(QK), "unittest", "--unadmitted", "-s", str(self.suite)],
                                  cwd=self.suite, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={"PATH": "/usr/bin:/bin", "TMPDIR": str(self.temporary)}, start_new_session=True)
        self.addCleanup(lambda: runner.poll() is None and (runner.kill(), runner.wait()))
        return runner

    def wait_for(self, predicate, what):
        deadline = time.monotonic() + stretched(60)
        while not predicate():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def hung(self):
        """A run whose test hangs for as long as the file it makes, started, is there: at most as long as its suite."""
        started = self.suite / "started"
        started.unlink(missing_ok=True)
        runner = self.start("""
            (HERE / "started").touch()
            while (HERE / "started").exists(): time.sleep(0.05)
        """)
        self.wait_for(lambda: started.exists() or runner.poll() is not None, "the hung test never started")
        self.assertIsNone(runner.poll(), "qk unittest ended before the hung test started")
        return runner

    def test_a_run_that_a_signal_stops_deletes_its_folder(self):
        # A stopped run ends by the signal inside processes.forwarding_signals, before any block further out ends.
        for number in processes.STOP_SIGNALS:
            with self.subTest(signal=number.name):
                runner = self.hung()
                self.assertEqual(len(self.left()), 1)
                runner.send_signal(number)
                self.assertEqual(runner.wait(timeout=stretched(60)), -number)
                self.assertEqual(self.left(), [])

    def test_the_next_run_deletes_the_folder_of_a_killed_one_once_its_test_process_has_ended_too(self):
        runner = self.hung()
        runner.kill()
        runner.wait()
        kept = self.left()
        self.assertEqual(len(kept), 1)
        # The test's process outlives the run, and still uses the folder.
        self.assertEqual(self.start("pass").wait(timeout=stretched(60)), 0)
        self.assertEqual(self.left(), kept)
        (self.suite / "started").unlink()

        def swept():
            # The lock goes when the test's process ends, which takes it a moment.
            self.assertEqual(self.start("pass").wait(timeout=stretched(60)), 0)
            return not self.left()
        self.wait_for(swept, "the killed run's folder was never deleted")


class Sweep(Folder):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.temporary)))
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        born = offload_host.born_of(child.pid)
        child.communicate(b"\n")
        self.ended = f"{parallel.BYTECODE_PREFIX}{child.pid}-{born}-"
        self.born = offload_host.born_of(os.getpid())

    def test_only_a_folder_whose_run_has_ended_goes(self):
        self.folder(f"{self.ended}gone")
        # This process's PID, as a process that had it before this one started would have named its folder.
        self.folder(f"{parallel.BYTECODE_PREFIX}{os.getpid()}-{self.born - 86400 * 3 - 1}-reused")
        kept = [self.folder(name).name for name in (
            f"{parallel.BYTECODE_PREFIX}{os.getpid()}-{self.born}-running",
            f"{parallel.BYTECODE_PREFIX}ab12_x9z",      # from before the name said whose it is
            f"{parallel.BYTECODE_PREFIX}{'9' * 40}-{'9' * 40}-unreadable")]
        parallel.sweep_bytecode()
        self.assertEqual(self.left(), sorted(kept))

    def test_a_folder_that_a_process_of_the_ended_run_holds_stays_until_it_lets_go(self):
        path = self.folder(f"{self.ended}held")
        held = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(held, fcntl.LOCK_SH)
            parallel.sweep_bytecode()
            self.assertTrue((path / "module.pyc").exists())
        finally: os.close(held)
        parallel.sweep_bytecode()
        self.assertEqual(self.left(), [])

    def test_a_link_and_what_it_names_stay(self):
        target = self.folder("elsewhere")
        (self.temporary / f"{self.ended}link").symlink_to(target)
        parallel.sweep_bytecode()
        self.assertTrue((target / "module.pyc").exists())
        self.assertEqual(self.left(), [f"{self.ended}link"])

    def test_a_sweep_that_fails_or_takes_too_long_does_not_stop_the_run(self):
        path = self.folder(f"{self.ended}gone")
        with patch.object(parallel, "SWEEP_SECONDS", -1): parallel.sweep_bytecode()
        self.assertTrue(path.exists())
        for failing in (patch.object(os, "scandir", side_effect=PermissionError),
                        patch.object(parallel.resources, "ended", side_effect=OSError)):
            with failing: parallel.sweep_bytecode()
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
