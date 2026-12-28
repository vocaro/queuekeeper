"""Build an Android app's instrumented tests once and run them on several members of the project's emulator pool
side by side: `qk android emulator-tests --device pixel_8 --device pixel_tablet`.

Gradle's connectedAndroidTest runs on whichever devices adb lists, another agent's emulator among them, and builds
again for each invocation. This builds the app and its test APK once, with the project's Gradle wrapper, then gives
each device kind, or each shard of one, an emulator of its own from the pool (emulators/pool.py), installs both APKs
there and runs `am instrument -r -w`, reading each test's outcome as it streams (instrumentation.py).

- `--shards N` spreads one kind's test classes over N emulators, packed by how long each class took in the last run
  (queuekeeper_mobile.shards). The classes are listed once, on the first emulator, with the runner's `log` option,
  which lists the tests without running them.
- `--repeat N` runs the whole set N times on fresh emulators, from the one build.
- `--record-coverage FOLDER` records which functions each test class enters, for a lane's function map (coverage.py,
  vocaro/queuekeeper#492): the build has JaCoCo coverage on, and the first kind runs each class in an instrumentation
  of its own, whose execution file goes into FOLDER. The other kinds run as they do without it. It takes no `--shards`,
  `--repeat`, `--class` or `--skip-class`.
- `--skip-class CLASS` leaves a test class out, as the runner's `notClass` argument does (repeatable). The merge queue
  passes it for a lane that sets `testMap`: one for each class of the recorded map that a batch's changes do not reach
  (vocaro/queuekeeper#492). It names the classes to leave out, never the ones to run, so a class the map has never seen runs.
- Each kind's outcome is reported separately, on a line lane_results counts: `Executed N tests, with K tests skipped`.
  The run fails when any kind failed, and is unmeasured when any was: a boot past its limit, an instrumentation that
  died with a test running, or a run that ran no test measures nothing.

Each kind's tests and their outcomes and seconds are kept in the lane's results/, as emulator-tests/KIND.json, beside
the log. A lane reports the per-test outcomes, their totals and the adb exit status when it finishes, after bringing
its results back from another Mac.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from queuekeeper import lane_results, processes
from queuekeeper.parallel import RESULTS_VARIABLE, combined, outcome
from queuekeeper.resources import process_start
from queuekeeper_mobile import devices as device_record, shards
from queuekeeper_mobile.results import Tested, case_line, counted as counts_of, elapsed, replay, totals_line, write_kept
from queuekeeper_mobile.runner import RunBase
from . import adb, android_platform, coverage, instrumentation, sdk, settings  # noqa: F401 -- switches the platform on
from .emulators import pool as emulator_pool

KEPT = "emulator-tests"
KEPT_BY = "qk android emulator-tests"
TIMINGS = "timings.json"
BUILD_TIMEOUT = 3600
TEST_TIMEOUT = 3600
LISTING_TIMEOUT = 600
UNLISTED = "the test classes could not be listed, so no test ran"
INSTRUMENTATION = re.compile(r"instrumentation:(?P<package>[\w.]+)/(?P<runner>[\w.$]+) \(target=(?P<target>[\w.]+)\)")


class Run(RunBase):
    producer = KEPT_BY

    def __init__(self, args, root):
        super().__init__(args.logs.resolve())
        self.args, self.root = args, root
        self.targets = {}      # serial -> the package the tests instrument, the app
        self.listing_failed = False
        self.recorded = None   # the recording of coverage this run made, or None

    @property
    def statuses(self):
        return self.results

    # The build.
    def build(self):
        """(app APK, test APK) the build wrote, or None after saying why there are none."""
        android, args = self.args.android, self.args
        directory = (self.root / android["directory"]).resolve()
        wrapper = directory / "gradlew"
        if not wrapper.exists():
            self.say(f"FAIL build: {directory} has no gradlew; android.directory names the Gradle project's folder")
            return None
        variant = android["variant"]
        capital = variant[:1].upper() + variant[1:]
        module = ":" + android["module"]
        # No daemon: one left running is the run's leftover process, which its supervision stops a minute later.
        command = [str(wrapper), "-p", str(directory), "--no-daemon", f"{module}:assemble{capital}",
                   f"{module}:assemble{capital}AndroidTest", *android["gradleArguments"]]
        if args.record_coverage:
            # JaCoCo on in the app the tests run against, from an init script that is not in the project's own files.
            script = self.logs / "coverage.init.gradle"
            script.write_text(coverage_script())
            command += ["--init-script", str(script)]
        log = self.logs / "build.log"
        self.say(f"BUILD {module} {variant} and its instrumented tests; log: {log}")
        started = time.time()
        try:
            status = processes.run(command, cwd=directory, log_path=log, timeout=BUILD_TIMEOUT,
                                   env=sdk.environment())
        except processes.TimedOut:
            status = f"a timeout after {BUILD_TIMEOUT}s"
        if status != 0:
            self.say(f"FAIL build: status {status}; log: {log}",
                     *("    " + line for line in log.read_text(errors="replace").splitlines()[-40:]))
            return None
        # Gradle leaves the APKs of an up-to-date build as they were, so the newest of each are this build's.
        outputs = directory / android["module"].replace(":", "/") / "build/outputs/apk"
        fresh = list(outputs.rglob("*.apk"))
        tests = sorted((path for path in fresh if "androidTest" in path.relative_to(outputs).parts),
                       key=lambda path: path.stat().st_mtime)
        apps = sorted((path for path in fresh if "androidTest" not in path.relative_to(outputs).parts
                       and "unsigned" not in path.name), key=lambda path: path.stat().st_mtime)
        if not tests or not apps:
            self.say(f"FAIL build: it wrote no {'test ' if not tests else ''}APK under {outputs}")
            return None
        self.say(f"BUILT {apps[-1].name} and {tests[-1].name} in {round(time.time() - started)}s")
        return apps[-1], tests[-1]

    # One emulator's part.
    def prepare(self, kind, serial, built):
        """Install both APKs on serial; (test package, runner), or None after reporting why not."""
        app, test = built
        try:
            adb.install(serial, app, stoppable=True)
            adb.install(serial, test, test=True, stoppable=True)
            listed = adb.shell(serial, "pm", "list", "instrumentation", timeout=60, stoppable=True)
        except adb.Failed as error:
            self.finish(kind, 1, f"the APKs could not be installed: {error}")
            return None
        found = [match for match in INSTRUMENTATION.finditer(listed)]
        own = [match for match in found if match.group("package") == self.package(test, found)]
        if not own:
            self.finish(kind, 1, f"no instrumentation of {test.name} is listed on {serial}")
            return None
        self.targets[serial] = own[0].group("target")
        return own[0].group("package"), own[0].group("runner")

    def package(self, test, found):
        """The test APK's package: by aapt2 when the SDK has it, else the one instrumentation whose package ends in
        .test, as Gradle names a test APK's by default."""
        try:
            tools = sorted((sdk.root() or Path("/nonexistent")).glob("build-tools/*/aapt2"))
            if tools:
                done = subprocess.run([str(tools[-1]), "dump", "packagename", str(test)], capture_output=True,
                                      text=True, timeout=60)
                if done.returncode == 0 and done.stdout.strip(): return done.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        tested = [match.group("package") for match in found if match.group("package").endswith(".test")]
        return tested[0] if len(tested) == 1 else None

    def instrument(self, kind, serial, package, runner, *, tests=(), log, extra=None, idle=()):
        """Run the instrumentation on serial, keeping its output in log as it streams; the run
        (instrumentation.Run) and the exit status of adb, or None when it passed its limit. A stop of this run ends it
        and raises processes.Interrupted.

        While it runs, the lane's stall monitor watches log, and leaves out the CPU of the processes of idle, the
        emulator's (emulator_processes), which runs on whether or not a test does (processes.reporting)."""
        words = instrumentation.command(package, runner, tests=tests, arguments={**self.args.arguments, **(extra or {})})
        command = [sdk.tool("adb"), "-s", serial, "shell", *words]
        run = instrumentation.Run()
        # A line at a time, so that each test's report reaches the file, and the monitor, as it arrives.
        with log.open("w", buffering=1) as stream, processes.reporting(log, idle), \
                subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 errors="replace", env=sdk.environment()) as process, \
                adb.ended_by_stop(process, f"{kind}'s tests"):
            expired = threading.Event()
            def stop():
                expired.set()
                process.kill()
            timer = threading.Timer(self.args.test_timeout, stop)
            timer.start()
            try:
                for line in process.stdout:
                    stream.write(line)
                    run.feed(line, at=time.monotonic())
            finally:
                timer.cancel()
            status = process.wait()
        run.close(at=time.monotonic())
        return run, (None if expired.is_set() else status)

    def listed(self, serial, package, runner):
        """The test classes, listed once, on the first emulator to ask, or None when the listing failed: what it did
        not reach is unknown, so no part of the run may pass on it."""
        with self.listing_lock:
            if self.listing_failed: return None
            if self.listing is not None: return self.listing
            log = self.logs / "listing.log"
            words = instrumentation.command(package, runner, arguments={**self.args.arguments, "log": "true"})
            try:
                text = adb.run(["shell", *words], serial=serial, timeout=LISTING_TIMEOUT, stoppable=True).stdout
            except adb.Failed as error:
                self.listing_failed = True
                self.say(f"LISTING failed: {error}")
                return None
            log.write_text(text)
            listed = instrumentation.parse(text)
            if listed.crashed or not listed.finished:
                self.listing_failed = True
                self.say(f"LISTING failed: {listed.crashed or 'the runner did not finish it'}; log: {log}")
                return None
            self.listing = sorted({case["test"].split("#")[0] for case in listed.tests})
            self.say(f"LISTED {len(listed.tests)} tests in {len(self.listing)} classes; log: {log}")
            return self.listing

    def none_listed(self):
        """Why no shard has a test to run: the lane passes without one, so its log says what left them all out."""
        skipped = self.args.skipped
        if not skipped: return "no test ran: the runner listed no test class"
        return (f"no test ran: with the {len(skipped)} {'class' if len(skipped) == 1 else 'classes'} left out by "
                "--skip-class, as the merge queue does from the lane's function map (testMap), no test class was left")

    def part(self, kind, built, shard=None):
        """Take an emulator, run kind's tests or its shard's share on it, and release it."""
        args = self.args
        pool = emulator_pool.Pool(args.pool, args.owner, logs=self.logs / "emulators",
                                  said=lambda text: self.say(f"POOL {kind}: {text}"), alone=True)
        try:
            lease = pool.take(args.image, args.kinds[kind], purpose=f"qk android emulator-tests {kind}",
                              keep_state=args.keep_state, boot_timeout=args.boot_timeout)
        except (TimeoutError, RuntimeError, OSError, ValueError, device_record.Refused, sdk.Missing) as error:
            return self.finish(kind, lane_results.UNMEASURED, f"no emulator booted, so no test ran: {error}")
        try:
            if built.result() is None: return self.finish(kind, 1, "not tested: the build failed")
            prepared = self.prepare(kind, lease.serial, built.result())
            if prepared is None: return None
            package, runner = prepared
            selection = list(args.tests)
            if args.record_coverage and shard is None and kind == next(iter(args.kinds)):
                return self.record(kind, lease, package, runner)
            if shard is not None:
                classes = self.listed(lease.serial, package, runner)
                if classes is None: return self.finish(kind, lane_results.UNMEASURED, UNLISTED)
                timings = self.read_timings(TIMINGS)
                selection = shards.packed(classes, timings, args.shards)[shard]
                if not selection:
                    # No tests are this part's: it leaves no record, and counts none.
                    if kind in self.records: self.records.pop(kind).drop()
                    return self.finish(kind, 0, "its share of the classes is empty" if classes else self.none_listed())
            log = self.logs / f"{kind}.log"
            self.say(f"TEST {kind} on {lease.key} ({lease.serial}); log: {log}")
            started = time.monotonic()
            run, status = self.instrument(kind, lease.serial, package, runner, tests=selection, log=log,
                                          idle=emulator_processes(lease))
            self.result(kind, run, status, log, elapsed(started))
        finally:
            stopped = processes.requested() is not None
            pool.release(lease, outcome=f"Stopped while testing {kind}" if stopped else f"Tested {kind}")

    def record(self, kind, lease, package, runner):
        """Run each test class of the app in an instrumentation of its own with JaCoCo on, and keep each one's
        execution file in the recording folder (coverage.py). The classes' outcomes are the kind's, as one run's."""
        args, serial = self.args, lease.serial
        target = self.targets[serial]
        folder = args.record_coverage
        folder.mkdir(parents=True, exist_ok=True)
        classes = self.listed(serial, package, runner)
        if classes is None: return self.finish(kind, lane_results.UNMEASURED, UNLISTED)
        merged, statuses, files = instrumentation.Run(finished=True), [], {}
        log = self.logs / f"{kind}.log"
        self.say(f"TEST {kind} on {lease.key} ({serial}), one instrumentation for each of {len(classes)} classes, "
                 f"recording coverage; log: {log}")
        started = time.monotonic()
        with log.open("w") as stream:
            for index, test in enumerate(classes):
                name = f"{index:04d}.ec"
                # The app data directory exists even when an app has never called getFilesDir().
                remote = f"qk-{name}"
                try:
                    cleared = adb.run(["shell", "run-as", target, "rm", "-f", remote], serial=serial,
                                      check=False, stoppable=True).returncode == 0
                except adb.Failed:
                    cleared = False
                part = self.logs / f"{kind}-{index:04d}.log"
                run, status = self.instrument(kind, serial, package, runner, tests=[test], log=part,
                                              idle=emulator_processes(lease),
                                              extra={"coverage": "true", "coverageFile": f"/data/data/{target}/{remote}"})
                stream.write(part.read_text(errors="replace"))
                merged.tests += run.tests
                merged.finished = merged.finished and run.finished
                merged.crashed = merged.crashed or run.crashed
                statuses.append(status)
                if not cleared:
                    self.say(f"RECORD {test}: could not clear its old coverage file")
                    continue
                try:
                    data = adb.run(["exec-out", "run-as", target, "cat", remote], serial=serial, text=False,
                                   timeout=120, stoppable=True).stdout
                except adb.Failed as error:
                    self.say(f"RECORD {test}: its coverage could not be read: {error}")
                    continue
                # exec-out can return a diagnostic as stdout with a successful exit status.
                if data.startswith(b"\x01\xc0\xc0"):
                    (folder / name).write_bytes(data)
                    files[test] = name
                else:
                    self.say(f"RECORD {test}: no JaCoCo execution data was written")
        status = None if any(each is None for each in statuses) else next((each for each in statuses if each), 0)
        self.result(kind, merged, status, log, elapsed(started))
        if self.statuses.get(kind) == 0:
            self.recorded = {"version": 1, "root": str(self.root), "classes": {test: files.get(test) for test in classes},
                             "classfiles": [str(path) for path in coverage.classfile_folders(self.root, args.android)]}

    def result(self, kind, run, status, log, seconds):
        kept = self.keep(kind, run, status, seconds)
        self.tested[kind] = tested(run, f"the tests exceeded {self.args.test_timeout}s" if status is None else None,
                                   [] if kept is None else [{"kind": "tests", "path": f"{KEPT}/{kind}.json"}])
        with self.lock:
            for case in run.tests:
                if case["seconds"] is not None:
                    unit = case["test"].split("#")[0]
                    self.seconds[unit] = self.seconds.get(unit, 0) + case["seconds"]
        ran, skipped, failed, unmeasured = run.counts()
        counted = run.summary()
        if status is None:
            return self.finish(kind, lane_results.UNMEASURED, f"the tests exceeded {self.args.test_timeout}s; "
                               f"{counted}", log, seconds)
        if failed:
            names = [case["test"] for case in run.tests if case["outcome"] == "failed"]
            self.finish(kind, 1, counted, log, seconds)
            return self.say_part(kind, *(f"    FAILED {name}" for name in names[:50]))
        if run.crashed or unmeasured or not run.complete:
            why = run.crashed or "the instrumentation did not report every test it announced"
            return self.finish(kind, lane_results.UNMEASURED, f"{counted}; {why}", log, seconds)
        if ran - skipped == 0:
            return self.finish(kind, lane_results.UNMEASURED, f"no test ran ({counted})", log, seconds)
        self.finish(kind, 0, counted, log, seconds)

    def keep(self, kind, run, status, seconds):
        """Keep the part's tests in the lane's results/; the file, or None when nothing was kept."""
        results = os.environ.get(RESULTS_VARIABLE)
        if not results: return None
        folder = Path(results) / KEPT
        try:
            return write_kept(folder, kind, KEPT_BY, status, seconds, crashed=run.crashed, tests=run.tests)
        except OSError as error:
            self.say(f"queuekeeper emulator-tests: {kind}'s results were not kept in {folder}: {error}")
            return None


def emulator_processes(lease):
    """{PID: start} of the emulator this run started for lease; what it starts is taken with it. Empty for one
    it did not start, which is not among the lane's processes, and for one whose start cannot be read, whose CPU then
    counts as any other's."""
    process = getattr(lease, "process", None)
    if process is None or process.poll() is not None: return {}
    try: start = process_start(process.pid)
    except OSError: return {}
    return {process.pid: start} if start else {}


def tested(run, stopped, artifacts):
    """What an instrumentation run came to, as a part's record counts it (queuekeeper_mobile.results.Tested).
    stopped says why the run was stopped, if it was."""
    why = stopped or run.crashed or (None if run.complete else
                                     "the instrumentation did not report every test it announced")
    failed = tuple({"name": case["test"]} for case in run.tests if case["outcome"] == "failed")
    unmeasured = tuple({"name": case["test"], "reason": case.get("reason")}
                       for case in run.tests if case["outcome"] == "unmeasured")
    return Tested(counts_of(run.tests), failed, unmeasured, tuple(artifacts), why)


def coverage_script():
    """A Gradle init script that turns on JaCoCo coverage for the instrumented tests of every Android module's build
    types, as `enableAndroidTestCoverage true` in the module's own file would, so that the project's files stay as
    they are."""
    return ("allprojects {\n"
            "  plugins.withId('com.android.application') {\n"
            "    extensions.getByName('android').buildTypes.configureEach { enableAndroidTestCoverage = true }\n"
            "  }\n"
            "  plugins.withId('com.android.library') {\n"
            "    extensions.getByName('android').buildTypes.configureEach { enableAndroidTestCoverage = true }\n"
            "  }\n"
            "}\n")


def report(results, out=print):
    """Print emulator-test records from this lane's returned results, including a group's members."""
    replay(results, KEPT, KEPT_BY, report_lines, out)


def report_lines(record):
    """What to print of one kept record: a line per test case and the totals, under its part."""
    kind, tests = record["run"], record["tests"]
    lines = [case_line(kind, case) for case in tests] or [f"{kind}: no test outcomes recorded"]
    if crashed := record.get("crashed"): lines.append(f"{kind}: {crashed}")
    status = record.get("status")
    adb_status = f"adb exit status {status}" if type(status) is int else "adb exit status unavailable"
    return [*lines, f"{kind}: {totals_line(tests)} ({adb_status})"]


def parse(argv, project):
    parser = argparse.ArgumentParser(prog="qk android emulator-tests", description=__doc__.split("\n\n")[0],
                                     epilog=__doc__.split("\n\n", 1)[1], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device", action="append", default=[], metavar="PROFILE",
                        help=f"a hardware profile to test on, as avdmanager names it (repeatable; default "
                             f"{emulator_pool.DEVICE})")
    parser.add_argument("--image", default=emulator_pool.IMAGE, help=f"the system image (default {emulator_pool.IMAGE})")
    parser.add_argument("--shards", type=int, default=1, help="emulators per profile, sharing its classes")
    parser.add_argument("--repeat", type=int, default=1, help="run the whole set this many times, from one build")
    parser.add_argument("--class", dest="tests", action="append", default=[], metavar="CLASS[#METHOD]",
                        help="run only these tests (repeatable)")
    parser.add_argument("--skip-class", dest="skipped", action="append", default=[], metavar="CLASS",
                        help="leave this test class out, as the runner's notClass does (repeatable)")
    parser.add_argument("--record-coverage", type=Path, default=None, metavar="FOLDER",
                        help="record each test class's JaCoCo coverage in FOLDER, for a lane's function map")
    parser.add_argument("--argument", action="append", default=[], metavar="KEY=VALUE",
                        help="an instrumentation argument, as am instrument -e takes it (repeatable)")
    parser.add_argument("--boot-timeout", type=float, default=emulator_pool.BOOT_TIMEOUT)
    parser.add_argument("--test-timeout", type=float, default=TEST_TIMEOUT)
    parser.add_argument("--keep-state", action="store_true", help="boot members as their last holder left them")
    parser.add_argument("--pool", default=None, help="the pool's name (default: emulatorPool in queuekeeper.json)")
    parser.add_argument("--owner", default=device_record.default_owner())
    parser.add_argument("--logs", type=Path, default=Path(".build/queuekeeper/emulator-tests"))
    args = parser.parse_args(argv)
    if args.shards < 1 or args.repeat < 1: parser.error("--shards and --repeat are at least 1")
    if args.shards > 1 and args.tests: parser.error("--shards packs every class; it takes no --class")
    if args.record_coverage and (args.shards > 1 or args.repeat > 1 or args.tests or args.skipped):
        parser.error("--record-coverage records a whole run of one emulator: it takes no --shards, --repeat, --class "
                     "or --skip-class")
    try:
        args.arguments = dict(pair.split("=", 1) for pair in args.argument)
    except ValueError:
        parser.error("--argument takes KEY=VALUE")
    if args.skipped:
        # The runner takes the classes to leave out as one list, which also filters its listing for --shards.
        args.arguments["notClass"] = ",".join(dict.fromkeys([*filter(None, args.arguments.get("notClass", "").split(",")),
                                                             *args.skipped]))
    try:
        config = json.loads((project / "queuekeeper.json").read_text())
    except (OSError, ValueError):
        config = {}
    args.android = settings.configured(config)
    args.pool = args.pool or config.get("emulatorPool")
    if not args.pool: parser.error("name the pool: emulatorPool in queuekeeper.json, or --pool")
    if not args.owner: parser.error(f"name the session: --owner, or {device_record.OWNER}")
    return args


def main(argv, project=None):
    root = Path(project or Path.cwd()).resolve()
    args = parse(argv, root)
    args.logs.mkdir(parents=True, exist_ok=True)
    profiles = args.device or [emulator_pool.DEVICE]
    statuses = []
    rounds = [list(shards.parts(profiles, repeat=repeat + 1 if args.repeat > 1 else None,
                                shard_count=args.shards if args.shards > 1 else None))
              for repeat in range(args.repeat)]
    with adb.stops_carried_out(), ThreadPoolExecutor(max_workers=1) as builder:
        run = Run(args, root)
        # Every round's parts, so that a series stopped early leaves those it did not reach unfinished.
        run.begin([label for parts in rounds for _, label, _ in parts],
                  repeats=args.repeat if args.repeat > 1 else None)
        records = run.records
        built = builder.submit(run.build)
        for repeat, parts in enumerate(rounds):
            run = Run(args, root) if repeat else run
            run.records = records
            args.kinds = {label: profile for profile, label, _ in parts}
            with ThreadPoolExecutor(max_workers=len(parts)) as workers:
                for done in [workers.submit(run.part, label, built, shard) for _, label, shard in parts]: done.result()
            run.keep_timings(TIMINGS)
            statuses.extend(run.statuses.get(label, 1) for _, label, _ in parts)
    status = combined(statuses)
    if args.record_coverage and status == 0 and run.recorded:
        (args.record_coverage / coverage.MANIFEST).write_text(json.dumps(run.recorded, indent=1) + "\n")
    print(f"queuekeeper emulator-tests: {outcome(status)}", flush=True)
    return status
