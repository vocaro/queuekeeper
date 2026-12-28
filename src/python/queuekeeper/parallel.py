"""Independent work side by side: a lane group's lanes, and a unittest suite's modules in processes
of their own.

A lane group runs inside the one admission its own lane took, as nested work does, so its lanes
take no slot of their own. Each lane writes its own log and receipt and keeps its own outcome; the
group fails when any lane failed, and is otherwise unmeasured when any lane was.
"""
import argparse
import ast
import concurrent.futures
import contextlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import fnmatch
import glob
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from . import count_history, function_map, function_recorder, git_state, interpreters, lane_record, lane_results, lane_timing, \
    offload_host, plugins, processes, resources, progress, run_progress, shims

# Lines of a failed lane's log printed under its result.
TAIL = 40
# Limit what one group's skip evidence adds to the results sent from another Mac.
SKIP_ARTIFACT_BYTES = 2 * 1024 * 1024
# Processes `qk unittest` runs at a time unless --jobs says otherwise.
DEFAULT_JOBS = 4
# unittest's own exit status for a run that found no tests (Python 3.12 and later).
NO_TESTS = 5
# Seconds one test process of `qk unittest` or `qk apple xctest` may run before it is stopped and left
# unmeasured, unless --timeout says otherwise: a backstop for a hang, which would otherwise hold the
# whole run until its lane's limit. More than twice the slowest of the toolkit's own, test_remote's
# 817 s at one-minute load averages of 100 to 280 on this Mac (2026-10-31).
PROCESS_LIMIT = 1800
# The variable that gives a lane's command the absolute path of its results/ directory, which `qk run` empties
# before each run and brings back from another Mac.
RESULTS_VARIABLE = lane_record.RESULTS_VARIABLE
LANE_VARIABLE = "QUEUEKEEPER_LANE"
# The variable that gives a lane's command the reporter for Node's test runner that this Queuekeeper ships, as a file:
# URL, which `node --test-reporter` imports whatever characters the path holds. It is set on the Mac that runs the lane,
# so it names that Mac's copy (vocaro/queuekeeper#668).
NODE_REPORTER_VARIABLE = "QUEUEKEEPER_NODE_REPORTER"
NODE_REPORTER = Path(__file__).resolve().with_name("node_test_reporter.mjs")
# Set in each test process qk unittest starts, so that a suite's shared setup can tell that run from a bare `python3 -m
# unittest`, which takes no slot (tests/host_isolation.py, vocaro/queuekeeper#36).
SHARD_VARIABLE = "QUEUEKEEPER_UNITTEST_PROCESS"
# Where such a process writes what unittest's result held (REPORTING); it unsets it before a test module loads.
REPORT_VARIABLE = "QUEUEKEEPER_UNITTEST_REPORT"
# What qk unittest repeats after its summary, so that output cut by `tail` still says why each test failed
# (historical issue 264): at most this many failures, each name and reason at most this many characters. Together
# they stay well under the TAIL lines a failed lane shows, and that lane's summary stays among them.
REASONS_SHOWN = 20
REASON_WIDTH = 300
# What a --fail-fast run's verdict adds, after what failed, once a failed test failed again alone and the run stopped
# without the rest, and what it calls the processes that stop left. The merge queue reads it: such a run's failed
# tests are blamed as any are, but a batch whose failures all pass alone gates again rather than land, as the rest of
# its suite never ran (merge_queue.failed_tests, Worker.rerun).
STOPPED = "STOPPED: "
HALTED = "stopped after a failed test failed again alone"
CHECKOUT_FAILURE = "checkout cleanliness (see the paths or check error above)"
# The outcome a lane group with "failFast" gives a lane that its first failed lane stopped or kept from starting, which
# has no status of its own and no verdict on the commits; and the line the group's output then ends with before its
# verdict, naming that failed lane. The merge queue reads the receipts: a batch whose failure passes alone gates again
# rather than land, as the stopped lanes never finished (Worker.read_group, Worker.rerun; vocaro/queuekeeper#256).
CUT_SHORT = "cut short"
# A lane's outcome in its receipt when a run of its group was asked to leave it out (lanes' unselected).
NOT_SELECTED = "not selected"
GROUP_STOPPED = "STOPPED: the group stopped at "
# Seconds the git command that finds a --fail-fast run's failure history may take (history_place).
GIT_SECONDS = 30
# The file in a repository's common git directory that keeps when each test a --fail-fast run saw fail last failed,
# by suite, and how long and how many of them it keeps (record_failures).
HISTORY_FILE = "queuekeeper-unittest-failures.json"
HISTORY_DAYS = 14
HISTORY_MOST = 500


def outcome(status):
    return "PASS" if status == 0 else "UNMEASURED" if status == lane_results.UNMEASURED else \
        "NOT RUN" if status == resources.BUSY else "FAIL"


def verdict_of(status):
    """A lane's outcome as its receipt records it: a lane that exited resources.BUSY was not run, for a reason of its
    host's such as a locked screen, and says nothing of the commits (vocaro/queuekeeper#200)."""
    return "passed" if status == 0 else "unmeasured" if status == lane_results.UNMEASURED else \
        "not run" if status == resources.BUSY else "failed"


def lane_timeout(lane, arguments=()):
    """The direct lane's command limit, scaled by the requested number of repeats."""
    return lane.get("timeout", processes.DEFAULT_LIMIT) * (lane_results.repeats_asked(arguments) or 1)


def combined(statuses):
    """1 when any status failed, else resources.BUSY when any was not run for its host's reason, such as a locked
    screen, else UNMEASURED when any was unmeasured, else 0. A lane that was not run says nothing of the commits, so
    the group gives no verdict rather than failing them (vocaro/queuekeeper#200)."""
    if any(status not in (0, lane_results.UNMEASURED, resources.BUSY) for status in statuses): return 1
    if resources.BUSY in statuses: return resources.BUSY
    return lane_results.UNMEASURED if lane_results.UNMEASURED in statuses else 0


def results_environment(directory, base=None, *, lane=None):
    """Give a lane's command its results directory, made if missing, what a test runner needs to record its counts
    there, and its configured name when known."""
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    environment = {**(os.environ if base is None else base), RESULTS_VARIABLE: str(directory),
                   lane_record.RUN_VARIABLE: lane_record.run_token(),
                   NODE_REPORTER_VARIABLE: NODE_REPORTER.as_uri()}
    if lane is not None:
        environment[LANE_VARIABLE] = lane
    return environment


def hand_up(results, lane, environment=None, logs=None, outcome_lines=None):
    """Copy a nested lane's results/ into results/LANE/ of the lane it runs inside, which RESULTS_VARIABLE
    names in environment (os.environ), and return that folder, or None when there is nothing to copy or
    no lane outside it. A gate whose script runs `qk run --here suites` then brings the suites' lanes'
    results, such as each iOS shard's per-test lines, back with its own dispatch from another Mac and
    keeps them by commit with its receipt.

    A retry of a nested lane replaces it: the lane-result records in results/LANE/ of an earlier run that did not pass
    are superseded, and those of one that passed stay (lane_record.supersede), as its other files do. logs names each folder of results ("" for results itself, a
    group's lane's name for its own) with the log it was printed in, of which outcome_lines gives what a record for
    the whole lane accounts for in the outer log (lane_record.nested_whole_lane)."""
    outer = (os.environ if environment is None else environment).get(RESULTS_VARIABLE)
    if not outer: return None
    results, outer = Path(results).resolve(), Path(outer).resolve()
    # A lane's own results/, or one inside them, is not another lane's to copy into.
    if outer == results or results in outer.parents or outer in results.parents: return None
    target = outer / lane
    try:
        if target.is_dir(): lane_record.supersede(target)
        if not results.is_dir() or not any(results.iterdir()): return None
        shutil.copytree(results, target, symlinks=True, dirs_exist_ok=True)
        new = [target / path.relative_to(results)
               for path in sorted(results.rglob(f"{lane_record.FOLDER}/*.json"))]
        lane_record.handed_up(new)
        for folder, log in (logs or {}).items():
            own = [path for path in new if path.parent == target / folder / lane_record.FOLDER]
            if not own: continue
            said = outcome_lines(log.read_text(errors="replace")) if log.is_file() else []
            lane_record.nested_whole_lane(own, said)
    except OSError as error:
        print(f"queuekeeper: {lane}'s results were not copied into {outer}: {error}", file=sys.stderr, flush=True)
        return None
    return target


def keep_skip_evidence(results_directory, skipped):
    """File bounded private evidence among the group's results, leaving only its basename in the receipt."""
    payload = json.dumps({"schemaVersion": 1, "members": skipped}, separators=(",", ":"), sort_keys=True) + "\n"
    if len(payload) > SKIP_ARTIFACT_BYTES:
        print("queuekeeper: this group's skip evidence exceeds the artifact size limit", file=sys.stderr, flush=True)
        return None
    artifact = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".queuekeeper-group-skips-",
                                         suffix=".json", dir=results_directory, delete=False) as output:
            artifact = Path(output.name)
            output.write(payload)
        return artifact.name
    except OSError as error:
        if artifact is not None:
            with contextlib.suppress(OSError): artifact.unlink()
        print(f"queuekeeper: this group's skip evidence could not be kept: {error}", file=sys.stderr, flush=True)
        return None


def lanes(root, members, directory, jobs, judge, receipt, on_stop=None, results_directory=None, fail_fast=False,
          pace=None, unselected=(), record_skips=False, timing_project=None, stop_when=None, stall_policy=None):
    """Run members, (name, lane) pairs, jobs at a time, each with its log at directory/NAME.log and
    its receipt at directory/NAME.json, and return the combined status. judge(name, lane, status, log) is
    a lane's status from its command's and its log, raising ValueError for a run that executed too
    few tests. With results_directory, the group's results/, each lane's command finds results/NAME/ in
    RESULTS_VARIABLE, so that what it writes there comes back with the group's from another Mac.
    With record_skips, a passing whole group's reported skip details follow the same results path.

    With timing_project, members that cannot all run at once are scheduled by their medians on this Mac,
    longest first, with unmeasured members ahead of them. startOrder in the receipt lists the scheduling order.

    Every lane runs to its own end, however the others end. A stop reaches every running lane and
    starts none of the rest; once all have ended the stop is raised, or the uncertainty of a lane
    whose processes were not seen to end, which keeps the admission's guard. A lane that a stop or
    that uncertainty ended has its receipt too, with no status.

    With fail_fast, the first lane that fails ends the rest instead: each lane still running is stopped as its
    timeout would stop it, SIGTERM and then SIGKILL, and none of the rest starts. Each has a receipt whose outcome is
    CUT_SHORT, with no status, which the group's verdict leaves out, and the group's receipt names the failed lane in
    stoppedAt and the others in cutShort (vocaro/queuekeeper#256).

    With pace, pace(name, lane) is a lane's lane_timing.Pace as it starts, or None, which supervise asks as it runs
    (vocaro/queuekeeper#284): past its fail threshold the lane fails, and a pass adds its time to its history. A lane
    that its own timeout, stall bound or fail threshold stops shows its own notice (lane_timing.notice) in its log
    and the group's output.

    stop_when is a stop condition shared by all members, such as a confirmed screen lock on their Mac.
    stall_policy selects each member's own quiet bound on this Mac; without it only explicit stall settings apply.

    unselected, (name, lane) pairs, are the group's lanes this run was asked to leave out, as the merge queue asks
    for those whose inputs a batch does not change (vocaro/queuekeeper#289). Each has a log and a receipt that say
    so, in place of an earlier run's, with status 0 and the outcome NOT_SELECTED, and the group's receipt names them
    in notSelected: none is run, and none counts in the group's status.
    """
    directory.mkdir(parents=True, exist_ok=True)
    results, skipped, lock, started = {}, {}, threading.Lock(), time.monotonic()
    # Set once a lane fails, under fail_fast, with that lane's name first in failed.
    cut, failed = (threading.Event() if fail_fast else None), []

    def because():
        return f"not run or not finished: {failed[0]} failed first, and the group stops at its first failed lane"

    def say(*lines):
        with lock: print(*lines, sep="\n", flush=True)

    def conclude(name, lane, log, began, status, verdict, detail, timing=None, screen_after=None):
        """Record a lane's end in the group's receipt and in its own, beside its log, with the tests
        its log counts, so that its counts read from its files wherever they are copied."""
        seconds = round(time.monotonic() - began)
        output = log.read_text(errors="replace") if log.exists() else ""
        measured = lane_record.measure(output, None if results_directory is None else results_directory / name)
        found, by_part = measured.counted, count_history.by_part(measured.apart)
        result = {"status": status, "outcome": verdict, "seconds": seconds, "log": str(log),
                  "executedTests": None if found is None else found[0] - found[1],
                  "skippedTests": None if found is None else found[1], **({"testsByPart": by_part} if by_part else {}),
                  **({"error": detail} if detail else {}),
                  **({"timing": timing} if timing else {})}
        if verdict not in (NOT_SELECTED, CUT_SHORT) and results_directory is not None:
            if pythons := interpreters.of_lane(results_directory / name, lane["command"]): result["pythons"] = pythons
        if screen_after is not None: result["screenAfter"] = screen_after
        if verdict != NOT_SELECTED and (observation := progress.recorded(log.with_suffix(".progress.json"))):
            result["stall"] = observation
        if verdict != NOT_SELECTED: result.update(lane_timing.timeout_exclusion_fields())
        results[name] = result
        if record_skips and results_directory is not None and verdict == "passed" and found and found[1]:
            skipped[name] = lane_results.skip_evidence(output, found[1])
        # The log's name, not its path: the receipt is read beside it, on another Mac too.
        (directory / f"{name}.json").write_text(json.dumps(
            {"lane": name, "command": lane["command"], **result, "log": log.name}, indent=2) + "\n")
        return seconds

    def cut_short(name, lane, log, began):
        """Record a lane that the group's first failure stopped or kept from starting."""
        seconds = conclude(name, lane, log, began, None, CUT_SHORT, because())
        say(f"CUT SHORT {name} ({seconds}s): {log}", f"    {because()}")

    def one(name, lane):
        log = directory / f"{name}.log"
        log.with_suffix(".progress.json").unlink(missing_ok=True)
        began = time.monotonic()
        if cut is not None and cut.is_set():
            # Its log says so, rather than an earlier run's staying beside this run's receipt.
            log.write_text(f"queuekeeper: {name} {because()}\n")
            return cut_short(name, lane, log, began)
        say(f"RUN {name}")
        timed, notice = pace(name, lane) if pace is not None else None, None
        screen_after = None
        try:
            env = shims.environment(results_environment(results_directory / name, lane=name)
                                    if results_directory is not None else os.environ, root)
            try:
                status = processes.run(lane["command"], cwd=root, log_path=log,
                                       timeout=lane.get("timeout", processes.DEFAULT_LIMIT),
                                       on_stop=on_stop, cancel=cut,
                                       pace=timed if timed is not None and timed.active() else None,
                                       **({"stop_when": stop_when} if stop_when is not None else {}),
                                       stall=stall_policy(name, lane) if stall_policy else lane.get("stall"),
                                       progress_path=(results_directory / name / "progress.json"
                                          if results_directory is not None else log.with_suffix(".progress.json"))
                                          if "stall" in lane else None,
                                       env=env)
            finally:
                if results_directory is not None: lane_record.settle(env)
            # A member that ended by itself past its own target warns, as it would alone (vocaro/queuekeeper#367).
            if timed is not None: timed.said_ended(log)
            status = judge(name, lane, status, log.read_text(errors="replace"))
        except processes.Canceled:
            # Only the group's first failure cancels a lane.
            return cut_short(name, lane, log, began)
        except processes.TooSlow as error:
            # Past its own fail threshold over its timing baseline it fails: it became that much slower.
            status, detail = 1, str(error)
            notice = lane_timing.notice_line(name, lane, "timing fail threshold")
        except processes.ScreenLocked as error:
            status, detail, screen_after = lane_results.UNMEASURED, str(error), error.reading
        except processes.DisplayAsleep as error:
            status, detail = lane_results.UNMEASURED, str(error)
        except processes.TimedOut as error:
            # A lane's timeout is its backstop, so a run a busy host slowed past it is unmeasured.
            status, detail = lane_results.UNMEASURED, str(error)
            if not isinstance(error, processes.OutOfSpace):
                stalled = isinstance(error, processes.Stalled)
                notice = lane_timing.notice_line(name, lane, "stall bound" if stalled else "timeout", stalled)
        except processes.NotStarted as error:
            status, detail = 2, str(error)
        except ValueError as error:
            status, detail = 2, str(error)
        except BaseException as error:
            # A stop, or processes not seen to end, leaves the lane with no status of its own.
            stopped = isinstance(error, processes.Interrupted)
            seconds = conclude(name, lane, log, began, None, "stopped" if stopped else "failed-or-interrupted",
                               str(error))
            say(f"{'STOPPED' if stopped else 'UNCERTAIN'} {name} ({seconds}s): {log}", f"    {error}")
            raise
        else:
            detail = None
        # At the end of its log, which the tail below shows.
        if notice is not None:
            with contextlib.suppress(OSError), log.open("a") as written: written.write(notice + "\n")
        timing = {**timed.summary(), "seconds": round(time.monotonic() - timed.began, 1)} \
            if timed is not None and timed.summary() is not None else None
        # A passing member is one more in its own timing history on this Mac (lane_timing).
        if timed is not None and status == 0: timed.passed()
        seconds = conclude(name, lane, log, began, status, verdict_of(status), detail, timing, screen_after)
        if cut is not None and outcome(status) == "FAIL":
            with lock:
                if not cut.is_set(): failed.append(name)
                cut.set()
        lines = [f"{outcome(status)} {name} ({seconds}s, status {status}): {log}"]
        if detail: lines.append(f"    {detail}")
        if outcome(status) != "PASS":
            lines += ["    " + line for line in log.read_text(errors="replace").splitlines()[-TAIL:]] if log.exists() else []
        say(*lines)

    for name, lane in unselected:
        log = directory / f"{name}.log"
        log.write_text(f"queuekeeper: {name} not run: this run of the group selects "
                       f"{', '.join(member for member, _lane in members)} alone\n")
        conclude(name, lane, log, time.monotonic(), 0, NOT_SELECTED, None)
        say(f"NOT SELECTED {name}")
    scheduled = members
    if timing_project is not None and jobs < len(members):
        try:
            entries = lane_timing.read()

            def priority(member):
                baseline = lane_timing.baseline(timing_project, member[0], entries)
                # An unmeasured lane might be long. Stable sorting keeps list order for ties.
                return float("inf") if baseline is None else baseline["median"]

            scheduled = sorted(members, key=priority, reverse=True)
        except Exception:  # noqa: BLE001 - an unreadable history gives no scheduling advice, as with lane_timing.Pace
            pass
    receipt["startOrder"] = [name for name, _lane in scheduled]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(one, name, lane) for name, lane in scheduled]
    failures = [future.exception() for future in futures if future.exception() is not None]
    receipt["lanes"] = results
    if unselected: receipt["notSelected"] = [name for name, _lane in unselected]
    if failures:
        uncertain = [error for error in failures if not isinstance(error, processes.Interrupted)]
        raise uncertain[0] if uncertain else failures[0]
    stopped = [name for name, _lane in members if results[name]["outcome"] == CUT_SHORT]
    if stopped: receipt.update(stoppedAt=failed[0], cutShort=stopped)
    status = combined([results[name]["status"] for name, _lane in members if name not in stopped])
    if status == 0 and skipped and not unselected:
        if artifact := keep_skip_evidence(results_directory, skipped): receipt["skipEvidence"] = artifact
    width = max(len(name) for name, _lane in [*members, *unselected])
    say(f"Lane times (wall-clock {round(time.monotonic() - started)}s, {jobs} at a time):",
        *(f"  {name:<{width}}  {results[name]['seconds']:>6}s  "
          f"{'CUT SHORT' if name in stopped else outcome(results[name]['status'])}" for name, _lane in members),
        *(f"  {name:<{width}}  {'':>6}   NOT SELECTED" for name, _lane in unselected),
        *([f"{GROUP_STOPPED}{failed[0]}'s failure; not run or not finished: {', '.join(stopped)}"] if stopped else []),
        outcome(status))
    return status


def flattened(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite): yield from flattened(test)
        else: yield test


class OriginLoader(unittest.TestLoader):
    """A TestLoader that records, by each test's id(), the module discovery loaded it from: the
    test's own module, or the one whose load_tests loaded the test's module itself."""
    def __init__(self):
        super().__init__()
        self.origins, self.depth = {}, 0

    def loadTestsFromModule(self, module, *args, **kwargs):
        self.depth += 1
        try: suite = super().loadTestsFromModule(module, *args, **kwargs)
        finally: self.depth -= 1
        if not self.depth:
            for test in flattened(suite): self.origins.setdefault(id(test), module.__name__)
        return suite


def loaded_from(module, folders):
    """Whether module was loaded from a file or package folder under one of folders."""
    places = [getattr(module, "__file__", None), *(getattr(module, "__path__", None) or ())]
    return any(isinstance(place, str) and (place == folder or place.startswith(folder.rstrip(os.sep) + os.sep))
               for place in places for folder in folders)


@contextlib.contextmanager
def tree_imports(roots):
    """While discovery imports the modules of the tree under test, whose folders are roots: no plugin folder outside
    them on the import path, and none of the modules loaded from one, as a shard's own process has neither. A linked
    worktree's plugins load from its main checkout (config.load_project_plugins), so a package that is both the project's
    and a plugin's was otherwise the main checkout's copy, cached, and a test module importing a module or name
    only the tree under test has failed to import here though it imports in its shard (vocaro/queuekeeper#240). The
    plugins' own copies come back afterwards, for their hooks, which still run the main checkout's code."""
    # Never the folder this Queuekeeper runs from, whose modules are running this.
    roots = [Path(root).resolve() for root in (*roots, Path(__file__).resolve().parents[1])]
    foreign = [folder for folder in plugins.FOLDERS
               if not any(Path(folder).resolve().is_relative_to(root) for root in roots)]
    if not foreign:
        yield
        return
    path = list(sys.path)
    evicted = {name: module for name, module in list(sys.modules.items()) if loaded_from(module, foreign)}
    for name in evicted: del sys.modules[name]
    sys.path[:] = [entry for entry in sys.path if entry not in foreign]
    try: yield
    finally:
        # What discovery added to the path stays, after what was there; the tree's copies of the evicted packages go.
        sys.path[:] = path + [entry for entry in sys.path if entry not in path]
        packages = {name.split(".", 1)[0] for name in evicted}
        for name in [name for name in sys.modules if name.split(".", 1)[0] in packages]: del sys.modules[name]
        sys.modules.update(evicted)


def addressable(test):
    """Whether a fresh process can import the test's module by its name, as `python3 -m unittest`
    does with the test's id. A module that a load_tests loaded from its file is not in sys.modules."""
    return sys.modules.get(type(test).__module__) is not None


# What one process runs, from coarsest to finest, as --split and a module's shard_by name it.
SPLITS = ("module", "class", "test")


def shards(suite, split, origins=None, members=None, *, batch_size=None):
    """{shard name: [test ids]}, in discovery order. A shard is a module, class or test, as split
    says, or finer where a module sets shard_by to "class" or "test": a module that alone bounds a
    run splits itself without every module splitting. Tests whose class or module sets serial_group
    share one shard, so they run one after another in one process. A module that failed to import is a shard of its own, which reports
    the import error when it runs. A module whose load_tests loads a module that a fresh process
    cannot import by name cannot be split: it runs whole in one shard, addressed by its own name,
    which stands in for each of its tests. With batch_size, bound the number of tests in each class shard.
    A members dict gets each shard's test ids."""
    tests, origins = list(flattened(suite)), origins or {}
    found = {}
    class_counts = {}

    def add(shard, entry, test):
        found.setdefault(shard, []).append(entry)
        if members is not None: members.setdefault(shard, []).append(test.id())

    whole = {origins[id(test)] for test in tests if id(test) in origins and not addressable(test)}
    for test in tests:
        cls = type(test)
        module = sys.modules.get(cls.__module__)
        if cls.__module__ == "unittest.loader":
            # A _FailedTest's name includes the full import path of the module or package.
            name = test.id().removeprefix(f"{cls.__module__}.{cls.__qualname__}.")
            add(name, name, test)
            continue
        origin = origins.get(id(test))
        if origin in whole:
            group = getattr(sys.modules.get(origin), "serial_group", None)
            add(f"group:{group}" if group else origin, origin, test)
            continue
        finest = max(split, getattr(module, "shard_by", "module"), key=SPLITS.index)
        group = getattr(module, "serial_group", None) if finest == "module" else \
            getattr(cls, "serial_group", getattr(module, "serial_group", None))
        unit = {"module": cls.__module__, "class": f"{cls.__module__}.{cls.__qualname__}", "test": test.id()}[finest]
        if batch_size is not None and finest == "class" and not group:
            count = class_counts.get(unit, 0)
            class_counts[unit] = count + 1
            unit = f"{unit}[{count // batch_size + 1}]"
        add(f"group:{group}" if group else unit, test.id(), test)
    return found


RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
RESULT = re.compile(r"^(OK|FAILED)\b.*$", re.M)
# unittest's heading of one failure, between its two separator lines, with a subtest's parameters after it.
FAILURE = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^()\s]+)\)(.*)$")
TRACEBACK = "Traceback (most recent call last):"
CHAINED = ("During handling of the above exception, another exception occurred:",
           "The above exception was the direct cause of the following exception:")


# `python3 -m unittest` with its first argument, the top-level directory, first on sys.path, and
# its second, a JSON list of fnmatch patterns or null, as its loader's testNamePatterns: unlike
# -k, a pattern is used as it is, so an escaped test id selects that test alone. It first puts SIGINT
# and SIGQUIT back to Python's defaults, which a background job's shell ignores, so that a test run
# behaves the same however queuekeeper was started; qk admit and qk run still pass on their caller's
# (the owner's decision, 2026-11-11, historical issue 385). It sets SHARD_VARIABLE before any test module loads.
# Run by SHARD: unittest.main with a runner of its own, which writes what the result held where REPORT_VARIABLE says,
# since the output alone does not tell what unittest said from what a test printed (lane_results.marked). Without the
# variable, or when it cannot write, the process's output is read as it is.
REPORTING = f"""
def _main(report):
    class Reporting(unittest.TextTestRunner):
        def run(self, test):
            result = super().run(test)
            try:
                with open(report, "w") as written:
                    json.dump({{"ran": result.testsRun, "unexpected": len(result.unexpectedSuccesses),
                               "skips": [[str(test), str(why)] for test, why in result.skipped],
                               "failures": [[str(test), why] for test, why in result.failures + result.errors]}},
                              written)
            except Exception:
                pass
            return result
    unittest.main(module=None, testRunner=Reporting if report else None)
_main(os.environ.pop({REPORT_VARIABLE!r}, None))
"""
SHARD = f"import json, os, signal, sys, unittest; os.environ[{SHARD_VARIABLE!r}] = '1'; " \
    "signal.signal(signal.SIGINT, signal.default_int_handler); " \
    "signal.signal(signal.SIGQUIT, signal.SIG_DFL); " \
    f"_r = os.environ.get({function_recorder.RECORDER_VARIABLE!r}); " \
    f"exec(compile(open(_r).read(), _r, 'exec'), {{'__name__': '__qk_function_recorder__'}}) " \
    f"if _r and os.environ.get({function_recorder.VARIABLE!r}) else None; sys.path.insert(0, sys.argv.pop(1)); " \
    "unittest.defaultTestLoader.testNamePatterns = json.loads(sys.argv.pop(1)); " \
    "sys.argv[0] = 'python -m unittest'" + REPORTING


def own_result(output):
    """A process's own result line, the last RESULT line in its output, which unittest prints last, or None. An
    earlier one can be quoted in a failure message, such as another run's output (vocaro/queuekeeper#242)."""
    found = None
    for found in RESULT.finditer(output): pass
    return found


def own_count(output):
    """A process's own test count, from the last "Ran N tests" line in its output, which unittest prints with its
    result, or 0. An earlier one can be quoted in a failure message, as own_result's RESULT line can, and adding it
    would count another run's tests (vocaro/queuekeeper#242)."""
    found = None
    for found in RAN.finditer(output): pass
    return int(found.group(1)) if found else 0


def stated(path):
    """What a test process's unittest result held, as the line that ends its marked output states it
    (lane_results.marked), from the report it wrote at path; None when it wrote none, as one that was stopped."""
    try:
        report = json.loads(Path(path).read_text())
        failures = []
        for test, why in report["failures"]:
            heading = re.match(r"(\S+) \(([^()\n]*)\)", test)
            frames = lane_results.FRAME.findall(why)
            failures.append([heading.group(2) or heading.group(1) if heading else test,
                             ":".join(frames[-1]) if frames else None])
        return {"ran": report["ran"], "skipped": len(report["skips"]),
                "failed": len(report["failures"]) + report["unexpected"], "failures": failures,
                "unmeasured": [[test, why] for test, why in report["skips"] if why.startswith("Unmeasured:")]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


@contextlib.contextmanager
def marking():
    """Keep what is printed meanwhile, such as by the test modules that discovery imports here, from being read as a
    result (lane_results.marked)."""
    begin, end = lane_results.marked([])
    print(begin, flush=True)
    try:
        yield
    finally:
        sys.stderr.flush()
        print(end, flush=True)


def selection(patterns):
    """unittest's -k patterns as fnmatch patterns: one without a * matches as a substring."""
    return [pattern if "*" in pattern else f"*{pattern}*" for pattern in patterns]


def selected(test, patterns, names):
    """Whether a discovered test is selected: its id matches one of patterns, fnmatch patterns, when
    there are any, and is one of names, or under one, when there are any. A module that failed to
    import is always selected, so that its error reports as it would without a selection."""
    if type(test).__module__ == "unittest.loader": return True
    identity = test.id()
    return (not patterns or any(fnmatch.fnmatchcase(identity, pattern) for pattern in patterns)) and \
        (not names or any(identity == name or identity.startswith(f"{name}.") for name in names))


def run_shard(name, tests, top, verbose, descriptors=(), timeout=PROCESS_LIMIT, chosen=None, halt=None):
    """Run a shard's tests in a process of its own, which inherits descriptors and no other. It runs
    in this process's directory, with top and then that directory on its sys.path, as `python3 -m
    unittest discover` does. A name listed more than once runs once. With chosen, the ids of the
    shard's selected tests, a module the shard names whole runs only those. One still running after
    timeout seconds, or when a stop signal reaches this process (processes.forwarding_signals) or halt, a
    threading.Event, is set, is stopped, and its status is None. None when the stop came before it started."""
    patterns = None if chosen is None else [glob.escape(identity) for identity in dict.fromkeys(chosen)]
    command = [sys.executable, "-c", SHARD, str(top), json.dumps(patterns), *(["-v"] if verbose else []),
               *dict.fromkeys(tests)]
    began = time.monotonic()
    halted = (lambda: False) if halt is None else halt.is_set
    stopping = lambda: stop_requested() or halted()
    # A stop can come between the pool taking this shard and this process seeing it: then it never starts.
    if stopping(): return None
    with tempfile.TemporaryDirectory(prefix="qk-unittest-") as folder:
        report = os.path.join(folder, "report.json")
        status, output = processes.bounded(command, timeout=timeout, pass_fds=descriptors, stop=stopping,
                                           env={**os.environ, REPORT_VARIABLE: report})
        said = stated(report)
    summary = own_result(output)
    return {"name": name, "tests": list(tests), "status": status, "output": output, "said": said,
            "ran": said["ran"] if said else own_count(output),
            "result": stopped_result() if status is None and stop_requested()
                      else HALTED if status is None and halted()
                      else f"timed out after {timeout:g}s" if status is None
                      else summary.group(0) if summary else "no result",
            "seconds": time.monotonic() - began}


def unimported_result(name, placeholders):
    """The result of a shard that stands for a module that failed to import in discovery, in a run that selects tests,
    without running it: its import error, as unittest reports one."""
    stream = io.StringIO()
    unittest.TextTestRunner(stream).run(unittest.TestSuite(placeholders))
    output = (f"{name} failed to import in discovery, so it is not run: under a selection its own process would "
              f"select none of its tests\n{stream.getvalue()}")
    return {"name": name, "tests": [name], "status": 1, "output": output, "ran": 0,
            "result": "FAILED (failed to import in discovery)", "seconds": 0.0}


def stop_requested():
    """Whether a stop signal has reached this process, such as the SIGTERM supervise sends a lane's command at its
    timeout."""
    return processes.requested() is not None


def stopped_result():
    """A process's result, or the run's, when a stop signal ended it."""
    return f"stopped by {signal.Signals(processes.requested()).name}"


def last_exception(lines):
    """The first line of the exception that ended a failure's traceback, the last of a chain of them, from lines, the
    failure's text; or its last line that says anything when it holds no traceback of that form; or None."""
    last = next((line for line in reversed(lines) if line.strip()), None)
    start = next((index for index, line in enumerate(lines) if line.startswith(TRACEBACK)), None)
    while start is not None:
        index = start + 1
        while index < len(lines) and lines[index].startswith(" "): index += 1
        if index == len(lines) or not lines[index].strip(): return last
        marker = next((number for number in range(index + 1, len(lines)) if lines[number] in CHAINED), None)
        if marker is None or marker + 2 >= len(lines) or not lines[marker + 2].startswith(TRACEBACK):
            return lines[index]
        start = marker + 2
    return last


def failure_reasons(output, tests):
    """[(failed test, the first line of why)] for each failure unittest reports in output, the output of a process
    that ran tests, its module, class or test names. A test's failure message can quote the output of a run it made,
    and so another run's failures: those name a test that is not among tests, and are left out, unless none is left."""
    lines, found, opener, closer = output.splitlines(), [], unittest.TextTestResult.separator1, \
        unittest.TextTestResult.separator2
    for index, line in enumerate(lines):
        heading = FAILURE.match(lines[index + 1]) if line == opener and index + 1 < len(lines) else None
        if not heading: continue
        # A test's docstring takes a line of its own under the heading.
        start = next((number for number in range(index + 2, min(index + 4, len(lines))) if lines[number] == closer), None)
        if start is None: continue
        end = next((number for number in range(start + 1, len(lines)) if lines[number] in (opener, closer)), len(lines))
        method, where, parameters = heading.groups()
        # unittest reports a module that did not load as a test of its loader named after the module.
        loader = where.startswith("unittest.")
        identity = method if loader else where if where.endswith(f".{method}") else f"{where}.{method}"
        own = method in tests if loader else \
            any(name == where or where.startswith(f"{name}.") or name.startswith(f"{where}.") for name in tests)
        found.append((own, identity + parameters, last_exception(lines[start + 1:end]) or "it printed no reason"))
    return [item[1:] for item in found if item[0]] or [item[1:] for item in found]


def clipped(text, width):
    """text, at most about width characters. What is cut is said, and it ends at a word, as a path cut short could
    read as another path to the merge queue, which looks in a failing test's output for the paths a change touches."""
    if len(text) <= width: return text
    kept = text[:width].rsplit(None, 1)[0] if len(text[:width].split(None, 1)) > 1 else ""
    return f"{kept} [cut: {len(text) - len(kept)} more characters]".lstrip()


def reason_lines(reasons, saved):
    """What qk unittest prints after its summary for reasons, [(failed test, why)]; saved says where the whole output
    is. Nothing for no reasons. Each reason is one line, indented, so that nothing in it can start a line the merge
    queue reads as a process's header, a test's failure or a summary (merge_queue.failed_tests, UNITTEST_SUMMARY)."""
    if not reasons: return []
    shown = reasons[:REASONS_SHOWN]
    lines = [f"Why each failed, the first line of each reason; {saved}:"]
    lines += [f"    {clipped(name, REASON_WIDTH)}: {clipped(why, REASON_WIDTH)}" for name, why in shown]
    if len(reasons) > len(shown):
        lines.append(f"    [cut: {len(reasons) - len(shown)} more failures of {len(reasons)}; the whole output has them]")
    return lines


# What each option of qk unittest is to the code that reads a lane's command besides the runner, by its dest, so that
# none of that code keeps a list of options of its own that a new one could miss (vocaro/queuekeeper#259):
#   "suite": which modules make the suite. Lane coverage reads it, and a rerun of one failed test keeps it.
#   "shape": how the tests are split into processes and stopped. A rerun keeps it, and lane coverage passes over it.
#   "pace": how fast, how loudly or in what order the run goes. A rerun drops it, and lane coverage passes over it.
#   "selection": which of the suite's tests run. A rerun names its own test instead, and lane coverage reads it.
# An option with no role here makes merge_queue.rerun_command and lane_coverage.unittest_discovery give up on the
# command, saying which option it was, and core.test_parallel.Options fails.
UNITTEST_ROLES = {"start_directory": "suite", "pattern": "suite", "top_level_directory": "suite",
                  "split": "shape", "batch_size": "shape", "timeout": "shape", "check_clean": "shape",
                  "jobs": "pace", "verbose": "pace", "fail_fast": "pace", "record_map": "pace",
                  "selectors": "selection", "names": "selection"}


def unittest_options():
    """The options of qk unittest's parser, the actions of unittest_parser with its help left out."""
    return [action for action in unittest_parser(add_help=False)._actions
            if not isinstance(action, argparse._HelpAction)]


def unittest_parser(add_help=True):
    """qk unittest's parser: the one place its options are defined, which merge_queue.rerun_command and
    lane_coverage.unittest_discovery read too, each option by its role in UNITTEST_ROLES."""
    parser = argparse.ArgumentParser(prog="qk unittest", add_help=add_help, description="Discover a unittest suite as "
        "`python3 -m unittest discover` does, and run its modules in processes of their own, JOBS at a time.",
        epilog="Started outside an admission, the run is admitted and placed first, as `qk admit -- COMMAND` "
        "would run it. --unadmitted, after `unittest`, runs it with no admission, on this Mac.")
    parser.add_argument("-s", "--start-directory", default=".")
    # Repeatable: each -p adds the modules it matches. A second -p once replaced the first without a word, so a run
    # meant for three modules ran one and reported its count as the whole.
    parser.add_argument("-p", "--pattern", action="append", metavar="PATTERN",
                        help="a module file pattern, as unittest discover takes; repeat it for several (default test*.py)")
    parser.add_argument("-t", "--top-level-directory")
    parser.add_argument("-j", "--jobs", type=int, default=DEFAULT_JOBS,
                        help=f"processes at a time (default {DEFAULT_JOBS}); 1 runs them one after another")
    parser.add_argument("--split", choices=SPLITS, default="module",
                        help="what one process runs (default: one module)")
    parser.add_argument("--batch-size", type=int, metavar="TESTS",
                        help="maximum tests in one class process with --split class")
    parser.add_argument("--timeout", type=float, default=PROCESS_LIMIT, metavar="SECONDS",
                        help=f"seconds one process may run before it is stopped and left unmeasured "
                        f"(default {PROCESS_LIMIT})")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-k", dest="selectors", action="append", default=[], metavar="PATTERN",
                        help="run only tests whose id matches PATTERN, as unittest's -k does: an fnmatch "
                        "pattern, or a substring when it has no *; repeat it to run tests matching any")
    parser.add_argument("--fail-fast", action="store_true",
                        help="run first the processes holding a class that failed in the repository's recent "
                        "--fail-fast runs, rerun alone the failed tests of a process that fails, and stop the run "
                        "once one fails again")
    parser.add_argument("--check-clean", action="store_true",
                        help="fail if discovery or tests change tracked files or nonignored untracked files "
                             "in the working directory's Git checkout")
    parser.add_argument("--record-map", metavar="FILE",
                        help="record which repository functions and files each test class used, as the merge queue's "
                        "test map of a lane that sets testMap (vocaro/queuekeeper#378), and write the map to FILE when "
                        "the whole suite passed")
    parser.add_argument("names", nargs="*", metavar="NAME",
                        help="run only this module, class or test and what it holds, such as "
                        "test_merge_queue_landing.Landing; each must name a discovered test")
    return parser


def parse_unittest_args(argv):
    """Read the runner's arguments and check their values before admission or test discovery."""
    parser = unittest_parser()
    args = parser.parse_args(argv)
    if args.jobs < 1: parser.error("--jobs needs at least 1")
    if args.batch_size is not None and (args.batch_size < 1 or args.split != "class"):
        parser.error("--batch-size needs a positive count and --split class")
    if args.timeout <= 0: parser.error("--timeout needs a positive number of seconds")
    return args


def unittest_main(argv):
    args = parse_unittest_args(argv)
    # Its first line names the folder that keeps its progress whatever its standard output is (run_progress).
    progress = run_progress.tracker(["qk", "unittest", *argv])
    status = None
    try:
        with own_bytecode() as bytecode: status = discover_and_run(args, progress, bytecode)
        return status
    finally:
        if progress is not None:
            with contextlib.suppress(OSError): progress.end(status, getattr(progress, "summary", None))


# What the name of a run's bytecode folder begins with, and the whole name: the run's PID and when that process started,
# in seconds since the epoch. The name says them, as a process the run left behind can make the folder again, with
# nothing else in it. Before vocaro/queuekeeper#717 the name had neither, and nothing proves whose such a folder is.
BYTECODE_PREFIX = "qk-bytecode-"
BYTECODE_NAME = re.compile(re.escape(BYTECODE_PREFIX) + r"(\d+)-(\d+)-\w+")
# Seconds after which a run stops looking for other runs' bytecode folders to delete, and leaves the rest to the next.
# Chosen, not measured.
SWEEP_SECONDS = 2.0


def sweep_bytecode():
    """Delete the bytecode folders in this run's temporary directory that runs left which have ended, as one killed by
    SIGKILL does (vocaro/queuekeeper#717). A folder goes only when the process its name gives has certainly ended
    (resources.ended) and no test process of that run is left, which would hold the folder's lock (own_bytecode). One
    whose name gives no process stays. Nothing here fails the run."""
    deadline = time.monotonic() + SWEEP_SECONDS
    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            named = [(entry.path, found) for entry in entries if (found := BYTECODE_NAME.fullmatch(entry.name))]
    except OSError: return
    for path, found in named:
        if time.monotonic() > deadline: return
        with contextlib.suppress(OSError, ValueError, OverflowError, subprocess.SubprocessError):
            pid, born = int(found[1]), int(found[2])
            start = time.strftime(offload_host.STARTED, time.localtime(born))
            if not resources.ended({"pid": pid, "born": born, "start": start}): continue
            held = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.fstat(held).st_uid != os.getuid(): continue
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path, ignore_errors=True)
            finally: os.close(held)


@dataclass(frozen=True)
class Bytecode:
    """A run's bytecode folder, and the descriptors that hold its lock, for the run's test processes to inherit."""
    folder: str
    held: tuple = ()

    @contextlib.contextmanager
    def deleted(self):
        """Delete the folder when the block ends. Inside processes.forwarding_signals, whose own end is the end of a
        stopped process, so that nothing further out runs: every run stopped by SIGTERM left its folder."""
        try: yield
        finally: shutil.rmtree(self.folder, ignore_errors=True)


@contextlib.contextmanager
def own_bytecode():
    """Give the run's processes, and what they start, a bytecode cache of the run's own, deleted when it ends. Under a
    PYTHONDONTWRITEBYTECODE, which a session's environment can hold and the merge queue's worker then hands to its gates,
    every process compiled again each module whose cache was missing or out of date. In a cache that outlasts the run, as
    a dispatch names (offload_host.BYTECODE_CACHE), each temporary checkout a test made left its own copy for good: 86 GB
    in two weeks on one Mac (vocaro/queuekeeper#588). This process keeps a cache it can write, for discovery.

    A run that is killed cannot delete its folder, so the next one does (sweep_bytecode). The folder's name says which
    process owns it, and a shared flock on the folder, which the test processes inherit, that one of them still runs."""
    sweep_bytecode()
    names = ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")
    kept, here = {name: os.environ.get(name) for name in names}, (sys.pycache_prefix, sys.dont_write_bytecode)
    born = offload_host.born_of(os.getpid())
    prefix = BYTECODE_PREFIX if born is None else f"{BYTECODE_PREFIX}{os.getpid()}-{born}-"
    with contextlib.ExitStack() as stack:
        folder = stack.enter_context(tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True))
        held = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, held)
        fcntl.flock(held, fcntl.LOCK_SH)
        os.environ["PYTHONPYCACHEPREFIX"] = folder
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        if sys.dont_write_bytecode: sys.pycache_prefix, sys.dont_write_bytecode = folder, False
        try:
            yield Bytecode(folder, (held,))
        finally:
            sys.pycache_prefix, sys.dont_write_bytecode = here
            for name, value in kept.items():
                if value is None: os.environ.pop(name, None)
                else: os.environ[name] = value


def checkout_files(root):
    """Git status and the working content of each dirty path. An existing edit can change without changing its
    status letters. As for the farm's checkout claim, Git-ignored artifacts are outside the check."""
    status = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain=v2", "-z",
                             "--no-renames", "--untracked-files=all"], cwd=root, env=git_state.environment(),
                            capture_output=True, check=True, timeout=GIT_SECONDS)
    files = {}
    for entry in status.stdout.split(b"\0"):
        if not entry: continue
        # Porcelain v2 has fixed metadata columns per record type, followed by the complete path.
        fields = entry.split(b" ", {b"1": 8, b"u": 10, b"?": 1}[entry[:1]])
        name = os.fsdecode(fields[-1])
        path = root / name
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            files[name] = (fields[:-1], None)
            continue
        content = None
        if stat.S_ISREG(mode):
            with path.open("rb") as opened:
                content = hashlib.file_digest(opened, "sha256").digest()
        elif stat.S_ISLNK(mode):
            content = os.readlink(path)
        files[name] = (fields[:-1], mode, content)
    return files


def checkout_failure(root, before):
    """Say which paths changed and give the summary's failure item, or None if the checkout stayed as it was."""
    try:
        after = checkout_files(root)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"queuekeeper unittest: could not check the checkout after tests: {error}", flush=True)
        return CHECKOUT_FAILURE
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if not changed: return None
    print("queuekeeper unittest: discovery or tests changed the checkout:", flush=True)
    for name in changed:
        print(f"    {name!r}", flush=True)
    return CHECKOUT_FAILURE


def discover_and_run(args, progress, bytecode):
    start = Path(args.start_directory).resolve()
    top = Path(args.top_level_directory).resolve() if args.top_level_directory else isolation_root(start) or start
    # Before discovery imports any of them: a suite that keeps its tests off the real hosts in host_isolation.py
    # runs no module that skips it, which otherwise only the full suite's own check found, in the merge queue.
    refused = refusals(start, args.pattern)
    if refused:
        for line in refused: print(line, file=sys.stderr)
        return 1
    # Not a run that a test of this lane starts, whose environment is the lane's too.
    if os.environ.get(RESULTS_VARIABLE) and not os.environ.get(SHARD_VARIABLE):
        interpreters.keep(os.environ[RESULTS_VARIABLE])
    checkout = before = None
    if args.check_clean:
        root = git_state.git(Path.cwd(), "rev-parse", "--show-toplevel")
        if root is None:
            print("queuekeeper unittest: --check-clean needs a Git checkout in the working directory; nothing ran",
                  file=sys.stderr)
            return 1
        checkout = Path(root)
        try:
            before = checkout_files(checkout)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"queuekeeper unittest: could not check the checkout before tests: {error}; nothing ran",
                  file=sys.stderr)
            return 1
    # Discovery imports every module here, as unittest's own would, and each shard imports its own
    # again: from the top-level directory, then the directory queuekeeper runs in (#74). It sees the tree under
    # test's own copy of a package a plugin loaded from elsewhere, as each shard does (tree_imports).
    with tree_imports((os.getcwd(), top, start)), marking():
        discovered = discover(args, start, top)
    if isinstance(discovered, int):
        if checkout is not None and checkout_failure(checkout, before): return 1
        return discovered
    # A stop signal, such as the SIGTERM supervise sends a lane's command at its timeout, stops the processes; the run
    # still ends with its summary and what it did not reach, and then by that signal (vocaro/queuekeeper#37).
    with processes.forwarding_signals(), bytecode.deleted(), recording(args) as recorded:
        status = run_shards(args, top, *discovered, progress, checkout, before, bytecode.held)
        recorded.append(status)
        return status


@contextlib.contextmanager
def recording(args):
    """With --record-map, make this run's test processes and the processes they start record the functions and files each
    class uses (function_recorder), and, once the whole suite passed, write the map to the file. The caller adds the run's
    status to the list this gives. A run that selects tests, or that did not pass, writes none."""
    done = []
    if not args.record_map:
        yield done
        return
    chosen = bool(args.names or args.selectors)
    if chosen: print("queuekeeper unittest: --record-map records a whole run, and this one selects tests: no map "
                     "recorded", file=sys.stderr, flush=True)
    directory = tempfile.mkdtemp(prefix="qk-function-map-")
    names = (function_recorder.VARIABLE, function_recorder.ROOT_VARIABLE, function_recorder.RECORDER_VARIABLE,
             "PYTHONPATH")
    kept = {name: os.environ.get(name) for name in names}
    shown = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=30)
    function_recorder.prepare(directory, shown.stdout.strip() if shown.returncode == 0 else os.getcwd())
    try:
        yield done
        if done and done[0] == 0 and not chosen:
            found = function_map.aggregate(directory)
            if found is not None:
                function_map.write(args.record_map, found)
                print(f"queuekeeper unittest: recorded the function map of {len(found['classes'])} test classes in "
                      f"{args.record_map}", flush=True)
    finally:
        for name, value in kept.items():
            if value is None: os.environ.pop(name, None)
            else: os.environ[name] = value
        shutil.rmtree(directory, ignore_errors=True)


def discover(args, start, top):
    """(tests, {shard: tests}, {shard: test ids}, the same for a run that selects tests or None) for what args
    selects under start, or the status of a run that finds nothing to run."""
    for directory in (os.getcwd(), str(top)):
        if directory not in sys.path: sys.path.insert(0, directory)
    loader, patterns = OriginLoader(), args.pattern or ["test*.py"]
    # A test two patterns both match runs once: the first pattern's copy of it is kept.
    tests, seen = [], set()
    for pattern in patterns:
        for test in flattened(loader.discover(str(start), pattern, str(top))):
            if test.id() not in seen:
                seen.add(test.id())
                tests.append(test)
    matching, selectors, chosen = " or ".join(patterns), selection(args.selectors), None
    if selectors or args.names:
        ids = {test.id() for test in tests}
        unmatched = [name for name in args.names
                     if not any(identity == name or identity.startswith(f"{name}.") for identity in ids)]
        if unmatched:
            print(f"queuekeeper unittest: no test discovered in {start} matching {matching} is or is under "
                  f"{', '.join(unmatched)}", file=sys.stderr)
            # No test id holds whitespace. On 2026-11-19 a session's 23 class names reached the runner as one, from
            # `qk unittest $args` in zsh, which does not split an unquoted variable, and the message read as 23
            # names that each matched nothing.
            joined = [name for name in unmatched if len(name.split()) > 1]
            if joined:
                print(f"queuekeeper unittest: {len(joined)} NAME{'s' if len(joined) > 1 else ''} held several words "
                      f"in one argument, such as {joined[0].split()[0]!r} and {joined[0].split()[1]!r}: pass each "
                      "name as its own argument (zsh does not split an unquoted $var: write ${=var} or an array)",
                      file=sys.stderr)
            return NO_TESTS
        tests = [test for test in tests if selected(test, selectors, args.names)]
        if not any(type(test).__module__ != "unittest.loader" for test in tests):
            print(f"queuekeeper unittest: no test discovered in {start} matching {matching} is selected by "
                  + " and ".join(([f"-k {' or '.join(args.selectors)}"] if args.selectors else [])
                                 + ([" or ".join(args.names)] if args.names else [])), file=sys.stderr)
            return NO_TESTS
    # Each shard's test ids, by which unreached_lines names what a run left unfinished. With a selection, a module
    # a shard names whole passes its own to its process.
    members = {}
    found = shards(unittest.TestSuite(tests), args.split, loader.origins, members, batch_size=args.batch_size)
    chosen = members if selectors or args.names else None
    if not found:
        print(f"queuekeeper unittest: no tests found in {start} matching {' or '.join(patterns)}", file=sys.stderr)
        return NO_TESTS
    if args.fail_fast: found = recent_failures_first(found, members, start)
    return tests, found, members, chosen


# Seconds a stopped run waits for its running processes to end before its summary, each stopped at its next look
# at the stop (processes.STOP_POLL) or by the stop's own signal. supervise gives it KILL_AFTER after its SIGTERM.
STOP_WAIT = 4


def run_shards(args, top, tests, found, members, chosen, progress=None, checkout=None, before=None, held=()):
    """Run found, {shard: tests}, args.jobs at a time, print each one's output and then the run's summary, and return
    its status. tests are the discovered tests the run selected, members is {shard: test ids}, and chosen is
    members for a run that selects tests, else None. progress, a run_progress.Tracker, records each process as it
    starts and ends, in whatever order they end. With args.fail_fast, a process that fails has its failed tests run
    alone at once, and when one fails again the run stops what runs and starts nothing more (confirm). Each process
    inherits the descriptors held."""
    expected = {name: len(tests) for name, tests in found.items()}
    # The shards that stand for a module that failed to import in discovery, which unittest gave a placeholder.
    placeholders = {test.id(): test for test in tests if type(test).__module__ == "unittest.loader"}
    unimported = {name: [placeholders[identity] for identity in members[name]] for name in found
                  if members.get(name) and all(identity in placeholders for identity in members[name])}
    # Counted for the reader of an admitted run's output, whose progress folder on another Mac it cannot read.
    print(f"{run_progress.PREFIX}{len(tests)} tests in {len(found)} processes, {args.jobs} at a time",
          flush=True)
    if progress is not None:
        with contextlib.suppress(OSError): progress.planned(len(found), len(tests), args.jobs)

    halt = threading.Event() if getattr(args, "fail_fast", False) else None
    stopping = lambda: stop_requested() or (halt is not None and halt.is_set())

    def confirm(result):
        """Run alone the failed tests of result, a process that failed, and set halt once one fails again. A process
        whose failures are not each one of its own tests by its id, as a module that did not load is, or one that
        timed out, is left for the merge queue to weigh as any run's."""
        if halt.is_set() or not result["status"]: return
        ids = failed_ids(result["output"], found[result["name"]])
        if not ids: return
        again = run_shard(f"{result['name']} again", ids, top, False, descriptors, args.timeout, halt=halt)
        if again is None or halt.is_set(): return
        repeated = failed_ids(again["output"], ids) if again["status"] else []
        result["again"] = (f"-- {', '.join(repeated)} failed again alone ({again['result']}, {again['seconds']:.1f}s): "
                           "the run stops here" if repeated else
                           f"-- {', '.join(ids)} run alone: {again['result']} ({again['seconds']:.1f}s): the run goes on")
        if repeated: halt.set()

    def tracked(name, *arguments):
        if progress is not None:
            with contextlib.suppress(OSError): progress.started(name)
        result = None
        try:
            # Under a selection, its process would select none of the module's tests and say only that none ran.
            result = unimported_result(name, unimported[name]) if chosen is not None and name in unimported \
                else run_shard(name, *arguments, halt=halt)
            if halt is not None and result is not None: confirm(result)
            return result
        finally:
            if progress is not None:
                with contextlib.suppress(OSError): progress.finished(name, result)

    # Each shard holds the admission lock descriptors this process holds, held, and no others, as a test in
    # `python3 -m unittest discover` does, so a nested admission in it reuses the admission; given
    # the token alone, one was refused (#70).
    descriptors = (*processes.held_locks(os.environ), *held)
    began = time.monotonic()
    results, report = [], []

    def show(result):
        if result is None: return
        # supervise sends its SIGTERM to each process as well as to this one, after it, so a process can end by it
        # before it looks at the stop: one that gave no result then was cut off by the stop, not failed.
        if stop_requested() and result["status"] is not None and result["status"] < 0 and not own_result(result["output"]):
            result.update(status=None, result=stopped_result())
        results.append(result)
        # Each shard's own output, whole and in discovery order, under one line that names it.
        shown = [f"== {result['name']}: {result['result']} ({result['ran']} tests, {result['seconds']:.1f}s)",
                 result["output"].rstrip("\n"), *([result["again"]] if result.get("again") else [])]
        if result.get("said"): shown = lane_results.marked(shown, result["said"])
        report.extend(shown)
        print(*shown, sep="\n", flush=True)

    pool = ThreadPoolExecutor(max_workers=args.jobs)
    try:
        futures = [pool.submit(tracked, name, tests, top, args.verbose, descriptors, args.timeout,
                               None if chosen is None else chosen[name])
                   for name, tests in found.items()]
        waiting = len(futures)
        for index, future in enumerate(futures):
            while not future.done() and not stopping():
                concurrent.futures.wait([future], timeout=processes.STOP_POLL)
            if not future.done():
                waiting = index
                break
            show(future.result())
        if stopping():
            # What has not started never starts (run_shard), and what runs ends at its next look at the stop.
            concurrent.futures.wait(futures, timeout=STOP_WAIT)
            for future in futures[waiting:]:
                if future.done() and future.exception() is None: show(future.result())
    finally:
        # A stopped run waits on no process that has not ended: its summary comes first.
        pool.shutdown(wait=not stopping(), cancel_futures=True)
    stopped = stopped_result() if stop_requested() else HALTED if stopping() else None
    failed, unmeasured, reasons = [], [], []

    def fail(result, detail):
        failed.append(f"{result['name']} ({detail})")
        ended = next((line for line in reversed(result["output"].splitlines()) if line.strip()), None)
        reasons.extend(failure_reasons(result["output"], result["tests"])
                       or [(result["name"], f"its output ends: {ended}" if ended else "it printed nothing")])

    for result in results:
        if result["status"] is None:
            if result["result"] != stopped: unmeasured.append(f"{result['name']} ({result['result']})")
        elif result["status"] != 0: fail(result, f"{result['result']}, status {result['status']}")
        elif result["ran"] != expected[result["name"]]:
            # A shard that ran other than the tests discovery found for it did not run what it was given.
            fail(result, f"ran {result['ran']} of {expected[result['name']]} tests"
                 + (": its module failed to import in discovery but not in its own process"
                    if result["name"] in unimported else ""))
    finished = {result["name"] for result in results if result["status"] is not None}
    unfinished = [name for name in found if name not in finished]
    # One item for what the stop left, not each process: a stop at a gate's timeout leaves hundreds, which
    # unreached_lines groups. A process that timed out by itself keeps its own.
    timed_out = {result["name"] for result in results if result["status"] is None and result["result"] != stopped}
    cut = [name for name in unfinished if name not in timed_out]
    left = f"{len(cut)} of {len(found)} processes not run or not finished ({stopped})" if cut else None
    # A run --fail-fast stopped measured what it set out to: a failure that repeats alone.
    if left and stopped != HALTED: unmeasured.append(left)
    if halt is not None:
        record_failures(Path(args.start_directory).resolve(),
                        [identity for result in results if result["status"]
                         for identity in failed_ids(result["output"], found[result["name"]])])
    if checkout is not None and (failure := checkout_failure(checkout, before)):
        failed.append(failure)
    total = sum(result["ran"] for result in results)
    skipped = sum(result["said"]["skipped"] if result.get("said") else lane_results.skipped_tests(result["output"])
                  for result in results)
    # Not "Ran N tests": the shards' own lines already count every test once.
    summary = (f"queuekeeper unittest: {total} tests ({skipped} skipped) in {len(results)} processes, {args.jobs} at a time, "
               f"{time.monotonic() - began:.1f}s: " + verdict(failed, unmeasured, left if stopped == HALTED else None))
    print(interpreters.SAID + interpreters.words(interpreters.own()), summary, sep="\n", flush=True)
    if progress is not None: progress.summary = summary
    if failed:
        # They quote what the failed tests printed.
        for line in lane_results.marked(reason_lines(reasons, saved_output(report + [summary], reasons))):
            print(line, flush=True)
    if unfinished:
        unreached = list(dict.fromkeys(identity for name in unfinished for identity in members[name]))
        for line in unreached_lines(args, tests, unreached, stopped): print(line, flush=True)
    return 1 if failed else lane_results.UNMEASURED if unmeasured else 0


def test_places(tests):
    """{test id: (its module, its class)} for tests, each the name a run selects it by, as `qk unittest NAME` takes
    it: a test whose id is under no module or class, as a module that failed to load is, stands for both itself."""
    places = {}
    for test in tests:
        identity, cls = test.id(), type(test)
        module, owner = cls.__module__, f"{cls.__module__}.{cls.__qualname__}"
        if module == "unittest.loader" or not identity.startswith(f"{module}."): module = owner = identity
        elif not identity.startswith(f"{owner}."): owner = identity
        places[identity] = (module, owner)
    return places


def rerun_names(unreached, places):
    """{module: [names]}, the fewest names under each module of unreached, test ids, that select them and no other of
    places (test_places), in discovery order: the module when all of its tests are unreached, else each class all of
    whose tests are, else each test."""
    left, modules, classes = set(unreached), {}, {}
    for identity, (module, owner) in places.items():
        modules.setdefault(module, []).append(identity)
        classes.setdefault(owner, []).append(identity)
    whole = {name for name, ids in {**modules, **classes}.items() if left.issuperset(ids)}
    found = {}
    for identity in unreached:
        module, owner = places.get(identity, (identity, identity))
        name = module if module in whole else owner if owner in whole else identity
        found.setdefault(module, {})[name] = None
    return {module: list(names) for module, names in found.items()}


def own_launcher():
    """The words that start this qk again from the directory it runs in: `python3 PATH` for a launcher named qk, as
    scripts/qk and bin/qk are, else `qk`."""
    path = Path(sys.argv[0])
    return ["python3", os.path.relpath(path)] if path.name == "qk" and path.is_file() else ["qk"]


def rerun(args, names):
    """The command that runs names alone, with args's suite and selection."""
    return [*own_launcher(), "unittest", "-s", args.start_directory,
            *(["-t", args.top_level_directory] if args.top_level_directory else []),
            *(word for pattern in args.pattern or () for word in ("-p", pattern)),
            *(word for selector in args.selectors for word in ("-k", selector)), *names]


def unreached_lines(args, tests, unreached, stopped):
    """What qk unittest prints after its summary for unreached, the ids of the tests in its processes that did not
    finish: those a stop left not started or cut off, and those in a process that timed out (vocaro/queuekeeper#37).
    tests are the run's selected tests and stopped the stop's result, or None. Grouped by module, at most
    REASONS_SHOWN of them, then the command that runs only those tests. The whole list and that command go to
    UNREACHED_FILE in the lane's results/unittest/ (RESULTS_VARIABLE), or outside a lane below the directory the run
    started in (keep_unreached)."""
    places = test_places(tests)
    grouped = rerun_names(unreached, places)
    command = rerun(args, [name for names in grouped.values() for name in names])
    counts = {module: sum(1 for identity in unreached if places.get(identity, (identity,))[0] == module)
              for module in grouped}
    totals = {module: sum(1 for place in places.values() if place[0] == module) for module in grouped}
    why = stopped or "timed out"
    record = {"result": why, "tests": unreached, "names": [name for names in grouped.values() for name in names],
              "command": command}
    listing = [f"# qk unittest did not finish these {len(unreached)} of {len(places)} tests ({why}). Run only them with:",
               f"# {shlex.join(command)}"]
    for module, names in grouped.items():
        listing.append(f"{module}: {counts[module]} of {totals[module]} tests")
        listing += [f"    {identity}" for identity in unreached if places.get(identity, (identity,))[0] == module]
    try: saved = f"the whole list is in {keep_unreached(listing, record)}"
    except (OSError, ValueError) as error: saved = f"the list was not saved: {error}"
    lines = [f"Not reached or not finished, {len(unreached)} of {len(places)} tests in {len(grouped)} modules ({why}); "
             f"{saved}:"]
    for module, names in list(grouped.items())[:REASONS_SHOWN]:
        within = f"all {totals[module]} tests" if names == [module] else \
            f"{counts[module]} of {totals[module]} tests, in " + ", ".join(name.removeprefix(f"{module}.") for name in names)
        lines.append(f"    {clipped(f'{module}: {within}', REASON_WIDTH)}")
    if len(grouped) > REASONS_SHOWN:
        lines.append(f"    [cut: {len(grouped) - REASONS_SHOWN} more modules of {len(grouped)}; the whole list has them]")
    lines.append(f"Run only these: {shlex.join(command)}")
    return lines


# The file in a lane's results/unittest/, or a kept folder outside a lane, that lists what a run did not finish, and
# its record beside it, which `qk run`'s summary reads (lane_report).
UNREACHED_FILE = "unreached.txt"
UNREACHED_RECORD = "unreached.json"
UNREACHED_RUNS = ".build/queuekeeper/unittest-unreached"


def keep_unreached(listing, record):
    """Write listing, the lines of UNREACHED_FILE, and record, its UNREACHED_RECORD, into the lane's results/unittest/,
    or outside a lane into a folder of their own under UNREACHED_RUNS below the directory the run started in, as a
    failed run's output is kept (kept_folder); return the path of the list. Raises OSError when they could not be
    written."""
    results = os.environ.get(RESULTS_VARIABLE)
    if results:
        directory = Path(results) / "unittest"
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory = kept_folder(Path.cwd() / UNREACHED_RUNS)
    (directory / UNREACHED_RECORD).write_text(json.dumps(record, indent=2) + "\n")
    path = directory / UNREACHED_FILE
    path.write_text("\n".join(listing) + "\n")
    return path


# Where a failed run's whole output is kept, below the directory it ran in, and how many runs' stay.
FAILED_RUNS = ".build/queuekeeper/unittest-failed"
KEPT_FAILED_RUNS = 5


def kept_folder(kept, now=None):
    """A new folder of its own under kept, named for now and this process, so that a run in the same second has its
    own, once all but the newest KEPT_FAILED_RUNS before it are removed."""
    now = now or datetime.now(timezone.utc)
    directory = kept / f"{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
    directory.mkdir(parents=True, exist_ok=False)
    for old in sorted(path for path in kept.iterdir() if path.is_dir())[:-KEPT_FAILED_RUNS]:
        shutil.rmtree(old, ignore_errors=True)
    return directory


def keep_output(root, lines, reasons, now=None):
    """Keep lines, the whole output of a failed run, in a folder of its own under root's FAILED_RUNS (kept_folder),
    with its failed tests and why in failures.txt; return the path of its log. reasons is [(failed test, why)].
    Raises OSError when it could not be written."""
    directory = kept_folder(Path(root) / FAILED_RUNS, now)
    log = directory / "test.log"
    log.write_text("\n".join(lines) + "\n")
    (directory / "failures.txt").write_text("".join(f"Failed: {test}\n    {why}\n" for test, why in reasons))
    return log


def saved_output(report, reasons):
    """Keep report, a failed run's lines, below the directory the run started in (keep_output), and return words
    saying where it is, or why it is not: either way the run's result stands."""
    try: return f"the whole output is in {keep_output(Path.cwd(), report, reasons)}"
    except (OSError, ValueError) as error: return f"the whole output was not saved: {error}"


ISOLATION = "host_isolation.py"


def test_paths(start, patterns=None):
    """Matching test files throughout a suite, including component subpackages."""
    return sorted({path for pattern in patterns or ["test*.py"] for path in Path(start).rglob(pattern)
                   if path.is_file() and not path.is_symlink()})


def isolation_root(start):
    """The nearest suite bootstrap, also when running a component subdirectory."""
    start = Path(start).resolve()
    return next((path for path in (start, *start.parents) if (path / ISOLATION).is_file()), None)


def refusals(start, patterns=None):
    """The lines qk unittest refuses a suite with before discovery imports any of its modules, each ending `nothing
    ran`, or none. In a suite that keeps its tests off the real hosts in host_isolation.py, a module patterns match
    that does not parse, or that does not import host_isolation at its top level, refuses the run. qk land and `qk
    queue add` run these on an entry's tree before queuing it, as they take seconds and a refusal costs a whole gate
    (merge_queue.prerun, historical issue 290)."""
    start = Path(start).resolve()
    isolated = isolation_root(start)
    if isolated is None: return []
    paths, broken = test_paths(start, patterns), {}
    for path in paths:
        try: ast.parse(path.read_text(), str(path))
        except (SyntaxError, ValueError) as error:
            line = getattr(error, "lineno", None)
            broken[path] = f"{path.relative_to(isolated).as_posix()} does not parse ({getattr(error, 'msg', error)}" + \
                (f", line {line})" if line else ")")
    lines = [f"queuekeeper unittest: {why}; nothing ran" for why in broken.values()]
    forgot = unisolated([path for path in paths if path not in broken], isolated)
    if forgot:
        lines.append(f"queuekeeper unittest: {', '.join(forgot)} must import {ISOLATION.removesuffix('.py')} at its top level, "
                     f"as every test module beside {isolated / ISOLATION} does; nothing ran")
    return lines


def unisolated(paths, root=None):
    """The names of the test modules among paths that do not import host_isolation at their top level."""
    found = []
    for path in paths:
        tree = ast.parse(Path(path).read_text(), str(path))
        if not any(isinstance(node, ast.Import) and any(alias.name == "host_isolation" for alias in node.names)
                   for node in tree.body):
            found.append(Path(path).relative_to(root).as_posix() if root else Path(path).name)
    return found


def verdict(failed, unmeasured, halted=None):
    """A runner's last words: OK, or what failed, what a timeout left unmeasured and, last, what --fail-fast left
    unrun, halted, once a failed test failed again alone."""
    words = ([f"FAILED: {', '.join(failed)}"] if failed else []) + \
        ([f"UNMEASURED: {', '.join(unmeasured)}"] if unmeasured else []) + ([f"{STOPPED}{halted}"] if halted else [])
    return "; ".join(words) or "OK"


def failed_ids(output, entries):
    """The ids of the tests unittest reports failed in output, a process's, in order, when each is one of entries,
    the names that process was given, so that each can run alone by its id; else none, as for a module that did not
    load, or a whole module run by its own name (shards)."""
    lines, ids = output.splitlines(), []
    for index, line in enumerate(lines[1:], 1):
        heading = FAILURE.match(line) if lines[index - 1] == unittest.TextTestResult.separator1 else None
        if not heading: continue
        method, where, _ = heading.groups()
        identity = where if where.endswith(f".{method}") else f"{where}.{method}"
        if identity not in entries: return []
        ids.append(identity)
    return list(dict.fromkeys(ids))


def history_place(start):
    """(the failure history of the repository that holds start, the suite's key in it: start relative to the
    repository's root), or (None, None) when git cannot tell. The history is in the repository's common git directory,
    which its worktrees and its merge queue's checkouts on one Mac share, beside queuekeeper-queue/."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        common, root = subprocess.run(["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--git-common-dir",
                                       "--show-toplevel"], capture_output=True, text=True, check=True,
                                      timeout=GIT_SECONDS, env=environment).stdout.split("\n")[:2]
        key = Path(start).resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, subprocess.SubprocessError, ValueError): return None, None
    return Path(common) / HISTORY_FILE, key


def recent_failures(path, key, now):
    """{test id: when it last failed} of the suite key in the history at path, within HISTORY_DAYS of now; {} when
    there is none or it cannot be read."""
    try: suite = json.loads(path.read_text()).get(key)
    except (OSError, ValueError, AttributeError): return {}
    if not isinstance(suite, dict): return {}
    return {test: when for test, when in suite.items()
            if isinstance(when, (int, float)) and 0 <= now - when < HISTORY_DAYS * 86400}


def record_failures(start, ids, now=None):
    """Add ids, the tests a --fail-fast run saw fail, to the failure history of the repository that holds start at
    now, keeping the HISTORY_MOST that failed last within HISTORY_DAYS. Two runs that end at once can lose one's
    record, and a history that cannot be written fails nothing: it only orders runs (recent_failures_first)."""
    path, key = history_place(start)
    if path is None or not ids: return
    now = time.time() if now is None else now
    try: whole = json.loads(path.read_text())
    except (OSError, ValueError): whole = {}
    if not isinstance(whole, dict): whole = {}
    suite = {**recent_failures(path, key, now), **dict.fromkeys(ids, now)}
    whole[key] = dict(sorted(suite.items(), key=lambda item: -item[1])[:HISTORY_MOST])
    with contextlib.suppress(OSError):
        written = path.with_name(f"{path.name}.{os.getpid()}")
        written.write_text(json.dumps(whole, indent=1) + "\n")
        os.replace(written, path)


def recent_failures_first(found, members, start, now=None):
    """found, {shard: tests}, with the shards first that hold a test of a class a --fail-fast run saw fail within
    HISTORY_DAYS (record_failures), the class that failed last first, and the rest in discovery order. A failure
    tends to come back where one just was, as in a bisect's halves and in a batch that gates again: on the toolkit's
    failed gates of 2026-11-12 to 18 the first failure came a median 13% of the way into a run so ordered, against
    29% in discovery order. A class, not a module: one failure in a module as large as the merge queue's tests once were would put half
    the suite first. found as it was with no history."""
    path, key = history_place(start)
    if path is None: return found
    classes = {}
    for test, when in recent_failures(path, key, time.time() if now is None else now).items():
        owner = test.rsplit(".", 1)[0]
        classes[owner] = max(when, classes.get(owner, 0))
    latest = {name: max((classes.get(identity.rsplit(".", 1)[0], 0) for identity in members.get(name, ())), default=0)
              for name in found}
    first = sorted((name for name in found if latest[name]), key=lambda name: -latest[name])
    if not first: return found
    print(f"qk unittest --fail-fast: {len(first)} of {len(found)} processes run first, as a class of each failed in this "
          f"repository's --fail-fast runs in the last {HISTORY_DAYS} days", flush=True)
    return {**{name: found[name] for name in first}, **{name: found[name] for name in found if not latest[name]}}
