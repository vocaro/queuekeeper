"""What a plugin, or a project's own tooling, adds to the core.

The core never imports a plugin. Each name here is a hook point: a plugin's `register` fills it, and
`load` imports the plugins it is given and calls each one's `register`."""
import argparse
import contextlib
from dataclasses import dataclass
import importlib
import inspect
from pathlib import Path
import sys


class MissingFolder(ModuleNotFoundError):
    """A plugin's module could not be found and its configured import folder is missing."""


class Unavailable(RuntimeError):
    """Something a run needs before it starts could not be read, which says nothing of the work: the run is
    unmeasured, not failed."""


class HostFault(str):
    """A host-fault explanation with a stable kind that newer workers can recognize."""

    def __new__(cls, words, kind):
        explanation = super().__new__(cls, words)
        explanation.kind = kind
        return explanation


HOST_BUILD_CACHE = "host-build-cache"
# A tool that has to be installed on the Mac: a merge queue whose runs end so holds instead of sending entries back.
HOST_MISSING_TOOL = "host-missing-tool"


# Each () -> {variable: value}: what the environment holds while a command runs.
COMMAND_ENVIRONMENT = []
# Each (environment, root) -> environment: wrappers for the command, in registration order.
COMMAND_WRAPPERS = []
# Each (): called before a command that reaches the hosts starts (run, admit, remote, land, queue, disk). An
# Exception one raises is said on standard error and the command goes on: a hook cannot refuse it (BEFORE_LANE can).
HOST_COMMAND = []
# Each (lane) -> why the lane cannot run in a sandbox, or None: a lane whose "sandbox" one refuses is refused when the
# configuration is read (sandbox.check). The Apple plugin refuses lanes that run Xcode or SwiftPM.
SANDBOX_REFUSALS = []
# Each (log text) -> the program that applied a sandbox of its own inside a lane's, which macOS refused, or None: what
# a sandboxed lane's failed run says of it (sandbox.observed). The Apple plugin names xcodebuild and SwiftPM.
SANDBOX_NESTED = []
# Each (results) -> why a failed run was its Mac's fault, as text or a HostFault with a recognized kind, or None.
# The result comes from what the lane's commands left in its results folder. The Apple plugin names a build plan
# that kept a Metal Toolchain mount macOS has since replaced (vocaro/queuekeeper#281),
# and a build that reported the Metal Toolchain missing (vocaro/queuekeeper#682).
HOST_FAULTS = []
# Each (results) -> {"passed", "failed", "skipped", "unmeasured"}, the tests in the per-device results a plugin keeps at
# any depth of a run's results folder, or None when those hold none; an expected failure counts as passed. The files'
# layout is the plugin's alone, and qk run counts from them what no lane-result record states (kept_counts). The Apple
# plugin reads what qk apple simulator-tests and qk apple results keep leave (vocaro/queuekeeper#648).
KEPT_COUNTS = []
# Each (pattern, read): a compiled pattern of a line a plugin's runner prints that states one run's totals, and
# read(match) -> {"passed", "failed", "skipped", "unmeasured"}, an expected failure counted as passed. Where a log
# holds such lines, their sum is its count (log_totals). The Apple plugin reads qk apple results keep's.
LOG_TOTALS = []
# Each (results, log, began, ended) -> what shows that a lane's failed run failed only because a device's system
# process crashed, or None: {"words", "process", "device", "deviceKind", "report", "captured", "tests"}, device being
# its identifier and deviceKind the word for it, such as "simulator" (with_device). It reads the run's results folder,
# its log's text and its command's start and end, epoch times. The run ends unmeasured, and the merge queue gates it
# again once, holding the queue when it happens again at the same commit (system_crash). The Apple plugin reads
# XCTest's "Critical process SpringBoard crashed" and the simulator's crash report (vocaro/queuekeeper#12).
SYSTEM_CRASHES = []
# Each (root, config): called before a lane or an admitted command is placed; a ValueError refuses the run.
BEFORE_LANE = []
# Each (root, config): called on the Mac that runs an admitted lane or command, before its command starts.
PREPARE_LANE = []
# At most one (root, stream) -> the identity of what it read, which a run's receipt records as "policy". It runs
# before every admitted lane and command, and raises Unavailable when it cannot read it.
POLICY = []
# Each (root, config) -> [warning]: checks `doctor` adds to its own.
DOCTOR = []
# Explicit opt-in for check-only. Map a pure doctor callback to itself or a repairing callback to a pure variant.
DOCTOR_WITHOUT_REPAIRS = {}
# Each (root, config) -> (errors, warnings): checks `doctor` adds whose errors fail it, as a difference between the
# Macs does.
DOCTOR_CHECKS = []
# Each (root, config) -> [note]: information `doctor` adds to its notes, never a warning or an error.
DOCTOR_NOTES = []
# Each (config) -> text `qk agents setup` adds to the end of the project's agent rule, or None (agent_setup.rule_for).
# The text is a group like the rule's own: a bold label, a blank line and bullets, ending in a newline.
# config here and in AGENT_GUARDS is the project's queuekeeper.json as read, unchecked. Both are asked only of the
# plugins that own a key of config.PLUGIN_AGENT_KEYS the project sets, which load without the project's others.
AGENT_RULES = []
# Each (words, config) -> why the guard refuses an agent the simple command words, as sentences, or None. It runs before
# the agent's command does, so it reads the words alone and starts nothing (agent_hooks.plugin_refusal).
AGENT_GUARDS = []
# Each (root, config) -> [warning]: what a landing warns of after its result, beside the gate's budget.
LANDING_WARNINGS = []
# Each (path) -> whether a change to path, relative to the checkout, can alter everything a release lane checks, so that
# every lane in release.lanes whose last pass is older is due at once (release_due), unless the project's
# release.dueAtOnce excludes it. The Apple plugin names a package's
# resolved versions, an Info.plist and entitlements.
RELEASE_DUE_AT_ONCE = []
# Each (config) -> the commands doctor requires on this Mac for the project, beside its own.
REQUIRED_COMMANDS = []
# Each (report, selected_location): compare the host inventories in a doctor report, before repairs.
# Called with a local inventory and either a remote inventory or a refused comparison. Pure reporting only.
HOST_INVENTORY_CHECKS = []
# Each (report, selected_location): add a platform's own inventory to a doctor report's "local" and, when another Mac
# answered, its "remote" (what the core's host program does not report), before HOST_INVENTORY_CHECKS compare them.
# It reads another Mac as a plugin does, with remote.ask's program, so that Mac's own toolkit need not match, and
# raises remote.Unreachable or remote.Misconfigured as ask does.
HOST_INVENTORY_READS = []
# Each (root, hosts) -> hosts: what `doctor` fixes of the hosts' comparison itself.
HOST_FIXES = []
# Each (root, config, reports): what a plugin reads and compares across `doctor`'s Macs after the fixes.
HOST_CHECKS = []
# Each (directory, event): called after the queue kept in directory wrote event to its journal (events.emit), by
# the process that wrote it. What one raises is dropped, and none may wait: the journal never holds the queue up.
AFTER_EVENT = []
LOADED = []
# The project's own plugins that this command left out, not approved (plugin_approval), by name. What they protect from
# deletion is then unknown, so what deletes by a list that plugins add to deletes nothing on it.
LEFT_OUT = []
# The folders load put plugins' packages in on the import path: a linked worktree's are its main checkout's, which
# `qk unittest` sets aside while it discovers the tree under test's own modules (parallel.tree_imports).
FOLDERS = []


class Foreground:
    """What a plugin does with a Mac's foreground, its screen, keyboard and focus, around a lane's run and an
    admitted command's: the foreground it holds for them and the alerts it clears. This one, the core's own, does
    nothing: it knows no foreground. One plugin puts its own in FOREGROUND, with `provide`."""

    def waiting_display_awake(self):
        """Keep an already-awake display on for a near-front local admission wait."""
        return contextlib.nullcontext()

    def foreground_mac(self):
        """Another Mac whose foreground a foreground run takes, or None: the run holds this Mac's."""
        return None

    def require_foreground(self):
        """Refuse foreground work on this Mac unless the session holds its foreground."""

    def window_wait(self, name, label, *, fallback=None):
        """The wait for admission that the window the session holds this Mac's foreground for bounds, as
        Devices.window_wait's, after saying its last safe start; or None without such a window. label names the
        admissions that measure the run, or is None for a run none measures; fallback is the run's estimate
        without a measurement (vocaro/queuekeeper#362)."""
        return None

    def foreground_held(self, stack, name, label, timeout, expected=None, again=None, why=None, acquire=None):
        """None once another Mac's foreground is held for the work, entered in stack, or BUSY after saying so.
        again is the command that runs the work again, which a wait that gives up names. expected is the seconds
        the run may hold it; a hold that long warns unless why gives the reason. acquire, when supplied, enters
        heavy admission in an attempt stack while the foreground is eligible (destination, seconds, eligibility)."""
        return None

    def foreground_admitted(self, expected=None):
        """The work foreground_held took another Mac's foreground for has been admitted and starts now: its expected
        seconds count from here, after acquisition and guard setup."""

    def guarded_alerts(self, stack, purpose, receipt, apps=()):
        """What judges a foreground run by the alerts over the screen, entered in stack; None when nothing does;
        or a status, with nothing run, when the screen could not be cleared."""
        return None

    def cleared_notifications(self, receipt):
        """None once nothing covers another Mac's screen, or a status, with nothing run."""
        return None


class Devices:
    """What a plugin does with the devices a run uses: the windows it waits in around a lane's run and an
    admitted command's, and the reservations a dispatch to another Mac carries. This one, the core's own, knows no
    devices. One plugin puts its own in DEVICES, with `provide`."""

    def observations(self):
        """Device information contributed to visibility, empty without a device provider. Its declared lists each
        device the owner declared, as {"name", "state", "absent", "since", "text"}: state is reached, settling,
        unknown or unreachable, and absent says whether an unreachable one is an error or offline, or unrecognized when
        the plugin that reads it is not switched on; declaredError says why they could not be judged."""
        return {"devices": [], "deferredTo": None, "error": None, "connectionError": None, "checkedAt": None,
                "declared": [], "declaredError": None}

    def remote_setup(self, mac):
        """Python arguments for plugin setup on a receiving Mac, or none. Its command exits 2 when the record it
        sets up refuses; the receiving Mac reports that status alone as the record's configuration
        (offload_host.defer_devices)."""
        return []

    def lane_devices(self, lane):
        """The reservations named by a lane, or none without a device provider."""
        return []

    def placement(self, keys, name, *, away=False, on=None, among=None):
        """Where a run of name on the devices of keys may start, as the owner declared how a Mac may reach each
        (vocaro/queuekeeper#211), or None when none of them is declared, which leaves the run where it was placed.
        Otherwise {"status", "mac", "lines", "receipt"}: status None runs it on mac, saying lines and keeping receipt
        in its receipt; "hold" and "not run" do not run it, saying lines. Without away the run starts on this Mac;
        away asks for another Mac, on for that one by its name in the farm, and among names the Macs it may choose.
        It may wait while a device settles."""
        return None

    def take_window(self):
        """The device window an enclosing run leased to this command, read once, or None."""
        return None

    def held_window(self, keys):
        """The window the session holds the devices named by keys for, or None."""
        return None

    def report_window(self, window, queued=None):
        """Tell the Mac that leased window how long the run waited in the queue."""

    def window_wait(self, name, window, label, *, keys=None, budget=None, fallback=None):
        """The wait for admission that window bounds, after saying its last safe start, or None without a window."""
        return None

    def window_closed(self, name, waiting):
        """BUSY, after saying so, when an estimated run can no longer fit in the window waiting is bounded by, from
        this slot's window_wait or the foreground's; otherwise None. An unestimated diagnostic can try an immediate
        admission and then meets the device runner's own bound, but a window no bounded run enforces, as this
        Mac's foreground's is, refuses it too (vocaro/queuekeeper#362)."""
        if waiting is None or waiting.left() > 0: return None
        if waiting.estimate is None and waiting.window.get("bounded", True): return None
        from queuekeeper import offload_host, resources
        print(f"queuekeeper: {name} not run on {offload_host.this_mac_words()}: {waiting}. {waiting.unrecorded}", file=sys.stderr,
              flush=True)
        return resources.BUSY

    def not_admitted(self, name, waiting, status):
        """status, the end of a wait for admission, after saying that the window is what cut it short."""
        from queuekeeper import resources
        if waiting is not None and waiting.limited and status == resources.BUSY:
            print(f"queuekeeper: {name} stopped waiting: {waiting}. {waiting.unrecorded}", file=sys.stderr, flush=True)
        return status

    def device_lane_passed(self, results, keys):
        """Whether the results record a pass on every device of keys."""
        return False

    def lease(self, keys, owner, words, root=None, *, budget=None, commits=()):
        """The reservations held here that a run on another Mac carries, or None when it uses no device."""
        if keys: raise ValueError("the run names a physical device, which no plugin switched on here reserves")
        return None

    def carrying(self, held, root, host, work, name, send):
        """send()'s status, with the run it makes recorded for what held reserves."""
        return send()

    def reserved_devices(self, words):
        """{KEY: IDENTIFIER} of the devices in this Mac's record that words name."""
        return {}

    def named_devices(self, command, root):
        """The hardware a command's words name, which keeps it on this Mac."""
        return []

    def pool(self, root):
        """The project's simulator pool, or None."""
        return None


# The slots one plugin fills, each with the core's own until then (provide).
FOREGROUND = Foreground()
DEVICES = Devices()
SLOTS = {"FOREGROUND": Foreground, "DEVICES": Devices}
# Each (): puts back what a run that died left changed on this Mac, before the next command starts.
RECOVER = []
# Each (commands, root) -> a context that holds for the run of commands in root.
AROUND_RUN = []
# Each (lane, names) -> names from this Mac's environment the lane could use but a dispatch did not send.
REMOTE_ENVIRONMENT = []
# Each () -> (prefix, shell line, report): a probe sent in the remote setup login shell. report receives the
# text after prefix and returns (line to print, passed).
REMOTE_SETUP_CHECKS = []
# Each (results): prints what a lane kept in its results folder.
REPORT_RESULTS = []
# Each (command) -> why another Mac cannot run an admitted command as it runs here because its words name something
# of this Mac's alone, or None (remote.first_command). The Apple plugin names a simulator of this Mac's pool.
COMMAND_KEPT_HERE = []
# Each (path) -> whether an absolute path a command names is one every Mac of the farm has, as the system's own tools are
# (remote.local_paths). The Apple plugin names an Xcode in /Applications.
SHARED_PATHS = []
# The Homebrew formulae a platform's gates use on another Mac, which `qk remote setup` installs beside the core's
# (remote.formulae). The Apple plugin adds xcodegen.
SETUP_FORMULAE = []
# Each (command) -> the name of the tool whose own program the command line is, or None. Once such a program is left to
# launchd by the command that started it, nothing of the run waits on it, so it is stopped without the grace
# (processes.adopted_helper). The Apple plugin names Xcode's.
ADOPTED_HELPERS = []
# Each (checkout, names) -> the folders cleared: called once the merge queue has moved a checkout that was at any of
# names, to remove what a build left there that records its old path (merge_queue.Worker.move). The Apple plugin clears
# the package state of SwiftPM and Xcode.
CHECKOUT_MOVED = []
# Each () -> the location this Mac selects a platform's toolchain at, or None: what `qk doctor` and a dispatch pass
# on, opaque to the core, as the selected_location of HOST_INVENTORY_CHECKS (selected_location). The Apple plugin
# answers with DEVELOPER_DIR or `xcode-select -p`, when that names a folder.
SELECTED_LOCATION = []
# Each () -> how many simulators are booted on this Mac, or None when it cannot say: a reading that a lane run keeps with
# its swap figures (host_readings, vocaro/queuekeeper#514). Nothing here limits or places work. The Apple plugin counts
# the simulators `simctl` lists as booted; without it the run records no count.
BOOTED_SIMULATORS = []
# Each (location) -> what another Mac must match for work sent from this one, or None (dispatch_matches), where
# location is what SELECTED_LOCATION gave. A dict, each key optional: "environment" {NAME: value}, the work's
# environment there; "reads" {name: {"command": argv, "environment": {NAME: value}, "requires": a folder that must
# exist}}, which the other Mac's host program runs, reporting each one's output as its host[name]; "expected"
# {name: value}, what this Mac read for each of them, which the other Mac must read too; and "refusal" and "fix",
# what it says when one differs, in which {found} and {expected} stand for the values. The commands are the
# plugin's, so that the core's host program runs no platform tool of its own. The Apple plugin matches the Xcode.
DISPATCH_MATCH = []
# Each (environment) -> why another Mac cannot run a command as it runs here because of this Mac's environment, or
# None (remote.local_environment). The Apple plugin keeps a command that selects an Xcode on this Mac.
LOCAL_ENVIRONMENT = []
# Each () -> (name, Python source): code added to the host program sent to another Mac (remote.host_program) that
# is not a plan, and which also runs here as a plugin module of its own. It uses only the standard library, as the
# program does, finds the program's names in `queuekeeper.offload_host` when imported and in `__main__` when sent, and
# when sent registers itself with the program's own hooks (offload_host.REAPERS) while `__name__` is `__main__`; a
# plugin registers the same functions here in its own `register`. The Apple plugin reaps simulators.
HOST_EXTENSIONS = []
# Each (words) -> the default allowance in seconds for one simulator test, or None, from the runner's arguments.
TEST_ALLOWANCE = []
# Each (command, arguments) -> the default allowance in seconds for one test, or None. command is the lane's
# configured argv and arguments are the caller's appended words.
LANE_TEST_ALLOWANCE = []


class Recorder:
    """How a plugin records which functions each test class of a lane enters, for the function map that narrows the
    lane's gate (function_map.py, vocaro/queuekeeper#491). The core keeps and reads the map; a recorder only adds
    recording to the lane's command and reads what it left into the map's records. Register one in TEST_RECORDERS.
    The core's own recorder, for `qk unittest`, comes first and needs no plugin."""

    def records(self, lane):
        """Whether this recorder records a whole run of lane, a lane that sets "testMap": its command is one this
        plugin's language runs. The core asks only of lanes that set testMap."""
        return False

    def arguments(self, lane, results):
        """The words added to the end of the lane's command for a whole run that records, or []. results is the run's
        results folder, a place to leave raw output."""
        return []

    def environment(self, lane, results):
        """{variable: value} the lane's command runs with, besides the run's own, when it records, or {}."""
        return {}

    def read(self, lane, results):
        """What the lane's whole passing run recorded, from what it left in results: {test class: {"functions":
        [[path, name, first line, last line]], "files": [path], "dirs": [folder], "modules": [path], "opaque":
        bool}}, or None when it recorded nothing. Paths are relative to the checkout. A function is one the class
        entered, with the lines it spans in the file at the run's commit, the first and last inclusive, counted from 1.
        "files", "dirs" and "modules" may be left out. A class whose run the recorder could not trace is
        "opaque", and always runs. It raises ValueError for output it cannot read: the run then records no map."""
        return None

    def runs_whole(self, path):
        """Whether a change to path, relative to the checkout, runs the whole lane whatever the map says: a file the
        build reads whole, such as a package manifest or a project file, which no function range can place."""
        return False

    def selection(self, lane, run, skip):
        """The words a narrowed run of lane takes after `qk run LANE --`: run is the test classes the batch reaches and
        skip the other classes of the map. A class the map has none of, which no run has seen, is in neither and must
        run. The default names the classes to run, as `qk unittest` takes them."""
        return list(run)


# Each a Recorder, for a lane whose command no recorder of the core's records: the first whose `records` says yes
# is the lane's. The Apple plugin adds the Swift and XCTest one (vocaro/queuekeeper#491).
TEST_RECORDERS = []


def provide(slot, provider):
    """Put provider in slot, FOREGROUND or DEVICES. A slot has one provider: a second plugin's is refused, since
    the core asks a slot one question and takes one answer. The same plugin registering again changes nothing."""
    held = globals()[slot]
    if not isinstance(provider, SLOTS[slot]): raise TypeError(f"{slot} takes a plugins.{SLOTS[slot].__name__}")
    if type(held) is type(provider): return
    if type(held) is not SLOTS[slot]:
        raise ValueError(f"{type(provider).__module__} provides {slot}, which {type(held).__module__} already does: "
                         "a slot has one provider")
    globals()[slot] = provider


def recover():
    for put_back in RECOVER: put_back()


@contextlib.contextmanager
def around_run(commands, root):
    """Every plugin's context for the run of commands in root, entered in the order registered."""
    with contextlib.ExitStack() as stack:
        for around in AROUND_RUN: stack.enter_context(around(commands, root))
        yield


def report_results(results):
    for report in REPORT_RESULTS: report(results)


def host_fault(results):
    """The first reason a plugin gives that the failed run whose results folder is results was its Mac's fault, or
    None. A reader that cannot read raises nothing here: the run keeps its own verdict."""
    for fault in HOST_FAULTS:
        try: words = fault(results)
        except Exception: continue
        if words: return words
    return None


def kept_counts(results):
    """The sum of what each plugin counts in the per-device results in a run's results folder (KEPT_COUNTS), with "ran",
    those that passed or failed, or None when none counts a test, as without a plugin that keeps any. A reader that
    cannot read raises nothing here."""
    total = dict.fromkeys(("passed", "failed", "skipped", "unmeasured"), 0)
    counted = False
    for counts in KEPT_COUNTS:
        try:
            found = counts(results)
            if found is None: continue
            total = {key: total[key] + found[key] for key in total}
        except Exception: continue
        counted = True
    return {**total, "ran": total["passed"] + total["failed"]} if counted else None


def log_totals(text):
    """The sum of the totals plugins' lines in text state (LOG_TOTALS), with "ran", those that passed or failed, or
    None without such a line."""
    stated = [read(match) for pattern, read in LOG_TOTALS for match in pattern.finditer(text)]
    if not stated: return None
    total = {key: sum(each[key] for each in stated) for key in ("passed", "failed", "skipped", "unmeasured")}
    return {**total, "ran": total["passed"] + total["failed"]}


def with_device(crash):
    """A system crash (SYSTEM_CRASHES), as a plugin gives it or a receipt, a queue entry or the journal keeps it, with
    the device it names as "device" and "deviceKind", or None when it names none. Before vocaro/queuekeeper#648 it
    named a simulator alone, as "simulator", which is still read, and still kept for a simulator so that a queue worker
    or reader from before then knows the crash."""
    if crash.get("device"): device, kind = crash["device"], crash.get("deviceKind") or "device"
    elif crash.get("simulator"): device, kind = crash["simulator"], "simulator"
    else: return None
    named = {**crash, "device": device, "deviceKind": kind}
    if kind == "simulator": named["simulator"] = device
    return named


def system_crash(results, log, began, ended):
    """The first corroborated system process crash a plugin finds to be all that failed the run whose results folder
    is results, or None. A reader that cannot read raises nothing here: the run keeps its own verdict."""
    for crash in SYSTEM_CRASHES:
        try: found = crash(results, log, began, ended)
        except Exception: continue
        if isinstance(found, dict) and found.get("words"): return found
    return None


def selected_location():
    """The first location a plugin selects its platform's toolchain at, in the order registered, or None."""
    for selected in SELECTED_LOCATION:
        location = selected()
        if location: return location
    return None


def dispatch_matches(location):
    """What each plugin asks another Mac to match for work sent from here (DISPATCH_MATCH), in the order registered."""
    return [match for match in (matching(location) for matching in DISPATCH_MATCH) if match]


def local_environment(environment):
    """The first reason a plugin gives that a command's environment keeps it on this Mac, or None."""
    for keeps in LOCAL_ENVIRONMENT:
        reason = keeps(environment)
        if reason: return reason
    return None


def host_extensions():
    """[(name, source)] each plugin adds to the host program (HOST_EXTENSIONS), in the order registered."""
    return [extension() for extension in HOST_EXTENSIONS]


def kept_here(command):
    """The first reason a plugin gives that command's words keep it on this Mac, in the order registered, or None."""
    for keep in COMMAND_KEPT_HERE:
        reason = keep(command)
        if reason: return reason
    return None


def test_allowance(words):
    for allowance in TEST_ALLOWANCE:
        seconds = allowance(words)
        if seconds is not None: return seconds
    return None


def lane_test_allowance(command, arguments):
    for allowance in LANE_TEST_ALLOWANCE:
        seconds = allowance(command, arguments)
        if seconds is not None: return seconds
    return None


class LaneKey:
    """A key a plugin adds to a lane in queuekeeper.json, and what it does to the lane's run. A plugin puts
    one in LANE_KEYS under the key's name. The key is still listed in queuekeeper.schema.json, which an editor
    reads without loading any plugin."""

    # Whether a lane that says the key has its Mac's screen read at its start and when it ends unmeasured.
    reads_screen = False

    def check(self, name, lane):
        """Raise ValueError, naming the lane, when its value for the key is not one the key takes."""

    def command(self, lane, command):
        """The command the lane runs, given the one it would run otherwise."""
        return command

    def watch(self, lane, receipt):
        """None, or a watch for the run of a lane that says the key: a callable that supervise polls as a stop
        condition (it returns None, or a processes.TimedOut to stop the command) and that has finish(receipt), which
        the lane's conclusion calls once to write what the watch saw into the receipt and say it in the closing lines."""
        return None


# Each ({PID: program name or None}, folder, log name) -> [(argv, file it writes)]: what to run, side by side and for at
# most processes.EVIDENCE_WAIT seconds, before a stall stops these processes, to save what they were doing
# (processes.stall_evidence). The Apple plugin samples xcodebuild (vocaro/queuekeeper#654).
STALL_EVIDENCE = []


# key -> LaneKey: the keys plugins add to a lane.
LANE_KEYS = {}


class Reruns:
    """How a plugin names the tests a failed run of a lane failed and reruns one alone (RERUNS): what a lane's
    failedTests says with a JUnit XML file and a rerun command, for a runner whose results only the plugin reads.

    rerun is the argv, run in the checkout, that reruns one test alone, with {test} for its name. failed(results) is
    ([test], None), the names, in order, of the tests failed by the run whose results folder is results; or (None, why
    it names none). It raises nothing. no_verdict, when true, says that the rerun exits as qk's own runners do, so
    that an unmeasured or unstarted rerun gives no verdict, as a qk unittest rerun's does, and is not a real failure."""

    def __init__(self, rerun, failed, no_verdict=False):
        self.rerun, self.failed, self.no_verdict = list(rerun), failed, no_verdict


class TestReader:
    """How a plugin reads the tests of its language and which of them a lane's command selects, from the tracked source
    and the command's words alone, for `qk doctor` (lane_coverage). Register one in TEST_READERS. The core reads
    Python's itself. Test, Selection, NOTHING and Unread are lane_coverage's."""

    def source(self, path):
        """Whether the tracked path is a file of this language, which tests and holds are then given."""
        return False

    def holds(self, text):
        """Whether a file left out as a record holds a test, for the count of those left out."""
        return False

    def tests(self, sources):
        """The Tests in sources, {path: text}, all of the project's files of this language that are not left out."""
        return set()

    def selection(self, root, words):
        """The Selection of a command, whose words begin with its tool, "qk" for Queuekeeper's own, whose runners' come
        without --unadmitted; None when it is no command of this plugin's; or Unread raised, with why, for one of its
        own that cannot be read."""
        return None


# Each a TestReader. The Apple plugin reads Swift's tests, and the commands of swift, xcodebuild, qk apple xctest
# and qk apple simulator-tests.
TEST_READERS = []

# Each (lane) -> a Reruns for a lane, a lane's settings in queuekeeper.json, whose command runs tests the plugin reads,
# or None. The merge queue then reruns a failed run's tests alone before a bisect, as it does a qk unittest lane's, and
# records one that passes alone as a flake (vocaro/queuekeeper#109). The Unity plugin reads a qk unity test lane's, and
# the Apple plugin a qk apple simulator-tests lane's (vocaro/queuekeeper#2). The lane may not have been checked yet: one it
# cannot read gives None.
RERUNS = []


def lane_reruns(lane):
    """The first Reruns a plugin gives for lane, in the order registered, or None."""
    for reruns in RERUNS:
        found = reruns(lane)
        if found is not None: return found
    return None


def lane_command(lane, command):
    """The command a lane runs once each key a plugin added to it has had its say, in the order registered."""
    for key, added in LANE_KEYS.items():
        if key in lane: command = added.command(lane, command)
    return command


def lane_watches(lanes, receipt):
    """The watches the keys a plugin added give for the lanes of one run (LaneKey.watch), each once per key."""
    found = []
    for key, added in LANE_KEYS.items():
        for lane in lanes:
            if lane.get(key) and (watch := added.watch(lane, receipt)) is not None:
                found.append(watch)
                break
    return found


def reads_screen(lane):
    """Whether a key a plugin added makes the lane's result depend on its Mac's screen."""
    return any(added.reads_screen and lane.get(key) for key, added in LANE_KEYS.items())


# key -> check(value): the top-level keys plugins add to queuekeeper.json. check raises ValueError, naming the key,
# when the project's value is not one it takes. The key is still listed in queuekeeper.schema.json.
CONFIG_KEYS = {}
# name -> (help, main(arguments, project)): commands a plugin adds that parse their own arguments.
COMMANDS = {}
# name -> the heading `qk --help` lists a plugin's command under (command_list.LAND and the others).
COMMAND_HEADINGS = {}
# name -> {action: (help, main(arguments, project))}: the actions of each command add_group added, one of which is the
# word after the command. The docs check reads them (docs.check).
GROUPS = {}
# The words that start each command of a plugin's that runs tests or other heavy work itself, as a lane's command
# does, such as ("apple", "xctest") or ("unity", "test"). Started outside an admission, such a command is admitted and placed
# as `qk admit -- COMMAND` would be (cli.bare_runner).
RUNNERS = set()
# The words that start each of the core's own runners.
CORE_RUNNERS = {("unittest",)}
# What a runner takes to run with no admission, on this Mac, as it is started: the one way around admission and
# placement, which the caller has to write out.
UNADMITTED = "--unadmitted"
# The words that start one of RUNNERS -> variables(config, environ): the names of the variables set in environ that it
# reads from the shell that starts it. A shell's variables do not go to another Mac, so while any is set, such a
# command stays on this one, started by hand (cli.runner_placement) or after `qk admit --` (remote.first_command).
CALLER_VARIABLES = {}
# The words that start each other command of a plugin's that runs the project's code, such as ("apple", "app", "build"). It loads
# the project's own plugins as a lane does (plugin_approval.WORK holds the core's).
WORK = set()
# name -> (help, add_arguments(parser), execute(root, args, config), whether it reads the project's configuration):
# commands a plugin adds to the command's own parser. One that reads no configuration gets None for it.
PARSED_COMMANDS = {}
# name -> (help, add_arguments(parser), read(args)): what a plugin adds to `host`, which reads a Mac's state.
HOST_READS = {}
# Each (root, config, head, log, environment): called by the queue's worker after a gated landing.
AFTER_LANDING = []


@dataclass
class Work:
    """What the options plugins add to a command ask of the Mac that runs its lane or command (Options.work), in the
    core's own terms. A run that no plugin's option describes asks for nothing here."""
    # It takes the screen, keyboard and focus of the Mac it runs on (Foreground). apps names the apps under test, and
    # hold_reason says why it may hold them for over an hour.
    foreground: bool = False
    apps: tuple = ()
    hold_reason: str | None = None
    # The devices it uses, by key, whose reservations go with it to another Mac (Devices.lease), the session that holds
    # them, and the commit hashes among the command's words, which name no device.
    devices: tuple = ()
    device_owner: str | None = None
    commits: frozenset = frozenset()


class Options:
    """The options a plugin adds to one of the core's commands, registered with add_options. The core adds them to the
    command's parser while the plugin is loaded, lists them in its help under the plugin's name, and asks the methods
    below what they mean. It never reads one by name."""

    # The words that name the command: ("run",), or ("remote", "admit") for an operation of a grouped command.
    command = ()
    # The options as the command's usage line shows them; by default, each on its own in brackets.
    usage = None

    def add(self, parser):
        """Add the options to parser with add_argument, or in an add_mutually_exclusive_group. Each begins with -- and is
        optional: a plugin adds no positional argument to a core command."""

    def answer(self, root, config, args):
        """The command's exit status when the options ask for something done in place of it, or None to go on."""
        return None

    def lane_arguments(self, args):
        """The words put before the caller's own arguments to the lane that the command runs."""
        return []

    def work(self, args, work):
        """Say in work, a Work, what the options ask of the Mac that runs the command."""

    def forwarded(self, args):
        """The words that ask the same of a `qk admit` that the core starts for this command: on another Mac, for
        `qk remote admit`, or in the command it tells the caller to run again."""
        return []


@dataclass(frozen=True)
class Operation:
    """An operation a plugin adds under one of the core's grouped commands (add_operation)."""
    owner: str
    help: str
    add_arguments: object
    execute: object
    reads_config: bool


# command -> [Options]: what add_options registered, in order.
COMMAND_OPTIONS = {}
# (command, name) -> Operation: what add_operation registered.
OPERATIONS = {}
# The commands no plugin can add an option to: each reads its own arguments, not the core's parser, and the queue's
# worker starts before the commits that say whether isolation is needed are known.
CLOSED_COMMANDS = frozenset({("admissions",), ("agents",), ("checkpoint-hold",), ("farm",), ("pause",), ("resume",), ("features",), ("help",), ("hook",),
                             ("launcher-patch",), ("plugins",), ("pr",), ("progress",), ("queue", "run"), ("timing",),
                             ("unittest",)})


def owner_of(options):
    """The plugin whose options these are, by its package's name."""
    return type(options).__module__.partition(".")[0]


def option_actions(options):
    """The argparse actions options adds, from a parser of their own."""
    parser = argparse.ArgumentParser(add_help=False)
    options.add(parser)
    return list(parser._actions)


def add_options(options):
    """Add a plugin's Options to the core command options.command names, for as long as the plugin is loaded. The same
    plugin registering them again changes nothing. A name that another plugin already added to the command is refused,
    naming both, and so is one the core itself uses, once its parser is there (parameters.attach)."""
    said, owner = f"qk {' '.join(options.command)}", owner_of(options)
    held = COMMAND_OPTIONS.get(options.command, [])
    if any(type(other) is type(options) for other in held): return
    if options.command in CLOSED_COMMANDS or options.command[:1] in CLOSED_COMMANDS:
        raise ValueError(f"{owner} adds options to {said}, which reads its own arguments and takes none from a plugin")
    taken = {name: owner_of(other) for other in held for action in option_actions(other)
             for name in (*action.option_strings, action.dest)}
    for action in option_actions(options):
        if not action.option_strings or action.required or any(not name.startswith("--") for name in action.option_strings):
            raise ValueError(f"{owner} adds {'/'.join(action.option_strings) or action.dest} to {said}: a plugin adds only "
                             "optional arguments that begin with --")
        for name in (*action.option_strings, action.dest):
            if name in taken:
                raise ValueError(f"{owner} adds {action.option_strings[0]} to {said}, which {taken[name]} already does: "
                                 "a project can load only one of the two")
    COMMAND_OPTIONS.setdefault(options.command, []).append(options)


def add_operation(command, name, help, add_arguments, execute, *, reads_config=True):
    """Add the operation `qk COMMAND NAME` to a core command that groups several, such as ("remote", "foreground").
    add_arguments(parser) defines its arguments and execute(root, args, config) runs it and returns its exit status;
    config is None for one that says reads_config=False, which needs no project. `qk host` has HOST_READS as well, whose
    entries read a Mac's state and nothing else."""
    owner, held = execute.__module__.partition(".")[0], OPERATIONS.get((command, name))
    if held is not None and held.owner != owner:
        raise ValueError(f"{owner} adds the operation qk {command} {name}, which {held.owner} already does: a project can "
                         "load only one of the two")
    OPERATIONS[command, name] = Operation(owner, help, add_arguments, execute, reads_config)


def options_of(args):
    """The Options plugins added to the command args were read for."""
    action = getattr(args, "action", None)
    return [*COMMAND_OPTIONS.get((action,), ()), *COMMAND_OPTIONS.get((action, getattr(args, "operation", None)), ())]


def answer(root, config, args):
    """The first exit status a plugin's options answer the command with, or None."""
    for options in options_of(args):
        status = options.answer(root, config, args)
        if status is not None: return status
    return None


def lane_arguments(args):
    return [word for options in options_of(args) for word in options.lane_arguments(args)]


def asked(args):
    """What every plugin's options ask of the Mac that runs the command args were read for: a Work."""
    work = Work()
    for options in options_of(args): options.work(args, work)
    return work


def forwarded(args):
    return [word for options in options_of(args) for word in options.forwarded(args)]


def runner_named(words):
    """The words that name the runner words start, such as ("unittest",) or ("apple", "xctest"), or None."""
    return next((runner for runner in CORE_RUNNERS | RUNNERS if tuple(words[:len(runner)]) == runner), None)


def without_unadmitted(words):
    """The words after qk as the command they name gets them: a runner's without its --unadmitted, which no runner's own
    parser knows, and any other command's as they are. One after -- belongs to the command there. The command line
    (cli.bare_runner) and qk doctor's reading of a lane (lane_coverage) both take it out here, so that they agree."""
    own = words[:words.index("--")] if "--" in words else words
    if runner_named(words) is None or UNADMITTED not in own: return words
    at = own.index(UNADMITTED)
    return words[:at] + words[at + 1:]


def add_group(name, line, heading, actions, runners=()):
    """Add the command name to `qk`, under heading in its help with line, for the commands of one platform: `qk NAME
    ACTION ...` runs the main of actions, {action: (help, main(arguments, project))}, with the words after ACTION.
    `qk NAME --help` lists the actions, and a word that names none is refused. runners names the actions that run tests
    or other heavy work themselves (RUNNERS). A command several platforms share has a name of its own instead."""
    def main(arguments, project=None):
        if arguments and arguments[0] in actions: return actions[arguments[0]][1](arguments[1:], project)
        parser = argparse.ArgumentParser(prog=f"qk {name}", description=f"{line[0].upper()}{line[1:]}.",
                                         epilog=f"qk {name} ACTION -h explains an action and its options.")
        named = parser.add_subparsers(metavar="ACTION", required=True)
        for action, (described, _) in actions.items(): named.add_parser(action, help=described)
        parser.parse_args(arguments)  # Prints the help or what is wrong, and exits.
        parser.error("the action comes first")

    GROUPS[name] = actions
    COMMANDS[name] = (line, main)
    COMMAND_HEADINGS[name] = heading
    RUNNERS.update((name, action) for action in runners)


def policy(root, stream=None):
    """What the registered policy reader read, or None when none is registered."""
    return POLICY[-1](root, stream) if POLICY else None


def policy_reader_in(root):
    """Whether the registered policy reader's code is in the checkout at root, so that on another Mac it runs from,
    and may fetch in, the checkout made there from that one."""
    if not POLICY: return False
    try: source = inspect.getsourcefile(inspect.unwrap(POLICY[-1]))
    except TypeError: return False  # A callable with no source file of its own.
    return source is not None and Path(source).resolve().is_relative_to(Path(root).resolve())


def command_environment():
    values = {}
    for added in COMMAND_ENVIRONMENT: values.update(added())
    return values


def load(named, requiring=(), *, command_owners=None):
    """Import each plugin named and call its `register`, once. Each is a module's name, or (name, folder) for a
    module whose package is in folder, which goes on the import path.

    A plugin that builds on others names them in its module's REQUIRES, a tuple of module names. They are loaded
    first, so a project lists only the plugins it uses itself. requiring is the chain of plugins being loaded,
    by which a cycle is refused. For the inventory, command_owners records the plugin that first adds each
    command, even when a plugin that requires it replaces the command to add more actions."""
    for entry in named:
        name, folder = (entry, None) if isinstance(entry, str) else entry
        if name in LOADED: continue
        if name in requiring:
            raise ValueError(f"plugins require each other in a cycle: {' -> '.join([*requiring, name])}")
        if folder and folder not in sys.path: sys.path.insert(0, folder)
        if folder and folder not in FOLDERS: FOLDERS.append(folder)
        try: module = importlib.import_module(name)
        except ModuleNotFoundError as error:
            # A plugin can still be importable elsewhere on sys.path with a missing configured folder.
            if folder and error.name and (error.name == name or name.startswith(f"{error.name}.")) \
                    and not Path(folder).exists():
                raise MissingFolder(name=name, path=folder) from error
            raise
        load(getattr(module, "REQUIRES", ()), (*requiring, name), command_owners=command_owners)
        if command_owners is not None: before = COMMANDS.keys() | PARSED_COMMANDS.keys()
        module.register()
        if command_owners is not None:
            for command in (COMMANDS.keys() | PARSED_COMMANDS.keys()) - before:
                command_owners[command] = name
        LOADED.append(name)
