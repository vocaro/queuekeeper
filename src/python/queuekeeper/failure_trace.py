"""Find the entry of a failed batch that brings a failure, by running only the failed test on the batch's prefixes
(vocaro/queuekeeper#692).

The merge queue's worker (merge_queue.Worker.trace) commits each prefix of the batch and each entry on its own, then
starts this program once, under one admission, in its checkout. Each test runs in seconds, where a bisect gates half a
batch for each step, and a probe that asked for admission by itself would wait for it as long as a gate does. This
program only runs tests and says what it saw: the worker decides, logs and settles."""
import json
from pathlib import Path
import subprocess
import sys

PASSED = "passed"
FAILED = "failed"      # the run names exactly this test as failed
UNCLEAR = "unclear"    # no verdict, or a failure of something else, such as a module that does not load

# What a trace of one test came to (trace's "outcome").
FOUND = "found"        # one entry brings the failure
ON_MAIN = "on main"    # the test fails with no entry
FLAKY = "flaky"        # main fails the test in one run and passes it in another
TOGETHER = "together"  # the entry the failure begins with passes on its own
UNKNOWN = "unknown"    # some run gave no answer that the search can use


# How many runs in a row main must fail a test for the failure to be main's: one cannot tell broken from flaky.
MAIN_RUNS = 3


def trace(run, count, alone, added=False):
    """{"outcome", "entry": the index of the entry found or None, "main": whether the test passed on main, or None if it
    was not run there} for one test. run(kind, index) runs it once and returns its verdict: on ("prefix", N), main with
    the first N of the batch's count entries, or ("alone", N), main with entry N only. The whole batch is known to fail.
    alone holds the indexes of the entries that apply to main on their own. added says that main lacks the test, which
    then cannot pass there, so that a run that does not name it is one before the entry that adds it.

    A failure on main runs again there, up to MAIN_RUNS times in all: main fails the test only if every run does. A lone
    entry that fails a test main passes needs no search.

    The search keeps a prefix that passes and a longer one that fails, so it ends at an entry where the one becomes the
    other. That says the entry brings the failure only if it also fails without the entries before it, twice, since a
    flaky test may fail once. An entry that holds commits of an earlier one does not apply alone: the prefixes just
    before it and with it run again instead, which is what a bisect would send it back for."""
    def fails(kind, index):
        verdict = run(kind, index)
        if verdict == FAILED: return True
        if verdict == PASSED or (added and verdict == UNCLEAR): return False
        return None

    def result(outcome, entry=None): return {"outcome": outcome, "entry": entry, "main": main}

    main = None
    if not added:
        for attempt in range(MAIN_RUNS):
            failed = fails("prefix", 0)
            if failed is None: return result(UNKNOWN)
            if not failed: break
        main = not failed and not attempt
        if failed: return result(ON_MAIN)
        if attempt: return result(FLAKY)
    if count == 1: return result(FOUND, 0)
    good, bad = 0, count
    while bad - good > 1:
        middle = (good + bad) // 2
        failed = fails("prefix", middle)
        if failed is None: return result(UNKNOWN)
        if failed: bad = middle
        else: good = middle
    entry = bad - 1
    if entry in alone:
        for _ in range(2):
            failed = fails("alone", entry)
            if failed is None: return result(UNKNOWN)
            if not failed: return result(TOGETHER, entry)
    elif fails("prefix", good) is not False or fails("prefix", bad) is not True: return result(UNKNOWN)
    return result(FOUND, entry)


def main(arguments):
    """Trace each test that the request file, the one argument, names, and write what was found beside it. Exits 0 once
    every test was traced, whatever was found."""
    from . import merge_queue
    [name] = arguments
    request = json.loads(Path(name).read_text())
    checkout, logs, runs = Path(request["checkout"]), Path(request["logs"]), 0
    on_main = {test: [] for test in request["tests"]}

    def run(test, kind, index):
        nonlocal runs
        runs += 1
        commit = request["prefixes"][index] if kind == "prefix" else request["alone"][str(index)]
        merge_queue.git(checkout, "checkout", "--force", "--detach", commit, hooks=False, check=True)
        # The admission around this program keeps its records here, which a project need not ignore.
        merge_queue.git(checkout, "clean", "-fdq", "-e", "/.build/queuekeeper/", hooks=False, check=True)
        log = logs / f"{request['round']}-trace-{runs}.log"
        # The admission this program holds is in descriptors that it inherited, which the test's own qk reads.
        with log.open("w") as output:
            status = subprocess.run([*request["command"], test], cwd=checkout, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.STDOUT, close_fds=False).returncode
        named = merge_queue.failed_tests(log.read_text(errors="replace"))[0]
        if status == 0: verdict = PASSED
        elif status not in merge_queue.UNITTEST_RERUN_NO_VERDICT and named == [test]: verdict = FAILED
        else: verdict = UNCLEAR
        if kind == "prefix" and not index: on_main[test].append([verdict, str(log)])
        where = (f"the batch's first {index}" if index else "origin/main") if kind == "prefix" else f"entry {index + 1} alone"
        print(f"{test} on {where}, {commit[:12]}: {verdict} (exit {status}); see {log}", flush=True)
        return verdict

    found = {test: trace(lambda kind, index, test=test: run(test, kind, index), len(request["prefixes"]) - 1,
                         {int(index) for index in request["alone"]}, test in request["added"])
             for test in request["tests"]}
    for test, answer in found.items(): answer["mainRuns"] = on_main[test]
    Path(request["result"]).write_text(json.dumps(found))
    return 0
