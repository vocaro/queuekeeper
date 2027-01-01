"""The stall monitor over a `qk android emulator-tests` lane (vocaro/queuekeeper#655): real supervision of the runner's
own part for one emulator, over a stand-in pool, emulator and adb. The stand-in emulator is a real process, started by
the runner as the real one is, with a child that does its work; the CPU readings are ps's.

StoppedLanes stops the whole runner, main() with the real pool, over an SDK of the test's own (vocaro/queuekeeper#683)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import processes
from queuekeeper_android import cargo, sdk, settings
from queuekeeper_android.emulators import avd, pool as emulator_pool
from queuekeeper_mobile import devices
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


# The SDK's emulator: it listens on its console port and does nothing more until `adb emu kill` asks it to end, which
# takes it longer than the supervisor's grace. SIGTERM would end it at once, and is recorded.
SDK_EMULATOR = """#!{python}
import os, select, signal, socket, sys, time
from pathlib import Path
here, port = Path({here!r}), int(sys.argv[sys.argv.index("-port") + 1])
name = sys.argv[sys.argv.index("-avd") + 1]
def signaled(*_):
    (here / "signaled").touch()
    os._exit(1)
signal.signal(signal.SIGTERM, signaled)
asked, ask = os.pipe()
signal.signal(signal.SIGUSR1, lambda *_: os.write(ask, b"x"))
console = socket.create_server(("127.0.0.1", port))
(here / "starting").write_text(f"{{os.getpid()}} {{port}} {{name}}")
(here / "starting").replace(here / "running")
select.select([asked], [], [], 120)
time.sleep({shutdown})
(here / "running").unlink()
"""
# The SDK's adb: it lists that emulator while its process runs, and hangs in the command that scenario names.
SDK_ADB = """#!{python}
import os, signal, sys, time
from pathlib import Path
here, hangs, words = Path({here!r}), {hangs!r}, " ".join(sys.argv[1:])
try:
    pid, port, name = (here / "running").read_text().split()
    os.kill(int(pid), 0)
except OSError: pid = None
if words == "devices -l":
    print("List of devices attached")
    if pid: print(f"emulator-{{port}} device")
    raise SystemExit
if not pid: raise SystemExit("device offline")
if hangs in words:
    if hangs == "am instrument":
        for line in ("class=a.Tests", "test=hangs", "numtests=1"): print("INSTRUMENTATION_STATUS: " + line)
        print("INSTRUMENTATION_STATUS_CODE: 1", flush=True)
    (here / "part").write_text(str(os.getpid()))
    (here / "part").replace(here / "hanging")
    time.sleep(120)
elif words.endswith("emu kill"): os.kill(int(pid), signal.SIGUSR1)
elif words.endswith("emu avd name"): print(name)
elif words.endswith("sys.boot_completed"): print(1)
elif words.endswith("ro.product.cpu.abilist"): print("arm64-v8a")
elif words.endswith("pm path android"): print("package:android")
elif words.endswith("pm list instrumentation"): print("instrumentation:a.test/a.Runner (target=a)")
"""
SDK_RUNNER = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from queuekeeper_android import cargo, emulator_tests, sdk
from queuekeeper_android.emulators import avd
here, port, options = Path(sys.argv[1]), int(sys.argv[2]), ["--pool", "Demo", "--owner", "session-a"]
# Let the pool choose at launch. Spread concurrent runners out below the ephemeral ports and above the ports
# a real adb server looks for. The first pair is already busy.
base = 10000 + 2 * (os.getpid() % 19000)
with patch.object(avd, "PORTS", (port, *range(base, base + 128, 2))), patch.object(sdk, "DEFAULTS", ()), \\
        patch.object(emulator_tests.Run, "build", return_value=(here / "app.apk", here / "tests.apk")):
    raise SystemExit(cargo.main([*options, "test"], here) if sys.argv[3:] == ["cargo"] else
                     emulator_tests.main([*options, "--logs", str(here / "logs")], here))
"""


class Reached(processes.TimedOut):
    """The runner has reached the phase a test stops it in."""


class StoppedLanes(unittest.TestCase):
    MEMBER = "Demo_Pixel_8_API_36_1"

    def setUp(self):
        # Beside the test's own device record, since the pool copies its template by cloning.
        self.here = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ["QUEUEKEEPER_DEVICE_RECORD"].rsplit("/devices/", 1)[0]))).resolve()
        for name in ("running", "hanging"): self.addCleanup(self.end, name)
        template = self.here / "avd/Demo_Pixel_8_API_36_template.avd"
        template.mkdir(parents=True)
        avd.write_ini(template / "config.ini", {"image.sysdir.1": "system-images/android-36/google_apis/arm64-v8a/",
                                                "hw.device.name": "pixel_8"})
        avd.write_ini(template.with_suffix(".ini"), {"path": str(template)})
        (template / emulator_pool.WARMED).write_text("{}")
        self.record = devices.Record(self.here / "record.json")

    def end(self, name):
        """Kill the stand-in that wrote the file name, if one still runs, and wait for it to go."""
        with contextlib.suppress(OSError):
            pid = int((self.here / name).read_text().split()[0])
            deadline = time.monotonic() + stretched(30)
            while time.monotonic() < deadline:
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.05)

    def environment(self, hangs):
        for path, text in (("platform-tools/adb", SDK_ADB), ("emulator/emulator", SDK_EMULATOR)):
            tool = self.here / "sdk" / path
            tool.parent.mkdir(parents=True, exist_ok=True)
            host_isolation.executable(tool, text.format(python=sys.executable, here=str(self.here), hangs=hangs,
                                                        shutdown=2))
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
                       "ANDROID_HOME": str(self.here / "sdk"), "ANDROID_AVD_HOME": str(self.here / "avd"),
                       "QUEUEKEEPER_DEVICE_RECORD": str(self.here / "record.json")}
        for name in ("QUEUEKEEPER_RESULTS_DIR", "ANDROID_SDK_ROOT", *sdk.NDK_VARIABLES):
            environment.pop(name, None)
        return environment

    def command(self, *words):
        # Another process can take either port of the first pair before the pool starts.
        busy = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        port = busy.getsockname()[1] & ~1
        return [sys.executable, "-c", SDK_RUNNER, str(self.here), str(port), *words]

    def stopped(self, hangs, *words, **options):
        """Run the runner as a lane that hangs in the adb command hangs until options stop it; (the error, its log)."""
        log = self.here / "run.log"
        with contextlib.redirect_stderr(StringIO()) as errors:
            try:
                status = processes.run(self.command(*words), cwd=self.here, log_path=log,
                                       progress_path=self.here / "progress.json", env=self.environment(hangs),
                                       kill_after=0.5, **{"timeout": stretched(90), **options})
            except processes.TimedOut as error:
                return error, log.read_text()
        self.fail(f"runner exited {status} before it was stopped\n{errors.getvalue()}\n{log.read_text()}")

    def assertReleased(self, log):
        entry = self.record.entry(self.MEMBER)
        self.assertIsNotNone(entry, log)
        self.assertEqual(devices.condition(entry), "released", log)
        self.assertFalse((self.here / "running").exists(), log)
        self.assertFalse((self.here / "signaled").exists(), "the stop reached the emulator, not the runner alone")
        return entry

    def test_a_lane_stopped_for_a_stall_releases_its_member_though_that_outlasts_the_grace(self):
        error, log = self.stopped("am instrument", stall={"seconds": BOUND, "action": "stop"})
        self.assertIsInstance(error, processes.Stalled, log)
        self.assertEqual(self.assertReleased(log)["run"], "Stopped while testing pixel_8")

    def test_a_lane_stopped_in_an_install_or_a_boot_releases_its_member_and_takes_no_other(self):
        for hangs in ("install", "sys.boot_completed"):
            with self.subTest(hangs=hangs):
                (self.here / "hanging").unlink(missing_ok=True)
                error, log = self.stopped(hangs, stop_when=lambda: Reached("stopped by the test")
                                          if (self.here / "hanging").exists() else None)
                self.assertIsInstance(error, Reached, log)
                self.assertReleased(log)
                self.assertEqual(set(self.record.load()["devices"]), {self.MEMBER})

    def test_a_stopped_cargo_run_releases_its_member(self):
        tools = self.here / "sdk/ndk/29.0.1/toolchains/llvm/prebuilt/darwin-x86_64/bin"
        tools.mkdir(parents=True)
        (self.here / "sdk/ndk/29.0.1/source.properties").write_text("Pkg.Revision = 29.0.1\n")
        for prefix, _ in cargo.TARGETS.values():
            host_isolation.executable(tools / f"{prefix}{settings.CARGO['api']}-clang", "#!/bin/sh\n")
        host_isolation.executable(self.here / "cargo", '#!/bin/sh\n"$CARGO_TARGET_AARCH64_LINUX_ANDROID_RUNNER" /bin/echo\n')
        with patch.dict(os.environ, {"CARGO": str(self.here / "cargo"), cargo.DEBUG: "0"}):
            os.environ.pop("CARGO_BUILD_TARGET", None)
            error, log = self.stopped(" shell cd ", "cargo", stop_when=lambda: Reached("stopped by the test")
                                      if (self.here / "hanging").exists() else None)
        self.assertIsInstance(error, Reached, log)
        self.assertIn(str(self.here / "sdk/ndk/29.0.1"), log)
        self.assertEqual(self.assertReleased(log)["run"], "Ran qk android cargo test")

    def test_a_killed_run_s_member_stays_held_while_its_emulator_runs_and_the_next_take_then_releases_it(self):
        with (self.here / "run.log").open("w") as log:
            runner = subprocess.Popen(self.command(), cwd=self.here, stdout=log, stderr=log,
                                      env=self.environment("am instrument"))
        try:
            deadline = time.monotonic() + stretched(60)
            while not (self.here / "hanging").exists():
                self.assertIsNone(runner.poll(), (self.here / "run.log").read_text())
                self.assertLess(time.monotonic(), deadline, "the runner did not reach its tests")
                time.sleep(0.05)
        finally:
            runner.kill()
            runner.wait()
        entry, said = self.record.entry(self.MEMBER), []
        ports = range(entry["port"], entry["port"] + 2, 2)
        pool = emulator_pool.Pool("Demo", "session-b", record=self.record, folder=self.here / "avd", said=said.append)
        with patch.object(avd, "PORTS", ports), \
                patch.dict(os.environ, self.environment("nothing")):
            pool.collect()
            self.assertEqual(self.record.entry(self.MEMBER), entry)
            self.assertIn("its emulator still runs", said[-1])
            os.kill(int((self.here / "running").read_text().split()[0]), 0)
            self.end("running")
            # What the killed run left hanging names the serial, so the member is still in use.
            pool.collect()
            self.assertEqual(self.record.entry(self.MEMBER), entry)
            self.assertIn(f"PID {(self.here / 'hanging').read_text()} still names", said[-1])
            self.end("hanging")
            pool.collect()
        self.assertEqual(self.record.entry(self.MEMBER)["recovery"]["by"], "emulator-pool take")


if __name__ == "__main__":
    unittest.main()
