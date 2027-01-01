"""Queuekeeper's command: a merge queue and build farm for one developer's agents, on that developer's own Macs."""
import argparse
import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback

from . import command_list, lane_width, pins, __version__, agent_hooks, agent_setup, budgets, checkout, count_history, disk, docs, plugins, farm, gate_reuse, git_hooks, git_state, host_health, host_readings, lane_coverage, lane_record, lane_report, lane_results, lane_timing, lane_wait, load_peak, merge_queue, offload_host, \
    plugin_approval, direct_status, launcher_patch, parallel, pre_push, preflight, processes, progress, remote, resources, run_progress, sandbox, shims, function_map, trial, wait_history
from .config import asked_labels, lane_width as config_lane_width, slot_source as config_slot_source, FILE as CONFIG_FILE, PROJECT_CHECKOUT_VARIABLE, PROVISION, TOOLKIT_ROOT, admission as admission_of, release_shortfall, exclusive_refusal, launched, load_project_plugins, lane_to_run, load, parse as parse_configuration, qk_said, \
    source_identity, lane_devices, needed_toolchains, unrun_carry_checks, project_checkout, \
    project_siblings, renamed_plugins_key, self_lane_warnings, sibling_declarations, sibling_folders, sibling_links, sibling_revisions, start_free, stays, unadmitted, unlocked_screen
from .resources import BUSY, FREE_WAIT
from . import interpreters, isolated_execution, isolation, packaged, parameters, slot_sources, views, visibility, toolchains, worktree_links

# The commands that reach the hosts, before each of which plugins.HOST_COMMAND runs.
HOST_COMMANDS = {"run", "admit", "remote", "land", "queue", "disk"}


def fix_hosts(root, hosts):
    """What `doctor` fixes of remote.compare_hosts' report itself, the owner's no longer (the owner's decision,
    2026-11-03): what each plugin fixes (plugins.HOST_FIXES), and another Mac's own toolkit checkout,
    which it fast-forwards to origin/main when it can and reports in toolkitCheckout, an error when it cannot
    (remote.update_there, historical issue 203). On the same connection it asks which folder beside the project
    that its plugins load from another Mac has no checkout of, each an error naming what makes it; unchecked
    when another Mac is not reached (vocaro/queuekeeper#117).
    tests/host_isolation.py replaces it, so that no test changes any Mac. A trial fixes nothing, and says so
    (trial.py, vocaro/queuekeeper#34)."""
    if trial.active():
        hosts.pop("runtimesDiffer", None)
        return {**hosts, "reaped": [], "deletedDefaults": []}
    for fix in plugins.HOST_FIXES: hosts = fix(root, hosts)
    siblings = sibling_folders(root)
    # Another Mac's own toolkit checkout, which it fast-forwards to origin/main when it can; one it must
    # leave as it is is an error, the owner's to decide.
    if "remote" in hosts:
        found, missing = remote.update_there(hosts["host"], siblings)
        hosts["toolkitCheckout"] = found
        # Each folder the project's plugins load from that another Mac has no checkout of, which every lane
        # sent there would fail to load. Setup clones it (vocaro/queuekeeper#777); doctor only says so.
        if siblings and missing is None:
            hosts.setdefault("unchecked", []).append(
                f"whether {hosts['host']} has its own checkout of {', '.join(siblings)}, beside the project's checkout "
                "for its plugins to load from, which it did not report")
        for name in missing or []:
            hosts.setdefault("errors", []).append(
                f"{hosts['host']} has no checkout of {name} in its configured checkout directory, which the project's plugin loads from there, so "
                f"every lane sent there fails to load it; `qk farm setup {remote.called(hosts['host'])} --project PROJECT` "
                f"clones it, or make it there with {remote.sibling_clone(root, name)}")
        for name in found.pop("bareSiblings", []):
            hosts.setdefault("errors", []).append(
                f"{hosts['host']}: "
                + offload_host.bare_folder_advice(f"{name} in its configured checkout directory", remote.sibling_origin(root, name)))
        if found.get("state") == "unchecked":
            hosts.setdefault("unchecked", []).append(f"{hosts['host']}'s own toolkit checkout, which it did not "
                                                     f"report: {found.get('reason')}")
        else:
            line, owner = remote.toolkit_line(hosts["host"], found)
            if line: found["said"] = line
            if owner: hosts.setdefault("errors", []).append(line)
            elif line: print(f"remote: {line}", file=sys.stderr, flush=True)
    elif siblings:
        why = "none is configured" if hosts.get("host") is None else f"{hosts['host']} did not answer the comparison"
        hosts.setdefault("unchecked", []).append(
            f"whether another Mac has its own checkout of {', '.join(siblings)}, beside the project's checkout for "
            f"its plugins to load from, which was not asked since {why}")
    return hosts


def split_warnings(root, config):
    """The gate over its budget and main past its release commit limit, as qk land warns after its result,
    in a project with a Git repository (budgets.py)."""
    try:
        common = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if common.returncode: return []
    return budgets.landing_warnings(root, config, budgets.entries(Path(common.stdout.strip()) / "queuekeeper-queue/entries"))


def refresh_policy(root, stream=None):
    """What the project's policy reader read before a run, for its receipt, or None when none is registered
    (plugins.POLICY)."""
    return plugins.policy(root, stream)


def record(directory, receipt, work):
    """Run work, then write its exit status or failure beside the source identities, and under load the load of this
    Mac while it ran (lane_report.RunLoad), however it ended (vocaro/queuekeeper#133)."""
    directory.mkdir(parents=True, exist_ok=True)
    observations = {name: directory / f"{name}.progress.json" for name in ("run", "compile")}
    for path in observations.values(): path.unlink(missing_ok=True)
    load = lane_report.RunLoad().start()
    try:
        result = work()
        receipt["exitStatus"] = result
    except BaseException as error:
        # A timeout is a wall-clock backstop that a busy host can reach, not a verdict on the work, and nor is a disk
        # that ran out of space (vocaro/queuekeeper#162).
        full = enospc(error)
        receipt["outcome"] = "unmeasured" if isinstance(error, processes.TimedOut) or getattr(error, "timed_out", False) \
            or full else "failed-or-interrupted"
        receipt["error"] = str(error)
        if isinstance(error, processes.Unconfirmed) and isinstance(error.stop_reason, processes.ScreenLocked):
            # Keep the observed cause with the uncertain reservation. screenAfter marks a settled run for queue retry.
            receipt["screenAtStop"] = error.stop_reason.reading
        if full: receipt["outOfSpace"] = str(error)
        raise
    finally:
        receipt["load"] = load.finish()
        kept = {name: value for name, path in observations.items() if (value := progress.recorded(path)) is not None}
        if kept: receipt["stall"] = kept
        (directory / "source.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return result


def enospc(error):
    """Whether error, or an error it was raised from, says the disk is full: processes.OutOfSpace, or an OSError
    with errno ENOSPC, such as a lane's log that could not be written (vocaro/queuekeeper#162)."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, processes.OutOfSpace) or (isinstance(error, OSError) and error.errno == errno.ENOSPC):
            return True
        error = error.__cause__ or error.__context__
    return False


def out_of_space(lane, why):
    """Say that lane's run ran out of disk space, why, and that it is unmeasured, the host's fault and not the
    commits' (lane_results.OUT_OF_SPACE), and return UNMEASURED, which the lane then exits with."""
    print(f"{lane_results.OUT_OF_SPACE}{lane} on {this_mac()}: {' '.join(str(why).split())}", file=sys.stderr)
    print(f"queuekeeper: unmeasured: {lane} ran out of disk space on {this_mac()}, which says nothing of the commits it "
          f"ran; `{qk_said('disk')}` lists what takes the space and "
          f"`{qk_said('disk --delete')}` removes what nobody owns", file=sys.stderr, flush=True)
    return lane_results.UNMEASURED


def slept_since(began):
    """Seconds this Mac slept since remote.asleep() read began, or 0 where either reading is missing or the sleep was
    shorter than remote.SLEEP_NOTED, which two clocks may differ by without any. macOS stops time.monotonic(), its
    CLOCK_UPTIME_RAW, while asleep, and CLOCK_MONOTONIC_RAW runs on (remote.asleep)."""
    now = remote.asleep() if began is not None else None
    slept = now - began if now is not None else 0
    return slept if slept >= remote.SLEEP_NOTED else 0


def slept_failure(status, receipt):
    """Whether a run that ended with status, through a sleep of this Mac, failed in a way the sleep may have caused: any
    failure but a refused usage, a build that failed, which never reads as unmeasured (compile_first), and a command
    that never started. A test's time limit counted on a clock that runs through sleep runs out while nothing runs."""
    return status not in (0, lane_results.UNMEASURED, USAGE) and status not in merge_queue.NO_VERDICT \
        and not compile_failed(receipt) and not receipt.get("notStarted")


def slept_through(lane, slept):
    """Say that lane's run failed across slept seconds of this Mac's sleep, and so is unmeasured, the host's fault and
    not the commits' (vocaro/queuekeeper#198), and return the words, which the run's receipt records as its error, the
    cause the merge queue's hold gives. On 2026-11-16 a ExampleProject gate run on a Mac whose lid closed on battery sent back
    a change to its configuration on two Swift tests that timed out across the sleep."""
    words = (f"{this_mac()} slept for {slept:.0f} s while {lane} ran, and a test's time limit runs on through a sleep "
             "while nothing runs, so its failures say nothing of the commits it ran")
    print(f"queuekeeper: unmeasured: {words}", file=sys.stderr, flush=True)
    return words


def checkout_state(root):
    """The commit the checkout at root has checked out and a digest of its tracked files' changes against it, or None
    where Git cannot say, such as a folder that is no repository. A run on this Mac reads the checkout's live files, so
    a branch switch or a checkout of other files during it changes what it tests (vocaro/queuekeeper#310). Untracked
    files are left out: a lane's own outputs land there, and a run does not read most of them. Optional locks are
    off, so that reading it never takes the index's lock from a session's Git command."""
    command = ["git", "--no-optional-locks", "-C", str(root)]
    try:
        head = subprocess.run([*command, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
        if head.returncode: return None
        diff = subprocess.run([*command, "diff", "--binary", "--no-renames", "HEAD"], capture_output=True, timeout=60)
        names = subprocess.run([*command, "diff", "--name-only", "-z", "--no-renames", "HEAD"], capture_output=True,
                               timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if diff.returncode: return None
    state = {"head": head.stdout.strip(), "changes": hashlib.sha256(diff.stdout).hexdigest()}
    # A digest of each file's own diff, so that a later reading names only the files that differ from this one
    # (vocaro/queuekeeper#463). Both commands list files in the same order; if they disagree, no per-file reading.
    paths = [path for path in names.stdout.decode("utf-8", "surrogateescape").split("\0") if path] \
        if not names.returncode else []
    pieces = re.split(rb"(?m)^(?=diff --git )", diff.stdout)
    pieces = [piece for piece in pieces if piece]
    if len(pieces) == len(paths):
        state["files"] = {path: hashlib.sha256(piece).hexdigest() for path, piece in zip(paths, pieces)}
    return state


def quiet_git(root, *arguments):
    """What a Git command that only reads the checkout at root printed, or nothing when it could not say."""
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *arguments],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def started_here(root, lane, receipt):
    """checkout_state of root as lane's command starts there, after its receipt names the commit it reads. The receipt
    named the checkout as `qk run` was called, and a wait for a slot can be long: a checkout that moved meanwhile is
    named again, so that the run is kept as the commit it reads, not the one it was asked for, and says so."""
    began = checkout_state(root)
    named = (receipt.get("project") or {}).get("revision")
    if began is not None and isinstance(named, str) and named and began["head"] != named:
        print(f"queuekeeper: the checkout {root} moved from {named[:12]} to {began['head'][:12]} while {lane} waited, "
              f"so it runs {began['head'][:12]}", file=sys.stderr, flush=True)
        receipt["project"] = source_identity(root)
    return began


def checkout_moved(root, lane, began):
    """How the checkout at root moved since checkout_state read began as lane's run started, as (words, fields for
    its receipt, whether the run is unmeasured), or None while it holds the same commit and tracked changes, or when
    either reading is missing (vocaro/queuekeeper#310).

    A checkout now at another commit, as after `git switch`, ran part of one commit and part of another: the run is
    unmeasured, its result neither commit's. One at the same commit whose tracked files changed, as after
    `git checkout other -- FILE` or a build that rewrites a tracked file, keeps its verdict, which is what the lane
    read, but is no commit's pass, as a run started with uncommitted changes is not (remote.uncounted). Only the files
    whose own changes differ from those at the start are named, those undone included, not every file with changes
    (vocaro/queuekeeper#463)."""
    now = checkout_state(root) if began is not None else None
    if now is None or now == began: return None
    if now["head"] != began["head"]:
        branch = quiet_git(root, "branch", "--show-current").strip()
        at = f"{now['head'][:12]}" + (f" ({branch})" if branch else "")
        words = (f"the checkout {root} moved from {began['head'][:12]} to {at} while {lane} ran on {this_mac()}, so "
                 f"the run read some of each and its result is neither commit's; run it again once the checkout "
                 "stays at one commit, and do not commit or switch branch in it while a run is running there: "
                 "commit first, hold the commit until the run reports, or work in another worktree")
        return words, {"checkoutMoved": {"from": began["head"], "to": now["head"]}}, True
    before, after = began.get("files"), now.get("files")
    if before is not None and after is not None:
        changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    else:
        changed = quiet_git(root, "diff", "--name-only", "HEAD").splitlines()
    shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
    words = (f"the checkout's tracked files changed while {lane} ran "
             f"({shown or 'the changes it started with, undone'}), so its result is what it read but no pass of "
             f"{began['head'][:12]}: run it again on an unchanged checkout for a pass that counts")
    return words, {"checkoutChanged": {"commit": began["head"], "files": changed}}, False


def host_faulted(lane, status, receipt, results):
    """Why a run of lane that ended with status failed for its Mac's fault, as a plugin read it from results, or None,
    after saying so: a failure, including a build that failed, but not a refused usage or a command that never started
    (plugins.HOST_FAULTS). On 2026-11-19 a StoreUILib gate sent back a one-line change to its configuration on a Metal
    Toolchain mount macOS had replaced, which a worker's cached build plan still named (vocaro/queuekeeper#281)."""
    if status in (0, lane_results.UNMEASURED, USAGE) or status in merge_queue.NO_VERDICT or receipt.get("notStarted"):
        return None
    words = plugins.host_fault(results)
    if words is None: return None
    print(f"queuekeeper: unmeasured: {lane} failed on {this_mac()} for the Mac's fault, which says nothing of the "
          f"commits it ran: {words}", file=sys.stderr, flush=True)
    return words


def group_faulted(status, members, faults):
    """Why a group that ended with status is unmeasured for its Mac's fault alone, or None: every one of members, its
    lanes' receipts by name, that is unmeasured has its reason in faults, {lane: what host_faulted gave}. The reason
    has a kind when they all have that one."""
    unmeasured = [name for name, member in members.items() if member.get("status") == lane_results.UNMEASURED]
    if status != lane_results.UNMEASURED or not unmeasured or any(name not in faults for name in unmeasured): return None
    words = "; ".join(dict.fromkeys(faults[name] for name in unmeasured))
    kinds = {getattr(faults[name], "kind", None) for name in unmeasured}
    kind = kinds.pop() if len(kinds) == 1 else None
    return plugins.HostFault(words, kind) if kind else words


def system_crashed(lane, status, receipt, results, log, began):
    """What shows that a run of lane that ended with status, which began at began, an epoch time, failed only because
    a device's system process crashed, as a plugin corroborated it, or None, after saying so
    (plugins.SYSTEM_CRASHES).
    On 2026-11-12 a SpringBoard crash under a ExampleApp gate sent back a change that had nothing to do with it
    (vocaro/queuekeeper#12)."""
    if began is None or status in (0, lane_results.UNMEASURED, USAGE) or status in merge_queue.NO_VERDICT \
            or receipt.get("notStarted") or compile_failed(receipt):
        return None
    found = plugins.system_crash(results, log, began, time.time())
    if found is None: return None
    print(f"queuekeeper: unmeasured: {lane} failed on {this_mac()} for the Mac's fault, which says nothing of the "
          f"commits it ran: {found['words']}", file=sys.stderr, flush=True)
    return plugins.with_device(found) or found


def failed_short(status, admission, tree):
    """Why a run that ended with status, a failure, failed for want of disk space, or None: a write of its admission
    found the disk full, or the disk is short of QUEUEKEEPER_RUN_FREE_GB now that it has ended. A command that fails
    on a full disk before supervision stops it is the host's fault too (vocaro/queuekeeper#162)."""
    if status in (0, lane_results.UNMEASURED, USAGE) or status in merge_queue.NO_VERDICT: return None
    if admission is not None: return admission.short_of_space(str(tree))
    try: return disk.short_of_space(disk.RUN_FREE, (disk.DATA_VOLUME, str(tree)))
    except ValueError: return None


def compile_failed(receipt):
    """Whether the run's "compileFirst" step ended with a failed build."""
    return receipt.get("compile", {}).get("outcome") == "failed"


def compile_first(lane, root, directory, receipt, limit, env, on_stop, kill_after, wrap=(), stop_when=None, stall=None):
    """A lane's "compileFirst" command, run inside the lane's one admission and environment, so that its xcodebuild or
    swift has the stale-module rebuild the lane's own has (shims.py). Returns (status, seconds left): the
    status of a failed build with None, its output staying in run.log, or None with what remains of limit for the
    lane's command, which shares the lane's one timeout. The step's output moves to compile.log once it has passed, so
    that run.log holds only the tests queuekeeper reads. A build that fails never reads as unmeasured, whatever status it
    exited with; one that reaches the limit raises TimedOut, which is. A lane without the step has its whole limit.
    wrap starts it under the lane's sandbox, as the lane's command starts (sandbox.prepared)."""
    compiled = directory / "compile.log"
    compiled.unlink(missing_ok=True)
    command = lane.get("compileFirst")
    if command is None: return None, limit
    log = directory / "run.log"
    step = receipt["compile"] = {"command": command}
    began = time.monotonic()
    status = processes.run([*wrap, *launched(command, root)], cwd=root, log_path=log, timeout=limit,
                           on_stop=on_stop, env=env, kill_after=kill_after,
                           stall=stall, progress_path=directory / "compile.progress.json",
                           **({"stop_when": stop_when} if stop_when is not None else {}))
    seconds = time.monotonic() - began
    step.update(exitStatus=status, seconds=round(seconds, 3))
    if status == 0:
        os.replace(log, compiled)
        step.update(outcome="passed", log=compiled.name)
        return None, max(limit - seconds, 1)
    step.update(outcome="failed", log=log.name)
    with log.open("a") as file:
        print(f"queuekeeper: the build failed: compileFirst exited {status}, and no test ran", file=file)
    print(f"queuekeeper: the build failed: compileFirst exited {status}, and no test ran; its log is {log}", file=sys.stderr, flush=True)
    return (1 if status == lane_results.UNMEASURED else status), None


def unstartable(command, cwd):
    """Why command cannot start in cwd, or None. An interpreter SCRIPT_RUNNERS names, whose first argument is no option
    and names nothing in cwd, has no file to run, as python3 had no scripts/qk in example-tools's checkout on
    2026-11-13 and exited 2, the status of a failure (vocaro/queuekeeper#108). The check reads the file system, not
    what the interpreter prints. A command the system cannot start at all raises processes.NotStarted instead."""
    if len(command) < 2 or not SCRIPT_RUNNERS.fullmatch(Path(command[0]).name): return None
    script = command[1]
    if script.startswith("-") or (Path(cwd) / script).exists(): return None
    return f"{command[0]} has no {script} to run in {cwd}"


def not_started(directory, receipt, lane, why):
    """Record that the lane's command could not start, why, in its receipt as notStarted and at the end of its log,
    which would otherwise hold an earlier run's, and return NOT_STARTED, which the lane then exits with."""
    receipt["notStarted"] = why
    words = f"queuekeeper: {lane} could not start: {why}"
    with contextlib.suppress(OSError), (directory / "run.log").open("a") as log: print(words, file=log)
    print(words, file=sys.stderr, flush=True)
    return lane_results.NOT_STARTED


def conclude(directory, receipt, status, **fields):
    """Record a completed run's verdict, the status qk run returns, beside its command's exit
    status: passed only for 0, so a zero exit that ran too few tests is failed, and not-started for a command that never
    started (not_started)."""
    outcome = "passed" if status == 0 else "unmeasured" if status == lane_results.UNMEASURED else \
        "not-started" if receipt.get("notStarted") else "build-failed" if compile_failed(receipt) else \
        "not-run" if status == BUSY else "failed"
    receipt.update(outcome=outcome, **fields)
    (directory / "source.json").write_text(json.dumps(receipt, indent=2) + "\n")


def expect_mismatch(error, found, asked, repeats=None):
    """error, a count that differs from --expect's, with how it differs and the rule that --expect counts executed
    tests, skipped and canceled ones excluded, so that a count can be corrected from one run's output. On 2026-11-15
    three of ten ExampleLibrary subagents counted a filter's skipping tests in their --expect, and each run ended unmeasured
    or failed with no word of which count --expect meant, so each was run again (vocaro/queuekeeper#181). asked is the
    N given, and repeats the runs of a series, whose log adds up all of its runs."""
    ran, skipped = found or (0, 0)
    executed = ran - skipped
    expected = asked * repeats if repeats else asked
    over = f" over {repeats} runs" if repeats else ""
    each = " each run's" if repeats else ""
    difference = executed - expected
    words = f"{error}. --expect {asked} counts{each} executed tests, not skipped or canceled ones: {executed} executed{over}"
    if skipped: words += f" and {skipped} skipped, {executed + skipped} selected"
    words += f", {abs(difference)} {'more' if difference > 0 else 'fewer'} executed than the {expected} expected"
    per_run = executed // repeats if repeats else executed
    if executed and (not repeats or executed % repeats == 0):
        if skipped and executed + skipped == expected:
            words += (f". The {skipped} skipped did not run, so the run is unmeasured: if they are meant to skip here, "
                      f"--expect {per_run} counts the tests that ran")
        else:
            words += f". If these are the tests meant, --expect {per_run} is their count"
    return words


def judge(lane, result, log, extra=(), expect=None, results=None):
    """A lane's status and unmeasured tests from its command's status and its log. A completed run
    that executed too few tests raises ValueError: none, where its log reports a count, or fewer than the lane's
    minimumTests, or any count but its minimumTests when the lane says "exactTests": true, so that a count typed by
    hand cannot drift from the tests the lane selects (vocaro/queuekeeper#77). A whole run is held to its lane's
    history apart from this, by held_to_history. results is the run's results folder, whose lane-result records
    (lane_record) count for the tests their producers ran, with what the log counts besides."""
    measured = result in (0, lane_results.UNMEASURED)
    not_run = []
    repeats = lane_results.repeats_asked(extra)
    # --expect counts one run's tests, and a series' log adds up all of its runs.
    asked = expect
    expect = expect * repeats if repeats and expect else expect
    evidence = lane_record.measure(log, results)
    stated, printed = evidence.repeats, lane_results.series_reported(log)
    series = printed if stated is None else stated if printed is None else min(stated, printed)
    if repeats is not None and measured and series != repeats:
        # The command ignored --repeat, or stopped before its series ended: however it ended, the series did not happen.
        cause = f"--repeat {repeats} was asked for, and the lane's log reports no series of {repeats} runs"
        print(f"queuekeeper: unmeasured: {cause}", file=sys.stderr)
        return lane_results.UNMEASURED, [cause]
    # A log that reports a count must report a test that ran, with or without a minimumTests: a run that executed none,
    # or whose every selected test skipped, tested nothing. A lane whose log reports no count, such as a spelling check,
    # is held to none here, and to its history once a whole run has counted (count_history).
    if measured and (lane.get("minimumTests") or expect or evidence.counted is not None):
        # Arguments such as a filter select part of the lane, which must still run a test.
        minimum = 1 if extra or expect or not lane.get("minimumTests") else lane["minimumTests"]
        # The whole lane's count is exact where the lane says so, as --expect makes a filtered run's.
        exact = lane.get("exactTests") and not extra and not expect
        try:
            lane_results.require_counted(evidence.counted, minimum, expected=minimum if exact else expect)
        except lane_results.NotRun as error:
            # Such as a corpus test canceled for a variable this lane's command does not set on its Mac
            # (historical issue 285). The lines give each test's reason: the cause an unmeasured run records.
            if expect: error = expect_mismatch(error, evidence.counted, asked, repeats)
            not_run = [str(error), *lane_results.canceled_tests(log)]
            print("queuekeeper: unmeasured:", *not_run, sep="\n", file=sys.stderr)
        except ValueError as error:
            # An unmeasured part may not have run at all, so the run stays unmeasured. A test the
            # host left unmeasured ran nothing, so it can also be what leaves a run short.
            if expect: error = ValueError(expect_mismatch(error, evidence.counted, asked, repeats))
            if exact:
                # The figure to set, for a count that changed because the lane's tests did.
                observed = evidence.counted[0] - evidence.counted[1] if evidence.counted else 0
                error = ValueError(f'{error}. The lane says "exactTests": true, so its minimumTests, {minimum}, is the '
                                   f"count of the tests it selects: if these {observed} are the tests it should run, set "
                                   f"its minimumTests to {observed}, and otherwise correct what it selects")
            if result == 0 and not evidence.unmeasured: raise error
            print(f"queuekeeper: {error}", file=sys.stderr)
    unmeasured = evidence.unmeasured if measured else []
    failed = evidence.own_failed
    if result == 0 and failed:
        # A record's failure beside a command that says it passed is no verdict on the commits either way.
        unmeasured = [*unmeasured, f"Unmeasured: the lane's result records count {failed} failed test(s), "
                                   "and its command exited 0"]
    if unmeasured or not_run or result == lane_results.UNMEASURED:
        # A skip or cancellation leaves the command's own status at 0, and unmeasured is never green.
        if unmeasured:
            said = "the run's evidence is incomplete or reports tests unmeasured" if evidence.own_gaps else \
                f"{len(unmeasured)} test(s) reported unmeasured"
            print(f"queuekeeper: unmeasured: {said}:", *unmeasured, sep="\n", file=sys.stderr)
        return lane_results.UNMEASURED, list(dict.fromkeys([*not_run, *unmeasured]))
    return result, []


def held_to_history(root, name, lane, receipt, group=None, results=None):
    """Raise ValueError when a passing whole run of the lane name executed fewer tests than its last passing whole run
    on main on this Mac, or on any Mac where this one has none (count_history.dropped). A lane that says "exactTests": true is held to its own count instead,
    and work run here for another Mac is held to the history of the Mac that sent it (remote.held_to_history).
    results is the run's results folder, where the lanes that ran within it left the falls of their counts that a
    trailer declares, which explain a fall of this lane's total; its own go to the run it is within, if any
    (count_history.declared_in, declare_up)."""
    if lane.get("exactTests") or os.environ.get(remote.DISPATCHER): return
    try: store = remote.store(root)
    except (OSError, RuntimeError, subprocess.SubprocessError): return
    falls = []
    why = count_history.dropped(root, store, name, receipt, remote.HERE,
                                say=lambda words: print(f"queuekeeper: {words}", file=sys.stderr, flush=True), group=group,
                                declared=count_history.declared_in(results), falls=falls)
    if why is not None: raise ValueError(why)
    count_history.declare_up(name, falls)


def said_notice(directory, name, lane, limit, stall=False):
    """Show the lane's notice (lane_timing.notice) where its reader looks once a limit stopped it: on standard error,
    which the queue's gate log keeps, and at the end of the lane's log."""
    line = lane_timing.notice_line(name, lane, limit, stall)
    print(line, file=sys.stderr, flush=True)
    with contextlib.suppress(OSError), (directory / "run.log").open("a") as log: log.write(line + "\n")


def lane_command(lane, extra=(), root=None):
    """The command a lane runs, with extra appended, as the keys plugins add to a lane make it
    (plugins.lane_command), such as the Mac desktop plugin's "display". The receipt records it so, with a bare qk as
    configured; with root, the command that starts it in that tree, its bare qk the selected toolkit's bin/qk
    (config.launched), made on the Mac that runs it."""
    command = lane["command"] if root is None else launched(lane["command"], root)
    return plugins.lane_command(lane, [*command, *extra])


# Where the python3 that macOS and Xcode provide is found on a PATH: a Python no one chose for a project.
APPLE_PYTHON = re.compile(r"(/usr/bin/|/Library/Developer/CommandLineTools/|.*\.app/Contents/Developer/)")


def lane_path(search):
    """{"PATH": ...} for a lane this Mac runs, when the python3 that search finds first is Apple's and older than
    Queuekeeper supports, else {}. A lane's bare python3 comes from the PATH of the shell that ran qk, not from the
    interpreter qk runs under: from a Codex Desktop shell, a direct gate met /usr/bin/python3, 3.9.6, and exited 2
    with a failed import (vocaro/queuekeeper#604). The PATH then gets the same supported python3 first as a queue
    worker's does (merge_queue.lane_python). Any other python3, such as a virtual environment's, a version
    manager's or Homebrew's, is a choice and stands, as does a Python that a command names by its path."""
    first = shutil.which("python3", path=search)
    if not first or not APPLE_PYTHON.match(first): return {}
    folder, why = merge_queue.lane_python(search)
    if why: print(f"queuekeeper: the lane keeps {first} as its python3: {why}", file=sys.stderr, flush=True)
    if not folder: return {}
    print(f"queuekeeper: {first} is macOS's own python3, older than Python "
          f"{'.'.join(map(str, merge_queue.SUPPORTED_PYTHON))}, so the lane's python3 is "
          f"{os.path.realpath(os.path.join(folder, 'python3'))}; to run it on {first}, name that path in its command",
          file=sys.stderr, flush=True)
    return {"PATH": os.pathsep.join([folder, search])}


def retire_test_count(root, args):
    """Retire a lane's, or a group member's, inflated count baseline on one Mac by an audit record (qk test-count
    retire), saying which run is held as its baseline after it."""
    path, record = count_history.retirement_plan(root, remote.store(root), args.lane, args.baseline, args.mac,
                                                 remote.HERE, args.reason, group=args.group)
    if not args.dry_run:
        count_history.record_retirement(path, record)
    name = f"{args.group}/{args.lane}" if args.group else args.lane
    tests, following = record["tests"], record["following"]
    after = ("no kept run: the next whole pass on main sets the count" if following is None else
             f"{following['revision'][:12]} on {following['mac']}, which executed {following['executed']} and "
             f"skipped {following['skipped']} ({following['path']})"
             + ("" if following["own"] else f"; {args.mac} has no older pass of its own, so it is held to the tests "
                                            f"that run selected"))
    print(f"{'Would retire' if args.dry_run else 'Retired'} the {name} count baseline on {args.mac} at "
          f"{args.baseline}: {tests['executed']} executed and {tests['skipped']} skipped\n"
          f"Baseline: {record['baseline']['path']}\nHeld to next: {after}\n"
          f"Audit record: {path}\nReason: {record['reason']}")
    return 0


def correct_test_count(root, args):
    if args.operation == "retire": return retire_test_count(root, args)

    def member_command(revision, group, member):
        source = count_history.git(root, "show", f"{revision}:{CONFIG_FILE}")
        if source is None:
            raise ValueError(f"cannot read {CONFIG_FILE} at {revision}")
        lanes = parse_configuration(source).get("lanes", {})
        members = lanes.get(group, {}).get("parallel", [])
        if member not in members:
            raise ValueError(f"{member} is not a member of {group} at {revision}")
        lane = lanes[member]
        if lane.get("exactTests") or lane.get("compileFirst"):
            raise ValueError(f"{member} must use count history and run the same command alone and in {group}")
        return members, lane_command(lane)

    path, record = count_history.correction_plan(root, remote.store(root), args.group, args.member, args.baseline,
                                                 args.mac, remote.HERE, args.reason, member_command, remote.CLEAN)
    if not args.dry_run:
        count_history.record_correction(path, record)
    before, after = record["before"], record["after"]
    print(f"{'Would record' if args.dry_run else 'Recorded'} correction for "
          f"{args.group}/{args.member} on {args.mac} at {args.baseline}: "
          f"{before['executed']} executed and {before['skipped']} skipped -> "
          f"{after['executed']} executed and {after['skipped']} skipped\n"
          f"Baseline: {record['baseline']['path']}\nEvidence: {record['evidence']['path']}\n"
          f"Audit record: {path}\nReason: {record['reason']}")
    return 0


def lane_label(root, config, lane):
    """A lane run's admission label: its project's name, a space and the lane, such as `ExampleLibrary gate`,
    so that two projects' lanes of one name stay apart in waiting messages, the guard and the admission
    log (#51). A space, as in the labels callers pass, such as `warm push REV`, and in an `qk admit`
    command line; no configured project name or lane has one, and a colon would read as one more field
    after the `: ` that waiting messages put before a label. The name is queuekeeper.json's, else the
    checkout's; a linked worktree's directory is named for its session, so it takes its main checkout's."""
    return f"{project_name(root, config)} {lane}"


def project_name(root, config):
    """The project's name as a lane's label gives it (lane_label): git_state.project_name."""
    return git_state.project_name(root, config)


def placement(reason):
    """Where a run ran, for its receipt, so that the share of heavy work each Mac ran can be counted:
    ranOn, `this Mac` or, for work this Mac runs for the Mac that sent it (remote.DISPATCHER), this Mac's own
    name; the name of the Mac; and on the Mac the run started on hereBecause, why the run ran there rather than on
    another Mac of the farm. Work a Mac runs for another says so, and names the Mac that sent it."""
    sender = os.environ.get(remote.DISPATCHER)
    if sender: return {"ranOn": offload_host.mac_name(), "mac": offload_host.mac_name(), "dispatchedFrom": sender}
    return {"ranOn": "this Mac", "mac": offload_host.mac_name(), "hereBecause": reason}


def admission_placement(offered, reason):
    """What a run's admission line says of its placement, which `qk admissions usage` counts: whether queuekeeper placed it
    among the Macs (offered) and why it runs here (because), or the Mac that sent it (remote.DISPATCHER)."""
    sender = os.environ.get(remote.DISPATCHER)
    if sender: return {"dispatchedFrom": sender}
    # With no other Mac configured, Offer.make gives that reason before checking local eligibility.
    declined = offered is not None and (offered.host is None or offered.refused is None)
    return {"offered": declined, "because": reason}


def this_mac():
    """The Mac this queuekeeper runs on, as messages name it (offload_host.this_mac_words)."""
    return offload_host.this_mac_words()


# Seconds between readings while a lane needs the screen unlocked.
SCREEN_POLL = 30
# Limit a reading made while the supervisor is also responsible for a running command.
SCREEN_RUN_READ_LIMIT = 2
# A test's own report that a lock left it unmeasured, such as ExampleProject's `Unmeasured: the screen is locked`.
SCREEN_LOCKED = re.compile(r"(?i)\bscreen is locked\b")


def screen_reading(stream=None):
    """This Mac's screen, read now (offload_host.screen) and said in one line naming the Mac (this_mac)."""
    found = offload_host.screen()
    print(f"queuekeeper: {offload_host.screen_line(found, this_mac())}", file=stream or sys.stderr, flush=True)
    return found


class ScreenWatch:
    """Read the console once per interval, shared by the commands of one admitted lane or group."""

    def __init__(self, reading):
        self.mac = reading["mac"]
        self.locked = reading if reading["state"] == "locked" else None
        self.next_read = time.monotonic() + SCREEN_POLL
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            now = time.monotonic()
            if self.locked is None and now >= self.next_read:
                self.next_read = now + SCREEN_POLL
                reading = offload_host.screen(mac=self.mac, timeout=SCREEN_RUN_READ_LIMIT)
                if reading["state"] == "locked":
                    self.locked = reading
            if self.locked is not None:
                return processes.ScreenLocked(self.locked)


class Watches:
    """The stop conditions of one admitted lane or group as one: the first that says stop (processes.supervise's stop_when)."""

    def __init__(self, watches):
        self.watches = list(watches)

    def __call__(self):
        for watch in self.watches:
            if (reason := watch()) is not None: return reason


def drawing_recorded(receipt, lane, inherited):
    """Record the host's scroll-bar kind and display modes at lane start. A lane's log says them once per Mac:
    nested work and provision before a dispatch record the readings silently."""
    found = receipt["scrollBars"] = offload_host.scroll_bars()
    displays = receipt["displays"] = offload_host.display_reading()
    if inherited or os.environ.get(SELF_LANE) or (lane == "provision" and os.environ.get(remote.DISPATCHER)): return
    where = this_mac()
    print(f"queuekeeper: {offload_host.scroll_bars_line(found, where)}", file=sys.stderr, flush=True)
    print(f"queuekeeper: {offload_host.display_line(displays, where, found['at'])}", file=sys.stderr, flush=True)


# A wait here sleeps with this, so that a stop ends it (processes.stoppable_sleep).
stoppable_sleep = processes.stoppable_sleep


def screen_wait(name, seconds, said, on_locked=None):
    """None once this Mac's screen reads unlocked, within seconds, for a lane that needs it unlocked; otherwise why
    not, after the wait. Each new reading that refuses is said once (said keeps the last); the lane waits instead
    of running unmeasured."""
    deadline = time.monotonic() + max(seconds, 0)
    while True:
        found = offload_host.screen()
        if found["state"] == "unlocked": return None
        if on_locked is not None: on_locked()
        refused, key = remote.screen_refusal(found, this_mac()), (found["state"], found.get("reason"))
        lane_wait.waiting(lane_wait.SCREEN, refused)
        if not said or said[-1] != key:
            print(f"queuekeeper: {name} waits: {refused}", file=sys.stderr, flush=True)
            said.append(key)
        left = deadline - time.monotonic()
        if left <= 0: return refused
        stoppable_sleep(min(SCREEN_POLL, left), "waiting for an unlocked screen")


def screen_relocked(name, context, said):
    """None when this Mac's screen still reads unlocked once admission (context, entered) has given a lane that needs
    it its slots; otherwise why not, after giving the slots back, which started nothing, and saying so once for that
    reading (said keeps it, as screen_wait does). A slot wait can be long, and a screen that locked during it had
    admitted ExampleLibrary's gate to a Mac it could not run on: it held the Mac whole for 10 minutes and gave no verdict
    (vocaro/queuekeeper#217)."""
    try:
        found = offload_host.screen()
    except BaseException as error:
        context.__exit__(type(error), error, error.__traceback__)
        raise
    if found["state"] == "unlocked": return None
    refused, key = remote.screen_refusal(found, this_mac()), (found["state"], found.get("reason"))
    context.__exit__(processes.NotStarted, processes.NotStarted(refused), None)
    lane_wait.waiting(lane_wait.SCREEN, refused)
    print(f"queuekeeper: {name} gave back its admission, unstarted, and waits: {refused}", file=sys.stderr, flush=True)
    said.append(key)
    return refused


# Seconds between readings of free disk space while a lane that fills the disk waits for it, and between the lines
# that say it still waits.
SPACE_POLL, SPACE_SAID = 30, 300


def fills_disk(lane, resource):
    """Whether a lane fills the disk, and so starts only with its start floor free (space_wait): a
    whole-host or exclusive lane, which holds the Mac, or one that builds first ("compileFirst")."""
    return bool(lane.get("wholeHost")) or resource == "exclusive" or "compileFirst" in lane


def start_floors(config):
    """For qk doctor: the start floor in force (disk.free_floor), {"gib", "from"}, for the project and for each of its
    lanes that fills the disk, or why it cannot be read (vocaro/queuekeeper#288)."""
    def floor(configured):
        try:
            gib, variable, whence = disk.free_floor(disk.START_FREE, configured)
        except ValueError as error:
            return {"error": str(error)}
        return {"gib": gib, "from": variable if whence == "set in the environment" else whence}
    lanes = {name: floor(start_free(config, name, lane)) for name, lane in config.get("lanes", {}).items()
             if isinstance(lane, dict) and not unadmitted(lane) and fills_disk(lane, admission_of(lane))}
    return {**floor(start_free(config, None, {})), "lanes": lanes}


def space_wait(name, seconds, paths, floor=None):
    """None once the volumes that hold paths have the start floor free (disk.START_FREE, or floor, the (GiB, where)
    the project's settings give, config.start_free), within seconds, for a lane that fills the disk; otherwise why
    not, after the wait, naming the floor and where it comes from. It waits as for an unlocked screen
    (screen_wait), holding no slot, and says so on standard error and in the lane's wait record: on 2026-11-14 a gate
    that started with too little space ran out part way through and hung for about 90 minutes (vocaro/queuekeeper#162).
    Before it reads the floor, a data volume under disk.LOW_FREE is reclaimed first (space_reclaimed), and a refusal
    says what the reclaim did. A floor that is no number raises ValueError."""
    deadline, said = time.monotonic() + max(seconds, 0), None
    reclaimed = space_reclaimed(name, paths)
    while True:
        short = disk.short_of_space(disk.START_FREE, paths, floor)
        if short is None:
            if said is not None: print(f"queuekeeper: {name} has the disk space it waited for", file=sys.stderr, flush=True)
            return None
        refused = f"{this_mac()} {lane_results.SHORT_OF_SPACE}: {short}" + (f"; {reclaimed}" if reclaimed else "")
        lane_wait.waiting(lane_wait.SPACE, refused)
        if said is None or time.monotonic() - said >= SPACE_SAID:
            print(f"queuekeeper: {name} waits: {refused}", file=sys.stderr, flush=True)
            said = time.monotonic()
        left = deadline - time.monotonic()
        if left <= 0: return refused
        stoppable_sleep(min(SPACE_POLL, left), "waiting for disk space")


def space_reduced(name, context, paths, floor):
    """Give back the slots without starting work if the space check went stale while waiting for admission."""
    try:
        short = disk.short_of_space(disk.START_FREE, paths, floor)
    except BaseException as error:
        context.__exit__(type(error), error, error.__traceback__)
        raise
    if short is None: return None
    refused = f"{this_mac()} {lane_results.SHORT_OF_SPACE}: {short}"
    context.__exit__(processes.NotStarted, processes.NotStarted(refused), None)
    lane_wait.waiting(lane_wait.SPACE, refused)
    print(f"queuekeeper: {name} gave back its admission, unstarted: {refused}", file=sys.stderr, flush=True)
    return refused


# When this process last reclaimed space before a lane (space_reclaimed), by time.monotonic, and how long it then waits
# before it reclaims again: a lane that another Mac may take asks this Mac for space at each of its offers
# (remote.overflow), and each reclaim takes an inventory of the whole Mac.
RECLAIM_EVERY = 900
reclaimed_at = None


def space_reclaimed(name, paths):
    """What reclaiming the data volume before the lane name, which fills the disk, did, in words for its refusal, or
    None when it ran nothing: with the data volume under disk.LOW_FREE (QUEUEKEEPER_DISK_LOW_GB, 0 turns it off), it
    runs `qk disk --delete` here first (disk.reclaim), at most once in RECLAIM_EVERY, for the project whose root is
    the first of paths that is not the data volume. It reclaims stale files before a lane that fills the disk, so the
    lane starts with room; it does not address swap growth from booted simulators (vocaro/queuekeeper#514). A low floor that is no number
    raises ValueError, as the start floor does."""
    global reclaimed_at
    low, variable, whence = disk.free_floor(disk.LOW_FREE)
    if low <= 0: return None
    before = disk.volume_usage(disk.DATA_VOLUME)
    if before is None or before[2] >= low * disk.GIB: return None
    if reclaimed_at is not None and time.monotonic() - reclaimed_at < RECLAIM_EVERY: return None
    reclaimed_at = time.monotonic()
    root = next((path for path in paths if path != disk.DATA_VOLUME), os.getcwd())
    print(f"queuekeeper: {name}: {disk.DATA_VOLUME} on {this_mac()} has {disk.human(before[2])} free, below "
          f"{disk.floor_words(low, variable, whence)}; running `qk disk --delete` before it starts",
          file=sys.stderr, flush=True)
    failed = disk.reclaim(root, f"queuekeeper, before {name} on {this_mac()}")
    after = disk.volume_usage(disk.DATA_VOLUME)
    left = f"{disk.human(after[2])} free" if after is not None else "an unread amount free"
    words = (f"`qk disk --delete` ran first and failed ({failed}), leaving {left}" if failed else
             f"`qk disk --delete` ran first and left {left}, from {disk.human(before[2])}")
    print(f"queuekeeper: {name}: {words}", file=sys.stderr, flush=True)
    return words


def host_readings_began(receipt):
    """Keep what this Mac holds as a lane's command starts, its swap in use and its booted simulators
    (host_readings), in the receipt's `hostReadings.start`, and return it. A reading that cannot be taken is left out."""
    try:
        found = host_readings.take()
        if found is not None: receipt["hostReadings"] = {"start": found}
        return found
    except Exception:  # noqa: BLE001 - a reading only: it never stops a lane
        return None


def host_readings_ended(receipt, began):
    """Add the readings as the command ends to the receipt's `hostReadings.end`, and say both in one line."""
    try:
        found = host_readings.take()
        if found is None and began is None: return
        receipt["hostReadings"] = {**receipt.get("hostReadings", {}), **({"start": began} if began is not None else {}),
                                   **({"end": found} if found is not None else {})}
        said = host_readings.words(receipt["hostReadings"])
        if said: print(said, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - a reading only: it never stops a lane
        pass


@contextlib.contextmanager
def load_peak_kept(receipt):
    """While entered, watch this Mac's load (load_peak); then keep what was ready to run when it was highest in the
    receipt's `hostReadings.peak` and say it in one line, also for a command that was stopped at its limit."""
    watch = load_peak.Watch()
    try:
        with watch: yield
    finally:
        with contextlib.suppress(Exception):
            if watch.peak is not None:
                receipt.setdefault("hostReadings", {})["peak"] = watch.peak
                print(host_readings.PREFIX + load_peak.words(watch.peak), file=sys.stderr, flush=True)


def footprint_recorded(root, config, name, lane, footprint, receipt):
    """Keep what a passing whole run of the lane used (lane_width), in the receipt and this Mac's timing history, and say how
    its declared width compares once the lane has runs enough. Feedback only: nothing it reads changes the lane. A
    measurement that fails is left out."""
    try:
        found = footprint.summary() if footprint is not None else None
        if found is None: return
        slots = resources.limits()["slotsMax"][0]
        declaration = lane_width.declared(lane, slots)
        _written, counts, why = lane_width.record(project_name(root, config), name, found, declaration)
        receipt["footprint"] = {**found, "declared": declaration, "counted": counts, **({"excluded": why} if why else {})}
        said = lane_width.line(project_name(root, config), name, declaration, slots)
        if said: print(said, file=sys.stderr, flush=True)
    except Exception as error:  # noqa: BLE001 - a measurement never stops a lane
        print(f"queuekeeper: the lane's width was not measured: {error}", file=sys.stderr, flush=True)


def admitted_here(stack, name, label, timeout, offered=None, once=False, exclusive=False, model=False, whole_host=False,
                  screen=False, placement=None, space=None, floor=None, *, beside=None, foreground=None, wait_lane=None,
                  limit=None, on_timeout=None, timing_lane=None, width=1, queue_gate=False, slot_source=None,
                  takes_foreground=False, front=False):
    """This Mac's heavy-work admission of the work label names, entered in stack, or the work's status
    instead: its status on another Mac when another Mac took it after all, MISCONFIGURED, or
    BUSY when no admission came, after saying so. Work another Mac did not take (offered), declined
    as busy or not offered while it had no spare capacity and this Mac had, goes to whichever Mac admits
    it first, this Mac asked first (remote.overflow). Other work waits in this Mac's queue for timeout
    seconds, or at most FREE_WAIT with once. A whole-host lane takes every guaranteed slot,
    and every request keeps one place across local waits and its age across remote offers (resources.Place). A
    lane that needs an unlocked screen (screen) is admitted only while this Mac's screen reads unlocked, and waits
    for it as for a slot (screen_wait); a screen that locks while it waits for slots has it give them back and wait
    again (screen_relocked). A lane that fills the disk (space, the paths whose volumes it writes) is
    admitted only once they have the free space it needs, floor or the default, and waits for it the same way
    (space_wait). Its admission
    line says placement (admission_placement). limit is the seconds the work may run when its caller states a limit of
    its own, which its entry records for the work that waits behind it (resources.Admission). timing_lane is the
    identity of the lane whose own work can be compared with earlier passes on this Mac. slot_source, what asked for
    the whole Mac, and takes_foreground, whether the work asked for its foreground, are only recorded (slot_sources)."""
    refused, said = [], []
    place = resources.Place(getattr(offered, "wait", None))
    place.front = front
    place.screen = screen
    if offered is not None: place.started = getattr(offered, "started", place.started)
    # Its own place is no request queued ahead of it when queuekeeper reads this Mac's capacity for it (#186); its
    # label names the places it takes in the other Macs' queues while it waits (remote.Places).
    if offered is not None: offered.place, offered.label = place, label

    def still_eligible():
        found = offload_host.screen(timeout=5)
        if found["state"] != "unlocked":
            reason = remote.screen_refusal(found, this_mac())
            raise resources.AdmissionDeferred(reason)

    def take_slots(seconds, destination, *, foreground_ready=None):
        deadline = time.monotonic() + max(seconds, 0)
        def eligible():
            if foreground_ready is not None: foreground_ready()
            if screen: still_eligible()

        while True:
            if foreground_ready is not None: foreground_ready()
            if space:
                short = space_wait(name, max(deadline - time.monotonic(), 0), space, floor)
                if short is not None:
                    refused.append(short)
                    return None
            if screen:
                locked = screen_wait(name, max(deadline - time.monotonic(), 0), said, on_locked=place.leave)
                if locked is not None:
                    refused.append(locked)
                    return None
            try:
                # qk admit and qk run start every command they admit through processes.supervise (#315).
                # A lane that waited for nothing before it asks for slots asks for them for all its seconds.
                left = max(deadline - time.monotonic(), 0) if space or screen else seconds
                context = resources.Admission(label, exclusive=exclusive, timeout=left,
                                              model=model, whole_host=whole_host, place=place, placement=placement,
                                              supervised=True, wait_lane=wait_lane, limit=limit, timing_lane=timing_lane, width=width,
                                              slot_source=slot_source, foreground=takes_foreground,
                                              eligibility=eligible if screen or foreground_ready is not None else None,
                                              waiting_assertion=(plugins.FOREGROUND.waiting_display_awake
                                                                 if screen and queue_gate
                                                                 else None))
                admission = context.__enter__()
            except resources.ForegroundDeferred:
                # The screen was claimed since this attempt began. Let the foreground wait rejoin later.
                raise
            except resources.AdmissionDeferred as error:
                # The pending record is gone; the same Place reinserts at its original arrival
                # after the lock ends, without holding eligible requests back meanwhile.
                if time.monotonic() >= deadline:
                    refused.append(str(error))
                    return None
                continue
            except TimeoutError as error:
                # Admission published nothing but the place, which the finally below leaves.
                refused.append(error)
                return None
            changed = screen_relocked(name, context, said) if screen else None
            if changed is None and space:
                changed = space_reduced(name, context, space, floor)
            if changed is None:
                destination.push(context)
                return admission
            # The screen locked or free space fell below the floor during the slot wait. The slots have been returned.
            # Wait again with the original place's age, or decline once its time is up.
            if time.monotonic() >= deadline:
                refused.append(changed)
                return None

    def admit(seconds):
        if foreground is None: return take_slots(seconds, stack)
        admission = None

        def acquire(destination, remaining, foreground_ready):
            nonlocal admission
            try:
                admission = take_slots(remaining, destination, foreground_ready=foreground_ready)
                return admission is not None
            except resources.ForegroundDeferred:
                place.leave()
                raise

        with contextlib.ExitStack() as attempt:
            if foreground(attempt, seconds, acquire) is not None:
                # No foreground queue position is held between offers, so retain only the arrival of its place.
                place.leave()
                if not refused: refused.append("the Mac's foreground and admission did not become free together")
                return None
            if admission is None:
                raise RuntimeError("the foreground provider returned without acquiring heavy admission")
            stack.enter_context(attempt.pop_all())
            return admission

    try:
        if beside is not None:
            companion, release = beside
            return remote.wait_beside(offered, admit, timeout, companion, release)
        if offered is not None and offered.busy is not None:
            return remote.overflow(offered, admit, timeout, once, refused, on_timeout=on_timeout)
        # A wait that runs out is BUSY, as with once: nothing ran, which the merge queue counts as no verdict.
        # Raised, TimeoutError is an OSError, which qk run reports as its own error, exit 2 (#268).
        wait_limit = min(FREE_WAIT, timeout) if once else timeout
        admission = admit(wait_limit)
        if admission is None:
            print(f"queuekeeper: {name} not run on {this_mac()}: {refused[-1]}", file=sys.stderr)
            record_admission_decline(refused[-1])
            if on_timeout is not None: on_timeout(wait_limit, str(refused[-1]))
            return BUSY
        return admission
    except (resources.AdmissionRecordError, resources.Withdrawn) as error:
        print(f"queuekeeper: {name} not run on {this_mac()}: {error}", file=sys.stderr)
        return BUSY
    finally:
        # Admitted, admission took the place out of the queue; otherwise the work no longer waits here.
        if place is not None: place.leave()


def offload_wait(root, config, name, extra, expect, exclude, only, *, why="--offload-wait never runs it here",
                 queue_gate=False):
    """`qk run --offload-wait`: run lane name on another Mac of the farm, waiting in its queue for admission as a
    lane placed only there does (remote.there_lane), never here. The merge queue's stacked gate runs so while the
    batch below it gates on this Mac: --offload-only gave it one try at another Mac and no wait, and the Mac read
    free when the stack started was often busy a minute later, when its final lane asked (vocaro/queuekeeper#274).
    A newer bisect half also uses this mode (#293). With multiple eligible Macs, the lane is offered again while
    they are busy instead of waiting on a single Mac. Only hosts in only, when given, and never exclude.
    No Mac to send it to, none reached, or no admission within the bound is BUSY."""
    others = tuple(host for host in (only if only is not None else remote.farm.destinations()) if host != exclude)
    if not others:
        print(f"queuekeeper: {name} not run: {why}, and {remote.NO_MAC}", file=sys.stderr,
              flush=True)
        return BUSY
    try:
        if len(others) > 1:
            return remote.wait_on_farm(root, config, name, extra, expect, others, lane_label(root, config, name),
                                       queue_gate=queue_gate)
        return remote.there_lane(root, config, name, extra, expect, why, hosts=others, queue_gate=queue_gate)
    except remote.Declined as error:
        return declined_everywhere(name, str(error))
    except remote.Misconfigured as error:
        print(f"queuekeeper: {name} not run: {error}", file=sys.stderr, flush=True)
        return remote.MISCONFIGURED
    except remote.Unavailable as error:
        print(f"queuekeeper: {name} not run: {error}", file=sys.stderr, flush=True)
        return BUSY


def declined_everywhere(name, why):
    """Say that name did not run because the Macs' own settings leave no Mac to run it, why, and return
    remote.MISCONFIGURED: a cause in the Macs' settings and no verdict on any commit, which a merge queue holds for
    and does not send back (vocaro/queuekeeper#211)."""
    print(f"queuekeeper: {name} not run: {why}\nqueuekeeper: to fix it, have a Mac take it, in its "
          f"{offload_host.MAC_SETTINGS}, or change what the lane needs",
          file=sys.stderr, flush=True)
    return remote.MISCONFIGURED


def record_admission_decline(reason):
    """Write why admission declined the work where the Mac that sent it reads it back, when it was sent here
    (offload_host.declined_reason); otherwise nothing. Nothing written stops the decline."""
    path = os.environ.get(offload_host.DECLINED)
    if not path: return
    with contextlib.suppress(OSError):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        identifier = os.environ.get(offload_host.ADMISSION_OFFER)
        Path(path).write_text(json.dumps({"offer": identifier, "reason": str(reason)}) if identifier else f"{reason}\n")


def fell_back(name, offered):
    """Say in one line, before the run starts, that work offered to another Mac runs on this Mac, and why, so
    that another Mac's lines a declined offer left above are not read as the run's."""
    above = "; another Mac's lines above are from the offer it did not take" if offered.sent else ""
    print(f"queuekeeper: {name} runs on {this_mac()}, not another Mac: {offered.status}{above}", file=sys.stderr, flush=True)


def unmeasured_screen(name, receipt, reading=None):
    """Report the lock that stopped the command, or read the screen when the command ended unmeasured on its own."""
    where = this_mac()
    print(f"queuekeeper: {name} unmeasured on {where}", file=sys.stderr, flush=True)
    if reading is None:
        reading = screen_reading()
    else:
        print(f"queuekeeper: {offload_host.screen_line(reading, where)}", file=sys.stderr, flush=True)
    receipt["screenAfter"] = reading


SCREEN_STATUS = {"unlocked": 0, "locked": 1, "unknown": 2}


def host_screen(args):
    """`qk host screen [--remote]`: one line, or the reading as JSON, saying whether this Mac's or the second
    Mac's console screen is locked (offload_host.screen), exiting 0 unlocked, 1 locked and 2 unknown. Another
    Mac is read over SSH by the same code, so any Mac's answer is read, never assumed."""
    if args.host and not args.remote: raise ValueError("--host names another Mac that --remote reads")
    if args.remote:
        host = remote.chosen(args.host)
        try:
            found = remote.screen_there(host)
        except remote.Unavailable as error:
            found = {"mac": host, "at": time.strftime("%H:%M:%S"), "state": "unknown",
                     "reason": f"{host} could not be read: {getattr(error, 'problem', None) or error}"}
        if not isinstance(found, dict) or found.get("state") not in SCREEN_STATUS:
            found = {"mac": host, "at": time.strftime("%H:%M:%S"), "state": "unknown",
                     "reason": f"{host} answered {found!r}"}
        where = f"{farm.named(host)} ({found.get('mac')})"
    else:
        found, where = offload_host.screen(), this_mac()
    print(json.dumps(found, indent=2) if args.json else offload_host.screen_line(found, where))
    return SCREEN_STATUS[found["state"]]


# Set to off, work that runs on this Mac does not reap first (reap_here). tests/host_isolation sets it, so that no
# run a test makes, in its process or a child, stops a simulator or releases a reservation of this Mac.
REAP_SWITCH = "QUEUEKEEPER_REAP_BEFORE_RUN"
# The status of a command that refused how it was called, as argparse's does: lane_report.before_tests leaves it as it
# is, since it already tells a refusal apart from a test's failure.
USAGE = 2
# The interpreters whose first argument, when it is no option, is the file they run (unstartable).
SCRIPT_RUNNERS = re.compile(r"(python|pypy)(\d+(\.\d+)*)?|(ba|z|da|k)?sh")


# Where a run of a lane on this Mac keeps its log, receipt and results while another run of that lane from the same
# checkout holds .build/queuekeeper/LANE: .build/queuekeeper/RUNS/LANE/TIME-PID/, as each dispatch keeps its own
# (remote.DISPATCHES), and where a run that did not pass leaves a copy of its log, receipt and results when it ends
# (lane_report.Report.keep, vocaro/queuekeeper#554). Which stay is decided by state, never by age or count
# (superseded, historical issue 559): only a pass goes.
RUNS = lane_report.RUNS


def lane_directory(stack, root, lane):
    """Where this run of lane on this Mac keeps its log, receipt and results: .build/queuekeeper/LANE, which one run
    at a time holds, by an flock that stack releases when the run ends. A run that starts while another run of the
    lane from this checkout holds it keeps a directory of its own, named for its start and its process as a
    dispatch's is, and says so, and its summary names that directory's log and receipt (lane_report). Two runs of one
    lane here from one checkout shared the lane's: the second emptied the first's results and wrote over its log, so
    that the first read the second's tests as its own (vocaro/queuekeeper#9). Each such directory that superseded
    says is done with goes, named as it goes; no age or count decides it."""
    base = Path(root) / ".build/queuekeeper"
    runs = base / RUNS / lane
    runs.mkdir(parents=True, exist_ok=True)
    lock = os.open(runs / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    stack.callback(os.close, lock)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        own = runs / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}")
    else:
        return base / lane
    own.mkdir(exist_ok=True)
    print(f"queuekeeper: another run of {lane} from this checkout is running on this Mac, so this run keeps its log, "
          f"receipt and results in {own}, not {base / lane}", file=sys.stderr, flush=True)
    later = [path for path in sorted(runs.iterdir()) if path.is_dir() and path != own]
    for index, old in enumerate(later):
        if not superseded(old, later[index + 1:]): continue
        shutil.rmtree(old, ignore_errors=True)
        print(f"queuekeeper: removed {old}: it passed, and a later run of {lane} has finished since", file=sys.stderr,
              flush=True)
    return own


def run_ended(run):
    """The receipt of a run's directory under RUNS when the process its name ends with has ended and the receipt, which
    says how the run concluded, can be read; otherwise None."""
    process = run.name[17:] if run.name[16:17] == "-" else ""
    if not process.isdigit() or lane_wait.alive(int(process)): return None
    try: receipt = json.loads((run / "source.json").read_text())
    except (OSError, ValueError): return None
    return receipt if isinstance(receipt, dict) and "outcome" in receipt else None


def superseded(run, later):
    """Whether a run's directory under RUNS may go, by its state alone: its receipt says it passed, its process has
    ended, so that nothing still writes or reads it (a run's summary reads its own), and a run of the lane after it, one
    of later, has finished too. A run that failed, was unmeasured, never started or was lost with no receipt, and any
    whose receipt cannot be read, stay until the worktree goes: they are what a session diagnoses
    (historical issue 559)."""
    receipt = run_ended(run)
    if receipt is None or receipt.get("outcome") != "passed" or receipt.get("exitStatus") != 0: return False
    return any(run_ended(path) is not None for path in later)


def reap_here(root, inherited):
    """Before heavy work runs on this Mac, the reap that runs before work is sent to another Mac (remote.execute):
    the stale simulators of the project's pool and of the pools its checkouts name shut down, and the pool
    reservations reap proves dead released (offload_host.reap, remote.reap_request), within REAP_SECONDS. Each stop,
    failure, release and problem goes to standard error as a dispatch says them (remote.reap_lines), and the work
    runs all the same; the lines are returned. Work a dispatch sent here was reaped by that dispatch, and work that
    inherited an admission (inherited) by the run it is nested in, so neither reaps again."""
    if os.environ.get(REAP_SWITCH, "").strip().lower() == "off": return []
    if inherited or os.environ.get(remote.DISPATCHER): return []
    # offload_host.reap never raises; it says what it could not read or do in its report's problem.
    report = offload_host.reap(remote.ROOT, **remote.reap_request(root))
    lines = remote.reap_lines(remote.HERE, report, listing=False)
    for line in lines: print(f"queuekeeper: {line}", file=sys.stderr, flush=True)
    return lines


def admitted_tree(stack, root, name, offered, receipt):
    """The checkout a lane this Mac admitted runs in, after recording in receipt the tree it reads, or 2 after
    saying why it cannot run. A run in root reads the working tree as it is once admitted, not as it was when the
    work was offered or queued, so a lane this Mac takes after sending another Mac a commit runs in root only
    while the tree is still that commit's (remote.moved_trees), and receipt's sent names that commit.

    Once the project's tree is no longer what was sent, the lane runs from what was sent, in a temporary worktree
    at that commit with the toolkit beside it that QUEUEKEEPER_ROOT names, entered in stack, as `qk admit` runs its
    command (from_sent), and receipt's sentTree says so. It used to end with exit 2 there, after its wait for a
    slot: on 2026-11-13 a lane another Mac declined waited 104 s here and then refused over a documentation
    edit the session made meanwhile (vocaro/queuekeeper#136).

    When only the toolkit's tree changed, the lane runs in root with the toolkit as sent, from a temporary worktree
    of it that QUEUEKEEPER_ROOT names, entered in stack (remote.sent_toolkit), and receipt's sentToolkit says so. A
    session editing Queuekeeper's checkout, or a landing that moved it, otherwise ended with exit 2 a gate that had
    waited here for a Mac (vocaro/queuekeeper#33)."""
    moved = remote.moved_trees(root, offered)
    if any(not what.startswith("toolkit") for _checkout, _commit, what, _changes in moved):
        tree = from_sent(stack, root, offered.sent, moved, receipt, name)
        if isinstance(tree, int): return tree
        stack.enter_context(patch_environment({"QUEUEKEEPER_ROOT": str(tree[1])}))
        return tree[0]
    for _checkout, commit, what, changes in moved:
        why = f"the {what} changed after {commit[:12]} was sent to another Mac:\n{changes}"
        try: toolkit = stack.enter_context(remote.sent_toolkit(offered.sent))
        except (OSError, RuntimeError) as error:
            print(f"queuekeeper: {name} not run on this Mac: {why}\nqueuekeeper: and no worktree of the toolkit that was "
                  f"sent could be made here: {error}", file=sys.stderr, flush=True)
            return 2
        print(f"queuekeeper: {name} runs on this Mac with the toolkit that was sent, {commit[:12]}, from a temporary "
              f"worktree, {toolkit}, since {why}\nqueuekeeper: the toolkit's checkout stays as it is, and the worktree "
              "goes when the run ends", file=sys.stderr, flush=True)
        stack.enter_context(patch_environment({"QUEUEKEEPER_ROOT": str(toolkit)}))
        receipt["sentToolkit"] = {"toolkit": str(toolkit), "commit": commit, "changes": changes}
    receipt["project"] = source_identity(root)
    if offered is not None and offered.sent.get("commit"): receipt["sent"] = offered.sent["commit"]
    return root


def from_sent(stack, root, sent, moved, receipt, name="the command"):
    """(checkout, toolkit) of the worktrees from which `qk admit` runs its command on this Mac, or `qk run` the
    lane name, entered in stack, after recording them in receipt; or 2 after saying why not. Work this Mac takes
    after sending another Mac a commit runs from that commit once the tree here is no longer that commit's
    (remote.moved_trees), in a temporary worktree at it, as another Mac runs it, rather than from the changed
    tree or not at all: the session may go on editing meanwhile, and the result is that of what was sent
    (historical issue 276, whose command waited behind a gate here and then refused over an unrelated
    documentation edit; vocaro/queuekeeper#136, the same for a lane). The worktrees go when the work ends, however
    it ends (remote.sent_tree)."""
    why = "; ".join(f"the {what} changed after {commit[:12]} was sent to another Mac:\n{changes}"
                    for _checkout, commit, what, changes in moved)
    try:
        checkout, toolkit = stack.enter_context(remote.sent_tree(
            root, sent, any(what.startswith("toolkit") for _checkout, _commit, what, _changes in moved)))
    except (OSError, RuntimeError) as error:
        print(f"queuekeeper: {name} not run on this Mac: {why}\nqueuekeeper: and no worktree of what was sent could be made "
              f"here: {error}", file=sys.stderr, flush=True)
        return 2
    print(f"queuekeeper: {name} runs on this Mac from what was sent, {sent['commit'][:12]}, in a temporary worktree, "
          f"{checkout}, since {why}\nqueuekeeper: the session's tree stays as it is, and the worktree goes when "
          f"{'the command' if name == 'the command' else 'the run'} ends", file=sys.stderr, flush=True)
    receipt["project"] = source_identity(checkout)
    receipt["sent"] = sent["commit"]
    receipt["sentTree"] = {"checkout": str(checkout), "toolkit": str(toolkit),
                           "moved": [{"tree": what, "commit": commit, "changes": changes}
                                     for _checkout, commit, what, changes in moved]}
    return checkout, toolkit


def matching_directory(root):
    """The current directory relative to the checkout root's top level, which the command runs in: "." outside it."""
    top = Path(remote.git(root, "rev-parse", "--show-toplevel")).resolve()
    try:
        return Path.cwd().resolve().relative_to(top)
    except ValueError:
        return Path(".")


def ended_socket(descriptor):
    """Whether a socket has ended with nothing left to read, which supplies the EOF that /dev/null does. An open one with
    nothing to read may still be sent input, as when a program that started this one writes to it later."""
    try:
        with socket.socket(fileno=os.dup(descriptor)) as stream:
            return stream.type == socket.SOCK_STREAM and not stream.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except OSError:  # Nothing to read yet, or nothing that can be peeked at.
        return False


def redirected_stdin():
    """Whether the command would lose this Mac's redirected input if it ran on another Mac."""
    try:
        source = os.fstat(0)
    except OSError as error:
        if error.errno == errno.EBADF: return False  # Closed stdin carries no input.
        raise
    if stat.S_ISSOCK(source.st_mode): return not ended_socket(0)
    if not stat.S_ISCHR(source.st_mode): return True
    # A terminal keeps existing placement; /dev/null supplies the same EOF on either Mac.
    return not os.isatty(0) and source.st_rdev != os.stat(os.devnull).st_rdev


def here_because(args, work, inherited):
    """Why `qk admit` runs its command on this Mac without offering it to another Mac, or None to offer it there
    first, as a lane is (the owner's decision, 2026-11-07)."""
    if args.here: return "qk admit --here"
    # Work another Mac runs for the Mac that sent it runs there, where it was sent.
    if os.environ.get(remote.DISPATCHER): return "sent here by the Mac that dispatched it"
    # Foreground work holds the foreground of the Mac it runs on (foreground.py).
    if work.foreground: return "foreground work runs on the Mac whose foreground it holds"
    if inherited: return "nested in the admission it inherits"
    # The parts of a self lane share build products, so all run on the Mac where the lane runs (SELF_LANE).
    lane = os.environ.get(SELF_LANE)
    if lane: return f"a part of the self lane {lane}, whose parts share build products on the Mac where it runs"
    return None

def declared_toolchains(stack, root, config, labels, receipt, *, lane_tree=None):
    """Verify the tools of the labels this execution needs, keeping its effective PATH until admission ends."""
    declaration = toolchains.required(config, labels)
    if not declaration:
        return None
    configured = toolchains.environment(declaration, os.environ)
    stack.enter_context(patch_environment({"PATH": configured.get("PATH")}))
    env = shims.environment(os.environ, lane_tree) if lane_tree is not None else os.environ
    checks = toolchains.verify(declaration, env)
    try:
        toolchains.keep(project_name(root, config), receipt["project"].get("revision"), checks, declarations=declaration)
    except OSError as error:
        print(f"queuekeeper: could not keep advisory toolchain checks: {error}", file=sys.stderr)
    receipt["toolchainChecks"] = checks
    if toolchains.passed(checks):
        return None
    for line in toolchains.lines(checks):
        print(f"queuekeeper: {line}", file=sys.stderr, flush=True)
    labels = [label for label, tools in checks.items() if not toolchains.passed({label: tools})]
    return (f"{this_mac()} {remote.UNPROVISIONED}: declared toolchain check failed; "
            f"check the tools with `{remote.toolchain_check(None, labels)}`, run on {this_mac()}")


def record_toolchain_refusal(directory, receipt, message):
    """An environment refusal preserves the reading but has no command verdict or test counts."""
    receipt.update(outcome="not-run", exitStatus=remote.MISCONFIGURED, error=message)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "source.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return remote.MISCONFIGURED


def provisioned_here(root, config, lane, receipt, inherited, directory, on_stop=None, tree=None):
    """None once the project's provision lane, if it has one, has run in this checkout before lane runs on this Mac,
    as it runs in another Mac's checkout before a lane sent there (offload_host); otherwise the status lane ends
    with, after saying why it did not run. A bare `qk run gate` that stayed here ran only the gate, so it passed or
    failed by the Mac it landed on, and a queue gate that fell back here found a checkout its provision lane had
    prepared on another Mac, or on none (vocaro/queuekeeper#19). It runs as `qk run --here provision`, a lane of
    its own with its own receipt and log, nested in the admission lane holds, or admitted itself before a self lane.
    Not before the provision lane itself, nor for work nested in an admission or a self lane, which the run around
    it provisioned, nor for work a dispatch sent here, which provisioned this checkout as a step of its own.

    A provision lane that fails here ends lane as one that fails on another Mac does (remote.execute): with
    remote.MISCONFIGURED, this Mac's environment and no verdict on lane's commit, which the merge queue holds for
    and does not send back (the owner's decision, 2026-11-15). One that got no admission or ended unmeasured ran
    nothing to judge, and lane ends as it did. One whose command itself exited 75 failed (offload_host.command_exited).

    tree is the worktree of what was sent, when lane runs from it (admitted_tree). The provision lane runs there.
    Its own log goes with the worktree, so what qk run said of it is kept in the lane's run directory, beside its
    own log and receipt."""
    if lane == "provision" or "provision" not in config.get("lanes", {}): return None
    if inherited or os.environ.get(SELF_LANE) or os.environ.get(remote.DISPATCHER): return None
    # With the toolkit the lane runs with: the one that was sent, once its checkout has moved (admitted_tree).
    toolkit = Path(receipt.get("sentTree", {}).get("toolkit") or receipt.get("sentToolkit", {}).get("toolkit")
                   or TOOLKIT_ROOT)
    said, declined = directory / "provision.log", directory / "provision-declined.txt"
    sent, root = tree is not None, root if tree is None else tree
    declined.unlink(missing_ok=True)
    began = time.time()
    with resources.child_requests(), patch_environment({offload_host.DECLINED: str(declined)}):
        status = processes.run([sys.executable, str(toolkit / "bin/qk"), "--project", str(root), "run", "--here",
                                "provision"], cwd=root, log_path=said, on_stop=on_stop)
    if not status:
        # The provision lane reported into this lane's wait record, as on another Mac (lane_wait.begin); the
        # record is this process's again, whose start a stacked gate reads (merge_queue.Worker.admitted_mac).
        lane_wait.running()
        return None
    separate_run = directory != root / ".build/queuekeeper" / lane
    log = said if sent or separate_run else root / ".build/queuekeeper/provision/run.log"
    if status == lane_results.UNMEASURED or status == BUSY and not offload_host.command_exited(
            root / ".build/queuekeeper/provision/source.json", BUSY, began, declined):
        why = offload_host.declined_note(declined) if status == BUSY else ""
        print(f"queuekeeper: {lane} not run on this Mac: its provision lane gave no verdict here (exit {status})"
              f"{f': {why}' if why else ''}; what qk run said of it is in {said}", file=sys.stderr, flush=True)
        return status
    print(f"queuekeeper: {lane} not run: {this_mac()} {remote.UNPROVISIONED}: the provision lane exited {status} in "
          f"{f'the worktree of what was sent, {root}' if sent else root}, so {lane} did not run here; its log is {log}\n"
          f"queuekeeper: to fix it, give this Mac what provisioning needs, which that log names, and run `qk run {lane}` "
          f"again; what qk run said of the provision lane is in {said}", file=sys.stderr, flush=True)
    return remote.MISCONFIGURED


# Set by qk run for the command of a self lane, to the lane's name: each `qk admit` its script runs stays on the
# Mac where the lane runs, since one part builds what the next runs (config.unadmitted).
SELF_LANE = "QUEUEKEEPER_SELF_LANE"


@contextlib.contextmanager
def patch_environment(values):
    """os.environ with values set, a value of None unset, for the commands started meanwhile, and as it was afterwards."""
    before = {key: os.environ.get(key) for key in values}
    os.environ.update({key: value for key, value in values.items() if value is not None})
    for key in [key for key, value in values.items() if value is None]: os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in before.items():
            if value is None: os.environ.pop(key, None)
            else: os.environ[key] = value


def screen_window_wait(name, label, waiting, *, fallback=None):
    """waiting, or the wait the window the session holds this Mac's foreground for bounds when its last start is
    earlier: foreground work here waits for admission only until the last start that can finish before that
    reservation's expected release, as work on a held device does (vocaro/queuekeeper#362)."""
    screen = plugins.FOREGROUND.window_wait(name, label, fallback=fallback)
    return screen if screen is not None and (waiting is None or screen.latest < waiting.latest) else waiting


# Words that name something to ask qk, not a command to run: `qk admit status` is a slip for `qk admissions now`.
ASKS = {"status", "now"}


def admit_slip(command, subcommands):
    """Why `qk admit WORD ...`, with no --, is refused before any request is made, or None. A first word that names
    a qk subcommand or a status verb and no executable on PATH is a mistaken `qk admit status`, which would queue a
    command of that name (vocaro/queuekeeper#537). A real executable of any name, and a path, still run; --
    `qk admit -- status` always does."""
    word = command[0] if command else ""
    if not word or "/" in word or word not in ASKS | subcommands or shutil.which(word): return None
    return (f"`{word}` is not a command to run here, and `qk admit` does not report: see `qk admissions now` for "
            f"what holds a slot. To run a command named `{word}`, write `qk admit -- {shlex.join(command)}`")


def admit_report(root, args, config, device_window):
    if not args.json: return admit(root, args, config, device_window=device_window)
    result = {"schemaVersion": 1, "operation": "admit"}
    with contextlib.redirect_stdout(sys.stderr):
        status = admit(root, args, config, device_window=device_window, json_result=result)
    print(json.dumps({**result, "exitStatus": status}), flush=True)
    return status


def admit(root, args, config=None, *, device_window=None, json_result=None):
    """`qk admit`'s status. A command that failed on another Mac for an executable that Mac lacks and this Mac has
    gives no verdict there, as a misconfigured Mac gives none (remote.MISCONFIGURED), and a command started by hand
    runs again on this Mac (vocaro/queuekeeper#464). A queue worker's gate does not: its no verdict is for the queue."""
    placed = {}
    status = admit_placed(root, args, config, device_window=device_window, json_result=json_result, placed=placed)
    tool = getattr(placed.get("offered"), "lacks", None)
    if not tool: return status
    mac = placed["offered"].sent["ran"].get("mac") or "another Mac"
    print(f"queuekeeper: no verdict: {mac} lacks `{tool}`, which this Mac has", file=sys.stderr, flush=True)
    print(f"queuekeeper: {remote.missing_tool_advice(config, tool, mac)}", file=sys.stderr, flush=True)
    if os.environ.get(remote.QUEUE_GATE): return remote.MISCONFIGURED
    print(f"queuekeeper: running the command again on {this_mac()}", file=sys.stderr, flush=True)
    return admit(root, argparse.Namespace(**{**vars(args), "here": True}), config, device_window=device_window,
                 json_result=json_result)


def admit_placed(root, args, config=None, *, device_window=None, json_result=None, placed=None):
    # A command goes to the Mac with spare capacity for it and the most headroom, as a lane does, and runs there
    # in the checkout's directory that matches the current one; what it changed in the checkout's files that Git does
    # not ignore comes back (remote.brought_back). --here, its paths and devices, nested and foreground work, and a
    # self lane's parts keep it here.
    # Without a leading --, argparse collected the command, and a later -- belongs to it.
    command = args.command + ([] if args.passed is None else ["--", *args.passed]) if args.command else args.passed
    if not command: raise ValueError("Name the command: qk admit [--exclusive | --model] [--here] -- COMMAND")
    if args.time_limit <= 0: raise ValueError("--time-limit needs a positive number of seconds")
    config = config if config is not None else load(root)
    refused = exclusive_refusal(config, command) if args.exclusive else None
    if refused: raise ValueError(f"qk admit --exclusive refused: {refused}")
    # The project's own "labels" are every admitted command's default, which --label adds to (vocaro/queuekeeper#464).
    labels = tuple(dict.fromkeys([*config.get("labels", []), *remote.command_labels(args)]))
    kind = ["--exclusive"] if args.exclusive else ["--model"] if args.model else []
    # Only a limit of its own goes to another Mac, whose toolkit may not take the option.
    if args.time_limit != processes.DEFAULT_LIMIT: kind += ["--time-limit", f"{args.time_limit:g}"]
    # Foreground work holds the foreground of the Mac it runs on: another Mac's, which queuekeeper takes for it, or this
    # Mac's, which the session holds within the owner's window. qk remote admit sends it there.
    work = plugins.asked(args)
    second = work.foreground and plugins.FOREGROUND.foreground_mac()
    if work.foreground and not second: plugins.FOREGROUND.require_foreground()
    # Nested work runs inside the admission it inherits, here.
    inherited = bool(os.environ.get(resources.TOKEN))
    reason = here_because(args, work, inherited)
    # The built-in runners consume their arguments, so an inherited stream does not pin their admission.
    if reason is None and RUN_AGAIN is None and redirected_stdin():
        reason = "its standard input is redirected"
        # A socket is rarely a redirection the caller wrote: a program that runs commands, such as an agent's
        # shell, may leave one open and never write to it.
        if stat.S_ISSOCK(os.fstat(0).st_mode):
            reason = "its standard input is a socket that may carry input; </dev/null lets another Mac run it"
        print(f"queuekeeper: keeping the command on {this_mac()}: {reason}", file=sys.stderr, flush=True)
    # What this Mac's own settings decline of exclusive work and model runs (remote.here_unfit, vocaro/queuekeeper#211):
    # such a command runs only on another Mac, if one can start it now. Nested work runs inside its admission, a
    # self lane's parts run where the lane started, and work another Mac sent here was placed by this Mac's reading
    # there.
    declined = remote.here_unfit(exclusive=args.exclusive, model=args.model) \
        if (args.exclusive or args.model) and not inherited and not os.environ.get(remote.DISPATCHER) \
        and not os.environ.get(SELF_LANE) else None
    # Labels are an explicit requirement even inside an inherited admission or a received dispatch. One that names a
    # declared toolchain is met by a check of its tools, which work that stays here gets as it starts.
    settled = [label for label in labels if label not in config.get("toolchains", {})]
    missing = remote.here_unfit(labels=settled) if settled else None
    if missing is None and not inherited and not os.environ.get(remote.DISPATCHER):
        judged = remote.judged_lane(config)
        eligible, settings = remote.Eligibility(root, config, lane=judged, labels=labels), remote.settings_here()
        if isinstance(settings, dict):
            # A rerun of a lane's failed test that stays here counts only on a Mac that may take the lane.
            asks = reason is None or judged is not None
            why = None if asks else eligible.excluded(settings)
            missing = f"this Mac: {why}" if why else eligible.refusal(None, settings) if asks else None
        elif eligible.tools: missing = settings
    if reason is not None and missing is not None:
        print(f"queuekeeper: the command not run: it runs on this Mac ({reason}), and {missing}",
              file=sys.stderr, flush=True)
        return lane_results.UNMEASURED
    if declined is not None and reason is not None:
        raise ValueError(f"the command not run: it runs on this Mac ({reason}), and {declined}")
    offered = None
    if reason is None:
        # The Mac with spare capacity for it and the most headroom (remote.first_command, admitted_here).
        offered_command = command
        if command == RUN_AGAIN and command[1] == str(TOOLKIT_ROOT / "bin/qk"):
            # The receiver sets QUEUEKEEPER_ROOT to the toolkit dispatched with the project.
            # Only the generated launcher changes. Runner arguments still go through the path checks.
            offered_command = ["/bin/sh", "-c", 'exec python3 "$QUEUEKEEPER_ROOT/bin/qk" "$@"', "qk", *command[2:]]
        offered = remote.first_command(root, config, offered_command, kind, labels=labels)
        placed["offered"] = offered
        if not isinstance(offered.status, str):
            if missing is not None and offered.status == remote.MISCONFIGURED and offered.hosts \
                    and all(host in offered.unfit for host in offered.hosts):
                return lane_results.UNMEASURED
            return offered.status
        reason = offered.status
        if missing is not None:
            print(f"queuekeeper: the command not run: {missing}, and no other Mac took it: {reason}",
                  file=sys.stderr, flush=True)
            return BUSY if offered.busy is not None else lane_results.UNMEASURED
        if declined is not None:
            print(f"queuekeeper: the command not run: {declined}, and no other Mac took it: {reason}", file=sys.stderr,
                  flush=True)
            return BUSY
    # The policy goes to stderr so that stdout carries only the command's own output.
    receipt = {"project": source_identity(root), "toolkit": source_identity(TOOLKIT_ROOT),
               "policy": refresh_policy(root, sys.stderr), "command": command,
               "directory": str(Path.cwd()), "exclusive": args.exclusive, "model": args.model,
               "foreground": work.foreground, "timeLimit": args.time_limit, **placement(reason),
               **lane_timing.timeout_exclusion_fields()}
    if pins.held(): receipt["siblings"] = pins.recorded(pins.held())
    with processes.forwarding_signals(), contextlib.ExitStack() as stack:
        asked = time.monotonic()
        waiting = plugins.DEVICES.window_wait("the command", device_window, " ".join(command))
        if work.foreground and not second: waiting = screen_window_wait("the command", " ".join(command), waiting)
        allowed = waiting.seconds if waiting is not None else lambda seconds: seconds
        closed = plugins.DEVICES.window_closed("the command", waiting)
        if closed is not None: return closed
        def take_foreground(attempt, seconds, acquire):
            return plugins.FOREGROUND.foreground_held(
                attempt, "the command", " ".join(command), seconds, expected=args.time_limit,
                why=work.hold_reason, again=shlex.join(["qk", "admit", *plugins.forwarded(args), "--", *command]),
                acquire=acquire)

        def timed_out(seconds, why):
            json_result.update(outcome="timed-out", commandRan=False, timeoutSeconds=seconds, reason=why)

        admission = admitted_here(stack, "the command", " ".join(command), allowed(args.timeout), offered, args.if_free,
                                  args.exclusive, args.model, front=getattr(args, "front", False),
                                  placement=admission_placement(offered, reason),
                                  foreground=take_foreground if second else None,
                                  limit=args.time_limit if args.time_limit != processes.DEFAULT_LIMIT else None,
                                  on_timeout=timed_out if json_result is not None else None,
                                  slot_source=slot_sources.EXCLUSIVE_OPTION if args.exclusive else None,
                                  takes_foreground=bool(work.foreground))
        if isinstance(admission, int): return plugins.DEVICES.not_admitted("the command", waiting, admission)
        closed = plugins.DEVICES.window_closed("the command", waiting)
        if closed is not None: return closed
        if second: plugins.FOREGROUND.foreground_admitted(args.time_limit)
        sent = offered.sent if offered is not None else {}
        # Once the tree here is no longer what was sent, the command runs from what was sent (#276).
        moved = remote.moved_trees(root, offered)
        tree = from_sent(stack, root, sent, moved, receipt) if moved else None
        if isinstance(tree, int): return tree
        if tree is None:
            receipt["project"] = source_identity(root)
            if sent.get("commit"): receipt["sent"] = sent["commit"]
        receipt["queueSeconds"] = round(time.monotonic() - asked, 3)
        if device_window is not None: plugins.DEVICES.report_window(device_window, receipt["queueSeconds"])
        if offered is not None:
            receipt["hereBecause"] = offered.status
            fell_back("the command", offered)
        reap_here(root, inherited)
        if message := declared_toolchains(stack, root, config, labels, receipt):
            print(f"queuekeeper: the command not run: {message}", file=sys.stderr, flush=True)
            if json_result is not None: json_result.update(outcome="not-run", commandRan=False, reason=message)
            return record_toolchain_refusal(root / ".build/queuekeeper/admit", receipt, message)
        def run_command():
            # Finalize the alert report before record() writes the receipt, while admission still holds.
            with resources.child_requests(), contextlib.ExitStack() as alert_stack:
                alerts = plugins.FOREGROUND.guarded_alerts(alert_stack, " ".join(command), receipt, work.apps) \
                    if work.foreground else None
                if isinstance(alerts, int): return alerts
                # Another Mac's Notification Center windows, under the foreground queuekeeper holds there (#204).
                blocked = plugins.FOREGROUND.cleared_notifications(receipt) if second else None
                if blocked is not None: return blocked
                for prepare in plugins.PREPARE_LANE: prepare(root, config)
                # What they printed, such as an artifact check's notes, comes before the command's output, not after
                # whatever the command prints once this process exits and its buffer is written (#206).
                sys.stdout.flush()
                directory, variables = Path.cwd(), None
                if tree is not None:
                    # Run the raw command in the matching directory, with its toolkit beside it (remote.sent_tree).
                    checkout, toolkit = tree
                    directory = checkout / matching_directory(root)
                    variables = {**os.environ, "QUEUEKEEPER_ROOT": str(toolkit)}
                # A foreground command restores what it changed on the Mac before SIGKILL, VoiceOver first.
                with plugins.around_run([command], directory):
                    status = processes.supervise(here_command(command, root), cwd=directory, env=variables,
                                                 stdout=sys.stderr if json_result is not None else None,
                                                 on_stop=admission.interrupted, timeout=args.time_limit,
                                                 kill_after=processes.FOREGROUND_KILL_AFTER if work.foreground
                                                 else processes.KILL_AFTER)
                    status = alerts.judged(status) if alerts is not None else status
                # What it changed in the worktree's files that Git does not ignore, applied here as from another Mac.
                if tree is not None: status = remote.brought_back_here(root, sent, tree[0], status)
                return status
        try:
            return record(root / ".build/queuekeeper/admit", receipt, run_command)
        except processes.TimedOut as error:
            # A backstop for a hang that a busy host can also reach, so the command is unmeasured.
            print(f"queuekeeper: unmeasured: {error}", file=sys.stderr)
            return lane_results.UNMEASURED


def bare_runner(argv, first):
    """(argv, whether it names a runner that no admission holds), for argv whose command starts at first. A runner
    is a command that runs tests or other heavy work itself, as a lane's command does: `qk unittest`, and
    those the plugins name (plugins.RUNNERS). Under `qk run` or `qk admit` it inherits their
    admission. Started by itself it would take no slot and run on this Mac whatever else ran there, so it is admitted
    first (admitted_runner). --unadmitted, which is taken out of argv (plugins.without_unadmitted), and a request for
    help run it as it is."""
    words = argv[first:]
    if plugins.runner_named(words) is None: return argv, False
    kept = plugins.without_unadmitted(words)
    if kept != words: return argv[:first] + kept, False
    own = words[:words.index("--")] if "--" in words else words
    return argv, not (os.environ.get(resources.TOKEN) or "-h" in own or "--help" in own)


def runner_command(root, words):
    """The command line that runs a runner's words again, in the current directory, written so that another Mac
    can run it too: the project's launcher by its path from here, else the toolkit's own command with the project,
    whose launcher path admit replaces for the remote offer."""
    launcher = root / "scripts/qk"
    if launcher.is_file(): return ["python3", os.path.relpath(launcher), *words]
    return ["python3", str(TOOLKIT_ROOT / "bin/qk"), "--project", os.path.relpath(root), *words]


# The command of the runner that admitted_run is running again, while admit has it: the one command whose python3
# this Mac replaces (here_command).
RUN_AGAIN = None


def here_command(command, root=None):
    """command as this Mac runs it. Work another Mac sent here (remote.DISPATCHER), whose command starts with the bare
    word qk, runs that word as the toolkit sent with it, as a lane's bare qk does (config.launched), in the project at
    root: a farm Mac need not have `qk` on its PATH, and on 2026-12-07 `qk remote admit --host worker -- qk timing
    ...` did not start there for want of it (vocaro/queuekeeper#480). A runner's command to run it again (runner_command) names python3 for the second
    Mac, whose PATH finds a supported one. On this Mac that name can find an older one: on 2026-11-14 Python 3.14,
    started by its path, ran `scripts/qk unittest`, whose admitted child was Xcode's Python 3.9 and exited before it
    collected a test, so the run was unmeasured (vocaro/queuekeeper#152). Here that command runs under the
    interpreter that runs this process, which has started Queuekeeper. Every other command, such as one the caller
    wrote after `qk admit --`, runs as written, and so does what goes to another Mac."""
    if root is not None and os.environ.get(remote.DISPATCHER) and command[:1] == ["qk"]: return launched(command, root)
    if RUN_AGAIN is not None and command == RUN_AGAIN and sys.executable: return [sys.executable, *command[1:]]
    return command


def admitted_runner(root, argv, first):
    """Run the runner argv names, from first, under a heavy-work admission, and return its status. In a project it
    runs as `qk admit -- COMMAND` runs any command: on whichever Mac has spare capacity for it, another Mac
    first. A folder with no queuekeeper.json has no other Mac to match, so the runner waits for a slot on this Mac
    and runs in this process; BUSY says no slot came. Its first line names the folder that keeps its progress, and
    everything it prints, whatever its standard output is, such as a pipe into `tail` (vocaro/queuekeeper#22)."""
    with run_progress.admitted(["qk", *argv[first:]]) as outcome:
        outcome["status"] = admitted_run(root, argv, first)
    if outcome.get("output"):
        # Admission's returned-products notes follow the runner. Repeat its verdict last, the summary that `qk
        # unittest` and `qk apple xctest` print alike, indented so log readers do not count another suite
        # (vocaro/queuekeeper#139, #206).
        # A platform's runner begins its lines with its own name, not the platform's: `qk apple xctest`, xctest.
        ends = re.compile(rf"^queuekeeper {re.escape((plugins.runner_named(argv[first:]) or argv[first:first + 1])[-1])}: \d+ tests ")
        with contextlib.suppress(OSError):
            summary = None
            with outcome["output"].open(errors="replace") as output:
                for line in output:
                    if ends.match(line): summary = line.rstrip()
            if summary:
                sys.stdout.flush()
                print(f"  {summary} (command exit {outcome['status']})", file=sys.stderr, flush=True)
    return outcome["status"]


def runner_placement(root, words):
    """(the `qk admit` options, the line that says why) a runner started by hand takes from the project's `labels`
    and from the lanes that select its tests: --here when one has `here`, and each of their labels
    (lane_coverage.placement, vocaro/queuekeeper#464). --here too while the shell sets a variable the runner reads
    from it (remote.kept_for_variables). No options and no line where nothing asks for anything, or where that cannot
    be told."""
    try: config = load(root)
    except (OSError, ValueError, subprocess.SubprocessError): return [], None
    options, line = lane_placement(root, config, words)
    kept = remote.kept_for_variables(config, ["qk", *words])
    if kept is None: return options, line
    return (options if "--here" in options else ["--here", *options]), "; ".join(filter(None, [line, f"stays here: {kept}"]))


def lane_placement(root, config, words):
    """runner_placement's options and line from the project's labels and the lanes that select the runner's tests."""
    try: found = lane_coverage.placement(root, config, words)
    except (OSError, ValueError, subprocess.SubprocessError): return [], None
    project = tuple(config.get("labels", []))
    def mac_with(labels):
        """What the Mac needs for labels: a check meets those that name a declared toolchain, and settings the others."""
        tools = [f"`{label}`" for label in labels if label in config.get("toolchains", {})]
        others = [f"`{label}`" for label in labels if label not in config.get("toolchains", {})]
        return "a Mac " + " and ".join([*([f"labeled {', '.join(others)}"] if others else []),
                                        *([f"that passes the check of {', '.join(tools)}"] if tools else [])])
    lines = [f"placed for the project's labels: {', '.join(project)}"] if project else []
    options = remote.command_label_arguments(project)
    if found is not None:
        options = (["--here"] if found.here else []) + remote.command_label_arguments(dict.fromkeys([*project, *found.labels]))
        extra = tuple(label for label in found.labels if label not in project)
        parts = [f"the `{name}` lane, which {found.lanes[name]}, runs here ({reason})" for name, reason in found.here.items()]
        if not parts:
            parts = [f"the `{name}` lane, which {what}, needs {mac_with(lane_labels)}"
                     for name, what in found.lanes.items()
                     for lane_labels in [[label for label in asked_labels(config["lanes"][name]) if label not in project]]
                     if lane_labels]
        if parts:
            line = ("stays here: " if found.here else "placed for its lanes: ") + "; ".join(parts)
            if found.here and extra: line += f"; it needs {mac_with(extra)}"
            if found.disagree:
                line += (f". The lanes {', '.join(f'`{name}`' for name in found.disagree)} ask for less: the strictest "
                         "placement is taken")
            lines.append(line)
    return options, "; ".join(lines) or None


def admitted_run(root, argv, first):
    words = argv[first:]
    named = " ".join(plugins.runner_named(words) or words[:1])
    if (root / CONFIG_FILE).is_file():
        global RUN_AGAIN
        previous, RUN_AGAIN = RUN_AGAIN, runner_command(root, words)
        options, why = runner_placement(root, words)
        if why: print(f"queuekeeper: qk {named} {why}", file=sys.stderr, flush=True)
        try: return main([*argv[:first], "admit", *options, "--", *RUN_AGAIN])
        finally: RUN_AGAIN = previous
    label = " ".join(["qk", *words])
    try:
        with resources.Admission(label): return main(argv)
    except (TimeoutError, resources.Withdrawn) as error:
        print(f"queuekeeper: {named} not run on {this_mac()}: {error}", file=sys.stderr)
        return BUSY


def one_project(words):
    """words with their leading --project options made one, the last of them. A project's scripts/qk names its own
    project first, so a --project the user gives it comes second and names the project to run on. Every reader of
    argv below takes the first, and argparse the last, so a plugin's command, which only the first reaches, failed
    to parse while a core command ran on the second (vocaro/queuekeeper#345)."""
    index, project = 0, None
    while index < len(words):
        # Normalize argparse's unambiguous abbreviations too, so they select the same startup path.
        option, equals, value = words[index].partition("=")
        if len(option) < 3 or not "--project".startswith(option): break
        if equals: project, index = value, index + 1
        elif index + 1 < len(words): project, index = words[index + 1], index + 2
        else: break
    return words if project is None else ["--project", project, *words[index:]]


def main(argv=None):
    # A second --project, after the one a launcher gives, names the project for every command alike.
    words = argv = one_project(sys.argv[1:] if argv is None else list(argv))
    if packaged.marker(TOOLKIT_ROOT) is not None:
        # A project's launcher that names an installed release's folder loaded this from it: its own command starts it.
        os.execv(sys.executable, [sys.executable, str(TOOLKIT_ROOT / "bin/qk"), *argv])
    # Claude Code's hooks and their setup run before the project's configuration is checked and its plugins load, so that
    # a plugin that fails to load never stops a session, and a hook that runs before each command starts fast. They
    # load a plugin that adds to the rule or the guard themselves, only when it is needed (agent_hooks.agent_parts).
    first = 2 if words[:1] == ["--project"] else 1 if words[:1] and words[0].startswith("--project=") else 0
    project = words[1] if first == 2 else words[0].split("=", 1)[1] if first == 1 else None
    # `qk help COMMAND` is `qk COMMAND --help`.
    if words[first:first + 1] == ["help"]: words = argv = [*words[:first], *words[first + 1:], "--help"]
    if os.environ.get(isolated_execution.GUEST):
        try:
            isolated_execution.guest_nested(Path(project or ".").resolve(), words[first] if len(words) > first else "")
        except (ValueError, RuntimeError) as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return USAGE
    if words[first:first + 1] == ["hook"]: return agent_hooks.main(words[first + 1:], project)
    if words[first:first + 1] == ["agents"]: return agent_setup.main(words[first + 1:], project)
    # Choosing whether a project's plugins load must not load them.
    if words[first:first + 1] == ["plugins"]: return plugin_approval.main(words[first + 1:], project)
    separator = words.index("--") if "--" in words else len(words)
    run_args = words[first + 1:separator]
    if words[first:first + 1] == ["run"] and "--status" in run_args:
        if separator < len(words):
            print("qk run --status does not take lane arguments", file=sys.stderr)
            return USAGE
        return direct_status.main(project, [word for word in run_args if word != "--status"])
    # A shared checkout left on a work branch runs that branch's code for every project's qk (#184).
    off_main = git_state.off_main(TOOLKIT_ROOT)
    if off_main: print(f"queuekeeper: {off_main}", file=sys.stderr, flush=True)
    if words[first:first + 1] == ["launcher-patch"]:
        return launcher_patch.main(words[first + 1:], project, TOOLKIT_ROOT)
    report = lane_report.Report()
    # These core commands can select work without any project plugin extending their parsers.
    # A submission has to fetch main and read the named commit before it can make that decision.
    command = words[first:separator]
    deferred = (command[:1] in (["run"], ["preflight"], ["pre-push"], ["land"], ["pr"]) or
                command[:2] in (["remote", "run"], ["queue", "add"], ["queue", "run"]))

    @functools.cache
    def start_project():
        try:
            refused = pin_run(argv)
            if refused is not None: raise StartFailed(refused)
            os.environ.update(pins.exported(pins.held()))
            work = load_plugins(argv)
        except StartFailed: raise
        except plugins.MissingFolder as error:
            root = project_folder(argv).resolve()
            config = {}
            with contextlib.suppress(OSError, ValueError):
                value = json.loads((root / CONFIG_FILE).read_text())
                if isinstance(value, dict): config = value
            print(f"{lane_results.TOOL_SAID}project {project_name(root, config)!r} has no folder at {error.path!r} "
                  f"for plugin {error.name}. Run the lane or {qk_said('admit', root)} from a worktree of the project.",
                  file=sys.stderr, flush=True)
            raise StartFailed(lane_results.TOOL_NOT_STARTED) from error
        except Exception as error:  # noqa: BLE001
            raise StartFailed(could_not_start(error)) from error
        if work: environment.enter_context(patch_environment(plugin_approval.for_work(project_folder(argv).resolve())))
        environment.enter_context(patch_environment(plugins.command_environment()))
        environment.enter_context(patch_environment({PROJECT_CHECKOUT_VARIABLE: os.environ.get(PROJECT_CHECKOUT_VARIABLE)}))

    try:
        try:
            trial.apply()
            # Operator commands must not start a project's plugins, including when its launcher
            # supplied --project. A lane's inherited markers still reach the operator check.
            if command[:1] in (["pause"], ["resume"]):
                return farm.emergency(command[0], words[first + 1:])
            if command[:1] == ["farm"]: return farm.main(words[first + 1:])
            if command[:1] == ["doctor"] and "--isolation" in command:
                from . import environment_doctor
                return environment_doctor.main(words[first + 1:])
            compose_checkout()
        except Exception as error: return could_not_start(error)
        with contextlib.ExitStack() as environment:
            try:
                if deferred: status = perform(argv, report, start_project=start_project)
                else:
                    start_project()
                    status = perform(argv, report)
            except StartFailed as stopped: return stopped.status
            finally: remote.UNANSWERED = None  # what a command remembered of the Macs away is its own (#207)
    except Exception as error:
        report.finish(None, error)
        raise
    report.finish(status)
    return status


def python_path(args):
    """`qk python-path MODULE...`: the PYTHONPATH a child process needs to run each module, for a caller that is not
    Python, such as a Swift helper, so that it never builds the path by hand from the packages it knows of
    (checkout.python_roots, vocaro/queuekeeper#252)."""
    try: roots = checkout.python_roots(*args.modules)
    except ModuleNotFoundError as error:
        print(f"queuekeeper: {error}: name a module of this Queuekeeper ({TOOLKIT_ROOT}), its core's or a plugin's",
              file=sys.stderr)
        return USAGE
    joined = os.pathsep.join(map(str, roots))
    print(json.dumps({"modules": args.modules, "pythonPath": joined, "roots": list(map(str, roots))}, indent=2)
          if args.json else joined)
    return 0


def could_not_start(error):
    """Say that Queuekeeper could not start, after error's traceback, and return TOOL_NOT_STARTED, which the command
    then exits with. Composing this checkout's plugins or loading one of the project's plugins raised error, before
    any command was read: no lane ran and no commit was tested. That is a fault of the set this process was put
    together from, this Queuekeeper and the folders the project's plugins load from, which need not be the
    project's commit: on 2026-11-15 a sibling checkout's adapter refused the older Queuekeeper a queue worker ran,
    each lane ended in the traceback alone with exit 1, as a failed test does, and the queue sent the entries back
    (vocaro/queuekeeper#158). The status and the line tell the two apart."""
    traceback.print_exception(error)
    why = " ".join(f"{type(error).__name__}: {error}".split())
    print(f"{lane_results.TOOL_SAID}{why}", file=sys.stderr)
    print("queuekeeper: that is Queuekeeper or one of the project's plugins failing to load, before the command "
          f"ran, so nothing ran and this says nothing of the project's commits (exit {lane_results.TOOL_NOT_STARTED}): "
          f"Queuekeeper is {TOOLKIT_ROOT}, and the plugins load from the folders the project's queuekeeper.json "
          "names; bring them to commits that work together", file=sys.stderr, flush=True)
    return lane_results.TOOL_NOT_STARTED


def hooks_path(root, config):
    """`qk doctor --hooks`: what a push by hand from this checkout runs, put right where it can be, and nothing else
    doctor checks, so that a session-start hook asks it quickly and parses no JSON (vocaro/queuekeeper#131)."""
    found = git_hooks.check(root, config.get("gitHooks"))
    left = [finding for finding in found if not finding.startswith("repaired ")]
    for finding in found: print(finding if finding not in left else f"warning: {finding}")
    if not found:
        value = git_state.git(root, "config", "--get", git_hooks.KEY)
        print(f"fine: {git_hooks.KEY} is {value}" if value else f"fine: {git_hooks.KEY} is unset, and the project "
              "declares no hooks of its own")
    return int(bool(left))


def compose_checkout():
    """Put this checkout's separately packaged plugins on the import path, for this process and the Python children
    it starts (checkout.activate), when Queuekeeper runs from a source checkout: one whose root has the workspace
    manifest. A launcher that composed it already changes nothing here; one that put only src/python on the path, as
    every project's scripts/qk did before the plugins moved out of the core, would otherwise find no
    queuekeeper_apple to load. An installed package has no manifest beside it, and its
    plugins come from distribution metadata."""
    if (checkout.ROOT / checkout.MANIFEST).is_file(): checkout.activate(checkout.ROOT)


SIBLING = "--sibling"


def pin_run(argv):
    """Pin, for a lane or an admitted command in a project with exact revisions, the folders beside the project
    before its plugins load. Use exact declarations, origin/main, or a developer's `--sibling NAME=WHERE`, in
    QUEUEKEEPER_SIBLINGS for this process and every command the lane starts (pins). A run of hours otherwise loaded
    whatever landed in such a folder meanwhile, in its later lanes' nested qk commands.

    A command already under a pin set keeps it and makes none: a lane of the merge queue's round, of a checkpoint, of
    a dispatch on another Mac, or nested in another lane. Under one, --sibling is refused, so that no lane of the
    queue chooses what it is judged with. Any other command pins nothing and loads the folders as they stand.
    Returns None to go on, or the status to exit with, having said why; a set that cannot be made raises
    pins.Unpinned, which ends the command as one that could not start."""
    given = sys.argv[1:] if argv is None else list(argv)
    first = 2 if given[:1] == ["--project"] else 1 if given[:1] and given[0].startswith("--project=") else 0
    words = given[first:given.index("--") if "--" in given else len(given)]
    lane = words[:1] == ["run"] or words[:2] == ["remote", "run"]
    admitting = words[:1] == ["admit"] or words[:2] == ["remote", "admit"]
    if not (lane or admitting): return None
    asked = []
    if lane:
        asked = [words[index + 1] for index, word in enumerate(words[:-1]) if word == SIBLING]
        asked += [word.split("=", 1)[1] for word in words if word.startswith(f"{SIBLING}=")]
    if pins.held() is not None:
        if not asked: return None
        print(f"queuekeeper: {SIBLING} {asked[0]} refused: this command runs under a pin set already, {pins.VARIABLE}, "
              "as a lane of the merge queue, of a checkpoint or of another lane does, and that set stands. Choose a "
              "folder's commit where the run starts", file=sys.stderr, flush=True)
        return USAGE
    root = Path(given[1] if first == 2 else given[0].split("=", 1)[1] if first == 1 else ".").resolve()
    # A queuekeeper.json that cannot be read pins nothing: the command reads it next and says what is wrong with it.
    try: names = project_siblings(root)
    except (OSError, ValueError, AttributeError): return None
    exact = sibling_revisions(names)
    if admitting and not exact: return None
    if not exact: names = sibling_declarations(root)
    known = sibling_declarations(root) if asked and exact else names
    try: choices = pins.chosen(root, list(known), asked)
    except ValueError as error:
        print(f"queuekeeper: {error}", file=sys.stderr, flush=True)
        return USAGE
    if not names: return None
    made = pins.make(root, names, choices,
                     say=lambda text: print(f"queuekeeper: this run loads {text}", file=sys.stderr, flush=True))
    if missing := choices.keys() - made.keys():
        print(f"queuekeeper: --sibling names {', '.join(sorted(missing))}, which the selected checkouts do not use",
              file=sys.stderr, flush=True)
        return USAGE
    if made: os.environ[pins.VARIABLE] = pins.encoded(made)
    return None


def unsendable(lane):
    """Why another Mac cannot run lane under this run's pin set, or None: a folder chosen with --sibling at a
    commit no branch of its origin holds, which that Mac could not fetch. Nothing but the commit is sent."""
    local = pins.local(pins.held())
    if not local: return None
    return (f"{' and '.join(local)} {'is' if len(local) == 1 else 'are'} pinned for this run at a commit its origin "
            f"does not hold, which another Mac cannot fetch; push it to run {lane} there")


def working_configuration(root):
    """The queuekeeper.json of the working tree at root, which every command but land's and the queue's reads, as they
    run what that tree holds. When the file is missing, use Git to distinguish a missing local file from a checkout
    behind adoption or a project that needs setup. Land and the queue take the checkout as it stands (#188, #204)."""
    try:
        return load(root)
    except FileNotFoundError as error:
        missing = f"{root} has no {CONFIG_FILE} in its working tree"
        if merge_queue.has_config(root, "HEAD"):
            raise ValueError(f"{missing}, but HEAD contains it: run from the project checkout root, or restore "
                             f"{CONFIG_FILE} from HEAD if it was removed") from error
        if merge_queue.has_config(root, merge_queue.MAIN):
            raise ValueError(f"{missing}, but its origin/main has one: the checkout is behind the commit that added "
                             "it, and this command runs what the working tree holds. Update the checkout to "
                             "origin/main, or give a checkout that is up to date") from error
        raise ValueError(f"{missing}: set up this project for Queuekeeper as "
                         "described in 'Configure a project' in the user guide, or run from its existing setup "
                         "checkout") from error


# Run in a process of its own, so that registering every plugin leaves this one's registries as the project has them.
EVERY_COMMAND = """
import json
from queuekeeper import checkout, plugins, visibility
for name in [*checkout.components(), *visibility.available().values()]:
    try: plugins.load([name])
    except Exception: pass
print(json.dumps([sorted({*plugins.COMMANDS, *plugins.PARSED_COMMANDS}),
                  {name: sorted(actions) for name, actions in plugins.GROUPS.items()}]))
"""


def every_feature_command():
    """(the names of the commands that every plugin of this checkout and every visibility feature add, {each that groups
    several: their names}), whether or not the project loads it or its owner turned it on, as the docs check takes them:
    a guide tells a reader to type `qk dashboard` before the dashboard is on (vocaro/queuekeeper#39). Both are empty
    when they cannot be read."""
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    try:
        listed = subprocess.run([sys.executable, "-c", EVERY_COMMAND], capture_output=True, text=True, timeout=60,
                                env=environment, cwd=TOOLKIT_ROOT)
        names, groups = json.loads(listed.stdout.splitlines()[-1]) if listed.returncode == 0 else ((), {})
        return set(names), groups
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return set(), {}


def view(name, as_json, root=None):
    """Print the view name, of the project at root for a view of a project's (views.PROJECT): its answer as JSON,
    exactly as every UI reads it, or as plain lines."""
    answer = views.VIEWS[name](root) if name in views.PROJECT else views.VIEWS[name]()
    if as_json: print(json.dumps(answer, indent=2, default=str))
    else:
        for line in views.lines(name, answer): print(line)
    return 0


def load_plugins(argv):
    """Load the plugins of the project argv names (config.load_project_plugins): its folder is --project's when that
    comes first, as a launcher gives it, else the current one. Returns whether the command runs the project's work,
    which loads the project's own plugins unasked; another leaves out those not approved, and says so."""
    folder, words = project_folder(argv), list(argv)
    words = words[2 if words[:1] == ["--project"] else 1 if words[:1] and words[0].startswith("--project=") else 0:]
    work = plugin_approval.runs_work(words)
    skipped = load_project_plugins(folder, work=work)
    if skipped:
        # Queuekeeper's own plugins have loaded, and have said which of their commands run the project's work. With no
        # command, a background reading loads them, which has nobody to ask.
        work = plugin_approval.runs_work(words, plugins.RUNNERS | plugins.WORK)
        skipped = load_project_plugins(folder, work=work, may_ask=bool(words) and not plugin_approval.asks_help(words))
    if skipped and "--version" not in words: plugin_approval.note(folder.resolve(), skipped)
    return work


def project_folder(argv):
    """The folder of the project argv names: --project's when that comes first, as a launcher gives it, else the
    current one."""
    given = sys.argv[1:] if argv is None else list(argv)
    return Path(given[1] if given[:1] == ["--project"] and len(given) > 1 else
                given[0].split("=", 1)[1] if given[:1] and given[0].startswith("--project=") else ".")


class StartFailed(Exception):
    def __init__(self, status):
        self.status = status


def check_isolation(root, args):
    """Only JSON and the operator's policy are needed to refuse a run, including one targeting another Mac."""
    project = isolation.working_tree(root)
    policy = isolation.operator(root)
    if args.action == "pre-push":
        if os.environ.get(pre_push.QUEUE_VARIABLE):
            return pre_push.main(root, {}, args.remote)
        skip = os.environ.get(pre_push.VARIABLE) == "skip" or os.environ.get(pre_push.QUEUE_VARIABLE)
        if not skip and (policy or isolation.declared(project)):
            args.push = pre_push.pushed(root, sys.stdin.read().splitlines(), args.remote[0] if args.remote else "origin")
            commits, changed = args.push
            if commits and changed != []:
                selected, _ = pre_push.lanes_for(project, changed or [])
                isolation.check(project, selected, policy)
        return
    if args.action == "preflight":
        listed = project.get("queue", {}).get("preflight", [])
        if not isinstance(listed, list): raise ValueError("queue.preflight must be a list of lane names")
        isolation.check(project, [name for name in args.lanes if name in listed] if args.lanes else listed, policy)
        return
    placement = {}
    if args.action == "remote":
        placement.update(here=False, target=args.host)
    elif args.here or args.serial or os.environ.get(remote.DISPATCHER):
        placement.update(hosts=())
    elif args.offload_only or args.offload_wait:
        placement.update(here=False)
    lane = project.get("lanes", {}).get(args.lane, {}) if isinstance(project.get("lanes"), dict) else {}
    if (args.action == "run" and "hosts" not in placement
            and (args.isolation or args.lane in policy or isinstance(lane, dict) and "isolation" in lane)):
        scope = args.queue_gate_offer_hosts
        exclude = os.environ.get(remote.QUEUE_GATE_EXCLUDE)
        if scope is not None or exclude:
            hosts = json.loads(scope) if scope is not None else farm.destinations()
            if not isinstance(hosts, (list, tuple)) or not all(isinstance(host, str) for host in hosts):
                raise ValueError(f"{remote.GATE_OFFER_HOSTS} needs a list of SSH destinations")
            placement["hosts"] = [host for host in hosts if host != exclude]
    required = isolation.requirements(project, [args.lane], policy,
                    additions=[isolation.addition(word) for word in args.isolation],
                    screen=getattr(args, "unlocked_screen", False))
    if isolated_execution.guest_selected(root, args.lane, required): return
    if os.environ.get(isolated_execution.GUEST):
        if required or args.action != "run" or args.offload_only or args.offload_wait:
            raise isolation.Invalid("a nested isolated command cannot request another environment or offload")
        args.here = True
        lane = project.get("lanes", {}).get(args.lane, {})
        if (any(lane.get(key) for key in ("devices", "foreground", "display", "unlockedScreen", "apps", "parallel"))
                or lane.get("resource") == "self"):
            raise isolation.Invalid("unsupported nested isolated lane")
    if required:
        vm = None
        if any(request.kind == "clean-vm" for request in required.values()):
            protected = merge_queue.isolation_data(root, merge_queue.MAIN)
            vm = isolation.effective_vm_policy(project, protected)
        return isolated_execution.execute(root, project, args, required, placement, TOOLKIT_ROOT, vm_policy=vm)


def command_parser(plugged):
    """(the parser of `qk`, {command: its parser}). With plugged, it has what the loaded plugins add to it; without, it has
    the core's own commands and options alone, which is all that can be read before a plugin loads."""
    parser = command_list.Parser(prog="qk", description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="action", required=True, metavar="COMMAND", parser_class=argparse.ArgumentParser)
    commands.add_parser("help")  # main turns it into --help
    doctor = commands.add_parser("doctor", epilog="For an isolation registration: qk doctor --isolation "
        "--host HOST --profile PROFILE [--check-only | --probe | --repair] [--json]")
    doctor.add_argument("--json", action="store_true", help="print structured findings (the default)")
    doctor_mode = doctor.add_mutually_exclusive_group()
    doctor_mode.add_argument("--check-only", action="store_true", help="report findings without applying repairs")
    doctor_mode.add_argument("--hooks", action="store_true", help="check and repair core.hooksPath alone, as a session-start "
        "hook asks: one line for each finding, each beginning repaired or warning, or one beginning fine; exit 0 "
        "unless a warning is left")
    commands.add_parser("launcher-patch")
    hook = commands.add_parser("pre-push", description="a pre-push hook: run the lanes the project names for the paths a push "
        "changes, the docs lanes for a docs-only push, queue.lanes or gate for any other and none for a push that "
        "changes no path, and refuse the push "
        f"when one fails or is unmeasured; a project's hook is `exec {qk_said('pre-push')} \"$@\"`")
    hook.add_argument("remote", nargs="*", help="the remote's name and URL, as Git gives a pre-push hook")
    run = commands.add_parser("run", usage="%(prog)s [-h] [--isolation KIND:PROFILE[:MODE[:SYSTEM-KEYCHAIN]]] [--expect N] "
        f"{parameters.usage(('run',)) if plugged else ''}lane [-- ARGUMENTS ...]\n       %(prog)s --status lane [--run-id ID]",
        description="run a configured lane, admitting a heavy or exclusive one, on the Mac that has spare capacity for "
        "it now and the most headroom under its own CPU limit, this Mac or one of the farm's, unless "
        "the lane says why it stays on this Mac: qk run LANE [-- ARGUMENTS], which appends the arguments, such as "
        "a test filter, to the lane's command")
    run.add_argument("--expect", type=int, metavar="N", help="require exactly N executed tests, skipped and "
        "canceled ones excluded: N selected with some skipped or canceled is unmeasured, exit 3, any other count fails, "
        "and either says the counts executed and skipped; without it, a run needs at least one where its log reports a count, a whole run as many as the lane's last pass on main, and the lane's minimumTests where it gives one, or exactly that where it says \"exactTests\": true")
    where = run.add_mutually_exclusive_group()
    where.add_argument("--here", action="store_true", help="run the lane on this Mac rather than on another Mac: "
        "for a build whose products the session uses here, or, with the owner's decision, while another Mac is "
        f"misconfigured (exit {remote.MISCONFIGURED}). It waits for this Mac alone; \"Keeping work on this Mac\" in "
        "the user guide says when to use it and what to do instead")
    where.add_argument("--offload-only", action="store_true", help="offer the lane to another Mac, which runs it "
        f"only if it can start it now, and never run it here: exit {BUSY} when another Mac declines it, cannot be "
        f"reached or none is configured, {remote.MISCONFIGURED} when it is misconfigured, else the lane's status "
        "there; for a caller that holds or will take its own admission here")
    where.add_argument("--offload-wait", action="store_true", help="wait for another Mac to admit the lane, and "
        f"never run it here: exit {BUSY} when no other Mac can "
        f"be reached or none is configured, {remote.MISCONFIGURED} when it is misconfigured, else the lane's status "
        "there; for a stacked gate or newer bisect half whose companion gates on this Mac")
    # Its name until historical issue 58, which main refuses, naming the new one, beside --here too.
    run.add_argument("--build-host-only", action="store_true", help=argparse.SUPPRESS)
    run.add_argument(remote.GATE_OFFER_HOSTS, help=argparse.SUPPRESS)
    run.add_argument("--if-free", action="store_true", help=f"run only if another Mac's heavy-work admission, or "
        f"else this Mac's, admits the lane within {FREE_WAIT}s; otherwise exit {BUSY} without running it")
    run.add_argument("--serial", action="store_true", help="run a lane group's lanes one after another, on this "
        "Mac: the reference a failure seen only side by side is checked against")
    run.add_argument("--unlocked-screen", action="store_true", help="place the lane only on a Mac whose screen reads "
        "unlocked, and wait for one, as \"unlockedScreen\": true does: the merge queue's next run of a lane whose "
        "run a locked screen left without a verdict")
    run.add_argument(SIBLING, action="append", default=[], metavar="NAME=WHERE", help="load the project's plugin "
        "in the folder NAME beside it from WHERE for this run, in place of NAME's origin/main: a commit of this Mac's "
        "checkout of NAME, or a checkout's path, such as a session's worktree, taken as its working tree stands. A "
        "commit that NAME's origin does not hold runs on this Mac only. Refused in a lane of the merge queue, which "
        "judges a project with its folders' origin/main")
    run.add_argument("--status", action="store_true", help="read live observations from direct runs of this lane "
                     "started in this checkout, without contacting another Mac")
    run.add_argument("--run-id", metavar="ID", help="with --status, select the exact run shown in a previous lookup")
    run.add_argument("lane")
    if plugged:
        # Listed for help only: main passes everything after these to their own parsers.
        for name, (described, _) in plugins.COMMANDS.items(): commands.add_parser(name)
        for name, (described, add_arguments, _, _) in plugins.PARSED_COMMANDS.items():
            add_arguments(commands.add_parser(name, description=described))
    commands.add_parser("unittest")
    test_count = commands.add_parser("test-count", description="record a reviewed correction to a group member's test "
                                     "count, or retire a baseline shown to be inflated")
    operations = test_count.add_subparsers(dest="operation", required=True)
    retirement = operations.add_parser(
        "retire", help="retire the current count baseline of a lane, or a group's member, on one Mac, shown to be "
        "inflated, so that the run below it is held as the baseline; the kept run is not changed")
    retirement.add_argument("lane", help="the lane, or with --group the member, whose count the baseline holds")
    retirement.add_argument("--group", help="the group whose kept receipt holds the member's count")
    retirement.add_argument("--baseline", required=True, help="full published main revision of the kept run to retire")
    retirement.add_argument("--mac", required=True, help="execution Mac name as written in the kept receipt")
    retirement.add_argument("--reason", required=True, help="reviewed reason and evidence reference")
    retirement.add_argument("--dry-run", action="store_true", help="validate and show the retirement without recording it")
    correction = operations.add_parser(
        "correct", help="correct the current group member baseline using a kept whole standalone run")
    correction.add_argument("group")
    correction.add_argument("member")
    correction.add_argument("--baseline", required=True, help="full published main revision of both kept receipts")
    correction.add_argument("--mac", required=True, help="execution Mac name as written in both receipts")
    correction.add_argument("--reason", required=True, help="reviewed reason and evidence reference")
    correction.add_argument("--dry-run", action="store_true", help="validate and show the correction without recording it")
    commands.add_parser("timing")
    commands.add_parser("pr")
    commands.add_parser("progress")
    admission =commands.add_parser("admit", description="run any other heavy command (a build, swift test, xcodebuild "
        "test, a simulator run, a gate suite) through heavy-work admission on the Mac that has spare capacity for "
        "it and the most headroom, as qk run places a lane: qk admit -- COMMAND (not qk admit status: see qk admissions now); what it changes in the "
        "checkout's files that Git does not ignore comes back and is applied here, while its build products stay "
        "on the Mac that ran it. Add --here for a command whose products this session uses here afterwards, "
        "--model for a generative-model run, and --exclusive only for work that needs the host to itself")
    kind = admission.add_mutually_exclusive_group()
    kind.add_argument("--exclusive", action="store_true", help="hold every slot, and the model with them, for the "
                      "timed run alone, built and set up beforehand as heavy work: a whole-machine or timing "
                      "measurement, or a model run that is timed or compared with a baseline")
    kind.add_argument("--model", action="store_true", help="hold one slot and the host's model lock, which one "
                      "model run holds at a time: on-device generation, on this Mac or in a simulator, another local "
                      "generative model on the GPU, or Core ML whose compute units include the GPU")
    admission.add_argument("--label", action="append", metavar="NAME",
                         help="require a label on the Mac that runs the command, such as a toolchain "
                         "declared in queuekeeper.json, whose tools are checked first and whose paths lead the command's PATH, "
                         "so that a bare python3 can be a project's own environment; repeat for each required label")
    admission.add_argument("--front", action="store_true", help="take the next eligible slot ahead of waiting work on this Mac")
    admission.add_argument("--here", action="store_true", help="run the command on this Mac, never offering it to "
        "another Mac: for a command whose products this session uses here afterwards, such as build output, derived "
        "data, files Git ignores or an app it then launches. It waits for this Mac alone; "
        "\"Keeping work on this Mac\" in the user guide says when to use it and what to do instead. "
        "Without it, the command may go to one of the farm's Macs, "
        "to run in its checkout's directory that matches this one, at HEAD or a snapshot commit, and stays here when "
        "its directory is outside the checkout or one Git ignores, it names this checkout's path, an existing file "
        "Git ignores (such as a scratch script under .build, which the commit sent lacks), a simulator or "
        "device, it is nested in an admission or a self lane's part, or no other Mac has spare capacity and more "
        f"headroom, or can be reached. What it changed there in files Git does not ignore is applied here; exit {remote.UNAPPLIED} "
        "says it could not be, and names the patch kept")
    admission.add_argument("--if-free", action="store_true", help=f"run only if heavy-work admission admits the "
        f"command within {FREE_WAIT}s, on another Mac or here; otherwise exit {BUSY} without running it")
    admission.add_argument("--timeout", type=float, default=5400, help="seconds to wait for admission (default 5400)")
    admission.add_argument("--time-limit", type=float, default=processes.DEFAULT_LIMIT, metavar="SECONDS",
        help=f"seconds the command may run once admitted before it and its processes are stopped and it exits "
        f"{lane_results.UNMEASURED}, unmeasured (default {processes.DEFAULT_LIMIT}); a backstop for a hang")
    admission.add_argument("--json", action="store_true", help="write a structured result to stdout and send the "
        "command's output to stderr")
    admission.add_argument("command", nargs=argparse.REMAINDER, help="the command and its arguments, after --; "
        "it runs in the current directory")
    logged = commands.add_parser("admissions", usage="%(prog)s [-h] [now] [--json] [--here]\n"
        "       %(prog)s log [--since WHEN] [--until WHEN] [--wait-breakdown] [--there LOG ...] [log ...]\n"
        "       %(prog)s recover [--host HOST] [OWNER]\n       %(prog)s remove OWNER --why TEXT\n       %(prog)s limits\n"
        "       %(prog)s usage [--since WHEN] [--until WHEN] [--there LOG ...]\n"
        "       %(prog)s waits [--since WHEN] [--until WHEN] [--kind KIND ...] [--there LOG ...]\n"
        "       %(prog)s front REQUEST\n       %(prog)s withdraw REQUEST|DISPATCH",
        description="Show who holds and who waits for heavy-work admission on each Mac now, or, with log, "
        "summarize the admission log: the requests admitted and withdrawn, how long they waited and held, and how they "
        "ended. With recover, list the guard's dead or uncertain entries and "
        "recover one: its owner, named by PID or identity, has ended, and nothing of the commands its process "
        "record leaves unsettled still runs. A live owner's entry, an entry without a process record and a "
        "guard that is unreadable or not in admission's format are left for inspection.")
    logged.add_argument("operation", choices=["now", "log", "limits", "usage", "waits", "recover", "remove", "front", "withdraw"],
                        help="what to show or do (default now); each but log has a -h of its own")
    logged.add_argument("--since", type=resources.local_time, metavar="WHEN", help="count requests made from WHEN, "
                        "an ISO 8601 date or time, local unless it names a zone")
    logged.add_argument("--until", type=resources.local_time, metavar="WHEN", help="count requests made before WHEN")
    logged.add_argument("--wait-breakdown", action="store_true", help="show waits by slot scope and estimated time "
                        "by blocker, including time backfill alone blocked a gate")
    logged.add_argument("--there", action="append", type=Path, metavar="LOG", help="with --wait-breakdown, read "
                        "gate outcomes from this copy of another Mac's admission log instead of asking the farm")
    logged.add_argument("logs", nargs="*", type=Path, metavar="log", help="a copy of a log, such as another Mac's, "
                        "to read instead of this host's; name the previous generation first")
    distant = commands.add_parser("remote", description="run a lane or other heavy command on another Mac of the farm over "
        "SSH: qk remote run LANE [-- ARGUMENTS] or qk remote admit -- COMMAND; qk remote passed "
        "LANE says whether the whole lane passed there at a commit")
    operations = distant.add_subparsers(dest="operation", required=True)
    remote_run = operations.add_parser("run", usage="%(prog)s [-h] [--host HOST] [--isolation KIND:PROFILE[:MODE[:SYSTEM-KEYCHAIN]]] [--serial] [--expect N] "
        f"{parameters.usage(('remote', 'run')) if plugged else ''}[--checkout-slot N] [--checkout-wait SECONDS] "
        "lane [-- ARGUMENTS ...]",
        help="run a configured lane on another Mac at HEAD, or at a snapshot commit of uncommitted work")
    remote_admit = operations.add_parser("admit", help="run a heavy command on another Mac, in its checkout's "
        "root, at HEAD or at a snapshot commit of uncommitted work; what it changes there in files Git does not "
        f"ignore is applied here, as for qk admit, and exit {remote.UNAPPLIED} says it could not be, and names the "
        "patch kept")
    remote_setup = operations.add_parser("setup", help="install on another Mac, with Homebrew, the tools "
        f"every project's gates use ({', '.join(remote.formulae())}) and the formulae named, then check them as "
        "qk remote sees another Mac; Homebrew itself the owner installs")
    remote_setup.add_argument("formulae", nargs="*", metavar="formula", help="a further Homebrew formula to install")
    remote_setup.add_argument("--check", action="store_true", help="only check, including a comparison of installed "
                              "versions of named formulae on both Macs")
    remote_setup.add_argument("--plan", action="store_true", help="review the committed toolchain installation plan without running it")
    remote_setup.add_argument("--upgrade", action="store_true", help="show which declared tools differ between the Macs "
                              "and what bringing each to Homebrew's current version would change on each Mac; upgrade "
                              "them only with --toolchain and --allow-shared-changes")
    remote_setup.add_argument("--toolchain", action="append", metavar="LABEL", help="select the declared toolchain (repeatable)")
    remote_setup.add_argument("--allow-shared-changes", action="store_true", help="with --toolchain, also run the steps "
                              "that --plan says need it: those that upgrade packages other tools on that Mac may use, "
                              "and commands and scripts, whose effects cannot be known beforehand")
    remote_setup.add_argument("--rev", metavar="COMMIT", help="use the toolchains declared in this committed revision instead of origin/main")
    remote_setup.add_argument("--json", action="store_true", help="return a declared toolchain check or plan as JSON")
    for choice in (remote_run, remote_admit, remote_setup):
        choice.add_argument("--host", help="the farm's Mac to reach, by its name in `qk farm list`, or an SSH "
                            "destination (default: the first Mac of the farm that takes work now)"
                            + ("; for declared toolchains, `here` is this Mac"
                               if choice is remote_setup else ""))
    for choice in (remote_run, remote_admit):
        choice.add_argument("--checkout-slot", metavar="N", help="run in this one of another Mac's checkouts of the "
                            f"project, 0 to {remote.CHECKOUTS - 1}, waiting for it under the checkout's lock, however "
                            "many others are free, to repeat a check in a named checkout; by default the free checkout nearest the commit")
        choice.add_argument("--checkout-wait", type=float, metavar="SECONDS", help="with --checkout-slot, how long to "
                            f"wait for it (default {offload_host.CLAIM_TIMEOUT}); then exit {BUSY} without running")
    remote_run.add_argument("--expect", type=int, metavar="N", help="require exactly N executed tests, skipped and "
        "canceled ones excluded")
    remote_run.add_argument("--serial", action="store_true", help="run a lane group's lanes one after another, on "
        "another Mac under its admission: the serial reference of a group that runs there, which counts for no commit")
    remote_run.add_argument(SIBLING, action="append", default=[], metavar="NAME=WHERE", help="as qk run's; the "
        "commit must be one NAME's origin holds")
    remote_run.add_argument("lane")
    for choice in (run, remote_run):
        choice.add_argument("--isolation", action="append", default=[], metavar="KIND:PROFILE[:MODE[:SYSTEM-KEYCHAIN]]",
                            help="require clean-vm with the named profile for this run. "
                            "All requirements must agree. No executor is available yet (exit 78).")
    kind = remote_admit.add_mutually_exclusive_group()
    kind.add_argument("--exclusive", action="store_true", help="hold every slot of another Mac")
    kind.add_argument("--model", action="store_true", help="hold one slot and the model lock of another Mac")
    remote_admit.add_argument("--label", action="append", metavar="NAME",
                         help="require a label on the Mac that runs the command; repeat for each required label")
    remote_admit.add_argument("--timeout", type=float, metavar="SECONDS",
        help="seconds to wait for admission on the other Mac (default 5400)")
    remote_admit.add_argument("--time-limit", type=float, metavar="SECONDS", help="seconds the command may run "
        f"there once admitted, as qk admit's (default {processes.DEFAULT_LIMIT})")
    remote_admit.add_argument("command", nargs=argparse.REMAINDER, help="the command and its arguments, after --")
    remote_passed = operations.add_parser("passed", help="exit 0 when the whole lane passed on another Mac at "
        "exactly this commit; a snapshot's run never counts")
    remote_passed.add_argument("lane")
    remote_passed.add_argument("--commit", default="HEAD")
    remote_release = operations.add_parser("release-results", help="after archiving a preserved dispatch, let "
        "ordinary state-based cleanup apply to its private returned results; deletes no results now")
    remote_release.add_argument("lane")
    remote_release.add_argument("dispatch")
    remote_prune = operations.add_parser("prune-results", help="remove the lane results kept by commit beside the "
        f"receipts in the repository's Git directory that the rule reclaims, which {remote.KEPT_RESULTS_RULE}; "
        "qk disk lists them")
    remote_prune.add_argument("checkout", nargs="?", type=Path, help="a checkout of the repository (default: the project's)")
    remote_prune.add_argument("--dry-run", action="store_true", help="list them; remove nothing")
    merge_queue.add_arguments(commands.add_parser("queue", description="land finished commits through the repository's one "
        "merge queue, which gates batches on origin/main and pushes them; a session adds its commit and moves on"))
    merge_queue.land_arguments(commands.add_parser("land", description="land a finished commit through the merge queue of this "
        "repository, or with --repo of another, and return at once: the queue gates it on origin/main and pushes it"))
    documentation = commands.add_parser("docs", description="check the project's Markdown: each link's file, anchor and "
        "source line exists, each `qk WORD` a shell block or code span tells a reader to type names a subcommand, and, "
        "with queuekeeper.json's docs.citations, each citation of a document by path and "
        "section title or anchor in its Markdown and source names a heading or bold lead-in of it; exit 1 on any "
        "that does not")
    documentation.add_argument("operation", choices=["check"])
    documentation.add_argument("paths", nargs="*")
    preflights = commands.add_parser("preflight", description="run the project's preflight lanes (queue.preflight) here, "
        "without admission, as qk land runs them before it queues an entry; exit 1 on a finding, 3 when one could not "
        "run")
    preflights.add_argument("lanes", nargs="*", help="only these of the preflight lanes, in the order given")
    disk.add_arguments(commands.add_parser("disk", description="inventory reclaimable disk space; changes nothing without --delete"))
    importing = commands.add_parser("python-path", description="print the PYTHONPATH a child process needs to run each "
        "Queuekeeper module named, such as `python3 -m queuekeeper_apple.devices`: this Queuekeeper's folders for the "
        "core, each module's package and every plugin it requires; exit 2 when a package is not found")
    importing.add_argument("modules", nargs="+", metavar="MODULE")
    importing.add_argument("--json", action="store_true", help="print the path and its folders as JSON")
    commands.add_parser("agents")
    commands.add_parser("plugins")
    commands.add_parser("hook")
    commands.add_parser("pause")
    commands.add_parser("resume")
    commands.add_parser("farm")
    commands.add_parser("checkpoint-hold")
    commands.add_parser("features")
    viewed = commands.add_parser("view", description="print one of the views every UI reads (queuekeeper.views): the core's "
                                 "answer as JSON with --json, the same answer the dashboard draws")
    viewed.add_argument("name", choices=sorted(views.VIEWS))
    viewed.add_argument("--json", action="store_true")
    hosts = commands.add_parser("host", description="read a Mac's state as queuekeeper reads it")
    reads = hosts.add_subparsers(dest="operation", required=True)
    screen = reads.add_parser("screen", help="say whether a Mac's console screen is locked, from both keys the "
        "IORegistry holds and the console user, and exit 0 unlocked, 1 locked or 2 unknown")
    screen.add_argument("--remote", action="store_true", help="read another Mac's screen over SSH")
    screen.add_argument("--host", help="the farm's Mac to read, by its name in `qk farm list`, or an SSH "
                        "destination, when not the first that takes work now")
    screen.add_argument("--json", action="store_true", help="print the reading as JSON")
    if plugged:
        for name, (described, add_arguments, _) in plugins.HOST_READS.items():
            add_arguments(reads.add_parser(name, help=described))
        parameters.attach(commands.choices)
    return parser, commands.choices


def whole_parser():
    """command_parser with what the loaded plugins add. One that adds what the core has already did not load."""
    try: return command_parser(True)
    except ValueError as error: raise StartFailed(could_not_start(error)) from error


def perform(argv, report, *, start_project=None):
    """Run the command argv names. A command that selects lanes defers project startup until it checks isolation."""
    queue_gate = False  # whether this is a merge queue's run of a gate lane, once that is read
    if start_project is None: visibility.load()
    parser, commands = whole_parser() if start_project is None else command_parser(False)
    # Everything after the first -- belongs to the command. Python 3.9's argparse rejects options
    # before it and drops a later --, so argparse never sees it.
    argv = sys.argv[1:] if argv is None else list(argv)
    # unittest's options are its own runner's, which this parser would refuse. It reads no project.
    first = 2 if argv[:1] == ["--project"] else 1 if argv[:1] and argv[0].startswith("--project=") else 0
    project = argv[1] if first == 2 else argv[0].split("=", 1)[1] if first == 1 else None
    # A runner started outside an admission is admitted and placed as a lane's command is (bare_runner).
    argv, bare = bare_runner(argv, first)
    if bare:
        if argv[first:first + 1] == ["unittest"]: parallel.parse_unittest_args(argv[first + 1:])
        return admitted_runner(Path(project or ".").resolve(), argv, first)
    if argv[first:first + 1] == ["unittest"]: return parallel.unittest_main(argv[first + 1:])
    if argv[first:first + 1] == ["progress"]: return run_progress.main(argv[first + 1:], project)
    if argv[first:first + 1] == ["timing"]: return lane_timing.main(Path(project or ".").resolve(), argv[first + 1:])
    if argv[first:first + 1] == ["pr"]:
        from . import pull_requests
        return pull_requests.main(Path(project or ".").resolve(), argv[first + 1:], start_project=start_project)
    if start_project is None and argv[first:first + 1] and argv[first] in plugins.COMMANDS:
        return plugins.COMMANDS[argv[first]][1](argv[first + 1:], project)
    # A checkpoint hold is the farm's, and reads no project's settings.
    if argv[first:first + 1] == ["checkpoint-hold"]:
        from . import checkpoint_hold
        return checkpoint_hold.main(argv[first + 1:])
    # The switch is the owner's and this Mac's, and reads no project.
    if argv[first:first + 1] == ["features"]: return visibility.main(argv[first + 1:])
    # Recovery, like the admission log, covers the whole host and reads no project.
    if argv[first:first + 2] == ["admissions", "recover"]: return resources.recover_main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "remove"]: return resources.remove_main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "limits"]: return resources.limits_main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "usage"]: return resources.usage_main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "waits"]: return wait_history.main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "now"]: return resources.now_main(argv[first + 2:])
    # With no word after it, or only now's options, it is now.
    if argv[first:first + 1] == ["admissions"] and set(argv[first + 1:]) <= {"--json", "--here"}:
        return resources.now_main(argv[first + 1:])
    if argv[first:first + 2] == ["admissions", "front"]: return resources.front_main(argv[first + 2:])
    if argv[first:first + 2] == ["admissions", "withdraw"]: return resources.withdraw_main(argv[first + 2:])
    split = argv.index("--") if "--" in argv else len(argv)
    if first < split and argv[first] not in commands:
        if reason := parameters.unavailable_command(argv[first], project_folder(argv)): parser.error(reason)
    if start_project is not None and parameters.HELP & set(argv[:split]):
        # Help runs no lane, so it lists what the project's plugins add. One that does not load has said why.
        with contextlib.suppress(StartFailed):
            start_project()
            visibility.load()
            parser, commands = whole_parser()
    unread = []
    try:
        if start_project is None: args = parameters.read(parser, commands, argv[:split], project_folder(argv))
        else:
            args, unread = parser.parse_known_args(argv[:split])
            # No plugin takes a further positional argument, and the queue's worker takes no option of one.
            if unread and (not any(word.startswith("--") for word in unread) or (args.action, getattr(args, "operation", None))
                           in plugins.CLOSED_COMMANDS):
                parser.error(f"unrecognized arguments: {' '.join(unread)}")
    except SystemExit as stopped:
        # A command a plugin adds is "invalid" when queuekeeper.json still lists the plugin under its old key (#371).
        renamed = stopped.code and renamed_plugins_key(project_folder(argv))
        if renamed: print(f"queuekeeper: {renamed}", file=sys.stderr)
        off = argv[first] if stopped.code and argv[first:] else None
        if off in command_list.features_off():
            print(f"queuekeeper: {off} is off; `qk features enable {off}` turns it on", file=sys.stderr)
        raise
    if args.action == "run" and args.status: parser.error("spell --status in full")
    if args.action == "run" and args.run_id is not None: parser.error("--run-id requires --status")
    passed = args.passed = argv[split + 1:] if split < len(argv) else None
    if args.passed is not None and (args.action, getattr(args, "operation", None)) not in {
            ("run", None), ("admit", None), ("remote", "run"), ("remote", "admit")}:
        parser.error("only run and admit take arguments after --")
    if args.action == "admit" and args.passed is None and (slip := admit_slip(args.command, set(commands))):
        parser.error(slip)
    root = args.project.resolve()
    if os.environ.get(isolated_execution.GUEST) and args.action == "admit":
        if (plugins.asked(args) != plugins.Work() or getattr(args, "offload_only", False)
                or getattr(args, "offload_wait", False)):
            print("queuekeeper: unsupported nested isolated admission", file=sys.stderr)
            return USAGE
        args.here = True
    check_only = args.action == "doctor" and args.check_only

    @functools.cache
    def start():
        if start_project is not None:
            start_project()
            visibility.load()
            # The words are read again, now with the options the plugins add. Without a word the core did not know, only
            # those options' defaults are new.
            whole = parameters.read(*whole_parser(), argv[:split], project_folder(argv))
            for name, value in vars(whole).items():
                if unread or not hasattr(args, name): setattr(args, name, value)
        # Only the remote work itself reports its admission. Provisioning and nested commands do not.
        window = plugins.DEVICES.take_window()
        diagnosing_queue = args.action == "queue" and args.operation == "doctor"
        if args.action in HOST_COMMANDS and not diagnosing_queue:
            for started in plugins.HOST_COMMAND:
                # A hook only rides on the command, so its fault is said and never stops it. SystemExit and
                # KeyboardInterrupt are no Exception, and still end the command.
                try: started()
                except Exception as error:  # noqa: BLE001
                    print(f"queuekeeper: {getattr(started, '__module__', None) or started!s}'s hook before this "
                          f"command failed, and the command goes on without it: {type(error).__name__}: {error}",
                          file=sys.stderr, flush=True)
        # What a run that died left changed on this Mac, the next repairing command puts back.
        if not (check_only or diagnosing_queue or args.action == "test-count"): plugins.recover()
        return window

    if unread:
        try:
            # Inside a guest every program is isolated already.
            if not os.environ.get(isolated_execution.GUEST): parameters.refuse_unread(root, args, unread)
        except (OSError, ValueError) as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return remote.MISCONFIGURED if isinstance(error, isolation.Unavailable) else USAGE
        start()
        args.passed = passed
    if start_project is not None and args.action in ("land", "queue"):
        args.start_project = start
    else:
        if args.action in ("preflight", "pre-push", "run") or (args.action == "remote" and args.operation == "run"):
            try:
                isolated_status = check_isolation(root, args)
                if isolated_status is not None: return isolated_status
            except (OSError, ValueError) as error:
                print(f"queuekeeper: {error}", file=sys.stderr)
                return remote.MISCONFIGURED if isinstance(error, isolation.Unavailable) else USAGE
        device_window = start()
    # What a lane's run holds until it ends, however it ends: its directory (lane_directory).
    held = contextlib.ExitStack()
    try:
        # The inventory, the skill links and the admission log cover the whole host, so they need no project
        # configuration.
        if args.action == "disk": return disk.execute(args)
        # The import path is this Queuekeeper's, whichever project's launcher asks.
        if args.action == "python-path": return python_path(args)
        # Such a command of a plugin's too, as a keychain's Mac and its session are the host's.
        if args.action in plugins.PARSED_COMMANDS and not plugins.PARSED_COMMANDS[args.action][3]:
            return plugins.PARSED_COMMANDS[args.action][2](root, args, None)
        # A Mac's screen is the host's, not a project's.
        if args.action == "host" and args.operation in plugins.HOST_READS:
            return plugins.HOST_READS[args.operation][2](args)
        added = plugins.OPERATIONS.get((args.action, getattr(args, "operation", None)))
        if added is not None and not added.reads_config: return added.execute(root, args, None)
        if args.action == "host": return host_screen(args)
        # A view is the host's, the farm's or the project's queue, read with no project configuration (queuekeeper.views).
        if args.action == "view": return view(args.name, args.json, root)
        if args.action == "admissions":
            if args.there and not args.wait_breakdown: parser.error("--there needs --wait-breakdown")
            return resources.report(args.logs or None, args.since, args.until, wait_breakdown=args.wait_breakdown, there=args.there)
        # The queue reads a project's settings from its commits, and never from this working tree,
        # which for its worker is a main checkout that may lag.
        if added is not None: return added.execute(root, args, working_configuration(root))
        if args.action == "land": return merge_queue.land(root, args, Path.cwd())
        if args.action == "queue": return merge_queue.main(root, args)
        if args.action == "test-count": return correct_test_count(root, args)
        # The store is the repository's, named by any checkout of it, and qk disk runs this for every project.
        if args.action == "remote" and args.operation == "prune-results":
            return remote.prune_results_main(args.checkout or root, args.dry_run)
        if args.action == "remote" and args.operation == "release-results":
            return remote.release_results(root, args.lane, args.dispatch)
        config = isolated_execution.guest_config(root, working_configuration(root))
        # A project that needs a newer Queuekeeper than this Mac's is told so by each command that reads it (#351);
        # doctor gives it as a warning instead.
        short = release_shortfall(config, __version__)
        if short and args.action != "doctor": print(f"queuekeeper: {short}", file=sys.stderr, flush=True)
        if args.action in {"run", "admit"} or (args.action == "remote" and args.operation in {"run", "admit"}):
            for check in plugins.BEFORE_LANE: check(root, config)
        if args.action in plugins.PARSED_COMMANDS: return plugins.PARSED_COMMANDS[args.action][2](root, args, config)
        answered = plugins.answer(root, config, args)
        if answered is not None: return answered
        if args.action == "doctor" and args.hooks: return hooks_path(root, config)
        if args.action == "doctor":
            required = {"git", "python3"}
            for needed in plugins.REQUIRED_COMMANDS: required |= set(needed(config))
            missing = sorted(name for name in required if not shutil.which(name))
            # The Queuekeeper this ran, when its main checkout is off main (#184) or has edits (#179).
            warnings = [off_main] if (off_main := git_state.off_main(TOOLKIT_ROOT)) else []
            if changed := git_state.shared_changes(TOOLKIT_ROOT): warnings.append(changed)
            # The project's queuekeeper.minimum, when this Queuekeeper is older (vocaro/queuekeeper#351).
            if short: warnings.append(short)
            unbounded = sorted(name for name, lane in config.get("lanes", {}).items()
                               if "command" in lane and "timeout" not in lane
                               and name not in config.get("queue", {}).get("preflight", []))
            if unbounded:
                warnings.append(f"{len(unbounded)} lane(s) declare no timeout and are stopped, unmeasured, after "
                                f"queuekeeper's default {processes.DEFAULT_LIMIT}s: {', '.join(unbounded)}; give each a timeout "
                                "chosen from its measured time")
            if config.get("lanes") and "gate" not in config["lanes"] and not config.get("queue", {}).get("lanes") \
                    and config.get("integration", "direct-main") != "pull-request":
                warnings.append("no lane is named gate, which qk land runs: name the lane holding "
                                "what a commit must pass before it lands gate")
            # A queue.carryOverChecks entry limited to paths that never carry over (vocaro/queuekeeper#189).
            warnings += unrun_carry_checks(config)
            warnings += budgets.doctor_warnings(config)
            warnings += self_lane_warnings(root, config)
            warnings += split_warnings(root, config)
            from .waiting import doctor_warnings as fixed_wait_warnings  # #284
            warnings += fixed_wait_warnings(root)
            warnings += lane_wait.admission_warnings(root)
            # Agent instructions telling the project's agents to reach main the way it does not (#374).
            warnings += agent_setup.doctor_warnings(root, config)
            # What a pull-request project needs to reach its pull requests: gh, signed in, and a GitHub origin (#404).
            from . import pull_requests
            pull_request_errors = pull_requests.doctor_errors(root, config)
            # What a push by hand from this checkout runs, put right where it can be (git_hooks).
            warnings += git_hooks.check(root, config.get("gitHooks"), repair=not check_only)
            # Each worktree whose link to its repository a renamed folder broke (vocaro/queuekeeper#675).
            broken_links, link_notes = worktree_links.doctor(root, TOOLKIT_ROOT)
            warnings += broken_links
            # Each of the farm's Macs that take work now is compared with this Mac, in the farm's order: a difference
            # is an error, and a Mac that cannot be reached is unchecked. A farm with none compares this Mac with none.
            timing_histories = []
            def consider(report):
                # A repair can replace the survey, so take its timing history before applying fixes.
                if entries := report.get("remote", {}).pop("timingHistory", None):
                    timing_histories.append((report.get("name") or report["host"], entries))
                return report if check_only else fix_hosts(root, report)

            def callbacks(checks):
                if not check_only: return checks
                return [plugins.DOCTOR_WITHOUT_REPAIRS[check] for check in checks
                        if check in plugins.DOCTOR_WITHOUT_REPAIRS]

            if check_only:
                warnings.append("doctor is reporting findings without applying repairs")
                if any(check not in plugins.DOCTOR_WITHOUT_REPAIRS
                       for check in (*plugins.HOST_CHECKS, *plugins.DOCTOR, *plugins.DOCTOR_CHECKS)):
                    warnings.append("some plugin checks did not opt in to doctor --check-only and were skipped")
            remote.remember_unanswered()  # a Mac away costs one connect timeout here, not one per reading (#207)
            timeouts = lane_timing.explicit_timeouts(config)
            project = project_name(root, config)
            survey = {"timing_project": project} if timeouts else {}
            compared = [consider(remote.compare_hosts(host, **survey)) for host in farm.destinations()] \
                or [consider(remote.compare_hosts(**survey))]
            warnings += lane_timing.timeout_warnings(project, timeouts, timing_histories)
            warnings += farm.pause_warnings()
            for check in callbacks(plugins.HOST_CHECKS): check(root, config, compared)
            if trial.active(): warnings.append(f"{trial.refusal('the fixes')}; its state is under {trial.folder()}")
            # Each lane no Mac of the farm takes by its own settings: its labels or its kind (vocaro/queuekeeper#224).
            policy = isolation.operator(root)
            warnings += remote.unplaceable_lanes(config, policy=policy, include_isolation=False)
            warnings += remote.toolchain_doctor(root, config, check_only=check_only)
            from . import environment_attempts, environment_doctor
            isolated = environment_doctor.inspect_lanes(config, policy, root=root)
            warnings += [f"{row['lane']}: {row['reason']}" for row in isolated if row["severity"] == "warning"]
            warnings += environment_attempts.doctor_warnings()
            # Each Mac where sandbox-exec applies no profile, when a lane has a sandbox (vocaro/queuekeeper#268).
            warnings += sandbox.doctor_warnings(config)
            for check in callbacks(plugins.DOCTOR): warnings += check(root, config)
            errors = list(pull_request_errors)
            errors += [f"{row['lane']}: {row['reason']}" for row in isolated if row["severity"] == "error"]
            for check in callbacks(plugins.DOCTOR_CHECKS):
                found, said = check(root, config)
                errors += found
                warnings += said
            # Each Mac short of memory, with what holds it (host_health); another Mac's rides on its survey.
            local_health = (compared[0].get("local") or {}).get("hostHealth") or offload_host.host_health()
            warnings += host_health.warnings(local_health, "this Mac")
            wired = host_health.number(offload_host.doctor_wired_bytes(local_health))
            for hosts in compared:
                if "remote" in hosts and "hostHealth" not in hosts["remote"]:
                    hosts.setdefault("unchecked", []).append(f"whether {hosts['host']} is short of memory, which its "
                                                             "toolkit checkout did not report before it was updated")
                elif "remote" in hosts: warnings += host_health.warnings(hosts["remote"]["hostHealth"], hosts["host"])
            test_lanes = lane_coverage.report(root, config)  # a warning at most, and never a failure (#289)
            warnings += lane_coverage.doctor_warnings(test_lanes)
            affected = lane_coverage.affected_paths(root, config)
            plugin_notes = [note for check in plugins.DOCTOR_NOTES for note in check(root, config)]
            agent_notes = agent_setup.doctor_notes(root)
            launcher_note = checkout.launcher_note(root, TOOLKIT_ROOT)
            # A newer release tag than the one this Queuekeeper is checked out at, from origin, if it answers (#351).
            newer = git_state.newer_release(TOOLKIT_ROOT) or packaged.newer_release(TOOLKIT_ROOT)
            warnings += lane_coverage.affected_warnings(affected)
            print(json.dumps({"project": config["name"], "integration": config.get("integration", "direct-main"),
                "queuekeeper": str(TOOLKIT_ROOT),
                "source": source_identity(TOOLKIT_ROOT), "plugins": list(plugins.LOADED),
                "missingCommands": missing, "errors": errors, "warnings": warnings,
                "notes": list(dict.fromkeys([*(note for hosts in compared for note in remote.python_crash_notes(hosts)),
                                             *(note for hosts in compared for note in remote.qk_path_notes(hosts)),
                                             *remote.zsh_notes(compared),
                                             *lane_coverage.skipping_notes(affected),
                                             *plugin_notes, *agent_notes, *link_notes,
                                             *([launcher_note] if launcher_note else []),
                                             *([newer] if newer else [])])),
                "testLanes": test_lanes, **({"isolation": isolated} if isolated else {}),
                **({"affectedPaths": affected} if affected else {}),
                "startFree": start_floors(config), "farm": compared,
                **({"wiredBytes": wired} if wired is not None else {})},
                indent=2))
            return int(bool(missing or errors or any(hosts["errors"] for hosts in compared)))
        elif args.action == "pre-push": return pre_push.main(root, config, args.remote, push=getattr(args, "push", None))
        elif args.action == "admit": return admit_report(root, args, config, device_window)
        elif args.action == "remote": return remote.main(root, config, args)
        elif args.action == "docs":
            added, groups = every_feature_command()
            failures = docs.check(root, args.paths or None, citations=config.get("docs", {}).get("citations", False),
                                  commands=set(commands) | added, groups=groups)
            print("\n".join(failures) if failures else "Documentation checks passed")
            return int(bool(failures))
        elif args.action == "preflight": return preflight.run(root, config, args.lanes)
        elif args.action == "run":
            report.begin(root, args.lane)
            # The project's main checkout, from which its lane's launcher finds the tools beside it, here and in the
            # worker's checkout alike (vocaro/queuekeeper#69).
            os.environ[PROJECT_CHECKOUT_VARIABLE] = project_checkout(root)
            if args.build_host_only:
                raise ValueError("--build-host-only was --offload-only's former name, and is no "
                                 "longer read: use --offload-only")
            lane = lane_to_run(config, args.lane, root)
            if lane is None: raise ValueError(f"No configured lane: {args.lane}")
            if args.expect is not None and args.expect < 1: raise ValueError("--expect needs at least 1 test")
            if args.unlocked_screen:
                # Placed from here on as a lane that says "unlockedScreen": true is, on whichever Mac runs it
                # (historical issue 293). A self lane runs where it starts, and its script places its parts.
                if unadmitted(lane):
                    print(f"queuekeeper: {args.lane} runs where it starts, as a self lane, so --unlocked-screen does not place "
                          "it", file=sys.stderr, flush=True)
                else: lane["unlockedScreen"] = True
            # What a plugin's options add goes as lane arguments, so that the lane's command finds it on whichever Mac runs it.
            extra = [*plugins.lane_arguments(args), *(args.passed or [])]
            # A lane that says it takes none refuses them here, before it is staged, admitted or sent to the second
            # Mac. On 2026-11-13 a lane's own script refused two -only-testing arguments only after the run had
            # been sent there (vocaro/queuekeeper#137).
            if extra and lane.get("arguments") is False:
                raise ValueError(f"{args.lane} takes no arguments, as its lane says (\"arguments\": false), and was "
                                 f"given {shlex.join(extra)}; nothing ran. Run it without them: qk run {args.lane}")
            # A series' lane runs N times inside its one admission, within N times its limit.
            limit = parallel.lane_timeout(lane, extra)
            if not os.environ.get(lane_wait.VARIABLE) and not os.environ.get(remote.QUEUE_GATE):
                held.enter_context(direct_status.tracking(root, args.lane))
            lane_wait.begin(root, args.lane, project_name(root, config), bool(lane.get("wholeHost")))
            # The bound the lane declares for queue doctor's note on its unmoved holder, which the admission it, or what
            # it starts, takes records; a lane that declares none leaves no outer lane's to its own work (#70).
            held.enter_context(patch_environment({resources.UNMOVED_VARIABLE: str(max(1, round(lane["unmovedMinutes"] * 60)))
                                                  if "unmovedMinutes" in lane else None}))
            # Keep the queue's placement scope at the outer lane.
            queue_context = os.environ.pop(remote.QUEUE_GATE, None)
            queue_gate = bool(queue_context)
            exclude = os.environ.pop(remote.QUEUE_GATE_EXCLUDE, None)
            release = os.environ.pop(remote.QUEUE_GATE_RELEASE, None)
            beside = (exclude, Path(release)) if queue_gate and exclude and release else None
            scope = args.queue_gate_offer_hosts
            offers = {}
            if scope is not None:
                if (not queue_gate or not args.if_free or args.here or args.serial
                        or args.offload_only or args.offload_wait or exclude or release or lane.get("foreground")):
                    raise ValueError(f"{remote.GATE_OFFER_HOSTS} is for a queue gate that starts now on an eligible Mac")
                scope = json.loads(scope)
                if not isinstance(scope, list) or any(not isinstance(host, str) or
                        not remote.farm.DESTINATION.fullmatch(host) for host in scope):
                    raise ValueError(f"{remote.GATE_OFFER_HOSTS} needs a list of SSH destinations")
                active = set(remote.farm.destinations())
                offers["hosts"] = tuple(host for host in dict.fromkeys(scope) if host in active)
            reason = stays(config["lanes"], args.lane)
            away = "--offload-wait" if args.offload_wait else "--offload-only"
            if args.lane == PROVISION and (args.offload_only or args.offload_wait):
                raise ValueError(f"{args.lane} stays on this Mac ({reason}), so {away} cannot offer it to another Mac")
            # A foreground lane takes a Mac's screen. A Mac whose own settings say it takes foreground work has its
            # foreground taken for the run, below, on whichever Mac that is (vocaro/queuekeeper#211). On any other, a
            # workstation, only the session holding mac-foreground within the owner's window runs it, with --here;
            # otherwise it goes to a Mac of the farm that takes foreground work and waits there for its foreground,
            # never falling back to this Mac (foreground.py).
            second = lane.get("foreground") and plugins.FOREGROUND.foreground_mac()
            # What keeps the lane from another Mac under this run's pin set, or None (--sibling).
            unsent = unsendable(args.lane)
            if lane.get("foreground") and not second and beside is None:
                if args.lane != PROVISION and (args.offload_only or args.offload_wait or not (args.here or lane.get("here"))):
                    if unsent: raise ValueError(f"{args.lane} not run: it runs on another Mac, and {unsent}")
                    try:
                        return remote.foreground_lane(root, config, args.lane, extra, args.expect,
                                                      exclude=exclude, queue_gate=queue_gate)
                    except remote.Declined as error:
                        return declined_everywhere(args.lane, str(error))
                plugins.FOREGROUND.require_foreground()
            group = report.group = lane.get("parallel")
            if group is not None and args.expect:
                raise ValueError(f"{args.lane} runs a group of lanes, which takes no --expect; pass it to one of "
                                 "its lanes")
            # A group's arguments name the lanes of it to run, and the rest are left out (vocaro/queuekeeper#289).
            strangers = [word for word in extra if word not in group] if group is not None else []
            if strangers:
                raise ValueError(f"{args.lane} runs a group of lanes, whose arguments name the lanes of it to run "
                                 f"({', '.join(group)}), and {strangers[0]} is none of them; pass a lane's own "
                                 "arguments to that lane")
            if group is None and args.serial: raise ValueError(f"--serial runs a lane group, and {args.lane} is not one")
            # What this Mac's own settings decline: a kind of work, or a lane whose labels it lacks (remote.here_unfit;
            # the owner's decision, 2026-11-17, vocaro/queuekeeper#211). Such a lane runs only on the farm's other Macs,
            # each judged by its own settings as it is read. Work nested in an admission runs inside it, and work
            # another Mac sent here was placed by this Mac's reading there.
            declined = None
            inherited = bool(os.environ.get(resources.TOKEN))
            dispatched = bool(os.environ.get(remote.DISPATCHER))
            requirements = remote.lane_needs(config["lanes"], args.lane)
            if not unadmitted(lane) and not inherited and not dispatched:
                # Not by foreground work, which this Mac runs only as its foreground allows, above.
                declined = remote.here_unfit(bool(lane.get("wholeHost")), admission_of(lane) == "exclusive",
                                             **{**requirements, "foreground": False})
                settings = remote.settings_here()
                if declined is None and isinstance(settings, dict):
                    eligible = remote.Eligibility(root, config, lane=args.lane)
                    # What stays here checks its tools as it starts, so only the owner's exclusion keeps it out.
                    stays_here = (args.here and queue_context != remote.QUEUE_GATE_RETRY_HERE or args.serial
                                  or reason is not None)
                    why = eligible.excluded(settings) if stays_here else None
                    declined = f"this Mac: {why}" if why else None if stays_here else eligible.refusal(None, settings)
            elif requirements["labels"] and (inherited or os.environ.get(remote.CHECK_LANE_LABELS)):
                # The enclosing admission or placement cannot stand in for this lane's explicit labels.
                if missing := remote.here_unfit(labels=requirements["labels"]):
                    return declined_everywhere(args.lane, missing)
            if declined is not None and not (args.offload_only or args.offload_wait) and beside is None:
                if args.here and queue_context == remote.QUEUE_GATE_RETRY_HERE:
                    return declined_everywhere(args.lane, f"the local retry cannot run here, and {declined}")
                if args.here or args.serial:
                    asked = "--here" if args.here else "--serial runs the serial reference here"
                    raise ValueError(f"{args.lane} not run: it runs on this Mac ({asked}), and {declined}")
                # The lane's own setting and the Mac's contradict each other: no verdict on any commit.
                if reason is not None:
                    return declined_everywhere(args.lane, f"it runs only on this Mac ({reason}), and {declined}")
                if unsent: raise ValueError(f"{args.lane} not run: {declined}, and {unsent}")
                # Asked to start now or not at all, as the second gate of a queue's pair is: on another Mac, once.
                if args.if_free:
                    return remote.first(root, config, args.lane, extra, args.expect, fallback=False,
                                        queue_gate=queue_gate, exclude=exclude, **offers).status
                others = tuple(host for host in remote.farm.destinations() if host != exclude)
                if not others and exclude:
                    # A queue's second gate, kept off the first gate's Mac, which is the only other that takes work.
                    print(f"queuekeeper: {args.lane} not run: {declined}, and the farm has no Mac but the one that gates "
                          "the batch below it", file=sys.stderr, flush=True)
                    return BUSY
                if not others: return declined_everywhere(args.lane, f"{declined}, and {remote.NO_MAC}")
                if exclude is not None:
                    return offload_wait(root, config, args.lane, extra, args.expect, exclude, others, why=declined,
                                        queue_gate=queue_gate)
                try:
                    return remote.there_lane(root, config, args.lane, extra, args.expect, declined, hosts=others,
                                             queue_gate=queue_gate)
                except remote.Declined as error:
                    return declined_everywhere(args.lane, str(error))
            if (args.offload_only or args.offload_wait) and unsent:
                raise ValueError(f"{args.lane} not run: {away} never runs it here, and {unsent}")
            if (args.offload_only or args.offload_wait) and beside is None:
                if reason is not None:
                    raise ValueError(f"{args.lane} stays on this Mac ({reason}), so {away} cannot offer it "
                                     "to another Mac")
                if args.serial: raise ValueError(f"--serial runs a lane group here, and {away} never does")
                if args.offload_wait:
                    return offload_wait(root, config, args.lane, extra, args.expect, exclude, None, queue_gate=queue_gate)
                # The caller runs the lane under its own admission when another Mac declines it.
                return remote.first(root, config, args.lane, extra, args.expect, fallback=False,
                                    queue_gate=queue_gate, exclude=exclude).status
            # Nested work runs inside the admission it inherits, here. The serial reference runs here too.
            reason = reason or ("--here" if args.here else "--serial runs the serial reference here" if args.serial
                                else "nested in the admission it inherits" if inherited else None)
            if reason is None and unsent:
                reason = unsent
                print(f"queuekeeper: {args.lane} runs on this Mac: {unsent}", file=sys.stderr, flush=True)
            # A lane on physical devices the owner declared runs only on a Mac that reaches them by a declared way,
            # and says which way and any fallback (vocaro/queuekeeper#211). Their reservations are this Mac's, so it
            # runs here or, with them carried, by `qk remote run --device`. A device declared always reachable that
            # no Mac reaches holds a queue; one that may be away leaves the lane not run. Work another Mac sent, or
            # nested in an admission, was placed where it started.
            reached = None
            if lane_devices(lane) and not inherited and not os.environ.get(remote.DISPATCHER):
                reached = plugins.DEVICES.placement(lane_devices(lane), args.lane)
                if reached is not None:
                    for line in reached["lines"]: print(line, file=sys.stderr, flush=True)
                    if reached["status"] == "hold": return remote.MISCONFIGURED
                    if reached["status"] is not None: return BUSY
            offered = None
            if beside is not None:
                if reason or unsent or unadmitted(lane):
                    return declined_everywhere(args.lane, f"it cannot gate beside the other half: {reason or unsent}")
                hosts = tuple(remote.farm.destinations())
                here = declined is None and (not lane.get("foreground") or second)
                offered = remote.lane_offer(root, config, args.lane, extra, args.expect, here, True, None, hosts,
                                            strict=True)
                offered.choosing = here
            elif reason is None:
                # The Mac with spare capacity for the lane and the most headroom, and while none has,
                # whichever admits the lane first (remote.first, admitted_here).
                offered = remote.first(root, config, args.lane, extra, args.expect, queue_gate=queue_gate,
                                       exclude=exclude, **offers)
                if not isinstance(offered.status, str): return offered.status
                reason = offered.status
            # Every lane is admitted, a light one as heavy work, except a self lane, whose script admits its parts.
            resource = admission_of(lane)
            # A lane whose result depends on the screen has it read on the Mac that runs it, at its start and again
            # when it ends unmeasured. A nested lane rechecks its own requirement:
            # the outer admission may not have placed work for an unlocked screen (#366).
            needs = unlocked_screen(config["lanes"], args.lane)
            reads_screen = needs or any(plugins.reads_screen(config["lanes"][name]) for name in (group or [args.lane]))
            screen_watch = None
            lane_watches = []  # The watches a plugin's keys add (plugins.lane_watches), finished when the lane concludes.
            policy_commit = refresh_policy(root) if resource != "self" else None
            directory = lane_directory(held, root, args.lane)
            receipt = {"project": source_identity(root), "toolkit": source_identity(TOOLKIT_ROOT),
                       "policy": policy_commit, **placement(reason), **lane_timing.timeout_exclusion_fields()}
            # The Mac that reaches the lane's declared devices, the way to each, and each fallback (vocaro/queuekeeper#211).
            if reached is not None: receipt["deviceReach"] = reached["receipt"]
            # The commit of each folder beside the project that this run loads its plugins from (pins).
            if pins.held(): receipt["siblings"] = pins.recorded(pins.held())
            # A run of the whole lane, which a pass of counts for its commit once kept (concluded).
            whole = not extra and args.expect is None and not args.serial
            # Only describe a whole configured single lane fixed to this Mac, never a movable offer or a dispatch.
            wait_lane = args.lane if (whole and group is None and offered is None and not inherited
                                      and (args.here or lane.get("here")) and args.lane in config["lanes"]
                                      and args.lane != PROVISION and not os.environ.get(remote.DISPATCHER)) else None
            # The run's lane_timing.Pace, once its own work starts, which a passing whole run adds to its history.
            timed = {"pace": None}
            command_seconds = 0.0
            keys = lane_devices(lane)
            admission = None
            # remote.asleep()'s reading as the lane's command starts, for the sleep its run spans (slept_since).
            asleep_began = None
            # When the lane's command started, an epoch time: the start of the window whose crash reports count
            # (system_crashed).
            command_began = footprint = None
            # checkout_state's reading as the lane's command starts in this checkout, for the move it checks for once
            # the run, or a group's lane, ends (moved, vocaro/queuekeeper#310). None for a run in a worktree of what
            # was sent, which nothing else moves.
            began = None
            # Where the lane's command runs: this checkout, or the worktree of what was sent (admitted_tree). Its
            # receipt, logs and results stay in this checkout's directory either way.
            tree = root
            if whole and receipt["project"].get("workingChangesSHA256") != remote.CLEAN:
                # historical issue 197: nothing said so until a release workflow stopped for it.
                why = remote.uncounted(root, args.lane)
                if why: print(f"queuekeeper: {why}", file=sys.stderr, flush=True)
            # Where this run's results came up into a lane around it (parallel.hand_up).
            handed = []
            def concluded(status, **fields):
                if status == 0:
                    for target in handed: lane_record.mark_passed(directory / "results", target)
                for watch in lane_watches: watch.finish(receipt)
                # The verdict in this checkout, and kept by commit for every worktree.
                conclude(directory, receipt, status, **fields)
                report.recorded_here(receipt)
                # A worktree of a snapshot is clean at a commit no branch holds, which is no commit's run to keep.
                counts = whole and not (tree != root and offered.sent["commit"] != offered.sent.get("head")) \
                    and not receipt.get("checkoutMoved") and not receipt.get("checkoutChanged")
                remote.keep_here(root, args.lane, receipt, status, counts, results=directory / "results")
                # A whole passing run of a lane that records a function map keeps it by commit (function_map).
                if status == 0 and counts and receipt["project"].get("workingChangesSHA256") == remote.CLEAN:
                    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError, function_map.Whole):
                        function_map.keep(root, args.lane, receipt["project"].get("revision"),
                                      directory / "results" / function_map.MAP_FILE)
                if status == 0 and os.environ.get(remote.DISPATCHER):
                    if group is not None and not extra:
                        remote.hand_up_lane(args.lane, receipt, group=True, serial=args.serial)
                    elif counts and group is None:
                        remote.hand_up_lane(args.lane, receipt)
                # A lane's output goes to its log; the Mac that sent a dispatch prints these once they are back.
                if not os.environ.get(remote.DISPATCHER): plugins.report_results(directory / "results")
            def prepared(work):
                # What an earlier run left in results/ is not this run's, here as on another Mac (remote.RESULTS).
                # The lane finds the directory in QUEUEKEEPER_RESULTS_DIR, and a group's lanes each find one of their own in it.
                shutil.rmtree(directory / "results", ignore_errors=True)
                report.ran_here(directory)
                # A sibling a build reads by a relative path, linked beside the tree to the run's pinned checkout of
                # it, here as on any Mac that runs the lane (pins.place_links, vocaro/queuekeeper#355).
                pins.place_links(tree, sibling_links(config), pins.held(), root,
                                 lambda text: print(f"queuekeeper: {text}", file=sys.stderr, flush=True))
                if resource != "self":
                    for prepare in plugins.PREPARE_LANE: prepare(tree, config)
                commands = [config["lanes"][name]["command"] for name in group] if group is not None else \
                    [lane["command"], *([lane["compileFirst"]] if "compileFirst" in lane else [])]
                # A group's lanes' refusals, each tagged by its own lane, read from one stream that sandbox.prepared
                # finds as the run's (sandbox.watching); a lane's own are read around its commands (execute).
                watch = sandbox.Refusals(directory, limit) if group is not None and any(
                    sandbox.settings(name, config["lanes"][name]) for name in group) else None
                try:
                    with patch_environment(lane_path(os.environ.get("PATH") or os.defpath)), \
                            resources.child_requests(), plugins.around_run(commands, tree), sandbox.watching(watch):
                        reusable = (whole and receipt["project"].get("workingChangesSHA256") == remote.CLEAN
                                    and receipt["toolkit"].get("workingChangesSHA256") == remote.CLEAN
                                    and not (receipt.get("siblings") or receipt.get("policy")
                                             or os.environ.get(remote.DISPATCHER)))
                        evidence = gate_reuse.inputs(tree, config, args.lane, os.environ) if reusable else None
                        try:
                            status = work()
                            if status == 0 and evidence and evidence == gate_reuse.inputs(tree, config, args.lane,
                                                                                        os.environ):
                                receipt["gateInputs"] = evidence
                            return status
                        finally:
                            if watch is not None: sandbox.observed_group(receipt, watch, directory / "lanes")
                finally:
                    # Nested in another lane, its results go into that lane's too, however it ended (#218).
                    target = parallel.hand_up(
                        directory / "results", args.lane, outcome_lines=lane_report.outcome_lines,
                        logs={"": directory / "run.log"} if group is None else
                        {name: directory / "lanes" / f"{name}.log" for name in group})
                    if target is not None: handed.append(target)
            if group is None:
                command = lane_command(lane, extra)
                receipt.update(command=command, arguments=extra, timeout=limit)
                # A whole run of a lane with testMap records which functions each test class enters (function_map).
                # The lane's recorder says what to add to its command (function_map.recorder_of): a plugin's, or the core's.
                recorded = function_map.recorder_of(lane) if whole else None
                recording = recorded.arguments(lane, directory / "results") if recorded else []
                if recorded: receipt["testMap"] = "recorded"
                elif extra and os.environ.get(function_map.SELECTION_VARIABLE):
                    # The queue chose these test names by a function map, and says how (merge_queue.Worker.gate).
                    with contextlib.suppress(OSError, ValueError):
                        receipt["testSelection"] = json.loads(Path(os.environ[function_map.SELECTION_VARIABLE]).read_text())
                def execute(on_stop=None):
                    def work():
                        nonlocal command_seconds
                        env = shims.environment(parallel.results_environment(directory / "results", lane=args.lane),
                                                tree)
                        if recorded: env = {**env, **recorded.environment(lane, directory / "results")}
                        # The lane's place against its own recent passing runs, from the start of its own work
                        # (lane_timing): a series or a filtered run is no run its baseline measures.
                        timed["pace"] = lane_timing.Pace(args.lane, lane, project_name(root, config)) \
                            if whole and not extra else None
                        pace = timed["pace"] if timed["pace"] is not None and timed["pace"].active() else None
                        kill_after = processes.FOREGROUND_KILL_AFTER if lane.get("foreground") else processes.KILL_AFTER
                        # Made here, on the Mac that runs it, for the tree it reads (sandbox.py), its refusals read
                        # from the kernel's log as they happen.
                        refusals = sandbox.Refusals(directory, limit) if sandbox.settings(args.lane, lane) else None
                        try: wrap, sandboxed = sandbox.prepared(args.lane, lane, tree, directory,
                                                                mark=refusals and refusals.mark(args.lane),
                                                                refusals=refusals)
                        except sandbox.Unusable as error: return not_started(directory, receipt, args.lane, str(error))
                        if sandboxed: receipt["sandbox"] = sandboxed
                        if not wrap: refusals = None
                        def commands():
                            stall = progress.policy(lane, lane_label(root, config, args.lane))
                            failed, left = compile_first(lane, tree, directory, receipt, limit,
                                                         env, on_stop, kill_after, wrap, screen_watch, stall)
                            if failed is not None: return failed
                            why = unstartable(lane["command"], tree)
                            if why: return not_started(directory, receipt, args.lane, why)
                            try:
                                ended = processes.run([*wrap, *lane_command(lane, [*extra, *recording], tree)], cwd=tree,
                                                      log_path=directory / "run.log",
                                                      timeout=left, on_stop=on_stop, env=env, kill_after=kill_after,
                                                      pace=pace, **({"stop_when": screen_watch} if screen_watch else {}),
                                                      stall=stall,
                                                      progress_path=directory / "results/progress.json" if "stall" in lane else None)
                            except processes.NotStarted as error:
                                return not_started(directory, receipt, args.lane, str(error))
                            # A plugin's recorder leaves what it saw for the core to turn into the map (function_map.collect).
                            if recorded and ended == 0: function_map.collect(recorded, lane, directory / "results")
                            # A run that ended by itself past its target warns (lane_timing, vocaro/queuekeeper#367).
                            if timed["pace"] is not None: timed["pace"].said_ended(directory / "run.log")
                            return ended
                        status = None
                        try:
                            with refusals or contextlib.nullcontext():
                                started = time.monotonic()
                                status = commands()
                                command_seconds = time.monotonic() - started
                            return status
                        finally:
                            lane_record.settle(env)
                            pythons = None if receipt.get("notStarted") or compile_failed(receipt) else \
                                interpreters.of_lane(directory / "results", lane_command(lane, extra, tree))
                            if pythons: receipt["pythons"] = pythons
                            # What the sandbox refused, said by the summary of a run that did not pass (lane_report).
                            sandbox.observed(sandboxed, refusals, args.lane, directory / "run.log", status)
                    return record(directory, receipt, lambda: prepared(work))
            else:
                jobs = 1 if args.serial else lane.get("jobs", len(group))
                receipt.update(parallel=group, jobs=jobs)
                # Each lane's receipt shows the command it ran, as its own keys make it.
                members = [(name, {**config["lanes"][name], "command": lane_command(config["lanes"][name])}) for name in group]
                # The lanes the run's arguments leave out, each recorded as not selected (parallel.lanes).
                unselected = [pair for pair in members if extra and pair[0] not in extra]
                members = [pair for pair in members if pair not in unselected]
                jobs = min(jobs, len(members))
                receipt["jobs"] = jobs
                # A group that says failFast ends at its first failed lane, except as the serial reference, which
                # runs each lane to its end to compare with a failure seen side by side (vocaro/queuekeeper#256).
                fail_fast = bool(lane.get("failFast")) and not args.serial
                if fail_fast: receipt["failFast"] = True
                said_moved, faults = [], {}
                def execute(on_stop=None):
                    def work():
                        # Each lane's own sandbox, made for the tree the group reads, its profile in the group's directory.
                        wrapped = []
                        for name, member in members:
                            try: wrap, sandboxed = sandbox.prepared(name, member, tree, directory, f"sandbox-{name}.sb")
                            except sandbox.Unusable as error: return not_started(directory, receipt, name, str(error))
                            if sandboxed: receipt.setdefault("sandbox", {})[name] = sandboxed
                            # Its bare qk started as the selected toolkit's (config.launched), as a lane's is.
                            started = lane_command(config["lanes"][name], (), tree)
                            wrapped.append((name, {**member, "command": [*wrap, *started]}))
                        # Each member against its own timing baseline, as it would be alone, under one live record
                        # that holds each member's warnings (lane_timing, vocaro/queuekeeper#284): a group has no
                        # timing of its own, and the serial reference is no run a baseline measures.
                        live = lane_timing.live_path()
                        if live is not None: lane_timing.clear_live(live)
                        project, commit = project_name(root, config), receipt["project"].get("revision")
                        def pace(name, member):
                            return lane_timing.Pace(name, member, project, live=live, commit=commit, group=args.lane) \
                                if whole else None
                        def judged(name, member, status, log):
                            # Said as soon as one of the group's lanes ends after the checkout moved, not only at its end.
                            moving = checkout_moved(root, args.lane, began) if not said_moved else None
                            if moving is not None and moving[2]:
                                said_moved.append(moving[0])
                                print(f"queuekeeper: {moving[0]}; the group runs on, and its result will be unmeasured",
                                      file=sys.stderr, flush=True)
                            results = directory / "results" / name
                            status, _ = judge(member, status, log, results=results)
                            # Unmeasured for its Mac's fault, as it would be alone (vocaro/queuekeeper#682).
                            if (words := host_faulted(name, status, {}, results)) is not None:
                                faults[name], status = words, lane_results.UNMEASURED
                            if status == 0 and not extra:
                                found = lane_record.measure(log, results)
                                held_to_history(root, name, member,
                                                {**receipt, "tests": count_history.measured(found)},
                                                group=args.lane, results=results)
                            return status
                        return parallel.lanes(tree, wrapped, directory / "lanes", jobs, judged, receipt, on_stop,
                                              results_directory=directory / "results", fail_fast=fail_fast, pace=pace,
                                              unselected=unselected, record_skips=whole,
                                              timing_project=None if args.serial else project, stop_when=screen_watch,
                                              stall_policy=lambda name, member: progress.policy(
                                                  member, lane_label(root, config, name), lane_label(root, config, args.lane)))
                    return record(directory, receipt, lambda: prepared(work))
            try:
                with processes.forwarding_signals():
                    if resource == "self":
                        if device_window is not None: plugins.DEVICES.report_window(device_window, 0)
                        drawing_recorded(receipt, args.lane, inherited)
                        unprovisioned = provisioned_here(root, config, args.lane, receipt, inherited, directory)
                        if unprovisioned is not None: return unprovisioned
                        # Each part its script admits stays on this Mac, which holds what an earlier part built.
                        lane_wait.running()
                        with patch_environment({SELF_LANE: args.lane}):
                            began = started_here(root, args.lane, receipt)
                            asleep_began = remote.asleep()
                            command_began = time.time()
                            result = execute()
                    else:
                        with contextlib.ExitStack() as stack:
                            asked = time.monotonic()
                            # The window the session holds the lane's devices for, here or leased by the Mac that
                            # sent it. Arguments such as a filter make a run no earlier one measures.
                            device_window = device_window if device_window is not None else \
                                plugins.DEVICES.held_window(keys)
                            waiting = plugins.DEVICES.window_wait(args.lane, device_window,
                                                  lane_label(root, config, args.lane) if whole else None,
                                                  keys=keys or None,
                                                  budget=(lane.get("deviceRunMinutes", 0) * 60 or None) if whole else None,
                                                  fallback=limit if whole and keys else None)
                            # Without a measured run, a timeout the lane sets is its estimate, and the default one is
                            # none: a whole run of a lane that sets none is unestimated until it is measured here.
                            if lane.get("foreground") and not second:
                                waiting = screen_window_wait(args.lane, lane_label(root, config, args.lane) if whole
                                                             else None, waiting,
                                                             fallback=limit if whole and "timeout" in lane else None)
                            allowed = waiting.seconds if waiting is not None else lambda seconds: seconds
                            closed = plugins.DEVICES.window_closed(args.lane, waiting)
                            if closed is not None: return closed
                            # Each local attempt coordinates the foreground with heavy admission.
                            def take_foreground(attempt, seconds, acquire):
                                return plugins.FOREGROUND.foreground_held(
                                    attempt, args.lane, lane_label(root, config, args.lane), seconds,
                                    expected=lane.get("timeout"), again=f"qk run {args.lane}",
                                    why=lane.get("holdReason"), acquire=acquire)
                            offer_id = os.environ.get(offload_host.ADMISSION_OFFER)
                            offer_deadline = os.environ.get(offload_host.ADMISSION_OFFER_DEADLINE)
                            def available(seconds):
                                if offer_deadline is not None:
                                    seconds = min(seconds, max(0, float(offer_deadline) - time.monotonic()))
                                return allowed(seconds)
                            remaining = available(FREE_WAIT if offer_id and second else remote.OVERFLOW_TIMEOUT)
                            if offer_deadline is not None and remaining <= 0:
                                why = "the bisect admission wait expired before the lane started"
                                record_admission_decline(why)
                                print(f"queuekeeper: {args.lane} not run: {why}", file=sys.stderr, flush=True)
                                return BUSY
                            timing_lane = None
                            if (whole and group is None and args.lane in config["lanes"] and args.lane != PROVISION
                                    and "timeout" in lane):
                                timing_lane = {"project": project_name(root, config), "lane": args.lane,
                                               "staleSince": lane_timing.stale_since(lane_timing.carried(), args.lane)}
                            admission = admitted_here(stack, args.lane, lane_label(root, config, args.lane),
                                                      remaining, offered, args.if_free,
                                                      resource == "exclusive", lane.get("model", False),
                                                      lane.get("wholeHost", False),
                                                      needs and not os.environ.get(resources.TOKEN),
                                                      admission_placement(offered, reason),
                                                      (disk.DATA_VOLUME, str(root)) if fills_disk(lane, resource)
                                                      and not os.environ.get(resources.TOKEN) else None,
                                                      start_free(config, args.lane, lane), beside=beside,
                                                      foreground=take_foreground if second else None,
                                                      wait_lane=wait_lane,
                                                      # A lane that sets its timeout states its limit, which its entry
                                                      # records for whoever waits behind it (#255). The 2-hour default
                                                      # is no stated limit.
                                                      limit=limit if "timeout" in lane else None, timing_lane=timing_lane,
                                                      width=config_lane_width(lane) or 1, queue_gate=queue_gate,
                                                      slot_source=config_slot_source(lane),
                                                      takes_foreground=bool(lane.get("foreground")))
                            if isinstance(admission, int): return plugins.DEVICES.not_admitted(args.lane, waiting, admission)
                            if second: plugins.FOREGROUND.foreground_admitted(lane.get("timeout"))
                            if offer_id:
                                os.environ.pop(offload_host.ADMISSION_OFFER, None)
                                os.environ.pop(offload_host.ADMISSION_OFFER_DEADLINE, None)
                                os.environ.pop(offload_host.DECLINED, None)
                            tree = admitted_tree(stack, root, args.lane, offered, receipt)
                            if isinstance(tree, int): return tree
                            # The wait in the queue, apart from what came before it (remote.execute).
                            receipt["queueSeconds"] = round(time.monotonic() - asked, 3)
                            if device_window is not None: plugins.DEVICES.report_window(device_window, receipt["queueSeconds"])
                            if offered is not None:
                                receipt["hereBecause"] = offered.status
                                fell_back(args.lane, offered)
                            reap_here(root, inherited)
                            drawing_recorded(receipt, args.lane, inherited)
                            alerts = plugins.FOREGROUND.guarded_alerts(stack, args.lane, receipt, lane.get("apps", ())) \
                                if lane.get("foreground") else None
                            if isinstance(alerts, int): return alerts
                            blocked = plugins.FOREGROUND.cleared_notifications(receipt) if second else None
                            if blocked is not None: return blocked
                            closed = plugins.DEVICES.window_closed(args.lane, waiting)
                            if closed is not None: return closed
                            if reads_screen: receipt["screen"] = screen_reading()
                            if inherited and needs and receipt["screen"]["state"] != "unlocked":
                                print(f"queuekeeper: {args.lane} not run on {this_mac()}: "
                                      f"{remote.screen_refusal(receipt['screen'], this_mac())}; "
                                      "release the outer admission before waiting for an unlocked screen and retry",
                                      file=sys.stderr, flush=True)
                                return BUSY
                            if needs: screen_watch = ScreenWatch(receipt["screen"])
                            lane_watches.extend(plugins.lane_watches(
                                [config["lanes"][name] for name in (group or [args.lane])], receipt))
                            if lane_watches: screen_watch = Watches([screen_watch] * (screen_watch is not None) + lane_watches)
                            if message := declared_toolchains(stack, root, config,
                                                               needed_toolchains(config["lanes"], args.lane), receipt,
                                                               lane_tree=tree):
                                print(f"queuekeeper: {args.lane} not run: {message}", file=sys.stderr, flush=True)
                                status = record_toolchain_refusal(directory, receipt, message)
                                report.recorded_here(receipt)
                                return status
                            unprovisioned = provisioned_here(root, config, args.lane, receipt, inherited, directory,
                                                             admission.interrupted, tree if tree != root else None)
                            if unprovisioned is not None: return unprovisioned
                            # Provisioning holds this admission and can use up the time that still fit before it.
                            closed = plugins.DEVICES.window_closed(args.lane, waiting)
                            if closed is not None: return closed
                            began = started_here(root, args.lane, receipt) if tree == root else None
                            asleep_began = remote.asleep()
                            command_began = time.time()
                            readings = host_readings_began(receipt)
                            with lane_width.Meter() as footprint, load_peak_kept(receipt): result = execute(admission.interrupted)
                            host_readings_ended(receipt, readings)
                            # A failed build ran no test an alert could have disturbed.
                            if alerts is not None and not compile_failed(receipt): result = alerts.judged(result)
            except processes.TimedOut as error:
                if isinstance(error, processes.DisplayAsleep):
                    print(f"queuekeeper: {args.lane} unmeasured on {this_mac()}: {error}", file=sys.stderr, flush=True)
                    concluded(lane_results.UNMEASURED, unmeasured=[str(error)], error=str(error))
                    report.explain(error, complete=False)
                    return lane_results.UNMEASURED
                if isinstance(error, processes.ScreenLocked):
                    unmeasured_screen(args.lane, receipt, error.reading)
                    concluded(lane_results.UNMEASURED, unmeasured=[str(error)], error=str(error))
                    report.explain(error, complete=False)
                    return lane_results.UNMEASURED
                # The lane's timeout is its backstop, so a run a busy host slowed past it is
                # unmeasured. Its log is incomplete and counts nothing.
                if isinstance(error, processes.OutOfSpace):
                    report.explain(error, complete=False)
                    return out_of_space(args.lane, error)
                # A lane past its own fail threshold over its timing baseline fails: it became that much slower.
                if isinstance(error, processes.TooSlow):
                    said_notice(directory, args.lane, lane, "timing fail threshold")
                    pace = timed["pace"]
                    concluded(1, error=str(error), **({"timing": pace.summary()} if pace is not None else {}))
                    print(f"queuekeeper: failed: {error}", file=sys.stderr)
                    report.explain(error, complete=False)
                    return 1
                said_notice(directory, args.lane, lane, "stall bound" if isinstance(error, processes.Stalled)
                            else "timeout", isinstance(error, processes.Stalled))
                print(f"queuekeeper: unmeasured: {error}", file=sys.stderr)
                slept = slept_since(asleep_began)
                if slept: print(f"queuekeeper: {this_mac()} slept for {slept:.0f} s of that", file=sys.stderr)
                report.explain(error, complete=False)
                return lane_results.UNMEASURED
            # A pass through a sleep keeps its pass; the receipt says how long this Mac slept (vocaro/queuekeeper#198).
            slept = slept_since(asleep_began)
            if slept: receipt["sleptSeconds"] = round(slept)
            # A checkout that moved while the run read it (vocaro/queuekeeper#310).
            moved = checkout_moved(root, args.lane, began) if not receipt.get("notStarted") else None
            if moved is not None:
                words, fields, void = moved
                receipt.update(fields)
                if void:
                    print(f"queuekeeper: unmeasured: {words}", file=sys.stderr, flush=True)
                    concluded(lane_results.UNMEASURED, unmeasured=[words], error=words)
                    return lane_results.UNMEASURED
                print(f"queuekeeper: {words}", file=sys.stderr, flush=True)
            # A group's lanes were each judged by their own logs.
            if "parallel" in lane:
                short = failed_short(result, admission, tree)
                if short is not None:
                    receipt["outOfSpace"] = short
                    concluded(lane_results.UNMEASURED)
                    return out_of_space(args.lane, short)
                if slept and slept_failure(result, receipt):
                    words = slept_through(args.lane, slept)
                    concluded(lane_results.UNMEASURED, unmeasured=[words], error=words)
                    return lane_results.UNMEASURED
                if reads_screen and result == lane_results.UNMEASURED:
                    locked = next((member["screenAfter"] for member in receipt.get("lanes", {}).values()
                                   if "screenAfter" in member), None)
                    unmeasured_screen(args.lane, receipt, locked)
                faulted = group_faulted(result, receipt.get("lanes", {}), faults)
                if faulted is not None:
                    if isinstance(faulted, plugins.HostFault): receipt["hostFaultKind"] = faulted.kind
                    concluded(result, unmeasured=[faulted], error=faulted, hostFault=True)
                    return result
                concluded(result)
                return result
            # A command that never started says nothing of the code it would have run (vocaro/queuekeeper#108).
            if receipt.get("notStarted"):
                concluded(lane_results.NOT_STARTED)
                return lane_results.NOT_STARTED
            # The command has a confirmed terminal result. Coverage validation cannot turn
            # that completed process into an orphan reservation.
            log = (directory / "run.log").read_text(errors="replace")
            # A build that failed ran no test, whatever its output counts.
            tests = None if compile_failed(receipt) else \
                count_history.measured(lane_record.measure(log, directory / "results"))
            if tests is not None: receipt["tests"] = tests
            try:
                status, unmeasured = judge(lane, result, log, extra, args.expect, directory / "results")
                if status == 0 and whole: held_to_history(root, args.lane, lane, receipt, results=directory / "results")
            except ValueError as error:
                concluded(2, error=str(error))
                raise
            short = failed_short(status, admission, tree)
            if short is not None:
                receipt["outOfSpace"] = short
                concluded(lane_results.UNMEASURED, unmeasured=[f"out of disk space: {short}"])
                return out_of_space(args.lane, short)
            if slept and slept_failure(status, receipt):
                words = slept_through(args.lane, slept)
                concluded(lane_results.UNMEASURED, unmeasured=[words], error=words)
                return lane_results.UNMEASURED
            faulted = host_faulted(args.lane, status, receipt, directory / "results")
            if faulted is not None:
                if isinstance(faulted, plugins.HostFault): receipt["hostFaultKind"] = faulted.kind
                concluded(lane_results.UNMEASURED, unmeasured=[faulted], error=faulted, hostFault=True)
                return lane_results.UNMEASURED
            crash = system_crashed(args.lane, status, receipt, directory / "results", log, command_began)
            if crash is not None:
                words = crash["words"]
                concluded(lane_results.UNMEASURED, unmeasured=[words], error=words, hostFault=True,
                          systemCrash={key: value for key, value in crash.items() if key != "words"})
                return lane_results.UNMEASURED
            if status == lane_results.UNMEASURED and (reads_screen or SCREEN_LOCKED.search(log)):
                unmeasured_screen(args.lane, receipt)
            # A failure whose log shows no test started, such as a project that could not be generated, exits apart
            # from a test's failure, and stays a failure. A compileFirst build that failed
            # is already told apart, a status that gives no verdict keeps its meaning, and a failure record in its
            # results is a test's. A command that refused its usage, status 2, already says so apart from a test.
            before = lane_report.before_tests(log, directory / "results") if status > 0 and status != USAGE and status not in merge_queue.NO_VERDICT \
                and not compile_failed(receipt) and not lane_report.records(directory / "results") else None
            if before is not None: status = lane_results.BEFORE_TESTS
            pace = timed["pace"]
            if pace is not None and pace.summary() is not None:
                receipt["timing"] = {**pace.summary(), "seconds": round(time.monotonic() - pace.began, 1)}
            # The command's own time, without the wait for admission, as a dispatched run's phases.work gives it
            # (remote.keep_here carries it there too), so that a lane run here leaves a time to size its timeout from
            # even when it had no baseline to pace it by (vocaro/queuekeeper#478).
            if command_seconds > 0: receipt["workSeconds"] = round(command_seconds, 1)
            # A passing whole run is one more in the lane's timing history on this Mac (lane_timing).
            if pace is not None and status == 0:
                lane_timing.record(project_name(root, config), args.lane, time.monotonic() - pace.began,
                                   receipt["project"].get("revision"))
            if status == 0 and whole and not extra and not unadmitted(lane):
                footprint_recorded(root, config, args.lane, lane, footprint, receipt)
            if status == 0 and "timeoutCalibrationExcluded" not in receipt:
                warning = lane_timing.passing_timeout_warning(args.lane, command_seconds,
                                                              limit if "timeout" in lane else None)
                if warning: receipt["timeoutWarning"] = warning
            concluded(status, **({"unmeasured": unmeasured} if status == lane_results.UNMEASURED else {}),
                      **({"beforeTests": before} if before is not None else {}))
            if status == 0 and whole and keys and admission is not None and plugins.DEVICES.device_lane_passed(directory / "results", keys):
                admission.device_lane_passed(keys)
            return status
        return 0
    except (isolation.Unavailable, remote.ToolchainMisconfigured) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return remote.MISCONFIGURED
    except remote.Busy as error:
        # The Mac it was sent to was busy, or was paused while it waited, and no other can run it: nothing ran, and it
        # can be sent again.
        print(f"queuekeeper: not run: {error}", file=sys.stderr)
        return BUSY
    except (remote.Lost, plugins.Unavailable) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        report.explain(error)
        return lane_results.UNMEASURED
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        if args.action == "run" and isinstance(error, remote.Unavailable):
            # The only Mac that could take the lane is busy, away, or refuses it, which says nothing of the commit.
            if queue_gate and isinstance(error, remote.NoLocalNetwork): return remote.LOST_ACCESS
            return remote.MISCONFIGURED if isinstance(error, remote.Misconfigured) else BUSY
        # A lane that could not write its log, its receipt or its record ran out of disk space: the host's fault, not
        # the commits' (vocaro/queuekeeper#162). On 2026-11-15 a spelling lane whose log could not be written was sent
        # back to its session as a failure of its own.
        if args.action == "run" and enospc(error):
            report.explain(error, complete=False)
            return out_of_space(args.lane, error)
        # A timeout whose cleanup could not confirm every process ended keeps its reservation, and is still a
        # backstop a busy host reached, not a verdict on the commit (processes.Unconfirmed).
        if isinstance(error, processes.Unconfirmed) and error.timed_out:
            if isinstance(error.stop_reason, (processes.ScreenLocked, processes.DisplayAsleep)):
                report.explain(error, complete=False)
                return lane_results.UNMEASURED
            print("queuekeeper: unmeasured: the lane reached its limit", file=sys.stderr)
            with contextlib.suppress(Exception):
                lane = config["lanes"][args.lane]
                print(lane_timing.notice_line(args.lane, lane, "limit"), file=sys.stderr, flush=True)
            report.explain(error, complete=False)
            return lane_results.UNMEASURED
        report.explain(error)
        return 2
    finally:
        held.close()
        lane_wait.finish()
