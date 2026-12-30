"""Build a scheme's tests once and run them on several members of the project's simulator pool side by side.

    qk apple simulator-tests --scheme SCHEME --runtime iOS-27-0 --device iPhone-17-Pro \\
        --device iPad-Air-13-inch-M4 [--pool NAME] [--build-jobs 4] [--forward-env PREFIX] \\
        [-- TEST-ARGUMENTS such as -only-testing:T/C]

Each device is a member of the pool, `POOL LABEL N`: a free one of its kind is reserved in the
host's device record and reset from its kind's warmed template (erased with --erase, or when no settled
template can be copied), or, with --keep-state, kept as earlier runs left it, or, when none is
free, the next is cloned from that template, or created, and kept in the pool, after members idle
past the pruning rule's limits are pruned.
With --app-accessibility each member's app processes get UIKit's and SwiftUI's own accessibility, for tests
hosted in an app that read system views. With --voiceover each
member's selected tests, such as a speech probe's, which switch VoiceOver on, run under AXVerify's simulator runner
(axverify.voiceover.simulator_runner, imported only then; see voiceover_capture.py), which switches the member's
VoiceOver sound cues off, holds its volume at 0 before the probe, watches the volume while it runs and
classifies the run; --voiceover-log also keeps VoiceOver's own log of
each member, streamed from just after its boot until its tests end, beside its xcodebuild log. With --xcodegen SPEC
the Xcode project is generated from SPEC before the build. Every device boots while the tests build, and is shut down and released however the run ends. The
build is one `xcodebuild build-for-testing` for the first device's destination; each device
then runs `xcodebuild test-without-building` on the same .xctestrun, with its own log, result
bundle and derived data folder, removed when its tests end. Each device's outcome stands apart: a boot that reached its limit leaves that
device unmeasured, and the run fails when any device failed, and is otherwise unmeasured when
any device was. A build that fails on a module older
than a header it was built from clears that module cache and builds once more, and says so.

One run at a time builds into a derived data folder and writes a logs folder: a later run that
names either waits for the earlier to end, and says so. Simulators test from the build's products
in place, and a build can replace a test bundle's embedded resource bundle whole, so a build beside
another run's tests can take the files they read from under them (historical issue 872).

With --shards N each device's kind takes N members, and each runs one test process, a share of the
tests: Swift Testing runs a test process's suites at once, and xcodebuild's parallel workers do not
share Swift Testing suites between clones (Xcode 27.2, 2026-11-05), so a suite on the main actor would
take turns with every other at each await. The tests are listed once, with
`xcodebuild test-without-building -enumerate-tests` and the run's own -only-testing and -skip-testing,
and packed by class or suite into the shards, longest first by the seconds the last run's result
bundles gave each, kept in the logs folder. When explicitly selected methods would leave a shard
empty, they are packed individually. Each member runs its share with parallel testing off, by
-only-testing. The device's line adds up its shards.

With --build-only it builds and tests nothing: it takes the first device's member without erasing or
booting it, only to name the build's destination, and returns it once the build ends. A gate can then
build while its earlier stages run, and the full run that follows finds the build up to date
(historical issue 958).

With --device-test-arg TYPE=ARGUMENT, repeatable, one device type gets -only-testing and -skip-testing arguments of its
own, from the same build and in the same run (vocaro/queuekeeper#663). Its own -skip-testing arguments add to the shared
ones after the --. Its own -only-testing arguments replace the shared ones for that device, since xcodebuild runs all
that any -only-testing names, so that added to them they could never narrow what the device runs. A skip wins over a
selection, whichever of the two gives it. Every other device runs the shared arguments alone. With --shards each distinct
selection is listed and packed by itself. The run says what each device ran, and each device's count is held to its own
history beside the lane's total (queuekeeper.lane_record's countedApart).

Under a lane, whose command finds its results/ in QUEUEKEEPER_RESULTS_DIR, each test run, a shard or a device,
also keeps there, in simulator-tests/, the lines of its log that give each test's and suite's outcome and
seconds, KIND.log, and its result bundle's summary, timings and per-test issue messages, KIND.json. They
come back from another Mac with the lane's dispatch, and are kept by commit beside its receipt, where
the logs folder's are overwritten by the next run. `qk apple results keep` writes the
same two files for a script that runs xcodebuild itself. A failed run's tests and
issues also go into the lane's failure records, so the lane and queue summaries can name them. A --voiceover
member's transcript is kept there too, as KIND.transcript.txt.

With --repeat N the tests are built once and run N times, each run on a member of each device's kind taken from the
pool afresh, by the same take, and so the same reset, as any other run: erased with --erase, a copy of the warmed
template with --template, which leaves a run unmeasured when the pool could only erase. The options may follow the
--, so that `qk run LANE --repeat N` reaches this through the arguments a lane appends, on any Mac; --only TEST
then replaces the lane's own selection. Each run keeps its own outcome, test counts and one-minute load at its start
and end, printed one line each, added up on the "Repeat series:" line and kept in series.json. Any failed run fails
the series, and a run that did not happen is unmeasured, never passed. With one --only TARGET/SUITE/METHOD and --erase
or --template, series.json's isolatedTest keeps each run whose fresh bundle shows that exact test alone; --exact, which
may also follow the --, leaves every other run unmeasured, so that the series passes or fails only on runs that show
it, as the merge queue's rerun of a failed test needs (queuekeeper_apple.flakes, vocaro/queuekeeper#2). A device whose own
selection leaves out what --only names runs none of it: it has no part in the series, which says so.
"""
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
from urllib.parse import unquote, urlsplit
import uuid

from queuekeeper import count_history, lane_report, lane_results, plugins, processes, resources
from queuekeeper.parallel import LANE_VARIABLE, RESULTS_VARIABLE, TAIL, combined, outcome
from queuekeeper_mobile import shards
from queuekeeper_mobile.results import Tested, counted as counts_of, elapsed, together, write_kept
from queuekeeper_mobile.runner import RunBase
from .. import map_recorder, stale_modules
from . import pool as simulator_pool, recording, spotlight, voiceover_capture, voiceover_log
from .pool import DEVICE_TYPE, RUNTIME, qualified

# Seconds simctl boot itself may take; bootstatus has --boot-timeout.
BOOT_COMMAND = 120
# Seconds one test may run before XCTest fails it, records a spindump and goes on to the next, unless
# --test-allowance or the test's own executionTimeAllowance says otherwise: XCTest's own default once
# -test-timeouts-enabled is on, which it rounds up to whole minutes.
TEST_ALLOWANCE = 600
# What clang says of an explicit module built before a dependency changed a header, and the folder of
# derived data whose removal let the next build pass.
STALE_MODULE = stale_modules.STALE_MODULE
# What the build-tool wrapper says when it has rebuilt already.
STALE_NOTICE = stale_modules.NOTICE
EXPLICIT_MODULES = "Build/Intermediates.noindex/SwiftExplicitPrecompiledModules"


class _ClockArguments(argparse.ArgumentParser):
    """Read a lane's clock without printing or exiting on arguments its own process will handle."""
    def __init__(self, *args, **options):
        options["add_help"] = False
        super().__init__(*args, **options)

    def error(self, message):
        raise ValueError(message)


def lane_test_allowance(command, arguments):
    """Supply this runner's allowance when the lane directly calls it."""
    if command and re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(command[0]).name):
        command = command[1:]
    if command and Path(command[0]).name == "qk" and command[1:3] == ["apple", "simulator-tests"]:
        return plugins.test_allowance([*command[3:], *arguments])
    return None


def default_test_allowance(argv):
    """The XCTest default the simulator runner supplies, when the command owns that setting."""
    try:
        args = parse(argv, parser_factory=_ClockArguments)
    except ValueError:
        return None
    if args.build_only or any(word.split("=", 1)[0] in {
            "-test-timeouts-enabled", "-default-test-execution-time-allowance", "-maximum-test-execution-time-allowance"
    } for word in args.passed):
        return None
    return args.test_allowance


def parse(argv, *, parser_factory=argparse.ArgumentParser):
    split = argv.index("--") if "--" in argv else len(argv)
    parser = parser_factory(prog="qk apple simulator-tests", description=__doc__.split("\n\n")[0])
    parser.add_argument("-C", "--directory", type=Path, help="run in this directory, as for a package's scheme, "
                        "which xcodebuild finds in its working directory; other paths are relative to it")
    parser.add_argument("--scheme", required=True)
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--xcode-project", help="the .xcodeproj; a package's scheme needs neither this nor --workspace")
    where.add_argument("--workspace")
    parser.add_argument("--xcodegen", type=Path, metavar="SPEC", help="generate the --xcode-project from this "
                        "XcodeGen spec before the build, for a project whose generated .xcodeproj is not tracked, "
                        "such as a test-only host app's")
    parser.add_argument("--device", action="append", required=True, metavar="TYPE",
                        help="a simulator device type, such as iPhone-17-Pro; repeat for each device")
    parser.add_argument("--runtime", required=True, help="a simulator runtime, such as iOS-27-0")
    parser.add_argument("--jobs", type=int, help="devices tested at a time (default: every device)")
    parser.add_argument("--build-jobs", type=int, default=4, help="xcodebuild -jobs for the build (default 4)")
    parallel = parser.add_mutually_exclusive_group()
    parallel.add_argument("--workers", type=int, help="xcodebuild's parallel test workers on each device, each a "
                          "clone of it; without this each device runs one test process")
    parallel.add_argument("--shards", type=int, help="pool members of each device's kind, each running a share of "
                          "the tests, by class or suite, in a test process of its own, one test at a time")
    parser.add_argument("--boot-timeout", type=int, default=600, help="seconds a boot may take (default 600)")
    fresh = parser.add_mutually_exclusive_group()
    fresh.add_argument("--keep-state", action="store_true", help="take each member without resetting or erasing it, "
                       "for tests that need no fresh installation: it keeps what earlier runs installed and skips "
                       "the first boot's migration")
    fresh.add_argument("--erase", action="store_true", help="erase each member in place of the reset from its "
                       "kind's warmed template, for tests that want pristine data")
    fresh.add_argument("--template", action="store_true", help="with --repeat: every run must get a copy of its "
                       "kind's warmed template; a run the pool could only erase is left unmeasured")
    parser.add_argument("--repeat", type=int, metavar="N", help="build once and run the tests N times, each run on a "
                        "member taken from the pool afresh, one outcome, set of test counts and one-minute load "
                        "each; it may also follow --. A lane's --shards is set aside: each run is one test process on each member")
    parser.add_argument("--only", action="append", default=[], metavar="TEST", help="with --repeat: run only this "
                        "test, in place of the run's own -only-testing and -skip-testing arguments; repeat for each")
    parser.add_argument("--exact", action="store_true", help="with --repeat, one --only TARGET/SUITE/METHOD and "
                        "--erase or --template: a run passes or fails only when its fresh result bundle shows that "
                        "exact test alone with that outcome, and is otherwise unmeasured, as the merge queue's rerun "
                        "of a failed test needs")
    parser.add_argument("--app-accessibility", action="store_true", help="switch UIKit's and SwiftUI's own "
                        "accessibility on in each member's app processes once it has booted, for tests hosted in an "
                        "app that read system views; a device whose setting does not read on is unmeasured")
    parser.add_argument("--voiceover", action="store_true", help="for tests that switch VoiceOver on, such as a "
                        "speech probe's, named by -only-testing: AXVerify's simulator runner switches each member's "
                        "VoiceOver sound cues off and holds its volume at 0 before the probe, reads it each second "
                        "while it runs, switches off a VoiceOver it left on, and the VOICEOVER_ lines are printed; a "
                        "member that could not be silenced, or was heard, fails. Needs AXVerify (see the user guide)")
    parser.add_argument("--voiceover-log", nargs="?", const="full", choices=voiceover_log.KEEP, help="with "
                        "--voiceover: stream each member's VoiceOver log (its vot and MauiAUSP processes, at debug "
                        "level) from just after its boot until its tests end into KIND.voiceover.log in --logs, beside "
                        "KIND.log; whole by default, about 7 MB a member for three minutes, or with `speech` only the "
                        "entries of its speech requests (SEND req:, OutputRequest:, Action:)")
    parser.add_argument("--record-map", type=Path, help="record each test unit's coverage in this folder")
    parser.add_argument("--skip-class", action="append", default=[], metavar="TARGET/UNIT",
                        help="leave out a test class or suite, repeatable; for a narrowed function-map gate")
    parser.add_argument("--device-test-arg", action="append", default=[], metavar="TYPE=ARGUMENT",
                        help="a -only-testing:TEST or -skip-testing:TEST for one --device type alone, repeatable, such as "
                        "iPad-Air-13-inch-M4=-skip-testing:Target/Class. Its skips add to the shared arguments after "
                        "--; its -only-testing arguments replace the shared ones for that device; a skip wins. It may also "
                        "follow --. Not with --record-map")
    parser.add_argument("--build-only", action="store_true", help="build the tests for the first device and "
                        "test nothing, so that a later run with the same options finds the build up to date; the "
                        "member is taken without erasing or booting it, only to name the build's destination")
    parser.add_argument("--test-timeout", type=int, default=processes.DEFAULT_LIMIT, help="seconds after which a "
                        "device's test run is stopped and left unmeasured, a backstop for a hang (default "
                        f"{processes.DEFAULT_LIMIT})")
    parser.add_argument("--test-allowance", type=int, default=TEST_ALLOWANCE, help="seconds one test may run "
                        "before XCTest fails it with a spindump and runs the rest, as xcodebuild's "
                        f"-default-test-execution-time-allowance (default {TEST_ALLOWANCE}); test arguments "
                        "that set -test-timeouts-enabled themselves replace it")
    parser.add_argument("--derived-data", type=Path, default=Path(".build/simulator-tests/derived"))
    parser.add_argument("--logs", type=Path, default=Path(".build/simulator-tests/logs"))
    parser.add_argument("--pool", help="the simulator pool, the start of every member's name (default: the "
                        "project's simulatorPool in queuekeeper.json)")
    parser.add_argument("--setting", action="append", default=[], metavar="NAME=VALUE",
                        help="a build setting for the build, after CODE_SIGNING_ALLOWED=NO")
    parser.add_argument("--xcodebuild-arg", action="append", default=[], metavar="ARG",
                        help="one xcodebuild argument before build-for-testing, repeatable. Use --xcodebuild-arg=ARG "
                             "for a leading dash or an empty value")
    parser.add_argument("--forward-env", action="append", default=[], metavar="PREFIX",
                        help="give the test process each variable starting with PREFIX: it goes to xcodebuild as "
                        "TEST_RUNNER_ + its name, unless that is already set; repeat for each prefix")
    args, unknown = parser.parse_known_args(argv[:split])
    if unknown:
        # qk run LANE -- ARGUMENTS appends them to the lane's command, which reach the tests only
        # when that command ends with --.
        parser.error(f"unrecognized arguments: {' '.join(unknown)}. Test arguments such as -only-testing go after "
                     "--, so a lane whose command runs simulator-tests ends with \"--\"")
    args.passed = argv[split + 1:]
    series_options(args, parser_factory)
    # qk run appends recorder and selection arguments, including after a lane's own --.
    if any(word.partition("=")[0] in ("--record-map", "--skip-class", "--device-test-arg") for word in args.passed):
        map_options = parser_factory(prog="qk apple simulator-tests", add_help=False, allow_abbrev=False)
        map_options.add_argument("--record-map", type=Path)
        map_options.add_argument("--skip-class", action="append", default=[])
        map_options.add_argument("--device-test-arg", action="append", default=[])
        asked, args.passed = map_options.parse_known_args(args.passed)
        if args.record_map and asked.record_map: parser.error("give --record-map once")
        args.record_map = args.record_map or asked.record_map
        args.skip_class.extend(asked.skip_class)
        args.device_test_arg.extend(asked.device_test_arg)
    args.passed.extend(f"-skip-testing:{name}" for name in args.skip_class)
    if args.record_map and (args.shards or args.repeat or args.build_only or args.voiceover
                            or any(selecting(word) for word in args.passed)):
        parser.error("--record-map requires an ordinary whole simulator run, without shards, repeat or VoiceOver")
    if args.record_map and args.device_test_arg:
        parser.error("--record-map records one selection, which every device runs: not with --device-test-arg")
    for name in ("jobs", "build_jobs", "workers", "shards", "boot_timeout", "test_timeout", "test_allowance", "repeat"):
        if getattr(args, name) is not None and getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} needs at least 1")
    if args.repeat is None and (args.template or args.only or args.exact):
        parser.error("--template, --only and --exact say how a series runs: give --repeat N too")
    if args.repeat is not None and args.build_only: parser.error("--repeat runs tests, and --build-only runs none")
    args.set_aside_shards = None
    if args.repeat is not None and args.shards:
        args.set_aside_shards, args.shards = args.shards, None
    if args.only:
        args.passed = [*[a for a in args.passed if not selecting(a)], *(f"-only-testing:{test}" for test in args.only)]
    if args.shards:
        for argument in dict.fromkeys(args.passed):
            if argument.startswith("-only-testing:") and (why := malformed_selector(argument.split(":", 1)[1])):
                parser.error(f"--shards cannot count the tests of {argument}: {why}; no build was run")
    if len(set(args.device)) != len(args.device): parser.error("name each device type once")
    try: device_selections(args)
    except ValueError as error: parser.error(str(error))
    if args.xcodegen is not None and not args.xcode_project:
        parser.error("--xcodegen generates an Xcode project: name it with --xcode-project")
    if not all(args.forward_env): parser.error("--forward-env needs a prefix: an empty one would forward everything")
    if args.voiceover_log and not args.voiceover:
        parser.error("--voiceover-log keeps VoiceOver's log of a --voiceover run: give --voiceover too")
    if args.voiceover and (args.workers or args.shards or args.build_only):
        # A clone or a shard's member would speak unmuted; a build plays nothing.
        parser.error("--voiceover runs one test process on each member: not with --workers, --shards or --build-only")
    return args


def device_selections(args):
    """Read the --device-test-arg words onto args: own, {device type: its own arguments}; device_passed, {device type: all
    the test arguments its tests get} (tests_of); and left_out, the device types a series of --only has no test for,
    which leave args.device. Raises ValueError for a word that is not one, so that no build is run for it."""
    args.own, args.device_passed, args.left_out = {}, {}, []
    types = {qualified(DEVICE_TYPE, kind): kind for kind in args.device}
    for word in args.device_test_arg:
        named, _, argument = word.partition("=")
        option, colon, test = argument.partition(":")
        if not named or not colon or option not in SELECTING:
            raise ValueError(f"--device-test-arg takes TYPE=-only-testing:TEST or TYPE=-skip-testing:TEST, not {word!r}: "
                             "any other test argument goes to every device, after --")
        if why := malformed_selector(test): raise ValueError(f"--device-test-arg {word}: {why}; no build was run")
        kind = types.get(qualified(DEVICE_TYPE, named))
        if kind is None:
            raise ValueError(f"--device-test-arg names {named}, which is no --device of this run "
                             f"({', '.join(args.device)}); no build was run")
        args.own.setdefault(kind, []).append(argument)
    for kind, own in args.own.items():
        if args.only:
            own = within(args.only, own)
            if not own:
                args.left_out.append(kind)
                continue
            shared = [word for word in args.passed if not selecting(word)]
        else:
            shared = without_only(args.passed) if any(word.startswith("-only-testing:") for word in own) else args.passed
        args.device_passed[kind] = [*shared, *own]
    if args.left_out:
        args.device = [kind for kind in args.device if kind not in args.left_out]
        if not args.device:
            raise ValueError(f"no device runs {', '.join(args.only)}: each one's own --device-test-arg selection leaves "
                             "it out; no build was run")


def without_only(passed):
    """Test arguments without their -only-testing ones, in either form xcodebuild takes."""
    kept, value = [], False
    for word in passed:
        if value: value = False
        elif word == "-only-testing": value = True
        elif not word.startswith("-only-testing"): kept.append(word)
    return kept


def within(asked, own):
    """The arguments that run, of the tests asked for, those a device's own -only-testing and -skip-testing arguments
    leave it; [] when they leave none."""
    def covers(scope, test):
        scope, test = scope.removesuffix("()"), test.removesuffix("()")
        return test == scope or test.startswith(scope + "/")
    named = {option: [word.split(":", 1)[1] for word in own if word.startswith(option + ":")] for option in SELECTING}
    only, skip = (named[option] for option in SELECTING)
    tests = [] if only else list(asked)
    for test in asked if only else ():
        if any(covers(scope, test) for scope in only): tests.append(test)
        else: tests.extend(scope for scope in only if covers(test, scope))
    tests = [test for test in dict.fromkeys(tests) if not any(covers(scope, test) for scope in skip)]
    if not tests: return []
    return [*(f"-only-testing:{test}" for test in tests),
            *(f"-skip-testing:{scope}" for scope in skip if any(covers(test, scope) for test in tests))]


def tests_of(args, kind):
    """The test arguments a device type's tests get: the shared ones, unless it has a selection of its own."""
    return (getattr(args, "device_passed", None) or {}).get(kind, args.passed)


def series_options(args, parser_factory):
    """Move a series' options, from a `--repeat` among the test arguments, onto args, and leave the rest as test
    arguments. They come there from `qk run LANE --repeat N`, which appends them to the lane's command, after its --,
    and which reach this on any Mac as a lane's other arguments do. Their reset replaces the lane's own."""
    if "--repeat" not in args.passed: return
    at = args.passed.index("--repeat")
    parser = parser_factory(prog="qk apple simulator-tests", add_help=False, allow_abbrev=False)
    parser.add_argument("--repeat", type=int)
    fresh = parser.add_mutually_exclusive_group()
    fresh.add_argument("--erase", action="store_true")
    fresh.add_argument("--template", action="store_true")
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--exact", action="store_true")
    asked, rest = parser.parse_known_args(args.passed[at:])
    args.passed = [*args.passed[:at], *rest]
    args.repeat, args.only = asked.repeat, [*args.only, *asked.only]
    args.exact = args.exact or asked.exact
    if asked.erase or asked.template:
        args.erase, args.template, args.keep_state = asked.erase, asked.template, False


def forwarded(prefixes, environment):
    """The TEST_RUNNER_ variables that give the test process each variable starting with a prefix. A test
    process in a simulator sees only what xcodebuild is given that way, and a TEST_RUNNER_ variable already set is the caller's and stays."""
    if not prefixes: return {}
    return {f"TEST_RUNNER_{name}": value for name, value in environment.items()
            if name.startswith(tuple(prefixes)) and f"TEST_RUNNER_{name}" not in environment}


# What tells the golden API that the run promised UIKit's and SwiftUI's own views to every fixture, so that a
# test process that reads none fails each golden instead of comparing an empty tree (AccessibilityGolden).
SYSTEM_VIEWS = "TEST_RUNNER_ACCESSIBILITY_SNAPSHOT_SYSTEM_VIEWS"


def system_views(app_accessibility, environment):
    """The variable a run with app accessibility gives its test processes, unless the caller set it."""
    return {SYSTEM_VIEWS: "1"} if app_accessibility and SYSTEM_VIEWS not in environment else {}


# Each class's or suite's seconds in the last sharded run, Bundle/Suite, which packs the next one's shards.
SHARD_TIMINGS = "shard-timings.json"
# The folder under a lane's results/ in which each test run keeps its per-test lines and summary (kept).
KEPT = "simulator-tests"
# A log's lines that give one test's, suite's or run's outcome, with its seconds, or an XCTest failure: Swift
# Testing's `✔ Test "t" passed after 0.7 seconds.` and `✔ Suite S passed after 4.0 seconds.`, XCTest's
# `Test Case '-[B.C t]' passed (0.7 seconds).`, `Test Suite 'C' passed at ...` and `Executed N tests`.
RESULT_LINE = re.compile(r"^(?:\S+ (?:Test|Suite) |Test [Cc]ase '|Test Suite '|\s*Executed \d+ tests?\b|.*: error: -\[)")
STARTED_LINE = re.compile(r"(?: started\.| started at [-0-9: .]+)$")
SWIFT_ISSUE = re.compile(r"^\S+ Test .* recorded (?:an issue|a known issue)\b")
# Each result a bundle's test tree gives a test case, as a kept record names it. Anything else is unmeasured.
OUTCOMES = {"Passed": "passed", "Failed": "failed", "Skipped": "skipped", "Expected Failure": "expected failure"}
# What a test that could not measure its subject begins its skip message with.
UNMEASURED_SKIP = "Test skipped - Unmeasured:"
# Xcode 27.2 writes this skip message under an Arguments node, even when its test is reported Passed.
CASE_CANCELLATION = "Test case cancelled"
# Why a kept record has no test's outcome, though its run may have passed.
UNREAD = "xcresulttool could not read the result bundle's test results"
NO_CASES = "the result bundle records no test case"
# The -only-testing and -skip-testing arguments, which a sharded run applies when it lists the tests.
SELECTING = ("-only-testing", "-skip-testing")


def selecting(argument):
    return argument.startswith(SELECTING)


def malformed_selector(name):
    """Why a -only-testing selector can name no test whatever the build lists, or None: an empty selector or path
    part, or unbalanced parentheses. What a well-formed selector names needs the listing (vocaro/queuekeeper#549)."""
    if not name.strip(): return "the selector is empty"
    if any(not part.strip() for part in name.split("/")): return "the selector has an empty part between slashes"
    if name.count("(") != name.count(")"): return "the selector's parentheses do not match"
    return None


def enumerated(listing):
    """(enabled test IDs, disabled test IDs) from xcodebuild -enumerate-tests' flat JSON."""
    enabled, disabled = [], set()
    for value in listing.get("values", []):
        enabled += [test["identifier"] for test in value.get("enabledTests", [])]
        disabled.update(test["identifier"] for test in value.get("disabledTests", []))
    if any(not isinstance(test, str) for test in (*enabled, *disabled)):
        raise ValueError("Xcode test identifiers must be strings")
    return enabled, disabled


METHOD_SELECTOR = re.compile(r"-only-testing:((?:[^/]+/){2,}[^/()]+)")


def selector_corrections(arguments, disabled):
    """Shell words for omitted Swift Testing parentheses, corroborated by a zero-match listing."""
    skipped = [argument.removeprefix("-skip-testing:") for argument in arguments
               if argument.startswith("-skip-testing:")]
    for argument in dict.fromkeys(arguments):
        match = METHOD_SELECTOR.fullmatch(argument)
        if not match:
            continue
        name = match[1]
        corrected = f"{name}()"
        if corrected not in disabled or name in disabled:
            continue
        if any(test != corrected and test.startswith((name + "/", name + "(")) for test in disabled):
            continue  # A suite or an overloaded method could be what the caller meant.
        if not any(corrected == scope or corrected.startswith(scope + "/") for scope in skipped):
            yield shlex.quote(f"-only-testing:{corrected}")


def unit(identifier):
    """A test's class or suite, Bundle/Suite, from its identifier, Bundle/Suite/test()."""
    return "/".join(identifier.split("/")[:2])


def packed(tests, partial, seconds, count, *, explicit):
    """Pack suites by time, passing individual selectors for partial suites and explicit methods.
    Only a verified method filter may split a suite across members or use fewer members."""
    units = {}
    for test in tests: units.setdefault(unit(test), []).append(test)
    shares = shards.packed(units, seconds, count)
    if explicit and not all(shares):
        # A suite's time says nothing about the relative cost of its individual methods.
        return [[f"-only-testing:{test}" for test in share]
                for share in shards.packed(tests, {}, min(count, len(tests)))]
    return [[f"-only-testing:{test}" for name in share
             for test in (units[name] if explicit or name in partial else [name])] for share in shares]


def implausible_listing(tests, count, named):
    """Why a nonempty listing cannot be shared, or None. Only an exact method selection can justify
    using fewer shards. Check every method even when the listing fills the shards (vocaro/queuekeeper#549)."""
    if named:
        if missing := named.difference(tests):
            return (f"the filter names {len(named)} tests, but the listing holds {len(tests)}"
                    f" and omits {min(missing)}")
        if len(tests) != len(named):
            return f"the filter names {len(named)} tests, but the listing holds {len(tests)}"
    elif len(tests) < count:
        return f"the listing holds {len(tests)} tests, fewer than the {count} shards"
    bundles = [test for test in tests if "/" not in test]
    if bundles:
        return f"the listing names a bundle, not a test ({bundles[0]})"
    return None


def named_tests(arguments, tests):
    """Distinct -only-testing methods, or None for a selection that can match any number of tests."""
    only = {argument.split(":", 1)[1] for argument in arguments if argument.startswith("-only-testing:")}
    if not only or any(name.count("/") < 2 for name in only): return None
    # A nested suite also has at least three parts. Its listed tests identify it as a suite.
    prefixes = tuple(name + "/" for name in only)
    if any(test.startswith(prefixes) for test in tests if test.count("/") > 2): return None
    return only


class ListingHistory:
    """The last listing followed by passing shards of this selection in the same logs folder."""

    def __init__(self, logs, args, passed):
        self.root = Path.cwd()
        self.lane = os.environ.get(LANE_VARIABLE)
        spec = str(args.xcodegen) if args.xcodegen is not None else None
        selection = [str(self.root), self.lane, args.scheme, args.xcode_project, args.workspace, spec,
                     args.runtime, args.device, args.setting, args.xcodebuild_arg, passed]
        key = hashlib.sha256(json.dumps(selection).encode()).hexdigest()
        self.path = logs / "shard-listings" / f"{key}.json"
        self.revision = count_history.git(self.root, "rev-parse", "--verify", "HEAD")

    def shortfall(self, listed):
        try:
            previous = json.loads(self.path.read_text())
            expected, revision = previous["count"], previous["revision"]
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if type(expected) is not int or listed * 2 >= expected:
            return None
        if revision != self.revision:
            if not self.revision or not isinstance(revision, str) or not re.fullmatch(
                    r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
                return None
            if count_history.git(self.root, "merge-base", "--is-ancestor", revision, self.revision) is None:
                return None
            if count_history.acknowledged(self.root, revision, self.revision, self.lane):
                return None
        return (f"the listing holds {listed} tests, less than half of the {expected} listed "
                "by the last passing run of this selection")

    def keep(self, count, say):
        temporary = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps({"count": count, "revision": self.revision}) + "\n")
            temporary.replace(self.path)
        except OSError as error:
            say(f"LISTING: could not keep the passing listing count in {self.path}: {error}")


class Listing:
    """The tests one selection lists, for every device that has that selection, and how they are shared among a device's
    shards. suffix names its files: none for the shared selection's, -KIND for the first device to ask with its own."""

    def __init__(self, kinds, passed, suffix):
        self.kinds, self.passed, self.suffix = kinds, passed, suffix
        # Held while the tests are listed. say() takes the run's own lock, so this is another.
        self.lock = threading.Lock()
        # (enabled test ids, partial units) once listed, and the thread its xcodebuild ends in.
        self.found, self.thread = None, None
        self.history = self.problem = None
        self.verified = False
        self.shares, self.named_methods = [], None


def case_seconds(node):
    """A Test Case node's seconds. For a parameterized Swift Testing test the node's own duration is about one
    argument's, so the sum of its Arguments children's is the test's; any other test case's is its own."""
    arguments = [child for child in node.get("children", []) if child.get("nodeType") == "Arguments"
                 and child.get("durationInSeconds") is not None]
    if arguments: return sum(float(child["durationInSeconds"]) for child in arguments)
    return float(node.get("durationInSeconds") or 0)


def timed(node):
    """Whether a Test Case node, or any of its Arguments children, gives a duration."""
    return node.get("durationInSeconds") is not None or any(
        child.get("nodeType") == "Arguments" and child.get("durationInSeconds") is not None
        for child in node.get("children", []))


def suite_seconds(bundle, record=None):
    """{Bundle/Suite: seconds} over a result bundle's test cases, or {} when xcresulttool cannot read it.
    record is the bundle's, as bundle_record read it, when it has been read already."""
    record = record if record is not None else bundle_record(bundle)
    if record is None: return {}
    tests = record[1]
    seconds = {}
    def walk(node, path):
        kind = node.get("nodeType")
        if kind in ("Unit test bundle", "UI test bundle", "Test Suite") and len(path) < 2: path = [*path, node.get("name")]
        if kind == "Test Case" and len(path) == 2:
            seconds["/".join(path)] = seconds.get("/".join(path), 0.0) + case_seconds(node)
            return
        for child in node.get("children", []): walk(child, path)
    for node in tests.get("testNodes", []): walk(node, [])
    return seconds


def issue_messages(node):
    """Each issue message in a test's result tree, including parameterized cases and repeated runs."""
    kind = node.get("nodeType")
    if kind in ("Failure Message", "Expected Failure"):
        issue = {"message": node["name"]}
        if kind == "Expected Failure":
            issue["expected"] = True
        if location := node.get("sourceLocation"):
            issue["sourceLocation"] = location
        yield issue
    for child in node.get("children", []):
        yield from issue_messages(child)


def case_cancellations(node):
    """(whether cases canceled themselves, the first unmeasured reason) for a passing or skipped test."""
    if node.get("result") not in ("Passed", "Skipped"): return False, None
    reasons = []

    def walk(child):
        if child.get("nodeType") == "Skip Message":
            label, _, reason = child.get("name", "").partition(":")
            if label == CASE_CANCELLATION: reasons.append(reason.strip())
        for descendant in child.get("children", []): walk(descendant)

    walk(node)
    return bool(reasons), next((reason.removeprefix("Unmeasured:").strip() for reason in reasons
                               if reason.startswith("Unmeasured:")), None)


def test_cases(record, activity_timings=None):
    """Each test case in a bundle's test tree (bundle_record), as {test, outcome, seconds}. outcome is passed,
    failed, skipped, expected failure or unmeasured, the last with its reason: a skip that says it could not
    measure, or a result this does not know. seconds is case_seconds, so a parameterized test's is the sum of
    its arguments', or None when the bundle gives none. The record keeps every issue message the tree gives,
    separately from the case's outcome and count, and keeps Xcode's exact identifier URL when present.
    An optional activity reader gets the case's identifier and supplies its selected timings."""
    found = []
    def skip_reason(node):
        if node.get("nodeType") == "Skip Message" and UNMEASURED_SKIP in node.get("name", ""):
            return node["name"].split(UNMEASURED_SKIP, 1)[1].strip()
        return next(filter(None, map(skip_reason, node.get("children", []))), None)
    def walk(node, path):
        name = node.get("name", "")
        if node.get("nodeType") != "Test Case":
            for child in node.get("children", []): walk(child, path if node.get("nodeType") == "Test Plan" else [*path, name])
            return
        try: seconds = case_seconds(node) if timed(node) else None
        except (TypeError, ValueError): seconds = None
        case = {"test": node.get("nodeIdentifier") or "/".join([*path, name]),
                "outcome": OUTCOMES.get(node.get("result"), "unmeasured"), "seconds": seconds}
        identifier_url = node.get("nodeIdentifierURL")
        if isinstance(identifier_url, str) and identifier_url:
            case["identifierURL"] = identifier_url
        canceled, reason = case_cancellations(node)
        if canceled: case["outcome"] = "skipped"
        if case["outcome"] == "skipped": reason = skip_reason(node) or reason
        if reason is not None: case["outcome"] = "unmeasured"
        if case["outcome"] == "unmeasured": case["reason"] = reason or f"the bundle gives its result as {node.get('result')!r}"
        if issues := list(issue_messages(node)):
            case["issues"] = issues
        if activity_timings is not None:
            case["activities"] = activity_timings(case.get("identifierURL", case["test"]))
        found.append(case)
    for node in record[1].get("testNodes", []): walk(node, [])
    return found


RUNNER_PREPARATION_TIMEOUT = "The test runner timed out while preparing to run tests."
# The same startup timer ends a run with this one when the runner makes no progress (vocaro/queuekeeper#501).
RUNNER_CONNECTION_HUNG = "The test runner hung before establishing connection."
RUNNER_NEVER_READY = (RUNNER_PREPARATION_TIMEOUT, RUNNER_CONNECTION_HUNG)
# XCTest names the process that hosts the tests: xctest for a package, the app for an app-hosted bundle
# (vocaro/queuekeeper#553). Only the exact runner-preparation text and the single synthetic failure make it count.
RUNNER_ERROR = re.compile(r"[^()\n]+ \([0-9]+\) encountered an error")
TEST_ACTIVITY = re.compile(r"^(?:Test [Cc]ase |\S+ Test (?!run\b))", re.M)


def runner_preparation_timed_out(record, console):
    return runner_never_ready(record, console) is not None


def runner_never_ready(record, console):
    """The message when the bundle records only XCTest's synthetic startup failure (vocaro/queuekeeper#325,
    #501), else None."""
    if record is None:
        return None
    summary, tree = record
    counts = ("totalTestCount", "passedTests", "failedTests", "expectedFailures", "skippedTests")
    if summary.get("result") != "Failed" or tuple(summary.get(key) for key in counts) != (1, 0, 1, 0, 0):
        return None
    failures = summary.get("testFailures")
    if not isinstance(failures, list) or len(failures) != 1 or not isinstance(failures[0], dict):
        return None
    failure = failures[0]
    name = failure.get("testName")
    target = failure.get("targetName")
    if (failure.get("failureText") not in RUNNER_NEVER_READY or not target or
            not isinstance(name, str) or not RUNNER_ERROR.fullmatch(name) or
            failure.get("testIdentifierString") != name):
        return None

    def cases(node, path):
        kind = node.get("nodeType")
        if kind == "Test Case":
            yield path, node.get("name"), node.get("result")
        if kind in ("Unit test bundle", "UI test bundle", "Test Suite"):
            path = (*path, node.get("name"))
        for child in node.get("children", []):
            yield from cases(child, path)

    nodes = tree.get("testNodes", [])
    if [case for node in nodes for case in cases(node, ())] != [((target, "System Failures"), name, "Failed")]:
        return None
    if any(issue.get("expected") or issue["message"] != failure["failureText"]
           for node in nodes for issue in issue_messages(node)):
        return None
    # A partial run may leave named test activity only in the console.
    if (TEST_ACTIVITY.search(console) or lane_report.XCTEST_ISSUE.search(console)
            or lane_results.executed_tests(console) or lane_results.skipped_tests(console)):
        return None
    return failure["failureText"]


# What Xcode 27.2's result bundle gives as the failure of a test that was running when its xcodebuild was stopped.
TESTING_CANCELED = "Testing was canceled"
STOPPED_TEST = "the run was stopped before this test ended"


def cut_off(cases):
    """The names of these test cases that only a stop of their run made failures, each now unmeasured: the bundle gives
    them no message but TESTING_CANCELED. One with a failure of its own before the stop stays failed."""
    stopped = []
    for case in cases:
        messages = [issue["message"] for issue in case.get("issues", ()) if not issue.get("expected")]
        if case["outcome"] == "failed" and messages and all(message == TESTING_CANCELED for message in messages):
            case.update(outcome="unmeasured", reason=STOPPED_TEST)
            stopped.append(case["test"])
    return stopped


TESTMANAGERD_DISCONNECT = "Lost connection to testmanagerd"
TESTMANAGERD_CRASH = "the simulator's testmanagerd crashed during testing"
DIAGNOSTIC_EVENT = re.compile(r"^(\d\d):(\d\d):(\d\d\.\d+) ([^\s\[]+)\[(\d+):\d+\] (.*)$")


def recent_diagnostic_events(path, finish):
    """Events in the final minute of this result's local clock, including runs crossing midnight."""
    with path.open(errors="replace") as log:
        for line in log:
            if match := DIAGNOSTIC_EVENT.match(line):
                hour, minute, second, process, pid, message = match.groups()
                age = (finish - (int(hour) * 3600 + int(minute) * 60 + float(second))) % 86400
                if age <= 60:
                    yield age, process, pid, message


def daemon_crashed(bundle, udid, finish_time):
    """Corroborate a disconnect in this bundle's diagnostics, on its destination.

    Xcode puts the daemon-control log under the simulator's ID, and the runner and
    crash records in a session log in the same action folder (historical issue 6).
    Check the sequence near the failed result and match the xcodebuild PID across
    both logs. Normal XCTest diagnostics include these logs without a sysdiagnose.
    """
    try:
        local = time.localtime(finish_time)
        finish = local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec + finish_time % 1
        with tempfile.TemporaryDirectory(prefix="qk-xctest-") as directory:
            output = Path(directory) / "diagnostics"
            subprocess.run(["xcrun", "xcresulttool", "export", "diagnostics", "--path", str(bundle),
                            "--output-path", str(output)], capture_output=True, timeout=30, check=True)
            for control in output.glob("*/*/testmanagerd.log"):
                if not control.parent.name.lower().endswith("_" + udid.lower()):
                    continue
                losses = [(age, pid) for age, process, pid, message in recent_diagnostic_events(control, finish)
                          if process == "xcodebuild" and message.startswith("<XCTDaemonControlSession:")
                          and message.endswith("lost connection to daemon")]
                if not losses:
                    continue
                operations = []
                for session in control.parent.parent.rglob("Session-*.log"):
                    interrupted = None
                    crashes = {}
                    for age, process, pid, message in recent_diagnostic_events(session, finish):
                        if process != "xcodebuild" and message.startswith("Connection to testmanagerd interrupted,"):
                            interrupted = age
                        elif process == "xcodebuild" and message.startswith("Handling Crash: testmanagerd at "):
                            if interrupted is not None and any(other == pid and interrupted >= lost >= age
                                                               for lost, other in losses):
                                crashes[pid] = age
                        elif process == "xcodebuild" and message.startswith("Test operation failure:"):
                            crash = crashes.pop(pid, None)
                            operations.append((age, crash is not None and crash >= age and
                                               f'"{TESTMANAGERD_DISCONNECT}"' in message))
                if operations and min(operations)[1]:
                    return True
    except (OSError, OverflowError, TypeError, ValueError, subprocess.SubprocessError):
        pass
    return False


def daemon_interruption(bundle, udid, record, failed, console):
    """The result's test cases with transport failures changed to unmeasured, or None."""
    summary = record[0]
    destinations = summary.get("devicesAndConfigurations", [])
    if not destinations or any(item.get("device", {}).get("deviceId", "").lower() != udid.lower()
                               for item in destinations):
        return None
    failures = summary.get("testFailures", [])
    if not isinstance(failures, list) or len(failures) != failed or any(
            not isinstance(issue, dict) or issue.get("failureText") != TESTMANAGERD_DISCONNECT for issue in failures):
        return None
    # The tree or console can carry an assertion that the summary omits.
    cases = test_cases(record)
    interrupted = [case for case in cases if case["outcome"] == "failed"]
    if len(interrupted) != failed or lane_report.SWIFT_TESTING_ISSUE.search(console):
        return None
    if any(line[match.end():].strip() != TESTMANAGERD_DISCONNECT for line in console.splitlines()
           if (match := lane_report.XCTEST_ISSUE.match(line))):
        return None
    for case in interrupted:
        messages = [issue["message"] for issue in case.get("issues", []) if not issue.get("expected")]
        if not messages or any(message != TESTMANAGERD_DISCONNECT for message in messages):
            return None
    if not daemon_crashed(bundle, udid, summary.get("finishTime")):
        return None
    for case in interrupted:
        case.update(outcome="unmeasured", reason=TESTMANAGERD_CRASH)
    return cases, [case["test"] for case in interrupted]


def result_lines(text):
    """Keep result lines and Swift Testing's issue comments, which can span several lines."""
    in_issue = False
    for line in text.splitlines():
        if in_issue and line.startswith(("↳ ", "  ")):
            yield line
            continue
        in_issue = bool(SWIFT_ISSUE.match(line))
        if RESULT_LINE.match(line) and not STARTED_LINE.search(line):
            yield line


def place_of(issue):
    """(file, line) a test's issue gives, or None."""
    location = issue.get("sourceLocation")
    if not isinstance(location, dict): return None
    file, line = location.get("filePath"), location.get("lineNumber")
    return (file, line) if isinstance(file, str) and file and type(line) is int else None


def failed_cases(cases, text):
    """The failed tests of a run as its part's record names them: the bundle's, or else the console's."""
    found = []
    for case in cases or ():
        if case["outcome"] != "failed": continue
        place = next(filter(None, (place_of(issue) for issue in case.get("issues", ()) if not issue.get("expected"))),
                     None)
        found.append((case["test"], f"{place[0]}:{place[1]}" if place else None))
    return tuple({"name": name, **({"location": place} if place else {})}
                 for name, place in found or lane_report.failing(text))


def kept_artifacts(kind, folder):
    """The files kept of a run, as its part's record names them; none outside a lane."""
    if folder is None: return ()
    return tuple({"kind": what, "path": f"{KEPT}/{kind}.{suffix}"} for what, suffix in (("tests", "json"), ("log", "log"))
                 if (folder / f"{kind}.{suffix}").is_file())


def keep_failures(kind, results, tests, text):
    """Write failure evidence the lane summary can read even when the parent log has only shard totals."""
    failed = []
    lines = []
    for case in tests or ():
        if case["outcome"] != "failed": continue
        failures = []
        lines.append(case["test"])
        for issue in case.get("issues", ()):
            if issue.get("expected"): continue
            failure = {"message": issue["message"]}
            where = ""
            if place := place_of(issue):
                file, line = place
                failure.update(file=file, line=line)
                where = f"{file}:{line}: "
            failures.append(failure)
            lines.extend(f"  {part}" for part in (where + issue["message"]).splitlines())
        evidence = {"test": case["test"], "failures": failures}
        if "identifierURL" in case:
            evidence["identifierURL"] = case["identifierURL"]
        failed.append(evidence)
    if not failed:
        for name, place in lane_report.failing(text):
            lines.append(name + (f" at {place}" if place else ""))
            failures = []
            if place:
                file, line = place.rsplit(":", 1)
                failures.append({"file": file, "line": int(line)})
            failed.append({"test": name, "failures": failures})
    if not failed: return
    folder = results / "failures" / KEPT / kind
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "failures.txt").write_text("\n".join(lines) + "\n")
    (folder / "failures.json").write_text(json.dumps({"failedTests": failed}, indent=1) + "\n")


def keep_unfinished(kind, results, tests):
    """Name the tests a stop cut off, for the lane summary's `not finished` lines (lane_report.unfinished)."""
    folder = results / "unfinished" / KEPT / kind
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "unfinished.json").write_text(json.dumps({"unfinishedTests": tests}, indent=1) + "\n")


def keep_transcript(kind, transcript):
    """Copy a --voiceover member's transcript beside its other kept results, which come back from another Mac and are
    kept by commit, while the logs folder stays there and the next run overwrites it (vocaro/queuekeeper#547).
    Return the copy's path in results/, or None outside a lane or when nothing was copied."""
    results = os.environ.get(RESULTS_VARIABLE)
    if not results: return None
    name = Path(KEPT) / f"{kind}.transcript.txt"
    try:
        (Path(results) / KEPT).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(transcript, Path(results) / name)
    except (OSError, TypeError) as error:
        print(f"queuekeeper simulator-tests: {kind}'s transcript was not kept in {results}: {error}", file=sys.stderr, flush=True)
        return None
    return Path("results") / name


def kept(kind, log, record, status, seconds, results=None, unread=None, by="qk simulator-tests", *,
         cases=None, console_failures=True, own=()):
    """Keep what a reader cites of one test run in its lane's results/, KEPT/KIND.log and KIND.json, and
    return that folder, or None outside a lane (no RESULTS_VARIABLE): the log's lines that give each test's
    and suite's outcome and seconds, including Swift Testing issue comments (result_lines), and the result
    bundle's summary, with each class's or suite's seconds and each test's outcome, seconds and issues. record is
    the bundle's (bundle_record), None when it could not be read, and then bundleUnread says why, as unread
    when given, as it does for a bundle with no test case; a log that is missing keeps no lines, and its JSON
    says so. status is None for a run that was stopped, at its limit or by a signal, and then a test only the stop
    ended is unmeasured, not failed (cut_off). by names the command that kept it.
    own is the device's own test arguments (--device-test-arg), recorded as deviceTestArguments when it has any.
    A caller can supply cases already read, including any selected activity timings. With console_failures off,
    only the test cases supply failures, as when a daemon crash has already reclassified them."""
    results = results if results is not None else os.environ.get(RESULTS_VARIABLE)
    if not results: return None
    folder = Path(results) / KEPT
    tests = test_cases(record) if record is not None and cases is None else cases
    unfinished = cut_off(tests) if status is None and tests else []
    timings = None
    if record is not None:
        timings = suite_seconds(None, record) if tests else {}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        text = log.read_text(errors="replace") if log.is_file() else None
        lines = None
        if text is not None:
            lines = list(result_lines(text))
            (folder / f"{kind}.log").write_text("".join(f"{line}\n" for line in lines))
        write_kept(folder, kind, by, status, seconds, log=log.name if lines is not None else None,
                   resultLines=None if lines is None else len(lines),
                   summary=record[0] if record is not None else None, suiteSeconds=timings, tests=tests,
                   bundleUnread=unread or (UNREAD if tests is None else None if tests else NO_CASES),
                   **({"deviceTestArguments": list(own)} if own else {}))
        if unfinished: keep_unfinished(kind, Path(results), unfinished)
        if status != 0: keep_failures(kind, Path(results), tests, (text or "") if console_failures else "")
    except OSError as error:
        print(f"queuekeeper simulator-tests: {kind}'s results were not kept in {folder}: {error}", file=sys.stderr, flush=True)
        return None
    return folder


def isolated_outcome(record, selector, status):
    """The exact measured outcome from this invocation's bundle, if it selected one plain method."""
    expected = {0: ("Passed", "passed"), 65: ("Failed", "failed")}.get(status)
    if record is None or expected is None: return None
    summary, tree = record
    if (summary.get("totalTestCount"), summary.get("skippedTests"), summary.get("result")) != (1, 0, expected[0]):
        return None
    cases = test_cases(record)
    if len(cases) != 1 or cases[0]["outcome"] != expected[1]: return None
    case = cases[0]
    identity = case.get("identifierURL")
    if not identity: return None
    # Xcode's display ID can omit the target. Its URL must also agree with every selector component.
    target, suite, method = selector.split("/")
    if case["test"] not in (f"{suite}/{method}", selector): return None
    try: address = urlsplit(identity)
    except ValueError: return None
    path = [unquote(part) for part in address.path.split("/")]
    if (address.scheme, address.netloc, address.query, address.fragment) != ("test", "com.apple.xcode", "", ""):
        return None
    if (len(path) != 5 or path[:1] != [""] or not path[1] or path[2:4] != [target, suite]
            or path[4] not in (method, method.removesuffix("()"))):
        return None

    def has_case_variants(nodes, in_case=False):
        for node in nodes:
            kind = node.get("nodeType")
            if in_case and kind in ("Arguments", "Test Case", "Test Case Run"): return True
            if has_case_variants(node.get("children", []), in_case or kind == "Test Case"): return True
        return False

    if has_case_variants(tree.get("testNodes", [])): return None
    return {"identifierURL": identity, "outcome": expected[1]}


class Run(RunBase):
    tail = TAIL
    producer = "qk simulator-tests"

    def __init__(self, args):
        super().__init__(args.logs.resolve())
        self.args = args
        self.shards = {}
        # Each part's device type, by label, where the label is not the type itself; and each selection's Listing.
        self.kinds, self.listings, self.listings_lock = {}, {}, threading.Lock()
        # A shard can boot and list during later takes, but a failed take must leave every shard untested.
        self.takes_done, self.take_failed = threading.Event(), threading.Event()
        self.release_unconfirmed = False
        # The members this run holds that no release has begun, and the lock that guards them.
        self.holding, self.holding_lock = [], threading.Lock()
        # Each test run's own, for a series: what finished it, its seconds (RunBase.details, durations), its test
        # counts and its loads.
        self.tallies, self.loads = {}, {}
        # AXVerify's runner module, loaded for a --voiceover run before any member is taken (main).
        self.runner = None
        self.isolated = {}
        self.isolated_selector = None
        self.recorded = {}

    def passed(self, label):
        """The test arguments of a device, shard or series run, by its label."""
        return tests_of(self.args, self.kinds.get(label, label))

    def own(self, label):
        """The arguments that only its device type has."""
        return (getattr(self.args, "own", None) or {}).get(self.kinds.get(label, label), ())

    def listing_of(self, label):
        """The Listing of the selection that a part's device type has, which other types can share."""
        passed, kind = self.passed(label), self.kinds.get(label, label)
        with self.listings_lock:
            if tuple(passed) not in self.listings:
                kinds = [each for each in getattr(self.args, "device", [kind]) if tests_of(self.args, each) == passed]
                self.listings[tuple(passed)] = Listing(kinds, passed, f"-{kind}" if passed != self.args.passed else "")
            return self.listings[tuple(passed)]

    def say_selections(self):
        """Say which devices have arguments of their own: how many, since a list can be long. Each one's kept record
        names them all."""
        for kind, own in self.args.own.items():
            if kind in self.args.left_out:
                self.say(f"SELECTION {kind}: its own test arguments leave out {', '.join(self.args.only)}, so it runs none of it")
                continue
            only = sum(word.startswith("-only-testing:") for word in own)
            self.say(f"SELECTION {kind}: {only} -only-testing and {len(own) - only} -skip-testing arguments of its own, "
                     + ("in place of the shared -only-testing arguments and beside the shared -skip-testing ones"
                        if only else "beside the shared test arguments"))

    def say_ran(self, kinds):
        """Say what each device ran, when their selections differ. Not in words a lane counts: each device's own line,
        and its record, is counted already."""
        for kind in kinds if self.args.own else ():
            tested = self.tested.get(kind)
            counts = tested.counts if tested is not None else None
            said = "no test counts" if counts is None else ", ".join(f"{counts[name]} {name}" for name in SERIES_OUTCOMES)
            self.say(f"RAN {kind}, by {'its own' if kind in self.args.own else 'the shared'} selection: {said}")

    def shut_down_together(self, pool):
        """Ask every member this run holds to shut down at once, before any is released one by one. A stopped run is
        SIGKILLed processes.KILL_AFTER seconds after its SIGTERM, and releasing in turn made that deadline
        the sum of the members' shutdowns, which left the later ones Booted and reserved (vocaro/queuekeeper#513).
        Each release still confirms its own member is Shutdown; a shutdown that fails here is left to it."""
        with self.holding_lock:
            pending, self.holding = list(self.holding), []
        if len(pending) < 2: return
        def shut_down(lease):
            try: pool.run("shutdown", lease.udid, timeout=300)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.say(f"{lease.key} ({lease.udid}): shutdown did not finish: {error}; its release tries again")
        with ThreadPoolExecutor(max_workers=len(pending)) as shutdowns:
            list(shutdowns.map(shut_down, pending))

    def boot(self, kind, device, vot=None):
        """None once the device has booted; otherwise its outcome is already reported. vot, a
        voiceover_log.Stream, starts as soon as the boot has ended, before anything else is done on the member."""
        log = self.logs / f"{kind}-boot.log"
        self.say(f"BOOT {kind} ({device.udid}), boot limit {BOOT_COMMAND}s, "
                 f"bootstatus limit {self.args.boot_timeout}s; log: {log}")
        # Spotlight starts after the boot has ended, so the watch over it goes on beside the tests, says on a line
        # of its own what it did, and ends with the member's lease (Pool.release).
        device.spotlight = spotlight.Lift(device.udid, lambda words: self.say(f"SPOTLIGHT {kind}: {words}")).start()
        started = step = time.monotonic()
        command, limit = "simctl boot", BOOT_COMMAND
        # What a failed boot's report says after its command: its seconds and the device's state just after it.
        def after():
            return (f"after {time.monotonic() - step:.1f}s, leaving the device "
                    f"{simulator_pool.observed_state(simulator_pool.simctl, device.udid)}")
        try:
            with log.open("w") as stream:
                status = processes.supervise(["xcrun", "simctl", "boot", device.udid], cwd=Path.cwd(),
                                             stdout=stream, timeout=limit)
                if status == 0:
                    command, limit, step = "simctl bootstatus -b", self.args.boot_timeout, time.monotonic()
                    status = processes.supervise(["xcrun", "simctl", "bootstatus", device.udid, "-b"], cwd=Path.cwd(),
                                                 stdout=stream, timeout=limit)
        except processes.TimedOut:
            # A boot still going at its limit says nothing about the tests. A first boot can stall
            # in data migration while other simulators boot.
            device.spotlight.stop()
            self.finish(kind, lane_results.UNMEASURED,
                        f"the boot exceeded its limit of {limit}s in `{command}` {after()}, so no test ran", log)
            return False
        if status != 0:
            device.spotlight.stop()
            self.finish(kind, 1, f"the boot failed with status {status} in `{command}` {after()} "
                                 f"(its limit {limit}s)", log)
            return False
        device.spotlight.booted()
        self.say(f"BOOTED {kind} ({device.udid}) in {elapsed(started)}s")
        if vot is not None:
            try: vot.start()
            except OSError as error:
                # The run was asked for VoiceOver's own record of what it said, and would have none.
                self.finish(kind, 1, f"VoiceOver's log could not be streamed ({error}), so no test ran", log)
                return False
            self.say(f"VOICEOVER LOG {kind}: streaming into {vot.path}")
        why = simulator_pool.set_app_accessibility(simulator_pool.simctl, device.udid, self.args.app_accessibility,
                                                   kept=device.kept,
                                                   say=lambda words: self.say(f"APP ACCESSIBILITY {kind}: {words}"))
        if why is not None and self.args.app_accessibility:
            # Its hosted tests would read no system views, and a golden of them fails its precondition. No test ran,
            # so it says nothing of the commit under test.
            self.finish(kind, lane_results.UNMEASURED,
                        f"its app accessibility could not be switched on, so no test ran: {why}", log)
            return False
        if why is not None:
            self.say(f"APP ACCESSIBILITY {kind}: an earlier holder's setting could not be removed: {why}")
        elif self.args.app_accessibility:
            self.say(f"APP ACCESSIBILITY {kind}: on ({simulator_pool.APP_ACCESSIBILITY_DOMAIN} "
                     f"{simulator_pool.APP_ACCESSIBILITY_KEY} reads 1)")
        return True

    def captured(self, kind, device, command, log, bundle, environment):
        """With --voiceover, the selected tests run under AXVerify's runner in place of processes.run: it switches
        the member's sound cues off and holds its volume at 0 before the probe, watches the volume while the probe
        runs, switches off a VoiceOver the probe left on and classifies the run. Returns (status, Capture), the
        status being what the rest of the test's reading takes for xcodebuild's own: 0 for a valid capture or a
        host-imposed wait, 1 for a failure. A probe that never started fails the member, and None is returned. A
        run stopped at its deadline raises processes.TimedOut, and one canceled by a stop signal raises
        processes.Interrupted, once the member's state is as the runner left it. The probe's VOICEOVER_ lines are
        said after its result, so that a run whose result is its output carries the transcript."""
        found = voiceover_capture.watched(
            self.runner, device.udid, command, self.logs, deadline=self.args.test_timeout, kind=kind,
            tests=voiceover_capture.selected(self.passed(kind)), environment=environment,
            header=[f"DEVICE {kind} ({device.udid})"], bundle=bundle)
        capture = found.capture
        if capture.started:
            lines = voiceover_capture.phrases(log.read_text(errors="replace") if log.exists() else "")
            self.say(*(f"{kind} {line}" for line in lines),
                     f"VOICEOVER {kind}: {len(lines)} lines; {voiceover_capture.summary(capture)}")
        self.say(f"  Transcript: {capture.transcript}")
        copied = keep_transcript(kind, capture.transcript)
        if copied: self.say(f"  Transcript copy, which comes back from another Mac: {copied}")
        if capture.outcome == "canceled":
            kept(kind, log, self.read_bundle(bundle), None, None, own=self.own(kind))
            raise processes.Interrupted(found.stopped or signal.SIGTERM, "while the VoiceOver capture ran its probe")
        if not capture.started:
            self.finish(kind, 1, "; ".join(capture.reasons), log)
            return None, capture
        if capture.status == voiceover_capture.STATUS_DEADLINE:
            raise processes.TimedOut("the probe reached its deadline")
        return (0 if capture.outcome in ("captured", "unmeasured") else 1), capture

    def build(self, destination):
        """The .xctestrun the build wrote, or None after reporting why there is none."""
        args, log = self.args, self.logs / "build.log"
        location = (["-project", args.xcode_project] if args.xcode_project else
                    ["-workspace", args.workspace] if args.workspace else [])
        command = ["xcodebuild", *args.xcodebuild_arg, "build-for-testing", "-scheme", args.scheme, *location,
                   "-destination", destination, "-derivedDataPath", str(args.derived_data), "-jobs", str(args.build_jobs),
                   "CODE_SIGNING_ALLOWED=NO", *args.setting]
        if getattr(args, "record_map", None):
            command.extend(["-enableCodeCoverage", "YES"])
        if args.xcodegen is not None:
            generated = self.logs / "xcodegen.log"
            self.say(f"GENERATE {args.xcode_project} from {args.xcodegen}; log: {generated}")
            try:
                status = processes.run(["xcodegen", "generate", "--quiet", "--spec", str(args.xcodegen)],
                                       cwd=Path.cwd(), log_path=generated, timeout=300)
            except processes.TimedOut:
                status = "a timeout after 300 s"
            if status != 0:
                self.say(f"FAIL build: xcodegen ended with status {status}; log: {generated}",
                         *("    " + line for line in generated.read_text(errors="replace").splitlines()[-TAIL:]))
                return None
        self.say(f"BUILD {args.scheme} for {destination}; log: {log}")
        started = time.time()
        status = processes.run(command, cwd=Path.cwd(), log_path=log)
        stale = self.logs / "build-stale-modules.log"
        stale.unlink(missing_ok=True)
        text = log.read_text(errors="replace")
        # Under qk run, the xcodebuild wrapper has removed the stale modules and rebuilt once already (#267).
        if status != 0 and STALE_MODULE in text and STALE_NOTICE not in text:
            # Reused derived data can outlive a dependency change, and only the modules are out of date.
            # One rebuild, not a loop: a second occurrence is a failure the cache does not explain.
            log.replace(stale)
            modules = args.derived_data / EXPLICIT_MODULES
            removed = modules.exists()
            if removed: shutil.rmtree(modules)
            self.say(f"STALE MODULES: the build failed with \"{STALE_MODULE}\"; "
                     f"{'removed' if removed else 'found no'} {modules}, rebuilding once; first log: {stale}")
            started = time.time()
            status = processes.run(command, cwd=Path.cwd(), log_path=log)
            self.say(f"STALE MODULES: the rebuild ended with status {status}" +
                     (f", the same error again, so it is not rebuilt again" if status != 0 and STALE_MODULE in
                      log.read_text(errors="replace") else ""))
        products = args.derived_data / "Build/Products"
        written = sorted((path for path in products.glob(f"{args.scheme}_*.xctestrun")
                          if path.stat().st_mtime >= started - 1), key=lambda path: path.stat().st_mtime)
        if status != 0 or not written:
            reason = f"status {status}" if status != 0 else f"it wrote no {args.scheme}_*.xctestrun in {products}"
            self.say(f"FAIL build: {reason}; log: {log}",
                     *("    " + line for line in log.read_text(errors="replace").splitlines()[-TAIL:]))
            return None
        self.say(f"BUILT {written[-1]} in {round(time.time() - started)}s")
        return written[-1]

    def test(self, kind, device, xctestrun, selection=None, record_unit=None):
        args, log = self.args, self.logs / f"{kind}.log"
        bundle = self.logs / f"{kind}.xcresult"
        # xcodebuild refuses a result bundle path that exists; each run's bundle is new.
        if bundle.exists(): shutil.rmtree(bundle)
        # Without a derived data folder of its own, test-without-building writes logs, test results and
        # coverage data to a new folder under ~/Library/Developer/Xcode/DerivedData on every run, which
        # records no workspace and nothing removes: 1850 of them, 15 GiB, on 2026-11-04
        # (historical issue 158). The result bundle keeps what the run reports; this folder goes.
        scratch = self.logs / f"{kind}.derived"
        shutil.rmtree(scratch, ignore_errors=True)
        self.loads[kind] = {"start": resources.one_minute_load(), "end": None}
        try:
            result = self.run_test(kind, device, xctestrun, log, bundle, scratch, selection)
            if record_unit is not None and result:
                status, executed, skipped, unmeasured, detail = result
                if status == 1 and not executed and skipped and not unmeasured and detail == f"{kind} ran no tests":
                    # A class may skip every test in an otherwise passing device run.
                    result = (0, 0, skipped, [], None)
                    self.recorded[record_unit] = {"functions": [], "opaque": True}
                elif status == 0:
                    self.recorded[record_unit] = recording.read(bundle, scratch,
                                                                map_recorder.toplevel(str(Path.cwd())), self.say)
            return result
        finally:
            self.loads[kind]["end"] = resources.one_minute_load()
            shutil.rmtree(scratch, ignore_errors=True)

    def read_bundle(self, bundle, shard=None):
        if shard is None: return bundle_record(bundle)
        started = time.monotonic()
        record = bundle_record(bundle)
        self.say(f"TIMING {shard} result bundle read {time.monotonic() - started:.1f}s")
        return record

    def run_test(self, kind, device, xctestrun, log, bundle, scratch, selection=None):
        """With selection, a shard's -only-testing arguments in place of the run's own selecting ones, and
        (status, executed, skipped, unmeasured lines, detail) returned, not reported."""
        args = self.args
        workers = ["-parallel-testing-enabled", "YES", "-parallel-testing-worker-count", str(args.workers)] \
            if args.workers and not (selection is not None and getattr(args, "record_map", None)) else ["-parallel-testing-enabled", "NO"]
        # The run's -skip-testing arguments stay beside a shard's -only-testing ones, so that a unit above the
        # class level, or a listing that is wrong, still leaves out what the run leaves out (vocaro/queuekeeper#504).
        passed = self.passed(kind)
        if selection is not None:
            passed = [*[a for a in passed if not selecting(a)], *[a for a in passed if a.startswith("-skip-testing")],
                      *selection]
        # A hung test fails by itself, named, and the rest still run, well before the run's own backstop.
        allowance = [] if "-test-timeouts-enabled" in args.passed else \
            ["-test-timeouts-enabled", "YES", "-default-test-execution-time-allowance", str(args.test_allowance)]
        command = ["xcodebuild", "test-without-building", "-xctestrun", str(xctestrun),
                   "-destination", f"platform=iOS Simulator,id={device.udid}", "-destination-timeout", "600",
                   *workers, *allowance, "-collect-test-diagnostics", "never", "-resultBundlePath", str(bundle),
                   "-derivedDataPath", str(scratch), *passed]
        if getattr(args, "record_map", None):
            command.extend(["-enableCodeCoverage", "YES"])
        self.say(f"TEST {kind} ({device.udid}); log: {log}")
        started = time.monotonic()
        shard = kind if selection is not None else None
        cleanup = capture = None
        added = {**forwarded(args.forward_env, os.environ), **system_views(args.app_accessibility, os.environ)}
        try:
            if self.runner is not None:
                status, capture = self.captured(kind, device, command, log, bundle, added)
                if status is None: return
            else:
                status = processes.run(command, cwd=Path.cwd(), log_path=log, timeout=args.test_timeout,
                                       env={**os.environ, **added})
        except processes.TimedOut:
            record = self.read_bundle(bundle, shard)
            cases = test_cases(record) if record is not None else None
            folder = kept(kind, log, record, None, None, cases=cases, own=self.own(kind))
            self.tested[kind] = Tested(counts_of(cases) if cases else None, failed_cases(cases, "") if cases else (),
                                       artifacts=kept_artifacts(kind, folder),
                                       incomplete=f"the tests exceeded {args.test_timeout}s")
            if selection is not None: return lane_results.UNMEASURED, 0, 0, [], f"{kind}'s tests exceeded {args.test_timeout}s"
            return self.finish(kind, lane_results.UNMEASURED, f"the tests exceeded {args.test_timeout}s", log)
        except processes.Unconfirmed as error:
            cleanup = error
            status = 1
        seconds = elapsed(started)
        text = log.read_text(errors="replace") if log.is_file() else ""
        # Tests that skipped ran nothing, so they are reported beside the count, not in it. The result
        # bundle's record counts them; the console, with no bundle to read, is the fallback.
        record = self.read_bundle(bundle, shard)
        never_ready = runner_never_ready(record, text) if status == 65 else None
        if never_ready:
            detail = f"{never_ready} (xcodebuild status {status})"
            folder = kept(kind, log, record, lane_results.UNMEASURED, seconds, unread=never_ready,
                          cases=[], console_failures=False, own=self.own(kind))
            self.tallies[kind] = tally(0, 0, 0, 0, 0)
            self.tested[kind] = Tested(counts_of(()), artifacts=kept_artifacts(kind, folder), incomplete=detail)
            if selection is not None:
                self.say(f"SHARD {kind}: status {status}, ran 0 tests in {seconds}s; log: {log}")
                return lane_results.UNMEASURED, 0, 0, [], f"{kind}: {detail}"
            return self.finish(kind, lane_results.UNMEASURED, f"{detail}, Executed 0 tests", log, seconds)
        recorded = bundle_results(bundle, kind, record)
        if recorded is not None: executed, skipped, from_bundle = recorded.executed, recorded.skipped, recorded.unmeasured
        else: executed, skipped, from_bundle = lane_results.executed_tests(text), lane_results.skipped_tests(text), []
        failed = failed_tests(record, text)
        unknown = cleanup is not None and executed is None and not failed
        console = lane_results.unmeasured_tests(text)
        # The bundle names each skipped XCTest test once, so the console's lines for them would repeat it.
        if recorded is not None: console = [line for line in console if "Test skipped - Unmeasured:" not in line]
        unmeasured = [*console, *from_bundle]
        if capture is not None and capture.status == lane_results.UNMEASURED and not unmeasured:
            # The runner's host-imposed wait, when the bundle and the console show no skip to read it from.
            # The line's own words say Unmeasured, with which its skip reason begins.
            unmeasured = [f"{kind}: -[{test}] : {UNMEASURED_SKIP} {reason.removeprefix('Unmeasured:').strip()}"
                          for test, reason in
                          voiceover_capture.host_waits(capture, voiceover_capture.selected(self.passed(kind)))]
        cases, interruption = None, None
        # Parallel XCTest workers use clones, so their destination is not one simulator.
        if (cleanup is None and status and failed and recorded is not None and executed >= failed and not args.workers
                and not (capture is not None and voiceover_capture.heard(capture))):
            interruption = daemon_interruption(bundle, device.udid, record, failed, text)
        uncounted = executed is None
        executed = max(executed or 0, failed)
        kept_status = None if cleanup is not None else status
        if interruption:
            cases, tests = interruption
            executed, skipped, failed = executed - failed, skipped + failed, 0
            kept_status = lane_results.UNMEASURED
            unmeasured.extend(f"{kind}: -[{test}] : {UNMEASURED_SKIP} {TESTMANAGERD_CRASH}" for test in tests)
        if cases is None and record is not None: cases = test_cases(record)
        folder = kept(kind, log, record, kept_status, seconds, cases=cases, console_failures=interruption is None,
                      own=self.own(kind))
        if self.isolated_selector and not unmeasured:
            self.isolated[kind] = isolated_outcome(record, self.isolated_selector, kept_status)
        # The failed tests are counted in this line, which is all a lane reads of the device's run: the device's own
        # lines that name them are in its log alone (vocaro/queuekeeper#81).
        counted = f"Executed {executed} tests" + (f", {skipped} skipped" if skipped else "") + \
            (f", {failed} failed" if failed else "")
        self.tallies[kind] = tally(0 if interruption else status, executed, skipped, len(unmeasured), failed)
        # A run whose cleanup was not confirmed keeps what it read; its status says it failed.
        incomplete = ("cleanup was not confirmed" if cleanup is not None and (unknown or cleanup.timed_out) else
                      "no test counts could be read" if uncounted else
                      f"the tests failed with status {status} and name no failed test"
                      if cleanup is None and status and not failed and not interruption else None)
        self.tested[kind] = Tested(
            None if uncounted else outcomes_of(executed, skipped, len(unmeasured), failed),
            failed_cases(cases, text) if failed else (),
            tuple({"name": case["test"], "reason": case.get("reason")}
                  for case in cases or () if case["outcome"] == "unmeasured"),
            kept_artifacts(kind, folder), incomplete)
        if cleanup is not None:
            detail = "cleanup was not confirmed" + (" and test counts are unavailable" if unknown else "")
            if selection is not None:
                self.shards[kind] = (1, executed, skipped, unmeasured, f"{kind}'s {detail}; log: {log}")
            else:
                self.finish(kind, status, f"{counted}; {detail}", log, seconds)
            raise cleanup
        if selection is not None:
            # A shard running only named methods cannot supply a whole suite's time.
            listing = self.listing_of(kind)
            if not listing.named_methods: self.timed(listing, suite_seconds(bundle, record))
            # Not "Executed N tests", which a lane would count beside the device's own total.
            self.say(f"SHARD {kind}: status {status}, ran {executed} tests" + (f", {skipped} skipped" if skipped else "")
                     + f" in {seconds}s; log: {log}")
            if interruption:
                return lane_results.UNMEASURED, executed, skipped, unmeasured, f"{kind}: {TESTMANAGERD_CRASH}"
            detail = f"{kind} failed with status {status}" if status != 0 else \
                f"{kind} ran no tests" if executed == 0 and selection and not unmeasured else None
            return (1 if detail else 0), executed, skipped, unmeasured, detail
        if interruption:
            self.finish(kind, lane_results.UNMEASURED, f"{TESTMANAGERD_CRASH}, {counted}", log, seconds)
            self.say_part(kind, *unmeasured)
            return
        if status != 0:
            why = f"the tests failed with status {status}, {counted}"
            if capture is not None:
                # What the runner found, which a heard or speaking simulator is among.
                why = ("the simulator was heard or left speaking" if voiceover_capture.heard(capture) else why) \
                    + "; " + "; ".join(capture.reasons)
            return self.finish(kind, 1, why, log, seconds)
        if executed == 0 and not unmeasured:
            # A filter that selects nothing, or only ordinary skips, passes xcodebuild and establishes nothing.
            self.finish(kind, 1, f"no tests ran ({counted})", log, seconds)
            if not skipped and any(METHOD_SELECTOR.fullmatch(argument) for argument in passed):
                self.listed(kind, device, xctestrun)
            return
        # The wrapper's "Executed N tests" is what a lane counts: the device's own totals are in its log.
        self.finish(kind, lane_results.UNMEASURED if unmeasured else 0, counted, log, seconds)
        if unmeasured: self.say_part(kind, *unmeasured)

    def timed(self, listing, seconds):
        """Take the seconds of a shard's units for the next run's packing. A device's own selection can run part of a
        unit that another device runs whole, whose time then stands."""
        partial = listing.found[1] if listing.found and getattr(self.args, "own", None) else ()
        with self.lock:
            for name, found in seconds.items():
                if name in partial: self.seconds.setdefault(name, found)
                else: self.seconds[name] = found

    def listed(self, label, device, xctestrun):
        """The Listing of a part's selection, listed once, on the first member to ask.

        Shards use the listing to assign tests. An ordinary run uses it only to diagnose an empty result.
        The shards start as soon as the listing is written: the xcodebuild that wrote it can outlive it by
        a minute and a half while its leftover programs are stopped (ExampleLibrary, 2026-11-05, 95 s), and is
        waited for at the run's end (listing_done). It has a derived data folder and result bundle of its
        own, removed then, as each test run has."""
        listing = self.listing_of(label)
        with listing.lock:
            if listing.found is not None: return listing
            suffix = listing.suffix
            path, log = self.logs / f"enumerated{suffix}.json", self.logs / f"enumerate{suffix}.log"
            scratch, bundle = self.logs / f"enumerate{suffix}.derived", self.logs / f"enumerate{suffix}.xcresult"
            for stale in (scratch, bundle): shutil.rmtree(stale, ignore_errors=True)
            path.unlink(missing_ok=True)
            command = ["xcodebuild", "test-without-building", "-xctestrun", str(xctestrun),
                       "-destination", f"platform=iOS Simulator,id={device.udid}", "-destination-timeout", "600",
                       "-enumerate-tests", "-test-enumeration-style", "flat", "-test-enumeration-format", "json",
                       "-test-enumeration-output-path", str(path), "-derivedDataPath", str(scratch),
                       "-resultBundlePath", str(bundle), *[a for a in listing.passed if selecting(a)]]
            ended = []
            def enumerate_tests():
                timeout = self.args.test_timeout if self.args.shards else min(self.args.test_timeout, 60)
                try:
                    ended.append(processes.run(command, cwd=Path.cwd(), log_path=log, timeout=timeout,
                                               cancel=self.take_failed))
                except Exception as error: ended.append(error)
                finally:
                    for folder in (scratch, bundle): shutil.rmtree(folder, ignore_errors=True)
            listing.thread = threading.Thread(target=enumerate_tests, daemon=True)
            listing.thread.start()
            while True:
                running = listing.thread.is_alive()
                try:
                    data = json.loads(path.read_text()) if running or ended == [0] else {}
                    enabled, disabled = enumerated(data)
                    break
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    if not running:
                        data, enabled, disabled = {}, [], set()
                        break
                    time.sleep(0.5)
            partial = {unit(test) for test in disabled}
            listing.found = enabled, partial
            if self.args.shards:
                self.say(f"LISTED {len(enabled)} tests to share among {self.args.shards} members of "
                         f"{', '.join(listing.kinds) if getattr(self.args, 'own', None) else 'each device'}; log: {log}")
                if enabled:
                    listing.named_methods = named_tests(listing.passed, enabled)
                    problem = implausible_listing(enabled, self.args.shards, listing.named_methods)
                    listing.problem = problem or listing.history.shortfall(len(enabled))
                    if not listing.problem:
                        listing.shares = packed(enabled, partial, self.read_timings(SHARD_TIMINGS),
                                                self.args.shards, explicit=bool(listing.named_methods))
                        if len(listing.shares) < self.args.shards:
                            self.say(f"LISTED {len(enabled)} tests, as many as the filter names: "
                                     f"sharing them among {len(listing.shares)} of the {self.args.shards} members")
                elif isinstance(data.get("values"), list) and not data.get("errors"):
                    if why := listing.history.shortfall(0):
                        # Nothing can start on this listing. Wait for Xcode to distinguish a successful
                        # empty enumeration from a failed command that left an empty result behind.
                        listing.thread.join()
                        if ended == [0]:
                            listing.problem = why
            if not enabled and not data.get("errors"):
                hints = [f"NO TESTS SELECTED: try the Swift Testing selector {selector}"
                         for selector in selector_corrections(listing.passed, disabled)]
                if hints:
                    self.say(*hints)
            if not self.args.shards:
                # The diagnostic can be displayed while xcodebuild exits, but still owns this destination.
                self.listing_done(listing)
                listing.verified = ended == [0] and not data.get("errors")
                if ended and isinstance(ended[0], (processes.Interrupted, processes.Unconfirmed)):
                    raise ended[0]
            return listing

    def listing_done(self, *listings):
        """Wait for the xcodebuild of each listing, by default every one, which the shards did not wait for, before the
        members go back."""
        threads = [each.thread for each in listings or list(self.listings.values()) if each.thread is not None]
        if threads:
            started = time.monotonic()
            for thread in threads: thread.join()
            if self.args.shards:
                self.say(f"TIMING enumeration final wait {time.monotonic() - started:.1f}s")

    def run_shards(self, kinds, take, builder):
        """Start each reserved member under the usual job limit. Join even a listing started before a later
        take failed, while the caller still holds every member and both folders."""
        built, futures = None, []
        started = time.monotonic()
        try:
            with ThreadPoolExecutor(max_workers=(self.args.jobs or len(kinds)) * self.args.shards) as testers:
                try:
                    for kind, label, number in shards.parts(kinds, shard_count=self.args.shards):
                        self.kinds[label] = kind
                        device = take(kind)
                        if built is None:
                            built = builder.submit(self.build, f"platform=iOS Simulator,id={device.udid}")
                        futures.append(testers.submit(self.shard, label, number, device, built, started))
                except BaseException:
                    self.take_failed.set()
                    raise
                finally:
                    self.takes_done.set()
        finally:
            self.listing_done()
        return built, futures

    def shard(self, label, number, device, built, started):
        """Run one member's share of a sharded device's tests; its outcome goes to self.shards under the shard label."""
        if self.take_failed.is_set(): return
        record = lambda result: self.shards.__setitem__(label, result)
        booting = time.monotonic()
        if not self.boot(label, device):
            return record((self.results.pop(label), 0, 0, [], f"{label} did not boot"))
        ready = time.monotonic()
        xctestrun = built.result()
        if xctestrun is None: return record((1, 0, 0, [], "not tested: the build failed"))
        if self.take_failed.is_set(): return
        listing = time.monotonic()
        found = self.listed(label, device, xctestrun)
        listed = time.monotonic()
        self.takes_done.wait()
        if self.take_failed.is_set(): return
        self.say(f"TIMING {label} boot at {booting - started:.1f}s, ready at {ready - started:.1f}s, "
                 f"waited {listing - ready:.1f}s for build, {listed - listing:.1f}s for listing, "
                 f"{time.monotonic() - listed:.1f}s for remaining reservations")
        if why := found.problem:
            self.say(f"LISTING {label}: {why}; the run is unmeasured, not packed")
            return record((lane_results.UNMEASURED, 0, 0, [], f"{label}: {why}"))
        if not found.found[0]: return record((1, 0, 0, [], "no tests were listed"))
        if number >= len(found.shares):
            self.say(f"SHARD {label}: the filter names no test for it; it runs none")
            return record((0, 0, 0, [], None))
        if not found.shares[number]:
            self.say(f"SHARD {label}: no tests to run; the shard is unmeasured")
            return record((lane_results.UNMEASURED, 0, 0, [], f"{label} had no tests to run"))
        record(self.test(label, device, xctestrun, found.shares[number]))

    def shards_finished(self, kind):
        labels = [label for _, label, _ in shards.parts([kind], shard_count=self.args.shards)]
        results = [self.shards.get(label, (1, 0, 0, [], "no result")) for label in labels]
        executed, skipped = sum(r[1] for r in results), sum(r[2] for r in results)
        failed = sum((self.tallies.get(label) or {}).get("failed", 0) for label in labels)
        unmeasured = [line for r in results for line in r[3]]
        problems = [r[4] for r in results if r[4]]
        counted = f"Executed {executed} tests" + (f", {skipped} skipped" if skipped else "") + \
            (f", {failed} failed" if failed else "") + f" in {self.args.shards} shards"
        status = combined([r[0] for r in results])
        if status == 0 and unmeasured: status = lane_results.UNMEASURED
        self.tested[kind] = together(
            [self.tested[label] for label in labels if label in self.tested],
            next((f"{label} gave no test outcomes" for label, result in zip(labels, results)
                  if result[0] and label not in self.tested), None))
        self.finish(kind, status, counted + (f"; {'; '.join(problems)}" if problems else ""))
        problem = self.listing_of(kind).problem
        if problem and status == lane_results.UNMEASURED:
            # The line a lane's summary quotes as the project's own reason (lane_results.unmeasured_reasons).
            self.say(f"Unmeasured: {problem}")
        if unmeasured: self.say_part(kind, *unmeasured)

    def device(self, kind, device, built):
        # A file of that name is this run's alone: one an earlier run left would pass for this run's.
        path = voiceover_log.path(self.logs, kind)
        path.unlink(missing_ok=True)
        stream = voiceover_log.Stream(device.udid, path, self.args.voiceover_log) \
            if getattr(self.args, "voiceover_log", None) else None
        try:
            if not self.boot(kind, device, stream): return
            xctestrun = built.result()
            if xctestrun is None:
                return self.finish(kind, 1, "not tested: the build failed")
            if getattr(self.args, "record_map", None) and kind == self.args.device[0]:
                self.record_device(kind, device, xctestrun)
            else:
                self.test(kind, device, xctestrun)
        finally:
            if stream is not None: self.stream_ended(kind, stream)

    def record_device(self, kind, device, xctestrun):
        """Run each enumerated class or suite in its own Xcode invocation on the first device."""
        listing = self.listed(kind, device, xctestrun)
        tests, partial = listing.found
        if not listing.verified or not tests or any("/" not in test for test in tests):
            self.say("RECORD: no reliable test listing; running the whole device without a map")
            self.test(kind, device, xctestrun)
            return
        units = {}
        for test in tests:
            units.setdefault(unit(test), []).append(test)
        results = []
        for index, (name, members) in enumerate(sorted(units.items())):
            label = f"{kind}-record-{index:04d}"
            selection = [f"-only-testing:{test}" for test in members] if name in partial else [f"-only-testing:{name}"]
            results.append(self.test(label, device, xctestrun, selection, record_unit=name))
        status = combined([result[0] for result in results])
        executed, skipped = sum(result[1] for result in results), sum(result[2] for result in results)
        unmeasured = [line for result in results for line in result[3]]
        problems = [result[4] for result in results if result[4]]
        if executed + skipped < len(tests):
            self.recorded.clear()
            problems.append("recorded fewer tests than Xcode enumerated")
            if status == 0: status = lane_results.UNMEASURED
        if unmeasured and status == 0: status = lane_results.UNMEASURED
        if not executed and status == 0:
            status = 1
            problems.append("no tests ran")
        failed = sum((self.tallies.get(f"{kind}-record-{index:04d}") or {}).get("failed", 0)
                     for index in range(len(units)))
        detail = f"Executed {executed} tests, {skipped} skipped, {failed} failed in {len(units)} recorded units"
        self.tallies[kind] = tally(status, executed, skipped, len(unmeasured), failed)
        self.tested[kind] = together(self.tested[label] for label in
                                     (f"{kind}-record-{index:04d}" for index in range(len(units)))
                                     if label in self.tested)
        self.finish(kind, status, detail + (f"; {'; '.join(problems)}" if problems else ""))
        if unmeasured: self.say_part(kind, *unmeasured)

    def stream_ended(self, kind, stream):
        """End a member's VoiceOver log however its run ended, before the member goes back, and say what it kept.
        A stream that would not end fails the member: no process the run started is to outlive it."""
        try:
            kept = stream.stop()
        except (RuntimeError, OSError) as error:
            self.say(f"VOICEOVER LOG {kind}: {error}")
            if kind in self.results: self.finish(kind, 1, f"VoiceOver's log stream did not end: {error}")
            return
        if kept is not None: self.say(f"VOICEOVER LOG {kind}: {kept}")


def bundle_json(bundle, what, *options, timeout=300):
    """Read one xcresulttool test-results view, or None when unavailable."""
    try:
        found = subprocess.run(["xcrun", "xcresulttool", "get", "test-results", what, "--path", str(bundle), *options],
                               capture_output=True, text=True, timeout=timeout, check=True)
        return json.loads(found.stdout)
    except (OSError, ValueError, subprocess.SubprocessError): return None


def bundle_record(bundle):
    """(summary, tests) as xcresulttool prints a result bundle's, or None when it cannot read them."""
    summary = bundle_json(bundle, "summary")
    if summary is None: return None
    tests = bundle_json(bundle, "tests")
    return (summary, tests) if tests is not None else None


class BundleResults(NamedTuple):
    """What bundle_results returns. A field added later goes at the end and breaks a caller that unpacks every
    field, so read them by name."""
    executed: int       # tests that ran, skips not counted
    skipped: int        # tests skipped, including a passing Swift Testing test with canceled cases
    unmeasured: list    # the lines that name each unmeasured skip


def bundle_results(bundle, kind, record=None):
    """A BundleResults (executed, skipped, unmeasured lines) as a result bundle records them, or None when xcresulttool
    cannot read it. Once parallel testing is on, xcodebuild's console prints each test's outcome but
    no totals and no skip reason (Xcode 27.2, 2026-10-31), so the bundle is what counts, either way.
    A passing Swift Testing test with canceled cases is counted as one skip even though the bundle
    summary considers it a pass. Unmeasured skips produce the lines lane_results.UNMEASURED_TEST
    reads, naming the device and test. record is the bundle's (bundle_record) when read already."""
    record = record if record is not None else bundle_record(bundle)
    if record is None: return None
    summary, tests = record
    try: total, skipped = int(summary["totalTestCount"]), int(summary["skippedTests"])
    except (KeyError, TypeError, ValueError): return None
    unmeasured = []
    def walk(node, test=None):
        nonlocal skipped
        if node.get("nodeType") == "Test Case":
            test = node.get("nodeIdentifier") or node.get("name")
            canceled, reason = case_cancellations(node)
            if canceled and node.get("result") == "Passed": skipped += 1
            if reason is not None: unmeasured.append(f"{kind}: -[{test}] : {UNMEASURED_SKIP} {reason}")
        if node.get("nodeType") == "Skip Message" and UNMEASURED_SKIP in node.get("name", ""):
            unmeasured.append(f"{kind}: -[{test}] : {node['name'][node['name'].index('Test skipped'):]}")
        for child in node.get("children", []): walk(child, test)
    for node in tests.get("testNodes", []): walk(node)
    return BundleResults(total - skipped, skipped, list(dict.fromkeys(unmeasured)))


# The file in a derived data or logs folder whose flock a run holds from before its build until its last
# test ends.
FOLDER_LOCK = ".eng-simulator-tests.lock"


@contextlib.contextmanager
def folders_held(folders, say):
    """Hold each folder's lock for the run, waiting while another run holds it.

    Simulators test from the build's products in place, and a build can replace a test bundle's embedded
    resource bundle whole, so a build into derived data that another run is testing from can take files
    from under its tests (historical issue 872); a logs folder's files are each run's own. The locks are taken in
    path order, so that two runs never each hold one the other waits for. An flock ends with the process
    that holds it, however it ends; the wait is bounded by the run's own limit."""
    descriptors = []
    try:
        for folder in sorted({Path(folder).resolve() for folder in folders}):
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / FOLDER_LOCK
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
            descriptors.append(descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                holder = path.read_text(errors="replace").strip() or "it has not said which"
                say(f"WAIT: another qk apple simulator-tests run holds {folder} ({holder}); waiting for it to end")
                waited = time.monotonic()
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                say(f"HELD {folder} after waiting {round(time.monotonic() - waited)}s")
            os.ftruncate(descriptor, 0)
            os.pwrite(descriptor, f"PID {os.getpid()} since {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode(), 0)
        yield
    finally:
        for descriptor in descriptors: os.close(descriptor)


@contextlib.contextmanager
def taken(pool, run, kind, runtime, purpose, keep_state=False, erase=False, label=None):
    """A member of the kind for this run, shut down and released however the run ends. label names the run's result,
    a series' run of the kind; by default the kind."""
    lease = pool.take(qualified(DEVICE_TYPE, kind), qualified(RUNTIME, runtime), purpose=purpose,
                      keep_state=keep_state, erase=erase)
    with run.holding_lock: run.holding.append(lease)
    try:
        yield lease
    finally:
        # The first release to start shuts every member down together; its own and the others' shutdowns follow quickly.
        run.shut_down_together(pool)
        status = run.results.get(label or kind)
        released = pool.release(
            lease, outcome=f"queuekeeper simulator-tests: {outcome(status) if status is not None else 'stopped'}",
            report_timing=bool(run.args.shards) and not run.args.build_only)
        if released is False:
            run.release_unconfirmed = True


# What a run's console says of its failures when no result bundle does.
FAILURES = re.compile(r"Executed \d+ tests?, with (?:\d+ tests? skipped and )?(\d+) failures?")
# Each run's record and the series' summary, beside its logs and, under a lane, in results/simulator-tests/.
SERIES_RECORD = "series.json"
# A selector a series can isolate: TARGET/SUITE/METHOD, a Swift Testing method's with its empty parentheses.
ISOLATED_SELECTOR = re.compile(r"[\w.-]+/[\w.-]+/\w+(?:\(\))?")
SERIES_OUTCOMES = ("passed", "failed", "skipped", "unmeasured")


def failed_tests(record, text):
    """The tests a run failed, by its result bundle (bundle_record) or else its console: the largest XCTest count it
    prints and each Swift Testing test it names failed, which no XCTest total counts. A run of Swift Testing tests
    alone still prints an XCTest total, of 0 tests with 0 failures, for its bundle (vocaro/queuekeeper#81)."""
    if record is not None:
        try: return int(record[0]["failedTests"])
        except (KeyError, TypeError, ValueError): pass
    xctest = max((int(found) for found in FAILURES.findall(text)), default=0)
    return max(xctest, len(lane_report.XCTEST_FAILED.findall(text))) + \
        len(set(lane_report.SWIFT_TESTING_FAILED.findall(text)))


def tally(status, executed, skipped, unmeasured, failed):
    """A run's tests by outcome, or None when a failed run's counts name no failure, as a crash's do: then they say
    nothing. Skipped excludes the unmeasured, which are skips of their own; an unmeasured test not among the skips
    came out of the executed count."""
    if status != 0 and failed == 0: return None
    return outcomes_of(executed, skipped, unmeasured, failed)


def outcomes_of(executed, skipped, unmeasured, failed):
    """The counts a part's line states, each test in one outcome."""
    among_skipped = min(unmeasured, skipped)
    return {"passed": max(0, executed - failed - (unmeasured - among_skipped)), "failed": failed,
            "skipped": skipped - among_skipped, "unmeasured": unmeasured}


def run_outcome(status, tests):
    """A run's outcome: unmeasured when it has no status, as a run that did not happen; skipped when every test it
    ran skipped, which still fails the series; never passed without a status of 0."""
    if status == 0: return "passed"
    if status is None or status == lane_results.UNMEASURED: return "unmeasured"
    if tests is not None and tests["skipped"] and not (tests["passed"] or tests["failed"] or tests["unmeasured"]):
        return "skipped"
    return "failed"


def reset_of(lease):
    """How the take left a member: copied from its template, cloned from it new, erased, created new or kept."""
    return ("kept" if lease.kept else "template" if lease.reset else "template clone" if lease.cloned
            else "created" if lease.created else "erased")


def load_words(loads):
    """A run's one-minute load, start and end; unread when the host gave none, so that no number stands in for it."""
    loads = loads or {}
    word = lambda value: f"{value:g}" if value is not None else "unread"
    return f"load {word(loads.get('start'))} at start, {word(loads.get('end'))} at end"


def series_summary(args, kinds, runs):
    """The series' totals over its runs, each run's outcome counted once and each run's tests beside it."""
    outcomes = {name: sum(run["outcome"] == name for run in runs) for name in SERIES_OUTCOMES}
    known = [run["tests"] for run in runs if run["tests"] is not None]
    return {"asked": args.repeat, "devices": kinds, "runsAsked": args.repeat * len(kinds), "reset": asked_reset(args),
            "runs": outcomes, "tests": {name: sum(tests[name] for tests in known) for name in SERIES_OUTCOMES},
            "runsWithoutTestCounts": len(runs) - len(known)}


def asked_reset(args):
    return "erase" if args.erase else "template" if args.template else "keep" if args.keep_state else "the pool's own"


def series_line(summary):
    """The series' summary line, which qk run reads (lane_results.SERIES) and a lane's log keeps."""
    runs, tests = summary["runs"], summary["tests"]
    uncounted = summary["runsWithoutTestCounts"]
    return (f"Repeat series: asked {summary['asked']} repeat{'' if summary['asked'] == 1 else 's'} "
            f"of {', '.join(summary['devices'])} ({summary['runsAsked']} runs); runs: {runs['passed']} passed, "
            f"{runs['failed']} failed, {runs['skipped']} skipped, {runs['unmeasured']} unmeasured; tests: "
            f"{tests['passed']} passed, {tests['failed']} failed, {tests['skipped']} skipped, {tests['unmeasured']} "
            f"unmeasured" + (f"; {uncounted} run{'' if uncounted == 1 else 's'} gave no test counts" if uncounted else ""))


def keep_series(run, record):
    """Write the series' record beside its logs and, under a lane, in its results/, and say where."""
    text = json.dumps(record, indent=1) + "\n"
    folders = [run.logs]
    if os.environ.get(RESULTS_VARIABLE): folders.append(Path(os.environ[RESULTS_VARIABLE]) / KEPT)
    for folder in folders:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / SERIES_RECORD).write_text(text)
            run.say(f"SERIES RECORD {folder / SERIES_RECORD}")
        except OSError as error:
            print(f"queuekeeper simulator-tests: the series record was not kept in {folder}: {error}", file=sys.stderr, flush=True)


def series(run, pool, args, kinds):
    """Run the tests args.repeat times, every device of each round on a member just taken from the pool, the tests
    built once, on the first round's destination. Each run's outcome stands apart, a run that could not take its
    member, or that the series stopped before, counts unmeasured, and a failed build ends the series there. Returns
    the series' status, and reports it however the series ended."""
    if ((len(kinds) == 1 or args.exact) and len(args.only) == 1 and not args.workers and (args.erase or args.template)
            and all(tests_of(args, kind) == [f"-only-testing:{args.only[0]}"] for kind in kinds) and ISOLATED_SELECTOR.fullmatch(args.only[0])):
        run.isolated_selector = args.only[0]
    if args.exact and not run.isolated_selector:
        # No run could show the one test alone, so none could pass or fail it.
        run.say("SERIES: --exact needs one --only TARGET/SUITE/METHOD, --erase or --template, no --workers and no "
                "other test arguments, so no run can show that exact test alone: unmeasured, and nothing ran")
        return lane_results.UNMEASURED
    purpose = f"qk apple simulator-tests {args.scheme}, repeat series"
    plan = {number: list(shards.parts(kinds, repeat=number)) for number in range(1, args.repeat + 1)}
    asked = [(number, kind, label) for number, parts in plan.items() for kind, label, _ in parts]
    run.kinds.update((label, kind) for _, kind, label in asked)
    members, built = {}, None
    # Every run's part, so that a series stopped early leaves those it did not reach unfinished.
    run.begin([label for _, _, label in asked], repeats=args.repeat)
    def take_and_test(number):
        nonlocal built
        with contextlib.ExitStack() as stack:
            leases = []
            for kind, label, _ in plan[number]:
                lease = stack.enter_context(taken(pool, run, kind, args.runtime, purpose, args.keep_state, args.erase, label))
                members[label] = lease
                leases.append((label, lease))
            if built is None: built = builder.submit(run.build, f"platform=iOS Simulator,id={leases[0][1].udid}")
            with ThreadPoolExecutor(max_workers=args.jobs or len(kinds)) as testers:
                futures = []
                for label, lease in leases:
                    how = reset_of(lease)
                    if args.template and how in ("erased", "created") or args.erase and how not in ("erased", "created"):
                        run.finish(label, lane_results.UNMEASURED, f"{asked_reset(args)} was asked for and the member was "
                                   f"{how}, so no test ran")
                    else: futures.append(testers.submit(run.device, label, lease, built))
            errors = [future.exception() for future in futures if future.exception() is not None]
            if errors: raise errors[0]
    def report():
        runs = []
        for number, kind, label in asked:
            lease, status = members.get(label), run.results.get(label)
            if status is None or label not in run.tested:
                run.say_part(label, why=run.details.get(label) or "this run did not happen")
            tests = run.tallies.get(label)
            result = {"run": number, "device": kind, "label": label, "member": lease.key if lease else None,
                      "udid": lease.udid if lease else None, "reset": reset_of(lease) if lease else None,
                      "outcome": run_outcome(status, tests), "status": status, "seconds": run.durations.get(label),
                      "load": run.loads.get(label), "tests": tests,
                      "detail": run.details.get(label) or ("this run did not happen" if status is None else None)}
            measure = run.isolated.get(label) if run.isolated_selector else None
            if args.exact and result["outcome"] != "unmeasured" and not (measure and measure["outcome"] == result["outcome"]):
                # Exit statuses alone cannot show that the selector ran that one test (vocaro/queuekeeper#2).
                result["outcome"], run.results[label] = "unmeasured", lane_results.UNMEASURED
                result["detail"] = "; ".join(filter(None, [result["detail"], f"its result bundle does not show "
                                                           f"{run.isolated_selector} alone, so --exact leaves it unmeasured"]))
            runs.append(result)
            counts = ", ".join(f"{tests[name]} {name}" for name in SERIES_OUTCOMES) if tests is not None else "no test counts"
            where = f"{result['member']} ({result['udid']}), {result['reset']}" if lease else "no member"
            run.say(f"SERIES {kind} run {number} of {args.repeat}: {result['outcome'].upper()} on {where}; {counts}; "
                    f"{load_words(result['load'])}" + (f"; {result['seconds']}s" if result["seconds"] is not None else "")
                    + (f"; {result['detail']}" if result["detail"] else ""))
        summary = series_summary(args, kinds, runs)
        record = {**summary, "host": os.uname().nodename, "scheme": args.scheme, "testArguments": args.passed,
                  **({"deviceTestArguments": args.device_passed} if args.own else {}),
                  "eachRun": runs}
        if run.isolated_selector:
            observations = []
            for result in runs:
                measure = run.isolated.get(result["label"])
                if measure and measure["outcome"] == result["outcome"]:
                    observations.append({"run": result["run"], **({"device": result["device"]} if len(kinds) > 1 else {}),
                                         **measure})
            record["isolatedTest"] = {"selector": run.isolated_selector, "runtime": args.runtime,
                                      "observations": observations}
        keep_series(run, record)
        run.say(series_line(summary))
    try:
        with ThreadPoolExecutor(max_workers=1) as builder:
            for number, parts in plan.items():
                if built is not None and built.done() and built.exception() is None and built.result() is None:
                    run.say(f"SERIES: the build failed, so runs {number} to {args.repeat} did not happen")
                    break
                try: take_and_test(number)
                except (OSError, ValueError, RuntimeError, TimeoutError) as error:
                    for _, label, _ in parts:
                        if label not in run.results:
                            run.results[label] = lane_results.UNMEASURED
                            run.details[label] = f"the run could not start or finish: {error}"
    finally:
        report()
    return combined([run.results.get(label, lane_results.UNMEASURED) for _, _, label in asked])


def main(argv, project=None):
    args = parse(argv)
    name = args.pool or simulator_pool.running(project)
    if args.record_map: args.record_map = args.record_map.resolve()
    if args.directory is not None: os.chdir(args.directory)
    if not name:
        print("queuekeeper simulator-tests: name the simulator pool with --pool, or in queuekeeper.json's simulatorPool",
              file=sys.stderr)
        return 2
    run = Run(args)
    if args.record_map:
        args.record_map.mkdir(parents=True, exist_ok=True)
        (args.record_map / recording.MANIFEST).unlink(missing_ok=True)
    if args.voiceover:
        # Before any member is taken: a run that cannot capture would hold them, boot them and build for nothing.
        try: run.runner = [voiceover_capture.chosen(tests_of(args, kind)) for kind in args.device][0]
        except voiceover_capture.Unavailable as error:
            print(f"queuekeeper simulator-tests: {error}", file=sys.stderr)
            return 2
    run.logs.mkdir(parents=True, exist_ok=True)
    # Names only: a value can be private, and the log travels.
    if args.forward_env:
        names = sorted(forwarded(args.forward_env, os.environ))
        run.say(f"FORWARD {', '.join(args.forward_env)}: {', '.join(names) if names else 'nothing to forward'}")
    kinds = args.device[:1] if args.build_only else args.device
    if args.own and args.build_only:
        run.say("SELECTION: a build runs no tests, so --device-test-arg changes nothing here; the run that tests needs it")
    else: run.say_selections()
    started = time.monotonic()
    pool = simulator_pool.Pool(name, owner=simulator_pool.default_owner() or f"simulator-tests-{uuid.uuid4()}",
                               log=run.say, alone=True)
    try:
        # Hold the folders before taking any device and until any reference has been kept.
        with (
            processes.forwarding_signals(),
            # A stop must not reach the simctl and devicectl commands that switch VoiceOver off and release the members.
            processes.self_stopping() if args.voiceover else contextlib.nullcontext(),
            folders_held([args.derived_data, run.logs], run.say),
            contextlib.ExitStack() as stack,
            ThreadPoolExecutor(max_workers=1) as builder,
        ):
            if args.shards and not args.build_only:
                for kind in kinds:
                    listing = run.listing_of(kind)
                    listing.history = listing.history or ListingHistory(run.logs, args, listing.passed)
            if args.repeat is not None:
                if args.set_aside_shards:
                    run.say(f"SERIES: --shards {args.set_aside_shards} set aside: each run is one test process")
                status = series(run, pool, args, kinds)
                print(f"Simulator tests (wall-clock {elapsed(started)}s), series of "
                      f"{args.repeat}: {outcome(status)}", flush=True)
                return status
            def take(kind):
                purpose = f"qk apple simulator-tests {args.scheme}" + (", build only" if args.build_only else "")
                return stack.enter_context(taken(pool, run, kind, args.runtime, purpose,
                                                 args.keep_state or args.build_only, args.erase))

            if args.build_only:
                # The member names the destination alone: nothing boots, installs or runs on it.
                xctestrun = run.build(f"platform=iOS Simulator,id={take(kinds[0]).udid}")
                run.results[kinds[0]] = 0 if xctestrun is not None else 1
                print(f"Simulator build (wall-clock {elapsed(started)}s): "
                      f"{'BUILT' if xctestrun is not None else 'FAIL'}, no test run", flush=True)
                return run.results[kinds[0]]
            run.begin(kinds, apart=bool(args.own))
            if args.shards:
                built, futures = run.run_shards(kinds, take, builder)
                for kind in kinds: run.shards_finished(kind)
                run.keep_timings(SHARD_TIMINGS)
            else:
                devices = [(kind, take(kind)) for kind in kinds]
                built = builder.submit(run.build, f"platform=iOS Simulator,id={devices[0][1].udid}")
                with ThreadPoolExecutor(max_workers=args.jobs or len(kinds)) as testers:
                    futures = [testers.submit(run.device, kind, device, built) for kind, device in devices]
            errors = [future.exception() for future in [built, *futures] if future.exception() is not None]
            if errors:
                uncertain = [error for error in errors if not isinstance(error, processes.Interrupted)]
                raise uncertain[0] if uncertain else errors[0]
            if args.shards and all(run.results.get(kind) == 0 for kind in kinds):
                stack.close()  # Release all members while the run still holds the logs folder.
                if not run.release_unconfirmed:
                    for listing in run.listings.values(): listing.history.keep(len(listing.found[0]), run.say)
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        print(f"queuekeeper simulator-tests: {error}", file=sys.stderr)
        return 1
    status = combined([run.results.get(kind, 1) for kind in kinds])
    if status == 0 and args.record_map and run.recorded:
        (args.record_map / recording.MANIFEST).write_text(json.dumps(run.recorded) + "\n")
    run.say_ran(kinds)
    print(f"Simulator tests (wall-clock {elapsed(started)}s, "
          f"{args.jobs or len(kinds)} at a time): " + ", ".join(f"{kind} {outcome(run.results.get(kind, 1))}"
                                                                 for kind in kinds), flush=True)
    return status
