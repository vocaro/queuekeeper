"""Another Mac's side of `qk remote`, sent over SSH and run there by that Mac's own Python.

It imports nothing from the toolkit, because it runs before the toolkit is checked out there,
and Python 3.9, a Mac's system Python, runs it. It looks nothing up by a computed name either: a plan is sent
only the functions that main reads by name (remote.plan_program). It claims a persistent checkout of the project,
places the dispatched commits, and runs `qk run` or `qk admit` there under another Mac's
own heavy-work admission, with its device record deferring physical devices to the sending Mac's
and the run given the reservations it carries. Standard output carries framed lines: `O` for
output, `L` for the lane's log as it grows, then, once the work has ended, an `F` naming each file the plan asks back,
such as a lane group's lanes' logs and receipts, followed by `D` lines of its bytes in base64, and
a closing `R` with the result as JSON. Standard input carries the dispatcher's words, a line each: `stop` stops
the run as a stop signal stops a local one, `attached` says the dispatcher heard the run start, and `received`
that it has the result. A plan with `detach` keeps every frame in a journal here, which an opening `J` announces
(Journal), and once the dispatcher has said `attached`, the end of standard input is a lost connection, not a stop:
the run goes on, for at most `detach`'s seconds more, and `{"reattach": ...}`, on a later connection, sends the
journal from its start and follows it; with `"stop"`, it stops that one run instead, for a dispatcher proven dead
(remote.stop_dead_dispatches). Without a journal, or before `attached`, that end stops the run, whether a stop,
the dispatcher's death or a dropped connection sent it, and so does the plan's `silence`
seconds with no heartbeat, which is all that a Mac that crashed sends. A journaled run the
dispatcher has heard start is never stopped by silence: a sleeping Mac is silent too. Given `{"toolchain": DEVELOPER_DIR}`
instead of a plan, it prints the Mac's identity (with the Xcode there), device record and local diagnostics for
`qk doctor`; given `{"images": ...}`, `{"receive": ...}` or `{"deleteRuntime": ...}`, which the Apple plugin's
own host program now answers, it refuses them (MOVED_REQUESTS); given `{"leftovers": ROOT}`,
it lists the processes left over from runs there, which `qk remote` prints before it sends work,
and with `"advertise"` names as refs the commits the named repositories' checkouts hold, so that
the push that follows sends only what they lack, and with `"reap"` first shuts down the stale pool
simulators that census finds (reap), and with `"toolkitCheckout"`, alone too, fast-forwards this Mac's
own toolkit checkout to origin/main when it can, and says why not when it cannot (update_toolkit);
given `{"device": ...}`, what there may still use a physical device a run was given, for
`devices recover`; given `{"keychain": PATH}`, the Mac's name and whether that keychain file is
there, for `qk keychain recover`; given `{"keepUnlocked": ...}`, at the owner's terminal, it asks for
the login keychain's password and keeps it for runs to unlock that keychain with, for `qk keychain
keep-unlocked`; given `{"foreground": true}`, what the Mac observes of its readiness for foreground work
started over SSH and who holds its mac-foreground, for `qk remote foreground`; given `{"pressure": true}`, its
CPU's busy share, the limit admission sets on it and its memory pressure, for the merge queue's settle wait;
given `{"capacity": true}`, its spare capacity for heavy work, which `qk run` reads on the Macs
before it chooses one (remote.spare); given `{"admissionLog": SINCE}`, its admission log's lines from
SINCE, an epoch time, for `qk admissions usage`; given `{"waitLog": SINCE}`, the lines of its history of lanes' waits
that ended from SINCE, for `qk admissions waits` (wait_log); given `{"admissionsNow": 1}`, who holds and who waits for its
admission now, for `qk admissions now` (admissions_now); given `{"screen": true}`, whether its console screen is locked, for
`qk host screen --remote` (screen); given `{"checkpointHold": STEP}`, one step of a checkpoint hold on its copy of
the farm's holds, for `qk checkpoint-hold` (checkpoint_hold); given `{"activeLanding": ID}`, whether a queue for that
push destination is active on this Mac; given `{"zshLines": "add"}`, it adds to ~/.zshenv the lines its zsh lacks, and
with any other value only names them, for `qk farm setup` (add_zsh_lines).
"""
import base64
import contextlib
import ctypes
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import hashlib
import fcntl
import getpass
import glob
import json
import math
import os
from pathlib import Path
import plistlib
import pwd
import re
import select
import shlex
import shutil
import signal
import subprocess
import stat
import sys
import tempfile
import threading
import time

# Seconds between reports while every checkout is in use, and before waiting for one gives up.
REPORT_SECONDS, CLAIM_TIMEOUT = 300, 5400
# How long a claim waits at a time for the heavy-work queue's coordination lock, which admission holds for a moment.
COORDINATION_SECONDS = 10
FARM_ROOT, CHECKOUTS = "Development/queuekeeper-farm", 4
# Seconds the output of a finished command may take to drain: a descendant can hold the pipe.
DRAIN_SECONDS = 5
# Seconds between readings of a lane's wait record (relay_wait); admission rewords it at most once a poll.
WAIT_POLL = 0.5
# Reuse the wait stream for coarse work observations without journaling a timing frame every poll.
WORK_OBSERVATION_SECONDS = 30
# Bytes of a file sent back in one D line, before base64.
FILE_CHUNK = 48 << 10
# Requests an earlier offload_host.py answered that a plugin's own host program now answers, by that plugin: the
# Apple plugin's runtime images, their delete and their receive (queuekeeper_apple/simulators/runtime_host.py).
# One sent here, by an older plugin, is refused (refused_request) rather than run as a plan.
MOVED_REQUESTS = {"images": "the Apple plugin", "deleteRuntime": "the Apple plugin", "receive": "the Apple plugin"}
# Where heavy-work admission keeps its guard and its log, as resources.py names them, which this
# file cannot import: the guard beside the legacy gate lock, and the log's two generations, older
# first, in the account's durable state unless HEAVY_SLOT_DIR names a namespace of its own.
GATE_LOCK = "/tmp/queuekeeper-gate-suite.lock"
GUARD_SUFFIX = ".warm-push-guard"
ADMISSION_STATE = "Library/Application Support/queuekeeper"
ADMISSION_LOGS = ("admissions.1.jsonl", "admissions.jsonl")
# How many older generations of the admission log are kept, admissions.1.jsonl the newest of them (resources.append_log).
LOG_GENERATIONS = 4
# Its history of lanes' waits beside it, previous generation first, as wait_history names them (vocaro/queuekeeper#233).
WAIT_LOGS = ("waits.1.jsonl", "waits.jsonl")
TIMING_LOGS = ("timings.1.jsonl", "timings.jsonl")
# An explicit reason a diagnostic command's nested lanes leave their passes out of timeout advice (lane_timing).
TIMEOUT_EXCLUDE_VARIABLE = "QUEUEKEEPER_TIMEOUT_CALIBRATION_EXCLUDE"
# The host's admission limits file, beside its log, and its slot files' directory: the legacy user-temp
# namespace unless HEAVY_SLOT_DIR names one, as resources.py names them (#49).
ADMISSION_LIMITS = "admission-limits.json"
SLOTS = "queuekeeper-heavy-slots"
# The queue of exclusive and whole-host requests in the slot directory, and HEAVY_PLACE_SECONDS's default, how
# long a whole-host request that last asked then keeps the guaranteed slots, as resources.QUEUE and
# resources.PLACE_SECONDS have them (historical issue 174, #186).
QUEUE, PLACE_SECONDS = "exclusive-queue.json", 180
# Each admission limit the capacity reading needs, by its key in the limits file: its environment variable,
# whether it counts slots, and its default given the cores and the guaranteed slots, as resources.LIMIT_KEYS
# has them. The two must agree: queuekeeper chooses a Mac by what each Mac's admission would admit.
LIMIT_KEYS = {
    "slots": ("HEAVY_SLOTS", True, lambda cores, slots: 3),
    "slotsMax": ("HEAVY_SLOTS_MAX", True, lambda cores, slots: max(slots, cores // 2)),
    "busyLimit": ("HEAVY_BUSY_LIMIT", False, lambda cores, slots: 90.0),
    "settleSeconds": ("HEAVY_SETTLE_SECONDS", False, lambda cores, slots: 30.0),
}
# A Mac's own settings, beside its limits file: which kinds of work it takes and which labels it has
# (mac_settings; the owner's decision of 2026-11-17, vocaro/queuekeeper#211). A file of its own, since an older
# toolkit's admission refuses a limits file with a key it does not know.
MAC_SETTINGS = "mac-settings.json"
# The kinds of work a Mac's settings may decline, by their key under "takes", each with what a message calls it.
KINDS = {"wholeHost": "whole-host gates", "exclusive": "exclusive work", "model": "model runs",
         "foreground": "foreground work"}
# What a Mac's settings may keep off it by name under "excludes", each with what a message calls it.
# A lane is named PROJECT/LANE.
EXCLUDES = {"projects": "project", "toolchains": "toolchain", "lanes": "lane"}
# A Mac's settings' key for the simulator runtimes it keeps, by build, each with its reason, and a build's form. The Apple
# plugin's host program reads them (queuekeeper_apple/simulators/runtime_host.py, vocaro/queuekeeper#729).
KEEP_RUNTIMES = "keepRuntimes"
RUNTIME_BUILD = re.compile(r"[0-9]+[A-Z][0-9]+[a-z]?")
# A label, as a Mac's settings give it and a lane names it: lowercase words joined by hyphens, as a chip is named.
LABEL = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# The simulators' devices, relative to the home: a booted device's processes name its directory.
DEVICES = "Library/Developer/CoreSimulator/Devices"
DEVICE = re.compile(r"[0-9A-F]{8}-(?:[0-9A-F]{4}-){3}[0-9A-F]{12}", re.IGNORECASE)
# The device record, relative to the home, as devices.py finds it, which QUEUEKEEPER_DEVICE_RECORD
# overrides for a test's; its key for the Mac it defers physical devices to; and the marker mobile
# writers put on physical-device entries, which this standalone reader can read without a plugin.
DEVICE_RECORD = "Library/Application Support/queuekeeper/device-handoff.json"
DEFERRED = "physicalDevicesRecordedOn"
PHYSICAL_DEVICE = "physicalDevice"
# Legacy Apple records do not mark their physical devices.
PHYSICAL = re.compile(r"[0-9A-F]{8}-[0-9A-F]{16}|[0-9A-F]{40}")
# Where a Mac keeps its users' keychain files, relative to the home, and its login keychain's file there.
KEYCHAINS = "Library/Keychains"
LOGIN_KEYCHAIN = "login.keychain-db"
# The file in qk remote's root that holds the login keychain's password, once the owner has run
# `qk keychain keep-unlocked`, from which each run unlocks that keychain in its own session.
KEYCHAIN_PASSWORD = "keychain-password"
# What SecKeychainGetStatus sets for an unlocked keychain (kSecUnlockStateStatus), and the OSStatus of
# a wrong password (errSecAuthFailed) and of a missing keychain file (errSecNoSuchKeychain).
UNLOCK_STATE, AUTH_FAILED, NO_SUCH_KEYCHAIN = 1, -25293, -25294
# How many passwords keep_unlocked asks for before it gives up, as sudo does.
PASSWORD_TRIES = 3
# The process that holds a simulator pool member's reservation, {"pid", "start"}, as
# simulators/pool.py records it when it reserves the member.
HOLDER = "holderProcess"
# The processes `qk apple simulator-pool take` was started under, nearest first, each {"pid", "start"}: the take ends as soon
# as its session has the member, and the script or session that keeps the member is one of these, so a booted member
# counts as a live run's while one of them is in that run's tree (vocaro/queuekeeper#151). A run counts only its own
# descendants, so an ancestor above the run, such as a login shell, never accounts for a member.
HOLDER_CALLERS = "holderCallers"
# Set on a reservation that holds its member only while its holderProcess runs, as a run's own pool does
# (simulators/pool.py, Pool(alone=True)), and never on `qk apple simulator-pool take`'s, whose session holds the
# member by its word once that command has ended. Only such a reservation may be released before its expected
# release (release_dead; historical issue 156).
ALONE = "heldOnlyWhileHolderRuns"
# What ps lists for an early release's census: each process's environment after its command line, which
# carries the session a command runs for (CLAUDE_CODE_SESSION_ID, CODEX_THREAD_ID, QUEUEKEEPER_DEVICE_OWNER).
PS_ENVIRONMENTS = ("ps", "-axwwE", "-o", "pid=,ppid=,uid=,lstart=,args=")
# A program inside an Xcode, such as the DTServiceHub that xcodebuild starts for a test run,
# which launchd adopts once xcodebuild has ended.
XCODE = re.compile(r"[^\s'\"]*/Xcode[^/\s'\"]*\.app/Contents/")
# The executable of an app, an XPC service or an app extension, which launchd starts when a UI test launches
# the app a run built in its checkout, as a ExampleProject Mac test run's app and its converter service were on
# 2026-11-03, which the census listed as left over.
BUNDLE = re.compile(r"[^\s'\"]*\.(?:app|xpc|appex)/Contents/MacOS/[^/\s'\"]+(?=\s|$)")
# The account's default adb server (vocaro/queuekeeper#419), as ps prints the daemon that launchd adopted.
DEFAULT_ADB_SERVER = re.compile(r"(?:[^\s'\"]*/)?adb -L tcp:5037 fork-server server --reply-fd [0-9]+")
# Characters of a leftover's command line that the census reports.
COMMAND_LIMIT = 1000
# How ps prints a process's start (lstart), with its spacing collapsed.
STARTED = "%a %b %d %H:%M:%S %Y"
# The session a device reservation or a farm Mac's pause names, when its session sets it (default_owner).
OWNER = "QUEUEKEEPER_DEVICE_OWNER"
# Where the work's Python processes keep their bytecode, under the home of the Mac they run on: not in __pycache__
# directories beside the source, which a project's .gitignore need not name and which would leave its checkout with
# changes (claim). A cache of its own keeps each process from compiling every module again, as each qk the work
# starts would (about 0.5 s of its 0.6 s). The checkout slots' fixed paths bound what they add to it; qk unittest keeps
# its tests' temporary folders out of it (parallel.own_bytecode).
BYTECODE_CACHE = "Library/Caches/queuekeeper/bytecode"


def bytecode_aside(environment):
    """The environment, given a bytecode cache apart from every checkout (BYTECODE_CACHE) in place of one that stops
    Python writing bytecode: a cache the owner's own environment names stands, and one that sets
    PYTHONDONTWRITEBYTECODE does not stop it. The work's Python keeps nothing in a checkout either way."""
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment.setdefault("PYTHONPYCACHEPREFIX", str(Path.home() / BYTECODE_CACHE))
    return environment
# The refs under which a repository here names each commit a checkout of it holds. A push learns what
# another Mac has from its refs alone, and a detached checkout's HEAD is none of them, so without
# these a push sends the commit's whole history.
CACHE = "refs/queuekeeper/checkouts/"
# A repository's ref for the first commit of the project its origin was written for, by which another project whose
# folder has the same name is told from it (set_origin).
ORIGIN_PROJECT = "refs/queuekeeper/origin-project"
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# Seconds a pool simulator's launchd_sim must have run before reap may shut it down.
REAP_AFTER = 2 * 60 * 60
# Seconds one reap may take, which bounds what it adds to a dispatch; seconds it must have left to start
# another stop; seconds the check before a stop may hold the device record's lock, under the 30 another
# session's change waits for it (devices.Record); and seconds it waits for that lock.
REAP_SECONDS, REAP_STOP_SECONDS, REAP_CHECK_SECONDS, REAP_LOCK_SECONDS = 60, 20, 20, 5
# The durable log of its stops, beside the admission log, whose audit reads only admissions.
REAP_LOG = "simulator-reaps.jsonl"
# Leftovers queuekeeper stops itself (historical issue 353, stop_leftovers): the record beside each checkout slot's lock,
# SLOT.LAUNCHED, of what launchd started or adopted from the slot's build products while a run held it, and how many
# of its lines a claim keeps; how often a run samples them; the log of stops, beside REAP_LOG; the seconds a stop
# waits for a process to end after SIGTERM, and that all of one cleanup's stops may take.
LAUNCHED, LAUNCHED_KEPT, LAUNCH_SAMPLE_SECONDS = "launched.jsonl", 1000, 5
STOP_LOG, STOP_WAIT_SECONDS, STOP_SECONDS = "leftover-stops.jsonl", 5, 30
# The log of how long sessions hold the members `qk apple simulator-pool take` hands them, beside the reap log: a
# line for each take, extend, release and reap release of one, so that TAKE_HOLD (simulators/pool.py) is sized
# from measurement. A line that would take it past HOLD_LOG_LIMIT bytes first makes it
# the previous generation, as the admission log does, so the two stay within twice it.
HOLD_LOG, PREVIOUS_HOLD_LOG, HOLD_LOG_LIMIT = "simulator-holds.jsonl", "simulator-holds.1.jsonl", 4 << 20
# The log of listings (`listing`) that took SLOW_LISTING_SECONDS or more, beside the reap log, kept as HOLD_LOG is,
# and how many processes one line names at most in each of its lists. A `ps -axww ... args=` listing of every
# process took over a minute beside the Swift lanes at a gate's start on 2026-11-10, where it normally takes under
# a second, and was not reproduced by load alone; each line records what it could have waited on
# (historical issue 386).
SLOW_LISTING_SECONDS, SLOW_LISTING_KEPT = 5, 40
SLOW_LISTING_LOG, PREVIOUS_SLOW_LISTING_LOG, SLOW_LISTING_LIMIT = "slow-listings.jsonl", "slow-listings.1.jsonl", 1 << 20
SLOW_CENSUS_LIMIT = 1 << 20
LISTING_DIAGNOSTIC_SECONDS = 3
# A SIGKILL cannot reap a process waiting uninterruptibly in the kernel. Do not start another identical listing
# in this process until its killed predecessor has left the kernel (#76).
_listing_reaps_lock = threading.Lock()
_listing_reaps = {}
# Set on the reservation `qk apple simulator-pool take` makes, never a run's own (ALONE), naming the pool, so that
# reap logs its release in HOLD_LOG.
TAKEN = "takenFromPool"
# What a plugin reaps with: each (root, pools, dry_run, scan, listed, begin, clock) -> reap's report for its
# platform's stale devices, appended here by a plugin's own code, which `reap` below asks. Another Mac's program has
# the plugin's code added to it before the request (plugins.HOST_EXTENSIONS, remote.host_program).
REAPERS = []
# The toolkit's own checkout on each Mac, relative to its home, which update_toolkit keeps at origin/main
# there; and the shell words that run the Apple plugin's `qk devices` from any folder
# on any Mac: that checkout's own launcher, which puts its plugins on the import path, with that checkout as the
# project, which declares the plugin. `python3 -m queuekeeper_mobile.devices` finds no such module outside a
# process qk started, since the plugins left src/python (vocaro/queuekeeper#167).
TOOLKIT_CHECKOUT = "Development/queuekeeper"
QK_DEVICES = f"python3 ~/{TOOLKIT_CHECKOUT}/bin/qk --project ~/{TOOLKIT_CHECKOUT} devices"
# The repository that keeps each release a package manager installed for the account, and the file such an installed
# folder holds (queuekeeper.packaged, which this file cannot import).
INSTALLED_STORE = "Library/Application Support/queuekeeper/installed/queuekeeper"
INSTALLED_MARKER = "queuekeeper-install.json"
CHECKOUTS_VARIABLE = "QUEUEKEEPER_CHECKOUTS_DIR"


def installed_store(home=None):
    return (Path.home() if home is None else Path(home)) / INSTALLED_STORE


def checkout_directory(home=None):
    """The shared checkout directory on this Mac, defaulting to Development under its home."""
    home = Path.home() if home is None else Path(home)
    named = os.environ.get(CHECKOUTS_VARIABLE)
    if not named: return home / "Development"
    path = Path(named)
    if not path.is_absolute(): raise ValueError(f"{CHECKOUTS_VARIABLE} must be an absolute path")
    return path
# Where a Mac keeps the checkouts runs are pinned to, under the home: NAME/COMMIT/NAME for each folder a project's
# plugins load from and each commit a run pinned it at, with NAME/COMMIT.ready beside one that is whole
# (pinned_checkout); the days one stays unused before it is pruned; and the variable that carries a run's pin set to
# every qk command under it, {NAME: {"commit", "root"}} as JSON (pins).
PINS, PIN_READY, PIN_DAYS, PIN_VARIABLE = "Development/queuekeeper-pins", ".ready", 7, "QUEUEKEEPER_SIBLINGS"
# The variable naming another directory for them than the home's, which the test suite sets so that no test adds
# a checkout to the Mac's own (tests/host_isolation.py).
PINS_DIRECTORY = "QUEUEKEEPER_PINS_DIR"
# Seconds one update_toolkit may take in all, the bound it adds to the connection that prepares a dispatch,
# and at most for its fetch; and its lock beside another Mac's repositories, under ROOT.
UPDATE_SECONDS, UPDATE_FETCH_SECONDS = 40, 25
# Seconds its ps and its lsof each have at least, whatever is left of that bound: under load, the git steps
# before them used nearly all of it, and a ps given the last second listed nothing.
UPDATE_LISTING_SECONDS = 10
UPDATE_LOCK = "toolkit-update.lock"

# The journals of dispatches a connection's end does not stop, under qk remote's root, each in a directory named
# for its dispatch; the frames in one, and the file a later connection's stop leaves there for the run.
JOURNALS, FRAMES, STOP_FILE = "dispatches", "frames", "stop"
DISPATCH_CONTROLS = "dispatch-controls"
# The marker a withdrawal leaves in a journal's directory for the run's warden, which answers in the second file; the
# seconds the withdrawal waits for that answer, and the seconds its `qk admissions withdraw` here may take.
WITHDRAW_FILE, WITHDRAWN_FILE, WITHDRAW_SECONDS, WITHDRAW_COMMAND_SECONDS = "withdraw", "withdrawn", 50, 40
# What an older run answers while it waits for a checkout or prepares one, when it cannot be withdrawn yet.
NOT_STARTED = "the run has not started a command yet"
NO_RECEIPT = "no durable withdrawal receipt was found"
DISPATCH_WITHDRAWALS = "dispatch-withdrawals"
# Seconds a withdrawal that finds no request in this Mac's queue gives a run waiting for the screen to answer it
# (screen_withdrawal), more than the 10 the foreground's wait leaves between two looks.
SCREEN_WITHDRAW_SECONDS = 15
DISPATCH_ID = r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{8}"
# Seconds an uncollected journal stays: past any run's bound, for a dispatcher that never came back.
JOURNAL_KEPT = 7 * 24 * 60 * 60
# Seconds the end of a run waits on a connection that takes no bytes, and then for the dispatcher's `received`.
# The journal holds what they did not carry, for a later connection, so neither wait need cover a slow Mac.
JOURNAL_STALL_SECONDS, RECEIVED_SECONDS = 30, 10
# Seconds a run stopped with nobody attending has between SIGTERM and SIGKILL: queuekeeper's own stop of a foreground
# run takes up to about 190 s of LINGER and FOREGROUND_KILL_AFTER (processes.py), and nobody is left to close it.
OVERRUN_KILL_SECONDS = 300
# The longest watch goes without looking at the clock for the dispatcher's silence.
WATCH_SECONDS = 5

_output = threading.Lock()
_stop = threading.Event()
_stop_details = {}
# The dispatcher's `attached` and `received`, and that the run outlasted its unattended bound.
_attached, _received, _overran = threading.Event(), threading.Event(), threading.Event()
# Set once the dispatcher has gone silent past the plan's bound (watch): nobody is left to read this run's output.
_silent = threading.Event()
# The run's Journal, when its plan keeps one, and when its connection ended, by time.monotonic.
_journal, _detached_at = None, None
# The command of the run's step now running (step) and the qk that starts its steps (main), which a withdrawal needs.
_step, _qk = None, None


class Refusal(RuntimeError):
    """Another Mac will not start the work, and nothing of it ran. A busy Mac cannot start
    it now; any other refusal is its configuration's, and fix says what fixing that takes."""

    def __init__(self, reason, fix=None, busy=False):
        super().__init__(reason)
        self.fix, self.busy = fix, busy


class OtherProject(Refusal):
    """The repository here that the work's folder name gives it has the origin of another project."""


# The variable naming the file into which a declining admission writes why (cli.admitted_here), and that file's
# place in the checkout. remote.DECLINED names the same variable.
DECLINED, DECLINED_NOTE = "QUEUEKEEPER_DECLINED_FILE", ".build/queuekeeper/declined.txt"
ADMISSION_OFFER = "QUEUEKEEPER_ADMISSION_OFFER"
ADMISSION_OFFER_DEADLINE = "QUEUEKEEPER_ADMISSION_OFFER_DEADLINE"
# Characters of a declining admission's reason kept: it names the request ahead and the holders of every slot.
DECLINED_LIMIT = 600


def declined_offer(path, identifier):
    """The reason explicitly recorded before admission, for this dispatch only."""
    if path is None: return None
    try: value = json.loads(path.read_text())
    except (OSError, ValueError): return None
    if not isinstance(value, dict) or value.get("offer") != identifier: return None
    reason = value.get("reason")
    return (" ".join(reason.split())[:DECLINED_LIMIT] or None) if isinstance(reason, str) else None


def declined_note(path):
    """What a declining admission wrote in path (cli.record_admission_decline), on one line, or "" for none."""
    try: return " ".join(path.read_text().split())[:DECLINED_LIMIT] if path is not None else ""
    except OSError: return ""


def command_exited(receipt, status, since, note):
    """Whether the lane whose receipt this is ran its command since that time and it exited status. `qk run` exits 75
    too when no admission came, but then writes no receipt, and an admission that declined, its own or one that a self
    lane's script asked for, leaves note (vocaro/queuekeeper#711)."""
    try:
        if receipt.stat().st_mtime < since: return False
        found = json.loads(receipt.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(found, dict) and found.get("exitStatus") == status and not declined_note(note)


def declined_reason(path):
    """Why another Mac's queue declined offered work, for the dispatcher's Busy: what its admission wrote in path,
    such as the exclusive request queued ahead that holds every later one back, or only that its queue could not
    take the work, from a toolkit that writes nothing (2026-11-12: the dispatcher saw only that, and the cause, an
    exclusive request queued there, took a look at another Mac's own admission log)."""
    said = declined_note(path)
    return f"its heavy-work queue cannot take the lane now: {said}" if said else "its heavy-work queue cannot take the lane now"


def emit(kind, data):
    """Write one framed line, unless the dispatcher has gone silent. A connection nobody reads can take a write
    and never finish it, and a result saying the run stopped would read, to a dispatcher that wakes, as the
    work's own failure; with none, that dispatcher calls the run unmeasured, as it does any lost run."""
    if not _silent.is_set(): write_frame(kind, data)


def request_stop(reason):
    """Record the first observed reason before waking the run. A disconnect often follows another stop."""
    _stop_details.setdefault("reason", reason)
    _stop.set()


def write_frame(kind, data):
    """Write one framed line: to the run's journal when it keeps one, which never waits on the network, and otherwise
    to standard output, where a closed connection is a stop, since nobody is left to read the result. A journal
    that cannot be written is one too."""
    if not data.endswith(b"\n"): data += b"\n"
    with _output:
        try:
            if _journal is not None:
                _journal.write(kind + b" " + data)
            else:
                sys.stdout.buffer.write(kind + b" " + data)
                sys.stdout.buffer.flush()
        except OSError:
            request_stop("could not write to the dispatch connection" if _journal is None
                         else "could not write the dispatch journal")


def connection_ended(reason="the dispatch connection ended"):
    """The connection to the dispatcher ended. Once the dispatcher has heard the run start and while the run keeps a
    journal, the run goes on, and later connections can collect it. Otherwise this is a stop: a dispatcher that
    never heard the run start takes it for one that never ran. Called from a signal handler, so it writes no frame."""
    global _detached_at
    if _received.is_set(): return
    if _journal is None or not _attached.is_set(): request_stop(reason)
    elif _detached_at is None: _detached_at = time.monotonic()


def write_all(data):
    """Write data to standard output's descriptor, not sys.stdout: a write blocked on a connection that has gone
    must not hold the buffered writer's lock while Python exits (see words)."""
    while data:
        data = data[os.write(1, data):]


class Left(Exception):
    """The dispatch was withdrawn before its first command started, so nothing of it may start (Start)."""


class Start:
    """Decides between a dispatch's own progress and its withdrawal, from its arrival until its first command starts.

    Until then the run has no request in this Mac's admission queue that a withdrawal could end there. One lock
    orders the two: the run enters each part before it begins it, claiming a checkout, placing commits and starting a
    command among them, and a withdrawal publishes its receipt. So a part either was entered before the withdrawal, and
    is finished but followed by no other, or never begins. Once a command was entered, admission decides instead."""

    def __init__(self, fixed=False):
        self.fixed = fixed  # An offer whose dispatcher cannot take a withdrawal for its answer.
        self.lock, self.left = threading.Lock(), threading.Event()
        self.doing, self.begun, self.over, self.dispatch = "while it was starting", False, False, None

    def enter(self, doing=None, begun=False):
        """Go on to another part of the run, or raise Left when it was withdrawn first."""
        with self.lock:
            if self.left.is_set(): raise Left()
            self.doing, self.begun = doing or self.doing, self.begun or begun

    def withdraw(self, dispatch, question):
        """Answer question, a withdrawal's file, by withdrawing the run, and return True; or leave it there and return
        False when the run cannot be withdrawn (fixed), entered a command or is over. An OSError is a withdrawal that
        could not be recorded, and the run goes on."""
        with self.lock:
            if self.fixed or self.begun or self.over: return False
            # Whoever removes the question decides it: the asker takes back one it no longer waits on.
            try: question.unlink()
            except OSError: return True
            publish_withdrawal(dispatch, self.doing)
            self.dispatch = dispatch
            self.left.set()
            return True

    def settle(self):
        """End the time in which the run can be withdrawn, and return (dispatch, what it was doing) if it was."""
        with self.lock:
            self.over = True
            return (self.dispatch, self.doing) if self.left.is_set() else None


_start = Start()


def publish_withdrawal(dispatch, doing):
    """Publish the durable receipt of a run withdrawn before it asked for admission, whole or not at all. No request
    matches its ids: the run's own Start ends it, and the receipt is for whoever asks (dispatch_withdrawal)."""
    path, start = dispatch_withdrawal_path(dispatch), output(["ps", "-p", str(os.getpid()), "-o", "lstart="])
    if not start: raise OSError("the run's own start time could not be read")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = path.with_name(f".{dispatch}.partial")
    try:
        partial.write_text(json.dumps({"schemaVersion": 1, "request": os.urandom(16).hex(), "identity": doing,
                                       "pid": os.getpid(), "start": start, **born_field(os.getpid()),
                                       "withdrawOwner": None, "dispatch": dispatch, "withdraw": "withdrawn",
                                       "while": doing}) + "\n")
        partial.replace(path)
    finally:
        with contextlib.suppress(OSError): partial.unlink()


class DispatchControl:
    """A live, connection-bound dispatch's control endpoint. Its locked file keeps no output."""

    def __init__(self, directory):
        self.directory = directory
        self.withdraw_offer = True  # Require a receiver capable of publishing a durable receipt.
        directory.mkdir(parents=True, exist_ok=True)
        self.stream = (directory / FRAMES).open("ab", buffering=0)
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        self.closed = threading.Event()
        threading.Thread(target=self.warden, daemon=True).start()

    def warden(self):
        while not self.closed.wait(0.5):
            if (self.directory / STOP_FILE).exists(): request_stop("a stop was requested for the dispatch")
            if (self.directory / WITHDRAW_FILE).exists(): self.withdraw()

    def finish(self):
        self.closed.set()
        shutil.rmtree(self.directory, ignore_errors=True)
        self.stream.close()

    def withdraw(self):
        """Withdraw the run while it has not started, and write what happened for the withdrawal that asked
        (withdraw_journal). Before its first command the run's Start decides. From then on `qk admissions withdraw
        --session-of` does, under the admission lock, for the request the run's step waits with, so a run already
        admitted is left alone."""
        question, dispatch, outcome = self.directory / WITHDRAW_FILE, self.directory.name, None
        try:
            if _start.withdraw(dispatch, question): return
        except (OSError, ValueError) as error:
            outcome = {"withdraw": "refused", "message": f"the withdrawal could not be recorded: {error}"}
        if outcome is None:
            step, qk = _step, _qk
            fixed, idle = _start.fixed and not _start.begun, step is None or step.poll() is not None
            # Between two commands, or gathering what the last one left: the question waits for the next look.
            if idle and not (_start.over or fixed): return
            try: question.unlink()
            except OSError: return  # Taken back.
            outcome = {"withdraw": "refused", "message": "it is an offer that cannot be withdrawn"} if fixed else \
                {"withdraw": "ended"} if idle else self.withdraw_step(step, qk)
            if outcome["withdraw"] == "none" and step.poll() is not None:
                # The command ended meanwhile: whether another follows it says the next look.
                with contextlib.suppress(OSError): question.touch()
                return
        # The durable receipt is the successful answer, even if this helper lost the subprocess's reply.
        # Only a nonterminal (or legacy) answer needs the transient file beside the journal.
        try:
            if dispatch_withdrawal(self.directory.name) is not None:
                return
        except (OSError, ValueError):
            pass
        # Beside the journal's directory, not in it: the dispatcher may remove the directory before the answer is read.
        found = self.directory.with_name(self.directory.name + "." + WITHDRAWN_FILE)
        partial = found.with_name(found.name + ".partial")
        try:
            partial.write_text(json.dumps(outcome))
            partial.rename(found)
        except OSError: pass

    def withdraw_step(self, step, qk):
        """What admission here says of withdrawing the request that step, the run's command, waits with. One that had
        none, as while it was still starting, may have joined the queue while its wait for the screen was asked about,
        so admission is then asked once more."""
        outcome = self.ask_admission(step, qk)
        if outcome["withdraw"] != "none": return outcome
        screen_withdrawal(self.directory.name, step)
        try:
            if dispatch_withdrawal(self.directory.name) is not None: return outcome
        except (OSError, ValueError): return outcome
        return outcome if step.poll() is not None else self.ask_admission(step, qk)

    def ask_admission(self, step, qk):
        try:
            done = subprocess.run([*qk, "admissions", "withdraw", "--session-of", str(step.pid),
                                   "--dispatch-id", self.directory.name,
                                   *(["--offer-withdrawal"] if self.withdraw_offer else [])],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                  timeout=WITHDRAW_COMMAND_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            return {"withdraw": "unanswered", "message": str(error)}
        lines = done.stdout.strip().splitlines()
        try: outcome = json.loads(lines[-1]) if lines else None
        except ValueError: outcome = None
        if isinstance(outcome, dict) and outcome.get("withdraw") in ("withdrawn", "admitted", "none", "refused"):
            return outcome
        return {"withdraw": "unsupported", "message": "this Mac's Queuekeeper does not withdraw a dispatched run's "
                "request: " + (done.stderr.strip().splitlines() or ["no reply"])[-1][:200]}


class Journal(DispatchControl):
    """Every frame of a run, kept on this Mac, so that a run outlives its connection and a later one can collect it.

    The run writes frames here alone, so its output never waits on the network: a connection whose far end has
    gone to sleep takes bytes until its buffers fill and then blocks, which would stop the lane at its next print
    (historical issue 321). A thread sends the journal on to standard output. An exclusive flock on it, held
    while this process lives and released however it ends, tells a later connection that the run is over."""

    def __init__(self, directory, limit, withdraw_offer=False):
        self.withdraw_offer = withdraw_offer
        directory.mkdir(parents=True, exist_ok=True)
        self.directory, self.limit, self.path = directory, limit, directory / FRAMES
        self.stream = self.path.open("ab", buffering=0)
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        self.more, self.closed, self.drained = threading.Event(), threading.Event(), threading.Event()
        self.progress = time.monotonic()
        self.pumping = threading.Thread(target=self.pump, daemon=True)
        self.pumping.start()
        threading.Thread(target=self.warden, daemon=True).start()

    def write(self, frame):
        self.stream.write(frame)
        self.more.set()

    def pump(self):
        with self.path.open("rb", buffering=0) as stream:
            while True:
                closed = self.closed.is_set()
                chunk = stream.read(1 << 16)
                if chunk:
                    try: write_all(chunk)
                    except OSError:
                        connection_ended()
                        return
                    self.progress = time.monotonic()
                elif closed:
                    self.drained.set()
                    return
                else:
                    self.more.wait(0.2)
                    self.more.clear()

    def warden(self):
        """A stop that a later connection left, and the bound on a run nobody is attending. qk run and qk admit
        each stop their own work at its timeout; this is for an queuekeeper that does not."""
        announced = False
        while not self.closed.wait(0.5):
            if (self.directory / STOP_FILE).exists(): request_stop("a stop was requested for the dispatch journal")
            if (self.directory / WITHDRAW_FILE).exists(): self.withdraw()
            if _detached_at is None: continue
            if not announced:
                announced = True
                say(f"the connection to the dispatching Mac ended; the run goes on, for at most {self.limit:g} s more")
            if not _overran.is_set() and time.monotonic() - _detached_at > self.limit:
                _overran.set()
                request_stop(f"the run outlasted its {self.limit:g} s unattended bound")
                say(f"the run outlasted the {self.limit:g} s it may run with nobody attending; stopping it")

    def finish(self):
        """After the last frame: wait for it to reach the connection, while bytes are moving, and for the dispatcher
        to say it has them, and then remove the journal. A journal not known to be delivered stays to be collected."""
        self.closed.set()
        self.more.set()
        self.progress = time.monotonic()
        while self.pumping.is_alive() and time.monotonic() - self.progress < JOURNAL_STALL_SECONDS:
            time.sleep(0.05)
        if self.drained.is_set(): _received.wait(RECEIVED_SECONDS)
        if _received.is_set(): shutil.rmtree(self.directory, ignore_errors=True)


def prune_journals(base):
    """Remove journals no dispatcher came back for."""
    for directory in base.glob("*"):
        try:
            if time.time() - (directory / FRAMES).stat().st_mtime > JOURNAL_KEPT:
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass


def stop_journal(directory):
    """Stop the run that journals in directory, what `reattach` says of it, and only that run."""
    try:
        stream = (directory / FRAMES).open("rb", buffering=0)
    except FileNotFoundError:
        return "gone"
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (directory / STOP_FILE).touch()
            return "stopping"
    shutil.rmtree(directory, ignore_errors=True)
    return "ended"


def dispatch_withdrawal_path(dispatch):
    """The durable cancellation record for one dispatch, outside its temporary admission and journal directories."""
    if not isinstance(dispatch, str) or not re.fullmatch(DISPATCH_ID, dispatch):
        raise ValueError("invalid withdrawal dispatch id")
    return admission_directory() / DISPATCH_WITHDRAWALS / f"{dispatch}.json"


def screen_withdrawal(dispatch, step):
    """Ask the dispatch's run, whose process is step, to stop waiting for this Mac's screen, where it holds no request
    in the admission queue. The run alone decides, before it next tries to claim the screen: it takes the question
    away and publishes the dispatch's receipt (resources.leave_if_asked). A run that waits for no screen leaves the
    question, which is then taken back here. Whichever removes the file has decided, so no run both starts and is
    withdrawn."""
    asked = dispatch_withdrawal_path(dispatch).with_suffix(".asked")
    try:
        asked.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        asked.touch()
    except OSError:
        return
    limit = time.monotonic() + SCREEN_WITHDRAW_SECONDS
    while asked.exists() and step.poll() is None and time.monotonic() < limit: time.sleep(0.2)
    try:
        asked.unlink()
        return
    except OSError:
        pass
    # The run took it: its receipt follows at once.
    limit = time.monotonic() + WATCH_SECONDS
    while time.monotonic() < limit:
        try:
            if dispatch_withdrawal(dispatch) is not None: return
        except (OSError, ValueError):
            return
        time.sleep(0.1)


def dispatch_withdrawal(dispatch):
    """The receipt admission published under its lock, independently of both the journal and the SSH reply."""
    try:
        receipt = read_json(dispatch_withdrawal_path(dispatch), 64 << 10)
    except FileNotFoundError:
        return None
    if (not isinstance(receipt, dict) or receipt.get("schemaVersion") != 1
            or receipt.get("dispatch") != dispatch or receipt.get("withdraw") != "withdrawn"
            or not isinstance(receipt.get("request"), str) or not isinstance(receipt.get("identity"), str)
            or type(receipt.get("pid")) is not int or not isinstance(receipt.get("start"), str)):
        raise ValueError("invalid dispatch withdrawal receipt")
    return receipt


def withdraw_journal(directory, receipt_only=False):
    """Return a prior binding withdrawal or ask the journaled run while it waits. A receipt-only lookup never
    writes to a live journal; it recovers what the run's own admission found: what `reattach` says of a withdrawal.
    `withdrawn` is a run ended before it was admitted, `admitted` one admitted already and left alone, `none` a run
    with no request waiting, `gone` and `ended` a journal not here or a run over, `refused` or `unsupported` one that
    was not withdrawn, `unheard` a question the run never took, which was taken back, and `unanswered` that this Mac
    could not say."""
    receipt = lambda: dispatch_withdrawal(directory.name)
    try:
        if (found := receipt()) is not None: return found
        try: stream = (directory / FRAMES).open("rb", buffering=0)
        except FileNotFoundError: return receipt() or {"withdraw": "gone", "message": NO_RECEIPT}
        with stream: return ask_journal(directory, stream, receipt, receipt_only)
    except (OSError, ValueError) as error:
        return {"withdraw": "unanswered", "message": str(error)}


def ask_journal(directory, stream, receipt, receipt_only):
    """withdraw_journal's answer for a journal that is here, open as stream."""
    def over():
        try: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return False
        fcntl.flock(stream, fcntl.LOCK_UN)
        return True

    ended = {"withdraw": "ended", "message": NO_RECEIPT}
    if over(): return receipt() or ended
    if receipt_only: return receipt() or {"withdraw": "unanswered", "message": f"{NO_RECEIPT}, and the run is still there"}
    # Not named for the function answer, which plan_program would then send with every dispatch.
    reply = directory.with_name(directory.name + "." + WITHDRAWN_FILE)
    reply.unlink(missing_ok=True)
    question = directory / WITHDRAW_FILE
    try: question.touch()
    except FileNotFoundError: return receipt() or ended  # The run is ending and has removed its journal.
    except OSError as error: return {"withdraw": "refused", "message": f"it could not be asked: {error}"}
    limit = time.monotonic() + WITHDRAW_SECONDS
    while True:
        # Read before the answers: what the run said before it ended is then all there.
        finished = over()
        if (found := receipt()) is not None: return found
        try:
            outcome = json.loads(reply.read_text())
            reply.unlink(missing_ok=True)
            if isinstance(outcome, dict): return outcome
        except (OSError, ValueError): pass
        if finished:
            # The question may have come as the run removed its journal, and then holds an empty directory here.
            with contextlib.suppress(OSError): question.unlink()
            with contextlib.suppress(OSError): directory.rmdir()
            return ended
        if time.monotonic() >= limit: break
        time.sleep(0.2)
    # Whoever removes the question has decided it: one that is still there was never taken up.
    try: question.unlink()
    except OSError: return receipt() or {"withdraw": "unanswered", "message": "the run did not answer in time"}
    return receipt() or {"withdraw": "unheard"}


def reattach(request):
    """Send a dispatch's journal from its start, then what the run adds to it until its process has ended, and close
    with an `E` frame, for a dispatcher whose connection ended. Standard input carries its words as a run's does:
    `stop` leaves the stop file the run's warden looks for, and `received` has the journal removed once it is whole.
    The end of standard input changes nothing: the run goes on. A journal that is not here gives only the `E`.

    With `stop` in the request it follows nothing: it stops this one run, and says on one line what it found.
    `stopping` is a run told to stop, `ended` one that had already ended, and `gone` a journal not here."""
    directory = Path.home() / request["root"] / (DISPATCH_CONTROLS if request.get("controlOnly") else JOURNALS) / request["id"]
    if request.get("stop"):
        print(json.dumps({"stop": stop_journal(directory)}))
        return
    if request.get("withdraw"):
        print(json.dumps(withdraw_journal(directory, receipt_only=request.get("receiptOnly", False))))
        return
    if request.get("controlOnly"):
        emit(b"E", b"")
        return
    received = threading.Event()

    def listen():
        for word in words():
            if word == b"received": received.set()
            elif word == b"stop":
                try: (directory / STOP_FILE).touch()
                except OSError: pass

    threading.Thread(target=listen, daemon=True).start()
    try:
        stream = (directory / FRAMES).open("rb", buffering=0)
    except OSError:
        try: write_all(b"E {}\n")
        except OSError: pass
        return
    try:
        with stream:
            while True:
                # Read after the check: what the run wrote before it ended is then all there.
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream, fcntl.LOCK_UN)
                    ended = True
                except OSError:
                    ended = False
                chunk = stream.read(1 << 16)
                if chunk: write_all(chunk)
                elif ended: break
                else: time.sleep(0.2)
        write_all(b"E {}\n")
    except OSError:
        return
    received.wait(RECEIVED_SECONDS)
    if received.is_set(): shutil.rmtree(directory, ignore_errors=True)


def say(text):
    emit(b"S", f"{mac_name()}: {text}".encode())


def output(command, environment=None, *, timeout=60):
    try:
        result = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def match_reads(matches):
    """What each read of a plan's matches (plugins.DISPATCH_MATCH) says on this Mac, {name: output or None}. The
    commands are a plugin's, named in the plan; this program runs none of its own for a platform."""
    found = {}
    for match in matches:
        for name, read in (match.get("reads") or {}).items():
            required = read.get("requires")
            found[name] = (output(read["command"], {**os.environ, **(read.get("environment") or {})})
                           if not required or Path(required).is_dir() else None)
    return found


def match_refusal(matches, found):
    """The Refusal for the first read of a plan's matches that this Mac did not make as the dispatcher did, or None."""
    version = lambda text: " ".join(str(text).split())
    for match in matches:
        for name, expected in (match.get("expected") or {}).items():
            if expected and found.get(name) != expected:
                said = (match.get("refusal") or "{found} is not the dispatcher's {expected}")
                return Refusal(said.replace("{found}", version(found.get(name) or "missing"))
                               .replace("{expected}", version(expected)), match.get("fix") or "")
    return None


def sandbox_check():
    """{"mac", "problem"}: why /usr/bin/sandbox-exec cannot apply a trivial profile on this Mac, or None, for `qk
    doctor` (queuekeeper.sandbox.doctor_warnings). A Mac where it cannot ends every sandboxed lane not started."""
    executable = "/usr/bin/sandbox-exec"
    if not os.path.exists(executable): return {"mac": mac_name(), "problem": f"it has no {executable}"}
    try:
        tried = subprocess.run([executable, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True,
                               text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        return {"mac": mac_name(), "problem": f"{executable} could not start: {error}"}
    if tried.returncode == 0: return {"mac": mac_name(), "problem": None}
    why = (tried.stderr or tried.stdout).strip() or f"exit {tried.returncode}"
    return {"mac": mac_name(), "problem": f"{executable} applies no profile: {why}"}


def mac_name():
    return output(["scutil", "--get", "LocalHostName"]) or os.uname().nodename


# The variable that names the Mac which sent the work a process runs (remote.DISPATCHER).
DISPATCHER = "QUEUEKEEPER_DISPATCHED_FROM"


def this_mac_words():
    """The Mac this queuekeeper runs on, as messages name it: `this Mac (NAME)`, or NAME alone for work it runs
    for the Mac that sent it (DISPATCHER), where `this Mac` is the sender, so that a log never leaves the Mac
    to be guessed."""
    return mac_name() if os.environ.get(DISPATCHER) else f"this Mac ({mac_name()})"


# The variable that names a Mac's hardware UUID in place of the IORegistry's, for a test whose Macs are one machine.
HARDWARE_VARIABLE = "QUEUEKEEPER_HARDWARE_UUID"
HARDWARE = re.compile(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]+)"')
# Where a Mac's repositories and checkouts were until the farm had more Macs than one, relative to its home.
EARLIER_ROOT = "Development/build-host"


def hardware_id():
    """This Mac's hardware UUID, which stays when its name or address changes, or None when it cannot be read."""
    if os.environ.get(HARDWARE_VARIABLE): return os.environ[HARDWARE_VARIABLE]
    found = HARDWARE.search(output(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]) or "")
    return found.group(1).upper() if found else None


def adopt_root(root, earlier=EARLIER_ROOT, home=None):
    """Move the directory this Mac kept its repositories and checkouts in, earlier under its home, to root, so that
    its warm checkouts stay, and return what became of it: {"moved": True} with the worktrees repaired, {"moved":
    False} when there is nothing to move, and with "left", why earlier stays where it is. Each checkout is a worktree
    of a bare repository, and each records the other's path, so Git repairs both after the move. A build's own
    state holds the old path too, as Xcode's record of a package's binary artifacts does, and nothing repairs that:
    every ExampleApp build on a moved Mac failed for a framework it looked for under the old path (2026-11-16). So
    the old path stays as a link to the new one, "linked" in what is returned, and a Mac moved before the link was
    made is given it when it is added again. Nothing moves while a run there holds a checkout."""
    home = Path.home() if home is None else Path(home)
    old, new = home / earlier, home / root
    if old == new or old.is_symlink(): return {"moved": False}
    if not old.is_dir():
        # Moved already, by a toolkit that left no link: its checkouts' build state still names the old path.
        if not old.exists() and (new / "checkouts").is_dir() and link(old, new): return {"moved": False, "linked": str(old)}
        return {"moved": False}
    if not (old / "checkouts").is_dir() or not any((old / "repositories").glob("*.git")):
        return {"moved": False, "left": f"{old} stays: it does not have a recognizable earlier farm layout"}
    if new.exists(): return {"moved": False, "left": f"{old} stays, since {new} exists already: merge or remove it"}
    running = [pid for pid, start in dispatchers(old / "checkouts")
               if start is None or alive({"pid": pid, "start": start})]
    if running:
        return {"moved": False, "left": f"{old} stays while a run holds a checkout in it (process "
                                        f"{', '.join(map(str, running))}): add the Mac again once it has ended"}
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)
    except OSError as error:
        return {"moved": False, "left": f"{old} could not be moved to {new}: {error}"}
    unrepaired = []
    for repository in sorted((new / "repositories").glob("*.git")):
        checkouts = [str(path) for path in sorted((new / "checkouts").glob("*/*/*")) if (path / ".git").is_file()
                     and f"/{repository.name}/" in (path / ".git").read_text(errors="replace")]
        try:
            if checkouts: git("--git-dir", str(repository), "worktree", "repair", *checkouts)
        except (OSError, RuntimeError) as error:
            unrepaired.append(f"{repository.name}: {error}")
    return {"moved": True, "from": str(old), "to": str(new), **({"linked": str(old)} if link(old, new) else {}),
            **({"unrepaired": unrepaired} if unrepaired else {})}


def link(old, new):
    """Make old a link to new, relative when they share a folder, and say whether it is one now."""
    try:
        old.parent.mkdir(parents=True, exist_ok=True)
        old.symlink_to(new.name if old.parent == new.parent else new, target_is_directory=True)
    except OSError:
        return False
    return True


def join(request):
    """What `qk farm add` asks of a Mac it adds: its hardware UUID and its own name, and its earlier directory moved
    to request["root"] (adopt_root)."""
    found = {"id": hardware_id(), "name": mac_name()}
    if request.get("inspect") or request.get("expected", found["id"]) != found["id"]: return found
    return {**found, **adopt_root(request["root"])}


def ac_sleep():
    """Read the saved AC profile even when running on battery. Never infer it from the current assertions."""
    settings = output(["/usr/bin/pmset", "-g", "custom"], timeout=10)
    ac, minutes = False, None
    for line in (settings or "").splitlines():
        if line.rstrip().endswith(":"):
            ac = line.strip() == "AC Power:"
        elif ac:
            fields = line.split()
            if fields[:1] != ["sleep"]: continue
            if minutes is not None or len(fields) != 2 or not re.fullmatch("[0-9]+", fields[1]): return None
            minutes = int(fields[1])
    return minutes


def farm_power(request):
    """Only the inspected receiver may change its idle timer, and only on AC power."""
    environment_operator()
    identity = hardware_id()
    if not isinstance(request, dict) or not identity or identity != request.get("expected"):
        raise ValueError("cannot confirm the same Mac for the AC power check")
    if not isinstance(request.get("apply"), bool):
        raise ValueError("the AC power check needs a plan or an install")
    previous = current = ac_sleep()
    if previous is None:
        raise ValueError("cannot read the AC sleep timer. Check `/usr/bin/pmset -g custom` on the receiving Mac")
    if previous and request["apply"]:
        changed = output(["/usr/bin/sudo", "-n", "/usr/bin/pmset", "-c", "sleep", "0"], timeout=10)
        if changed is None or ac_sleep() != 0:
            raise ValueError(f"could not disable and verify automatic AC sleep (was {previous} min). Have an "
                             "administrator run `sudo /usr/bin/pmset -c sleep 0` on the receiving Mac, check "
                             "device management policy and repeat setup")
        current = 0
    return {"id": identity, "previous": previous, "sleep": current}


SCREEN_KEYS = ("CGSSessionScreenIsLocked", "IOConsoleLocked")
# A recorded `ioreg -n Root -d1 -a` to read in place of the IORegistry, for tests, which never lock a real screen.
SCREEN_RECORDING = "QUEUEKEEPER_SCREEN_IOREG"


def screen(found=None, mac=None, at=None, *, timeout=30):
    """Whether this Mac's console screen is locked now, read from the IORegistry root where the tests' own
    check reads it: state is `unlocked`, `locked` or `unknown`. found is the bytes of
    `ioreg -n Root -d1 -a`, read now when None. Only the login session on the console counts: its
    CGSSessionScreenIsLocked, which CGSessionCopyCurrentDictionary() returns, and the root's IOConsoleLocked.
    Either one set is locked, since a lock from idle time sets only the first and a hand lock was once seen
    without the second. No session on the console, or a reading that fails, is unknown with its reason,
    never unlocked. Each key reads True, False or None when absent. SCREEN_RECORDING names a recording to read
    instead of ioreg."""
    reading = {"mac": mac or mac_name(), "at": at or time.strftime("%H:%M:%S")}
    unknown = lambda reason: {**reading, "state": "unknown", "reason": reason}
    if found is None and os.environ.get(SCREEN_RECORDING):
        try: found = Path(os.environ[SCREEN_RECORDING]).read_bytes()
        except OSError as error: return unknown(f"the recording {SCREEN_RECORDING} names cannot be read: {error}")
    if found is None:
        try:
            ran = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            return unknown(f"ioreg could not run: {error}")
        if ran.returncode:
            said = ran.stderr.decode(errors="replace").strip().splitlines()
            return unknown(f"ioreg exited {ran.returncode}" + (f": {said[-1]}" if said else ""))
        found = ran.stdout
    try:
        root = plistlib.loads(found)
    except Exception as error:  # plistlib raises several kinds for a damaged property list.
        return unknown(f"ioreg's output is not a property list: {error}")
    if not isinstance(root, dict) or not isinstance(root.get("IOConsoleUsers", []), list):
        return unknown("ioreg's root entry is not in the expected form")
    console = [user for user in root.get("IOConsoleUsers") or []
               if isinstance(user, dict) and user.get("kCGSSessionOnConsoleKey") is True]
    if not console: return unknown("no login session is on the console")
    user = console[0]
    keys = {"CGSSessionScreenIsLocked": user.get("CGSSessionScreenIsLocked"),
            "IOConsoleLocked": root.get("IOConsoleLocked")}
    keys = {key: value if isinstance(value, bool) else None for key, value in keys.items()}
    locked = any(value is True for value in keys.values())
    return {**reading, "state": "locked" if locked else "unlocked", "user": user.get("kCGSSessionUserNameKey"), **keys}


def screen_line(reading, where=None):
    """One line saying what screen read: `screen: unlocked (console user NAME, CGSSessionScreenIsLocked
    absent, IOConsoleLocked no) on MAC at HH:MM:SS`, or `screen: unknown (REASON) on MAC at ...`. where
    names the Mac in place of its own name, such as `this Mac (NAME)`."""
    said = lambda value: "absent" if value is None else "yes" if value else "no"
    if reading["state"] == "unknown":
        detail = reading.get("reason") or "no reason given"
    else:
        detail = ", ".join([f"console user {reading.get('user') or 'unnamed'}",
                            *(f"{key} {said(reading.get(key))}" for key in SCREEN_KEYS)])
    return f"screen: {reading['state']} ({detail}) on {where or reading.get('mac')} at {reading.get('at')}"


def screen_declined(plan, read=None):
    """Decline, as busy, a lane that needs an unlocked screen while this Mac's does not read unlocked, when the
    plan may be declined, before it takes a checkout: it then waits for a Mac that can measure it instead of
    running unmeasured. read is screen, which a test replaces."""
    if not (plan.get("unlockedScreen") and plan.get("decline")): return
    found = (read or screen)()
    if found["state"] != "unlocked":
        raise Refusal(f"its screen is {found['state']}, and the lane needs it unlocked ({screen_line(found)})", busy=True)


SCROLL_BARS_KEY = "AppleShowScrollBars"
# A JSON file to read in place of the two commands, for tests: {"defaults": [exit status, standard output, standard
# error], "ioreg": [the same]}. The readings are parsed as the commands' own output is.
SCROLL_BARS_RECORDING = "QUEUEKEEPER_SCROLL_BARS_RECORDING"
SCROLL_BARS_COMMANDS = {"defaults": ["defaults", "read", "-g", SCROLL_BARS_KEY],
                        "ioreg": ["ioreg", "-a", "-r", "-c", "IOHIDDevice", "-d", "1"]}
# What `defaults read` says of a key no one set: the first on macOS 27.2, the second on earlier macOS.
SCROLL_BARS_UNSET = re.compile(r"Could not find key|does not exist")
SCROLL_BARS_FIXED = {"Always": "legacy", "WhenScrolling": "overlay"}
# The HID Generic Desktop page's Pointer and Mouse usages.
POINTING_PAGE, POINTING_USAGES = 1, (1, 2)


def scroll_bars_read(tool):
    """(exit status, standard output as bytes, standard error) of tool's read-only command, or None for the status
    with why it could not run in the third place."""
    recording = os.environ.get(SCROLL_BARS_RECORDING)
    if recording:
        try:
            status, standard, said = json.loads(Path(recording).read_text())[tool]
        except (OSError, ValueError, KeyError, TypeError) as error:
            return None, b"", f"the recording {SCROLL_BARS_RECORDING} names cannot be read: {error}"
        return status, standard.encode(), said
    try:
        ran = subprocess.run(SCROLL_BARS_COMMANDS[tool], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return None, b"", f"{tool} could not run: {error}"
    return ran.returncode, ran.stdout, ran.stderr.decode(errors="replace")


def scroll_bars_failed(tool, status, said):
    """Why tool's reading failed, in the words of its last line."""
    if status is None: return said
    lines = said.strip().splitlines()
    return f"{tool} exited {status}" + (f": {lines[-1]}" if lines else "")


def pointing_devices(listed):
    """The names, sorted and each once, of the pointing devices in `ioreg -a -r -c IOHIDDevice -d 1`'s output other
    than built-in ones, by each device's usages and its Built-In property; a device that does not say it is built in
    counts. No output is no HID device. ValueError when the output is not the expected list."""
    if not listed.strip(): return []
    try:
        entries = plistlib.loads(listed)
    except Exception as error:  # plistlib raises several kinds for a damaged property list.
        raise ValueError(f"ioreg's output is not a property list: {error}") from error
    if not isinstance(entries, list): raise ValueError("ioreg's output is not a list of devices")
    names = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("Built-In"): continue
        pairs = entry.get("DeviceUsagePairs")
        usages = [(pair.get("DeviceUsagePage"), pair.get("DeviceUsage")) for pair in pairs if isinstance(pair, dict)] \
            if isinstance(pairs, list) else []
        usages.append((entry.get("PrimaryUsagePage"), entry.get("PrimaryUsage")))
        if any(page == POINTING_PAGE and usage in POINTING_USAGES for page, usage in usages):
            names.add(str(entry.get("Product") or "unnamed"))
    return sorted(names)


def scroll_bars(mac=None, at=None):
    """Which scroll-bar kind this Mac gives its processes now, read and never changed: kind
    is `legacy`, `overlay` or `unknown`. setting is the global AppleShowScrollBars, or `unset`, and pointingDevices
    the names of the pointing devices attached other than the built-in trackpad: under the automatic setting, which
    an unset key is, any of them means legacy. Always and WhenScrolling settle the kind by themselves. A value that
    could not be read is None, never `unset` or an empty list, with why in reasons; a kind that depended on it, or a
    setting with no known kind, is unknown. It says what the host gives: a process that pins its own kind differs."""
    reading = {"mac": mac or mac_name(), "at": at or time.strftime("%H:%M:%S")}
    reasons = []
    setting, devices = None, None
    status, found, said = scroll_bars_read("defaults")
    if status == 0:
        setting = found.decode(errors="replace").strip()
        if setting not in ("Automatic", *SCROLL_BARS_FIXED):
            reasons.append(f"{SCROLL_BARS_KEY} is {setting!r}, which gives no known kind")
    elif status == 1 and SCROLL_BARS_UNSET.search(said):
        setting = "unset"
    else:
        reasons.append(f"{SCROLL_BARS_KEY} could not be read: {scroll_bars_failed('defaults', status, said)}")
    status, found, said = scroll_bars_read("ioreg")
    if status == 0:
        try:
            devices = pointing_devices(found)
        except ValueError as error:
            reasons.append(f"the pointing devices could not be read: {error}")
    else:
        reasons.append(f"the pointing devices could not be read: {scroll_bars_failed('ioreg', status, said)}")
    kind = SCROLL_BARS_FIXED.get(setting, "unknown")
    if setting in ("Automatic", "unset") and devices is not None: kind = "legacy" if devices else "overlay"
    return {**reading, "kind": kind, "setting": setting, "pointingDevices": devices, **({"reasons": reasons} if reasons else {})}


def scroll_bars_line(reading, where=None):
    """One line saying what scroll_bars read: `scroll bars: legacy (AppleShowScrollBars unset, pointing devices: NAME)
    on MAC at HH:MM:SS`, with why for anything unread. where names the Mac in place of its own name."""
    setting, devices = reading.get("setting"), reading.get("pointingDevices")
    detail = [*([f"{SCROLL_BARS_KEY} {setting}"] if setting is not None else []),
              *([] if devices is None else [f"pointing devices: {', '.join(devices)}" if devices
                                            else "no pointing device but a built-in one"]),
              *reading.get("reasons", [])]
    return f"scroll bars: {reading['kind']} ({', '.join(detail)}) on {where or reading.get('mac')} at {reading.get('at')}"


# A saved system_profiler JSON report, for tests that must not query their Mac.
DISPLAY_RECORDING = "QUEUEKEEPER_DISPLAY_RECORDING"


def display_modes(report):
    """Online displays from a system_profiler JSON report, with the scale implied by both resolutions."""
    def dimensions(value):
        found = re.match(r"([0-9]+) x ([0-9]+)\b", value) if isinstance(value, str) else None
        if found:
            size = [int(part) for part in found.groups()]
            if all(size): return size
        return None

    modes = []
    for gpu in report["SPDisplaysDataType"]:
        for display in gpu.get("spdisplays_ndrvs", []):
            if display.get("spdisplays_online") != "spdisplays_yes": continue
            pixels = dimensions(display.get("_spdisplays_pixels"))
            logical = dimensions(display.get("_spdisplays_resolution") or display.get("spdisplays_resolution"))
            scale = None
            if pixels and logical and pixels[0] * logical[1] == pixels[1] * logical[0]:
                scale = pixels[0] / logical[0]
            name = display.get("_name")
            modes.append({"name": name if isinstance(name, str) and name.strip() else "unnamed",
                          "pixels": pixels, "looksLike": logical,
                          "scale": scale, "main": display.get("spdisplays_main") == "spdisplays_yes"})
    return modes


def display_reading():
    """A bounded, read-only probe. An unreadable display report must not prevent the lane from running."""
    if recording := os.environ.get(DISPLAY_RECORDING):
        try:
            report = Path(recording).read_bytes()
        except OSError as error:
            return {"reason": f"the recording {DISPLAY_RECORDING} names cannot be read: {error}"}
    else:
        try:
            result = subprocess.run(["/usr/sbin/system_profiler", "-json", "SPDisplaysDataType"],
                                    capture_output=True, timeout=2)
        except subprocess.TimeoutExpired:
            return {"reason": "system_profiler timed out"}
        except OSError as error:
            return {"reason": f"system_profiler could not run: {error}"}
        if result.returncode:
            return {"reason": f"system_profiler exited {result.returncode}"}
        report = result.stdout
    try:
        return {"online": display_modes(json.loads(report))}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {"reason": "unexpected system_profiler display report"}


def display_line(reading, where, at):
    """One line with the online display modes, or why they could not be read."""
    def resolution(size):
        return f"{size[0]} x {size[1]}" if size else "unknown"

    def describe(display):
        name = " ".join(display["name"].split())
        if display["main"]: name += " (main)"
        scale = f"{display['scale']:g}x" if display["scale"] is not None else "unknown"
        return (f"{name}: {resolution(display['pixels'])} pixels, looks like {resolution(display['looksLike'])}, "
                f"scale {scale}")

    if "reason" in reading:
        detail = f"unknown ({reading['reason']})"
    else:
        detail = " | ".join(describe(display) for display in reading["online"]) or "none reported online"
    return f"displays: {detail} on {where} at {at}"


def identity(developer_dir):
    """The Mac a result was measured on, its macOS, the location a plugin selected its toolchain at (developer_dir)
    and the scroll-bar kind it gives."""
    number = lambda name: int(output(["sysctl", "-n", name]) or 0) or None
    return {"name": mac_name(),
            "model": output(["sysctl", "-n", "hw.model"]), "cpus": number("hw.ncpu"),
            "memoryBytes": number("hw.memsize"), "macOS": output(["sw_vers", "-productVersion"]),
            "build": output(["sw_vers", "-buildVersion"]), "developerDir": developer_dir,
            "scrollBars": scroll_bars()}


def record_path():
    return Path(os.environ.get("QUEUEKEEPER_DEVICE_RECORD") or Path(pwd.getpwuid(os.getuid()).pw_dir) / DEVICE_RECORD)


def physical_device_entry(entry):
    """Whether the entry records a physical device, including older records of Apple hardware."""
    device = entry.get("device")
    return isinstance(device, str) and bool(device) and (
        entry.get(PHYSICAL_DEVICE) is True or PHYSICAL.fullmatch(device.upper()) is not None)


def default_owner():
    """The session a reservation or a pause names: its device-record owner, else its agent session; None for neither."""
    return os.environ.get(OWNER) or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")


def device_record():
    """The Mac its device record defers physical devices to, and the entries that hold a physical
    device, which `qk doctor` compares. It reads without the record's lock: every change replaces
    the record whole."""
    path = record_path()
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return {"path": str(path), "deferredTo": None, "physical": []}
    except (OSError, ValueError) as error:
        return {"path": str(path), "error": f"it cannot be read: {error}"}
    entries = record.get("devices") if isinstance(record, dict) else None
    if not isinstance(entries, dict):
        return {"path": str(path), "error": "it is no device record"}
    held = sorted(key for key, entry in entries.items() if isinstance(entry, dict) and entry.get("state") != "released"
                  and physical_device_entry(entry))
    return {"path": str(path), "deferredTo": record.get(DEFERRED), "physical": held}


def keychain(path):
    """The Mac's name, its home, the keychain file path names and whether it is there, and the keychain
    files in ~/Library/Keychains, for `qk keychain recover`. path is absolute, starts with ~, or is a
    file name in ~/Library/Keychains; it is never completed, so a misspelled name is reported missing.
    It reads names and file types only: nothing opens a keychain."""
    home = Path.home()
    folder = home / KEYCHAINS
    given = Path(path).expanduser() if path.startswith(("/", "~")) else home / path if "/" in path else folder / path
    try:
        names = sorted(entry.name for entry in folder.iterdir()
                       if entry.name.endswith((".keychain-db", ".keychain")) and entry.is_file())
    except OSError:
        names = []
    return {"mac": mac_name(), "home": str(home), "path": str(given), "exists": given.is_file(),
            "keychains": [str(folder / name) for name in names]}


def security_unlock(path, password):
    """Unlock the keychain file at path with password, bytes, in this process's security session,
    which the processes it starts share: SecKeychainUnlock's OSStatus, and whether SecKeychainGetStatus
    then reads the keychain unlocked. The password goes to Security alone, never into a command's
    arguments or environment, and with a password given Security shows no dialog."""
    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    release = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation").CFRelease
    security.SecKeychainOpen.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    security.SecKeychainUnlock.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_ubyte]
    security.SecKeychainGetStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    for function in (security.SecKeychainOpen, security.SecKeychainUnlock, security.SecKeychainGetStatus):
        function.restype = ctypes.c_int32
    release.argtypes = [ctypes.c_void_p]
    reference = ctypes.c_void_p()
    status = security.SecKeychainOpen(str(path).encode(), ctypes.byref(reference))
    if status: return status, False
    try:
        status = security.SecKeychainUnlock(reference, len(password), password, 1)
        if status: return status, False
        state = ctypes.c_uint32()
        status = security.SecKeychainGetStatus(reference, ctypes.byref(state))
        return status, not status and bool(state.value & UNLOCK_STATE)
    finally:
        release(reference)


def keep(path, password):
    """Write password to path whole, readable and writable only by this account, replacing any file there."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(password)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def keep_unlocked(request, ask=None, unlock=security_unlock, run=subprocess.run, out=print, terminal=None):
    """`qk keychain keep-unlocked` on another Mac, in the owner's Terminal there or through the
    `ssh -t` the sending Mac runs: ask for this Mac's login password, and once it has unlocked the login
    keychain, keep it in request["root"], under the home, readable only by this account, for each qk
    remote run to unlock that keychain in its own session (the Mac desktop plugin's keychain.unlock_for_run). Then set the keychain to
    lock neither after a time nor on sleep, so that the owner's own session keeps it unlocked too. The
    password goes only to Security and that file. Exit 0 when both are done, 1 when no password given
    unlocked the keychain, which changes nothing, or the settings were not changed, and 2 when it
    refused, having asked for nothing."""
    ask = ask or getpass.getpass
    terminal = sys.stdin.isatty() if terminal is None else terminal
    here, expected = mac_name(), request.get("mac")
    root, path = Path.home() / request["root"], Path.home() / KEYCHAINS / LOGIN_KEYCHAIN
    refusal = None
    if expected and here != expected:
        refusal = f"this is {here}, not {expected}, the Mac whose login keychain the request was for"
    elif not path.is_file():
        refusal = f"{path} is not on {here}"
    elif not root.is_dir():
        refusal = (f"{root} is not on {here}: set up the farm's other Macs first, and run qk remote there once "
                   "(see the user guide's section on setting up another Mac)")
    elif not terminal:
        refusal = "it asks for the password at a terminal, and this has none: run it in your own Terminal"
    if refusal:
        out(f"Refused: {refusal}. Nothing was asked for or changed.")
        return 2
    for _ in range(PASSWORD_TRIES):
        password = ask(f"Login password of {here}, for its login keychain (not shown): ").encode()
        status, unlocked = unlock(path, password)
        if not status and unlocked: break
        out("That password did not unlock it." if status == AUTH_FAILED else
            f"{path} is not unlocked with that password: OSStatus {status}.")
    else:
        out(f"No password unlocked {path}; nothing was kept or changed.")
        return 1
    kept = root / KEYCHAIN_PASSWORD
    try:
        keep(kept, password)
    except OSError as error:
        out(f"It unlocked the keychain, but {kept} could not be written: {error}. Nothing was kept or changed.")
        return 1
    out(f"Kept it in {kept}, readable only by {pwd.getpwuid(os.getuid()).pw_name}: each qk remote run here now "
        "unlocks the login keychain in its own session.")
    # The keychain is unlocked in this session, so neither command needs a dialog; without -l, -u and -t,
    # set-keychain-settings sets no timeout and no lock on sleep.
    for command in (["security", "set-keychain-settings", str(path)], ["security", "show-keychain-info", str(path)]):
        try:
            done = run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            done = subprocess.CompletedProcess(command, 1, "", str(error))
        said = " ".join(((done.stderr or "") + " " + (done.stdout or "")).split())
        if done.returncode:
            out(f"`{shlex.join(command)}` failed, exit {done.returncode}: {said}. The password is kept; the keychain's "
                "lock settings may still lock it in the owner's own session.")
            return 1
    out(f"Its settings now: {said}")
    return 0


def console_user():
    """The account logged in on the Mac's own screen, or None; root while the login window shows."""
    try: return pwd.getpwuid(os.stat("/dev/console").st_uid).pw_name
    except (OSError, KeyError): return None


def reservation_condition(entry, run_state):
    """released, held, active, orphan, uncertain or unknown, as admission and foreground readiness read it.
    run_state(pid, start) reads the recorded process on the Mac that owns the reservation."""
    if entry is None:
        return "released"
    if entry.get("uncertain") or entry.get("state") == "restoration-unverified":
        return "uncertain"
    if entry.get("activeRun"):
        pid, start = entry.get("hostProcessIdentifier"), entry.get("hostProcessStart")
        if not isinstance(pid, int) or pid <= 0 or start is None:
            return "orphan"
        return run_state(pid, start)
    return "released" if entry.get("state") == "released" else "held"


def foreground_run_state(pid, start):
    state = process_state({"pid": pid, "start": start}, census([pid]))
    return {"running": "active", "ended": "orphan", "unknown": "unknown"}[state]


def foreground():
    """The Mac's name, its mac-foreground entry and the runs that wait for it, for `qk remote foreground`. The Mac
    desktop plugin's readiness.py reads the screen itself."""
    try:
        record = device_record_whole()
        entries, queues = record["devices"], record.get("queues", {})
        if not all(isinstance(item, dict) for item in entries.values()) or not isinstance(queues, dict) or \
                not isinstance(queues.get("mac-foreground", []), list):
            raise ReapProblem(f"{record_path()} is no version 1 device record")
        entry = entries.get("mac-foreground")
    except ReapProblem as error:
        entry, condition, waiters = {"error": str(error)}, "unknown", None
    else:
        condition = reservation_condition(entry, foreground_run_state)
        queued = [item for item in queues.get("mac-foreground", [])
                  if isinstance(item, dict) and item.get("start") and type(item.get("pid")) is int and item["pid"] > 0]
        listed = census([item["pid"] for item in queued]) if queued else {}
        waiters = [{**item, "process": process_state(item, listed)} for item in queued
                   if process_state(item, listed) != "ended"]
    return {"mac": mac_name(), "entry": entry, "condition": condition, "waiters": waiters}


def python_crash_reports(directory=None, now=None):
    """Read the last day's Python reports without changing files or any run's verdict.
    An ips file has a metadata JSON line followed by the report JSON (macOS crash reporter)."""
    directory = Path(directory) if directory is not None else Path.home() / "Library/Logs/DiagnosticReports"
    since = (time.time() if now is None else now) - 86400
    result = {"since": datetime.fromtimestamp(since, timezone.utc).isoformat(), "reports": [], "notes": []}
    try:
        paths = sorted(directory.glob("Python-*.ips"))
    except OSError as error:
        result["notes"].append(f"cannot list {directory}: {error}")
        return result
    for path in paths:
        try:
            if path.stat().st_mtime < since: continue
            text = path.read_text()
            decoder = json.JSONDecoder()
            first, end = decoder.raw_decode(text.lstrip())
            rest = text.lstrip()[end:].strip()
            report = decoder.raw_decode(rest)[0] if rest else first
            if not isinstance(first, dict) or not isinstance(report, dict):
                raise ValueError("report must be an object")
            threads = report.get("threads", [])
            if not isinstance(threads, list) or any(not isinstance(thread, dict) for thread in threads):
                raise ValueError("threads must be a list of objects")
            fault = report.get("faultingThread")
            crashed = next((thread for thread in threads if thread.get("triggered")), None)
            if crashed is None and isinstance(fault, int) and 0 <= fault < len(threads): crashed = threads[fault]
            frames = (crashed or {}).get("frames", [])
            if not isinstance(frames, list) or any(not isinstance(frame, dict) for frame in frames):
                raise ValueError("frames must be a list of objects")
            frames = frames[:5]
            if not isinstance(report.get("exception", {}), dict):
                raise ValueError("exception must be an object")
            result["reports"].append({"path": str(path), "time": report.get("captureTime", first.get("timestamp")),
                "signal": report.get("exception", {}).get("signal"), "parentProcess": report.get("parentProc"),
                "frames": frames})
        except (OSError, ValueError, TypeError, AttributeError) as error:
            result["notes"].append(f"cannot read {path}: {error}")
    return result


# How many of a Mac's processes host_health names, largest by resident memory first.
HEALTH_LARGEST = 5
# What host_health lists every process with: no process's arguments, which a slow `ps ... args=` waits on.
HEALTH_LISTING = ("ps", "-A", "-o", "pid=,rss=,etime=,comm=")
# A JSON file to read in place of this Mac's memory, for tests: a reading as host_health returns it. A suite's own load
# brings memory pressure to warning and fills swap, so a `qk doctor` a test runs found this Mac short of memory and
# exited 1 (vocaro/queuekeeper#215).
HEALTH_RECORDING = "QUEUEKEEPER_HOST_HEALTH_RECORDING"
# vm.swapusage's sizes, as `total = 32768.00M  used = 31744.00M  free = 1024.00M  (encrypted)`.
SWAP_SIZE = re.compile(r"(total|used)\s*=\s*([\d.]+)([KMGT]?)")


def swap_usage(text):
    """(used, total) bytes in a vm.swapusage reading, or None for one that names neither."""
    sizes = {name: float(number) * 1024 ** "BKMGT".index(unit or "B")
             for name, number, unit in SWAP_SIZE.findall(text or "")}
    return (int(sizes["used"]), int(sizes["total"])) if {"used", "total"} <= sizes.keys() else None


def wired_bytes(text):
    """System wired bytes from one vm_stat snapshot, using the page size reported in that snapshot."""
    if not text: return None
    page_size = re.search(r"^Mach Virtual Memory Statistics: \(page size of ([0-9]{1,20}) bytes\)$", text, re.MULTILINE)
    pages = re.search(r"^Pages wired down:[ \t]*([0-9]{1,20})\.$", text, re.MULTILINE)
    if page_size and pages and (size := int(page_size[1])) > 0:
        return int(pages[1]) * size
    return None


def doctor_wired_bytes(health):
    """An optional local-only observation, kept out of the routine host-health and placement surveys."""
    if os.environ.get(HEALTH_RECORDING): return (health or {}).get("wiredBytes")
    return wired_bytes(output(["/usr/bin/vm_stat"], {**os.environ, "LC_ALL": "C"}, timeout=2))


def host_health():
    """What `qk doctor` and the Farm tab judge a Mac's memory by (host_health.warnings): its physical memory
    (memoryBytes), its swap used and total and its memory pressure level (memoryLevel, as memory_level reads it),
    None when unread, and its HEALTH_LARGEST largest processes by resident
    memory, each with its PID, executable name, resident bytes and seconds since it started. It lists processes
    without their arguments. On 2026-11-15 another Mac's fseventsd held 34 of its 64 GB after 15 days and swap
    was full, so a gate timed out with none of its tests failed; nothing named the process. With HEALTH_RECORDING
    set, the reading it names, or None when it cannot be read."""
    recording = os.environ.get(HEALTH_RECORDING)
    if recording:
        try: found = json.loads(Path(recording).read_text())
        except (OSError, ValueError): return None
        return found if isinstance(found, dict) else None
    memory = output(["sysctl", "-n", "hw.memsize"])
    swap = swap_usage(output(["sysctl", "-n", "vm.swapusage"]))
    reading = {"memoryBytes": int(memory) if memory and memory.isdigit() else None,
               "swapUsedBytes": swap and swap[0], "swapTotalBytes": swap and swap[1],
               "memoryLevel": memory_level(), "largest": None}
    listed = output(list(HEALTH_LISTING))
    if listed is not None:
        rows = [row for row in (line.split(None, 3) for line in listed.splitlines())
                if len(row) == 4 and row[0].isdigit() and row[1].isdigit()]
        rows.sort(key=lambda row: -int(row[1]))
        reading["largest"] = [{"pid": int(pid), "name": Path(command).name, "residentBytes": int(rss) * 1024,
                               "seconds": None if elapsed(etime) == float("inf") else elapsed(etime)}
                              for pid, rss, etime, command in rows[:HEALTH_LARGEST]]
    return reading


# The ~/.zshenv lines that keep a command an agent wrote for bash from waiting forever in zsh: without them a pattern
# that matches no file is an error, which leaves `grep WORD $(echo DIR/*/log)` reading standard input, and `time`
# prints no line that starts with `real`. Two such commands ran for 20 and 29 hours (vocaro/queuekeeper#726).
ZSH_LINES = ("setopt NO_NOMATCH", r"TIMEFMT=$'\nreal\t%*E\nuser\t%*U\nsys\t%*S'")
ZSH_CHECK = ('[[ -o nomatch ]] && a=0 || a=1; [[ $TIMEFMT == *real* ]] && b=1 || b=0; '
             'builtin echo; builtin echo "queuekeeper-zsh $a $b"')


def zsh_lacks():
    """Which of ZSH_LINES have no effect in a new zsh of this account, or None when its shell is not zsh or did not say.
    zsh itself is asked, and nothing it printed is kept: ~/.zshenv can hold private values."""
    shell = pwd.getpwuid(os.getuid()).pw_shell
    if Path(shell).name != "zsh": return None
    fresh = {name: value for name, value in os.environ.items() if name not in ("ZDOTDIR", "TIMEFMT")}
    try: printed = output([shell, "-c", ZSH_CHECK], fresh, timeout=5) or ""
    except UnicodeDecodeError: return None
    said = re.search(r"^queuekeeper-zsh ([01]) ([01])$", printed, re.MULTILINE)
    return [line for line, works in zip(ZSH_LINES, said.groups()) if works == "0"] if said else None


def add_zsh_lines():
    """Append those of ZSH_LINES that have no effect to ~/.zshenv, without reading it, and return them. Lines that still
    have none, as after a `return` in the file, are taken out again, so that a repeat never piles them up."""
    lacks = zsh_lacks()
    if lacks is None: raise ValueError("the account's shell is not zsh, or zsh did not answer")
    if not lacks: return []
    path = Path.home() / ".zshenv"
    added = "\n".join(["", "# For commands that agents write for bash (qk farm setup --zsh-lines)", *lacks, ""]).encode()
    with path.open("ab") as file:
        before = file.tell()
        file.write(added)
    if zsh_lacks() == []: return lacks
    if path.stat().st_size != before + len(added):
        raise ValueError("the lines were added to ~/.zshenv but had no effect, and the file has changed since: check its end")
    os.truncate(path, before)
    raise ValueError("the lines had no effect at the end of ~/.zshenv, so they were taken out again. The file may return "
                     "early, or ZDOTDIR may name another folder: add them by hand where zsh reads them")


def toolchain(developer_dir):
    """The Mac's identity and local diagnostics that `qk doctor` compares. A platform's own inventory, such as the
    Apple plugin's default Xcode and simulator runtimes, comes from its plugin's host program."""
    return {**identity(developer_dir), **environment_inventory(),
            "deviceRecord": device_record(), "pythonCrashes": python_crash_reports(), "hostHealth": host_health(),
            "qkOnPath": shutil.which("qk"), "zshLacks": zsh_lacks()}


class Usage(ctypes.Structure):
    """<sys/resource.h>'s struct rusage_info_v4, which proc_pid_rusage fills for RUSAGE_INFO_V4."""
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 16), ("bytesRead", ctypes.c_uint64),
                ("bytesWritten", ctypes.c_uint64), ("times", ctypes.c_uint64 * 9), ("logicalWrites", ctypes.c_uint64),
                ("rest", ctypes.c_uint64 * 7)]


_libproc = []


def disk_writes(pid):
    """The bytes a process has written to files since it started, or None where they cannot be read.
    proc_pid_rusage reads the account's own processes without sudo. Its logical writes count a write
    when it is made, flushed or not, and to a file deleted since, but no write to a pipe or /dev/null;
    its disk I/O counted a buffered 4 MiB not at all, only what the process flushed itself (macOS
    27.0, October 2026)."""
    if not _libproc:
        try: _libproc.append(ctypes.CDLL("/usr/lib/libproc.dylib"))
        except OSError: _libproc.append(None)
    usage = Usage()
    if _libproc[0] is None or _libproc[0].proc_pid_rusage(pid, 4, ctypes.byref(usage)) != 0:
        return None
    return usage.logicalWrites


# Run these native calls in a child so a proc reference blocked in the kernel cannot keep the remote dispatch's
# Python process from exiting. The host program itself can run from `python -c`, without a checkout to import.
LAUNCH_CANDIDATES_SCRIPT = """
import ctypes
import json
import sys
import time

class BSDInfo(ctypes.Structure):
    # The public <sys/proc_info.h> proc_bsdinfo returned by PROC_PIDTBSDINFO.
    _fields_ = [("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("exitStatus", ctypes.c_uint32),
                ("pid", ctypes.c_uint32), ("parent", ctypes.c_uint32), ("uid", ctypes.c_uint32),
                ("credentials", ctypes.c_uint32 * 6), ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
                ("files", ctypes.c_uint32), ("group", ctypes.c_uint32), ("job", ctypes.c_uint32),
                ("tty", ctypes.c_uint32), ("ttyGroup", ctypes.c_uint32), ("nice", ctypes.c_int32),
                ("started", ctypes.c_uint64), ("microseconds", ctypes.c_uint64)]


def candidates(library, uid, claimed, deadline):
    try:
        capacity = 1024
        for _ in range(3):
            buffer = (ctypes.c_int * capacity)()
            size = library.proc_listpids(6, 1, buffer, ctypes.sizeof(buffer))  # PROC_PPID_ONLY
            if size <= 0 or size % ctypes.sizeof(ctypes.c_int): return None
            if size < ctypes.sizeof(buffer): break
            capacity *= 2
        else:
            return None
        candidates = []
        for pid in buffer[:size // ctypes.sizeof(ctypes.c_int)]:
            if time.monotonic() >= deadline: break
            if pid <= 0: continue
            info = BSDInfo()
            if library.proc_pidinfo(pid, 3, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
                continue  # It ended or its identity is unreadable.
            if info.pid == pid and info.parent == 1 and info.uid == uid and info.started >= claimed - 1:
                candidates.append((pid, info.started))
        return candidates
    except (OSError, AttributeError):
        return None

if __name__ == "__main__":
    try: library = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError: library = None
    print(json.dumps(None if library is None else candidates(library, int(sys.argv[1]), float(sys.argv[2]),
                                                             time.monotonic() + float(sys.argv[3]))))
"""


def launch_candidates(uid, claimed, deadline):
    """PID and birth of this account's recent launchd children, without a full proc-reference or argument census.

    PROC_PPID_ONLY lists PID numbers under the kernel's process-list lock; it need not take a reference to every
    process as KERN_PROC_ALL does. Query metadata only for those children and leave unknown identities unrecorded.
    A missing PID-list API falls back to the former listing; an individual unreadable child is not evidence.
    A child whose native calls outlast the sample deadline is killed and reaped separately, like ps."""
    remaining = deadline - time.monotonic()
    if remaining <= 0: return []
    try:
        output = listing_output([sys.executable, "-I", "-S", "-c", LAUNCH_CANDIDATES_SCRIPT, str(uid), str(claimed),
                                 str(LAUNCH_SAMPLE_SECONDS)], remaining)
        found = json.loads(output)
        return None if found is None else [tuple(candidate) for candidate in found]
    except subprocess.TimeoutExpired:
        return []
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def census_event(event, directory=None):
    """Keep bounded live census evidence, shared with the native supervisor, without listing any processes."""
    try:
        row = {"time": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(),
               "load": list(os.getloadavg()), **event}
        if sys.platform == "darwin" and event.get("state") == "completed":
            with contextlib.suppress(OSError, AttributeError):
                level = ctypes.c_int()
                size = ctypes.c_size_t(ctypes.sizeof(level))
                if ctypes.CDLL(None).sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(level),
                                                ctypes.byref(size), None, 0) == 0:
                    row["pressure"] = level.value
        path = (directory or admission_directory()) / "slow-census.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(row) + "\n").encode()
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_size + len(data) > SLOW_CENSUS_LIMIT:
                    path.replace(path.with_name("slow-census.1.jsonl"))
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o600)
            try: os.write(descriptor, data)
            finally: os.close(descriptor)
    except Exception:
        pass  # Diagnostics cannot fail a census or hold up a concurrent caller.


def listing_output(command, timeout, *, observe=False, result=False, reap_key=None):
    """Return stdout or a CompletedProcess by the deadline, even if reaping blocks."""
    key = tuple(command) if reap_key is None else reap_key
    with _listing_reaps_lock:
        pending = _listing_reaps.get(key, set())
        pending = {process for process in pending if process.poll() is None}
        if pending:
            _listing_reaps[key] = pending
            raise subprocess.TimeoutExpired(command, timeout)
        _listing_reaps.pop(key, None)
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    began = time.monotonic()
    target = {"kind": "ps", "pid": process.pid, "callerPid": os.getpid()}
    watch = observe and Path(command[0]).name == "ps"
    try:
        first = min(timeout, SLOW_LISTING_SECONDS) if watch else timeout
        try:
            output = process.communicate(timeout=max(0, first - (time.monotonic() - began)))
        except subprocess.TimeoutExpired:
            if first == timeout: raise
            census_event({**target, "state": "pending", "wallSeconds": time.monotonic() - began})
            output = process.communicate(timeout=max(0, timeout - (time.monotonic() - began)))
        return subprocess.CompletedProcess(command, process.returncode, *output) if result else output[0]
    except BaseException:
        kill_error = None
        try: process.kill()
        except OSError as error: kill_error = str(error)
        if process.poll() is None:
            with _listing_reaps_lock:
                _listing_reaps.setdefault(key, set()).add(process)
            if watch:
                census_event({**target, "state": "reaping", "wallSeconds": time.monotonic() - began,
                              **({"killError": kill_error} if kill_error else {})})
            def reap():
                try:
                    process.wait()
                    if watch:
                        census_event({**target, "state": "reaped", "wallSeconds": time.monotonic() - began})
                finally:
                    with _listing_reaps_lock:
                        pending = _listing_reaps.get(key, set())
                        pending.discard(process)
                        if not pending: _listing_reaps.pop(key, None)
            with contextlib.suppress(RuntimeError):
                threading.Thread(target=reap, daemon=True, name="listing reap").start()
        raise
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None: stream.close()


def listing(command, timeout=60, clock=time.monotonic):
    """Read stdout regardless of exit status (lsof may exit 1 for no match). Log slow or timed-out listings."""
    began, outcome, found = clock(), "ended", None
    try:
        found = listing_output(command, timeout, observe=True)
    except subprocess.TimeoutExpired:
        outcome = "timed out"
    except (OSError, subprocess.SubprocessError):
        return None
    took = clock() - began
    if took >= SLOW_LISTING_SECONDS: log_slow_listing(command, took, outcome, timeout)
    return found


def elapsed(text):
    """Seconds in a ps etime, [[DD-]HH:]MM:SS, or infinity for one it cannot read."""
    days, _, rest = text.rpartition("-")
    try:
        seconds = 0
        for part in rest.split(":"): seconds = seconds * 60 + int(part)
        return seconds + int(days or 0) * 86400
    except ValueError:
        return float("inf")


def log_slow_listing(command, took, outcome, timeout, directory=None):
    """Record slow listings with bounded load, memory and process diagnostics. Never raise on a logging failure."""
    try:
        line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "command": list(command),
                "seconds": round(took, 2), "outcome": outcome, "timeout": timeout, "pid": os.getpid(),
                "caller": " ".join(sys.argv[:3])[:200]}
        with contextlib.suppress(OSError): line["load"] = [round(value, 1) for value in os.getloadavg()]
        deadline = time.monotonic() + LISTING_DIAGNOSTIC_SECONDS
        def quick(command):
            remaining = deadline - time.monotonic()
            if remaining <= 0: return None
            try: return listing_output(command, remaining).strip() or None
            except (OSError, subprocess.SubprocessError): return None
        line["pressure"] = quick(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
        line["swap"] = quick(["sysctl", "-n", "vm.swapusage"])
        states = quick(["ps", "-A", "-o", "pid=,stat=,etime=,wchan=WAIT_CHANNEL__________,comm="])
        if states is not None:
            rows = [row for row in (text.split(None, 4) for text in states.splitlines())
                    if len(row) == 5 and row[0].isdigit()]
            line["processes"] = len(rows)
            waiting = [row for row in rows if "U" in row[1]][:SLOW_LISTING_KEPT]
            line["uninterruptible"] = [" ".join([*row[:3], row[4]]) for row in waiting]
            line["uninterruptibleWaitChannels"] = {row[0]: row[3] for row in waiting}
            names = {}
            for row in rows:
                if elapsed(row[2]) <= took + 5: names[Path(row[4]).name] = names.get(Path(row[4]).name, 0) + 1
            line["startedDuring"] = dict(sorted(names.items(), key=lambda item: -item[1])[:SLOW_LISTING_KEPT])
        path = (directory or admission_directory()) / SLOW_LISTING_LOG
        data = (json.dumps(line) + "\n").encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            size = path.stat().st_size
            if size and size + len(data) > SLOW_LISTING_LIMIT:
                path.replace(path.with_name(PREVIOUS_SLOW_LISTING_LOG))
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
        try: os.write(descriptor, data)
        finally: os.close(descriptor)
        return True
    except Exception:
        return False


def process_table(text):
    """The processes a `ps -axww -o pid=,ppid=,uid=,lstart=,args=` listing names, by PID: each
    one's parent, user ID, start with its spacing collapsed, and command line."""
    table = {}
    for line in (text or "").splitlines():
        parts = line.split(None, 8)
        if len(parts) < 8 or not all(part.isdigit() for part in parts[:3]): continue
        table[int(parts[0])] = {"parent": int(parts[1]), "uid": int(parts[2]), "start": " ".join(parts[3:8]),
                                "args": parts[8] if len(parts) > 8 else ""}
    return table


def working_directories(text):
    """Each process's working directory, from an `lsof -Fpn -d cwd` listing."""
    found, pid = {}, None
    for line in (text or "").splitlines():
        if line[:1] == "p" and line[1:].isdigit(): pid = int(line[1:])
        elif line[:1] == "n" and pid is not None: found[pid] = line[1:]
    return found


def started(start):
    """A start as ps prints it, in seconds since the epoch, or None."""
    try: return time.mktime(time.strptime(start, STARTED))
    except (TypeError, ValueError, OverflowError): return None


def identities(records):
    """(PID, start with its spacing collapsed) of each record that names an integer PID, the start
    None where a record has none."""
    return [(record["pid"], " ".join(record["start"].split()) if isinstance(record.get("start"), str) else None)
            for record in records if isinstance(record, dict) and isinstance(record.get("pid"), int)]


def own_open(path):
    """A file this account owns, open for reading as bytes, or raise OSError: a link, another kind of file or another
    account's is refused. The guard's default folder, /tmp, is every account's to write in, and what the guard and the
    process records say decides which processes recovery stops."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode): raise OSError(f"{path} is no regular file")
        if found.st_uid != os.geteuid(): raise PermissionError(f"{path} belongs to another account")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def own_text(path):
    """The text of a file this account owns (own_open)."""
    with own_open(path) as stream: return stream.read().decode()


def exposed(path):
    """Whether another account can put a file at path, as in /tmp. That the file there is this account's then does not
    show that this account put it there: another can hard-link one of its files and move the link in later, even an
    old guard. So what such a file says is checked against what only this account can write."""
    try: found = os.stat(Path(path).parent)
    except OSError: return True
    return found.st_uid != os.geteuid() or bool(found.st_mode & 0o022)


def own_folder(path, make=False):
    """Whether path is a folder this account owns, made first where make asks for it. In /tmp nobody else can then
    replace it, so what is written in it stays this account's."""
    if make:
        with contextlib.suppress(OSError): Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
    try: found = os.lstat(path)
    except OSError: return False
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.geteuid()


def guard_state(text):
    """A guard's text parsed, or None when it lacks admission's marker and owners object."""
    try: state = json.loads(text)
    except ValueError: return None
    return state if isinstance(state, dict) and state.get("vocaroEngineering") == 1 \
        and isinstance(state.get("owners"), dict) else None


def guard_usable(path):
    """Whether the guard at path is a file of this account's that reads as a guard, or its name is free."""
    try: return guard_state(own_text(path)) is not None
    except FileNotFoundError: return True
    except (OSError, ValueError): return False


_slot_folders = {}


def beside_slots(environment, name):
    """The path of name in the slot directory of environment, which only this account can write in, or None when macOS
    cannot say where that is."""
    given = environment.get("HEAVY_SLOT_DIR")
    if given: return Path(given) / name
    if "default" not in _slot_folders:
        base = output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"]) if sys.platform == "darwin" else None
        # Off macOS the slot directory is in /tmp too, so there is no private place to name.
        _slot_folders["default"] = Path(base) / SLOTS if isinstance(base, str) and os.path.isabs(base) else None
    return None if _slot_folders["default"] is None else _slot_folders["default"] / name


def guard_places(environment, lock=None):
    """Where the guard may be: its usual path, and where admission keeps it while another account holds that name, or
    None for a guard with one place: the one QUEUEKEEPER_GATE_LOCK_FILE names, or that of a namespace HEAVY_SLOT_DIR
    names alone, in that folder with its slots and its log, by which an entry is judged."""
    shared = Path(environment.get("QUEUEKEEPER_GATE_LOCK_FILE", lock or GATE_LOCK) + GUARD_SUFFIX)
    if "QUEUEKEEPER_GATE_LOCK_FILE" in environment: return shared, None
    aside = beside_slots(environment, shared.name)
    return (aside, None) if environment.get("HEAVY_SLOT_DIR") else (shared, aside)


def guard_file(environment, lock=None):
    """Admission's guard in this environment's namespace. The usual path is free while nothing is admitted, and /tmp lets
    any account take a free name for good. Admission then keeps its guard in the slot directory instead, until that one's
    last entry goes, so that no account's file is trusted and none holds this account's work up."""
    shared, aside = guard_places(environment, lock)
    if aside is None or not os.path.lexists(aside) and guard_usable(shared): return shared
    return aside


def guard_folder(environment, suffix, lock=None):
    """The folder of that suffix beside the guard, chosen as guard_file chooses."""
    shared, aside = guard_places(environment, lock)
    shared = Path(f"{shared}{suffix}")
    if aside is None or own_folder(shared): return shared
    aside = Path(f"{aside}{suffix}")
    return aside if os.path.lexists(shared) or os.path.lexists(aside) else shared


def guard_folders(environment, suffix, first, lock=None):
    """The folders of that suffix to read: first, and the others beside a place the guard may be, as what registered in
    one goes on when the guard's place changes."""
    beside = [Path(f"{place}{suffix}") for place in guard_places(environment, lock) if place is not None]
    return [first, *(folder for folder in beside if folder != first and own_folder(folder))]


def guards(environment, lock=None):
    """{path: state} of each guard of this environment that reads as one: at the usual path, and in the slot directory.
    Both hold work when an older Queuekeeper has admitted some at the usual path since the guard moved aside."""
    found = {}
    for path in guard_places(environment, lock):
        try: state = None if path is None else guard_state(own_text(path))
        except (OSError, ValueError): continue
        if state is not None: found[path] = state
    return found


def guard_states(environment, lock=None):
    """The state of each of an environment's guards."""
    return list(guards(environment, lock).values())


def guard_owners():
    """The owners heavy-work admission's guard records, as resources.guard_owners reads them."""
    return identities([owner for state in guard_states(os.environ) for owner in state["owners"].values()
                       if isinstance(owner, dict) and isinstance(owner.get("start"), str)])


def local_pause():
    return admission_directory() / "local-pause"


DAYS = "mon tue wed thu fri sat sun".split()


def downtime_intervals(rule, now):
    try:
        zone = ZoneInfo(rule["zone"])
    except ZoneInfoNotFoundError:
        raise ValueError(f"unknown time zone {rule['zone']}") from None
    days = rule["days"]
    pattern = "%H:%M" if days else "%Y-%m-%dT%H:%M"
    start, end = (datetime.strptime(rule[key], pattern) for key in ("start", "end"))
    if not days:
        if end <= start:
            raise ValueError("end must follow start")
        yield start.replace(tzinfo=zone).astimezone(timezone.utc), end.replace(tzinfo=zone).astimezone(timezone.utc)
        return
    if not set(days) <= set(DAYS):
        raise ValueError("use comma-separated days from " + ",".join(DAYS))
    today = now.astimezone(zone).date()
    for offset in range(-1, 9):
        day = today + timedelta(days=offset)
        if DAYS[day.weekday()] in days:
            first = datetime.combine(day, start.time(), zone)
            last = datetime.combine(day + timedelta(days=int(end <= start)), end.time(), zone)
            yield first.astimezone(timezone.utc), last.astimezone(timezone.utc)


def scheduled_downtime(rules, now=None):
    if not rules:
        return None
    now = now or datetime.now(timezone.utc)
    until = now
    continuous = False
    reasons = []
    windows = sorted((start, end, rule["reason"] or name) for name, rule in rules.items()
                     for start, end in downtime_intervals(rule, now))
    for start, end, reason in windows:
        if start > until:
            break
        if end > until:
            reasons.append(reason)
            until = end
            if start > now + timedelta(days=7) and all(rule["days"] for rule in rules.values()):
                continuous = True
    if reasons:
        finish = "weekly without a break" if continuous else f"until {until.isoformat()}"
        return f"scheduled downtime {finish} ({', '.join(dict.fromkeys(reasons))})"


def local_downtime():
    try:
        rules = json.loads((admission_directory() / "farm.json").read_text()).get("downtime")
    except FileNotFoundError:
        return None
    except (ValueError, AttributeError, OSError):
        return "cannot read local downtime"
    return scheduled_downtime(rules)


def farm_pauses():
    """Each initiating Mac owns one independent stop, shared by every project in this account."""
    path = admission_directory() / "farm-pauses.json"
    try:
        stops = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(stops, dict) or not all(isinstance(key, str) and isinstance(why, str)
                                             for key, why in stops.items()):
        raise ValueError(f"cannot read farm pauses in {path}")
    return stops


def farm_pause_reason():
    stops = farm_pauses()
    if stops:
        return "farm paused by " + "; ".join(stops.values()) + "; run `qk resume` on the initiating Mac"


def change_farm_pause(target, owner, reason):
    """Acknowledge only after any admission or enqueue already committing here has finished."""
    if not target or target != hardware_id():
        raise ValueError("the Mac's hardware identity does not match the farm")
    if not isinstance(owner, str) or not owner or (reason is not None and not isinstance(reason, str)):
        raise ValueError("invalid farm pause request")
    directory = slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    path = admission_directory() / "farm-pauses.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_EX)
        stops = farm_pauses()
        if reason is None:
            stops.pop(owner, None)
        else:
            stops[owner] = reason
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps(stops), encoding="utf-8")
        os.replace(partial, path)
    return {"id": target, "pauses": stops, "running": [item["pid"] for item in guard_entries() if alive(item)]}


def locally_paused():
    return bool(farm_pause_reason()) or individual_pause()


def individual_pause():
    try:
        local_pause().stat()
    except FileNotFoundError:
        return bool(local_downtime())
    return True


def maintenance_pending():
    """A durable receiver fence. An unreadable record holds work until reviewed."""
    try:
        value = json.loads((admission_directory() / "farm-restart.json").read_text())
        return not (isinstance(value, dict) and value.get("version") == 1
                    and attempt_id(value.get("id")) and value.get("state") in ("complete", "cancelled"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def admission_directory():
    """Where the admission log is: a HEAVY_SLOT_DIR namespace's own, else in the account's durable state."""
    return Path(os.environ["HEAVY_SLOT_DIR"]) if os.environ.get("HEAVY_SLOT_DIR") else \
        Path(pwd.getpwuid(os.getuid()).pw_dir) / ADMISSION_STATE


def landing_marker(identity, directory=None):
    """The persistent lock inode for a push destination. Keep the file when the last worker ends."""
    return (admission_directory() if directory is None else directory) / "landings" / f"{identity}.lock"


def active_landing(identity, directory=None):
    """Only a held lock counts, so an ended or crashed process leaves no active landing."""
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        return None
    try:
        with landing_marker(identity, directory).open("rb") as marker:
            try: fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: return True
    except FileNotFoundError:
        pass
    except OSError:
        return None
    return False


def slot_directory():
    """Where admission's slot files are, as resources.slot_directory finds them: a HEAVY_SLOT_DIR namespace,
    else the legacy namespace in the user's temporary directory, whatever TMPDIR a command sets."""
    if os.environ.get("HEAVY_SLOT_DIR"): return Path(os.environ["HEAVY_SLOT_DIR"])
    if sys.platform != "darwin": return Path("/tmp") / SLOTS
    base = output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"])
    if not base or not os.path.isabs(base):
        raise RuntimeError(f"Cannot establish the host resource directory: getconf DARWIN_USER_TEMP_DIR answered "
                           f"{str(base)[:80]!r}, not an absolute path")
    return Path(base) / SLOTS


def limits(sources=None):
    """The admission limits the capacity reading needs, by key: HEAVY_SLOTS, HEAVY_SLOTS_MAX, HEAVY_BUSY_LIMIT and
    HEAVY_SETTLE_SECONDS, each from its environment variable, else the host's limits file, admission-limits.json
    beside the admission log, as a number or {"perCore": F}, else its default, as resources.limits reads them,
    which this file cannot import (#49). A file or variable admission could not read raises ValueError naming it, as admission does:
    its owner fixes it rather than queuekeeper guessing. sources, a dict, is given where each comes from, by key:
    its variable's name, the file's path or "default", as resources.limits names them, so that a line quoting another
    Mac's limit can say where it is set (limit_sources, vocaro/queuekeeper#29)."""
    sources = {} if sources is None else sources
    cores = os.cpu_count() or 1
    path = admission_directory() / ADMISSION_LIMITS
    try: text = path.read_text()
    except FileNotFoundError: text = None
    except OSError as error: raise ValueError(f"Invalid resource limits: {path} cannot be read: {error}")
    configured = {}
    if text is not None:
        try: data = json.loads(text)
        except ValueError as error: raise ValueError(f"Invalid resource limits: {path} is not JSON: {error}")
        if not isinstance(data, dict): raise ValueError(f"Invalid resource limits: {path} holds no JSON object")
        for key, value in data.items():
            if key not in LIMIT_KEYS: continue  # whatever a later toolkit adds
            counts = LIMIT_KEYS[key][1]
            number = lambda found: isinstance(found, (int, float)) and not isinstance(found, bool) and found >= 0
            if isinstance(value, dict) and set(value) == {"perCore"} and number(value["perCore"]) and value["perCore"] > 0:
                share = value["perCore"] * cores
                configured[key] = max(1, int(share)) if counts else float(share)
            elif number(value) and (not counts or float(value).is_integer()):
                configured[key] = int(value) if counts else float(value)
            else:
                raise ValueError(f"Invalid resource limits: {path} sets {key} to {json.dumps(value)}, not a "
                                 f"{'whole ' if counts else ''}number at or above 0 or {{\"perCore\": F}} with F above 0")
    found, slots = {}, None
    for key, (variable, counts, default) in LIMIT_KEYS.items():
        if variable in os.environ:
            try: found[key] = int(os.environ[variable]) if counts else float(os.environ[variable])
            except ValueError:
                raise ValueError(f"Invalid resource limits: {variable}={os.environ[variable]} is not a "
                                 f"{'whole ' if counts else ''}number")
            sources[key] = variable
        elif key in configured: found[key], sources[key] = configured[key], str(path)
        else: found[key], sources[key] = default(cores, slots), "default"
        if key == "slots": slots = found[key]
    if found["slots"] < 1 or found["slotsMax"] < found["slots"] or found["settleSeconds"] < 0:
        raise ValueError(f"Invalid resource limits: HEAVY_SLOTS={found['slots']} must be at least 1, "
                         f"HEAVY_SLOTS_MAX={found['slotsMax']} at least HEAVY_SLOTS, and HEAVY_SETTLE_SECONDS at least 0")
    return found


# An environment belongs to a physical Mac, independently of the name each sender gives it. Keep
# the definitions and outstanding reservations in one atomic file beside mac-settings.json. Like
# mac_settings, this must also work in the standalone host program before there is a checkout.
ENVIRONMENTS = "environments.json"
ENVIRONMENT_VERSION = 1
ENVIRONMENT_LIMITS = "environment-limits.json"
BASELINE_SETUP_MARKER = "baseline-setups"
ENVIRONMENT_ATTEMPT_MARKER = "environment-attempts"
ENVIRONMENT_PLACEMENT_VERSION = 1
ENVIRONMENT_RUNNER_PROTOCOL = 1
ATTEMPT_STATES = ("reserved", "preparing", "ready", "running", "collecting", "disposing", "released", "quarantined")
ATTEMPT_EDGES = {
    "reserved": {"preparing", "released"},
    "preparing": {"preparing", "ready", "collecting", "quarantined"},
    "ready": {"running", "collecting", "quarantined"},
    "running": {"collecting", "quarantined"},
    "collecting": {"collecting", "disposing", "released", "quarantined"},
    "disposing": {"collecting", "disposing", "released", "quarantined"},
    "quarantined": {"collecting", "quarantined"},
}
ENVIRONMENT_PROFILE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def environment_operator():
    """A farm operator command, never the command of a lane, admission, dispatch, trial or queue."""
    if any(os.environ.get(key) for key in (
            "QUEUEKEEPER_PROJECT_CHECKOUT", "QUEUEKEEPER_RESOURCE_TOKEN", "QUEUEKEEPER_SELF_LANE",
            "QUEUEKEEPER_LANE", "QUEUEKEEPER_DISPATCHED_FROM", "QUEUEKEEPER_QUEUE_GATE",
            "QUEUEKEEPER_MERGE_QUEUE_ROUND", "QUEUEKEEPER_QUEUE_PUSH", "QUEUEKEEPER_TRIAL")):
        raise ValueError("only the operator can change farm settings outside a project run")


def environment_key(provider, profile):
    if provider != "tart": raise ValueError("unknown environment provider")
    if not isinstance(profile, str) or len(profile) > 63 or not ENVIRONMENT_PROFILE.fullmatch(profile):
        raise ValueError("use an isolation profile of up to 63 lowercase letters, digits and single hyphens")
    return provider, profile


def environment_label(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,126}", value)


STRICT_MODE = "strict"
FRESH_MODE = "fresh-provisioning"
SYSTEM_KEYCHAIN_POLICY = "allow-system-records"
UNKNOWN_FRESH_FACTS = ("personalAccounts", "reusableSigningKeys", "accountState", "guiGrants", "allConsoleSessions")


def environment_mode(contract):
    return contract.get("mode", STRICT_MODE) if isinstance(contract, dict) else STRICT_MODE


def provisioning_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def environment_contract(provider, value, pending=False):
    """The portable parts of a profile. A pending import may still have to discover two versions."""
    if not (isinstance(value, dict) and {"version", "os", "toolchain", "runnerProtocol", "network", "gui"} <= set(value) <=
            {"version", "os", "toolchain", "runnerProtocol", "network", "gui", "mode", "systemKeychain"}
            and all(type(value[k]) is int and value[k] > 0 for k in ("version", "runnerProtocol"))
            and all((pending and value[k] is None) or environment_label(value[k]) for k in ("os", "toolchain"))
            and value["network"] in ("none", "outbound") and type(value["gui"]) is bool):
        raise ValueError("invalid environment contract, OS, toolchain or protocol version")
    mode = environment_mode(value)
    if mode not in (STRICT_MODE, FRESH_MODE) or (mode == FRESH_MODE and (
            provider != "tart" or value["network"] != "none")):
        raise ValueError("fresh-provisioning requires a disconnected Tart profile")
    if "systemKeychain" in value and (value["systemKeychain"] != SYSTEM_KEYCHAIN_POLICY or
            mode != FRESH_MODE or value["gui"]):
        raise ValueError("System keychain records require explicit fresh-provisioning CLI approval")
    return {key: field for key, field in value.items() if key != "mode" or mode == FRESH_MODE}


def environment_registration(item, revision, held, uncertain):
    """Validate the public fields in a file or reply. Never forward private or unfamiliar fields."""
    if not isinstance(item, dict): raise ValueError("invalid environment registration")
    provider, profile = environment_key(item.get("provider"), item.get("profile"))
    verified = item.get("verifiedAt")
    if not (type(item.get("revision")) is int and 0 < item["revision"] <= revision
            and item.get("ownership") in ("imported", "managed") and type(item.get("paused")) is bool
            and type(item.get("capacity")) is int and item["capacity"] > 0 and type(held) is type(uncertain) is int
            and 0 <= uncertain <= held <= item["capacity"] and "verifiedAt" in item
            and ((verified is None and not held) or (isinstance(verified, str) and
                 re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", verified)))):
        raise ValueError("invalid environment registration")
    contract = environment_contract(provider, item.get("contract"), pending=verified is None)
    # Accept only the public protocol label when reconstructing a survey. Never export the recipe.
    measured = item.get("baseline") if "leases" in item else item
    desktop = measured.get("desktopProtocol") if verified and contract["gui"] and isinstance(measured, dict) else None
    fresh_id = measured.get("provisioningId") if isinstance(measured, dict) else None
    if verified and environment_mode(contract) == FRESH_MODE and not provisioning_id(fresh_id):
        raise ValueError("fresh-provisioning registration lacks verified preparation evidence")
    if (verified and environment_mode(contract) == FRESH_MODE and contract["gui"]
            and desktop not in ("desktop-v1-ui", "desktop-v1-books", "desktop-v1-picker")):
        raise ValueError("fresh-provisioning GUI registration lacks independently verified desktop evidence")
    repairing = bool(item.get("doctorReplacement") or item.get("repairPending"))
    if repairing: state = "repairing"
    elif uncertain: state = "uncertain"
    elif item["paused"]: state = "draining" if held else "paused"
    elif not verified: state = "pending"
    elif held >= item["capacity"]: state = "full"
    else: state = "ready"
    return {"provider": provider, "profile": profile, "revision": item["revision"], "contract": contract,
            "ownership": item["ownership"], "capacity": item["capacity"], "verifiedAt": verified,
            "paused": item["paused"], "state": state, "inUse": held, "uncertain": uncertain,
            **({"desktopProtocol": desktop} if environment_label(desktop) else {}),
            **({"provisioningId": fresh_id, "unknownGuestFacts": list(UNKNOWN_FRESH_FACTS)}
               if verified and environment_mode(contract) == FRESH_MODE else {}),
            **({"repairPending": True} if repairing else {})}


def environment_limits():
    """The operator's budget for all isolated jobs on this physical Mac, in GiB and admission slots."""
    path = admission_directory() / ENVIRONMENT_LIMITS
    try: value = json.loads(path.read_text())
    except FileNotFoundError: return None
    except (OSError, ValueError): raise ValueError(f"cannot read {path.name}") from None
    positive = lambda n: type(n) is int and n > 0
    if not (isinstance(value, dict) and set(value) == {"vmCount", "memoryGiB", "diskMarginGiB", "profiles"}
            and type(value["vmCount"]) is int and value["vmCount"] >= 0
            and positive(value["memoryGiB"]) and positive(value["diskMarginGiB"])
            and isinstance(value["profiles"], dict)):
        raise ValueError(f"invalid {path.name}: give vmCount, memoryGiB, diskMarginGiB and profiles")
    for key, cost in value["profiles"].items():
        provider, _, profile = key.partition(":")
        environment_key(provider, profile)
        if not (isinstance(cost, dict) and set(cost) == {"slots", "memoryGiB", "diskGiB"}
                and all(positive(n) for n in cost.values())):
            raise ValueError(f"invalid {path.name} cost for {key}: give positive slots, memoryGiB and diskGiB")
    return value


def environment_space():
    """The data volume that hosts the baseline and disposable environment."""
    try: usage = shutil.disk_usage(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except OSError: return None, None
    return usage.total // (1 << 30), usage.free // (1 << 30)


def environment_placement(data, *, repairing=None):
    """Read-only budget facts, also read under the registry lock on the receiving Mac.
    A lease of either provider consumes its declared costs until confirmed released."""
    policy = environment_limits()
    if policy is None: return {"version": ENVIRONMENT_PLACEMENT_VERSION, "error": f"no {ENVIRONMENT_LIMITS}"}
    memory, storage, guests = 0, 0, 0
    for setup in data.get("baselineSetups", {}).values():
        memory += setup["cost"]["memoryGiB"]
        storage += setup["cost"]["diskGiB"]
        guests += 1
    for item in data["registrations"]:
        pending = item.get("doctorReplacement")
        if pending and (item["provider"], item["profile"]) != repairing:
            cost = pending["cost"]
            memory += cost["memoryGiB"]
            storage += cost["diskGiB"]
            if item["provider"] == "tart": guests += 1
        for token in item["leases"]:
            cost = item.get("leaseCosts", {}).get(token)
            if cost is None:
                raise ValueError("an existing environment reservation has no recorded resource budget")
            memory += cost["memoryGiB"]
            storage += cost["diskGiB"]
            if item["provider"] == "tart": guests += 1
    physical = output(["/usr/sbin/sysctl", "-n", "hw.memsize"])
    physical = int(physical) // (1 << 30) if physical and physical.isdigit() else None
    budget = min(policy["memoryGiB"], physical) if physical is not None else None
    total, free = environment_space()
    return {"version": ENVIRONMENT_PLACEMENT_VERSION, "profiles": policy["profiles"],
            "vmCount": policy["vmCount"], "vmInUse": guests, "memoryGiB": budget, "memoryInUseGiB": memory,
            "memoryPressure": memory_level(), "diskMarginGiB": policy["diskMarginGiB"],
            "diskReservedGiB": storage, "diskTotalGiB": total, "diskFreeGiB": free}


def environment_cost_refusal(placement, provider, profile):
    """(Permanent mismatch, reason) or None. Shared by placement and the receiving registry."""
    if (not isinstance(placement, dict) or type(placement.get("version")) is not int
            or placement["version"] != ENVIRONMENT_PLACEMENT_VERSION):
        return True, "no compatible environment placement protocol"
    if placement.get("error"):
        return True, str(placement["error"])
    profiles = placement.get("profiles")
    cost = profiles.get(f"{provider}:{profile}") if isinstance(profiles, dict) else None
    if not (isinstance(cost, dict) and set(cost) == {"slots", "memoryGiB", "diskGiB"}
            and all(type(n) is int and n > 0 for n in cost.values())):
        return True, "no resource budget for the profile"
    for key in ("vmCount", "vmInUse", "memoryGiB", "memoryInUseGiB", "diskMarginGiB", "diskReservedGiB",
                "diskTotalGiB", "diskFreeGiB"):
        if type(placement.get(key)) is not int or placement[key] < 0:
            return False, f"the environment resource reading {key} is unavailable"
    if cost["memoryGiB"] > placement["memoryGiB"]:
        return True, "the profile exceeds the Mac's environment memory budget"
    if cost["diskGiB"] + placement["diskMarginGiB"] > placement["diskTotalGiB"]:
        return True, "the profile and margin exceed the Mac's data volume"
    if provider == "tart" and placement["vmCount"] < 1:
        return True, "the Mac allows no VMs"
    if provider == "tart" and placement["vmInUse"] >= placement["vmCount"]:
        return False, "the physical Mac's VM limit is full"
    if placement["memoryInUseGiB"] + cost["memoryGiB"] > placement["memoryGiB"]:
        return False, "the physical Mac's environment memory budget is full"
    if placement.get("memoryPressure") != 1:
        return False, "the physical Mac's memory pressure is not known to be normal"
    if placement["diskReservedGiB"] + cost["diskGiB"] + placement["diskMarginGiB"] > placement["diskFreeGiB"]:
        return False, "the physical Mac has insufficient disk space for the environment and margin"
    return None


class EnvironmentBusy(ValueError):
    """A registered environment or its parent is temporarily full."""


class ExistingAttempt(ValueError):
    """A replay should follow the existing attempt, never allocate a second resource."""

    def __init__(self, attempt):
        self.attempt = attempt
        super().__init__(f"environment dispatch already has attempt {attempt['id']}")


def attempt_id(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{32}", value))


def environment_supervisor():
    """An individual host-side supervisor, bound to a process incarnation and boot."""
    pid = os.getpid()
    boot = output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=5)
    if not boot: raise ValueError("cannot establish the environment supervisor's boot identity")
    return {"pid": pid, "boot": boot, "start": kernel_start(pid, precise=True), "token": os.urandom(16).hex()}


def supervisor_alive(owner):
    """True, False (proved gone), or None (unknown). A missing reading never transfers ownership."""
    boot = output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=5)
    if not boot: return None
    if boot != owner["boot"]: return False
    try: return kernel_start(owner["pid"], precise=True) == owner["start"]
    except LookupError: return False
    except OSError: return None


def validate_attempts(data):
    attempts = data.get("attempts", {})
    if not isinstance(attempts, dict): raise ValueError("invalid environment attempt journal")
    identifiers, tokens = set(), set()
    for key, item in attempts.items():
        if not isinstance(item, dict): raise ValueError("invalid environment attempt")
        owner = item.get("owner")
        if not ({"identity", "evidence", "commandResult", "result", "owner", "source", "baselineId", "contract"} <= item.keys()
                and attempt_id(key) and item.get("id") == key and item.get("parentId") == data["parentId"]
                and attempt_id(item.get("lease")) and item["lease"] not in tokens
                and environment_label(item.get("dispatch")) and identifiers.isdisjoint((key, item["dispatch"]))
                and item.get("name") == "qk-" + key and attempt_id(item.get("marker"))
                and type(item.get("profileRevision")) is int and 0 < item["profileRevision"] <= data["revision"]
                and type(item.get("revision")) is int and item["revision"] > 0
                and item.get("state") in ATTEMPT_STATES
                and isinstance(item.get("slots"), list) and item["slots"]
                and all(type(slot) is int and slot >= 0 for slot in item["slots"])
                and len(set(item["slots"])) == len(item["slots"])
                and type(item.get("model")) is bool
                and (owner is None or (isinstance(owner, dict) and type(owner.get("pid")) is int and owner["pid"] > 0
                     and all(isinstance(owner.get(k), str) and owner[k] for k in ("boot", "start"))
                     and attempt_id(owner.get("token"))))
                and (item.get("identity") is None and item["state"] not in ("ready", "running", "disposing")
                     or isinstance(item.get("identity"), str) and item["identity"])
                and type(item.get("absenceConfirmed")) is bool
                and ("workload" not in item or isinstance(item["workload"], dict))
                and (item.get("result") is None or (item["state"] == "released" and item["absenceConfirmed"]
                     and isinstance(item.get("evidence"), dict) and item["evidence"].get("complete") is True
                     and isinstance(item["result"], dict) and type(item["result"].get("exitCode")) is int))
                and isinstance(item.get("history"), list) and len(item["history"]) == item["revision"]
                and all(isinstance(event, dict) and event.get("revision") == index
                        and event.get("state") in ATTEMPT_STATES and isinstance(event.get("detail"), str)
                        and isinstance(event.get("at"), str) for index, event in enumerate(item["history"], 1))
                and item["history"][-1]["state"] == item["state"]):
            raise ValueError("invalid environment attempt journal record")
        registration = EnvironmentRegistry.find(data, environment_key(item.get("provider"), item.get("profile")))
        lease = registration and registration["leases"].get(item["lease"])
        if environment_mode(item["contract"]) == FRESH_MODE:
            if not provisioning_id(item.get("provisioningId")) or (item["state"] != "released" and
                    (not registration or item["provisioningId"] != registration.get("baseline", {}).get("provisioningId"))):
                raise ValueError("environment attempt has no matching fresh-provisioning evidence")
        if item["state"] == "released":
            unused = len(item["history"]) >= 2 and item["history"][-2].get("state") == "reserved"
            if lease or owner is not None or not (unused or item["absenceConfirmed"]):
                raise ValueError("released environment has no confirmed end")
        elif (not lease or item["profileRevision"] > registration["revision"]
              or item.get("source") != registration["source"] or item.get("baselineId") != registration["baselineId"]
              or item.get("contract") != registration["contract"]
              or (item["state"] == "quarantined" and lease != "uncertain")):
            raise ValueError("environment attempt has no matching reservation")
        identifiers.update((key, item["dispatch"]))
        tokens.add(item["lease"])


def attempt_event(item, state, detail):
    item["revision"] += 1
    item["state"] = state
    item["history"].append({"revision": item["revision"], "state": state, "detail": detail,
                            "at": datetime.now(timezone.utc).isoformat()})


def attempt_public(item):
    """Attach by dispatch or attempt ID without disclosing private ownership or provider identity."""
    return {**{key: item[key] for key in ("id", "dispatch", "parentId", "provider", "profile", "profileRevision",
                                         "revision", "state", "result", "history", "absenceConfirmed")}, **attempt_job(item),
            **({"vmPerformance": item["vmPerformance"]} if item.get("vmPerformance") else {}),
            **({"systemKeychain": item["contract"]["systemKeychain"]} if item.get("contract", {}).get("systemKeychain") else {}),
            **({"mode": FRESH_MODE, "provisioningId": item.get("provisioningId")}
               if environment_mode(item.get("contract")) == FRESH_MODE else {})}


def attempt_job(item):
    """Optional durable admission and job references; old attempts may have neither."""
    job = item.get("job")
    return {**{key: item[key] for key in ("admission", "request") if attempt_id(item.get(key))},
            "job": {key: value for key, value in (job if isinstance(job, dict) else {}).items()
                    if key in ("repository", "round", "lane") and environment_label(value)}}


def environment_job(origin, lane=None):
    """Only identifiers needed to relate a guest to a queue, with no checkout or login information."""
    origin = origin if isinstance(origin, dict) else {}
    round_ = re.match(r"round ([a-zA-Z0-9_.-]+)(?: |$)", str(origin.get("queue") or ""))
    return {key: value for key, value in (("repository", origin.get("repository")),
            ("round", round_[1] if round_ else None), ("lane", lane)) if environment_label(value)}


def environment_view(at, maximum):
    """Read one journal snapshot for admission and visibility. No provider calls or private fields."""
    directory = admission_directory()
    if not ((directory / ENVIRONMENTS).exists() or (directory / ENVIRONMENT_ATTEMPT_MARKER).exists()): return {}
    try:
        registry = EnvironmentRegistry()
        data = registry.read()
        inventory = registry.summary(data)
        for profile, item in zip(inventory["registrations"], data["registrations"]):
            if probe := environment_probe(item, at): profile["probe"] = probe["state"]
    except (OSError, ValueError):
        return {"version": ENVIRONMENT_VERSION, "observedAt": at, "error": "cannot read the environment journal",
                "reservedSlots": sorted(environment_slots(maximum)) if maximum is not None else None}
    attempts = list(data.get("attempts", {}).values())
    live = [item for item in attempts if item["state"] != "released"]
    recent = sorted((item for item in attempts if item["state"] == "released"),
                    key=lambda item: item["history"][-1]["at"], reverse=True)[:20]
    def public(item):
        # Older attempts have no durable admission or job reference. Never infer one from a reused PID or slot.
        first, last = item["history"][0]["at"], item["history"][-1]["at"]
        return {**{key: item[key] for key in ("id", "provider", "profile", "profileRevision", "state", "slots")},
                **({"dispatch": item["dispatch"]} if attempt_id(item.get("dispatch")) else {}),
                **attempt_job(item), "beganAt": first, "changedAt": last,
                **({"systemKeychain": item["contract"]["systemKeychain"]} if item.get("contract", {}).get("systemKeychain") else {}),
                **({"mode": FRESH_MODE} if environment_mode(item.get("contract")) == FRESH_MODE else {})}
    reserved = {slot for item in live for slot in item["slots"]}
    if maximum is not None:
        excess = sum(slot >= maximum for slot in reserved)
        reserved = {slot for slot in reserved if slot < maximum}
        reserved.update([slot for slot in range(maximum) if slot not in reserved][:excess])
    try: placement = environment_placement(data) if inventory["registrations"] else None
    except (OSError, ValueError): placement = {"error": "cannot read the environment resource budget"}
    return {**inventory, "observedAt": at, "attempts": [public(item) for item in [*live, *recent]],
            "placement": placement, "reservedSlots": sorted(reserved)}


class EnvironmentRegistry:
    """Host-side definitions. The adapter belongs to the host, never to a request or project plugin.
    Without one an import stays pending and nothing can take a reservation."""

    def __init__(self, parent=None, adapter=None):
        self.path = admission_directory() / ENVIRONMENTS
        self.parent = hardware_id()
        if not self.parent or (parent is not None and parent != self.parent):
            raise ValueError("cannot confirm the parent Mac's hardware UUID")
        self.adapter = adapter

    def read(self):
        try: data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if any((self.path.parent / marker).exists() for marker in (ENVIRONMENT_ATTEMPT_MARKER, BASELINE_SETUP_MARKER)):
                raise ValueError("this Mac's environment attempt journal is missing") from None
            return {"version": ENVIRONMENT_VERSION, "parentId": self.parent, "revision": 0, "registrations": []}
        except (OSError, ValueError):
            raise ValueError("cannot read environments.json on this Mac") from None
        if not (isinstance(data, dict) and type(data.get("version")) is int and data["version"] == ENVIRONMENT_VERSION
                and data.get("parentId") == self.parent and type(data.get("revision")) is int
                and data["revision"] >= 0 and isinstance(data.get("registrations"), list)):
            raise ValueError("invalid environment registry, version or parent hardware UUID")
        keys, tokens = set(), set()
        for item in data["registrations"]:
            if not isinstance(item, dict): raise ValueError("invalid environment registration")
            key = environment_key(item.get("provider"), item.get("profile"))
            leases, identity = item.get("leases"), item.get("baselineId")
            costs = item.get("leaseCosts", {})
            if not (key not in keys and environment_label(item.get("source")) and "baselineId" in item
                    and ((identity is None and item.get("verifiedAt") is None) or (isinstance(identity, str) and identity))
                    and isinstance(leases, dict) and tokens.isdisjoint(leases)
                    and all(re.fullmatch("[0-9a-f]{32}", token) and state in ("active", "uncertain")
                            for token, state in leases.items())
                    and isinstance(costs, dict) and costs.keys() <= leases.keys()
                    and all(isinstance(cost, dict) and set(cost) == {"slots", "memoryGiB", "diskGiB"}
                            and all(type(n) is int and n > 0 for n in cost.values()) for cost in costs.values())):
                raise ValueError("invalid environment registration or uncertain reservation record")
            repair = item.get("doctorReplacement")
            if repair is not None:
                owner = repair.get("owner") if isinstance(repair, dict) else None
                cost = repair.get("cost") if isinstance(repair, dict) else None
                if not (isinstance(repair, dict) and attempt_id(repair.get("nonce")) and
                        isinstance(repair.get("recipe"), str) and re.fullmatch("[0-9a-f]{64}", repair["recipe"]) and
                        not leases and item["ownership"] == "managed" and isinstance(cost, dict) and
                        set(cost) == {"slots", "memoryGiB", "diskGiB"} and all(type(n) is int and n > 0 for n in cost.values()) and
                        (owner is None or isinstance(owner, dict) and type(owner.get("pid")) is int and owner["pid"] > 0
                         and all(isinstance(owner.get(k), str) and owner[k] for k in ("boot", "start"))
                         and attempt_id(owner.get("token")))):
                    raise ValueError("invalid pending environment replacement record")
            keys.add(key)
            tokens.update(leases)
        self.summary(data)  # validate the public fields before letting any writer change the file
        validate_attempts(data)
        setups = data.get("baselineSetups", {})
        if not isinstance(setups, dict) or any(not environment_label(name) or
                not name.startswith(("qk-probe-", "qk-base-")) or not isinstance(setup, dict) or
                not isinstance(setup.get("profile"), str) or not ENVIRONMENT_PROFILE.fullmatch(setup["profile"]) or
                not isinstance(setup.get("slots"), list) or not setup["slots"] or
                not all(type(slot) is int and slot >= 0 for slot in setup["slots"]) or
                len(set(setup["slots"])) != len(setup["slots"]) or
                type(setup.get("model")) is not bool or not isinstance(setup.get("cost"), dict) or
                set(setup["cost"]) != {"slots", "memoryGiB", "diskGiB"} or
                not all(type(value) is int and value > 0 for value in setup["cost"].values()) or
                not isinstance(setup.get("storage"), str) or not os.path.isabs(setup["storage"]) or
                setup.get("network") not in ("none", "outbound") or
                "identity" not in setup or (setup["identity"] is not None and (
                    not isinstance(setup["identity"], list) or len(setup["identity"]) != 2 or
                    not all(type(number) is int and number >= 0 for number in setup["identity"]))) or
                not isinstance(setup.get("owner"), dict) or
                type(setup["owner"].get("pid")) is not int or setup["owner"]["pid"] <= 0 or
                not all(isinstance(setup["owner"].get(key), str) and setup["owner"][key] for key in ("boot", "start")) or
                not attempt_id(setup["owner"].get("token"))
                for name, setup in setups.items()):
            raise ValueError("invalid baseline setup journal")
        quarantines = data.get("baselineQuarantines", {})
        if not isinstance(quarantines, dict) or any(
                not environment_label(name) or not name.startswith("qk-base-") or not isinstance(item, dict)
                or item.get("disposition") != "quarantine-candidate" or not environment_label(item.get("profile"))
                or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("journalId", "")))
                or not isinstance(item.get("boot"), str) or not isinstance(item.get("preserved"), dict)
                for name, item in quarantines.items()):
            raise ValueError("invalid interrupted baseline quarantine")
        if any(item["provider"] == "tart" and item["source"] in quarantines and
               (item.get("verifiedAt") or item["leases"]) for item in data["registrations"]):
            raise ValueError("a quarantined baseline cannot be verified or reserved")
        if (self.path.parent / BASELINE_SETUP_MARKER).exists() and "baselineSetups" not in data:
            raise ValueError("this Mac's baseline setup journal is missing")
        if (self.path.parent / ENVIRONMENT_ATTEMPT_MARKER).exists() and "attempts" not in data:
            raise ValueError("this Mac's environment attempt journal is missing")
        return data

    def changing(self):
        environment_operator()
        return self._changing()

    @contextlib.contextmanager
    def _changing(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read()
            data["revision"] += 1
            yield data
            validate_attempts(data)
            # Never truncate the last good record, even if validation, writing or replacement fails.
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, prefix=".environments.",
                                             encoding="utf-8", delete=False) as staged:
                try:
                    json.dump(data, staged, indent=2)
                    staged.write("\n")
                    staged.flush()
                    os.fsync(staged.fileno())
                    os.replace(staged.name, self.path)
                    directory = os.open(self.path.parent, os.O_RDONLY)
                    try: os.fsync(directory)
                    finally: os.close(directory)
                finally:
                    with contextlib.suppress(FileNotFoundError): os.unlink(staged.name)

    @staticmethod
    def summary(data):
        """Only public, validated fields. Never send the source, baseline identity or lease identifiers."""
        registrations = []
        for item in data["registrations"]:
            held = len(item["leases"])
            uncertain = sum(state == "uncertain" for state in item["leases"].values())
            registrations.append(environment_registration(item, data["revision"], held, uncertain))
        return {**{k: data[k] for k in ("version", "parentId", "revision")}, "registrations": registrations}

    def inspect(self, item):
        """Inspect without starting anything. Identity, unlike a template name, must bind the exact baseline."""
        if self.adapter is None: raise ValueError("environment provider unavailable")
        found = self.adapter.inspect(item["provider"], item["source"])
        if not isinstance(found, dict) or not isinstance(found.get("id"), str) or not found["id"]:
            raise ValueError("environment source does not exist on this Mac")
        if item["provider"] == "tart" and found.get("stopped") is not True:
            raise ValueError("the imported VM template must be stopped")
        if item["baselineId"] is not None and item["baselineId"] != found["id"]:
            raise ValueError("the local baseline identity changed, register it again")
        if found.get("ownership") != item["ownership"]:
            raise ValueError("cannot confirm ownership of the environment source")
        return found["id"]

    def verify(self, item):
        """Test a disposable copy only. The adapter owns its lifetime and confirms cleanup on context exit."""
        provider, source = item["provider"], item["source"]
        identity = self.inspect(item)
        with self.adapter.disposable(provider, source, identity) as copy:
            if not isinstance(copy.identity, str) or not copy.identity or copy.identity in (identity, source):
                raise ValueError("verification needs a separate disposable copy")
            measured = dict(environment_contract(provider, copy.verify()))
            if any(value is not None and value != measured[k] for k, value in item["contract"].items()):
                raise ValueError("the disposable copy does not meet the requested environment contract")
        if self.inspect(item) != identity: raise ValueError("the source changed during verification")
        item.update(baselineId=identity, contract=measured,
                    verifiedAt=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    @staticmethod
    def find(data, key):
        return next((item for item in data["registrations"] if (item["provider"], item["profile"]) == key), None)

    def change(self, operation, provider, profile, definition=None):
        key = environment_key(provider, profile)
        failed = None
        with self.changing() as data:
            item = self.find(data, key)
            if operation == "add":
                if item: raise ValueError(f"{provider} profile {profile} is already registered on this Mac")
                if not (isinstance(definition, dict) and set(definition) == {"source", "ownership", "capacity", "contract"}
                        and environment_label(definition["source"]) and type(definition["capacity"]) is int
                        and definition["capacity"] > 0 and definition["ownership"] in ("managed", "imported")):
                    raise ValueError("give a local template or pool name, ownership and a positive capacity")
                if provider == "tart" and definition["source"] in data.get("baselineQuarantines", {}):
                    raise ValueError("the interrupted candidate is quarantined and cannot be registered")
                contract = environment_contract(provider, definition["contract"], pending=True)
                item = dict(definition, contract=contract, provider=provider, profile=profile, paused=False, leases={},
                            baselineId=None, verifiedAt=None)
                if self.adapter is not None and environment_mode(item["contract"]) != FRESH_MODE: self.verify(item)
                data["registrations"].append(item)
            elif not item: raise ValueError(f"no {provider} profile {profile} registered on this Mac")
            elif item.get("doctorReplacement"):
                raise ValueError("registration has a pending doctor repair; finish that repair first")
            elif operation in ("pause", "resume"):
                item["paused"] = operation == "pause"
            elif operation in ("remove", "verify"):
                if item["leases"]: raise ValueError(f"{profile} still has active or uncertain reservations")
                if operation == "remove":
                    # This only forgets the binding, regardless of ownership.
                    data["registrations"].remove(item)
                else:
                    if provider == "tart" and item["source"] in data.get("baselineQuarantines", {}):
                        raise ValueError("the interrupted candidate is quarantined and cannot be verified")
                    if (environment_mode(item["contract"]) == FRESH_MODE or
                            self.adapter is None and item.get("baseline") is not None):
                        raise ValueError("use the Tart baseline setup command to qualify this template")
                    try: self.verify(item)
                    except (ValueError, OSError, RuntimeError) as error:
                        item["verifiedAt"] = None
                        failed = error if isinstance(error, ValueError) else ValueError("environment verification failed")
            else: raise ValueError("unknown environment operation")
            item["revision"] = data["revision"]
        if failed: raise failed
        return self.summary(data)

    def reserve(self, provider, profile, revision, contract):
        """An internal reservation, never authority to execute. Check the host again under the writer lock."""
        environment_operator()
        return self._reserve(provider, profile, revision, contract)

    def reserve_admitted(self, item, *, admitted_width, **reservation):
        """Reserve the registration item for the host's admission code, which holds admitted_width slot locks."""
        return self._reserve(item["provider"], item["profile"], item["revision"], item["contract"],
                             admitted_width=admitted_width, **reservation)

    def _reserve(self, provider, profile, revision, contract, *, admitted_width=None, guest_gui=False, attempt=None, expected_provisioning=None):
        """Only reserve_admitted supplies admitted_width."""
        key = environment_key(provider, profile)
        with self._changing() as data:
            if maintenance_pending(): raise EnvironmentBusy("this Mac has a pending farm restart")
            if attempt is not None:
                existing = next((a for a in data.get("attempts", {}).values()
                                 if {a["id"], a["dispatch"]} & {attempt["id"], attempt["dispatch"]}), None)
                if existing is not None: raise ExistingAttempt(attempt_public(existing))
            item = self.find(data, key)
            if not item or type(revision) is not int or item["revision"] != revision or item["contract"] != contract:
                raise ValueError("stale registration or conflicting environment contract")
            if item.get("doctorReplacement"): raise ValueError("environment has a pending doctor repair")
            if item["paused"] or not item["verifiedAt"]: raise ValueError("environment is paused or pending")
            environment_contract(provider, contract)
            if "uncertain" in item["leases"].values(): raise ValueError("environment ownership is uncertain")
            if len(item["leases"]) >= item["capacity"]: raise EnvironmentBusy("environment capacity is full")
            if admitted_width is not None:
                if contract["runnerProtocol"] != ENVIRONMENT_RUNNER_PROTOCOL or guest_gui and not contract["gui"]:
                    raise ValueError("incompatible environment runner protocol or guest GUI")
                placement = environment_placement(data)
                if refusal := environment_cost_refusal(placement, provider, profile):
                    permanent, reason = refusal
                    raise (ValueError if permanent else EnvironmentBusy)(reason)
                cost = placement["profiles"][f"{provider}:{profile}"]
                if admitted_width < cost["slots"]:
                    raise ValueError("the host admission is narrower than the current environment budget")
            elif environment_limits() is not None:
                raise ValueError("an environment with a resource budget needs host admission")
            self.inspect(item)
            token = os.urandom(16).hex()
            item["leases"][token] = "active"
            if admitted_width is not None: item.setdefault("leaseCosts", {})[token] = cost
            if attempt is not None:
                record = dict(attempt, parentId=self.parent, provider=provider, profile=profile,
                              profileRevision=revision, lease=token, source=item["source"], baselineId=item["baselineId"],
                              contract=contract, name="qk-" + attempt["id"], marker=os.urandom(16).hex(),
                              identity=None, evidence=None, result=None, commandResult=None, absenceConfirmed=False,
                              revision=0, history=[])
                if environment_mode(contract) == FRESH_MODE:
                    proof = item.get("baseline", {}).get("provisioningId")
                    if proof != expected_provisioning or not provisioning_id(proof):
                        raise ValueError("fresh-provisioning evidence is missing or stale")
                    record["provisioningId"] = proof
                attempt_event(record, "reserved", "host admission reserved")
                data.setdefault("attempts", {})[record["id"]] = record
        if attempt is not None:
            # Persist this indicator after the reservation but before any provider can allocate.
            # If the registry later goes missing, even native admission must retain possible guest slots.
            marker = self.path.parent / ENVIRONMENT_ATTEMPT_MARKER
            with marker.open("ab") as flag: os.fsync(flag.fileno())
            directory = os.open(self.path.parent, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        return token

    def attempt(self, identifier):
        return next((item for item in self.read().get("attempts", {}).values()
                     if identifier in (item["id"], item["dispatch"])), None)

    def transition_attempt(self, previous, state, detail, **fields):
        """Compare owner and revision under the registry lock. Never hold it over provider work."""
        with self._changing() as data:
            item = data.get("attempts", {}).get(previous["id"])
            if not item or item["revision"] != previous["revision"] or item["owner"] != previous["owner"]:
                raise ValueError("stale environment attempt owner or revision")
            if item["state"] == "released": raise ValueError("environment attempt already released")
            taking = state == item["state"] and fields.keys() == {"owner"} and fields["owner"] is not None
            if not taking and state not in ATTEMPT_EDGES[item["state"]]:
                raise ValueError("invalid environment attempt transition")
            if item["owner"] is None and fields.get("owner") is None:
                raise ValueError("environment attempt needs a current supervisor")
            if fields.keys() - {"owner", "identity", "evidence", "commandResult", "result", "absenceConfirmed", "workload", "vmPerformance"}:
                raise ValueError("an environment attempt's reservation and generation are immutable")
            if "workload" in fields and (item["state"] != "reserved" or state != "preparing"
                    or "workload" in item or not isinstance(fields["workload"], dict)):
                raise ValueError("an isolated attempt's workload identity is fixed before creation")
            if "identity" in fields and item["identity"] not in (None, fields["identity"]):
                raise ValueError("an environment attempt's resource identity cannot change")
            if state == "released" and item["state"] != "reserved" and fields.get("absenceConfirmed") is not True:
                raise ValueError("the exact environment's absence must be confirmed before release")
            item.update(fields)
            attempt_event(item, state, detail)
            registration = self.find(data, (item["provider"], item["profile"]))
            if state == "quarantined": registration["leases"][item["lease"]] = "uncertain"
            if state == "released":
                del registration["leases"][item["lease"]]
                registration.get("leaseCosts", {}).pop(item["lease"], None)
            return item

    def recover_owner(self, previous, owner):
        if previous["state"] == "released": return previous
        if previous["owner"] is not None and supervisor_alive(previous["owner"]) is not False:
            raise ValueError("environment supervisor is still live or cannot be confirmed gone")
        return self.transition_attempt(previous, previous["state"], "recovery acquired ownership", owner=owner)

    def finish(self, token, *, confirmed):
        """A pause never prevents draining. Without a confirmed end the reservation stays held."""
        environment_operator()
        self._finish(token, confirmed=confirmed)

    def _finish(self, token, *, confirmed):
        with self._changing() as data:
            for item in data["registrations"]:
                if token in item["leases"]:
                    if any(a["lease"] == token for a in data.get("attempts", {}).values()):
                        raise ValueError("a journaled lease must be released through attempt recovery")
                    if confirmed is True:
                        del item["leases"][token]
                        item.get("leaseCosts", {}).pop(token, None)
                    else: item["leases"][token] = "uncertain"
                    return
            raise ValueError("no such environment reservation on this Mac")


class BaselineJournal:
    """The host's writer of baseline setups, their recovery and quarantine records, and doctor replacement fences,
    for the baseline provider and the doctor. Each method is one locked, atomic transition of the registry; a
    refusal writes nothing unless its method says otherwise. The caller observes and operates the resources. These
    grant no authority of their own: the caller has already checked the operator and taken any admission.

    No plan or reattach reaches this class, so plan_program sends none of it."""

    def __init__(self, registry):
        self.registry = registry

    @staticmethod
    def journal_id(setup):
        """What a reviewed recovery binds: the canonical digest of one setup's journal record."""
        return hashlib.sha256(json.dumps(setup, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def reserve(self, name, profile, revision, *, cost, slots, model, storage, network, image, recipe,
                existing=False, staging=False, staged_from=None, replacing=False):
        """Charge the Mac for setting up the resource `name` before the provider creates or changes it. `revision` is
        the registration's reviewed revision (None for none), `cost` the reviewed budget, `slots` and `model` what
        admission holds. `existing` says the resource already exists, so it must not be a ready baseline; `staging`
        adds an unbound offline staging directory; `staged_from` is the fingerprint a runner stage starts from, which
        lets a recovery account for that stage's boot. `replacing` says that this setup replaces the service of an
        existing resource: a ready baseline then stops being one in this same write, until it qualifies again. Also
        writes the marker that makes a lost journal fail closed."""
        with self.registry._changing() as data:
            if data.get("baselineSetups"): raise ValueError("an earlier baseline setup needs recovery")
            item = self.registry.find(data, ("tart", profile))
            if (item["revision"] if item else None) != revision or (item and item["leases"]):
                raise ValueError("registration changed before baseline setup")
            if item and item.get("doctorReplacement"):
                raise ValueError("registration has a pending doctor replacement")
            using = [registration for registration in data["registrations"]
                     if registration["provider"] == "tart" and registration["source"] == name and registration["verifiedAt"]]
            if existing and using and not replacing:
                raise ValueError("candidate became a ready baseline")
            if replacing and any(registration["leases"] or registration.get("doctorReplacement") for registration in using):
                raise ValueError("a profile is running tests from this baseline")
            placement = environment_placement(data)
            if refusal := environment_cost_refusal(placement, "tart", profile):
                raise ValueError(refusal[1])
            if placement["profiles"]["tart:" + profile] != cost:
                raise ValueError("profile budget changed before baseline setup")
            data["baselineSetups"] = {name: {"profile": profile, "slots": list(range(slots)), "cost": cost,
                                             "model": model, "owner": environment_supervisor(),
                                             "storage": str(storage), "network": network, "image": image,
                                             "recipeId": recipe, "identity": None,
                                             **({"bootstrapDirectory": None} if staging else {}),
                                             **({"stagedFrom": staged_from} if staged_from else {})}}
            if replacing:
                for registration in using:
                    registration.update(verifiedAt=None, baselineId=None, revision=data["revision"])
                    registration.pop("baseline", None)
            marker = self.registry.path.parent / BASELINE_SETUP_MARKER
            with marker.open("ab") as stream: os.fsync(stream.fileno())

    @contextlib.contextmanager
    def _setup(self, name):
        with self.registry._changing() as data:
            if name not in data.get("baselineSetups", {}): raise ValueError("baseline setup journal changed")
            yield data

    def bind_resource(self, name, identity):
        """Record the observed [device, inode] of the setup's resource. The charge is unchanged."""
        with self._setup(name) as data: data["baselineSetups"][name]["identity"] = identity

    def bind_staging(self, name, identity):
        """Record the observed [device, inode] of the setup's offline staging directory."""
        with self._setup(name) as data: data["baselineSetups"][name]["bootstrapDirectory"] = identity

    def release(self, name):
        """Release the charge and publish nothing, after the provider confirmed the resource stopped or absent."""
        with self._setup(name) as data: del data["baselineSetups"][name]

    def publish_pending(self, name, profile, revision, *, capacity, contract):
        """Release the charge and register the managed candidate `name` as pending, unless the profile's
        registration has changed since `revision` or is verified or leased, which is left as it is."""
        with self._setup(name) as data:
            item = self.registry.find(data, ("tart", profile))
            if item is None and revision is None:
                item = dict(provider="tart", profile=profile, paused=False, leases={})
                data["registrations"].append(item)
            if (item is not None and not item.get("verifiedAt") and not item.get("baselineId")
                    and not item["leases"] and item.get("revision") == revision):
                item.update(source=name, baselineId=None, ownership="managed", capacity=capacity,
                            contract=contract, revision=data["revision"], verifiedAt=None)
            del data["baselineSetups"][name]

    def publish_verified(self, name, profile, revision, *, source, identity, ownership, capacity, contract, measured):
        """Release the setup `name`'s charge and activate the verified baseline `source`. If the registration
        changed since `revision`, gained a lease or a pending replacement, the charge is still released, nothing
        is activated and this raises."""
        stale = False
        with self._setup(name) as data:
            item = self.registry.find(data, ("tart", profile))
            if (item and (item["revision"] != revision or item["leases"] or item.get("doctorReplacement")) or
                    item is None and revision is not None):
                stale = True
            else:
                if item is None:
                    item = dict(provider="tart", profile=profile, paused=False, leases={})
                    data["registrations"].append(item)
                item.update(source=source, baselineId=identity, ownership=ownership, capacity=capacity,
                            contract=contract, baseline=measured, revision=data["revision"],
                            verifiedAt=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            del data["baselineSetups"][name]
        if stale: raise ValueError("registration changed during baseline setup")

    def recover(self, name, recovery):
        """Release an interrupted setup by its reviewed recovery: journalId, boot, disposition and profile, with
        preserved for a quarantine and binding for a proven device-number change. It records the receipt, and for
        quarantine-candidate bars the preserved resource from registration. A changed journal, or leases, a ready
        registration of the resource or a live attempt before a quarantine, keep the charge."""
        with self._setup(name) as data:
            if self.journal_id(data["baselineSetups"][name]) != recovery["journalId"]:
                raise ValueError("baseline recovery journal changed before settlement")
            receipt = {key: recovery[key] for key in ("journalId", "boot", "disposition")}
            if recovery["disposition"] == "quarantine-candidate":
                if any(reg["leases"] or (reg["provider"] == "tart" and reg["source"] == name and reg.get("verifiedAt"))
                       for reg in data["registrations"]) or any(
                           a["state"] != "released" for a in data.get("attempts", {}).values()):
                    raise ValueError("environment work changed before quarantine settlement")
                data.setdefault("baselineQuarantines", {})[name] = {
                    **receipt, "profile": recovery["profile"], "preserved": recovery["preserved"]}
                receipt["resource"] = name
            if recovery.get("binding"):
                data.setdefault("baselineRecoveryBindings", {})[name] = recovery["binding"]
            data.setdefault("baselineRecoveries", {})[recovery["profile"]] = receipt
            del data["baselineSetups"][name]

    def end_quarantine(self, name, journal_id):
        """Forget a quarantined VM that a reviewed deletion has removed."""
        with self.registry.changing() as data:
            if data.get("baselineQuarantines", {}).get(name, {}).get("journalId") != journal_id:
                raise ValueError("the quarantine changed during the deletion; review a fresh --plan")
            del data["baselineQuarantines"][name]

    def record_probe(self, item, reason, tool=None):
        """Record the doctor's probe of the registration item, unless its generation changed during the probe."""
        with self.registry.changing() as data:
            current = self.registry.find(data, (item["provider"], item["profile"]))
            if not current or current["revision"] != item["revision"] or current["baselineId"] != item["baselineId"]:
                raise ValueError("registration changed during the probe; check its new generation")
            current["doctorProbe"] = {"revision": item["revision"], "at": time.time(), "reason": reason,
                                      "toolVersion": tool}

    def reserve_replacement(self, key, revision, *, recipe, cost, owner):
        """Fence the registration at `key` and charge for a replacement baseline, or take over the interrupted one
        with the same recipe and cost once its supervisor is gone. Returns the fence, which the two methods below
        compare."""
        with self.registry._changing() as data:
            current = self.registry.find(data, key)
            if not current or current["revision"] != revision or current["leases"]:
                raise ValueError("registration generation or leases changed during repair")
            pending = current.get("doctorReplacement")
            if pending and (pending["recipe"] != recipe or pending["cost"] != cost):
                raise ValueError("the interrupted replacement has a different recipe or resource budget; "
                                 "operator intervention required")
            if pending and pending["owner"] and supervisor_alive(pending["owner"]) is not False:
                raise ValueError("the replacement supervisor is still live or cannot be confirmed gone")
            # Recheck the budget after admission. A staged copy must fit on this physical Mac.
            if refusal := environment_cost_refusal(environment_placement(data, repairing=key), *key):
                raise ValueError(refusal[1])
            fence = {"nonce": pending["nonce"] if pending else os.urandom(16).hex(), "recipe": recipe,
                     "owner": owner, "cost": cost}
            current["doctorReplacement"] = fence
        return fence

    def activate_replacement(self, key, revision, fence, *, source, identity):
        """Activate the verified replacement and end the fence, if the generation and fence still match, no lease
        was taken and the registry's adapter finds `source` with `identity`. The previous baseline is kept."""
        with self.registry._changing() as data:
            current = self.registry.find(data, key)
            if not current or current["revision"] != revision or current["leases"] or \
                    current.get("doctorReplacement") != fence:
                raise ValueError("registration owner or generation changed during replacement")
            self.registry.inspect(dict(current, source=source, baselineId=identity))
            current.update(source=source, baselineId=identity, revision=data["revision"],
                           verifiedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            current.pop("doctorReplacement")
            current.pop("doctorProbe", None)

    def release_replacement(self, key, fence):
        """Disown a failed replacement. Its fence, nonce and charge stay for an authorized retry."""
        with self.registry._changing() as data:
            current = self.registry.find(data, key)
            if current and current.get("doctorReplacement") == fence:
                current["doctorReplacement"] = {**fence, "owner": None}


def environment_reservations(maximum):
    """The durable physical CPU and model charges, even after the admission process lost its locks."""
    return environment_charges(maximum)[:2]


def environment_charges(maximum):
    """environment_reservations' slots and model, and the records they are counted for, each (kind, name, record): a
    `baselineSetup`, an unreleased `attempt`, or the `journal` itself, whose record says why it cannot be read
    (vocaro/queuekeeper#691)."""
    directory = admission_directory()
    journalled = any((directory / marker).exists() for marker in (ENVIRONMENT_ATTEMPT_MARKER, BASELINE_SETUP_MARKER))
    closed = lambda why: ((set(range(maximum)), True, [("journal", ENVIRONMENTS, {"why": why})]) if journalled
                          else (set(), False, []))
    if not (directory / ENVIRONMENTS).exists(): return closed("it is missing")
    try: data = EnvironmentRegistry().read()
    except (OSError, ValueError) as error: return closed(str(error))
    charges = [("baselineSetup", name, setup) for name, setup in data.get("baselineSetups", {}).items()]
    charges += [("attempt", name, item) for name, item in data.get("attempts", {}).items() if item["state"] != "released"]
    reserved, model = set(), False
    for _kind, _name, record in charges:
        reserved.update(record["slots"])
        model = model or record["model"]
    # A lower slotsMax must not turn a formerly occupied slot into free capacity.
    excess = sum(slot >= maximum for slot in reserved)
    reserved = {slot for slot in reserved if slot < maximum}
    reserved.update([slot for slot in range(maximum) if slot not in reserved][:excess])
    return reserved, model, charges


def environment_slots(maximum):
    return environment_reservations(maximum)[0]


def environment_inventory():
    """An optional survey field. An unreadable registry affects no native work or other settings."""
    if not (admission_directory() / ENVIRONMENTS).exists(): return {}
    try:
        registry = EnvironmentRegistry()
        return {"environments": registry.summary(registry.read())}
    except (OSError, ValueError):
        return {"environments": {"version": ENVIRONMENT_VERSION, "error": "cannot read this Mac's environments"}}


ENVIRONMENT_PROBE_MAX_AGE = 86400
ENVIRONMENT_PROBE_REASONS = {
    "verified": "synthetic probe and disposal confirmed",
    "missing-tool": "the required environment tool is missing; use explicit provider setup",
    "stale-helper": "the installed helper is incompatible; ask the operator to update it",
    "image-drift": "the baseline identity or contract changed; check the registered baseline",
    "pending-approval": "an operator approval is required; complete it explicitly",
    "capability-mismatch": "the disposable environment did not demonstrate its required capabilities",
    "probe-failed": "the disposable probe failed",
    "teardown-unconfirmed": "probe disposal is unconfirmed; recover the attempt before retrying",
}


def environment_doctor_detail(reading, item):
    """Accept only public diagnostic facts, even from a receiver with a different toolkit."""
    entries = reading.get("environmentDoctor")
    if not item or not isinstance(entries, list): return {}
    detail = next((entry for entry in entries if isinstance(entry, dict) and
                  all(entry.get(key) == item[key] for key in ("provider", "profile", "revision"))), None)
    if detail is None: return {}
    identity = detail.get("baselineIdentity")
    probe = detail.get("probe")
    if isinstance(probe, dict) and probe.get("state") in ("verified", "failed", "stale") and \
            probe.get("reason") in (*ENVIRONMENT_PROBE_REASONS.values(), "the last probe observation has expired") and \
            type(probe.get("at")) in (int, float):
        probe = {key: probe[key] for key in ("state", "reason", "at")} | {
            "toolVersion": probe.get("toolVersion") if environment_label(probe.get("toolVersion")) else None}
        # A sender's clock may disagree with the receiver's. Never promote a stale observation.
        if not 0 <= time.time() - probe["at"] <= ENVIRONMENT_PROBE_MAX_AGE:
            probe.update(state="stale", reason="the last probe observation has expired")
    else: probe = None
    attempts = []
    for attempt in detail.get("attempts", []) if isinstance(detail.get("attempts"), list) else []:
        if isinstance(attempt, dict) and attempt_id(attempt.get("id")) and environment_label(attempt.get("dispatch")) \
                and attempt.get("state") in ATTEMPT_STATES and attempt["state"] != "released" and \
                attempt.get("ownerState") in ("active", "abandoned", "unknown") and \
                type(attempt.get("profileRevision")) is int:
            attempts.append({key: attempt[key] for key in ("id", "dispatch", "state", "ownerState", "profileRevision")} |
                            {"ownerPid": attempt.get("ownerPid") if type(attempt.get("ownerPid")) is int else None})
    untracked = detail.get("untrackedLeases")
    return {"baselineIdentity": identity if isinstance(identity, str) and re.fullmatch("[0-9a-f]{64}", identity) else None,
            "probe": probe, "attempts": attempts,
            "untrackedLeases": untracked if type(untracked) is int and untracked >= 0 else item["inUse"]}


def environment_probe(item, at):
    probe = item.get("doctorProbe")
    checked = None
    if isinstance(probe, dict) and probe.get("revision") == item["revision"] and \
            isinstance(probe.get("reason"), str) and probe["reason"] in ENVIRONMENT_PROBE_REASONS and type(probe.get("at")) in (int, float):
        age = at - probe["at"]
        fresh = 0 <= age <= ENVIRONMENT_PROBE_MAX_AGE
        checked = {"at": probe["at"], "state": ("verified" if probe["reason"] == "verified" else "failed")
                   if fresh else "stale", "reason": ENVIRONMENT_PROBE_REASONS[probe["reason"]] if fresh else
                   "the last probe observation has expired", "toolVersion": probe.get("toolVersion")
                   if environment_label(probe.get("toolVersion")) else None}
    return checked


def environment_doctor_inventory(data, at=None):
    """Public diagnostic facts. Baseline fingerprints and PID/liveness identify records without private markers."""
    at = time.time() if at is None else at
    found = []
    for item in data["registrations"]:
        attempts = []
        for attempt in data.get("attempts", {}).values():
            if (attempt["provider"], attempt["profile"]) != (item["provider"], item["profile"]) or \
                    attempt["state"] == "released": continue
            owner = attempt["owner"]
            alive = supervisor_alive(owner) if owner else False
            attempts.append({"id": attempt["id"], "dispatch": attempt["dispatch"], "state": attempt["state"],
                             "profileRevision": attempt["profileRevision"], "ownerPid": owner["pid"] if owner else None,
                             "ownerState": "active" if alive is True else "abandoned" if alive is False else "unknown"})
        checked = environment_probe(item, at)
        identity = item["baselineId"]
        found.append({"provider": item["provider"], "profile": item["profile"], "revision": item["revision"],
                      "baselineIdentity": hashlib.sha256(identity.encode()).hexdigest() if identity else None,
                      "probe": checked, "attempts": attempts,
                      "untrackedLeases": len(item["leases"]) - len(attempts)})
    return found


def environment_capacity():
    """No host budget or resource probe is needed on a Mac without registrations."""
    if not (admission_directory() / ENVIRONMENTS).exists(): return {}
    try:
        registry = EnvironmentRegistry()
        data = registry.read()
        if not data["registrations"]: return {}
        return {"environmentPlacement": environment_placement(data)}
    except (OSError, ValueError) as error:
        return {"environmentPlacement": {"version": ENVIRONMENT_PLACEMENT_VERSION, "error": str(error)}}


def environment_diagnostics():
    if not any((admission_directory() / name).exists() for name in (ENVIRONMENTS, ENVIRONMENT_ATTEMPT_MARKER)):
        return {}
    try: return {"environmentDoctor": environment_doctor_inventory(EnvironmentRegistry().read())}
    except (OSError, ValueError): return {"environmentDoctorError": "cannot read the environment attempt journal"}


def environment_request(request, adapter=None):
    """The operator's versioned farm requests. There is no request for a provider, lease or launch."""
    if not isinstance(request, dict) or type(request.get("version")) is not int or request["version"] != ENVIRONMENT_VERSION:
        raise ValueError("unsupported environment request version")
    keys = {"version", "operation", "parentId"}
    if request.get("operation") == "attempt": keys.add("attempt")
    elif request.get("operation") != "list": keys.update(("provider", "profile"))
    if request.get("operation") == "add": keys.add("definition")
    if set(request) != keys or not request["parentId"]: raise ValueError("invalid environment request or missing parent UUID")
    registry = EnvironmentRegistry(request.get("parentId"), adapter)
    if request.get("operation") == "list": return registry.summary(registry.read())
    if request.get("operation") == "attempt":
        if not environment_label(request["attempt"]): raise ValueError("invalid environment attempt identifier")
        item = registry.attempt(request["attempt"])
        if item is None: raise ValueError("no such environment attempt")
        return {"version": ENVIRONMENT_VERSION, "parentId": registry.parent, "attempt": attempt_public(item)}
    return registry.change(request.get("operation"), request.get("provider"), request.get("profile"),
                           request.get("definition"))


def mac_settings():
    """This Mac's own settings for the work it takes, from mac-settings.json beside its limits file:

        {"takes": {"wholeHost": false, "foreground": true}, "labels": ["unity-license"]}

    A Mac's settings say which kinds of work it takes (KINDS) and which labels it has, and a lane says which labels
    it needs; no lane is named in a Mac's settings (the owner's decision, 2026-11-17, vocaro/queuekeeper#211).
    Returns {"takes": {each kind: True or False}, "set": [the kinds the file says], "labels": [its labels, sorted],
    "excludes": {each of EXCLUDES: {name: reason}}, "keepRuntimes": {build: reason},
    "file": the file's path, "ignored": [keys of it this toolkit does not know]}. A kind the file leaves out keeps
    its default: a Mac takes whole-host gates, exclusive work and model runs, and no foreground work, which takes
    its screen: that it takes only when its settings say so, on whichever Mac that is (the foreground mark alone;
    `qk farm foreground NAME` writes it, mark_foreground). Until 2026-11-17 a Mac was taken to be one that takes
    foreground work when its device record deferred physical devices to another Mac's, and the Mac that sent work
    took the farm's first Mac when it marked none. No file is every default.
    A key this toolkit does not know is passed over and named in "ignored", so that a later toolkit's key never
    stops this one's work, as an unknown limit does (#49). A file that cannot be read, is no JSON object, or gives
    a known key a value of the wrong kind raises ValueError naming it: its owner fixes it rather than queuekeeper
    guessing what the Mac takes."""
    path = admission_directory() / MAC_SETTINGS
    wrong = lambda what: ValueError(f"Invalid Mac settings: {path} {what}")
    try: data = json.loads(path.read_text())
    except FileNotFoundError: data = {}
    except OSError as error: raise wrong(f"cannot be read: {error}")
    except ValueError as error: raise wrong(f"is not JSON: {error}")
    if not isinstance(data, dict): raise wrong("holds no JSON object")
    takes, labels = data.get("takes", {}), data.get("labels", [])
    excludes = data.get("excludes", {})
    if not isinstance(excludes, dict) or any(
            not isinstance(named, dict) or any(not isinstance(why, str) or not why.strip() for why in named.values())
            for named in excludes.values()):
        raise wrong("gives excludes as something other than projects, toolchains and lanes, each name with its reason")
    kept = data.get(KEEP_RUNTIMES, {})
    if not isinstance(kept, dict) or any(not RUNTIME_BUILD.fullmatch(build) or not isinstance(why, str) or not why.strip()
                                         for build, why in kept.items()):
        raise wrong(f"gives {KEEP_RUNTIMES} as something other than runtime builds, such as 24B5110a, each with its reason")
    if not isinstance(takes, dict): raise wrong("gives takes as something other than an object of kinds")
    for kind, value in takes.items():
        if kind in KINDS and not isinstance(value, bool):
            raise wrong(f"sets takes.{kind} to {json.dumps(value)}, not true or false")
    if not isinstance(labels, list) or any(not isinstance(label, str) or not LABEL.fullmatch(label) for label in labels):
        raise wrong("gives labels as something other than a list of labels, each lowercase words joined by hyphens, "
                    "such as [\"unity-license\"]")
    ignored = sorted([key for key in data if key not in ("takes", "labels", "excludes", KEEP_RUNTIMES)]
                     + [f"excludes.{kind}" for kind in excludes if kind not in EXCLUDES]
                     + [f"takes.{kind}" for kind in takes if kind not in KINDS])
    found = {kind: takes.get(kind, kind != "foreground") for kind in KINDS}
    return {"takes": found, "set": sorted(kind for kind in takes if kind in KINDS), "labels": sorted(set(labels)),
            "excludes": {kind: dict(excludes.get(kind, {})) for kind in EXCLUDES}, KEEP_RUNTIMES: dict(kept),
            "file": str(path), "ignored": ignored}


def excluded(settings, project, tools=(), lanes=()):
    """Why a Mac whose settings (or reading) these are takes none of project's work that needs tools and runs lanes, or
    None: its owner keeps the project's, a toolchain's or a lane's work off it (`qk farm exclude`, vocaro/queuekeeper#706)."""
    found = settings.get("excludes")
    if not isinstance(found, dict): return None
    for kind, names in (("projects", [project]), ("toolchains", tools),
                        ("lanes", [f"{project}/{lane}" for lane in lanes])):
        for name in names:
            if name in (found.get(kind) or {}):
                return f"its settings exclude the {EXCLUDES[kind]} {name}: {found[kind][name]}"
    return None


def exclude(kind, name, reason):
    """Have this Mac's settings keep the work of a project, toolchain or lane (kind, of EXCLUDES) off it for reason, or
    with None take it again, and return mac_settings() as it then reads (`qk farm exclude`)."""
    def change(data):
        excludes = {each: dict(names) for each, names in data.get("excludes", {}).items()}
        names = excludes.setdefault(kind, {})
        names.pop(name, None)
        if reason is not None: names[name] = reason
        excludes = {each: names for each, names in excludes.items() if names}
        data = {key: value for key, value in data.items() if key != "excludes"}
        return {**data, "excludes": excludes} if excludes else data
    return change_settings(change)


def keep_runtime(build, reason):
    """Have this Mac's settings keep the simulator runtime of build for reason, or with None no longer keep it, and return
    mac_settings() as it then reads (`qk farm keep-runtime`)."""
    if not RUNTIME_BUILD.fullmatch(build):
        raise ValueError(f"{build!r} is no runtime build: give one as `xcrun simctl runtime list` shows it, such as 24B5110a")
    def change(data):
        kept = {each: why for each, why in data.get(KEEP_RUNTIMES, {}).items() if each != build}
        if reason is not None: kept[build] = reason
        data = {key: value for key, value in data.items() if key != KEEP_RUNTIMES}
        return {**data, KEEP_RUNTIMES: kept} if kept else data
    return change_settings(change)


def mark_foreground(on):
    """Have this Mac's own settings say that it takes foreground work, or with on false say nothing of it, which
    is none, and return mac_settings() as it then reads: `qk farm foreground NAME [--off]`, the one command that
    writes the file. Whatever else the file holds stays, keys this toolkit does not know among them, and the file
    is replaced whole. A file that cannot be read as settings is left as it is, and mac_settings' ValueError says
    what is wrong with it."""
    def change(data):
        takes = dict(data.get("takes", {}))
        takes.pop("foreground", None)
        if on: takes["foreground"] = True
        data = {key: value for key, value in data.items() if key != "takes"}
        return {"takes": takes, **data} if takes else data
    return change_settings(change)


def change_settings(change):
    """Replace this Mac's settings file with what change makes of its contents, and return them read again."""
    mac_settings()
    path = admission_directory() / MAC_SETTINGS
    try: data = json.loads(path.read_text())
    except FileNotFoundError: data = {}
    data = change(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{MAC_SETTINGS}.{os.getpid()}")
    try:
        staged.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(staged, path)
    finally:
        with contextlib.suppress(OSError): staged.unlink()
    return mac_settings()


def limit_sources(sources):
    """What a reading adds so that a line quoting one of this Mac's limits can say where it is set: where each
    limit comes from (limitsFrom, as limits gives sources) and this Mac's limits file (limitsFile), which a
    default names as where to set it (resources.limit_words, vocaro/queuekeeper#29)."""
    return {"limitsFrom": dict(sources), "limitsFile": str(admission_directory() / ADMISSION_LIMITS)}


def busy_slots(directory, count):
    """The slots among the first count whose lock a holder holds: each slot file in the directory is held with
    flock by the admission that took it (resources.take_slot). A shared lock tried without waiting tells, and
    is given up at once; a slot file that is missing was never taken, and one that cannot be opened counts as
    busy, so that a Mac queuekeeper cannot read never reads as idle."""
    found = []
    for slot in range(count):
        try: fd = os.open(directory / f"slot{slot}", os.O_RDONLY)
        except FileNotFoundError: continue
        except OSError:
            found.append(slot)
            continue
        try: fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError: found.append(slot)
        finally: os.close(fd)
    return found


def since_admission(directory, count):
    """Seconds since a holder last wrote its identity into one of the first count slots, as resources.last_admission
    reads it for admission's settle time; None when none has. Probing leaves a new slot file empty."""
    latest = None
    for slot in range(count):
        try: status = (directory / f"slot{slot}").stat()
        except OSError: continue
        if status.st_size: latest = status.st_mtime if latest is None else max(latest, status.st_mtime)
    return None if latest is None else round(max(0.0, time.time() - latest), 1)


# The CPU's busy share, read as resources.cpu_busy reads it, from the samples every process on the host keeps in
# the slot directory: CPU_SAMPLES, BUSY_WINDOW, BUSY_MINIMUM, BUSY_QUICK and BUSY_KEEP as resources has them.
CPU_SAMPLES, BUSY_WINDOW, BUSY_MINIMUM, BUSY_QUICK, BUSY_KEEP = "cpu-samples.json", 15.0, 5.0, 2.0, 120.0
HOST_CPU_LOAD_INFO, CPU_STATES = 3, 4


def cpu_ticks():
    """The CPU's cumulative ticks, user, system, idle and nice, as resources.cpu_ticks reads them, or None."""
    if sys.platform != "darwin": return None
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        library.mach_host_self.restype = ctypes.c_uint
        info, count = (ctypes.c_uint * CPU_STATES)(), ctypes.c_uint(CPU_STATES)
        if library.host_statistics(library.mach_host_self(), HOST_CPU_LOAD_INFO, info, ctypes.byref(count)) != 0:
            return None
    except (OSError, AttributeError): return None
    return list(info)


def busy_share(earlier, later):
    """The percentage of the CPU's ticks between two readings spent outside idle, as resources.busy_share gives it."""
    passed = [(after - before) % (1 << 32) for before, after in zip(earlier, later)]
    total = sum(passed)
    return None if total == 0 else round(100.0 * (total - passed[2]) / total, 1)


def cpu_busy(directory, *, record=True):
    """The CPU's busy share in percent now, None when unreadable, as resources.cpu_busy reads it with wait: against
    a kept sample when one is old enough, else over BUSY_QUICK seconds of its own; it adds its sample."""
    current, at = cpu_ticks(), time.time()
    if current is None: return None
    path = Path(directory) / CPU_SAMPLES
    try:
        kept = [sample for sample in json.loads(path.read_text())
                if isinstance(sample, list) and len(sample) == 1 + CPU_STATES
                and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in sample)
                and at - BUSY_KEEP <= sample[0] <= at]
    except (OSError, ValueError, TypeError): kept = []
    if record and (not kept or at - max(sample[0] for sample in kept) >= 1):
        with contextlib.suppress(OSError):
            Path(directory).mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{CPU_SAMPLES}.{os.getpid()}.{threading.get_ident()}")
            partial.write_text(json.dumps(sorted(kept + [[round(at, 3), *current]])))
            os.replace(partial, path)
    old = [sample for sample in kept if at - sample[0] >= BUSY_MINIMUM]
    full = [sample for sample in old if at - sample[0] >= BUSY_WINDOW]
    base = max(full) if full else min(old) if old else None
    if base is not None: return busy_share(base[1:], current)
    time.sleep(BUSY_QUICK)
    later = cpu_ticks()
    return None if later is None else busy_share(current, later)


def memory_level():
    """The memory pressure level macOS reports, as resources.memory_level reads it: 1 normal, 2 warning, 4 critical,
    or None when it cannot be read."""
    level = output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]) if sys.platform == "darwin" else None
    return int(level) if level and level.isdigit() else None


def guard_entries():
    """The owners heavy-work admission's guard records, as it writes them, each with its identity."""
    return [{**owner, "identity": identity} for state in guard_states(os.environ) for identity, owner in state["owners"].items()
            if isinstance(owner, dict) and isinstance(owner.get("pid"), int) and isinstance(owner.get("start"), str)]


def alive(owner):
    """Whether a guard owner's process still runs as itself: its PID has the start its entry records."""
    found = output(["ps", "-p", str(owner["pid"]), "-o", "lstart="])
    return bool(found) and same_process(owner, found) is not False


def names(path, identity):
    """Whether the slot file at path names identity as its last holder, as admission writes it (resources.Admission._names)."""
    try: written = Path(path).read_text(errors="replace").split(" ", 2)
    except OSError: return False
    return len(written) > 1 and written[1] == identity


def stranded_slots(directory, maximum, owners):
    """The slots admission counts the uncertain guard entries among owners whose owners still run as holding, as
    resources.Admission._count_stranded counts them: every slot for exclusive work, else the slots whose files
    name the entry, else the lowest slot not already counted. An entry whose owner has ended, or cannot be confirmed
    running, holds nothing: admission frees it at its next attempt (vocaro/queuekeeper#23). Admission first recovers
    each uncertain entry and counts only those recovery leaves; this reading runs no census, so it counts every one,
    and an entry the next admission removes may be counted once more here."""
    reserved, unnamed = set(), 0
    for owner in owners:
        if not owner.get("uncertain") or not alive(owner): continue
        if owner.get("exclusive"):
            reserved.update(range(maximum))
            continue
        slots = [slot for slot in range(maximum) if names(directory / f"slot{slot}", owner["identity"])]
        if slots: reserved.update(slots)
        else: unnamed += 1
    for _ in range(unnamed):
        free = next((slot for slot in range(maximum) if slot not in reserved), None)
        if free is not None: reserved.add(free)
    return reserved


def queued_ahead(directory, slots, maximum, owners, own=None, before=None):
    """The request queued ahead that holds this Mac's later heavy work back now, as ("wholeHost", WAITER), for
    which admission keeps the guaranteed slots, or ("exclusive", WAITER), behind which every later request waits;
    or None. It applies the rule resources.Admission._attempt applies (historical issue 174, #186, #191): the
    first queued request that holds later work back, an exclusive one whose process runs or a whole-host one
    whose process runs and last asked within HEAVY_PLACE_SECONDS, unless a dead or uncertain guard entry is
    counted as a slot it would wait for, any slot for an exclusive request and a guaranteed one for a whole-host
    request, when it holds nothing back (#89). A request whose process ended and one that has not asked lately
    hold nothing back, and the reading looks past them, as admission does. own is the identity of the asking
    work's own place in this queue (resources.Place): what is queued behind it holds nothing back from it.
    before is this request's arrival on this Mac's clock, carried unchanged after the first dispatch;
    newer dated arrivals cannot hold it back. Ordinary waiters share and are not capacity blockers. One part of
    admission's rule is left out: one-slot work that may pass a queued exclusive request while an old holder runs
    (resources.Admission._pass, vocaro/queuekeeper#579) still reads it as queued ahead, so placement counts no
    room on a Mac where the work could pass, and the work passes only once it asks that Mac's own admission."""
    try: recorded = json.loads((directory / QUEUE).read_text())["waiters"]
    except (OSError, ValueError, KeyError, TypeError): return None
    if not isinstance(recorded, list): return None
    try: hold = float(os.environ.get("HEAVY_PLACE_SECONDS", str(PLACE_SECONDS)))
    except ValueError: hold = PLACE_SECONDS
    for waiter in recorded:
        if not isinstance(waiter, dict) or not isinstance(waiter.get("pid"), int) or not isinstance(waiter.get("start"), str):
            continue
        # The asking work's own place: nothing queued behind it holds it back.
        if own is not None and waiter.get("identity") == own: return None
        if before is not None and not waiter.get("front") and waiter.get("queuedAt", float("-inf")) > before: continue
        if waiter.get("withdrawRequested") is True or not alive(waiter): continue
        if waiter.get("ordinary") and not waiter.get("front"): continue
        if "seen" in waiter:
            seen = waiter["seen"]
            if not isinstance(seen, (int, float)) or isinstance(seen, bool) or time.time() - seen >= hold: continue
        if not checkout_place_ready(waiter): continue
        if not waiter.get("wholeHost"):
            # Exclusive work queued ahead holds every request back, unless a stranded entry is counted as any slot.
            return None if stranded_slots(directory, maximum, owners) else ("exclusive", waiter)
        seen = waiter.get("seen")
        if not (isinstance(seen, (int, float)) and not isinstance(seen, bool) and time.time() - seen < hold): continue
        if any(slot < slots for slot in stranded_slots(directory, maximum, owners)): return None
        return "wholeHost", waiter
    return None


def width_of(entry):
    """The width a guard entry or queue record declares, for a wide lane (resources.Admission): a whole number above 1,
    else None. Such an entry says wholeHost too, which an older toolkit reads as a whole-host lane."""
    width = entry.get("width")
    return width if type(width) is int and width > 1 else None


def source_of(entry):
    """What an admission's guard entry, queue or wait record, or log line says of why it takes the whole Mac and of the
    Mac's foreground (slot_sources): slotSource, askedWidth and foreground, each None when the record does not say, as an
    older toolkit's does not. A source this version does not know is passed on as it is."""
    entry = entry if isinstance(entry, dict) else {}
    source, width, foreground = (entry.get(key) for key in ("slotSource", "askedWidth", "foreground"))
    return {"slotSource": source[:32] if isinstance(source, str) and source else None,
            "askedWidth": width if type(width) is int and width > 1 else None,
            "foreground": foreground if isinstance(foreground, bool) else None}


def capacity(own=None, *, diagnostic=False, before=None):
    """This Mac's spare capacity for heavy work, which `qk run` reads on the Macs before it chooses one
    (remote.spare; historical issue 168): its guaranteed slots and their maximum; the slots busy among those
    up to the maximum; its CPU's busy share in percent, None when unavailable (cpuBusy), and the limit at or above
    which its admission finds no spare capacity (busyLimit), with its one-minute load beside them, which no longer
    judges (load, historical issue 200); and the labels of the whole-host lanes and the exclusive work its guard records as
    running; the label of the whole-host request queued ahead for which admission keeps the guaranteed slots, or
    None (kept; own is the asking work's own place, historical issue 186), and whether it keeps every slot, as a
    whole-host lane does and a wide one does not (keptAll, vocaro/queuekeeper#536); the label of the exclusive request
    queued ahead that holds every later request back, or None (queuedExclusive, historical issue 191), both
    read by queued_ahead; why each of these takes the whole Mac, under the same names (sources, source_of); the seconds since admission last took a slot, None when it never has (sinceAdmission),
    HEAVY_SETTLE_SECONDS (settle) and its memory pressure level, None when unread (memory), by which its admission
    withholds a slot beyond the guaranteed ones (resources.Admission._extra_refusal, historical issue 201); and
    its console screen (screen), which a lane that needs it unlocked reads; and the kinds of work it takes, its
    labels, where its settings are and the keys of them it passes over (takes, takesSet, labels, settingsFile,
    settingsIgnored; mac_settings), by which placement
    passes over a Mac that does not take the work (remote.unfit). A reading it cannot take says why, as
    error, as pressure does. A diagnostic keeps no CPU sample and identifies blockers by admission and process,
    since their command labels can be long and need not identify the work."""
    maintenance = maintenance_pending()
    paused = locally_paused()
    sources = {}
    try: found = limits(sources)
    except ValueError as error: return {"error": str(error)}
    try: directory = slot_directory()
    except RuntimeError as error: return {"error": str(error)}
    try: settings = mac_settings()
    except ValueError as error: return {"error": str(error)}
    try: load = round(os.getloadavg()[0], 2)
    except OSError: load = None
    owners = guard_entries()
    running = [owner for owner in owners if alive(owner)]
    kind, ahead = queued_ahead(directory, found["slots"], found["slotsMax"], owners, own, before) or (None, None)
    def label(owner, default="an unnamed owner"):
        return f"PID {owner['pid']}" if diagnostic else str(owner.get("label") or default)
    blockers = []
    if diagnostic:
        for owner in running:
            owner_kind = ("exclusive" if owner.get("exclusive") else "wide" if width_of(owner)
                          else "wholeHost" if owner.get("wholeHost") else None)
            if owner_kind:
                blockers.append({"state": "running", "kind": owner_kind, "pid": owner["pid"],
                                 "identity": owner["identity"], "processStart": owner["start"]})
        if ahead:
            blockers.append({"state": "queued", "kind": kind, "pid": ahead["pid"],
                             "identity": ahead.get("identity"), "processStart": ahead["start"]})
    busy = (list(range(found["slotsMax"])) if maintenance or paused else
            sorted(set(busy_slots(directory, found["slotsMax"])) | environment_slots(found["slotsMax"])))
    return {"slots": found["slots"], "slotsMax": found["slotsMax"], "busy": busy,
            **({"localPause": True} if paused else {}),
            **({"maintenance": True} if maintenance else {}),
            "load": load, "cpuBusy": cpu_busy(directory, record=not diagnostic), "busyLimit": found["busyLimit"],
            "wholeHost": [label(owner) for owner in running
                          if owner.get("wholeHost") and not owner.get("exclusive") and not width_of(owner)],
            "wide": [{"label": label(owner), "width": width_of(owner)} for owner in running
                     if width_of(owner) and not owner.get("exclusive")],
            "exclusive": [label(owner) for owner in running if owner.get("exclusive")],
            "kept": label(ahead, "an unnamed request") if kind == "wholeHost" else None,
            # Whether the request kept for is a whole-host lane, which keeps every slot, not a wide one, which keeps the
            # guaranteed slots only (vocaro/queuekeeper#536).
            "keptAll": kind == "wholeHost" and not width_of(ahead),
            "queuedExclusive": label(ahead, "an unnamed request") if kind == "exclusive" else None,
            # Beside the labels above, which an older toolkit reads alone.
            "sources": {"wholeHost": [source_of(owner) for owner in running if owner.get("wholeHost")
                                      and not owner.get("exclusive") and not width_of(owner)],
                        "exclusive": [source_of(owner) for owner in running if owner.get("exclusive")],
                        "kept": source_of(ahead) if kind == "wholeHost" and not width_of(ahead) else None,
                        "queuedExclusive": source_of(ahead) if kind == "exclusive" else None},
            "sinceAdmission": since_admission(directory, found["slotsMax"]), "settle": found["settleSeconds"],
            "memory": memory_level(), "screen": screen(), **limit_sources(sources),
            "takes": settings["takes"], "takesSet": settings["set"], "labels": settings["labels"],
            "excludes": settings["excludes"],
            "settingsFile": settings["file"], "settingsIgnored": settings["ignored"],
            **environment_inventory(),
            **environment_capacity(),
            **({"blockers": blockers, **environment_diagnostics()} if diagnostic else {})}


# The variable by which work sent here names the place it belongs to in this Mac's queue, as resources.PLACE has it:
# its own admissions here are not held back by that place, which its sender holds while it waits (place_holder).
PLACE_VARIABLE = "QUEUEKEEPER_ADMISSION_PLACE"


def admission_logs():
    """The names of every generation of the admission log that is kept, oldest first."""
    return (*(f"admissions.{age}.jsonl" for age in range(LOG_GENERATIONS, 0, -1)), ADMISSION_LOGS[-1])


def admission_log(since):
    """The lines of this Mac's admission log, every generation, oldest first, written at or after since, an epoch
    time, for `qk admissions usage` on the sending Mac (resources.read_entry reads them there). A line whose time
    cannot be read is passed on for that Mac to count as unreadable."""
    directory, found = admission_directory(), []
    for name in admission_logs():
        try:
            # One last written before the period has nothing of it.
            if (directory / name).stat().st_mtime < since: continue
            lines = (directory / name).read_text(errors="replace").splitlines()
        except OSError: continue
        for line in lines:
            try: moment = datetime.fromisoformat(json.loads(line)["time"]).timestamp()
            except (ValueError, KeyError, TypeError): moment = None
            if moment is None or moment >= since: found.append(line)
    return {"lines": found}


def wait_log(since):
    """The lines of this Mac's history of lanes' waits, both generations, oldest first, for waits that ended at or
    after since, an epoch time, for `qk admissions waits` on the sending Mac (wait_history.read_entry reads them
    there). A line whose time cannot be read is passed on for that Mac to count as unreadable."""
    directory, found = admission_directory(), []
    for name in WAIT_LOGS:
        try: lines = (directory / name).read_text(errors="replace").splitlines()
        except OSError: continue
        for line in lines:
            try: moment = datetime.fromisoformat(json.loads(line)["time"]).timestamp()
            except (ValueError, KeyError, TypeError): moment = None
            if moment is None or moment >= since: found.append(line)
    return {"lines": found}


def timing_history(directory, project=None):
    """Both generations of lane_timing's history, oldest first. A doctor survey asks for one project's
    run, stale and timeout-exclusion records."""
    found = []
    for name in TIMING_LOGS:
        try: lines = (directory / name).read_bytes().splitlines()
        except OSError: continue
        for line in lines:
            try: entry = json.loads(line)
            except ValueError: continue
            if not isinstance(entry, dict): continue
            when = entry.get("time")
            if type(when) not in (int, float) or not math.isfinite(when): continue
            if project is None or (entry.get("project") == project
                                   and entry.get("event") in ("run", "stale", "timeout-exclusion")):
                found.append(entry)
    return found


# `qk admissions now` (historical issue 342): the folder beside the slot files where each waiting request keeps its
# observation record, as resources.WAITS has it; the schema both write and read; how many records and how many bytes a
# snapshot reads and sends at most; and how old a live waiter's sample may be before it is shown as stale.
WAITS, NOW_SCHEMA, NOW_RECORDS, NOW_BYTES, NOW_STALE = "admission-waits", 1, 512, 512 << 10, 30
# How far back `qk admissions now` shows the holders admission reclaimed, how many at most, and how much of the end of
# the admission log it reads for them (vocaro/queuekeeper#23).
NOW_RECLAIMED_SECONDS, NOW_RECLAIMED, NOW_LOG_TAIL = 3600, 16, 256 << 10


def census(pids):
    """{PID: process start with its spacing collapsed} for those of pids that run, or None when nothing can answer:
    an absent PID is proven absent only by an answer, never by a failure (admissions_now). In the locales where the
    kernel's start reads as ps prints it, read each PID directly first: macOS ps asks for KERN_PROC_ALL even with -p
    when more than one PID is named (vocaro/queuekeeper#76). Otherwise, or when no native read can answer, use one
    bounded ps, with the kernel as its fallback (#23). A PID the kernel cannot identify maps to None, its process
    unknown, never ended: a live holder slow to confirm keeps its slot."""
    pids = sorted({pid for pid in pids if type(pid) is int and pid > 0})
    if not pids: return {}
    # The same locale restriction as processes.kernel_table: ps uses the locale's %c, while kernel_start formats
    # its fields explicitly. A different ordering, as en_GB's, must still be read by ps itself.
    locale = os.environ.get("LC_ALL") or os.environ.get("LC_TIME") or os.environ.get("LANG") or ""
    if sys.platform == "darwin" and re.fullmatch(r"(?:|C|POSIX|C\..*|en_US(?:\..*)?)", locale):
        native = kernel_census(pids)
        if native is not None: return native
    try:
        found = subprocess.run(["ps", "-p", ",".join(map(str, pids)), "-o", "pid=,lstart="], capture_output=True,
                               text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError): found = None
    # ps exits 1 with nothing said when a PID it was asked about does not run; anything it says is a failure.
    if found is None or found.returncode not in (0, 1) or found.stderr.strip():
        return kernel_census(pids)
    listed = {}
    for line in found.stdout.splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0].isdigit(): listed[int(parts[0])] = " ".join(parts[1:])
    return listed


def kernel_census(pids):
    """Per-PID starts, retaining uncertainty independently; None only when no PID could be placed at all."""
    listed = {}
    for pid in pids:
        try: start = kernel_start(pid)
        except OSError: start = None
        except LookupError: continue  # the kernel says no such process runs
        listed[pid] = start
    return listed if any(start is not None for start in listed.values()) or len(listed) < len(pids) else None


def cpu_use(pids):
    """{PID: the percent of one core it and every process under it use, by ps's own decaying %cpu} for those of pids
    that run, or None when ps cannot say: what each holder `qk admissions now` reads costs the Mac, for `qk queue
    doctor` to name beside a gate it holds back (vocaro/queuekeeper#89). A holder's own process mostly waits on what it
    started, so its children count. One bounded ps reads every process; nothing here judges a holder."""
    pids = {pid for pid in pids if type(pid) is int and pid > 0}
    if not pids: return {}
    try:
        found = subprocess.run(["ps", "-axo", "pid=,ppid=,%cpu="], capture_output=True, text=True, timeout=5,
                               stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError): return None
    if found.returncode: return None
    used, children = {}, {}
    for line in found.stdout.splitlines():
        parts = line.split()
        try: pid, parent, share = int(parts[0]), int(parts[1]), float(parts[2].replace(",", "."))
        except (IndexError, ValueError): continue
        used[pid] = share
        children.setdefault(parent, []).append(pid)
    totals = {}
    for pid in pids & set(used):
        total, left, seen = 0.0, [pid], set()
        while left:
            each = left.pop()
            if each in seen: continue
            seen.add(each)
            total += used.get(each, 0.0)
            left += children.get(each, [])
        totals[pid] = round(total, 1)
    return totals


def kernel_start(pid, *, precise=False):
    """When pid started, as `ps -o lstart=` prints it with its spacing collapsed, from the kernel's own record of the
    process (sysctl KERN_PROC_PID), which reads none of its arguments and starts no process: LookupError when no such
    process runs, OSError when the kernel cannot say. As resources.kernel_start reads it, which this module, run on
    another Mac before the toolkit is there, cannot import."""
    try: os.kill(pid, 0)
    except ProcessLookupError: raise LookupError(f"no process {pid} runs") from None
    except PermissionError: pass
    if sys.platform != "darwin": raise OSError(f"the start of PID {pid} is read only from macOS's kernel")
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    found = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(found))
    if libc.sysctl(mib, 4, found, ctypes.byref(size), None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"sysctl KERN_PROC_PID {pid}: {os.strerror(error)}")
    if size.value == 0: raise LookupError(f"no process {pid} runs")
    # A kinfo_proc begins with its extern_proc, whose first field is p_starttime (a timeval, seconds first) and whose
    # p_pid is at byte 40.
    if int.from_bytes(found.raw[40:44], sys.byteorder, signed=True) != pid:
        raise OSError(f"sysctl KERN_PROC_PID {pid} described another process")
    started = int.from_bytes(found.raw[0:8], sys.byteorder, signed=True)
    if precise:
        micros = int.from_bytes(found.raw[8:12], sys.byteorder, signed=True)
        return f"{started}.{micros:06d}"
    return " ".join(time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(started)).split())


# A start prints as local time with no zone, so a process reads differently once its Mac's zone has changed, or to a
# reader whose zone is another (vocaro/queuekeeper#667). Two zones print one moment at most this far apart (UTC-12 to
# UTC+14), a whole number of these steps.
ZONE_SPAN, ZONE_STEP = 26 * 3600, 15 * 60


def same_start(recorded, found):
    """Whether two starts, as ps -o lstart= prints them, are one process's at one PID: True for the same text; None
    for texts that differ only as two time zones print one moment, which proves nothing, so a caller takes the side
    that does no harm; and False otherwise, or when either is no start. A process that took the PID within ZONE_SPAN
    of the start recorded, a whole number of steps from it to the second, reads None."""
    if not isinstance(recorded, str) or not isinstance(found, str): return False
    recorded, found = " ".join(recorded.split()), " ".join(found.split())
    if recorded == found: return bool(recorded)
    try: apart = abs((datetime.strptime(recorded, STARTED) - datetime.strptime(found, STARTED)).total_seconds())
    except ValueError: return False
    return None if apart <= ZONE_SPAN and not apart % ZONE_STEP else False


def born_of(pid):
    """When the process at pid started, in whole seconds since the epoch, which no zone changes, from the kernel; None
    when none runs there or the kernel cannot say. A record keeps it as `born`, beside the start's text."""
    try: return int(kernel_start(pid, precise=True).partition(".")[0])
    except (LookupError, OSError, TypeError, ValueError, OverflowError): return None


def born_field(pid):
    """{"born": born_of(pid)} for a record that names pid, or {} where it cannot be read."""
    born = born_of(pid)
    return {} if born is None else {"born": born}


def stated_birth(born, start, pid=None):
    """born, as a record keeps it beside the text start, where it is a birth of the process that text names: None for
    no whole number, or for one that no zone prints as start, which a writer that changed the record's process left
    behind. A start that ps printed another way, as in a British or German locale, cannot be checked so: born is then
    believed only where the text has a clock with born's seconds, which no zone changes, and the process at pid was
    born at that moment."""
    if type(born) is not int: return None
    try: printed = time.strftime(STARTED, time.localtime(born))
    except (OverflowError, OSError, ValueError): return None
    if same_start(start, printed) is not False: return born
    if type(pid) is not int or pid <= 0 or not isinstance(start, str): return None
    try: datetime.strptime(" ".join(start.split()), STARTED)
    except ValueError:
        clock = re.search(r"\b\d\d:\d\d:(\d\d)\b", start)
        return born if clock and int(clock[1]) == born % 60 and born_of(pid) == born else None
    return None


def same_process(record, found, pid=None):
    """same_start of record's start and found, the start the process at pid (by default record's) prints now: but
    where the record says when its process was born and the kernel says when this one was, that alone decides."""
    pid = record.get("pid") if pid is None else pid
    born = stated_birth(record.get("born"), record.get("start"), pid)
    if found is not None and born is not None and type(pid) is int and pid > 0:
        now = born_of(pid)
        if now is not None: return now == born
    return same_start(record.get("start"), found)


def asleep():
    """Seconds this Mac has slept since it started (remote.asleep, which reads it from here: this program reaches
    another Mac with only the standard library), or None where that cannot be read."""
    for running, stopping in [("CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW"), ("CLOCK_BOOTTIME", "CLOCK_MONOTONIC")]:
        if hasattr(time, running) and hasattr(time, stopping):
            try: return time.clock_gettime(getattr(time, running)) - time.clock_gettime(getattr(time, stopping))
            except OSError: return None
    return None


# Seconds of sleep below which a hold is not said to have slept (run_progress.SLEPT_NOTED).
SLEPT_NOTED = 60


def slept_while(reading):
    """Whole seconds this Mac slept since reading, a guard entry's asleep field, taken as its admission began, or 0
    where it slept too little to name, the clock went back or a reading is missing (vocaro/queuekeeper#460)."""
    now = asleep()
    if type(reading) not in (int, float) or now is None or now - reading < SLEPT_NOTED: return 0
    return round(now - reading)


def process_state(record, listed):
    """running, ended (its PID runs no more, or runs another process) or unknown (neither ps nor the kernel could say:
    the census failed, or its PID runs and its start could not be read)."""
    if listed is None: return "unknown"
    pid = record.get("pid")
    if pid not in listed: return "ended"
    found = listed[pid]
    if found is None: return "unknown"
    return "ended" if same_process(record, found, pid) is False else "running"


def read_json(path, limit=NOW_BYTES):
    """A file's JSON without following a link or waiting on a FIFO, or raise OSError or ValueError."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): raise ValueError(f"{path} is no regular file")
        data = stream.read(limit + 1)
    if len(data) > limit: raise ValueError(f"{path} is larger than {limit} bytes")
    return json.loads(data)


# The fields of a holder's live progress observation (progress.Monitor) that `qk admissions now` passes on, and how
# many of a holder's observations, at most, it reads: one a leaf, and a holder runs few leaves at once.
PROGRESS_FIELDS, HOLDER_OBSERVATIONS = ("lane", "host", "state", "action", "quietSeconds", "thresholdSeconds",
                                        "maximumQuietSeconds", "samples", "unobservableSamples", "observedSeconds",
                                        "maximumObservationGapSeconds"), 16


def holder_progress(guard, identity, at):
    """The live progress observations a holder's leaves publish under its admission (lane_progress.destinations):
    each fresh, running record in the holder's folder beside the guard, with its reporter's PID and start for the
    caller to check against its one ps, cut to PROGRESS_FIELDS, and how long ago it last saw progress. Only a lane
    that declares `stall` publishes one (vocaro/queuekeeper#70). Nothing that cannot be read counts: its holder
    is shown with no observation, never as quiet."""
    found = []
    if not re.fullmatch(r"[0-9A-Za-z]+", identity): return found
    if not own_folder(str(guard) + ".progress"): return found
    try: names = sorted(os.listdir(str(guard) + ".progress/" + identity))
    except OSError: return found
    for name in names[:2 * HOLDER_OBSERVATIONS]:
        if not name.endswith(".json") or len(found) >= HOLDER_OBSERVATIONS: continue
        try: record = read_json(Path(str(guard) + ".progress") / identity / name, 64 << 10)
        except (OSError, ValueError): continue
        when = record.get("observedAt") if isinstance(record, dict) else None
        if not (isinstance(record, dict) and record.get("phase") == "running" and type(when) in (int, float)
                and 0 <= at - when <= 15 and type(record.get("reporter")) is int and record["reporter"] > 0
                and isinstance(record.get("reporterStart"), str)):
            continue
        kept = {field: record.get(field) for field in PROGRESS_FIELDS
                if type(record.get(field)) in (int, float, str) and not isinstance(record.get(field), bool)}
        for field in ("lane", "host", "state", "action"):
            if field in kept: kept[field] = str(kept[field])[:160]
        last = record.get("lastProgressAt")
        kept["lastProgressSeconds"] = round(max(0.0, at - last), 1) if type(last) in (int, float) else None
        found.append({**kept, "pid": record["reporter"], "start": record["reporterStart"]})
    return found


# Where a holder's work writes as it goes, as run_progress keeps it, which this file cannot import: below the directory
# it was admitted in, `qk unittest`'s progress folders (RUNS) and `qk run`'s lanes' logs (LANES, LANE_LOGS), and the
# files of a progress folder. A test keeps them the same as run_progress's. A reading looks at the newest
# HOLDER_RUN_FOLDERS progress folders and stats at most HOLDER_FILES files a holder.
HOLDER_RUNS, HOLDER_LANES = ".build/queuekeeper/runs", ".build/queuekeeper"
HOLDER_LANE_LOGS = ("*/run.log", "*/lanes/*.log", ".runs/*/*/run.log", ".runs/*/*/lanes/*.log")
HOLDER_RUN_FILES = ("progress.log", "progress.json", "output.log", "run.json")
HOLDER_RUN_FOLDERS, HOLDER_FILES, HOLDER_PATH = 32, 512, 1024


def holder_activity(owner, since, at):
    """How long the files a running holder's work writes have gone unchanged, for a holder whose lanes declare no
    `stall` and so publish no observation (holder_progress, vocaro/queuekeeper#70): {"quietSeconds", "source"}. Its
    guard entry names the directory it was admitted in and, for a runner admitted for a bare command, its progress
    folder (resources.work_place). The files are that folder's, those of each progress folder under the directory
    (HOLDER_RUNS) and its lanes' logs (HOLDER_LANE_LOGS), each counted only from since, its admission. quietSeconds
    is from the latest change to one of them, or from since when none changed, and source names which kind changed
    last, or is None. None when its entry names no directory, as an older toolkit's does, or since is unknown and
    nothing changed. It reads file times only, so it is evidence of movement and never a verdict: work that
    computes or waits without writing looks quiet, and another run in the same directory moves it too. Nothing here
    stops anything."""
    def usable(path): return isinstance(path, str) and 0 < len(path) <= HOLDER_PATH and os.path.isabs(path)
    directory, folder = owner.get("directory"), owner.get("progressRun")
    if not usable(directory): return None
    found, counted = [], [0]

    def look(paths, what):
        for path in paths:
            if counted[0] >= HOLDER_FILES: return
            counted[0] += 1
            try: changed = os.stat(path).st_mtime
            except OSError: continue
            if since is None or changed >= since: found.append((changed, what))

    if usable(folder): look([os.path.join(folder, name) for name in HOLDER_RUN_FILES], "its progress folder")
    runs = os.path.join(directory, HOLDER_RUNS)
    try: names = sorted(name for name in os.listdir(runs) if not name.startswith("."))[-HOLDER_RUN_FOLDERS:]
    except OSError: names = []
    look([os.path.join(runs, name, file) for name in reversed(names) for file in HOLDER_RUN_FILES],
         "a run's progress folder")
    lanes = glob.escape(os.path.join(directory, HOLDER_LANES))
    for pattern in HOLDER_LANE_LOGS:
        try: look(sorted(glob.glob(os.path.join(lanes, pattern)))[:HOLDER_FILES], "a lane's log")
        except OSError: continue
    when, what = max(found) if found else (since, None)
    if when is None: return None
    return {"quietSeconds": round(max(0.0, at - when), 1), "source": what}


# How queue doctor's note on an unmoved holder learns how long that lane's files may go unchanged, from its own past
# holds on this Mac (vocaro/queuekeeper#70): the latest QUIET_HOLDS admissions of its label that ended released, of
# which it needs QUIET_HOLDS_NEEDED, and QUIET_MARGIN times the longest of them. A quiet interval falls inside one hold,
# so no healthy run's quiet was longer than its longest hold. The developer guide says why these numbers.
QUIET_HOLDS, QUIET_HOLDS_NEEDED, QUIET_MARGIN = 20, 5, 1.5


def past_holds(labels):
    """{label: the seconds of its latest QUIET_HOLDS holds that ended released, oldest first} for each of labels, from
    this Mac's admission log, previous generation first; None when the log cannot be read. A log not yet written
    records none. It reads without admission's lock, as the log is only appended to and a torn last line is skipped."""
    found = {label: [] for label in labels}
    if not found: return found
    directory = admission_directory()
    for name in ADMISSION_LOGS:
        try:
            with (directory / name).open("rb") as stream: lines = stream.read().splitlines()
        except FileNotFoundError: continue
        except OSError: return None
        for line in lines:
            if b'"ended"' not in line: continue
            try: entry = json.loads(line)
            except ValueError: continue
            if not isinstance(entry, dict) or entry.get("event") != "ended" or entry.get("outcome") != "released":
                continue
            held, kept = entry.get("held"), found.get(entry.get("label"))
            if kept is None or type(held) not in (int, float) or held < 0: continue
            kept.append(float(held))
            if len(kept) > QUIET_HOLDS: del kept[0]
    return found


def quiet_bound(held):
    """What a holder's past holds (past_holds) say of how long its files may go unchanged: {"holds", "longestSeconds",
    "needed", "seconds"}, seconds None when fewer than QUIET_HOLDS_NEEDED are logged. None when they could not be read."""
    if held is None: return None
    longest = max(held) if held else None
    return {"holds": len(held), "longestSeconds": None if longest is None else round(longest, 1),
            "needed": QUIET_HOLDS_NEEDED,
            "seconds": round(QUIET_MARGIN * longest, 1) if len(held) >= QUIET_HOLDS_NEEDED else None}


def reclaimed_lately(at):
    """The holders admission freed in the NOW_RECLAIMED_SECONDS before at, their owners ended or unknown
    (resources.free_holder), newest first, at most NOW_RECLAIMED, from the end of this Mac's admission log: each with
    when, why and what was signaled. FileNotFoundError is no failure: a log not yet written records none."""
    path = admission_directory() / ADMISSION_LOGS[-1]
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): raise ValueError(f"{path} is no regular file")
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(0, size - NOW_LOG_TAIL))
        lines = stream.read(NOW_LOG_TAIL).splitlines()[1 if size > NOW_LOG_TAIL else 0:]
    found = []
    for line in reversed(lines):
        try: entry = json.loads(line)
        except ValueError: continue
        if not isinstance(entry, dict) or entry.get("event") != "reclaimed" or not isinstance(entry.get("identity"), str):
            continue
        try: moment = datetime.fromisoformat(entry["time"]).timestamp()
        except (KeyError, TypeError, ValueError): continue
        if at - moment > NOW_RECLAIMED_SECONDS: break
        whole = lambda key: [item for item in entry.get(key) or [] if type(item) is int] \
            if isinstance(entry.get(key), list) else []
        found.append({"identity": entry["identity"][:64], "label": str(entry.get("label") or "an unnamed owner")[:160],
                      "pid": entry.get("pid") if type(entry.get("pid")) is int else None,
                      "kind": str(entry.get("kind"))[:32], "wholeHost": entry.get("wholeHost") is True, **source_of(entry),
                      "slots": whole("slots"), "model": entry.get("model") is True,
                      "process": entry.get("process") if entry.get("process") in ("ended", "unknown") else None,
                      "why": str(entry.get("why") or "")[:300] or None,
                      "reclaimedAt": moment, "reclaimedSeconds": round(max(0.0, at - moment), 1),
                      "signaled": [{"pid": item["pid"], "signals": [str(name)[:16] for name in item.get("signals") or []][:4]}
                                    for item in entry.get("signaled") or [] if isinstance(item, dict)
                                    and type(item.get("pid")) is int][:32],
                      "survived": whole("survived")[:32],
                      "unsignaled": str(entry["unsignaled"])[:300] if entry.get("unsignaled") else None,
                      "replaced": [str(name)[:16] for name in entry.get("replaced") or []][:32]
                      if isinstance(entry.get("replaced"), list) else []})
        if len(found) >= NOW_RECLAIMED: break
    return found


def slot_names(directory, count):
    """The identity each of the first count slot files names as its last holder, None for a file that names none,
    and absent for a slot never taken. Read without a lock: a name is who last took it, not that its lock is held."""
    found = {}
    for slot in range(count):
        try: written = (directory / f"slot{slot}").read_text(errors="replace").split(" ", 2)
        except FileNotFoundError: continue
        except OSError: written = []
        found[slot] = written[1] if len(written) > 1 and written[1] else None
    return found


def checkpoint_readings(directory, reasons):
    """Read release checkpoints whose writers still hold their project locks.

    The toolkit sets `runsIn` when its dedicated worktree is ready, and names a lane when it starts one.
    A record can establish that a checkpoint is live before it can identify which admissions belong to it.
    """
    folder = directory / "checkpoints"
    try: names = sorted(name for name in os.listdir(folder) if name.endswith(".json") and not name.startswith("."))
    except FileNotFoundError: return []
    except OSError as error:
        reasons.append(f"the checkpoint records in {folder} cannot be listed: {error}")
        return None
    before = len(reasons)
    if len(names) > NOW_RECORDS:
        reasons.append(f"{len(names)} checkpoint records, of which only {NOW_RECORDS} were read")
    found = []
    for name in names[:NOW_RECORDS]:
        record = folder / name
        lock = record.with_suffix(".lock")
        try:
            fd = os.open(lock, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode): continue
                try: fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError: checkpoint = read_json(record, 64 << 10)
                else: continue
            finally: os.close(fd)
        except FileNotFoundError: continue  # the checkpoint ended as it was read
        except (OSError, ValueError) as error:
            reasons.append(f"the checkpoint record {record} cannot be read: {error}")
            continue
        if not isinstance(checkpoint, dict):
            reasons.append(f"the checkpoint record {record} is not an object")
            continue
        project, commit, tree, lane = (checkpoint.get(key) for key in ("project", "commit", "runsIn", "lane"))
        index, count = checkpoint.get("index"), checkpoint.get("count")
        if (all(isinstance(value, str) and value for value in (project, commit))
                and (tree is None or isinstance(tree, str) and len(tree) <= 300 and os.path.isabs(tree))
                and type(index) is int and type(count) is int and 0 <= index <= count
                and (lane is None if index == 0 else isinstance(lane, str) and bool(lane))):
            found.append({"project": project[:160], "commit": commit[:64], "runsIn": tree,
                          "lane": None if lane is None else lane[:160],
                          "index": index, "count": count})
        else:
            reasons.append(f"the checkpoint record {record} has invalid fields")
    return found if found or len(reasons) == before else None


# A Mac's copy of the farm's checkpoint holds, beside its admission log, and the lock each change to it takes:
# {"schemaVersion": 1, "holds": {PROJECT: HOLD}}, a hold being what checkpoint_hold.py takes (vocaro/queuekeeper#507).
CHECKPOINT_HOLDS, CHECKPOINT_HOLDS_SCHEMA = "checkpoint-holds.json", 1
# What names a project and an attempt in a hold: no path, no space, nothing a shell or a file name reads.
HOLD_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# The fields of a hold, each a string but pid, an int, and commit and macId, which may be null.
HOLD_FIELDS = ("attempt", "mac", "macId", "pid", "start", "commit", "takenAt")


def valid_hold(hold):
    """Whether hold is a checkpoint hold as checkpoint_hold.py writes it."""
    return (isinstance(hold, dict) and set(hold) == set(HOLD_FIELDS)
            and isinstance(hold["attempt"], str) and bool(HOLD_WORD.fullmatch(hold["attempt"]))
            and type(hold["pid"]) is int and hold["pid"] > 0
            and all(isinstance(hold[key], str) and 0 < len(hold[key]) <= 200 for key in ("mac", "start", "takenAt"))
            and all(hold[key] is None or isinstance(hold[key], str) and 0 < len(hold[key]) <= 200
                    for key in ("macId", "commit")))


def read_holds(path):
    """The holds a Mac's copy keeps, by project: {} for no file, ValueError for one that is no copy."""
    try: found = read_json(path, 1 << 20)
    except FileNotFoundError: return {}
    except OSError as error: raise ValueError(f"{path} cannot be read: {error}")
    holds = found.get("holds") if isinstance(found, dict) and found.get("schemaVersion") == CHECKPOINT_HOLDS_SCHEMA else None
    if not isinstance(holds, dict) or not all(isinstance(project, str) and HOLD_WORD.fullmatch(project) and valid_hold(hold)
                                              for project, hold in holds.items()):
        raise ValueError(f"{path} is no version {CHECKPOINT_HOLDS_SCHEMA} copy of the checkpoint holds")
    return holds


def holder_process(pid, start):
    """Whether the process a hold names runs here as itself: ("running", None), ("gone", why), proved, or
    ("unknown", why) when the kernel cannot say."""
    try: started = kernel_start(pid)
    except LookupError: return "gone", f"no process {pid} runs on {mac_name()}"
    except OSError as error: return "unknown", f"the start of process {pid} on {mac_name()} cannot be read: {error}"
    if same_start(start, started) is not False: return "running", None
    return "gone", f"process {pid} on {mac_name()} is another process, started {started}, not {start}"


def checkpoint_hold(request, directory=None):
    """One step of a checkpoint hold on this Mac's copy (checkpoint_hold.py, vocaro/queuekeeper#507), under the
    copy's lock, so that of two takes of one project at once exactly one is answered taken:

    - {"op": "take", "project", "hold"}: taken, unless another attempt's hold is here, which is answered held.
      The same attempt's hold is taken again.
    - {"op": "release", "project", "attempt"}: removes the project's hold only when that attempt holds it, so that
      a stale or late release never frees another attempt's; the hold found, if any, is answered held.
    - {"op": "list"}: every hold here.
    - {"op": "alive", "project", "pid", "start"}: asked of the holder's own Mac, whether its process runs as
      itself (holder_process), with the project's checkpoint records here (checkpoint_readings).

    directory is the admission state that keeps the copy, by default this Mac's (admission_directory). A copy that
    cannot be read or written is answered with an error, and changes nothing."""
    op, project = request.get("op"), request.get("project")
    answered = {"mac": mac_name(), "macId": hardware_id()}
    if op != "list" and not (isinstance(project, str) and HOLD_WORD.fullmatch(project)):
        return {**answered, "error": f"no project to hold: {project!r}"}
    if op == "alive":
        pid, start = request.get("pid"), request.get("start")
        if type(pid) is not int or not isinstance(start, str):
            return {**answered, "error": "an alive request names a pid and its start"}
        state, why = holder_process(pid, start)
        reasons = []
        try: found = checkpoint_readings(slot_directory(), reasons)
        except RuntimeError as error: found, reasons = None, [str(error)]
        checkpoints = None if found is None else [each for each in found if each["project"] == project]
        return {**answered, "process": state, "why": why, "checkpoints": checkpoints, "reasons": reasons}
    if op not in ("take", "release", "list"): return {**answered, "error": f"no such step: {op!r}"}
    hold, attempt = request.get("hold"), request.get("attempt")
    if op == "take" and not valid_hold(hold): return {**answered, "error": f"no hold to take: {hold!r}"}
    if op == "release" and not (isinstance(attempt, str) and HOLD_WORD.fullmatch(attempt)):
        return {**answered, "error": f"no attempt to release: {attempt!r}"}
    try:
        directory = Path(directory) if directory is not None else admission_directory()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / CHECKPOINT_HOLDS
        with open(directory / (CHECKPOINT_HOLDS + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            holds = read_holds(path)
            if op == "list": return {**answered, "holds": holds}
            found = holds.get(project)
            if op == "take":
                if found is not None and found["attempt"] != hold["attempt"]:
                    return {**answered, "taken": False, "held": found}
                holds[project] = hold
            elif found is None or found["attempt"] != attempt:
                return {**answered, "released": False, "held": found}
            else:
                del holds[project]
            partial = path.with_name(f".{CHECKPOINT_HOLDS}.{os.getpid()}.{threading.get_ident()}")
            partial.write_text(json.dumps({"schemaVersion": CHECKPOINT_HOLDS_SCHEMA, "holds": holds}, indent=2) + "\n")
            os.replace(partial, path)
    except (OSError, ValueError) as error:
        return {**answered, "error": f"this Mac's checkpoint holds cannot be changed: {error}"}
    return {**answered, "taken": True} if op == "take" else {**answered, "released": True}


def admissions_now(at=None):
    """Who holds and who waits for heavy-work admission on this Mac now, for `qk admissions now` here and on the second
    Mac. It changes nothing: it reads the guard, the queue, the slot files' names and the
    waiters' observation records as they stand, without any of admission's locks, and checks the processes they name
    with one ps, or the kernel PID by PID when ps fails (census). What it cannot read is null with a reason and makes
    the reading partial, never empty: a host that cannot be observed is never reported idle. state is observed,
    partial or unknown."""
    at = time.time() if at is None else at
    reasons = []
    isolated = {name: os.environ[name] for name in ("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE") if os.environ.get(name)}
    guard = guard_file(os.environ)
    reading = {"schemaVersion": NOW_SCHEMA, "mac": mac_name(), "observedAt": at, "state": "observed", "reasons": reasons,
               "namespace": {"shared": not isolated, **isolated, "guard": str(guard)}, "limits": None, "slots": None,
               "model": None, "holders": None, "unattributed": None, "waiters": None, "reclaimed": None,
               "checkpoints": None}
    try: directory = slot_directory()
    except RuntimeError as error:
        return {**reading, "state": "unknown", "reasons": [str(error)]}
    reading["namespace"]["slotDirectory"] = str(directory)
    try:
        found = limits()
        slots, maximum = found["slots"], found["slotsMax"]
        reading["limits"] = {"slots": slots, "slotsMax": maximum}
    except ValueError as error:
        reasons.append(str(error))
        slots = maximum = None
    # The guard: a missing one records no holder; one that cannot be read, or is not admission's, says nothing.
    owners = None
    try: state = json.loads(own_text(guard))
    except FileNotFoundError: owners = {}
    except (OSError, ValueError) as error: reasons.append(f"the guard {guard} cannot be read: {error}")
    else:
        recorded = state.get("owners") if isinstance(state, dict) and state.get("vocaroEngineering") == 1 else None
        if isinstance(recorded, dict) and all(isinstance(owner, dict) and type(owner.get("pid")) is int
                                              and isinstance(owner.get("start"), str) for owner in recorded.values()):
            owners = recorded
        else: reasons.append(f"the guard {guard} is not in admission's format")
    # The other place the guard may be, where another version's work is recorded meanwhile.
    recorded_in = {identity: guard for identity in owners or {}}
    for path, state in guards(os.environ).items() if owners is not None else []:
        if path == guard: continue
        for identity, owner in state["owners"].items():
            if identity not in owners and isinstance(owner, dict) and type(owner.get("pid")) is int \
                    and isinstance(owner.get("start"), str):
                owners[identity], recorded_in[identity] = owner, path
    # The queue: every waiting request, in its order; a missing queue holds none.
    queued = None
    try: queue = read_json(directory / QUEUE)
    except FileNotFoundError: queued = []
    except (OSError, ValueError) as error: reasons.append(f"the queue {directory / QUEUE} cannot be read: {error}")
    else:
        waiters = queue.get("waiters") if isinstance(queue, dict) else None
        if isinstance(waiters, list): queued = [waiter for waiter in waiters if isinstance(waiter, dict)]
        else: reasons.append(f"the queue {directory / QUEUE} is not in admission's format")
    # The waiters' own records, each the latest a waiting request wrote of its wait.
    observed = {}
    try: names = sorted(os.listdir(directory / WAITS))
    except FileNotFoundError: names = []
    except OSError as error:
        names = []
        reasons.append(f"the waiters' records in {directory / WAITS} cannot be listed: {error}")
        observed = None
    names = [name for name in names if name.endswith(".json") and not name.startswith(".")]
    if len(names) > NOW_RECORDS:
        reasons.append(f"{len(names)} waiters' records, of which only {NOW_RECORDS} were read")
        names = names[:NOW_RECORDS]
    unread = 0
    for name in names:
        try: record = read_json(directory / WAITS / name, 64 << 10)
        except FileNotFoundError: continue  # its request stopped waiting as it was read
        except (OSError, ValueError): record = None
        if not (isinstance(record, dict) and record.get("schemaVersion") == NOW_SCHEMA and isinstance(record.get("identity"), str)
                and type(record.get("pid")) is int and isinstance(record.get("start"), str)):
            unread += 1
            continue
        if observed is not None: observed[record["identity"]] = record
    if unread: reasons.append(f"{unread} waiters' record{'' if unread == 1 else 's'} could not be read")
    # Each holder's live progress observations, whose reporters the same ps checks.
    observations = {identity: holder_progress(recorded_in[identity], identity, at) for identity, owner in (owners or {}).items()
                    if owner.get("uncertain") is not True}
    # One ps for every process named.
    pids = [owner["pid"] for owner in (owners or {}).values()]
    pids += [record["pid"] for records in observations.values() for record in records]
    pids += [waiter.get("pid") for waiter in queued or []] + [record["pid"] for record in (observed or {}).values()]
    listed = census(pids)
    if listed is None and pids:
        reasons.append("neither ps nor the kernel could say which of the processes named still run")
    elif listed and None in listed.values():
        unread = sorted(pid for pid, start in listed.items() if start is None)
        reasons.append(f"ps failed, and the kernel could not say whether PID {', '.join(map(str, unread))} still "
                       f"run{'s' if len(unread) == 1 else ''} as the process named")
    # Slots: the guaranteed ones, then those beyond them up to HEAVY_SLOTS_MAX, each with the identity its file names.
    count = maximum
    if count is None:
        # Without the limits, the slots are those whose files exist.
        try: count = 1 + max((int(name[4:]) for name in os.listdir(directory) if re.fullmatch(r"slot\d+", name)), default=-1)
        except OSError: count = 0
    named = slot_names(directory, min(count, NOW_RECORDS))
    # The holders admission reclaimed lately, which hold nothing now: shown as reclaimed, never as held.
    try: reading["reclaimed"] = reclaimed_lately(at)
    except FileNotFoundError: reading["reclaimed"] = []
    except (OSError, ValueError) as error:
        reasons.append(f"the admission log cannot be read for the holders admission reclaimed: {error}")
    try: model = (directory / "model").read_text(errors="replace").split(" ", 2)
    except OSError: model = []
    model_name = model[1] if len(model) > 1 else None
    if owners is not None:
        holders = []
        for identity, owner in owners.items():
            exclusive = owner.get("exclusive") is True
            held = list(range(count)) if exclusive else sorted(slot for slot, name in named.items() if name == identity)
            try: since = datetime.fromisoformat(owner["admitted"]).timestamp()
            except (KeyError, TypeError, ValueError): since = None
            process = process_state(owner, listed)
            progress = None
            if process == "running" and identity in observations:
                records = observations[identity]
                progress = [{key: value for key, value in record.items() if key not in ("pid", "start")}
                            for record in records if process_state(record, listed) == "running"]
                # If no leaf was verified, an unreadable reporter leaves progress unknown.
                if not progress and any(process_state(record, listed) == "unknown" for record in records):
                    progress = None
            holders.append({"identity": identity, "label": str(owner.get("label") or "an unnamed owner")[:160],
                            "pid": owner["pid"], "start": owner["start"], "admittedAt": since,
                            "heldSeconds": None if since is None else round(max(0.0, at - since), 1),
                            "sleptSeconds": slept_while(owner.get("asleep")),
                            "exclusive": exclusive,
                            "wholeHost": owner.get("wholeHost") is True and not width_of(owner),
                            "width": width_of(owner), **source_of(owner),
                            "origin": origin_of(owner.get("origin")),
                            "model": owner.get("model") is True or exclusive,
                            # Slots its files name; None for an entry that held a slot no file still names, such as one
                            # an older toolkit wrote over, which admission counts but no reading can place.
                            "slots": held if held or exclusive else None,
                            "guaranteed": [slot for slot in held if slots is None or slot < slots],
                            "extra": [slot for slot in held if slots is not None and slot >= slots],
                            "process": process, "progress": progress,
                            # When the files its work writes last changed, for one whose lanes publish no observation.
                            "activity": holder_activity(owner, since, at)
                            if process == "running" and owner.get("uncertain") is not True else None,
                            # How long its lane says those files may go unchanged, ahead of its quietBound (#70).
                            "unmovedSeconds": owner["unmovedSeconds"] if type(owner.get("unmovedSeconds")) is int
                            and owner["unmovedSeconds"] > 0 else None,
                            # One whose process has ended or cannot be confirmed running, admission frees at its next
                            # attempt, stopping what is left of it (vocaro/queuekeeper#23).
                            "reclaimable": process in ("ended", "unknown"),
                            # An uncertain entry whose owner still runs is stranded: admission counts it until recovery
                            # removes it.
                            "stranded": owner.get("uncertain") is True and process == "running"})
        # What each running holder costs the CPU now, None when that cannot be read or it does not run (#89).
        running = [holder["pid"] for holder in holders if holder["process"] == "running"]
        used = cpu_use(running) if running else {}
        if used is None: reasons.append("ps could not say how much CPU the holders use")
        for holder in holders:
            holder["cpuPercent"] = (used or {}).get(holder["pid"]) if holder["process"] == "running" else None
        # How long each holder whose files are read may go unchanged, from its lane's own past holds here (#70).
        watched = [holder for holder in holders if holder["activity"] is not None]
        held = past_holds({holder["label"] for holder in watched}) if watched else {}
        for holder in holders:
            holder["quietBound"] = quiet_bound(None if held is None else held[holder["label"]]) \
                if holder["activity"] is not None else None
        reading["holders"] = sorted(holders, key=lambda holder: holder["admittedAt"] or 0)
        # A slot whose file still names a holder admission reclaimed is free, and says so (vocaro/queuekeeper#23).
        freed = {item["identity"] for item in reading["reclaimed"] or []}
        reading["slots"] = [{"slot": slot, "guaranteed": slots is None or slot < slots,
                             "holder": named.get(slot) if named.get(slot) in owners else None,
                             "reclaimed": named.get(slot) if named.get(slot) in freed and named.get(slot) not in owners
                             else None, "file": slot in named} for slot in range(min(count, NOW_RECORDS))]
        # A slot file that names no guard entry: its holder released it, or holds it outside admission's guard (an
        # old slot API caller); its lock was not probed, since a reading takes no lock.
        reading["unattributed"] = [slot for slot, name in sorted(named.items()) if name not in owners and name not in freed
                                   and not any(owner.get("exclusive") is True for owner in owners.values())]
        reading["model"] = {"holder": model_name if model_name in owners and (owners[model_name].get("model") is True
                                                                             or owners[model_name].get("exclusive") is True)
                            else next((identity for identity, owner in owners.items() if owner.get("exclusive") is True), None)}
    if queued is not None and observed is not None:
        waiting, position, seen = [], 0, set()
        try: hold = float(os.environ.get("HEAVY_PLACE_SECONDS", str(PLACE_SECONDS)))
        except ValueError: hold = PLACE_SECONDS
        for waiter in queued:
            identity = waiter.get("identity")
            kind = "exclusive" if not (waiter.get("ordinary") or waiter.get("wholeHost")) else \
                "wholeHost" if waiter.get("wholeHost") else "ordinary"
            if kind != "ordinary": position += 1
            record = observed.get(identity)
            sender = waiter.get("heldFor") if kind != "exclusive" else None
            farm_place = isinstance(sender, str) and bool(sender)
            # A farm place belongs to its keeper. An observation of the same arrival may name another process.
            process = process_state(waiter if farm_place else record or waiter, listed)
            if process == "ended": continue
            if farm_place:
                renewed = waiter.get("seen")
                if process != "running" or type(renewed) not in (int, float) or not at - renewed < hold:
                    continue
                if record and process_state(record, listed) != "running": record = None
            row = waiter_reading(waiter, record, kind, position if kind != "ordinary" else None, process, at, hold)
            if kind == "wholeHost" and width_of(waiter): row["width"] = width_of(waiter)
            if farm_place:
                ready = checkout_place_ready(waiter)
                row.update(heldFor=sender[:160], away=True, holdsBack=ready)
                if not ready: row.update(reason="waiting for a usable remote checkout")
            waiting.append(row)
            seen.add(identity)
        for identity, record in observed.items():
            if identity in seen: continue
            process = process_state(record, listed)
            if process == "ended": continue
            waiting.append(waiter_reading({}, record, record.get("queueKind") or "ordinary", None, process, at, hold))
        reading["waiters"] = sorted(waiting, key=lambda waiter: -(waiter["waitedSeconds"] or 0))
    reading["checkpoints"] = checkpoint_readings(directory, reasons)
    if inventory := environment_view(at, maximum):
        reading["environmentInventory"] = inventory
        # The journal remains authoritative after a supervisor disappears. Overlay its charges on the same slots,
        # never add a second slot for a guest whose ordinary admission still holds that slot.
        if reading["slots"] is not None:
            for slot in reading["slots"]:
                if slot["slot"] in (inventory.get("reservedSlots") or []) and not slot["holder"]:
                    slot["environmentReserved"] = True
    if reasons: reading["state"] = "partial"
    return bounded(reading)


def wait_lane_name(name):
    """A bounded lane name, kept whole because a truncated label cannot identify a lane."""
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,159}", name): return name
    return None


def waiter_reading(waiter, record, kind, position, process, at, hold):
    """One waiting request: from its queue record and its own observation record, either of which may be missing. A
    queued request without a record is a place kept while its process is away, such as offering its work to another
    Mac, or one an older toolkit queued, which writes none; it says when it last asked and whether it still holds later
    work back (HEAVY_PLACE_SECONDS), and no reason."""
    number = lambda value: value if type(value) in (int, float) else None
    record = record or {}
    queued_at, sampled, waited = number(waiter.get("queuedAt") or record.get("queuedAt")), number(record.get("sampledAt")), \
        number(record.get("waited"))
    # While its caller says it still waits (resources.Place.still_waiting), `seen` is when it last said so and
    # `asked` when the request last asked.
    seen, kept = number(waiter.get("seen")), number(waiter.get("asked")) is not None
    asked = number(waiter.get("asked")) if kept else seen
    if queued_at is not None: total = max(0.0, at - queued_at)
    elif waited is not None and sampled is not None: total = max(0.0, waited + at - sampled)
    else: total = None
    lane = wait_lane_name(record.get("lane")) if (process == "running" and not waiter.get("heldFor")
                                                  and sampled is not None and 0 <= at - sampled <= NOW_STALE) else None
    # A request waiting here has its record; one whose place is kept between waits has none, and its entry names the
    # request and its owner (resources.Admission._withdraw). A bound offered request has an exact dispatch to ask.
    request = record.get("request") or (waiter.get("request") if isinstance(waiter.get("request"), str) else None)
    offered = waiter.get("offer") is True and bool(waiter.get("withdrawOwner"))
    dispatch = waiter.get("offerDispatch") if offered else None
    bound = isinstance(dispatch, str) and re.fullmatch(DISPATCH_ID, dispatch) is not None
    withdrawable = (process == "running" and bool(record.get("withdrawOwner") or waiter.get("withdrawOwner"))
                    and waiter.get("request") == request and waiter.get("withdrawRequested") is not True
                    and (not offered or bound or waiter.get("offerPreparing") is True))
    environment = record.get("environment") or waiter.get("environment")
    try: provider, profile = environment_key(environment["provider"], environment["profile"])
    except (KeyError, TypeError, ValueError): environment = None
    else: environment = {"provider": provider, "profile": profile}
    # The isolated run a request with an environment belongs to, and whether its original is being checked now.
    dispatched = {"environmentDispatch": waiter["environmentDispatch"]} if attempt_id(waiter.get("environmentDispatch")) else {}
    if waiter.get("checking") is True: dispatched["checking"] = True
    return {"identity": waiter.get("identity") or record.get("identity"), "request": request, "kind": kind,
            **({"withdrawable": True} if withdrawable else {}), **({"offered": True} if offered else {}),
            **({"offerDispatch": dispatch} if bound else {}),
            "model": record.get("model") is True, "label": str(waiter.get("label") or record.get("label") or "an unnamed request")[:160],
            "pid": waiter.get("pid") if type(waiter.get("pid")) is int else record.get("pid"), "process": process,
            "position": position, "queued": bool(waiter), "waitedSeconds": None if total is None else round(total, 1),
            "refusal": record.get("refusal"), "reason": record.get("reason"), "origin": origin_of(record.get("origin")),
            **{key: value if value is not None else source_of(record)[key] for key, value in source_of(waiter).items()},
            "sampledSeconds": None if sampled is None else round(max(0.0, at - sampled), 1),
            "stale": sampled is not None and at - sampled > NOW_STALE,
            # A queued request with no record that asked lately is asking here, under a toolkit that writes no record or
            # before its first refusal; one that has not is away, its place kept.
            "away": not record and (kept or seen is None or at - seen > NOW_STALE),
            "lastAskedSeconds": None if asked is None else round(max(0.0, at - asked), 1),
            "holdsBack": None if record or seen is None else at - seen < hold, **({"lane": lane} if lane else {}),
            **({"environment": environment, **dispatched} if environment else {})}


def origin_of(found):
    """Where an admission's work comes from, as its guard entry or wait record says (resources.work_origin): its string
    fields, each cut to 300 characters, or None."""
    if not isinstance(found, dict): return None
    kept = {field: found[field][:300] for field in ("requester", "queue", "repository", "branch", "worktree", "session", "mac")
            if isinstance(found.get(field), str) and found[field]}
    return kept or None


def bounded(reading):
    """The reading, cut to NOW_BYTES of JSON by leaving out the longest waits' and the oldest holders' tails, partial."""
    if len(json.dumps(reading)) <= NOW_BYTES: return reading
    for key in ("waiters", "holders", "slots", "checkpoints"):
        while reading.get(key) and len(json.dumps(reading)) > NOW_BYTES:
            reading[key] = reading[key][:len(reading[key]) // 2]
    if len(json.dumps(reading)) > NOW_BYTES and reading.get("environmentInventory"):
        reading["environmentInventory"] = {"version": ENVIRONMENT_VERSION, "error": "environment inventory exceeded the survey limit"}
    reading["state"] = "partial"
    reading["reasons"] = [*reading["reasons"], f"the reading was cut to {NOW_BYTES} bytes"]
    return reading


def unended():
    """(PID, when it was admitted, in seconds since the epoch) of each admission the admission log
    records without an end: one still held, or one SIGKILL ended."""
    directory = admission_directory()
    admitted, ended = {}, set()
    for name in ADMISSION_LOGS:
        try: lines = (directory / name).read_bytes().splitlines()
        except OSError: continue
        for line in lines:
            try: entry = json.loads(line)
            except ValueError: continue
            if not isinstance(entry, dict): continue
            if entry.get("event") == "admitted" and isinstance(entry.get("pid"), int):
                admitted[entry.get("identity")] = entry
            elif entry.get("event") == "ended": ended.add(entry.get("identity"))
    found = []
    for identity, entry in admitted.items():
        if identity in ended: continue
        try: moment = datetime.fromisoformat(entry["time"]).timestamp()
        except (TypeError, ValueError, KeyError): moment = None
        found.append((entry["pid"], moment))
    return found


def dispatchers(checkouts):
    """The runs that each project's checkout slot locks record, as claim writes them: (PID, start)."""
    records = []
    for path in sorted(Path(checkouts).glob("*/*.lock")):
        try: records.append(json.loads(path.read_text()))
        except (OSError, ValueError): continue
    return identities(records)


def reservations():
    """(UDID, PID, start with its spacing collapsed) of each process that the device record names as
    holding a simulator it has not released: the process that reserved a pool member, as
    simulators/pool.py records it, and an active run's process. With them, why the record could not
    be read, or None. It reads without the record's lock: every change replaces the record whole."""
    path = record_path()
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError) as error:
        return [], (f"the device record {path}, which could not be read ({error}), so no reservation accounts "
                    "for a simulator")
    entries = record.get("devices") if isinstance(record, dict) else None
    if not isinstance(entries, dict):
        return [], f"the device record {path}, which is no device record, so no reservation accounts for a simulator"
    found = []
    for entry in entries.values():
        if not isinstance(entry, dict) or entry.get("state") == "released": continue
        udid = str(entry.get("device") or "").upper()
        if not DEVICE.fullmatch(udid): continue
        holders = [entry.get(HOLDER)]
        if isinstance(entry.get(HOLDER_CALLERS), list): holders += entry[HOLDER_CALLERS]
        if entry.get("activeRun"):
            holders.append({"pid": entry.get("hostProcessIdentifier"), "start": entry.get("hostProcessStart")})
        found += [(udid, pid, start) for pid, start in identities(holders) if start is not None]
    return found, None


def live_runs(table, recorded, admitted):
    """The PIDs of live runs: each recorded (PID, start) whose process still has that start (a record
    without one counts while its PID runs), and each admission the log has not ended whose process
    started no later than it was admitted, since a process that took its PID over started later."""
    roots = {pid for pid, start in recorded
             if pid in table and (start is None or same_start(start, table[pid]["start"]) is not False)}
    for pid, moment in admitted:
        began = started(table[pid]["start"]) if pid in table else None
        if pid in table and (moment is None or began is None or began <= moment + 1): roots.add(pid)
    return roots


def forms(path):
    """The forms a directory takes in a command line or in lsof's report, each with a closing slash:
    as given, resolved, and with and without the /private that /tmp and /var resolve to."""
    found = set()
    for form in {str(path), os.path.realpath(path)}:
        form = form.rstrip("/")
        if not form: continue
        found.add(form + "/")
        if form.startswith("/private/"): found.add(form[len("/private"):] + "/")
        if form.startswith(("/tmp/", "/var/")): found.add("/private" + form + "/")
    return sorted(found)


def lineage(table, pid):
    """pid and its ancestors in table, nearest first."""
    line = []
    while pid in table and pid not in line:
        line.append(pid)
        pid = table[pid]["parent"]
    return line


def leftovers(root, listed=listing, written=disk_writes, *, include_shared_services=False):
    """The account's processes that run from a checkout under root, the temporary directory or a
    simulator's device, and that no live run accounts for: what `qk remote` prints before it sends
    work, and `qk doctor` reports. It reads and reports, and stops nothing.

    A process runs from a place when its working directory lies in it or its command line names a
    path in it. A program under /System is macOS's own. The default adb server belongs to the
    account, even when its working directory is a checkout. Device recovery can include it.
    A process is a live run's when it or an ancestor is a live admission owner, as the guard or
    the admission log records it, or a live run of this
    file, as its checkout's slot lock records it, for the moments between its admissions, such as its
    checkout's placement. Some of a run's processes launchd starts or adopts, and those a live run holds are
    its own, with everything below them. A simulator's processes descend from launchd_sim, never
    from a run, so a device is a live run's while the device record holds it for one of that run's
    processes, as the pool records the process that reserved a member, or while one of them names
    it. An Xcode program, such as the DTServiceHub that xcodebuild leaves behind, or a bundle's
    executable in the checkout, such as the app a UI test launches and the XPC services it starts,
    is a live run's when it started in a checkout after a live admission there began. Each leftover whose parent is
    no leftover is listed, with its PID, start, command, how much it has written, and each of its
    descendants with what that one has written."""
    home, uid = Path.home(), os.getuid()
    table = process_table(listed(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="]))
    if not table: return {"error": "ps listed no processes"}
    unchecked = []
    found = listed(["lsof", "-nPw", "-a", "-u", str(uid), "-d", "cwd", "-Fpn"])
    if not found:
        unchecked.append("the processes' working directories, which lsof did not list, so only their command lines "
                         "were read")
    directories = working_directories(found)
    temporary = os.environ.get("TMPDIR") or (listed(["getconf", "DARWIN_USER_TEMP_DIR"]) or "").strip()
    if not temporary: unchecked.append("the temporary directory, which neither TMPDIR nor getconf named")
    checkouts = home / root / "checkouts"
    places = [(kind, forms(path)) for kind, path in
              [("checkout", checkouts), ("temporary directory", temporary), ("simulator", home / DEVICES)] if path]

    ancestry = lambda pid: lineage(table, pid)
    slots = forms(checkouts)

    def slot(path):
        """The checkout slot a path lies in, as (project, slot), or None."""
        for prefix in slots:
            if path and (path + "/").startswith(prefix):
                parts = path[len(prefix):].split("/")
                if len(parts) > 1 and parts[0] and parts[1]: return parts[0], parts[1]
        return None

    def place(pid):
        """Where the process runs from: (kind, the path that places it there, device or None), or None."""
        cwd = directories.get(pid)
        for kind, prefixes in places:
            for prefix in prefixes:
                if cwd and (cwd + "/").startswith(prefix):
                    path = cwd
                else:
                    mention = re.search(re.escape(prefix) + r"[^\s'\"]*", table[pid]["args"])
                    if mention is None: continue
                    path = mention.group(0)
                device = DEVICE.match(path[len(prefix):]) if kind == "simulator" else None
                return kind, path, device and device.group(0).upper()
        return None

    owners, logged = guard_owners(), unended()
    roots = live_runs(table, owners + dispatchers(checkouts), logged)
    own = set(ancestry(os.getpid()))
    runs = {pid for pid in table if roots.intersection(ancestry(pid))}
    # The devices the device record holds for one of a live run's processes, by UDID, and those a
    # live run names: a run can name a device by its kind alone, as qk apple simulator-tests does.
    reserved, problem = reservations()
    if problem: unchecked.append(problem)
    held = {udid for udid, pid, start in reserved
            if pid in runs and same_start(start, table[pid]["start"]) is not False}
    named = " ".join(table[pid]["args"] for pid in runs).upper()
    # When each live admission began, by the checkout slot its owner works in: as the log records
    # it, or else from the start of the owner the guard records.
    begun = {pid: started(table[pid]["start"]) for pid, start in owners
             if pid in table and same_start(start, table[pid]["start"]) is not False}
    begun.update((pid, moment) for pid, moment in logged
                 if moment is not None and live_runs(table, [], [(pid, moment)]))
    windows = {}
    for pid, moment in begun.items():
        where = slot(directories.get(pid))
        if where is not None and moment is not None: windows[where] = min(moment, windows.get(where, moment))

    def holds(pid, kind, path, device):
        """Whether a live run holds the process: its simulator, or, for an Xcode program or a bundle's
        executable in the checkout, the checkout it started in after that run's admission there began."""
        if device: return device in held or device in named
        if kind != "checkout": return False
        args = table[pid]["args"]
        bundle = BUNDLE.match(args)
        if not XCODE.match(args) and not (bundle and slot(bundle.group(0)) == slot(path)): return False
        since, began = windows.get(slot(path)), started(table[pid]["start"])
        return since is not None and began is not None and began >= since - 1

    placed = {}
    for pid, process in table.items():
        # macOS's own agents, which launchd starts, can work in the temporary directory, as
        # IMTransferAgent did on the Macs (macOS 27, October 2026).
        if process["uid"] != uid or pid in own or pid in runs or process["args"].startswith("/System/"): continue
        if not include_shared_services and process["parent"] == 1 and DEFAULT_ADB_SERVER.fullmatch(process["args"]):
            continue
        where = place(pid)
        if where is not None: placed[pid] = where
    # What a live run holds is its own with everything below it, as a simulator's processes are.
    holding = {pid for pid, where in placed.items() if holds(pid, *where)}
    if holding: runs |= {pid for pid in table if holding.intersection(ancestry(pid))}
    candidates = {pid: where for pid, where in placed.items() if pid not in runs}
    children = {}
    for pid, process in table.items(): children.setdefault(process["parent"], []).append(pid)
    # This file stays ASCII: it reaches another Mac as a command-line argument.
    command = lambda pid: table[pid]["args"][:COMMAND_LIMIT] + ("..." if len(table[pid]["args"]) > COMMAND_LIMIT else "")
    now, rows = time.time(), []
    for pid, (kind, path, device) in candidates.items():
        # A leftover below another is listed among that one's descendants.
        if any(above in candidates for above in ancestry(pid)[1:]): continue
        descendants, pending, seen = [], list(children.get(pid, [])), {pid}
        while pending:
            child = pending.pop()
            if child in seen or child in own or child in runs: continue
            seen.add(child)
            descendants.append({"pid": child, "command": command(child), "written": written(child)})
            pending.extend(children.get(child, []))
        began = started(table[pid]["start"])
        rows.append({"pid": pid, "parent": table[pid]["parent"], "start": table[pid]["start"],
                     "seconds": round(now - began) if began is not None else None, "command": command(pid),
                     "place": kind, "path": path, **({"simulator": device} if device else {}),
                     "cwd": directories.get(pid), "written": written(pid),
                     "descendants": sorted(descendants, key=lambda descendant: -(descendant["written"] or 0))})
    total = lambda row: (row["written"] or 0) + sum(descendant["written"] or 0 for descendant in row["descendants"])
    return {"leftovers": sorted(rows, key=lambda row: (-total(row), row["pid"])), "unchecked": unchecked,
            "processes": sum(1 for process in table.values() if process["uid"] == uid)}


def device_users(request, listed=listing, written=disk_writes):
    """What here may still use the physical device a run was given, for `devices recover`: each of
    the account's processes whose command line names its UDID, live or left over, among them the
    run's own offload_host.py, whose plan names it while the run lasts; and each leftover that started
    since the run did. Another recovery's census of the device, whose request names it too, only reads,
    so it is not one: two recoveries checking at once would otherwise each hold the other's (#80).
    It reads and reports, and stops nothing."""
    udid = request["udid"].upper()
    table = process_table(listed(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="]))
    if not table: return {"error": "ps listed no processes"}
    own, uid = set(lineage(table, os.getpid())), os.getuid()
    # The start of the request remote.device_users sends for this device.
    census = json.dumps({"device": {"udid": udid}})[:-2]
    naming = [{"pid": pid, "start": process["start"], "command": process["args"][:COMMAND_LIMIT]}
              for pid, process in table.items()
              if process["uid"] == uid and pid not in own and udid in process["args"].upper()
              and census not in process["args"]]
    # The default adb server may still be using the device even when its command line does not name it.
    census = leftovers(request["root"], listed, written, include_shared_services=True)
    if "error" in census: return census
    since = request.get("since")
    later = [row for row in census["leftovers"] if since is None or (started(row["start"]) or since) >= since - 1]
    return {**census, "leftovers": later, "naming": naming}


PS = ["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="]


def collapsed(start):
    """A start with its spacing collapsed, or None."""
    return " ".join(start.split()) if isinstance(start, str) else None


class Launches:
    """The record a run keeps, while it holds a checkout slot, of each process launchd starts or adopts from the
    slot's build products: the bundle executable (.app, .xpc or .appex) that a UI test or an extension's host
    launches, which descends from no process of the run and so is in no admission's process record. Each line names
    the process by PID, start and command line, the run by its PID and start, and when the run claimed the slot and
    first saw the process. It is stop_leftovers' positive evidence that the process is that run's, which the census
    alone cannot give: a path, parent 1 and no live owner say only that nothing claims it now. A failure to sample or
    to write never stops the run; it leaves the process unrecorded, which only keeps it running."""

    def __init__(self, base, index, listed=listing, clock=time.time, candidates=launch_candidates):
        self.path, self.listed, self.clock = base / f"{index}.{LAUNCHED}", listed, clock
        self.candidates, self.pending = candidates, None
        self.prefixes, self.uid, self.broken = forms(base / str(index)), os.getuid(), False
        self.run = {"pid": os.getpid(), "start": collapsed(output(["ps", "-p", str(os.getpid()), "-o", "lstart="]))}
        self.claimed, self.seen = clock(), set()
        try:
            # What earlier runs recorded stays while its process runs, for the stop that proves it theirs.
            lines = self.path.read_text(errors="replace").splitlines()[-LAUNCHED_KEPT:]
            if not lines: return
            records = []
            for line in lines:
                try: entry = json.loads(line)
                except ValueError: continue
                if isinstance(entry, dict) and type(entry.get("pid")) is int and entry["pid"] > 0 \
                        and collapsed(entry.get("start")):
                    records.append((line, entry))
            # Pruning needs only the recorded PIDs. A failed lookup or an unknown start keeps its evidence.
            listed_starts = census(entry["pid"] for _, entry in records)
            if listed_starts is not None:
                kept = [line for line, entry in records if process_state(entry, listed_starts) != "ended"]
                temporary = self.path.with_name(self.path.name + ".new")
                temporary.write_text("".join(line + "\n" for line in kept))
                temporary.replace(self.path)
        except (OSError, OverflowError, ValueError):
            pass

    def collect(self, seen):
        """Look up just the recent launchd children, using a single-PID argument lookup for each unreconciled identity."""
        deadline = time.monotonic() + LAUNCH_SAMPLE_SECONDS
        candidates = self.candidates(self.uid, self.claimed, deadline)
        if candidates is None:
            # A Mac whose targeted API cannot be read keeps the old best-effort census, within this sample's budget.
            remaining = deadline - time.monotonic()
            return process_table(self.listed(PS, timeout=remaining)) if remaining > 0 else {}
        recorded = {(pid, started(birth)) for pid, birth in seen}
        table = {}
        for pid, birth in candidates:
            if (pid, birth) in recorded: continue
            remaining = deadline - time.monotonic()
            if remaining <= 0: break
            found = process_table(self.listed(["ps", "-ww", "-p", str(pid), "-o", PS[-1]], timeout=remaining)).get(pid)
            if found is not None and started(found["start"]) == birth:
                table[pid] = found
        return table

    def record(self, table, now):
        """The slot owner alone writes its journal; a late background reading can never write after slot release."""
        lines = []
        for pid, process in table.items():
            bundle = BUNDLE.match(process["args"])
            began = started(process["start"])
            if process["uid"] != self.uid or process["parent"] != 1 or bundle is None or began is None \
                    or began < self.claimed - 1 or (pid, process["start"]) in self.seen \
                    or not any(bundle.group(0).startswith(prefix) for prefix in self.prefixes): continue
            self.seen.add((pid, process["start"]))
            lines.append({"pid": pid, "start": process["start"], "args": process["args"], "run": self.run,
                          "claimed": self.claimed, "seen": now})
        if lines:
            with open(self.path, "a") as stream: stream.write("".join(json.dumps(line) + "\n" for line in lines))

    def failed(self, error):
        self.broken = True
        with contextlib.suppress(Exception):
            say(f"records no further process launched from this checkout slot, which stays running after the run "
                f"rather than be stopped by a later cleanup: {type(error).__name__}: {error}")

    def sample(self):
        if self.broken or self.run["start"] is None: return
        try:
            self.record(self.collect(self.seen.copy()), self.clock())
        except Exception as error:
            self.failed(error)

    def begin_sample(self):
        """Harvest a completed reading and start at most one new one, without blocking the dispatch's stop checks."""
        self.finish_sample()
        if self.pending is not None or self.broken or self.run["start"] is None: return
        job = self.pending = {"done": threading.Event()}
        seen = self.seen.copy()
        def read():
            try:
                job["table"], job["time"] = self.collect(seen), self.clock()
            except Exception as error:
                job["error"] = error
            finally:
                job["done"].set()
        try: threading.Thread(target=read, daemon=True, name="launch census").start()
        except RuntimeError as error:
            self.pending = None
            self.failed(error)

    def finish_sample(self, timeout=0):
        job = self.pending
        if job is None or not job["done"].wait(timeout): return
        self.pending = None
        try:
            if "error" in job: raise job["error"]
            self.record(job["table"], job["time"])
        except Exception as error:
            self.failed(error)

    def final_sample(self, *, stopped=False):
        """A final best-effort observation, bounded by one sample interval and abandoned on a stop."""
        self.finish_sample()
        if not stopped:
            if self.pending is None: self.begin_sample()
            self.finish_sample(LAUNCH_SAMPLE_SECONDS)


def launch_records(path, limit=NOW_BYTES * 4):
    """The lines of a slot's Launches record, or None when it exists and cannot be read."""
    try: entries = [json.loads(line) for line in read_text(path, limit).splitlines() if line.strip()]
    except FileNotFoundError: return []
    except (OSError, ValueError): return None
    return [entry for entry in entries if isinstance(entry, dict)]


def read_text(path, limit):
    """A file's text without following a link or waiting on a FIFO, or raise OSError or ValueError."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): raise ValueError(f"{path} is no regular file")
        data = stream.read(limit + 1)
    if len(data) > limit: raise ValueError(f"{path} is larger than {limit} bytes")
    return data.decode(errors="replace")


def proofs(root, listed=listing, written=disk_writes):
    """Which leftovers in a checkout slot stop_leftovers may stop, each with why it qualifies, and which it keeps,
    each with the evidence that is missing, and anything that makes the whole census uncertain, which stops nothing.
    A leftover qualifies only when every one of these holds:

    - The census lists it, with nothing it could not check: no live run, admission or reservation accounts for it.
    - Its parent is launchd (PID 1), it has no descendants, and its command line starts with a bundle executable
      inside the checkout slot it runs from.
    - The slot's Launches record names this very process, by PID, start and command line, and the run that saw it
      start after that run claimed the slot; and names no other run for it.
    - That run has ended: its PID runs no more, or runs a process with another start.
    - No live run holds the slot now, as its lock's record says; a lock that cannot be read keeps it."""
    census = leftovers(root, listed, written)
    if "error" in census: return [], [], census["error"]
    if census.get("unchecked"):
        return [], [], "the census could not check " + "; ".join(census["unchecked"])
    if not census.get("leftovers"): return [], [], None
    table = process_table(listed(PS))
    if not table: return [], [], "ps listed no processes for the check"
    checkouts = Path.home() / root / "checkouts"
    prefixes = forms(checkouts)
    proven, kept = [], []
    for row in census["leftovers"]:
        if row["place"] != "checkout": continue
        pid, why = row["pid"], None
        item = {"pid": pid, "start": row["start"], "command": row["command"], "path": row["path"]}
        process = table.get(pid)
        where = next((row["path"][len(prefix):].split("/") for prefix in prefixes
                      if (row["path"] + "/").startswith(prefix)), [])
        bundle = BUNDLE.match(process["args"]) if process else None
        slot = checkouts / where[0] / where[1] if len(where) > 1 and where[0] and where[1] else None
        if process is None or process["start"] != row["start"] or process["parent"] != row["parent"]:
            why = "it changed while it was checked"
        elif row["parent"] != 1:
            why = f"its parent is PID {row['parent']}, not launchd, so it is not a process launchd started or adopted"
        elif row["descendants"]:
            why = f"it has {len(row['descendants'])} descendants, which no run recorded"
        elif slot is None or bundle is None or not any(bundle.group(0).startswith(form) for form in forms(slot)):
            why = "its command line does not start with a bundle executable in the checkout slot it runs from"
        if why is None:
            item.update(executable=bundle.group(0), slot=str(slot))
            records = launch_records(slot.parent / f"{slot.name}.{LAUNCHED}")
            named = [entry for entry in records or [] if entry.get("pid") == pid
                     and collapsed(entry.get("start")) == process["start"]]
            runs = {json.dumps(entry.get("run"), sort_keys=True) for entry in named}
            run = named[0].get("run") if named else None
            run = run if isinstance(run, dict) else {}
            if records is None:
                why = f"its slot's record of launched processes, {slot.name}.{LAUNCHED}, cannot be read"
            elif not named:
                why = ("no run's record names this process with its start, so nothing ties it to a run that ended: "
                       "a run that started it was not seeing it, or it was started by hand or after the run")
            elif len(runs) > 1 or any(entry.get("args") != process["args"] for entry in named):
                why = "its slot's record names it for more than one run, or with another command line"
            elif not isinstance(run.get("pid"), int) or not run.get("start"):
                why = "its slot's record does not name the run that saw it start"
            elif same_start(run["start"], table.get(run["pid"], {}).get("start")) is not False:
                why = f"the run that saw it start, PID {run['pid']}, still runs"
            elif not all(isinstance(named[0].get(key), (int, float)) for key in ("claimed", "seen")) or \
                    started(process["start"]) is None or \
                    not named[0]["claimed"] - 1 <= started(process["start"]) <= named[0]["seen"] + 1:
                why = "its start does not lie between its run's claim of the slot and when the run saw it"
            else:
                # A claim truncates the lock before it writes its holder, so an empty one may be a live run's.
                try: lock = json.loads(read_text(slot.parent / f"{slot.name}.lock", 4096))
                except FileNotFoundError: lock = None
                except (OSError, ValueError): lock = False
                holder = identities([lock]) if isinstance(lock, dict) else []
                if lock is False or (lock is not None and not holder):
                    why = "its slot's lock names no holder that can be read, so a live run may hold the slot"
                elif holder and same_start(holder[0][1], table.get(holder[0][0], {}).get("start")) is not False:
                    why = f"a live run, PID {holder[0][0]}, holds its checkout slot"
                else:
                    item.update(run=run, reason=(
                        f"launchd started it from checkout slot {slot}'s build products at {process['start']}, while "
                        f"the run PID {run['pid']}, started {run['start']}, held the slot and recorded it; that run "
                        "has ended, and no live run, admission or reservation accounts for it"))
        (kept if why else proven).append({**item, "hold": why} if why else item)
    return proven, kept, None


def log_stop(event, item, **more):
    """Append one line to the log of leftover stops; raise OSError when it cannot be written."""
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event,
            **{key: item.get(key) for key in ("pid", "start", "command", "executable", "slot", "run", "reason")}, **more}
    path = admission_directory() / STOP_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
    try: os.write(descriptor, (json.dumps(line) + "\n").encode())
    finally: os.close(descriptor)


def stop_leftovers(root, dry_run=False, listed=None, kill=os.kill, clock=time.monotonic, sleep=time.sleep):
    """Stop each leftover that proofs proves an ended run's, in the routine cleanup before a dispatch to the second
    Mac and in `qk apple simulator-pool reap` there. Immediately before the signal it runs the
    census and every check again from fresh listings, and signals only a process with the same PID, start, command
    line and run; it logs the stop before SIGTERM and how it ended after, and sends nothing more: one still running
    STOP_WAIT_SECONDS later is reported. Whatever is uncertain it keeps running and reports with the evidence that is
    missing. It never raises; listed, kill, clock and sleep are for tests. It answers with stopped, failed, kept,
    eligible (for a dry run) and problem."""
    report = {"dryRun": dry_run, "stopped": [], "failed": [], "kept": [], "eligible": [], "problem": None}
    look = listed or (lambda command: listing(command, 20))
    try:
        deadline = clock() + STOP_SECONDS
        found, report["kept"], report["problem"] = proofs(root, look)
        if dry_run or report["problem"]:
            report["eligible"] = found if dry_run else []
            return report
        identity = lambda item: (item["pid"], item["start"], item.get("executable"), json.dumps(item.get("run")))
        for item in found:
            if deadline - clock() < STOP_WAIT_SECONDS + 5:
                report["kept"].append({**item, "hold": f"this cleanup's {STOP_SECONDS}s were used up"})
                continue
            again, kept, problem = proofs(root, look)
            match = next((other for other in again if identity(other) == identity(item)), None)
            if match is None:
                why = problem or next((other["hold"] for other in kept if other["pid"] == item["pid"]),
                                      "the census no longer lists it")
                report["kept"].append({**item, "hold": f"it changed before the second check passed: {why}"})
                continue
            try: log_stop("stopping", match)
            except OSError as error:
                report["failed"].append({**match, "error": f"the log {STOP_LOG} could not be written, so it was not "
                                                           f"stopped: {error}"})
                continue
            try: kill(match["pid"], signal.SIGTERM)
            except ProcessLookupError:
                report["stopped"].append({**match, "ended": "before SIGTERM"})
                with contextlib.suppress(OSError): log_stop("gone", match)
                continue
            except OSError as error:
                report["failed"].append({**match, "error": f"SIGTERM failed: {error}"})
                with contextlib.suppress(OSError): log_stop("failed", match, error=report["failed"][-1]["error"])
                continue
            waited = clock() + STOP_WAIT_SECONDS
            while True:
                table = process_table(look(PS))
                if table and same_start(match["start"], table.get(match["pid"], {}).get("start")) is False:
                    report["stopped"].append(match)
                    with contextlib.suppress(OSError): log_stop("stopped", match)
                    break
                if clock() >= waited:
                    error = (f"it still ran {STOP_WAIT_SECONDS}s after SIGTERM, and nothing more is sent"
                             if table else "ps could not say whether it ended after SIGTERM")
                    report["failed"].append({**match, "error": error})
                    with contextlib.suppress(OSError): log_stop("failed", match, error=error)
                    break
                sleep(0.2)
    except Exception as error:
        report["problem"] = f"{type(error).__name__}: {error}"
    return report


class ReapProblem(RuntimeError):
    """What reap could not read or do, which leaves the simulator running."""


def reap(root, pools, dry_run=False, scan=True, listed=None, begin=None, clock=time.monotonic):
    """What each plugin's reaper (REAPERS) shut down, released and left of its platform's stale devices, as one
    report: `qk apple simulator-pool reap`, and before work is sent to another Mac. A report has stopped, failed, skipped,
    eligible and kept devices, the entries of the device record released, and recoverable, each with why, and a
    problem. A reaper that raises says so in the problem; nothing here raises. With no reaper, as in a core that has
    no plugin for a platform with devices to reap, nothing is reaped and nothing is said."""
    report = {"root": root, "pools": sorted(set(pools)), "dryRun": dry_run, "stopped": [], "failed": [], "skipped": [],
              "eligible": [], "kept": [], "problem": None, "recoverable": [], "released": []}
    for reaper in REAPERS:
        try:
            found = reaper(root, pools, dry_run, scan, listed, begin, clock)
        except Exception as error:
            found = {"problem": f"{type(error).__name__}: {error}"}
        for key, value in found.items():
            if isinstance(value, list) and isinstance(report.get(key), list): report[key] += value
            elif key == "pools": report[key] = sorted({*report[key], *value})
            elif key == "problem": report[key] = report[key] or value
            else: report[key] = value
    return report


def device_entries():
    """The device record's entries by key. A record that cannot be read as a whole raises, because
    any entry in it may hold the simulator; none yet holds nothing."""
    path = record_path()
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ReapProblem(f"the device record {path} could not be read ({error})") from None
    entries = record.get("devices") if isinstance(record, dict) and record.get("vocaroDeviceHandoff") == 1 else None
    if not isinstance(entries, dict) or not all(isinstance(entry, dict) for entry in entries.values()):
        raise ReapProblem(f"{path} is no version 1 device record")
    return entries


def require_admissions():
    """Raise unless the guard and the admission log can be read, which the census otherwise reads as
    no admission at all. Neither exists until something is admitted."""
    guard = guard_file(os.environ)
    try:
        state = json.loads(own_text(guard))
        if not isinstance(state, dict) or state.get("vocaroEngineering") != 1 or not isinstance(state.get("owners"), dict):
            raise ValueError("it is no guard")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        raise ReapProblem(f"the admission guard {guard} could not be read ({error})") from None
    for name in ADMISSION_LOGS:
        try: (admission_directory() / name).read_bytes()
        except FileNotFoundError: continue
        except OSError as error:
            raise ReapProblem(f"the admission log could not be read ({error})") from None


def reservation_hold(key, entry, table, due_holds=True):
    """Why a record entry keeps its simulator running, or None, and what a reservation that does not
    says of itself. A recorded process is live while its PID runs with its recorded start. An entry
    that records one that cannot be read, or that is marked uncertain, may be live: only a process
    known to be gone, or a PID with another start, shows that it is not. One that records no process
    holds until its expected release and then nothing. With due_holds False,
    an expected release not yet passed holds nothing here, for release_dead to judge."""
    if entry.get("uncertain") or entry.get("state") == "restoration-unverified":
        return f"its reservation {key} is uncertain, kept for recovery", None
    if entry.get("state") == "released" and not entry.get("activeRun"): return None, None
    due = entry.get("expectedReleaseBy")
    if due is not None:
        # A session's `apple simulator-pool take` ends when it prints the UDID, so until its release is due
        # the session's word holds the member, whatever became of that process.
        try: ends = datetime.fromisoformat(str(due).replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            return f"its reservation {key} records an expected release that cannot be read", None
        if ends > time.time() and due_holds:
            return f"its reservation {key} is not due for release until {due}", None
    recorded = ([entry[HOLDER]] if HOLDER in entry else [])
    if entry.get("activeRun"):
        recorded.append({"pid": entry.get("hostProcessIdentifier"), "start": entry.get("hostProcessStart")})
    owned = entry.get("ownedProcesses") or []
    recorded += owned if isinstance(owned, list) else [owned]
    if not recorded:
        # A pool simulator is recreated at once if this is wrong, so an entry that names no process to check holds
        # nothing once its expected release has passed (owner's decision, 2026-11-27): before, such entries held
        # their members for weeks. Until then its session holds it by its word, as a take's does.
        if due is not None and passed(due):
            return None, f"its reservation {key} records no process, and its expected release has passed"
        return f"its reservation {key} records no process, so it may be live until its expected release", None
    for item in recorded:
        pid = item.get("pid") if isinstance(item, dict) else None
        if type(pid) is not int or pid <= 0:
            return f"its reservation {key} records a process that cannot be read", None
        if pid not in table: continue
        start = item.get("start")
        if not isinstance(start, str):
            return f"its reservation {key} records PID {pid}, which runs, with no start to compare", None
        if same_start(start, table[pid]["start"]) is not False:
            return f"its reservation {key} is live: PID {pid} still runs", None
    return None, f"reservation {key}'s recorded process is gone, and reap releases its entry once it proves it dead"


def recoverable(entries, table, early=False):
    """The record's held entries that nothing keeps: each records a process, known to be gone, and an
    expected release that has passed (reservation_hold says the rest). Reap releases each that it proves
    dead (release_dead) and names the rest, with why it left each and the command that recovers it
    (historical issue 97, #156). With early, instead the entries like these whose expected release has
    not yet passed, each marked early."""
    found = []
    for key, entry in entries.items():
        hold, gone = reservation_hold(key, entry, table, due_holds=not early)
        if hold is not None or gone is None or entry.get("expectedReleaseBy") is None: continue
        if early != (passed(entry["expectedReleaseBy"]) is False): continue
        owned = entry.get("ownedProcesses") or []
        run = [{"pid": entry.get("hostProcessIdentifier")}] if entry.get("activeRun") else []
        recorded = [entry.get(HOLDER), *run, *(owned if isinstance(owned, list) else [owned])]
        found.append({"key": key, "device": entry.get("device"), "owner": entry.get("ownerChatID"),
                      "due": entry.get("expectedReleaseBy"), "pids": [item[0] for item in identities(recorded)],
                      "revision": entry.get("revision", 0), **({"early": True} if early else {}),
                      "command": recover_command(key, entry.get("revision", 0))})
    return found


def recover_command(key, revision, verified="'WHAT YOU CHECKED'", host=None, *, toolkit=None):
    """The shell command that recovers the entry key at revision, from any folder using the caller's toolkit
    checkout when available. A bootstrap or wheel with no checkout uses the standard checkout path. --by and
    --verified are the reader's to fill in. With --host, that Mac's login shell
    runs its own Queuekeeper as `qk admissions recover --host` does. A command given to ssh itself finds
    the system's python3, which is too old to start qk (vocaro/queuekeeper#167)."""
    there = f"--host {shlex.quote(host)} " if host else ""
    launcher = QK_DEVICES
    if os.environ.get(CHECKOUTS_VARIABLE):
        checkout = checkout_directory() / "queuekeeper"
        launcher = f"python3 {shlex.quote(str(checkout / 'bin/qk'))} --project {shlex.quote(str(checkout))} devices"
    if toolkit is not None and (Path(toolkit) / "bin/qk").is_file():
        launcher = f"python3 {shlex.quote(str(Path(toolkit) / 'bin/qk'))} --project {shlex.quote(str(toolkit))} devices"
    options = f"--by SESSION --revision {revision} --verified {verified}"
    name = shlex.quote(key)
    arguments = f"{options} -- {name}" if key.startswith("-") else f"{name} {options}"
    return f"{launcher} recover {there}{arguments}"


def passed(due):
    """Whether an expected release, as ISO 8601 text, has passed; None when it cannot be read."""
    try: return datetime.fromisoformat(str(due).replace("Z", "+00:00")).timestamp() <= time.time()
    except (ValueError, OverflowError, OSError): return None


def recoverable_line(item, host=None, *, toolkit=None):
    """What is said of one entry recoverable found and reap left, with why it left it when it says. For an
    entry in another Mac's record, host, the command names it with --host and so runs there, through its toolkit checkout
    (recover_command), since a recovery here would read this Mac's record and refuse its revision
    (historical issue 156)."""
    command = (recover_command(item["key"], item.get("revision", 0), host=host, toolkit=toolkit)
               if toolkit is not None or host else item["command"])
    left = f"; reap did not release it: {item['hold']}" if item.get("hold") else ""
    return (f"{item['key']} stays held for owner {item['owner']}, though its process "
            f"{', '.join(map(str, item['pids']))} is gone and its release "
            f"{'is due' if item.get('early') else 'was due'} {item['due']}{left}. Once its "
            f"work has stopped, its owner or a session they agreed recovers it: {command}")


def released_line(item):
    """What is said of one entry release_dead released, or in a dry run would release."""
    done = "would release" if item.get("dryRun") else "released"
    return (f"{done} {item['key']} ({item['device']}), held for owner {item['owner']}: {item['verified']} "
            f"(a recovery by reap in the device record; {REAP_LOG})")


def device_record_whole():
    """The device record as a whole, for a change; none yet is an empty one, as devices.Record.load reads it.
    One that cannot be read raises."""
    path = record_path()
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return {"vocaroDeviceHandoff": 1, "revision": 0, "devices": {}}
    except (OSError, ValueError) as error:
        raise ReapProblem(f"the device record {path} could not be read ({error})") from None
    if not isinstance(record, dict) or record.get("vocaroDeviceHandoff") != 1 or \
            not isinstance(record.get("devices"), dict):
        raise ReapProblem(f"{path} is no version 1 device record")
    return record


def replace_record(record, path=None):
    """Replace the record whole, under record_lock, its revision one higher."""
    path = path or record_path()
    record["revision"] = record.get("revision", 0) + 1
    record["updatedAt"] = datetime.now(timezone.utc).isoformat()
    staged = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".device-handoff-", delete=False) as stream:
            staged = Path(stream.name)
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None:
            with contextlib.suppress(OSError): staged.unlink()
    directory = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(directory)
    finally: os.close(directory)


@contextlib.contextmanager
def record_lock(path=None, timeout=None, busy=None):
    """One change's lock; busy(lock, timeout) makes a timeout's refusal."""
    path = path or record_path()
    timeout = REAP_LOCK_SECONDS if timeout is None else timeout
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        began = time.monotonic()
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() - began >= timeout:
                    raise (busy(lock, timeout) if busy else
                           ReapProblem(f"the device record stayed locked for {timeout}s")) from None
                time.sleep(0.02)
        yield
    finally:
        os.close(descriptor)


def log_reap(event, item, **more):
    """Append one line to the log of stops, which stays small: one stop writes two lines of about 400 bytes."""
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event,
            **{key: item[key] for key in ("udid", "name", "pid", "start", "seconds", "reason")}, **more}
    path = admission_directory() / REAP_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
    try: os.write(descriptor, (json.dumps(line) + "\n").encode())
    finally: os.close(descriptor)


def log_release(event, item):
    """Append one release of an entry to the log of stops, with what reap checked."""
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event,
            **{key: item.get(key) for key in ("key", "device", "owner", "due", "pids", "revision", "qualified",
                                              "verified")}}
    path = admission_directory() / REAP_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
    try: os.write(descriptor, (json.dumps(line) + "\n").encode())
    finally: os.close(descriptor)


def hold_line(event, key, entry, at, *, after, ended=None, **more):
    """A HOLD_LOG line for one reservation of a member taken with `take`: entry is its record entry before this
    event, at when the event happened (a datetime), after its expected release once the event is done (None
    once it has ended) and ended how it ended (None while it is held)."""
    start = entry.get("reservedAt")
    try: held = round(at.timestamp() - datetime.fromisoformat(str(start).replace("Z", "+00:00")).timestamp())
    except (ValueError, OverflowError, OSError): held = None
    return {"time": at.isoformat(timespec="seconds"), "event": event, "pool": entry.get(TAKEN), "key": key,
            "udid": str(entry.get("device") or "").upper() or None, "owner": entry.get("ownerChatID"),
            "reservedAt": start, "heldSeconds": held, "expectedReleaseBefore": entry.get("expectedReleaseBy"),
            "expectedReleaseAfter": after, "ended": ended, **more}


def log_hold(line, directory=None):
    """Append a line to HOLD_LOG; True once written. It never fails its command: a log that cannot be written
    is warned about on stderr and the command goes on."""
    try:
        path = (directory or admission_directory()) / HOLD_LOG
        data = (json.dumps(line) + "\n").encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            size = path.stat().st_size
            if size and size + len(data) > HOLD_LOG_LIMIT:
                path.replace(path.with_name(PREVIOUS_HOLD_LOG))
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
        try: os.write(descriptor, data)
        finally: os.close(descriptor)
        return True
    except Exception as error:
        with contextlib.suppress(Exception):
            print(f"queuekeeper simulator-pool: the hold log {HOLD_LOG} was not written ({error}); nothing else changed",
                  file=sys.stderr, flush=True)
        return False


def advertise(repository):
    """Name each commit that a checkout of repository holds as CACHE + COMMIT, and remove every other
    ref under CACHE, so that the next push to repository sends only what its checkouts lack. The refs
    are no more than the checkouts. One ref per commit, not per checkout: sessions that advertise at
    once write the same refs, and a checkout that moves meanwhile costs a push its saving, never its
    commit. Return the commits advertised, or why none were."""
    try:
        held = set()
        for block in git("--git-dir", str(repository), "worktree", "list", "--porcelain").split("\n\n"):
            fields = dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
            # A checkout whose directory is gone is pruned when its slot is next claimed.
            if "prunable" not in fields and COMMIT.fullmatch(fields.get("HEAD", "")) and fields["HEAD"].strip("0"):
                held.add(fields["HEAD"])
        refs = set(git("--git-dir", str(repository), "for-each-ref", "--format=%(refname)", CACHE).split())
        wanted = {CACHE + commit for commit in held}
        changes = "".join([f"update {ref} {ref[len(CACHE):]}\n" for ref in sorted(wanted - refs)]
                          + [f"delete {ref}\n" for ref in sorted(refs - wanted)])
        # Another session's transaction can hold a ref's lock for a moment; its refs serve as well.
        for attempt in range(2):
            if not changes: break
            done = subprocess.run(["git", "--git-dir", str(repository), "update-ref", "--stdin"], input=changes,
                                  capture_output=True, text=True, timeout=60)
            if done.returncode == 0: break
            if attempt: raise RuntimeError(f"git update-ref failed: {done.stderr.strip()}")
            time.sleep(0.2)
        return {"commits": sorted(held)}
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        return {"error": str(error)}


def pressure():
    """This Mac's CPU's busy share in percent, None when unavailable (cpuBusy); the limit at or above which its
    heavy-work admission finds no spare capacity, HEAVY_BUSY_LIMIT, the host's limits file or 90, as
    resources.busy_limit sets it (limits); its memory pressure level, None when unread; and its one-minute load,
    which the merge queue logs. The merge queue judges them as admission does (resources.judged) before it runs
    again a lane that ran here and gave no verdict."""
    try: load = round(os.getloadavg()[0], 2)
    except OSError: load = None
    sources = {}
    try: limit, directory = limits(sources)["busyLimit"], slot_directory()
    except (ValueError, RuntimeError) as error: return {"error": str(error)}
    return {"load": load, "cpuBusy": cpu_busy(directory), "busyLimit": limit, "memory": memory_level(),
            "hardware": hardware(), **limit_sources(sources)}


_hardware = None


def hardware(model=None, battery=None):
    """This Mac's model identifier (hw.model) and its kind, for the dashboard's icon: `laptop` when it has a built-in
    battery or its model names a MacBook, `desktop` for another Mac with no battery, and `unknown` when either cannot
    be read. A model alone cannot tell: Apple silicon names laptops and desktops alike MacNN,N. model and battery
    are the readings, `sysctl -n hw.model` and `ioreg -rc AppleSmartBattery -d1`, read once a process when None."""
    global _hardware
    if model is None and battery is None and _hardware is not None: return _hardware
    found_model = model if model is not None else output(["sysctl", "-n", "hw.model"])
    found_battery = battery if battery is not None else output(["ioreg", "-rc", "AppleSmartBattery", "-d1"])
    if found_model and found_model.startswith("MacBook"): kind = "laptop"
    elif found_battery is None or not found_model: kind = "unknown"
    else: kind = "laptop" if '"BatteryInstalled" = Yes' in found_battery else "desktop"
    found = {"model": found_model or None, "kind": kind}
    if model is None and battery is None: _hardware = found
    return found


def guarded_update(request):
    """update_toolkit's answer, or what kept it from answering: it rides on a dispatch's preparing connection,
    which nothing of it may end."""
    try: return update_toolkit(request)
    except Exception as error:
        return {"state": "failed", "path": request.get("path", TOOLKIT_CHECKOUT),
                "reason": f"{type(error).__name__}: {error}"}


def answer(request):
    """offload_host.py's answer to a request other than a plan, for `qk doctor`, `qk remote`,
    `qk remote setup`, `qk remote foreground`, `devices recover` and `qk keychain recover`. A census before a dispatch can
    also name repositories to advertise, and then says what each advertises and which Git does so."""
    if "toolchain" in request:
        found = toolchain(request["toolchain"])
        if isinstance(request.get("timingProject"), str):
            found["timingHistory"] = timing_history(admission_directory(), request["timingProject"])
        return found
    if "join" in request: return join(request["join"])
    if "farmPower" in request:
        try: return farm_power(request["farmPower"])
        except ValueError as error: return {"error": str(error)}
    if "environments" in request:
        if len(request) != 1: return {"error": "a farm environment request must stand alone"}
        try: return environment_request(request["environments"])
        except ValueError as error: return {"error": str(error)}
        except OSError: return {"error": "cannot access this Mac's environment registry"}
    if "keychain" in request: return keychain(request["keychain"])
    if "foreground" in request: return foreground()
    if "farmPause" in request:
        try: return change_farm_pause(**request["farmPause"])
        except (ValueError, OSError, RuntimeError, TypeError) as error: return {"error": str(error)}
    if "markForeground" in request:
        try: return {"mac": mac_name(), **mark_foreground(request["markForeground"] is True)}
        except (OSError, ValueError) as error: return {"mac": mac_name(), "error": str(error)}
    if "exclude" in request:
        wanted = request["exclude"]
        try: return {"mac": mac_name(), **exclude(wanted["kind"], wanted["name"], wanted.get("reason"))}
        except (OSError, ValueError) as error: return {"mac": mac_name(), "error": str(error)}
    if "keepRuntime" in request:
        wanted = request["keepRuntime"]
        try: return {"mac": mac_name(), **(keep_runtime(wanted["build"], wanted.get("reason")) if wanted else mac_settings())}
        except (OSError, ValueError) as error: return {"mac": mac_name(), "error": str(error)}
    if "zshLines" in request:
        try: return {"added": add_zsh_lines()} if request["zshLines"] == "add" else {"lacks": zsh_lacks()}
        except (OSError, ValueError) as error: return {"error": str(error)}
    # The Farm tab asks for health beside pressure; the merge queue, which reads pressure between runs, does not.
    if "pressure" in request: return {**pressure(), **({"health": host_health()} if request.get("health") else {})}
    if "capacity" in request:
        options = ({"before": request["requestStarted"]} if "requestStarted" in request else
                   {"before": time.time() - request["requestAge"]} if "requestAge" in request else {})
        # The place the asking work holds in this Mac's queue (place_holder) is no request queued ahead of it.
        if isinstance(request.get("own"), str): options["own"] = request["own"]
        return capacity(diagnostic=request["capacity"] == "diagnostic", **options)
    if "admissionLog" in request: return admission_log(request["admissionLog"])
    if "waitLog" in request: return wait_log(request["waitLog"])
    if "admissionsNow" in request:
        return admissions_now() if request["admissionsNow"] == NOW_SCHEMA else \
            {"error": f"this Mac's toolkit reads admissionsNow version {NOW_SCHEMA}, not {request['admissionsNow']!r}"}
    if "screen" in request: return screen()
    if "checkpointHold" in request: return checkpoint_hold(request["checkpointHold"])
    if "activeLanding" in request: return {"active": active_landing(request["activeLanding"])}
    if "sandbox" in request: return sandbox_check()
    if "leftovers" in request or "device" in request:
        reaped = reap(request["leftovers"], **request["reap"]) if "reap" in request else None
        # The routine cleanup there also stops what it proves an ended run left (stop_leftovers), before the census;
        # `qk doctor`, a diagnostic, asks only what it would stop (leftoverStops "list").
        if reaped is not None and "leftovers" in request:
            reaped["processes"] = stop_leftovers(request["leftovers"], dry_run=bool(
                request["reap"].get("dry_run") or request.get("leftoverStops") == "list"))
        # A census that fails says why: it must never stop the work it is printed before.
        try: found = leftovers(request["leftovers"]) if "leftovers" in request else device_users(request["device"])
        except Exception as error: found = {"error": f"{type(error).__name__}: {error}"}
        if reaped is not None: found["reap"] = reaped
        if request.get("advertise"):
            found.update(git=output(["git", "--version"]),
                         advertised={path: advertise(Path.home() / path) for path in request["advertise"]})
        if request.get("toolkitCheckout"): found["toolkitCheckout"] = guarded_update(request["toolkitCheckout"])
        # The folders a project's plugins load from, of which a dispatch's pinned checkouts are worktrees (place_siblings).
        if request.get("siblingCheckouts"):
            found["siblingCheckouts"] = [guarded_update(each) for each in request["siblingCheckouts"]]
        return found
    if "toolkitCheckout" in request:
        return {"toolkitCheckout": guarded_update(request["toolkitCheckout"]),
                **({"missingSiblings": missing_siblings(request["siblingFolders"]),
                    "bareSiblings": bare_siblings(request["siblingFolders"])} if "siblingFolders" in request else {})}
    return refused_request(request)


def refused_request(request):
    """The refusal of a request in MOVED_REQUESTS, or of one that answer() has no branch for: in the words each moved
    one's older caller reads a failure from, its error, problem and failed."""
    moved = next((key for key in MOVED_REQUESTS if key in request), None)
    if moved is None:
        refusal = (f"offload_host.py answers no request made of {sorted(request)}: use the core and its plugins from "
                   "the same Queuekeeper revision, or, for a new request, add its branch to answer()")
    else:
        refusal = (f"this Mac's toolkit no longer answers {moved!r} in offload_host.py: {MOVED_REQUESTS[moved]} answers "
                   "it with a host program of its own; use the core and its plugins from the same Queuekeeper revision")
    return {"error": refusal, "problem": refusal, "failed": refusal}


def checkout_environment(environment):
    """A post-checkout hook can run before admission, even from a revision older than the sender.
    Decline automatic editor opening for Git alone, leaving the command's environment to the caller."""
    return {**environment, "QUEUEKEEPER_UNITY_OPEN": "0"}


def git(*arguments, cwd=None, env=None):
    result = subprocess.run(["git", *arguments], cwd=cwd, capture_output=True, text=True, env=env)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(arguments)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def changes(checkout):
    """Tracked changes and nonignored untracked files, which a run left in a checkout."""
    return git("status", "--porcelain", "--untracked-files=normal", cwd=checkout) if checkout.exists() else ""


def altered(checkout, commit):
    """The tracked paths a run left different from commit in checkout, the one placed there, with "HEAD" first when it
    moved off commit: what the merge queue refuses of a gate's lane, since it pushes commit, not the tree the lane
    left (Worker.gate). Files Git does not track, such as build products, are no change."""
    files = [name for name in git("diff", "--name-only", "--no-renames", "-z", commit, cwd=checkout).split("\0") if name]
    return (["HEAD"] if git("rev-parse", "HEAD", cwd=checkout) != commit else []) + files


def gather_changes(checkout, path):
    """Write to path, as a binary-safe patch against the commit the checkout holds, the changes a command left in
    its files that Git does not ignore: tracked edits and deletions, and new untracked files no .gitignore names,
    staged in a temporary index as remote.snapshot stages a tree. Then restore the checkout to that commit, so that
    the next run can claim it (claim passes over a checkout with changes), and return the paths changed. Ignored
    files, such as the command's build products, stay as they are. The sending Mac applies the patch to its own
    tree (`qk admit`; the owner's decision, 2026-11-07). A failure raises before the checkout
    is touched, and leaves the changes there."""
    environment = {key: value for key, value in os.environ.items() if key not in GIT_LOCATION}

    def run(*arguments, variables=None, text=False):
        done = subprocess.run(["git", *arguments], cwd=checkout, env=variables or environment, capture_output=True)
        if done.returncode:
            raise RuntimeError(f"git {' '.join(arguments)} failed: {done.stderr.decode(errors='replace').strip()}")
        return done.stdout.decode() if text else done.stdout

    index = Path(run("rev-parse", "--path-format=absolute", "--git-path", "index", text=True).strip())
    with tempfile.TemporaryDirectory(prefix="eng-changes-") as directory:
        variables = {**environment, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        # A copy of the checkout's index keeps its file stats, so git add reads only the files that changed.
        if index.is_file(): shutil.copy2(index, variables["GIT_INDEX_FILE"])
        else: run("read-tree", "HEAD", variables=variables)
        run("add", "-A", variables=variables)
        patch = run("diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                    "HEAD", variables=variables)
        files = run("diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", variables=variables,
                    text=True).split("\0")
    files = [name for name in files if name]
    # The patch first, under .build/queuekeeper, which every project ignores, so the clean
    # below leaves it.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(patch)
    if files:
        run("reset", "--hard", "--quiet", "HEAD")
        run("clean", "-d", "--force", "--quiet")
    return files


def distance(checkout, commit):
    """How many files differ between the tree a checkout last held and commit's, or None when that is
    unknown: no checkout yet, or a commit it cannot compare. The files that differ are what its builds
    redo. It compares two trees, so it reads a checkout another run holds
    without touching its index or files."""
    if not commit or not checkout.exists():
        return None
    result = subprocess.run(["git", "diff", "--name-only", "HEAD", commit], cwd=checkout, capture_output=True,
                            text=True)
    return None if result.returncode else len(result.stdout.splitlines())


def nearest(base, count, directory, commit):
    """The slots in the order to try them: those whose checkout last held the tree nearest commit's
    first, then those whose distance is unknown, each in index order. Without a commit, index order."""
    distances = {index: distance(base / str(index) / directory, commit) for index in range(count)}
    return sorted(distances, key=lambda index: (distances[index] is None, distances[index] or 0, index)), distances


def nearness(files, checkout):
    """What a slot's distance says of its builds, for the run's log."""
    if files is None:
        return "its last tree could not be compared with the commit's" if checkout.exists() else \
            "no checkout yet, so its builds are cold"
    if not files:
        return "its last tree is the commit's, so its builds are warm"
    return f"{files} {'file differs' if files == 1 else 'files differ'} from its last tree"


def holding(base, slot):
    """Who holds a checkout slot's lock, as its holder wrote into it (claim), for a line that reports a busy slot;
    nothing when it wrote nothing readable."""
    try:
        record = json.loads((base / f"{slot}.lock").read_text())
        return f", held by PID {record['pid']}, started {record['start']}"
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def changed_files(left):
    """The files git status's porcelain lines name, each once by its last component, a rename by its new name,
    for a line that says why a checkout is passed over."""
    names = []
    for line in left.splitlines():
        name = Path(line[3:].split(" -> ")[-1].strip('"')).name
        if name and name not in names: names.append(name)
    return names


def unusable(count, directory, busy, passed):
    """Why no checkout of directory can be claimed while some are passed over, passed holding the files each of
    those a run left changed: how many are in use, how many are passed over and which files they hold, so that
    the owner sees that cleaning them is what is needed (vocaro/queuekeeper#44)."""
    names = []
    for files in passed:
        names.extend(name for name in files if name not in names)
    shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    verb = lambda number: "is" if number == 1 else "are"
    return (f"{busy} of {count} checkouts of {directory} {verb(busy)} in use and {len(passed)} {verb(len(passed))} "
            f"passed over, changed by a run ({shown})")


def checkout_pool(record):
    """The farm checkout pool a remote whole-host place names. Ignore legacy or malformed places."""
    pool = record.get("checkoutPool")
    if (not isinstance(pool, dict) or not isinstance(record.get("heldFor"), str) or not record["heldFor"]
            or record.get("wholeHost") is not True):
        return None
    project, count = pool.get("project"), pool.get("count")
    identity = record.get("identity")
    if (not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity)
            or not isinstance(project, str) or project in ("", ".", "..") or "\x00" in project
            or Path(project).name != project
            or type(count) is not int or not 1 <= count <= CHECKOUTS):
        return None
    return Path.home() / FARM_ROOT / "checkouts" / project, count


def checkout_locks(base, count, candidate=None):
    """Unlocked slots and identities of places whose checkout flocks are held.

    Unlocked files name no owner. A held but unreadable lock still occupies a checkout.
    This is a nonblocking probe, never an attempt to reclaim an unknown owner's checkout.
    """
    free, places = [], set()
    for slot in range(count):
        descriptor = None
        if slot != candidate:
            try: descriptor = os.open(base / f"{slot}.lock", os.O_RDONLY)
            except FileNotFoundError: pass
            except OSError: continue
        if descriptor is not None:
            try:
                try: fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    try: record = json.loads(os.pread(descriptor, 4096, 0))
                    except (OSError, ValueError): continue
                    if isinstance(record, dict) and isinstance(record.get("place"), str):
                        places.add(record["place"])
                    continue
                except OSError: continue
            finally: os.close(descriptor)
        free.append(slot)
    return free, places


def usable_checkout(base, slot):
    """A changed checkout cannot be used by a gate; its actual claim judges an unknown tree."""
    checkout = base / str(slot) / base.name
    if not checkout.exists(): return True
    return not output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=normal"],
                      {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, timeout=1)


def checkout_place_ready(waiter):
    """A remote place keeps heavy priority only when it owns or can obtain a checkout."""
    pool = checkout_pool(waiter)
    if pool is None: return True
    free, places = checkout_locks(*pool)
    return waiter.get("identity") in places or any(usable_checkout(pool[0], slot) for slot in free)


def checkout_kept(directory, base, count, slot, arrived, place):
    """Keep the last usable checkout for an earlier unserved gate place in this project's pool.

    Called under coordination.lock, so a later claimant cannot take the last checkout
    between a gate's eligibility check and its own claim. Extra free slots remain available.
    """
    try: waiters = json.loads((directory / QUEUE).read_text())["waiters"]
    except (OSError, ValueError, KeyError, TypeError): return False
    if not isinstance(waiters, list): return False
    try: hold = float(os.environ.get("HEAVY_PLACE_SECONDS", str(PLACE_SECONDS)))
    except ValueError: hold = PLACE_SECONDS
    # If the dispatch has a place of its own, that queue position settles its order
    # even when SSH transit time differs from the clock conversion of its later offer.
    own = next((index for index, waiter in enumerate(waiters) if isinstance(waiter, dict) and place is not None
                and waiter.get("identity") == place and checkout_pool(waiter) == (base, count)), None)
    earlier = set()
    if own is not None: waiters = waiters[:own]
    for waiter in waiters:
        if not isinstance(waiter, dict): continue
        identity = waiter.get("identity")
        if checkout_pool(waiter) != (base, count): continue
        seen, queued = waiter.get("seen"), waiter.get("queuedAt")
        if (type(seen) not in (float, int) or time.time() - seen >= hold
                or type(queued) not in (float, int) or (own is None and queued > arrived)
                or waiter.get("withdrawRequested") is True
                or type(waiter.get("pid")) is not int or waiter["pid"] <= 0 or not isinstance(waiter.get("start"), str)
                or not alive(waiter)):
            continue
        earlier.add(identity)
    if not earlier: return False
    free, places = checkout_locks(base, count, candidate=slot)
    return (bool(earlier - places) and slot in free and usable_checkout(base, slot)
            and not any(usable_checkout(base, other) for other in free if other != slot))


def claim_checkout_lock(path, record, count, arrived):
    """Acquire a checkout under coordination.lock, or return None if busy, False if kept for a gate, and "held" if
    the coordination lock stayed held, which says nothing of the checkout."""
    directory = slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        until = time.monotonic() + COORDINATION_SECONDS
        while True:
            try:
                fcntl.flock(bridge, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                # Never read as a busy checkout, which would pass a warm one over (vocaro/queuekeeper#651).
                if time.monotonic() >= until or _stop.wait(0.01): return "held"
        if maintenance_pending(): raise Refusal("this Mac has a pending farm restart", busy=True)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        # Publish the lock's owner and its place before the coordination lock is released.
        try:
            if checkout_kept(directory, path.parent, count, int(path.stem), arrived, record.get("place")):
                os.close(descriptor)
                return False
            os.ftruncate(descriptor, 0)
            os.pwrite(descriptor, (json.dumps(record) + "\n").encode(), 0)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor


def claim(base, count, directory, wait=True, commit=None, slot=None, timeout=CLAIM_TIMEOUT, *,
          arrived=None, held_place=None):
    """Lock a free checkout slot without changes, waiting while every one is in use, if wait, for timeout seconds.

    Of the free slots it takes the one whose checkout last held the tree nearest commit's, so the
    run's builds redo the fewest files (nearest), and says how near it was. The lock is an flock the
    run's command inherits, so it holds while that command lives. A checkout with changes is left as
    it is, for inspection, and passed over. The lock's holder writes its PID and start into it, so
    that a census of leftover processes knows a live run's processes from those a lost run left
    (leftovers).

    With slot, only that slot will do: another that is free does not answer the request.
    It waits for that slot under the same lock, and changes in it are a refusal, since no other slot may stand in.

    A withdrawal ends the wait: Left is raised, and no slot is held (Start).
    """
    base.mkdir(parents=True, exist_ok=True)
    started, reported = time.monotonic(), None
    reported_changes = set()
    record = {"pid": os.getpid(), "start": output(["ps", "-p", str(os.getpid()), "-o", "lstart="])}
    if isinstance(held_place, str) and re.fullmatch(r"[0-9a-f]{32}", held_place): record["place"] = held_place
    if arrived is None: arrived = time.time()
    order, distances = nearest(base, count, directory, commit)
    if slot is not None: order = [slot]
    while not _stop.is_set():
        _start.enter()
        if maintenance_pending(): raise Refusal("this Mac has a pending farm restart", busy=True)
        changed, kept, passed, held = 0, 0, [], False
        for index in order:
            descriptor = claim_checkout_lock(base / f"{index}.lock", record, count, arrived)
            if descriptor is None: continue
            # No farther checkout is tried in this one's place.
            if descriptor == "held":
                held = True
                break
            if descriptor is False:
                kept += 1
                continue
            checkout = base / str(index) / directory
            left = changes(checkout)
            if not left:
                # The claim wins here or a withdrawal has won, never both.
                try: _start.enter("while its checkout was being prepared")
                except Left:
                    os.close(descriptor)
                    raise
                if commit: say(f"slot {index}: {nearness(distances[index], checkout)}")
                return index, descriptor
            os.close(descriptor)
            if slot is not None:
                repository = base.parents[1] / "repositories" / f"{directory}.git"
                raise Refusal(f"checkout slot {slot} of {directory}, {checkout}, has changes a run left:\n{left}\n",
                              f"inspect and remove them, with `git --git-dir {repository} worktree remove --force "
                              f"{checkout}`")
            changed += 1
            passed.append(changed_files(left))
            if index not in reported_changes:
                say(f"passing over {checkout}, which a run left with changes:\n{left}")
                reported_changes.add(index)
        if changed == count:
            repository = base.parents[1] / "repositories" / f"{directory}.git"
            raise Refusal(f"every checkout under {base} has changes a run left",
                          f"inspect and remove them, each with `git --git-dir {repository} worktree remove --force PATH`")
        if held and _stop.is_set(): break
        slot_name = f"checkout slot {slot} of {directory}"
        # A slot a run left changed is no busy one, so the line says so and names its files (vocaro/queuekeeper#44).
        busy = f"{slot_name} is in use{holding(base, slot)}" if slot is not None else \
            unusable(count, directory, count - changed, passed) if passed else f"every checkout of {directory} is in use"
        if kept:
            busy = (f"{slot_name} is kept for an earlier whole-host lane" if slot is not None else
                    f"{kept} checkout{'s' if kept != 1 else ''} of {directory} kept for earlier whole-host lanes; "
                    "no other usable checkout is free")
        if held:
            busy = f"the heavy-work queue's coordination lock stayed held, so no checkout of {directory} could be claimed"
        if not wait:
            raise Refusal(busy, busy=True)
        waited = int(time.monotonic() - started)
        if time.monotonic() - started >= timeout:
            raise Refusal(f"no checkout of {directory} came free in {timeout}s{': ' + busy if passed or kept or held else ''}"
                          if slot is None else
                          f"{slot_name} did not come free in {timeout:g}s{': ' + busy if kept or held else holding(base, slot)}", busy=True)
        if reported is None or waited - reported >= REPORT_SECONDS:
            say(f"waiting ({waited}s): {busy}")
            reported = waited
        _start.left.wait(1)
    return None


def local_url(url):
    """Whether a Git remote URL names files on its own Mac, as a path or file:// does, and so names
    another checkout, or nothing, on another Mac. Git reads a URL with no scheme as a path unless a
    colon comes before any slash, as in scp's host:path."""
    if "://" in url: return url.lower().startswith("file://")
    return ":" not in url.split("/", 1)[0]


def pins_root(home=None):
    """Where this Mac keeps its pinned checkouts: PINS under home when given, else where PINS_DIRECTORY names, else
    PINS under the account's home."""
    if home is not None: return Path(home) / PINS
    return Path(os.environ[PINS_DIRECTORY]) if os.environ.get(PINS_DIRECTORY) else Path.home() / PINS


def pin_head(checkout):
    """The commit a pinned checkout is at, or None when it is none: a detached worktree's HEAD, read from its
    private Git directory without running Git, as every qk command under a pinned run reads it (pins.verify)."""
    try:
        line = (Path(checkout) / ".git").read_text().strip()
        if not line.startswith("gitdir:"): return None
        return (Path(checkout) / line[len("gitdir:"):].strip() / "HEAD").read_text().strip()
    except OSError:
        return None


def pin_git(clone, *arguments, environment=None, timeout=120):
    """Git in clone, a Mac's own checkout of a folder a project's plugins load from: its output, stripped. It
    never prompts, and a failure or a timeout is a RuntimeError saying git's own words."""
    variables = {key: value for key, value in (os.environ if environment is None else environment).items()
                 if key not in GIT_LOCATION}
    variables.update(GIT_TERMINAL_PROMPT="0",
                     GIT_SSH_COMMAND=variables.get("GIT_SSH_COMMAND") or "ssh -o BatchMode=yes -o ConnectTimeout=10")
    try:
        done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(clone), *arguments],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, env=variables, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"`git {' '.join(arguments)}` in {clone} did not end within {timeout}s")
    if done.returncode:
        said = " ".join((done.stderr or done.stdout).split())
        raise RuntimeError(f"`git {' '.join(arguments)}` in {clone} failed: {said or f'exit {done.returncode}'}")
    return done.stdout.strip()


def pin_path(name, commit, home=None):
    """Where the checkout of name at commit is: NAME/COMMIT/NAME under pins_root. It ends in the folder's own name,
    since tools name a folder by its last component: SwiftPM calls a local package by it, and Xcode then sought
    example-tools's products under a commit's name and found none."""
    return pins_root(home) / name / commit / name


class PinFetchUnavailable(RuntimeError):
    """Git could not fetch the exact pin without a definitive rejection of that object."""


def pinned_checkout(clone, name, commit, home=None, fetch=True, environment=None):
    """The one checkout of name at commit that every run on this Mac pinned to it loads from, made when it is not
    there yet: ~/Development/queuekeeper-pins/NAME/COMMIT/NAME (pin_path), a detached worktree of clone, this Mac's
    own checkout of name, with its files read-only. Nothing is sent: a commit the clone lacks is fetched
    from its origin, all of it first and then the commit by name, when fetch allows.

    A run loads from it while others make, use and prune checkouts of other commits beside it, and nothing ever
    moves it to another commit, so what a lane loads cannot change under it. The file beside it, COMMIT.ready, says
    it is whole: it is written last, under the folder's lock, so no run reads a checkout another is still making, and
    its time is each use's, by which an unused one is pruned (stale_pins). One left half-made is made again.
    A RuntimeError or OSError says why it could not be made."""
    folder = pins_root(home) / name
    checkout, ready = pin_path(name, commit, home), folder / f"{commit}{PIN_READY}"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ready.is_file() and pin_head(checkout) == commit:
            with contextlib.suppress(OSError): os.utime(ready)
            return checkout
        with contextlib.suppress(OSError): ready.unlink()

        def has():
            found = subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"],
                                   stdin=subprocess.DEVNULL, capture_output=True)
            return found.returncode == 0
        if not has() and fetch:
            # Everything its origin's branches hold first, which most often brings the commit; then the commit by
            # name, for one that only another ref there holds.
            try:
                with contextlib.suppress(RuntimeError):
                    pin_git(clone, "fetch", "--no-tags", "--quiet", "origin", environment=environment,
                            timeout=UPDATE_FETCH_SECONDS)
                if not has():
                    pin_git(clone, "fetch", "--no-tags", "--quiet", "origin", commit, environment=environment,
                            timeout=UPDATE_FETCH_SECONDS)
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                # Only upload-pack's reply about this object proves the origin rejected the revision.
                if str(error).endswith(f"upload-pack: not our ref {commit}"): raise
                raise PinFetchUnavailable(str(error)) from error
        if not has(): raise RuntimeError(f"{clone} does not hold {commit}")
        # Whatever is in the commit's folder goes: one left half-made, or a checkout of another layout.
        if checkout.parent.is_symlink(): checkout.parent.unlink()
        elif checkout.parent.exists():
            subprocess.run(["git", "-C", str(clone), "worktree", "remove", "--force", "--force", str(checkout)],
                           stdin=subprocess.DEVNULL, capture_output=True)
            shutil.rmtree(checkout.parent, ignore_errors=True)
        checkout.parent.mkdir()
        pin_git(clone, "worktree", "prune")
        pin_git(clone, "worktree", "add", "--detach", "--quiet", str(checkout), commit)
        if pin_head(checkout) != commit: raise RuntimeError(f"{checkout} is not at {commit}")
        for directory, _folders, files in os.walk(checkout):
            for file in files:
                path = Path(directory) / file
                with contextlib.suppress(OSError):
                    if not path.is_symlink(): path.chmod(path.stat().st_mode & ~0o222)
        ready.write_text(f"{clone}\n")
    return checkout


def stale_pins(home=None, days=PIN_DAYS, now=None):
    """The pinned checkouts no run has used for days, as (checkout, its ready file, this Mac's checkout it is a
    worktree of, or None when its ready file does not say): what `qk disk` lists and remove_pin reclaims. One with no ready
    file, left half-made, counts from its own time. A ready file with no commit's folder beside it, which a folder
    removed by hand or by another tool leaves (vocaro/queuekeeper#360), is listed too, however recent: pinned_checkout
    writes one only last, under the folder's lock, beside a whole checkout, so no run can be making it."""
    now, found = time.time() if now is None else now, []
    for held in sorted(pins_root(home).glob("*/*")):
        if held.name.endswith(PIN_READY) and not held.is_symlink() and held.is_file():
            commit = held.parent / held.name[:-len(PIN_READY)]
            if not commit.exists() and not commit.is_symlink():
                try: clone = Path(held.read_text().strip())
                except OSError: clone = None
                found.append((commit / held.parent.name, held, clone))
            continue
        if not held.is_dir() or held.is_symlink(): continue
        checkout, ready = held / held.parent.name, held.with_name(f"{held.name}{PIN_READY}")
        try: used = (ready if ready.is_file() else held).stat().st_mtime
        except OSError: continue
        if now - used < days * 24 * 60 * 60: continue
        try: clone = Path(ready.read_text().strip())
        except OSError: clone = None
        found.append((checkout, ready, clone))
    return found


def remove_pin(checkout, ready, clone, days=PIN_DAYS, now=None):
    """Remove one pinned checkout stale_pins found, under its folder's lock, unless a run has used it since: its ready
    file, or its folder when it has none, is newer than days. A ready file with no commit's folder beside it is
    deleted alone; and when a run made that commit's checkout after stale_pins looked, it is in use and stays.
    Returns whether it removed anything."""
    with (checkout.parent.parent / "lock").open("a") as lock, contextlib.ExitStack() as leases:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held = checkout.parent
        if not held.exists() and not held.is_symlink():
            with contextlib.suppress(OSError): ready.unlink()
            return True
        # The installed command and Python registration both need a validated bootstrap even after a long idle spell.
        for name in ("current", "installed"):
            current = checkout.parent.parent / name
            with contextlib.suppress(OSError, RuntimeError):
                if current.is_symlink() and current.resolve() == checkout.resolve(): return False
        now = time.time() if now is None else now
        try: used = (ready if ready.is_file() else held).stat().st_mtime
        except OSError: used = None
        if used is not None and now - used < days * 24 * 60 * 60: return False
        if ready.is_file():
            # A plain Python import has no command-line or working-directory reference to the
            # pin. Its user-site bootstrap keeps this shared lock until the interpreter exits.
            try:
                lease = leases.enter_context(ready.open("rb"))
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if now - os.fstat(lease.fileno()).st_mtime < days * 24 * 60 * 60: return False
            except OSError:
                return False
        with contextlib.suppress(OSError): ready.unlink()
        if clone is not None and clone.is_dir():
            subprocess.run(["git", "-C", str(clone), "worktree", "remove", "--force", "--force", str(checkout)],
                           stdin=subprocess.DEVNULL, capture_output=True)
        shutil.rmtree(checkout.parent, ignore_errors=True)
        if clone is not None and clone.is_dir():
            subprocess.run(["git", "-C", str(clone), "worktree", "prune"], stdin=subprocess.DEVNULL, capture_output=True)
    return True


def place_siblings(slot, siblings, environment=None, home=None):
    """Put beside a dispatched checkout, in its slot, the folders its project's plugins load from, each at the
    commit the sending Mac pinned for the run ({"name", "commit"}; pins.dispatched): a link to this Mac's one
    checkout of that folder at that commit (pinned_checkout), made from this Mac's configured shared checkout, which is
    not sent. It is no longer a link to that folder itself, which every connection fast-forwards and which a landing
    mid-run therefore changed under a lane's later commands. Whatever an earlier layout
    left under the name goes first.

    A folder sent with no commit, which the sending Mac could not pin, is a link to this Mac's own
    shared checkout as it stands, and is in no pin set.

    Returns the run's pin set here, for QUEUEKEEPER_SIBLINGS: {NAME: {"commit", "root"}}, with the "variable" the
    sending Mac names for a folder that code finds by one. A folder this Mac has no
    checkout of, or a commit it holds none of and cannot fetch, is said and given an "error" in place of a checkout,
    and qk then ends before any lane as Queuekeeper that could not start, saying it (pins.verify)."""
    pins = {}
    for sibling in siblings:
        name, commit = sibling["name"], sibling.get("commit")
        clone, link = checkout_directory(home) / name, Path(slot) / name
        if commit is None:
            # A folder the sending Mac had no commit to pin, as one that is no Git checkout there: this Mac's own,
            # as it stands.
            if not clone.is_dir():
                say(f"this Mac has no {clone} for the project's plugin to load from")
                continue
            if not (link.is_symlink() and link.resolve() == clone.resolve()):
                if link.is_symlink(): link.unlink()
                elif link.exists(): shutil.rmtree(link)
                link.symlink_to(clone, target_is_directory=True)
                say(f"{link} is this Mac's {clone}, as it stands: the sending Mac pinned no commit of it")
            continue
        try:
            if not clone.is_dir():
                raise RuntimeError(f"this Mac has no {clone}, its own checkout, to take it from")
            checkout = pinned_checkout(clone, name, commit, home=home, environment=environment)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            say(f"no checkout of {name} at {commit[:12]} for the project's plugin to load from: {error}")
            pins[name] = {"commit": commit, "root": str(pin_path(name, commit, home)), "error": str(error)}
            continue
        if not (link.is_symlink() and link.resolve() == checkout.resolve()):
            if link.is_symlink(): link.unlink()
            elif link.exists(): shutil.rmtree(link)
            link.symlink_to(checkout, target_is_directory=True)
            say(f"{link} is {name} at {commit[:12]}, {checkout}")
        pins[name] = {"commit": commit, "root": str(checkout),
                      **({"variable": sibling["variable"]} if sibling.get("variable") else {})}
    return pins


def missing_siblings(names, home=None):
    """Those of names, the folders a project's plugins load from (config.sibling_folders), that this Mac has no
    shared checkout of for place_siblings to take a pinned checkout from, which `qk doctor` asks before any dispatch finds it
    (vocaro/queuekeeper#117). It only looks: nothing is fetched or created."""
    home = Path.home() if home is None else Path(home)
    return [name for name in names if not (checkout_directory(home) / name).is_dir()]


def bare_siblings(names, home=None):
    """Those of names that this Mac has a shared folder for that holds no `.git`, so no checkout: what
    remains when evidence moved to a Mac made the folder before any clone did (vocaro/queuekeeper#461). Pinning
    such a folder fails as git's "not a git repository". It only looks."""
    home = Path.home() if home is None else Path(home)
    return [name for name in names if (checkout_directory(home) / name).is_dir()
            and not (checkout_directory(home) / name / ".git").exists()]


def bare_folder_advice(folder, origin=None):
    """How to make folder, which exists but holds no `.git`, a checkout of origin and keep what it holds. queuekeeper
    runs none of it: a `git clone` refuses a folder that is not empty and `git clean -x` would delete the moved
    evidence the folder holds (vocaro/queuekeeper#461)."""
    url = origin or "ORIGIN_URL"
    return (f"{folder} exists but holds no .git, so it is no checkout, though it may hold moved evidence to keep. "
            "`git clone` refuses a folder that is not empty and `git clean -x` would delete that evidence. "
            f"To make it a checkout and keep its contents, run in it: git init -b main; git remote add origin {url}; "
            "git fetch origin; git checkout main (add -f only if git names files it would overwrite and the "
            "folder's copies are not wanted); git remote set-head origin -a")


def origin_key(url):
    """What an origin names, however it is spelled: its host and path, without scheme, account or `.git`."""
    rest = re.sub(r"^[a-z+]+://", "", url.strip(), flags=re.IGNORECASE).rstrip("/").removesuffix(".git")
    host, separator, path = re.sub(r"^[^/@]*@", "", rest).partition("/")
    if "://" not in url and ":" in host:  # scp's host:path
        host, _, first = host.partition(":")
        path = first + separator + path
    return host.lower(), path.strip("/")


def set_origin(repository, commit, origin):
    """Give repository, which every checkout of a folder's name here shares, the origin of the project commit is of.

    Projects whose folders have one name share a repository, so an origin is replaced only by another of its own
    project, as when it moved or a fork is sent, and that is said. ORIGIN_PROJECT tells which project it is of by
    history; a repository an earlier toolkit gave its origin has no such ref, and is judged by its checkouts.
    Another project's work is refused, also when it has no origin to give: it would fetch the wrong project."""
    # Different checkout slots can place the repository at once. Hold the shared lock only for its config.
    with (repository / "eng-origin.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        at = ["git", "--git-dir", str(repository)]
        held = output([*at, "config", "--get", "remote.origin.url"])
        if not held and not origin: return
        known = output([*at, "rev-parse", "--verify", "--quiet", f"{ORIGIN_PROJECT}^{{commit}}"])
        if held and not (origin and origin_key(held) == origin_key(origin)):
            blocks = [dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
                      for block in git(*at[1:], "worktree", "list", "--porcelain").split("\n\n")]
            trees = [(block["HEAD"], block["worktree"]) for block in blocks
                     if "HEAD" in block and "prunable" not in block]
            shares = lambda other: bool(output([*at, "merge-base", other, commit]))
            if not all(map(shares, [known] if known else [head for head, _ in trees])):
                # Named, so that a reader can tell a project in use from one that was renamed or is gone.
                theirs = ", ".join(f"{path} at {head[:12]}" for head, path in trees if not shares(head))
                raise OtherProject(
                    f"{repository} there belongs to another project of the same folder name, whose origin is "
                    f"{held}, " + (f"not {origin}" if origin else "and this one has no origin another Mac can fetch from")
                    + (f"; its checkouts there: {theirs}" if theirs else "; none of its checkouts is left there"),
                    "run it on the Mac you are on with `qk admit --here -- COMMAND` or `qk run --here LANE`, or send it "
                    "from a checkout whose folder has another name")
            if origin: say(f"the origin of {repository} is now {origin}, in place of {held}")
        if not origin: return
        if held != origin: git(*at[1:], "config", "remote.origin.url", origin)
        if not known:
            first = git(*at[1:], "rev-list", "--first-parent", "--max-parents=0", commit)
            git(*at[1:], "update-ref", ORIGIN_PROJECT, first)


def place(repository, checkout, commit, ref, origin=None):
    """Check commit out, detached, in a persistent worktree whose ignored inputs and builds stay.

    The origin is the sending checkout's: a policy refresh, or the command itself, may fetch from it. Every
    checkout of the repository shares it (set_origin), so one naming a path on the sending Mac is refused before it
    is written: here it names another checkout, or nothing, and every run's refresh would fail."""
    if origin and local_url(origin):
        raise Refusal(f"the sending checkout's origin is {origin}, a path on the sending Mac, from which no checkout here "
                      "can fetch the policy",
                      "set the sending checkout's origin to https://github.com/vocaro/queuekeeper.git and "
                      "send the work again")
    try: set_origin(repository, commit, origin)
    except OtherProject:
        # Nothing will check the commit out, so it is not kept.
        output(["git", "--git-dir", str(repository), "update-ref", "-d", ref])
        raise
    if checkout.exists():
        git("checkout", "--detach", "--quiet", commit, cwd=checkout, env=checkout_environment(os.environ))
    else:
        git("--git-dir", str(repository), "worktree", "prune")
        git("--git-dir", str(repository), "worktree", "add", "--detach", "--quiet", str(checkout), commit,
            env=checkout_environment(os.environ))
    if git("rev-parse", "HEAD", cwd=checkout) != commit:
        raise RuntimeError(f"{checkout} is not at {commit}")
    # The detached worktree keeps the commit reachable; the pushed ref only carried it here. The
    # checkouts' commits are named instead, for the next push (advertise).
    subprocess.run(["git", "--git-dir", str(repository), "update-ref", "-d", ref], capture_output=True)
    advertised = advertise(repository)
    if "error" in advertised: say(f"could not name what the checkouts of {repository} hold: {advertised['error']}")


def credentials(environment, path):
    """Give the run's git another Mac's credential file and no other helper.

    SwiftPM clones private dependencies with git, and an SSH session cannot unlock the keychain
    that osxkeychain, Xcode's git default, reads. The variables reach only this run, so the
    owner's own git configuration on another Mac is unchanged. A file that other accounts can read, as an editor leaves
    it, is closed to them."""
    try:
        if Path(path).stat().st_mode & 0o077: os.chmod(path, 0o600)
    except OSError: pass  # git says why it cannot read it
    count = int(environment.get("GIT_CONFIG_COUNT", "0"))
    for offset, value in enumerate(["", f"store --file={shlex.quote(str(path))}"]):
        environment[f"GIT_CONFIG_KEY_{count + offset}"] = "credential.helper"
        environment[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    environment["GIT_CONFIG_COUNT"] = str(count + 2)


# What a hook or the sending side may export for its own repository, which must not aim git at another.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_COMMON_DIR", "GIT_PREFIX")


def update_toolkit(request, home=None, seconds=UPDATE_SECONDS, listed=listing):
    """Fast-forward this Mac's own toolkit checkout, request["path"] under the home, to its origin's main
    (historical issue 203), and return what became of it.

    Work dispatched here runs from the dispatched toolkit checkouts under ROOT, at the commit sent, and never
    from this one; but whatever runs `queuekeeper` straight from it, such as a recovery recoverable_line names, runs
    its code, which nothing else here updates (owner's decision, 2026-11-05: "it should be auto-updated by
    the queuekeeper scripts"). It is fast-forwarded, without hooks, only as this Mac's shared checkout follows a
    landing (merge_queue's follow, historical issue 104): when it is on main, has no changed or untracked
    path, holds no commit origin/main lacks, is behind, and no process of this account runs from it (its
    working directory or an argument lies in it; running_from). Otherwise it is left as it is, with the
    reason, which is its owner's to decide: state "release" (detached at a release tag, named by "tag", where an
    install from a release keeps it, or a release a package manager installed), "missing", "left" (another branch, a detached HEAD,
    changes, commits origin/main lacks, a process running from it) or "failed" (a fetch, listing or merge
    that failed or timed out).

    With request["want"], a commit the sending Mac's origin/main names, a checkout that holds it already is
    "current" without a fetch, so most connections cost a few git reads. Every step shares one deadline,
    seconds, the fetch at most UPDATE_FETCH_SECONDS of it, the process listing at least
    UPDATE_LISTING_SECONDS past it, and git can never prompt. While another
    connection updates the checkout, this one leaves it to that one ("busy"). Nothing here raises for the
    checkout's sake: whatever went wrong is the answer's reason."""
    home = Path.home() if home is None else Path(home)
    path = Path(request.get("path", TOOLKIT_CHECKOUT))
    checkout = checkout_directory(home).joinpath(*path.parts[1:]) if path.parts and path.parts[0] == "Development" else home / path
    found = {"checkout": str(checkout), "path": str(checkout) if os.environ.get(CHECKOUTS_VARIABLE) else str(path)}
    deadline = time.monotonic() + seconds
    environment = {key: value for key, value in os.environ.items() if key not in GIT_LOCATION}
    environment.update(GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND=environment.get("GIT_SSH_COMMAND") or
                       "ssh -o BatchMode=yes -o ConnectTimeout=10")
    root = home / request.get("root", FARM_ROOT)
    if (root / "git-credentials").is_file(): credentials(environment, root / "git-credentials")

    def run(*arguments, limit=None):
        """Git's output, stripped, and None; or None and why it failed."""
        name = next((word for word in arguments if not word.startswith("-") and "=" not in word), "")
        left = deadline - time.monotonic()
        allowed = min(left, limit) if limit else left
        if allowed <= 0: return None, f"`git {name}` had no time left of the update's {seconds}s"
        try:
            # In a session of its own, so that a timeout stops what git started too, such as a fetch's
            # git-remote-https or ssh, which would otherwise hold its output open past the deadline.
            child = subprocess.Popen(["git", "-C", str(checkout), *arguments], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
                                     start_new_session=True)
        except OSError as error:
            return None, f"`git {name}` could not run: {error}"
        try:
            stdout, stderr = child.communicate(timeout=allowed)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError): os.killpg(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired): child.communicate(timeout=DRAIN_SECONDS)
            return None, f"`git {name}` did not finish in {round(allowed)}s"
        if child.returncode:
            return None, f"`git {' '.join(arguments)}` exited {child.returncode}: " + \
                ((stderr.strip().splitlines() or stdout.strip().splitlines() or ["no output"])[-1])
        return stdout.strip(), None

    def ended(state, reason=None, **more):
        found.update(state=state, **({"reason": reason} if reason else {}), **more)
        return found

    if not (checkout / ".git").exists():
        # A package manager's release, linked here or used by an account of this Mac, is its owner's to update.
        if (checkout / INSTALLED_MARKER).is_file() or not checkout.exists() and installed_store(home).is_dir():
            return ended("release")
        shown = found['path'] if os.path.isabs(found['path']) else f"~/{found['path']}"
        if checkout.is_dir():
            return ended("missing", f"there is no git checkout at {shown}: " + bare_folder_advice(shown))
        return ended("missing", f"there is no git checkout at {shown}")
    try:
        root.mkdir(parents=True, exist_ok=True)
        lock = open(root / UPDATE_LOCK, "a")
    except OSError as error:
        return ended("failed", f"its lock in {root} could not be opened: {error}")
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return ended("busy", "another connection is updating it now")
        head, why = run("rev-parse", "--verify", "HEAD^{commit}")
        if head is None: return ended("failed", why)
        found["head"] = head
        branch, _ = run("symbolic-ref", "--quiet", "--short", "HEAD")
        if branch is None:
            # A Mac installed from a release checks out its tag (vocaro/queuekeeper#351): that is where it belongs,
            # and the owner moves it to the next release. The pattern is git_state.RELEASE_TAG's, which this file,
            # run on its own on another Mac, cannot import.
            tags, _ = run("tag", "--points-at", "HEAD")
            releases = [tag for tag in (tags or "").split() if re.fullmatch(r"v\d+\.\d+\.\d+", tag)]
            if releases:
                return ended("release", tag=max(releases, key=lambda tag: tuple(map(int, tag[1:].split(".")))))
            return ended("left", f"its HEAD is detached at {head[:12]}, not on main")
        if branch != "main": return ended("left", f"it is on branch {branch}, not main", branch=branch)
        # Staged or not, against HEAD, and untracked files that no .gitignore names: clean, as this Mac's
        # shared checkout must be to follow a landing (merge_queue's follow, historical issue 104).
        changed, why = run("diff", "--name-only", "HEAD")
        untracked, why_untracked = run("ls-files", "--others", "--exclude-standard")
        if changed is None or untracked is None: return ended("failed", why or why_untracked)
        files = [*changed.splitlines(), *untracked.splitlines()]
        if files:
            shown = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            return ended("left", f"it has {len(files)} changed or untracked path{'s' * (len(files) != 1)}: {shown}")
        want = request.get("want")
        if want and run("merge-base", "--is-ancestor", want, "HEAD")[0] is not None:
            return ended("current", fetched=False)
        # Forced and not quiet: origin/main here is only a remote-tracking ref, which a force-push to main leaves
        # diverged, and git rejects that update without the plus. --quiet then hides the rejection, leaving exit 1 and
        # no words (vocaro/queuekeeper#527), so what git says is kept.
        _, why = run("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main",
                     limit=UPDATE_FETCH_SECONDS)
        if why: return ended("failed", f"fetching origin's main failed, so it stays at {head[:12]}: {why}")
        upstream, why = run("rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        if upstream is None: return ended("failed", why)
        behind, why = run("rev-list", "--count", f"HEAD..{upstream}")
        ahead, why_ahead = run("rev-list", "--count", f"{upstream}..HEAD")
        if behind is None or ahead is None: return ended("failed", why or why_ahead)
        behind, ahead = int(behind), int(ahead)
        found.update(upstream=upstream, behind=behind, ahead=ahead, fetched=True)
        if ahead:
            return ended("left", f"it has {ahead} commit{'s' * (ahead != 1)} that origin/main lacks"
                                 + (f" and lacks {behind} of origin/main's, so the two have diverged" if behind else ""))
        if not behind: return ended("current")
        # A run from it, such as a recovery, keeps the modules it loaded and reads others as it goes, so a
        # move under it could mix two toolkits. What runs in a session's worktree inside it, or in Git's own
        # directory, does not run from its tree.
        listed_worktrees, why = run("worktree", "list", "--porcelain")
        if listed_worktrees is None: return ended("failed", why)
        apart = [line[len("worktree "):] for line in listed_worktrees.splitlines()[1:] if line.startswith("worktree ")]
        apart.append(str(checkout / ".git"))
        users, why = running_from(checkout, listing_budget(deadline), listed, apart)
        if users is None: return ended("failed", f"{why}, so what runs from it is unknown")
        if users:
            more = f"; and {len(users) - 3} more" if len(users) > 3 else ""
            return ended("left", f"a process runs from it: {'; '.join(users[:3])}{more}")
        _, why = run("-c", "core.hooksPath=/dev/null", "merge", "--ff-only", "--quiet", upstream)
        if why: return ended("failed", f"the fast-forward to {upstream[:12]} failed: {why}")
        return ended("updated", to=upstream)


def listing_budget(deadline, now=None):
    """Seconds update_toolkit's process listing has: what is left before deadline, a time.monotonic() value, and
    never under UPDATE_LISTING_SECONDS."""
    return max(UPDATE_LISTING_SECONDS, deadline - (time.monotonic() if now is None else now))


def running_from(checkout, seconds, listed=listing, apart=()):
    """What of this account, other than this process and its ancestors, may run code from checkout's own tree, as
    lines naming each process: its working directory, as lsof lists it, or an argument is below checkout, not at
    checkout itself and not below any of apart, where an argument relative to its working directory counts when
    it names a file there, or a folder by a path with a slash. This is disk.runners' rule, which this file cannot
    import, without open files. ps and lsof each have at most seconds. Returned with
    None, or with why there are none: ps that did not finish or could not run, or that listed no processes."""
    output = listed(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="], timeout=seconds)
    if output is None: return None, f"ps did not finish within {seconds:.0f} s, or could not run"
    table = process_table(output)
    if not table: return None, "ps listed no processes"
    uid = os.getuid()
    directories = working_directories(listed(["lsof", "-nPw", "-a", "-u", str(uid), "-d", "cwd", "-Fpn"],
                                             timeout=seconds))
    top, others = forms(checkout), [form for path in apart for form in forms(path)]
    inside = lambda value, prefixes: any((value.rstrip("/") + "/").startswith(prefix) for prefix in prefixes)
    below = lambda value: bool(value) and (value.rstrip("/") + "/") not in top and inside(value, top) \
        and not inside(value, others)
    mine, found = set(lineage(table, os.getpid())), []
    for pid, row in sorted(table.items()):
        if pid in mine or row["uid"] != uid: continue
        where = directories.get(pid)
        uses = [(where, "working in")]
        for token in row["args"].split():
            if token.startswith("/"): uses.append((token, "naming"))
            elif token and not token.startswith("-") and where and inside(where, top):
                named = os.path.join(where, token)
                if os.path.isfile(named) or ("/" in token and os.path.exists(named)): uses.append((named, "naming"))
        hit = next(((how, value) for value, how in uses if below(value)), None)
        if hit: found.append(f"PID {pid}, {hit[0]} {hit[1]}: {row['args']}")
    return found, None


# The status with which the device setup command says that the record itself refuses (Devices.remote_setup).
SETUP_REFUSED = 2


# The oldest Python that Queuekeeper's own commands run under (scripts/qk, merge_queue.SUPPORTED_PYTHON). The host
# program is plain text that whichever `python3` the login shell finds runs with `-c`, and runs under Python 3.9
# too, but what it starts from the toolkit needs more, such as tomllib (vocaro/queuekeeper#534).
SUPPORTED_PYTHON = (3, 14)
# Where a Homebrew python3 is when a login shell's PATH does not reach it.
PYTHON_FALLBACKS = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")
SUPPORTED_PYTHONS = {}


def python_runs(path):
    """Whether the Python at path is a supported one; False when it is older or does not run within 30 s."""
    try:
        done = subprocess.run([path, "-c", f"import sys; sys.exit(sys.version_info < {SUPPORTED_PYTHON})"],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError): return False
    return done.returncode == 0


def supported_python():
    """(path, note): the interpreter that this Mac's own Queuekeeper commands run under. When this process runs under
    a supported Python, it is that one, sys.executable. Otherwise a login shell's PATH found an older one first, as
    Xcode's 3.9.6, which lacks tomllib (vocaro/queuekeeper#534), so it is the first later `python3` on the PATH or in
    Homebrew's folders that is supported; path is None, with note saying what was found, when there is none."""
    if sys.version_info >= SUPPORTED_PYTHON: return sys.executable, None
    if "found" not in SUPPORTED_PYTHONS:
        seen, found = {os.path.realpath(sys.executable or "")}, None
        for folder in [*os.environ.get("PATH", "").split(os.pathsep), *(os.path.dirname(path) for path in PYTHON_FALLBACKS)]:
            other = os.path.join(folder, "python3")
            if not folder or os.path.realpath(other) in seen or not os.access(other, os.X_OK): continue
            seen.add(os.path.realpath(other))
            if python_runs(other):
                found = other
                break
        SUPPORTED_PYTHONS["found"] = found
    found = SUPPORTED_PYTHONS["found"]
    if found: return found, None
    return None, (f"{sys.executable} is Python {sys.version.split()[0]}, which started this program, and no later "
                  f"python3 on its PATH or in Homebrew's folders is Python {'.'.join(map(str, SUPPORTED_PYTHON))} or newer")


def missing_module(command, sources):
    """The module a `-m MODULE` command names when none of sources holds it, or None."""
    if len(command) < 2 or command[0] != "-m": return None
    parts = command[1].split(".")
    for source in sources:
        base = Path(source).joinpath(*parts)
        if base.with_name(base.name + ".py").is_file() or (base / "__main__.py").is_file(): return None
    return command[1]


def defer_devices(kit, mac, command=(), toolkit=None):
    """Make this Mac's device record defer physical devices to mac's, the keeper's: the sending Mac's unless its farm
    names another (remote.device_keeping), which sends no setup to the keeper itself.

    A paired iPhone or iPad is reachable from the Macs, so it is reserved in one record only;
    this one then refuses to reserve it. A record that defers them to another Mac, or holds one,
    is a configuration problem for the owner, so the work does not start.

    The command is the sending Mac's, and runs in the toolkit it sent (toolkit, the plan's), another version
    when a checkout that is behind sends origin/main (remote.followed). A toolkit without the command's module,
    or a command that fails otherwise than by the record's refusal, is no finding about the record, and the
    refusal says so: a sender one landing before the plugins left the core ran `-m queuekeeper.apple.devices`
    in a toolkit that held queuekeeper_apple.devices, and its refusal sent the owner to a record that nothing
    had read (vocaro/queuekeeper#155)."""
    if not command: return
    manifest = kit / "queuekeeper-workspace.json"
    sources = [kit / "src/python"]
    if manifest.is_file():
        sources.extend(kit / item["source"] for item in json.loads(manifest.read_text()).values())
    absent = missing_module(command, sources)
    if absent:
        sent = f" at {toolkit['commit'][:12]}" if toolkit else ""
        if toolkit and toolkit.get("checkoutHead"):
            sent += f", origin/main's, from a checkout at {toolkit['checkoutHead'][:12]}"
        raise Refusal(f"the toolkit sent{sent} has no module {absent}, which the sending Mac's device setup runs "
                      f"(`{shlex.join(['python3', *command])}`): the sending Mac's Queuekeeper and the toolkit it sent are different versions, "
                      "and no device record was read or changed",
                      "bring the sending Mac's Queuekeeper checkout to the toolkit it sends, which it follows once "
                      "nothing runs from it, and send the work again")
    python, why = supported_python()
    if python is None:
        raise Refusal(f"its device setup was not started: {why}, and the setup needs one (tomllib), so no device "
                      "record was read or changed",
                      "a retry cannot help until that Mac's login shell finds a supported python3, which "
                      "`qk remote check` tests and `qk remote setup` arranges there")
    spelled = shlex.join([python, *command])
    try:
        deferred = subprocess.run([python, *command], capture_output=True,
                                  text=True, env=bytecode_aside({**os.environ, "PYTHONPATH": os.pathsep.join(map(str, sources))}),
                                  timeout=60)
    except subprocess.TimeoutExpired:
        deferred, timed_out = subprocess.CompletedProcess([], 1, "", "it did not finish in 60s"), True
    else: timed_out = False
    if deferred.returncode:
        problem = deferred.stderr.strip().splitlines()[-1:] or [f"exit {deferred.returncode}"]
        if deferred.returncode != SETUP_REFUSED:
            raise Refusal(f"its device setup (`{spelled}`) failed with status {deferred.returncode}, which is not "
                          f"its device record's refusal: {problem[0]}",
                          "repair what that error names in the toolkit sent or on another Mac; nothing here says "
                          "that its device record is misconfigured. "
                          + ("A retry can help: the setup was too slow, as a busy Mac is." if timed_out else
                             f"A retry runs the same {python} on the same toolkit, so it helps only if the Mac's "
                             "load or environment has changed since"))
        raise Refusal(f"its device record cannot defer physical devices to {mac}: {problem[0]}",
                      "decide which Mac's record holds physical devices and resolve that in another Mac's record")
    if deferred.stdout.strip(): say(deferred.stdout.strip())


def relay(stream, kind=b"O"):
    """Send each line of stream, a command's output, until its end, then close it. Only this thread reads it, so only
    it closes it: a process that outlives the command may hold the pipe open past when step returns."""
    with stream:
        for line in iter(stream.readline, b""):
            emit(kind, line)


def follow(path, done):
    """Send the lane's log from its start as it grows. The lane creates it afresh."""
    stream, pending = None, b""
    try:
        while True:
            finished = done.is_set()
            if stream is None:
                try: stream = path.open("rb")
                except FileNotFoundError: pass
            if stream is not None:
                *lines, pending = (pending + stream.read()).split(b"\n")
                for line in lines: emit(b"L", line)
            if finished: break
            done.wait(0.2)
    finally:
        if stream is not None: stream.close()
    if pending: emit(b"L", pending)


MEMBER_DEVICE = re.compile(r"(?:iPhone|iPad)(?:-[A-Za-z0-9]+)*")
# The simulator pool and the project lane scripts report these stages. The rest of each
# line belongs in the returned member log, including any device identifier or paths.
MEMBER_STAGE_LINES = (
    ("Taking", re.compile(rb"Taking: a ([A-Za-z0-9-]+)(?: [(]| member\b)")),
    ("TOOK", re.compile(rb"TOOK ([A-Za-z0-9-]+) [(]")),
    ("Testing", re.compile(rb"Testing: ([A-Za-z0-9-]+), ")),
    ("Passed", re.compile(rb"Passed: ([A-Za-z0-9-]+), ")),
    ("Failed", re.compile(rb"Failed: ([A-Za-z0-9-]+)(?:, | [(])")),
    ("Unmeasured", re.compile(rb"Unmeasured: ([A-Za-z0-9-]+)(?:, | [(])")),
)
MEMBER_STAGES = frozenset(stage for stage, _pattern in MEMBER_STAGE_LINES)
MEMBER_LINE_LIMIT = 4096


def device_stage(line):
    """The stage and kind of device described by a recognized simulator log line."""
    for stage, pattern in MEMBER_STAGE_LINES:
        if (match := pattern.match(line)) is None: continue
        device = match[1].decode("ascii")
        if len(device) <= 80 and MEMBER_DEVICE.fullmatch(device): return stage, device
        break
    return None


def open_member_log(path):
    """Open an expected regular member file, without following a replacement symlink or blocking on a pipe."""
    if path.parent.is_symlink(): return None
    try: descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError: return None
    if stat.S_ISREG(os.fstat(descriptor).st_mode): return os.fdopen(descriptor, "rb")
    os.close(descriptor)
    return None


def follow_members(directory, paths, done):
    """Send only described device stages from member logs that this dispatch is already bringing back."""
    candidates = {path.stem: directory / path for entry in paths
                  if (path := Path(entry)).parent == Path("lanes") and path.suffix == ".log"}
    opened, overlong = {}, set()
    with contextlib.ExitStack() as stack:
        while True:
            finished = done.is_set()
            for name, path in candidates.items():
                stream = opened.get(name)
                if stream is None:
                    if (stream := open_member_log(path)) is None: continue
                    opened[name] = stack.enter_context(stream)
                # Bound work per pass so one noisy member cannot crowd out the rest.
                for _ in range(128):
                    offset = stream.tell()
                    line = stream.readline(MEMBER_LINE_LIMIT)
                    if not line.endswith(b"\n"):
                        if len(line) == MEMBER_LINE_LIMIT:
                            overlong.add(name)
                            continue
                        if line and not finished: stream.seek(offset)
                        break
                    if name in overlong:
                        overlong.discard(name)
                        continue
                    if (report := device_stage(line)) is not None:
                        stage, device = report
                        emit(b"M", json.dumps({"member": name, "stage": stage, "device": device}).encode())
            if finished: break
            done.wait(0.2)


def wait_state(path):
    """What the lane's wait record at path says, to send back, or None for no record or a wait whose process is gone.
    The record's fields are lane_wait's."""
    try: record = json.loads(path.read_text())
    except (OSError, ValueError): return None
    if not isinstance(record, dict): return None
    if record.get("kind"):
        try: os.kill(record.get("pid"), 0)
        except (OSError, OverflowError, TypeError): return None
    return {"kind": record.get("kind"), "reason": record.get("reason"), "stranded": record.get("stranded", False),
            "admitted": record.get("admitted") is True}


def timing_state(path):
    """The lane's live timing record beside its wait record at path (lane_timing.LIVE), to send back, or None."""
    try:
        data = Path(str(path) + ".timing").read_bytes()
        record = json.loads(data) if len(data) <= 65536 else None
    except (OSError, ValueError): return None
    return record if isinstance(record, dict) and (isinstance(record.get("words"), str)
                                                    or record.get("state") in ("baseline", "started")) else None


def progress_state(path):
    """A bounded snapshot of exact live reporter identities beside the lane's wait record."""
    records = []
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): return []
            data = stream.read(65537)
        if len(data) > 65536: return []
        source = json.loads(data)
        namespace = source.get("progressRun") if isinstance(source, dict) else None
        if not isinstance(namespace, str) or not re.fullmatch(r"[0-9a-f]{32}", namespace): return []
        for index, candidate in enumerate((Path(str(path) + ".progress") / namespace).iterdir()):
            if index >= 257 or len(records) >= 128: break
            if candidate.suffix != ".json" or candidate.is_symlink(): continue
            try:
                fd = os.open(candidate, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): continue
                    data = stream.read(65537)
                if len(data) > 65536: continue
                record = json.loads(data)
                when = record.get("observedAt")
                if record.get("phase") != "running" or not isinstance(when, (int, float)) or not 0 <= time.time() - when <= 15:
                    continue
                pid = record.get("reporter")
                if type(pid) is int and pid > 0: records.append(record)
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError): pass
    except (OSError, ValueError): pass
    if not records: return []
    try:
        found = subprocess.run(["ps", "-p", ",".join(map(str, sorted({r["reporter"] for r in records}))),
                                "-o", "pid=,lstart="], capture_output=True, text=True, timeout=1,
                               stdin=subprocess.DEVNULL)
        identities = {int(parts[0]): " ".join(parts[1:]) for line in found.stdout.splitlines()
                      if len(parts := line.split()) == 6 and parts[0].isdigit()}
        return [r for r in records if same_start(r.get("reporterStart"), identities.get(r["reporter"])) is not False]
    except (OSError, ValueError, subprocess.SubprocessError): return []


def relay_wait(path, done, work, timing_owner=None):
    """Send the lane's wait record back as it changes, as `W` frames, and that a wait whose process is gone is over
    (lane_wait.relayed). work is whether this step is the lane's own: that the provision lane before it was admitted
    says nothing of the lane, so it does not clear a wait that goes on across offers. Nor does the step's own end: a
    run that declined leaves its wait, whose process is gone by then, and the dispatcher's next state replaces it."""
    last, last_progress, last_work = None, [], None
    while True:
        finished = done.is_set()
        state = wait_state(path)
        if work:
            fresh_progress = [] if finished else progress_state(path)
            if fresh_progress or last_progress:
                state = {**(state or {}), "progress": fresh_progress}
            last_progress = fresh_progress
            timing = timing_state(path)
            if timing is not None:
                began = timing.pop("startedMonotonic", None)
                reporter = timing.pop("timingReporter", None)
                if timing.get("state") != "started":
                    state = {**(state or {}), "timing": timing}
                # Only the dispatched qk process can attest to its work. Old slot records, provision and nested
                # commands can share this path, and cannot establish its start.
                if not finished and timing_owner is not None and reporter == timing_owner[0] \
                        and type(began) in (float, int) and timing_owner[1] <= began <= (now := time.monotonic()):
                    elapsed = int(now - began) // WORK_OBSERVATION_SECONDS * WORK_OBSERVATION_SECONDS
                    state = {**(state or {}), "workObservation": {"lane": timing.get("lane"), "elapsedSeconds": elapsed}}
            live_work = state.get("workObservation") if state else None
            if last_work is not None and live_work is None:
                state = {**(state or {"timing": None}), "workObservation": None}
            last_work = live_work
        if state != last and not (finished and state is None):
            if state is None:
                if last is not None and last.get("kind"): emit(b"W", b"null")
                last = None
            elif state.get("kind") or work:
                emit(b"W", json.dumps(state).encode())
                last = state
        if finished: break
        done.wait(WAIT_POLL)


def send_back(directory, paths):
    """Send each of these files under directory that exists, whole: an `F` line naming it, then `D`
    lines of its bytes in base64, so that a file's every byte arrives and each line stays one frame.
    A path that ends in / sends every file under it, by its path under directory, links followed nowhere."""
    files = []
    for path in paths:
        if not path.endswith("/"):
            files.append(path)
            continue
        for parent, folders, names in os.walk(directory / path):
            folders.sort()
            files += [Path(parent, name).relative_to(directory).as_posix() for name in sorted(names)
                      if not Path(parent, name).is_symlink()]
    for path in files:
        try: stream = (directory / path).open("rb")
        except OSError: continue
        with stream:
            emit(b"F", json.dumps({"path": path}).encode())
            for chunk in iter(lambda: stream.read(FILE_CHUNK), b""):
                emit(b"D", base64.b64encode(chunk))


def step(command, directory, environment, lock, log, wait=None, work=False, launches=None,
         member_logs=None):
    """Run one queuekeeper command in directory; a stop sends it SIGTERM, which it carries out as a supervised stop. wait is
    the path of the lane's wait record, sent back as it changes (relay_wait). launches, the slot's Launches, samples
    what launchd starts from the slot while it runs, and once more when it has ended."""
    global _step
    if log is not None: log.unlink(missing_ok=True)
    started = time.monotonic()
    child = subprocess.Popen(command, cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                             pass_fds=(lock,))
    done = threading.Event()
    # The command's standard output is the `O` frames and its standard error the `S` ones, as on the sending Mac.
    threads = [threading.Thread(target=relay, args=(child.stdout,), daemon=True),
               threading.Thread(target=relay, args=(child.stderr, b"S"), daemon=True)]
    if log is not None: threads.append(threading.Thread(target=follow, args=(log, done), daemon=True))
    if member_logs is not None:
        threads.append(threading.Thread(target=follow_members, args=(*member_logs, done), daemon=True))
    if wait is not None:
        threads.append(threading.Thread(target=relay_wait, args=(wait, done, work, (child.pid, started)), daemon=True))
    for thread in threads: thread.start()
    _step = child
    forwarded, killed, sampled = None, False, time.monotonic()
    while child.poll() is None:
        if _stop.is_set() and forwarded is None:
            reason = _stop_details.get("reason", "stop requested")
            say(f"{reason}; sending SIGTERM to the run, which stops its command and leaves admission")
            try: os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError: pass
            forwarded = time.monotonic()
        if launches is not None and forwarded is None and time.monotonic() - sampled >= LAUNCH_SAMPLE_SECONDS:
            launches.begin_sample()
            sampled = time.monotonic()
        # A stop whose dispatcher stayed connected has that dispatcher's wait after it; any other has only this.
        if (_overran.is_set() or _detached_at is not None) and forwarded is not None and not killed \
                and time.monotonic() - forwarded > OVERRUN_KILL_SECONDS:
            say(f"the run did not stop in {OVERRUN_KILL_SECONDS} s; sending SIGKILL")
            try: os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            killed = True
        # Wakes when the command ends, rather than up to 0.1 s later.
        with contextlib.suppress(subprocess.TimeoutExpired): child.wait(0.1)
    if launches is not None: launches.final_sample(stopped=_stop.is_set())
    _step = None
    done.set()
    for thread in threads: thread.join(DRAIN_SECONDS)
    return child.returncode


def words():
    """Each line of standard input as it comes, until its end.

    It reads the descriptor, not sys.stdin: Python 3.9 aborts at exit when a daemon thread is
    blocked holding the buffered reader's lock (observed on macOS 27.2, October 2026)."""
    pending = b""
    try:
        while True:
            data = os.read(0, 65536)
            if not data: return
            *lines, pending = (pending + data).split(b"\n")
            yield from lines
    except OSError:
        return


def watch(silence=None):
    """The dispatcher's words, the end of its connection (connection_ended), and, when silence is given, that many
    seconds with nothing read: the dispatcher writes a heartbeat (remote.heartbeat), and a Mac that crashed or lost
    power closes nothing, so sshd here could hold the connection open for hours. A journaled
    run its dispatcher has heard start is exempt, since a Mac that sleeps is silent too (#321).

    The silence is measured on a clock that stops while this Mac sleeps, so this Mac's own sleep is not counted."""
    heard, pending = time.monotonic(), b""
    try:
        while True:
            if silence is not None and not (_journal is not None and _attached.is_set()):
                left = heard + silence - time.monotonic()
                if left <= 0:
                    # In this order, so that the stop's own words wait on no connection.
                    _silent.set()
                    request_stop(f"nothing received from the dispatcher for {silence}s")
                    write_frame(b"S", f"{mac_name()}: nothing from the dispatcher for {silence}s; stopping this run, "
                                      "which leaves admission, and sending no result".encode())
                    return
                if not select.select([0], [], [], min(left, WATCH_SECONDS))[0]: continue
            data = os.read(0, 65536)
            if not data: break
            heard = time.monotonic()
            *lines, pending = (pending + data).split(b"\n")
            for word in lines:
                if word == b"stop": request_stop("the dispatcher asked to stop the run")
                elif word == b"attached": _attached.set()
                elif word == b"received": _received.set()
    except OSError:
        pass
    connection_ended()


def stop_signal(number, _frame):
    """The Python signal handler sees the signal number, with no information about the sender."""
    reason = f"the dispatch host process received {signal.Signals(number).name} (sender unknown)"
    if number == signal.SIGHUP: connection_ended(reason)
    else: request_stop(reason)


def refuse_isolated_dispatch(plan):
    """The ordinary SSH program cannot provision or run an isolated lane.

    Read the incoming commit without placing it. In particular, match probes and
    provision run before the usual receiving qk could inspect its configuration.
    """
    work = plan.get("work", [])
    if work[:1] != ["run"]: return
    words = work[:work.index("--")] if "--" in work else work
    if any(word == "--isolation" or word.startswith("--isolation=") for word in words):
        raise Refusal("isolated work needs the trusted isolated receiver")
    project = plan["project"]
    lane = words[-1] if len(words) > 1 else ""
    repository = Path.home() / plan["root"] / project["repository"]
    if not repository.is_dir(): return
    read = subprocess.run(["/usr/bin/git", "--git-dir", str(repository), "show", f"{project['commit']}:queuekeeper.json"],
                          capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "GIT_CONFIG_NOSYSTEM": "1",
                               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
                               "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""})
    data = json.loads(read.stdout) if read.returncode == 0 else {}
    if not isinstance(data, dict) or not isinstance(data.get("lanes", {}), dict):
        raise Refusal("cannot verify isolation in the receiving project configuration")
    lanes = data.get("lanes", {})
    settings = lanes.get(lane, {})
    if not isinstance(settings, dict) or not isinstance(settings.get("parallel", []), list):
        raise Refusal("cannot verify isolation in the receiving lane configuration")
    selected = [lane, *settings.get("parallel", [])]
    policy_path = admission_directory() / "isolation.json"
    try: policy = json.loads(policy_path.read_text())
    except FileNotFoundError: policy = {}
    if not isinstance(policy, dict) or any(not isinstance(value, dict) for value in policy.values()):
        raise Refusal("cannot verify the receiving Mac isolation policy")
    # Legacy dispatches identify a project by its checkout directory. If an operator
    # policy names that directory, refuse conservatively rather than guessing its mapping.
    if any(name in requirements for path, requirements in policy.items()
           if Path(path).name == project["directory"] for name in selected) or any(
            "isolation" in lanes.get(name, {}) for name in selected):
        raise Refusal("isolated work needs the trusted isolated receiver")


def main(plan):
    global _journal, _qk, _start
    # Before the journal or control that a withdrawal can reach.
    _start = Start(fixed=bool(plan.get("decline") and not plan.get("withdrawOffer")))
    offer_seconds = plan.get("admissionOfferSeconds")
    offer_deadline = time.monotonic() + offer_seconds if offer_seconds is not None else None
    # sshd's hangup when the connection goes, which is no stop of a run that keeps a journal.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, stop_signal)
    threading.Thread(target=watch, args=(plan.get("silence"),), daemon=True).start()
    detach = plan.get("detach")
    if detach:
        journals = Path.home() / plan["root"] / JOURNALS
        try:
            prune_journals(journals)
            _journal = Journal(journals / detach["id"], detach["seconds"], plan.get("withdrawOffer", False))
            emit(b"J", json.dumps({"id": detach["id"]}).encode())
        except OSError as error:
            say(f"keeps no journal, so a lost connection stops this run: {error}")
    control = None
    if plan.get("control") and plan.get("lease") and not detach:
        controls = Path.home() / plan["root"] / DISPATCH_CONTROLS
        try:
            prune_journals(controls)
            control = DispatchControl(controls / plan["control"])
            emit(b"C", json.dumps({"id": plan["control"]}).encode())
        except OSError as error:
            say(f"cannot expose withdrawal control for this dispatch: {error}")
    # The seconds each stage here took: the wait for a free checkout, placing the commits in it, and each
    # queuekeeper command, whose own receipt tells its queue's wait from its run.
    phases = {}
    result = {"started": time.time(), "exitStatus": None, "stopped": False,
              "host": identity(plan.get("location")), "phases": phases}
    if "requestAge" in plan:
        result["requestStarted"] = plan.get("requestStarted", result["started"] - plan["requestAge"])
    timed = lambda name, began: phases.__setitem__(name, round(time.monotonic() - began, 3))
    # Until the first command starts, a failure is a refusal: nothing ran. The dispatcher may run
    # the work on its own Mac instead only when the refusal is busy.
    begun, back = False, None
    try:
        # What the plugins on the dispatching Mac asked this one to match, read with the commands they named.
        refuse_isolated_dispatch(plan)
        matches = plan.get("matches") or []
        result["host"]["reads"] = match_reads(matches)
        mismatch = match_refusal(matches, result["host"]["reads"])
        if mismatch is not None: raise mismatch
        root, project, toolkit = Path.home() / plan["root"], plan["project"], plan.get("toolkit")
        screen_declined(plan)
        base = root / "checkouts" / project["directory"]
        began = time.monotonic()
        _start.enter("while it waited for a checkout")
        claimed = claim(base, plan["checkouts"], project["directory"], wait=not plan.get("decline"),
                        commit=project["commit"], slot=plan.get("checkoutSlot"),
                        timeout=plan.get("checkoutWait", CLAIM_TIMEOUT),
                        arrived=result.get("requestStarted"), held_place=plan.get("heldPlace"))
        timed("claim", began)
        if claimed is None:
            result["stopped"] = True
            return result
        index, lock = claimed
        # Before anything runs in the slot, so that what launchd starts from it is recorded as this run's.
        launches = Launches(base, index)
        checkout = base / str(index) / project["directory"]
        began = time.monotonic()
        place(root / project["repository"], checkout, project["commit"], project["ref"], project.get("origin"))
        kit = checkout
        if toolkit is not None:
            _start.enter()
            kit = base / str(index) / toolkit["directory"]
            place(root / toolkit["repository"], kit, toolkit["commit"], toolkit["ref"], toolkit.get("origin"))
        fetching = dict(os.environ)
        if (root / "git-credentials").is_file(): credentials(fetching, root / "git-credentials")
        _start.enter()
        pins = place_siblings(base / str(index), plan.get("siblings", []), fetching)
        timed("place", began)
        result.update(checkout=str(checkout), slot=index)
        if pins: result["siblings"] = pins
        say(f"{checkout} at {project['commit'][:12]}")
        environment = bytecode_aside({**os.environ, "QUEUEKEEPER_ROOT": str(kit)})
        # The run's pin set, which every qk command of it loads the project's plugins by (pins.held).
        # An empty one too: a qk run here is a command of the sending Mac's run, and pins nothing of its own.
        if "siblings" in plan: environment[PIN_VARIABLE] = json.dumps(pins)
        if "requestAge" in plan:
            environment["QUEUEKEEPER_ADMISSION_REQUEST_STARTED"] = str(result["requestStarted"])
        # The place the work holds in this Mac's queue while it waits (place_holder), which its admissions here pass.
        if isinstance(plan.get("heldPlace"), str): environment[PLACE_VARIABLE] = plan["heldPlace"]
        if plan.get("deviceRecord"): defer_devices(kit, plan["deviceRecord"], plan.get("deviceSetup", []), toolkit)
        # The reservations, held in the sending Mac's record, that this run may use (devices.LEASE).
        if plan.get("lease"): environment["QUEUEKEEPER_DEVICE_LEASE"] = json.dumps(plan["lease"])
        for match in matches: environment.update(match.get("environment") or {})
        # A receipt the work writes here says that it ran on another Mac, sent from this Mac (remote.DISPATCHER).
        if plan.get("dispatcher"): environment["QUEUEKEEPER_DISPATCHED_FROM"] = plan["dispatcher"]
        # A journal or live control endpoint authorizes receiver-side withdrawal.
        environment.pop("QUEUEKEEPER_WITHDRAW_DISPATCH", None)
        if endpoint := control or _journal:
            environment["QUEUEKEEPER_WITHDRAW_DISPATCH"] = endpoint.directory.name
        # The lanes' timing history marked stale on the sending Mac (lane_timing.STALE_VARIABLE).
        if isinstance(plan.get("timingStale"), dict): environment["QUEUEKEEPER_TIMING_STALE"] = json.dumps(plan["timingStale"])
        if isinstance(plan.get("timeoutCalibrationExcluded"), str):
            environment[TIMEOUT_EXCLUDE_VARIABLE] = plan["timeoutCalibrationExcluded"]
        # Where the work comes from on the sending Mac, which this Mac's admissions name (resources.ORIGIN).
        if isinstance(plan.get("origin"), dict): environment["QUEUEKEEPER_ADMISSION_ORIGIN"] = json.dumps(plan["origin"])
        if (root / "git-credentials").is_file(): credentials(environment, root / "git-credentials")
        qk = [supported_python()[0] or sys.executable, str(kit / "bin/qk"), "--project", str(checkout)]
        _qk = qk
        if request := plan.get("toolchainCheck"):
            _start.enter()
            checked = subprocess.run([qk[0], str(kit / "src/python/queuekeeper/toolchains.py"), json.dumps(request)],
                                     env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if checked.returncode or checked.stdout.strip() != "toolchains ready":
                result["toolchainRefusal"] = True
                raise Refusal("declared toolchain check failed: " + (checked.stdout or checked.stderr).strip(),
                              "repair the tools")
        # The provision lane is admitted here as every lane is, and runs here, never offered on. Offered work that
        # declines when it cannot start now has it decline too, rather than wait for a slot with the checkout held.
        provision = [*qk, "run", "--here", *(["--if-free"] if plan.get("decline") else []), "provision"]
        # With a pinned folder that could not be had, no qk starts, and the work's own start says so.
        unpinned = any("error" in pin for pin in pins.values())
        steps = [("provision", provision, checkout / ".build/queuekeeper/provision/run.log",
                  checkout)] if plan.get("provision") and not unpinned else []
        # `qk admit` runs its command in the checkout's directory that matches the sender's.
        steps.append(("work", [*qk, *plan["work"]], checkout / plan["log"] if plan.get("log") else None,
                      checkout / plan["subdirectory"] if plan.get("subdirectory") else checkout))
        # The lane's wait record (lane_wait) is shared by provision and work.
        wait = checkout / plan["wait"] if plan.get("wait") else None
        if wait is not None:
            environment["QUEUEKEEPER_LANE_WAIT"] = str(wait)
            environment["QUEUEKEEPER_LANE_PROGRESS_RUN"] = os.urandom(16).hex()
            wait.unlink(missing_ok=True)
        # Where `qk run --if-free` or `qk admit --if-free` writes why its admission declined (cli.admitted_here),
        # which the decline below says instead of naming only the queue. A provision lane always has it written.
        declined = checkout / DECLINED_NOTE
        if plan.get("decline"):
            environment[DECLINED] = str(declined)
            if plan.get("admissionOffer"): environment[ADMISSION_OFFER] = plan["admissionOffer"]
            if offer_deadline is not None: environment[ADMISSION_OFFER_DEADLINE] = str(offer_deadline)
        returns = plan.get("returns")
        if returns:
            back = checkout / returns["directory"], returns["paths"]
            # The work writes them afresh, so none that an earlier run left goes back as this run's.
            for path in back[1]:
                if path.endswith("/"): shutil.rmtree(back[0] / path, ignore_errors=True)
                else: (back[0] / path).unlink(missing_ok=True)
        for stage, command, log, directory in steps:
            if _stop.is_set(): break
            # From here on admission decides a withdrawal, not Start.
            _start.enter(begun=True)
            # Neither an earlier dispatch nor provision can establish this step's admission.
            if wait is not None: wait.unlink(missing_ok=True)
            declined.unlink(missing_ok=True)
            begun, began, step_started = True, time.monotonic(), time.time()
            work_environment = {**environment, DECLINED: str(declined)} if stage == "provision" else environment
            if stage == "work" and "cleanupSeconds" in (plan.get("lease") or {}):
                work_environment = {**environment, "QUEUEKEEPER_DEVICE_WINDOW": environment["QUEUEKEEPER_DEVICE_LEASE"]}
            if stage == "work" and plan.get("checkLaneLabels"):
                work_environment = {**work_environment, "QUEUEKEEPER_CHECK_LANE_LABELS": "1"}
            if stage == "work" and plan.get("queueGate"):
                work_environment = {**work_environment, "QUEUEKEEPER_QUEUE_GATE": "1"}
            member_logs = back if stage == "work" and returns and plan.get("memberStages") else None
            # What came before this was the provision lane's (remote.Frames.before_work).
            if stage == "work": emit(b"G", b"")
            result.update(stage=stage, exitStatus=step(command, directory, work_environment, lock, log, wait,
                                                       stage == "work", launches, member_logs))
            timed(stage, began)
            if result["exitStatus"] != 0: break
        result["stopped"] = _stop.is_set()
        # What `qk admit`'s command changed in the checkout goes back as a patch, however it ended, and the
        # checkout is restored for the next run (gather_changes).
        if plan.get("changes") and result.get("stage") == "work":
            try:
                result["changes"] = {"files": gather_changes(checkout, checkout / plan["changes"])}
            except (OSError, RuntimeError) as error:
                result["changes"] = {"error": str(error)}
        # What a lane changed of the tracked tree it tested, which a gate must not push untested (Worker.gate).
        elif result.get("stage") == "work" and result["exitStatus"] == 0:
            try: result["altered"] = altered(checkout, project["commit"])
            except (OSError, RuntimeError) as error: result["altered"] = {"error": str(error)}
        receipt = checkout / plan["receipt"]
        # A command that failed before it wrote a receipt leaves the previous run's in place.
        fresh = receipt.is_file() and receipt.stat().st_mtime >= result["started"]
        if fresh:
            result["receipt"] = json.loads(receipt.read_text())
        # A withdrawal accepted by admission is terminal for the entire offer, even though both it and
        # an ordinary busy decline exit with 75. Only the latter permits another offer.
        if (control or (plan.get("withdrawOffer") and _journal)) and result["exitStatus"] == plan["busy"]:
            dispatch = (control or _journal).directory.name
            if dispatch_withdrawal(dispatch) is not None:
                result["withdrawn"] = dispatch
        # A provision lane that no admission took, however long it could wait, is a busy Mac's. One whose command ran and
        # exited 75 itself is not, and goes back as it ended (vocaro/queuekeeper#711).
        provisioning = result.get("stage") == "provision" and result["exitStatus"] == plan["busy"]
        ran = provisioning and command_exited(checkout / ".build/queuekeeper/provision/source.json", plan["busy"],
                                              step_started, declined)
        waited = provisioning and not ran and not plan.get("decline") and not result["stopped"]
        if waited and _journal is not None and dispatch_withdrawal(_journal.directory.name) is not None:
            result.update(withdrawn=_journal.directory.name, withdrawnWhile="while its provision lane waited")
        # `qk run --if-free` declined the lane, or its provision lane, before running it, and wrote no receipt.
        if (waited or plan.get("decline") and not ran) and result.get("stage") in ("provision", "work") \
                and result["exitStatus"] == plan["busy"] and not fresh and "withdrawn" not in result:
            if offer := plan.get("admissionOffer"):
                if reason := declined_offer(declined, offer):
                    result.update(refused=f"its heavy-work queue cannot take the lane now: {reason}",
                                  busy=True, notStarted=offer)
                else:
                    result.update(refused="no confirmed admission outcome", busy=True)
            else:
                result.update(refused=declined_reason(declined), busy=True)
    except Left:
        pass  # Settled below, as a withdrawal accepted while the run was refused or stopped is.
    except Refusal as refusal:
        result.update(refused=str(refusal), busy=refusal.busy, fix=refusal.fix)
        if isinstance(refusal, OtherProject): result["otherProject"] = True
    except (OSError, RuntimeError, ValueError) as error:
        result["error" if begun else "refused"] = str(error)
    finally:
        if (left := _start.settle()) is not None:
            for key in ("refused", "busy", "fix", "error", "toolchainRefusal", "otherProject"): result.pop(key, None)
            result.update(exitStatus=plan["busy"], stopped=False, withdrawn=left[0], withdrawnWhile=left[1])
        if not begun and result.get("refused") and plan.get("admissionOffer"):
            result["notStarted"] = plan["admissionOffer"]
        if result["stopped"] and "reason" in _stop_details:
            result["stopReason"] = _stop_details["reason"]
        elif (status := result["exitStatus"]) is not None and status < 0:
            try: name = signal.Signals(-status).name
            except ValueError: name = f"signal {-status}"
            result["stopReason"] = f"the run process exited by {name} (sender unknown)"
        result["finished"] = time.time()
        if _detached_at is not None:
            result["detached"] = {"seconds": round(time.monotonic() - _detached_at, 3), "limit": detach["seconds"],
                                  "overran": _overran.is_set()}
        # However the work ended, a stop or a failure included, what it wrote that the plan asks back.
        if back is not None and begun and not _silent.is_set():
            try: send_back(*back)
            except OSError as error: say(f"could not send back what the run wrote in {back[0]}: {error}")
        emit(b"R", json.dumps(result).encode())
        if control is not None: control.finish()
        if _journal is not None and not _silent.is_set(): _journal.finish()
    return result


# A plan and a reattach are sent only what main and reattach read of this file, a blank line in place of every other
# function's (remote.plan_program, vocaro/queuekeeper#216): theirs are the only branches below that such a copy can
# take. Every other request is sent the whole file.
if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    if "keepUnlocked" in request: sys.exit(keep_unlocked(request["keepUnlocked"]))
    if "reattach" in request: sys.exit(reattach(request["reattach"]))
    # Only a plan names its root beside its other keys; a question that needs one holds it inside its own value. So
    # whatever answer() learns to answer reaches it, with no list of requests here to keep (vocaro/queuekeeper#731).
    if "root" not in request:
        print(json.dumps(answer(request)))
    else:
        main(request)
        # A write stuck on a connection nobody reads would make Python abort at exit (watch).
        if _silent.is_set(): os._exit(0)
