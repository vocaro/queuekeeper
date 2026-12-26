"""The stall monitor over a `qk android emulator-tests` lane (vocaro/queuekeeper#655): real supervision of the runner's
own part for one emulator, over a stand-in pool, emulator and adb. The stand-in emulator is a real process, started by
the runner as the real one is, with a child that does its work; the CPU readings are ps's."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import host_isolation  # noqa: F401
from queuekeeper import processes
from host_isolation import stretched

# The bound of these lanes, and how long each phase of the runner lasts when it outlasts that bound.
BOUND, OUTLASTS = 3, 8

# `adb -s SERIAL shell am instrument ...`: reports a test that never ends (hung), or one each second (reports).
ADB = """
import sys, time
mode, seconds = sys.argv[1], int(sys.argv[2])
def report(test, code):
    for line in ("class=a.Tests", "test=" + test, "numtests=" + str(seconds if mode == "reports" else 1)):
        print("INSTRUMENTATION_STATUS: " + line, flush=True)
    print("INSTRUMENTATION_STATUS_CODE: %d" % code, flush=True)
if mode == "hung":
    report("hangs", 1)
    time.sleep(120)
for number in range(seconds):
    report("t%d" % number, 1)
    time.sleep(1)
    report("t%d" % number, 0)
print("INSTRUMENTATION_CODE: -1", flush=True)
"""
BURN = """
import time
end = time.monotonic() + 120  # wall-clock: how long the busy stand-in lives if nothing stops it, not a wait
while time.monotonic() < end: pass
"""

# The runner: Run.part itself, with a pool whose emulator it starts as a child in a process group of its own.
RUNNER = r"""
import json, os, signal, subprocess, sys, time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from queuekeeper_android import emulator_tests

here = Path(sys.argv[1])
scenario = json.loads(sys.argv[2])
BURN = (here / "burn.py").read_text()
EMULATOR = "import subprocess, sys, time\n" + (
    "subprocess.Popen([sys.executable, '-c', sys.argv[1]])\n" if scenario["busy"] else "") + "time.sleep(120)\n"

class Pool:
    def __init__(self, *arguments, **options): pass
    def take(self, *arguments, **options):
        emulator = subprocess.Popen([sys.executable, "-c", EMULATOR, BURN], start_new_session=True)
        (here / "emulator").write_text(str(emulator.pid))
        time.sleep(scenario.get("boot", 0))
        return SimpleNamespace(key="member", serial="emulator-5554", process=emulator)
    def release(self, lease, **options):
        os.killpg(lease.process.pid, signal.SIGKILL)
        lease.process.wait()

def prepare(run, kind, serial, built):
    time.sleep(scenario.get("install", 0))
    return "package", "runner"

args = SimpleNamespace(logs=here / "logs", pool="Example", owner="Test", image="image", kinds={"pixel": "pixel"},
                       keep_state=False, boot_timeout=60, record_coverage=None, shards=1, tests=[], arguments={},
                       test_timeout=90)
args.logs.mkdir()
run = emulator_tests.Run(args, here)
built = Future()
built.set_result(("app.apk", "tests.apk"))
popen = subprocess.Popen
def adb(command, **options):
    if command[0] == "adb":
        command = [sys.executable, str(here / "adb.py"), scenario["mode"], str(scenario.get("seconds", 1))]
    return popen(command, **options)
with patch.object(emulator_tests.emulator_pool, "Pool", Pool), patch.object(emulator_tests.Run, "prepare", prepare), \
        patch.object(emulator_tests.sdk, "tool", return_value="adb"), \
        patch.object(emulator_tests.sdk, "environment", return_value=dict(os.environ)), \
        patch.object(emulator_tests.subprocess, "Popen", adb):
    run.part("pixel", built)
    # What outlasts the bound once the tests have ended: the emulator alone, as while it shuts down.
    if scenario.get("after"):
        again = Pool().take()
        time.sleep(scenario["after"])
        Pool().release(again)
raise SystemExit(run.statuses.get("pixel", 9))
"""


class EmulatorStalls(unittest.TestCase):
    def lane(self, here, **scenario):
        """Run RUNNER as a lane whose stall monitor stops it after BOUND quiet seconds; (its status or the error that
        ended it, the monitor's last record, the lane's log)."""
        (here / "adb.py").write_text(ADB)
        (here / "burn.py").write_text(BURN)
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
        environment.pop("QUEUEKEEPER_RESULTS_DIR", None)
        with contextlib.redirect_stderr(StringIO()):
            try:
                result = processes.run([sys.executable, "-c", RUNNER, str(here), json.dumps(scenario)], cwd=here,
                                       log_path=here / "run.log", progress_path=here / "progress.json",
                                       env=environment, stall={"seconds": BOUND, "action": "stop"},
                                       timeout=stretched(60), kill_after=0.5)
            except (processes.Stalled, processes.TimedOut) as error:
                result = error
        return result, json.loads((here / "progress.json").read_text()), (here / "run.log").read_text()

    def test_a_hung_test_is_stopped_at_the_bound_though_its_emulator_keeps_using_cpu(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, recorded, log = self.lane(here, mode="hung", busy=True)
            self.assertIsInstance(result, processes.Stalled, f"{result}\n{log}")
            self.assertGreaterEqual(recorded["quietSeconds"], BOUND)
            self.assertEqual(recorded["testReports"], [str(here / "logs/pixel.log")])
            self.assertIn(int((here / "emulator").read_text()), recorded["idleProcesses"])
            # The emulator and what it started, neither of them counted.
            self.assertEqual(len(recorded["idleProcesses"]), 2)
            self.assertFalse(set(recorded["idleProcesses"]) & {each["pid"] for each in recorded["processes"]})

    def test_results_that_keep_arriving_are_progress_while_the_lanes_log_says_nothing(self):
        for busy in (False, True):
            with self.subTest(busy=busy), tempfile.TemporaryDirectory() as directory:
                here = Path(directory).resolve()
                result, recorded, log = self.lane(here, mode="reports", seconds=OUTLASTS, busy=busy)
                self.assertEqual(result, 0, log)
                self.assertLess(recorded["maximumQuietSeconds"], BOUND)

    def test_a_slow_boot_and_install_count_the_emulators_cpu_as_before(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, recorded, log = self.lane(here, mode="reports", seconds=1, busy=True, boot=OUTLASTS,
                                              install=OUTLASTS)
            self.assertEqual(result, 0, log)
            self.assertLess(recorded["maximumQuietSeconds"], BOUND)

    def test_an_emulators_cpu_counts_again_once_the_tests_have_ended(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, recorded, log = self.lane(here, mode="reports", seconds=1, busy=True, after=OUTLASTS)
            self.assertEqual(result, 0, log)
            self.assertLess(recorded["maximumQuietSeconds"], BOUND)
            self.assertNotIn("testReports", recorded)


if __name__ == "__main__":
    unittest.main()
