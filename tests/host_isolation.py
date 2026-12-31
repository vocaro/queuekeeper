"""Keep every test out of the host's heavy-work admission (#88).

Every test module imports this first, and test_host_isolation fails one that does not. Importing it
points HEAVY_SLOT_DIR and QUEUEKEEPER_GATE_LOCK_FILE at a directory private to this process, whatever they
named before, so that a test which admits work without redirecting them, by `cli.main([... "run"
...])`, `qk admit` or a subprocess that inherits the environment, admits it there. An entry a
test leaves has no process record, so recovery leaves it, and in the host's guard it blocked
every session's heavy work until it was removed by hand (2026-10-31). The guard's default path is
redirected too, for a test that clears the environment. A test that needs another namespace still
sets its own; the process removes this one when it exits. The admission token the suite inherits is
removed as well: the toolkit's gate is an admitted lane (the owner's decision, 2026-11-07,
historical issue 200), so its tests run inside the gate's admission, and a test that admits work would
otherwise reuse the host's admission rather than take one in its own namespace, and an exclusive one
would be refused inside it.

Every lane is admitted and offered to the farm's Macs first, and the farm is the namespace's own (queuekeeper.farm),
so it has no Mac: no lane a test runs, in this process or a child, reaches a real Mac of the owner's farm. A test of
a farm Mac writes its fake one into its farm (test_support.farm), and no connection to it, by ssh or name
resolution, reaches a real Mac of that name (STAND_INS, vocaro/queuekeeper#231).

`qk doctor` also fixes the Macs itself: it deletes a simulator runtime only one has that nothing uses, and
shuts down stale pool simulators (cli.fix_hosts). Most doctor tests compare this Mac with the real
other Mac, so cli.fix_hosts is replaced here by one that changes nothing; a test of the fixes calls
FIX_HOSTS, the real one, against fakes. A heavy run here reaps this Mac first (cli.reap_here); QUEUEKEEPER_REAP_BEFORE_RUN
is set to off, so no run a test makes does.

QUEUEKEEPER_EVIDENCE_RETRY is set to off, so no queuekeeper a test runs offloads this Mac's evidence archives.

What is here is mandatory and registers no plugin. A plugin's functions that would reach this Mac's screen, apps or
paired devices are replaced as their module is imported, whoever imports it (GUARDS). A test that needs a plugin's
hooks asks for them by importing that plugin's fixture from test_support, whose REGISTERS names what it registers.
"""
import atexit
import contextlib
import importlib.abc
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

# The environment this process started with, before this module changed it: test_host_isolation reads what this module
# leaves of it (vocaro/queuekeeper#46).
RECEIVED = dict(os.environ)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/python"))
from queuekeeper import cli, offload_host, pre_push, remote, resources, run_progress, shims
from queuekeeper.waiting import stretched  # noqa: F401 -- the tests' bound on a stall, re-exported


def executable(path, text=None):
    """Make path an executable stand-in, writing text there first when given, and return it, once its script
    is checked to run (#214). Every test that puts a stand-in for a tool on PATH makes it with this, and
    test_host_isolation fails a module that marks a file executable itself.

    A stand-in the kernel cannot run is not an error to subprocess or a shell: execvp treats the failure
    as "not here" and runs the next match on PATH, the real tool. An indented `#!` line, a missing
    interpreter or a script its interpreter refuses therefore runs the real xcrun, simctl or git under
    the test; on 2026-11-06 a fake xcrun that did not parse created and booted real simulators while its
    module hung. So the first line must be a `#!` naming an interpreter that exists, a Python script must
    compile, and a shell script must pass its shell's -n."""
    path = Path(path)
    if text is not None: path.write_text(text)
    text = path.read_text()
    first, _, body = text.partition("\n")
    if not first.startswith("#!"):
        raise AssertionError(f"{path}: a stand-in's first line is its #! line, not {first[:60]!r}")
    interpreter, *arguments = first[2:].split()
    named = Path(arguments[0] if Path(interpreter).name == "env" and arguments else interpreter).name
    if Path(interpreter).name == "env" and arguments:
        if shutil.which(arguments[0]) is None:
            raise AssertionError(f"{path}: its interpreter {arguments[0]} is not on PATH")
    elif not os.access(interpreter, os.X_OK):
        raise AssertionError(f"{path}: its interpreter {interpreter} cannot run")
    if named.startswith("python"):
        try:
            compile(body, str(path), "exec")
        except SyntaxError as error:
            raise AssertionError(f"{path}: the stand-in does not compile: {error}") from None
    elif named in ("sh", "bash", "zsh"):
        shell = shutil.which(named) if Path(interpreter).name == "env" else interpreter
        checked = subprocess.run([shell, "-n", str(path)], capture_output=True, text=True)
        if checked.returncode:
            raise AssertionError(f"{path}: {named} -n refuses the stand-in: {checked.stderr.strip()}")
    path.chmod(0o755)
    return path


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)


def default_signals():
    """Put each of STOP_SIGNALS back to its default. A test that stops a child it started by one of them passes
    this as the child's preexec_fn.

    A child inherits every signal its runner ignores, and the runner is whatever started the suite: a background
    job of a non-interactive shell ignores SIGINT and SIGQUIT, nohup ignores SIGHUP. Python installs no
    KeyboardInterrupt for a SIGINT ignored at its start, and processes.forwarding_signals leaves an ignored signal
    ignored, as it must for nohup. So the stop is dropped and the test fails or waits out its bound, as
    historical issue 47 did in two gates. SignalDispositionTests in test_host_isolation runs a child from a
    runner that ignores them, with this and without it."""
    for number in STOP_SIGNALS: signal.signal(number, signal.SIG_DFL)


# A run of these tests goes through `qk unittest`, a lane or `qk admit`, never a bare `python3 -m unittest`, which takes
# no slot and which `qk admissions now` does not show (vocaro/queuekeeper#36). A run
# with neither an admission's token, as bare_runner reads it, nor qk unittest's mark on its process is told so once on
# standard error, and runs on: TOLD, set here, keeps the processes its tests start from saying it again.
TOLD = "QUEUEKEEPER_UNADMITTED_TESTS_TOLD"
UNADMITTED = ("host_isolation: these tests run outside any admission and outside qk unittest, so they take no slot and "
              "`qk admissions now` does not show them; run them with `python3 scripts/qk unittest -s tests NAME...`")
if not any(os.environ.get(name) for name in (resources.TOKEN, cli.parallel.SHARD_VARIABLE, TOLD)):
    print(UNADMITTED, file=sys.stderr, flush=True)
os.environ[TOLD] = "1"

ROOT = Path(tempfile.mkdtemp(prefix="queuekeeper-test-host-")).resolve()
# Only by this process: a child forked from it exits through atexit too.
atexit.register(lambda owner=os.getpid(): os.getpid() == owner and shutil.rmtree(ROOT, True))
# Nor does a test read or write the home folder of the account that runs it (vocaro/queuekeeper#722): tests side by side
# shared a file one of them made there, and failed on one Mac. Each process has an empty home of its own, removed with
# ROOT, which HOME names for it and for what it starts, and which the account database names for this process alone, for
# code that ignores HOME on purpose. A Python process a test starts still reads the account's own home there, and so
# does a tool that asks macOS; a test of the account's real home calls GETPWUID. Git's settings here are a name to commit
# by and a made-up GitHub login (GIT_LOGIN, which a fixture with Git settings of its own adds to them): qk land looks for
# a login, and in its tests macOS's keychain helper found one in the account's own keychain. The empty helper drops it.
HOME = ROOT / "home"
HOME.mkdir()
GITHUB_TOKEN = "made-up-by-host-isolation"
GIT_LOGIN = f"""[credential]
\thelper =
[credential "https://github.com"]
\thelper = "!f() {{ test \\"$1\\" != get || printf 'username=tests\\\\npassword={GITHUB_TOKEN}\\\\n'; }}; f"
"""
(HOME / ".gitconfig").write_text("[user]\n\tname = Queuekeeper tests\n\temail = tests@example.invalid\n" + GIT_LOGIN)
os.environ["HOME"] = str(HOME)
GETPWUID = pwd.getpwuid


def account(uid):
    """getpwuid, with this process's own home for the account that runs it."""
    found = GETPWUID(uid)
    if uid != os.getuid(): return found
    fields = list(found)
    fields[5] = str(HOME)  # pw_dir
    return pwd.struct_passwd(fields)


pwd.getpwuid = account
GATE = str(ROOT / "gate")
os.environ.update(HEAVY_SLOT_DIR=str(ROOT / "slots"), QUEUEKEEPER_GATE_LOCK_FILE=GATE)
# A test of Tart never looks for or changes the operator's real VM storage.
os.environ["TART_HOME"] = str(ROOT / "tart")
# Individual clone commands set this explicitly; never inherit an operator's or parent command's value in the test suite.
os.environ.pop("TART_NO_AUTO_PRUNE", None)
# Toolchain installers set these for their own commands. Tests must start without any of them.
os.environ.pop("HOMEBREW_NO_AUTO_UPDATE", None)
os.environ.pop("HOMEBREW_NO_INSTALL_CLEANUP", None)
os.environ.pop("HOMEBREW_FORCE_API_AUTO_UPDATE", None)
os.environ.pop("NONINTERACTIVE", None)
os.environ.pop(resources.TOKEN, None)
# A suite another Mac runs for a dispatch, as the toolkit's gate is, inherits the dispatch's variables, which make every
# receipt a test writes say it ran there; a test of a dispatch sets them itself.
for variable in (remote.DISPATCHER, remote.CHECK_LANE_LABELS, remote.JUDGED_LANE, "QUEUEKEEPER_DEVICE_LEASE",
                 "QUEUEKEEPER_WITHDRAW_DISPATCH"):
    os.environ.pop(variable, None)
# Nor does a Mac a test adds to its farm take a hardware UUID the suite was handed for its own (farm.add).
os.environ.pop(offload_host.HARDWARE_VARIABLE, None)
# The gate is a lane, so its suite inherits the name of the gate's own wait record: a lane a test runs would report its
# waits there, into what `qk queue status` says of the gate, and never into its project's record.
os.environ.pop(remote.lane_wait.VARIABLE, None)
# Nor does a lane a test runs write its waits into the wait history as the gate's (vocaro/queuekeeper#233).
os.environ.pop(remote.lane_wait.LANE, None)
os.environ.pop("QUEUEKEEPER_LANE_PROGRESS_RUN", None)
# Nor does a suite run by the merge queue's worker say its tests' admissions are the queue's (vocaro/queuekeeper#459).
os.environ.pop("QUEUEKEEPER_MERGE_QUEUE_ROUND", None)
# The run this suite is the lane of: a record a test writes belongs to the run that test starts (vocaro/queuekeeper#619).
os.environ.pop("QUEUEKEEPER_RUN_TOKEN", None)
# Nor does a command a test runs count as started by the project's work, which loads a project's plugins unasked.
os.environ.pop("QUEUEKEEPER_PROJECT_WORK", None)
# Nor does a test's own command get the reporter of the Queuekeeper that runs the suite (vocaro/queuekeeper#668).
os.environ.pop(cli.parallel.NODE_REPORTER_VARIABLE, None)
# Nor does a lane a test runs say it ran the tests a function map chose, as the queue's gate does (function_map.SELECTION_VARIABLE).
os.environ.pop("QUEUEKEEPER_TEST_SELECTION", None)
# A Gradle recording command names its own per-class options file.
os.environ.pop("QUEUEKEEPER_GRADLE_TESTS_OPTIONS", None)
os.environ.pop("QUEUEKEEPER_CHECKOUTS_DIR", None)
# Nor does a lane a test runs write into what the enclosing lane set up for its own command: its results/, whose fixture
# files then read as the gate's own failures and per-test results, the checkout whose module
# cache a stale build may clear, its self lane, app registrations, device window and owner, the toolkit it dispatched,
# or the project checkout it named (vocaro/queuekeeper#69), which a lane a test runs names for itself, or the unmoved
# bound it declares, which a test's admission would otherwise record as its own (vocaro/queuekeeper#70).
# Its lane name must not identify a simulator listing a fixture reads or keeps (vocaro/queuekeeper#508).
for variable in (cli.parallel.RESULTS_VARIABLE, cli.parallel.LANE_VARIABLE, "QUEUEKEEPER_STALE_MODULES_ROOT",
                 cli.SELF_LANE, 'QUEUEKEEPER_APP_REGISTRATIONS_RUN',
                 'QUEUEKEEPER_DEVICE_WINDOW', 'QUEUEKEEPER_DEVICE_OWNER', "QUEUEKEEPER_ROOT",
                 "QUEUEKEEPER_COPY", "QUEUEKEEPER_INSTALLED",
                 "QUEUEKEEPER_CURSOR_TRACKING_HELPER", "QUEUEKEEPER_CURSOR_TRACKING_RECOVERY",
                 "QUEUEKEEPER_CURSOR_TRACKING_PYTHON", "QUEUEKEEPER_CURSOR_TRACKING_QK",
                 cli.PROJECT_CHECKOUT_VARIABLE, cli.resources.UNMOVED_VARIABLE, cli.isolated_execution.GUEST):
    os.environ.pop(variable, None)
# Nor does a lane a test runs take itself to be inside the sandbox of the lane that runs the suite, and so start its
# command under no sandbox of its own: the tests of a lane's sandbox would pass without one.
os.environ.pop(cli.sandbox.INSIDE, None)
# A test's own lane starts with neither the stale marks nor the timeout exclusion of the suite that runs it.
for variable in (cli.lane_timing.STALE_VARIABLE, offload_host.TIMEOUT_EXCLUDE_VARIABLE):
    os.environ.pop(variable, None)
# Nor does a dispatch a test sends count the keychain as unlocked because the dispatch that runs the suite on the second
# Mac unlocked the real one: it would unlock nothing, and a test of a kept password that cannot unlock would pass the run.
os.environ.pop('QUEUEKEEPER_KEYCHAIN_UNLOCKED', None)
# Nor does a test read the Xcode a dispatch selected for the run's command (DEVELOPER_DIR), which a test that sends a
# dispatch would send on as its own toolchain on the other Mac and not here (remote.developer_directory), or give its
# git the dispatch's credential file, which GIT_CONFIG_COUNT and its numbered keys and values name
# (offload_host.credentials) and which offsets the keys a test's own git configuration numbers from 0
# (vocaro/queuekeeper#46). Nor do the login-recovery helper's file-only protocol and disabled account Git configuration
# reach a suite's own Git fixtures. A test of any of these sets it itself.
for variable in [name for name in os.environ if name in ("DEVELOPER_DIR", "GIT_CONFIG_COUNT", "GIT_ALLOW_PROTOCOL",
                                                        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")
                 or re.fullmatch(r"GIT_CONFIG_(?:KEY|VALUE)_[0-9]+", name)]:
    os.environ.pop(variable)
# Launcher patch inspection reads local Git objects only. Keep its fetch restriction scoped to those Git calls.
os.environ.pop("GIT_NO_LAZY_FETCH", None)
os.environ.pop("GIT_NO_REPLACE_OBJECTS", None)
# Nor does a Cargo that a test starts build for the target, or with the debug information, that qk android cargo chose.
for variable in ("CARGO_BUILD_TARGET", "CARGO_PROFILE_DEV_DEBUG"): os.environ.pop(variable, None)
# The wired-memory probe selects the C locale for vm_stat alone.
os.environ.pop("LC_ALL", None)
# Nor does a test run as a trial because the suite was started inside one (vocaro/queuekeeper#34): every cli.main a test
# calls would move its namespaces there. A test of a trial sets it itself.
os.environ.pop(cli.trial.VARIABLE, None)
# Nor does a test start as a process that restarted itself because the suite was started by one
# (restartable.RESTARTED): `qk dashboard` would not open its page. A test of a restart sets it itself.
os.environ.pop("QUEUEKEEPER_RESTARTED", None)
os.environ.pop(remote.PRESERVE_RESULTS_VARIABLE, None)
# Nor does the owner's switch that turns Claude Code's guard off (agent_hooks.GUARD_SWITCH) reach a test of the guard,
# which a suite run from a session with the guard off would inherit. A test of the switch sets it itself.
os.environ.pop("QUEUEKEEPER_GUARD", None)
# Nor does a test read what a dispatch, an admission, a device pass or the merge queue tells the command it starts, which
# the suite inherits whenever it is that command (vocaro/queuekeeper#46): the sending Mac's origin and arrival, which
# every admission a test takes would report as its own, and the place it holds here for the run, which every admission
# a test takes would pass; a declined offer's file, identifier and deadline; what exclusive
# admission read of the Mac; the device a device pass lends; the queue's placement scope, bisect progress, worker lock and push; the
# progress folder an admitted runner names to the run it admits (vocaro/queuekeeper#22). A test of any of them sets it
# itself.
for variable in (resources.ORIGIN, resources.REQUEST_STARTED, resources.PLACE, offload_host.DECLINED,
                 offload_host.ADMISSION_OFFER, offload_host.ADMISSION_OFFER_DEADLINE, *resources.HOST_READING,
                 'QUEUEKEEPER_DEVICE_KEY', 'QUEUEKEEPER_DEVICE_UDID', remote.QUEUE_GATE, remote.QUEUE_GATE_EXCLUDE,
                 remote.QUEUE_GATE_RELEASE,
                 "QUEUEKEEPER_QUEUE_PROGRESS", "QUEUEKEEPER_QUEUE_LOCK", pre_push.QUEUE_VARIABLE, run_progress.VARIABLE):
    os.environ.pop(variable, None)
resources.GATE_LOCK = offload_host.GATE_LOCK = GATE
# Nor does exclusive work a test admits wait for this Mac to settle (vocaro/queuekeeper#121): the suite runs inside the
# gate's admission, so the CPU it reads is never quiet, and each such admission would wait out HEAVY_QUIET_SECONDS. In
# this process too, for a test that clears the environment. A test of the settle sets its own.
os.environ["HEAVY_QUIET_SECONDS"] = "0"
resources.QUIET_SECONDS = 0
# Nor does any admission a test takes depend on how busy this Mac's CPU reads (vocaro/queuekeeper#211). At or above
# its CPU limit a Mac admits only its first job, and the suite runs inside a gate that keeps the CPU busy: a test's
# second admission would wait for a reading under the limit, and Macs that read one CPU would be chosen by its noise.
# So the limit is one no reading reaches. A test of the limit sets its own, and one of the default or of a limits
# file removes this, since a limit's variable overrides both.
os.environ["HEAVY_BUSY_LIMIT"] = "1000"
# Nor does any lane or admitted command a test runs wait for, or stop for, this Mac's free disk space
# (vocaro/queuekeeper#162): the suite runs on whatever this Mac has free, which says nothing of the code it tests. A test
# of either floor sets its own.
os.environ["QUEUEKEEPER_START_FREE_GB"] = os.environ["QUEUEKEEPER_RUN_FREE_GB"] = "0"
# Nor does `qk disk` shorten its idle limits for this Mac's free space (vocaro/queuekeeper#377): a test of the
# pressure sets its own trigger and goal.
os.environ["QUEUEKEEPER_DISK_LOW_GB"], os.environ["QUEUEKEEPER_DISK_GOAL_GB"] = "0", "100"
os.environ["QUEUEKEEPER_CRASH_DIALOG_RECORD"] = str(ROOT / "crash-dialog.json")
# No lane a test runs reads this Mac's real crash reports for a simulator's system process (vocaro/queuekeeper#12): a
# test that needs one writes it in a folder of its own and names that.
os.environ["QUEUEKEEPER_DIAGNOSTIC_REPORTS"] = str(ROOT / "diagnostic-reports")
# A crash-alert press gives its own expected text to osascript. Strip any inherited value from the tests.
os.environ.pop("QUEUEKEEPER_CRASH_REPORT_TEXT", None)
os.environ['QUEUEKEEPER_DEVICE_LOG_WATCH'] = "off"
os.environ['QUEUEKEEPER_QUIT_OPENED_APPS'] = "off"
os.environ['QUEUEKEEPER_FINDER_WINDOWS'] = "off"
os.environ.pop('QUEUEKEEPER_FINDER_ENDPOINT', None)
# Nor does any command a test runs start an upkeep of the device record apart from itself (queuekeeper_mobile.upkeep,
# vocaro/queuekeeper#230), nor does an upkeep a test runs post a banner on this Mac for the owner
# (queuekeeper_mac_desktop.owner_notice, vocaro/queuekeeper#174). A test of either clears it.
os.environ['QUEUEKEEPER_DEVICE_UPKEEP'] = "off"
os.environ['QUEUEKEEPER_OWNER_NOTICE'] = "off"
# Nor does an owner's shortened grace before that upkeep puts his notifications back, set for a check on a real device,
# reach a test, which sets its own.
os.environ.pop('QUEUEKEEPER_DEVICE_RESTORE_GRACE', None)
# Nor does any host identity or lane receipt a test makes read this Mac's scroll-bar setting and HID devices, a second
# of ioreg each time (#229): it reads the setting unset and no pointing device. A test of the reading sets its own.
(ROOT / "scroll-bars.json").write_text(json.dumps({
    "defaults": [1, "", "Error: Could not find key 'AppleShowScrollBars' in domain 'kCFPreferencesAnyApplication'.\n"],
    "ioreg": [0, "", ""]}))
os.environ[offload_host.SCROLL_BARS_RECORDING] = str(ROOT / "scroll-bars.json")
# Give each test lane a synthetic display report to keep system_profiler off the physical host.
(ROOT / "displays.json").write_text(json.dumps({"SPDisplaysDataType": [{"spdisplays_ndrvs": [{
    "_name": "Test display", "spdisplays_online": "spdisplays_yes", "spdisplays_main": "spdisplays_yes",
    "_spdisplays_pixels": "2560 x 1440", "_spdisplays_resolution": "2560 x 1440",
}]}]}))
os.environ[offload_host.DISPLAY_RECORDING] = str(ROOT / "displays.json")
# A "display": true lane's watch reads its display awake, so that no test reads or wakes this Mac's real display.
os.environ["QUEUEKEEPER_DISPLAY_POWER_RECORDING"] = "awake"
# Nor does any `doctor` or `queue doctor` a test runs read this Mac's memory, which the suite's own load can leave short
# (vocaro/queuekeeper#215): it reads 64 GB, no swap, normal pressure and no process. A test of the reading clears it.
(ROOT / "host-health.json").write_text(json.dumps({"memoryBytes": 64 * 1024 ** 3, "swapUsedBytes": 0, "swapTotalBytes": 0,
                                                   "memoryLevel": 1, "largest": []}))
os.environ[offload_host.HEALTH_RECORDING] = str(ROOT / "host-health.json")
# Nor does any `devices status`, `doctor` or health reading a test makes list this Mac's devices with devicectl, or
# read the owner's device record and write what it read beside it (vocaro/queuekeeper#211): it reads that this Mac
# lists none, in a record of its own that holds nothing. A test of the reading or the record names its own.
(ROOT / "device-listing.json").write_text(json.dumps({"result": {"devices": []}}))
os.environ["QUEUEKEEPER_DEVICE_LISTING"] = str(ROOT / "device-listing.json")
# Nor does any list this Mac's Android devices with adb: it reads that adb lists none. A test of the reading names
# its own listing.
(ROOT / "adb-listing.txt").write_text("List of devices attached\n\n")
os.environ["QUEUEKEEPER_ADB_LISTING"] = str(ROOT / "adb-listing.txt")
# Nor does any device pass or notification shortcut a test runs ask this Mac's CoreDeviceService whether it answers for
# a device (core_device, vocaro/queuekeeper#227): it reads that it does. A test of the probe clears it.
os.environ["QUEUEKEEPER_DEVICE_PROBE"] = "off"
# The record refuses a place a restart empties, which ROOT is when TMPDIR is /private/tmp.
RECORDS = ROOT
if RECORDS == Path("/private/tmp") or Path("/private/tmp") in RECORDS.parents:
    RECORDS = Path(tempfile.mkdtemp(prefix="queuekeeper-test-devices-", dir=subprocess.check_output(
        ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())).resolve()
    atexit.register(lambda owner=os.getpid(), kept=RECORDS: os.getpid() == owner and shutil.rmtree(kept, True))
os.environ["QUEUEKEEPER_DEVICE_RECORD"] = str(RECORDS / "devices" / "device-handoff.json")


FIX_HOSTS = cli.fix_hosts


def quiet_crash_alerts(module):
    """No reach to the host's crash-report setting or its screen's alerts (#118): a foreground run a test makes reads
    DialogType unset and no alert, and changes nothing."""
    module.run = lambda command, environment=None: "" if command[0] == "osascript" else None
    module.change = lambda value: True


def quiet_notification_center(module):
    """No reach to the screen's Notification Center windows (#204): a foreground run a test makes on another Mac finds
    none, and closes nothing."""
    module.run = lambda command, environment=None: "[]" if command[:3] == ["osascript", "-l", "JavaScript"] else None


def quiet_opened_apps(module):
    """No app on this Mac is quit (vocaro/queuekeeper#104): a foreground run a test makes reads no running app, so it
    finds none it opened, and asks none to quit."""
    module.run = lambda command, environment=None: "[]" if command[-1] == module.LIST_SCRIPT else None
    module.alive = lambda pid: False


def quiet_device_notifications(module):
    """No reach to a paired device's Focus (#144): a reservation a test makes that would run the owner's notification
    shortcuts finds devicectl unable to open Shortcuts."""
    module.run = lambda command: (None, "tests never reach a device")


# The stand-ins of plugin modules: {module name: what replaces its reach to the host}. Each is applied as soon as the
# module has run, before anything can call into it, so no choice of fixtures leaves it out; a test of one of these
# functions replaces the stand-in again. The plugins are named, never imported here, so this registers none of them.
GUARDS = {
    "queuekeeper_mac_desktop.crash_alerts": quiet_crash_alerts,
    "queuekeeper_mac_desktop.notification_center": quiet_notification_center,
    "queuekeeper_mac_desktop.opened_apps": quiet_opened_apps,
    "queuekeeper_apple.device_notifications": quiet_device_notifications,
}


class Guarding(importlib.abc.MetaPathFinder):
    """Apply a GUARDS stand-in as part of its module's import, a reload of it among them."""
    # A consumer's suite may run this file a second time under another name; neither finder asks the other.
    queuekeeper_guarding = True

    def find_spec(self, name, path=None, target=None):
        if name not in GUARDS: return None
        for finder in sys.meta_path:
            if getattr(finder, "queuekeeper_guarding", False) or not hasattr(finder, "find_spec"): continue
            spec = finder.find_spec(name, path, target)
            if spec is None: continue
            run = spec.loader.exec_module

            def exec_module(module, run=run, guard=GUARDS[name]):
                run(module)
                guard(module)

            spec.loader.exec_module = exec_module
            return spec
        return None


sys.meta_path.insert(0, Guarding())
# A consumer's suite may have imported a plugin before it ran this file.
for imported, stand_in in GUARDS.items():
    if imported in sys.modules: stand_in(sys.modules[imported])

# Nor does any reach check a test makes in this process ask macOS which process is responsible for it
# (remote.responsible_for): run by a queue worker whose session ended, every test of an unreachable other Mac would
# read that its own process has lost Local Network access. A test of it calls RESPONSIBLE_FOR.
# Nor does one in a queuekeeper a test starts, such as the qk run of a lane a test's queue worker gates: it reads an
# answer that macOS does not say (remote.RESPONSIBLE). Asked of macOS there, eight tests of the merge queue failed in
# the queue's own gate on 2026-11-17, which a worker whose session had ended ran on its own Mac
# (vocaro/queuekeeper#220).
def RESPONSIBLE_FOR(pid):
    """What macOS answers of pid, whatever this module set for the queuekeepers a test starts."""
    kept = os.environ.pop(remote.RESPONSIBLE, None)
    try: return ASKED_OF_MACOS(pid)
    finally:
        if kept is not None: os.environ[remote.RESPONSIBLE] = kept


ASKED_OF_MACOS = remote.responsible_for
remote.responsible_for = lambda pid: None
os.environ[remote.RESPONSIBLE] = "unsaid"

# Nor does any queuekeeper a test runs, in this process or a child, start the evidence offload's background retry,
# which would offer this Mac's real evidence archives to the real Mac of the farm. A test
# of retry_soon clears it.
os.environ["QUEUEKEEPER_EVIDENCE_RETRY"] = "off"

# Nor does any heavy run a test makes here, in this process or a child, reap this Mac first (cli.reap_here), which
# would shut down its stale pool simulators and release its dead pool reservations. A test
# of the reap clears it.
os.environ[cli.REAP_SWITCH] = "off"

# Nor does any run a test makes add a pinned checkout to this Mac's own (offload_host.pinned_checkout): each is made
# in this process's private directory. The pin set of a run the suite was started from inside is removed, since a
# test's own run makes its own (pins).
os.environ[offload_host.PINS_DIRECTORY] = str(ROOT / "pins")
os.environ.pop(offload_host.PIN_VARIABLE, None)


# Nor does any test reach a real Mac by a name it gives its farm (vocaro/queuekeeper#231). A test that writes a Mac named
# worker into its farm and leaves a remote call unpatched reached the real other Mac from the owner's workstation,
# where the name resolves, and failed on worker itself, where it does not: two RoutingTests passed on one Mac and were
# sent back from the other (vocaro/queuekeeper#228). So every Mac fails such a test as worker did. An ssh stand-in
# is first on PATH, for this process and every queuekeeper a test starts: `ssh -G` answers as for a name no
# ~/.ssh/config names, and every connection fails as one to a name that does not resolve, in ssh's own words; so does
# git over ssh. A dns-sd stand-in lists no Mac offering ssh over Bonjour, so no rename is found. In this process no
# name but this Mac's own resolves (UNRESOLVED), as remote.connection reads it. A test of a farm Mac fakes the call it
# makes, or puts its own stand-in before these; a test of resolution itself calls RESOLVE, the real getaddrinfo.
STAND_INS = ROOT / "no-farm"
STAND_INS.mkdir()
executable(STAND_INS / "ssh", """#!/bin/sh
# tests/host_isolation.py's ssh: no test reaches a real Mac (vocaro/queuekeeper#231).
if [ "$1" = "-G" ]; then
    printf 'hostname %s\\nport 22\\naddressfamily any\\n' "${2##*@}"
    exit 0
fi
while [ $# -gt 0 ]; do
    case "$1" in
        -[BbcDEeFIiJLlmOoPpQRSWw]) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
echo "tests/host_isolation.py: a test reaches no real Mac; fake this connection (vocaro/queuekeeper#231)" >&2
echo "ssh: Could not resolve hostname ${1##*@}: nodename nor servname provided, or not known" >&2
exit 255
""")
# A gh stand-in fails too, and says which test called it (vocaro/queuekeeper#405): a test that runs code calling gh and
# forgets to stub it would otherwise reach GitHub as the owner, against whatever repository its origin names. The test's
# id is in QUEUEKEEPER_CURRENT_TEST, which the TestCase.run wrapper below sets. A test of gh puts its own stand-in before
# this one, and no token reaches a gh it starts.
CURRENT_TEST = "QUEUEKEEPER_CURRENT_TEST"
executable(STAND_INS / "gh", """#!/bin/sh
# tests/host_isolation.py's gh: no test reaches GitHub (vocaro/queuekeeper#405).
echo "tests/host_isolation.py: test ${QUEUEKEEPER_CURRENT_TEST:-<unknown>} ran the real gh ($*); stub it, or put a fake gh first on PATH (vocaro/queuekeeper#405)" >&2
exit 1
""")
for variable in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"): os.environ.pop(variable, None)
_run = unittest.TestCase.run


def _named_run(self, *arguments, **options):
    kept = os.environ.get(CURRENT_TEST)
    os.environ[CURRENT_TEST] = self.id()
    try: return _run(self, *arguments, **options)
    finally:
        if kept is None: os.environ.pop(CURRENT_TEST, None)
        else: os.environ[CURRENT_TEST] = kept


unittest.TestCase.run = _named_run
executable(STAND_INS / "dns-sd", "#!/bin/sh\n# tests/host_isolation.py's dns-sd: no Mac offers ssh (vocaro/queuekeeper#231).\nexit 0\n")
os.environ["PATH"] = os.pathsep.join([str(STAND_INS), *[entry for entry in os.environ.get("PATH", "").split(os.pathsep)
                                                       if entry and entry != str(STAND_INS)]])

RESOLVE = socket.getaddrinfo
LOCAL_NAMES = {None, "", "localhost", "localhost."}
UNRESOLVED = "nodename nor servname provided, or not known"


def resolved(host, *arguments, **options):
    """getaddrinfo for this Mac's own names and numeric addresses; any other name does not resolve here."""
    name = host.decode() if isinstance(host, bytes) else host
    if name not in LOCAL_NAMES and not name.lower().endswith(".localhost"):
        try: ipaddress.ip_address(name.split("%")[0])
        except ValueError: raise socket.gaierror(socket.EAI_NONAME, UNRESOLVED) from None
    return RESOLVE(host, *arguments, **options)


socket.getaddrinfo = resolved


def unfixed(root, hosts):
    hosts.pop("runtimesDiffer", None)
    return {**hosts, "reaped": [], "deletedDefaults": []}


cli.fix_hosts = unfixed


# What this module sets in the environment, which every process a test starts carries when it inherits that environment.
ISOLATION = {name: os.environ[name] for name in (
    "HOME", "HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE", "TART_HOME", "HEAVY_QUIET_SECONDS", "HEAVY_BUSY_LIMIT", "QUEUEKEEPER_START_FREE_GB",
    "QUEUEKEEPER_RUN_FREE_GB", "QUEUEKEEPER_DISK_LOW_GB", "QUEUEKEEPER_DISK_GOAL_GB",
    "QUEUEKEEPER_CRASH_DIALOG_RECORD", "QUEUEKEEPER_DIAGNOSTIC_REPORTS", 'QUEUEKEEPER_DEVICE_LOG_WATCH', offload_host.SCROLL_BARS_RECORDING,
    offload_host.DISPLAY_RECORDING, "QUEUEKEEPER_DISPLAY_POWER_RECORDING", offload_host.HEALTH_RECORDING, "QUEUEKEEPER_EVIDENCE_RETRY", cli.REAP_SWITCH, offload_host.PINS_DIRECTORY, 'QUEUEKEEPER_QUIT_OPENED_APPS', 'QUEUEKEEPER_DEVICE_UPKEEP',
    'QUEUEKEEPER_OWNER_NOTICE', 'QUEUEKEEPER_FINDER_WINDOWS', TOLD,
    remote.RESPONSIBLE, "QUEUEKEEPER_DEVICE_LISTING", "QUEUEKEEPER_ADB_LISTING", "QUEUEKEEPER_DEVICE_PROBE",
    "QUEUEKEEPER_DEVICE_RECORD")}


# The prefixes of the toolkit's variables, and those of them this module lets a test inherit, each with why that is
# safe. A variable a run sets for the commands it starts reaches the suite whenever the suite is one of them, on any
# Mac: on 2026-11-12 another Mac's dispatch had unlocked the real keychain, and a test of a password that cannot
# unlock it failed there every time and passed here (vocaro/queuekeeper#46). So test_host_isolation fails when what
# this module leaves holds one that it neither set (ISOLATION) nor lists here, and it plants every such variable the
# toolkit's code names to find one: a new variable is cleared above, or listed here with its reason. A variable of
# another name is found where the code writes it into an environment it gives a child (test_host_isolation's
# child_variables), and planted and listed the same way.
PREFIXES = ("QUEUEKEEPER_", "HEAVY_")
OWNER_LIMIT = "the owner's override of an admission limit or interval, which no run sets for the commands it starts"
OWNER_PATH = "a path the owner or a test names, which no run sets for the commands it starts"
OWNER_SWITCH = "the owner's own switch, which no run sets for the commands it starts"
ONE_TOOL = ("set only in the environment of one git, gh or Android SDK command the toolkit starts, never in a run's "
            "or a dispatch's command, so no suite inherits it from a run")
INHERITED = {
    **dict.fromkeys(("GIT_INDEX_FILE", "GIT_SSH_COMMAND", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS", "GIT_AUTHOR_NAME",
                     "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GH_PROMPT_DISABLED",
                     "GH_NO_UPDATE_NOTIFIER", "GCM_INTERACTIVE", "ANDROID_HOME", "ANDROID_AVD_HOME", "JAVA_HOME"), ONE_TOOL),
    **dict.fromkeys(("HOMEBREW_LOGS", "XDG_CONFIG_HOME"), "tools/release.py sets these for `brew` alone, and its tests run a "
                                                          "stand-in for it"),
    "PATH": "the owner's search path, which this module puts its stand-ins before; a run adds to it only folders of "
            "the same tools (the Android SDK's, the Apple plugin's shims), and a test that runs a tool puts its own first",
    "PYTHONPATH": "the composition of the checkout under test (checkout.activate), which pythonpath reads on purpose so "
                  "that a test's Python child imports the same code",
    "PYTHONPYCACHEPREFIX": "a dispatch names the farm Mac's bytecode cache (offload_host.bytecode_aside) for the work it "
                           "runs, a gate among it, so that no __pycache__ is left in the checkout it placed; it changes "
                           "no result, and a test that checks where bytecode goes clears it itself, as "
                           "test_support.remote_farm does",
    **dict.fromkeys(("HEAVY_SLOTS", "HEAVY_SLOTS_MAX", "HEAVY_SETTLE_SECONDS", "HEAVY_QUIET_LIMIT",
                     "HEAVY_POLL_SECONDS", "HEAVY_RECOVER_SECONDS", "HEAVY_PLACE_SECONDS"), OWNER_LIMIT),
    **dict.fromkeys(("QUEUEKEEPER_APP_STORE", "QUEUEKEEPER_SCREEN_IOREG", "QUEUEKEEPER_JACOCO_CLI"), OWNER_PATH),
    **dict.fromkeys(("QUEUEKEEPER_VISIBILITY", "QUEUEKEEPER_PREPUSH", "QUEUEKEEPER_UNITY_OPEN", "QUEUEKEEPER_UNITY_QUIET"),
                    OWNER_SWITCH),
    **dict.fromkeys(("QUEUEKEEPER_GUEST_SECRETS", "NO_PROXY"),
                    "a disposable VM's bootstrap sets these for the lane of a run whose operator approved its network, never "
                    "on a Mac, and Queuekeeper's own suites are no such lane"),
    "LLVM_PROFILE_FILE": "qk apple xctest --record-map names where the instrumented test processes it starts write their "
                         "profiles, for the function map (vocaro/queuekeeper#491); it is set for that command's own "
                         "children only, never for a run's, so no suite inherits it",
    cli.parallel.SHARD_VARIABLE: "qk unittest's mark on the test processes it starts, which this module reads above to "
                                 "know the run is accounted for; a suite a test starts gets the mark from its own qk unittest",
    cli.parallel.REPORT_VARIABLE: "where a test process of qk unittest writes what unittest's result held; qk unittest "
                                  "sets it for that process alone, which removes it before a test module loads",
    **dict.fromkeys(("QUEUEKEEPER_FUNCTION_MAP", "QUEUEKEEPER_FUNCTION_MAP_ROOT", "QUEUEKEEPER_FUNCTION_MAP_CLASS",
                     "QUEUEKEEPER_FUNCTION_RECORDER"),
                    "a run of qk unittest --record-map sets them so that its test processes, and every Python process "
                    "they start, record which functions and files each test class uses (function_recorder); clearing them "
                    "here would leave a class's children unrecorded, and a suite a test starts inherits them only to "
                    "record for the class that started it"),
    "QUEUEKEEPER_FOLLOWED_ROOT": "bin/qk sets it only to hand over to the checkout QUEUEKEEPER_ROOT names, which takes "
                                 "it out before it runs anything, so no command it starts inherits it",
    "QUEUEKEEPER_LAUNCHER_PYTHON": "scripts/qk and bin/qk set it only to run themselves again under another Python, and "
                                   "take it out before they run anything, so no command they start inherits it",
    "QUEUEKEEPER_LAUNCHER_QK": "scripts/qk sets it only to hand over to the installed qk, and both launchers take it out "
                               "before they run anything, so no command they start inherits it",
}


def reduced(variables=(), **more):
    """An environment of only variables and more, for a process a test starts with less than its own environment,
    which still carries ISOLATION; variables and more win over it.

    A bare `env={...}` drops ISOLATION. On 2026-11-12 three tests started `qk unittest` with only PATH and a limit,
    and each stand-in suite asked this Mac's real admission for a slot and waited behind another project's gate
    (vocaro/queuekeeper#45). test_host_isolation fails a test module that starts qk with an environment that is
    built neither from os.environ nor by this, unless the command passes --unadmitted.

    A run that records which functions each test class uses (qk unittest --record-map) has its variables carried
    too, with the folder that starts the recording on PYTHONPATH, so that a Python process started with this is traced
    for the class that started it and not left to run that class always (function_recorder)."""
    recording = {name: os.environ[name] for name in ("QUEUEKEEPER_FUNCTION_MAP", "QUEUEKEEPER_FUNCTION_MAP_ROOT",
                                                     "QUEUEKEEPER_FUNCTION_MAP_CLASS", "QUEUEKEEPER_FUNCTION_RECORDER")
                 if name in os.environ}
    if "QUEUEKEEPER_FUNCTION_MAP" in recording: recording["PYTHONPATH"] = recording["QUEUEKEEPER_FUNCTION_MAP"]
    return {**ISOLATION, **recording, **dict(variables), **more}


RECORDING = ("QUEUEKEEPER_FUNCTION_MAP", "QUEUEKEEPER_FUNCTION_MAP_ROOT", "QUEUEKEEPER_FUNCTION_MAP_CLASS",
             "QUEUEKEEPER_FUNCTION_RECORDER")


@contextlib.contextmanager
def unrecorded():
    """Without the variables that make a run of qk unittest --record-map trace the Python processes a test starts, for a
    test that counts what such a process does or is refused (a sandbox's log): the files the tracing writes would
    count as its own. The class that uses it is traced no further, and the recording marks it so (function_recorder)."""
    with unittest.mock.patch.dict(os.environ):
        folder = os.environ.get("QUEUEKEEPER_FUNCTION_MAP")
        for name in RECORDING: os.environ.pop(name, None)
        if folder and "PYTHONPATH" in os.environ:
            kept = [path for path in os.environ["PYTHONPATH"].split(os.pathsep) if path != folder]
            if kept: os.environ["PYTHONPATH"] = os.pathsep.join(kept)
            else: del os.environ["PYTHONPATH"]
        yield


def pythonpath():
    """The source composition explicitly supplied to this test process."""
    return os.environ.get("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src/python"))
