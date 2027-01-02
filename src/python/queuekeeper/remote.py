"""Run a lane or an admitted command on another Mac of the farm, reached over SSH.

Nothing here takes a slot on this host. The exact commit, and the toolkit commit that runs it,
go to bare repositories on another Mac by git over SSH, never through GitHub. A working tree
with uncommitted changes goes as a snapshot commit on HEAD, which no branch holds. offload_host.py,
sent along and run there by the host's own Python, checks them out in a persistent checkout,
so builds stay warm, and runs `qk run` or `qk admit` under another Mac's own heavy-work
admission: that host's queue, not a private pool beside this one. A push sends only what another
Mac's checkouts lack, which their refs name there. The log and the result come back to
this checkout's .build/queuekeeper/remote, each dispatch's in a directory of its own as well, with
what its preparation cost, and a lane group's lanes' logs and receipts with them once the run
there ends. A whole lane's result at a commit is also kept by commit in
the repository's Git directory, where every worktree of the repository can find it, and so is a
whole lane's run on this Mac at a commit with no working changes (keep_here); a snapshot's is not,
and queuekeeper says so when it sends one.

`qk run` sends every admitted lane to the Mac that has spare capacity for it now and the most
headroom under its own CPU limit, unless the lane says why it stays on this Mac, and `qk admit` a
command the same way, unless `--here` or its paths and devices keep it on this Mac; what the command
changed in the checkout's files that Git does not ignore comes back as a patch and is applied here
(brought_back), while its build products stay there (the owner's decision, 2026-11-07). Before it
offers the work it reads each Mac's capacity (offload_host.capacity, spare), this Mac's among them: a Mac has spare
capacity when it has a guaranteed slot free, all of them for a whole-host lane, or a slot beyond them that its
admission would open, and no whole-host lane or exclusive work holds it. Of the Macs with spare capacity the one with
the most headroom takes the work (Offer.attempt, headroom): another Mac if it can start the work now, and this Mac at
once, with why in the receipt (Loaded); and while none has, the work goes to whichever admits it first, offered to
another Mac again and again (overflow). The Macs are for work, and a session never asks the
owner which (the owner's decisions, 2026-10-28 and 2026-11-04, historical issue 168). First it
checks, within seconds, that another Mac can be reached. When it cannot, because its name does not resolve, as when
this Mac is away from another Mac's network, nothing answers on its ssh port or ssh cannot
connect, the work runs on this Mac at once (the owner's decision, 2026-10-27). Another Mac that
answers but is misconfigured, such as one that refuses the login or has another Xcode, stops the
work for the owner's decision; only `--here` then runs it
here. A run that was sent and lost its connection is unmeasured and runs nowhere else.
`qk doctor` compares the Macs and times how ssh connects to another Mac, and reports another
Mac it cannot reach as unchecked, and gives both the same simulator runtimes, as
`qk remote setup --runtimes` does, without asking the owner (the owner's decision, 2026-11-03).
Before it sends work, and
in `qk doctor`, it lists the processes there that earlier runs left running, which nothing
stops, and fast-forwards another Mac's own toolkit checkout to
origin/main when that checkout is on main with no uncommitted changes, leaves one at a release tag where it is,
and says why it leaves it otherwise:
a dispatch goes on, and `qk doctor` reports an error (offload_host.update_toolkit, historical issue 203).
"""
import ast
import base64
import binascii
import calendar
import contextlib
import contextvars
import ctypes
import errno
import fcntl
import functools
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import unicodedata
import uuid
import zlib

from . import detached, direct_status, disk, plugins, lane_results, lane_wait, offload_host, parallel, pins, place_holder, processes, providers, resources, git_state
from . import count_history, toolchains, toolchain_plan, toolchain_safety, worktree_links
from . import placement, slot_sources
from .config import LABEL, TOOLKIT_ROOT, exclusive_refusal, lane_width, load as load_config, needed_labels, needed_toolchains, queuekeeper_at, sibling_declarations, sibling_folders, unadmitted, unlocked_screen
from . import farm
from .resources import BUSY, FREE_WAIT
# The decisions placement makes, under the names callers and tests have always used here.
from .placement import (EnvironmentPlacement, Unfit, headroom, headroom_words, lane_needs, limit_from, limit_whence,
                        limit_words, most_headroom, screen_refusal, settings_reading)

# What says there is no Mac to send work to.
NO_MAC = "the farm has no Mac that takes work now (add one with `qk farm add DESTINATION`, or resume one)"
# A farm Mac's directory for repositories and checkouts, relative to its home. `qk farm add` moves there what a
# Mac kept under its earlier name (offload_host.adopt_root).
ROOT = offload_host.FARM_ROOT
# Persistent checkouts per project on another Mac; more wait for one to come free.
CHECKOUTS = offload_host.CHECKOUTS
# Where each dispatch's own results stay, unique to it, under .build/queuekeeper/remote/DISPATCHES/NAME/,
# beside NAME/, the latest. Which stay is decided by state, never by age or count (superseded).
DISPATCHES = ".dispatches"
PRESERVE_RESULTS = ".preserve-results"
PRESERVE_RESULTS_VARIABLE = "QUEUEKEEPER_PRESERVE_REMOTE_RESULTS"
DISPATCH_HOST = "dispatch-host"
# Seconds ssh waits for each address another Mac's name resolves to before it tries the next.
CONNECT_TIMEOUT = 10
# ssh closes a connection that has heard nothing from another Mac for about ServerAliveInterval
# times ServerAliveCountMax seconds, two minutes (ssh_config(5)); a shorter silence leaves it open.
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", "-o", "ServerAliveInterval=30",
       "-o", "ServerAliveCountMax=4"]
# What getaddrinfo is asked for under each of ssh's AddressFamily values.
FAMILIES = {"any": socket.AF_UNSPEC, "inet": socket.AF_INET, "inet6": socket.AF_INET6}
# Seconds of sleep below which a dispatch is not said to have slept: the two clocks compared may
# differ by a little without any.
SLEEP_NOTED = 5
# How ssh's lines tell the phase a connection timed out in (OpenSSH 10.3p1, against a listener on
# 127.0.0.1, 2026-10-27). A TCP connection that gets no answer in ConnectTimeout ends with the first;
# one that is made but brings no SSH banner in ConnectTimeout says the second, then the third; one that
# brings a banner and then nothing for ServerAliveInterval times ServerAliveCountMax says only the third.
NO_ANSWER = re.compile(r"^ssh: connect to host \S+ port \d+: Operation timed out$")
NO_BANNER = "Connection timed out during banner exchange"
TIMED_OUT = re.compile(r"^Connection to \S+ port \d+ timed out$")
# The refs that carry a commit into a farm Mac's repositories.
REF = "refs/queuekeeper/hosts/"
# Seconds a push of one commit to another Mac may take before queuekeeper stops it. A push there once ran
# for over 50 minutes before it failed; one that sends only what the second
# Mac lacks takes seconds, and a lost connection ends within ssh's two minutes.
SEND_TIMEOUT = 1800
# Seconds a stopped push has to end, with everything it started, before it is killed.
SEND_STOP_WAIT = 10
# What Git's receive-pack says when the ref a push creates already exists: another session's push of the
# same commit took it first (Git 2.54.0, files backend).
RACED = re.compile(r"cannot lock ref .*reference already exists")
# Pushes of one commit a send makes when each loses that race and another Mac then names the commit
# neither by its pushed ref nor by a checkout's: the winning dispatch places the commit, which deletes
# the pushed ref, and names it as a checkout's a moment later (offload_host.place). A push that finds
# neither ref creates the pushed one again, sending nothing, so a second push settles it; a third covers
# a second dispatch that wins and places in that moment too. RACE_PAUSE seconds before each, times its
# number.
RACE_PUSHES, RACE_PAUSE = 3, 0.5
# What `git push --progress` prints of the pack it sends (Git 2.54.0): its progress lines, the last
# line of writing it, with the bytes written as Git rounds them, and its count of objects.
PROGRESS = re.compile(r"^(Enumerating objects|Counting objects|Delta compression|Compressing objects|Writing objects|"
                      r"Total \d+)")
WRITTEN = re.compile(r"^Writing objects: 100% \(\d+/\d+\), ([\d.]+) (bytes|KiB|MiB|GiB)\b.*done\.$")
TOTAL = re.compile(r"^Total (\d+) \(delta \d+\), reused (\d+)")
UNITS = {"bytes": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}
# What Git says when push.negotiate's exchange failed and the push went on without it, as it does when
# protocol v2 does not reach another Mac.
NEGOTIATION_FAILED = "push negotiation failed"
# Seconds a stopped run has to end on another Mac before the connection is closed.
STOP_WAIT = 120
# Seconds a run the dispatcher lost contact with may wait on another Mac beyond its own timeouts: for a checkout
# (offload_host.CLAIM_TIMEOUT) or for its admission, whose wait `qk run` and `qk admit` bound by default at this.
UNATTENDED_GRACE = 300
UNATTENDED_WAIT = 5400 + UNATTENDED_GRACE
# Seconds between tries at a connection to collect a run from, and how long past that run's own bound a
# dispatcher keeps trying, in this Mac's waking time (time.monotonic stops for sleep on macOS).
REATTACH_PAUSE, REATTACH_GRACE = 15, 300
# Consecutive failed reconnects, each confirmed by a separate probe, before the queue can retry a paused Mac's gate.
PAUSED_GATE_MISSES = 3
# Seconds of this Mac's waking time in which it asks whether a run that lost its connection has let go of its devices.
DEVICES_WAIT = 3600
# Seconds between the dispatcher's heartbeats on the run's standard input, and the seconds with none after which another
# Mac stops a run whose connection's end is a stop: one with a device lease, or one that has not said its
# dispatcher heard it start (offload_host.watch; historical issue 287). A Mac that crashed closes nothing. The
# silence outlasts ssh's own two-minute bound, so that whatever silence ssh survives, the run survives too.
HEARTBEAT_SECONDS, HEARTBEAT_SILENCE = 20, 180
# Seconds one connection may take to stop a dead dispatcher's run (stop_dead_dispatches).
STOP_DEAD_WAIT = 30
# The toolkit's repository, which its origin names for another Mac's policy refresh.
UPSTREAM = "https://github.com/vocaro/queuekeeper.git"
# What a Git hook exports for its own repository must not reach another.
GIT_LOCATION = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX"}
# `qk run`'s status when another Mac's configuration stopped a lane: sysexits' EX_CONFIG.
MISCONFIGURED = placement.MISCONFIGURED
# What says that a Mac's provision lane failed before a lane there, on any Mac (execute, cli.provisioned_here):
# the merge queue quotes the line that holds it as a hold's cause (merge_queue.Worker.no_verdict_cause).
UNPROVISIONED = "could not provision its checkout"
# `qk run`'s status when a queue worker's gate found its process without Local Network access and ran nothing, here
# or there: sysexits' EX_UNAVAILABLE. No verdict, on which the worker exits, holding nothing.
LOST_ACCESS = 69
# Set by a queue worker on the `qk run` of a gate's lane, the one `qk run` that stops for LOST_ACCESS. That `qk run`
# takes it out of its environment, so that no lane it runs here, nor what that lane starts, stops for it.
QUEUE_GATE = "QUEUEKEEPER_QUEUE_GATE"
# An automatic local retry treats a change in this Mac's settings as a no-verdict refusal.
QUEUE_GATE_RETRY_HERE = "retry-here"
QUEUE_GATE_EXCLUDE = "QUEUEKEEPER_QUEUE_GATE_EXCLUDE"
QUEUE_GATE_RELEASE = "QUEUEKEEPER_QUEUE_GATE_RELEASE"
# Use an argument so an older toolkit refuses the scoped run before it can offer work.
GATE_OFFER_HOSTS = "--queue-gate-offer-hosts"
# Seconds the check before a dispatch gives each address of another Mac's name to answer on its ssh
# port, and then `ssh true` to finish there, login shell included: an offline Mac costs a few
# seconds, where ssh's ConnectTimeout would take ten for each address.
REACH_TIMEOUT, REACH_SECONDS = 3, 30
# ssh's own lines when it could not connect at all, before any login: a name that does not resolve, an
# address that refuses or never answers, a connection closed during the banner exchange. Nothing it was
# to run reached another Mac.
OFFLINE = re.compile(r"Could not resolve hostname|connect to host \S+ port \d+:|banner exchange|"
                     r"kex_exchange_identification:")
# ssh's own lines when it connected and another Mac, or this Mac's ssh configuration, refused the login.
LOGIN = re.compile(r"Permission denied|Host key verification failed|Too many authentication failures|"
                   r"REMOTE HOST IDENTIFICATION HAS CHANGED|no matching host key type")
# ssh's own lines when the name it reached presented another key than the one known_hosts records for it,
# as when another machine took another Mac's old .local name.
OTHER_KEY = re.compile(r"Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED")
# Seconds the search for a renamed Mac browses Bonjour for Macs that offer ssh, then gives each
# one's name to resolve, and at most how many it tries. Answers this Mac's mDNSResponder holds come in
# under 0.1 s (macOS 27.0.1, 2026-11-01).
BROWSE_SECONDS, RESOLVE_SECONDS, CANDIDATES = 2, 2, 8
# What `dns-sd -B _ssh._tcp local.` prints of a Mac that offers ssh, and `dns-sd -L` of where it is. dns-sd
# pads an hour before 10 with a space (" 9:46:14.615  Add"), which hid every Mac each morning until
# 2026-11-03.
BROWSED = re.compile(r"^\s*\S+\s+Add\s+\d+\s+\d+\s+(\S+)\s+_ssh\._tcp\.\s+(.+?)\s*$")
RESOLVED = re.compile(r"can be reached at (\S+?)\.?:(\d+)\b")
# Another Mac found under a new .local name in this process, by destination: what it was renamed
# from and to, and the name its key is known by (rediscover).
RENAMED = {}
# Set by offload_host.py for the work it runs: the name of the Mac that sent it, which a receipt records. That it
# is set is also the documented way a project's script asks whether it runs on another Mac
# (vocaro/queuekeeper#93), so neither its name nor when it is set changes without the user guide.
DISPATCHER = offload_host.DISPATCHER
# An automatically placed lane checks its explicit labels again when it reaches the receiving Mac.
CHECK_LANE_LABELS = "QUEUEKEEPER_CHECK_LANE_LABELS"
# The lane whose failed test a merge queue's rerun judges, which then runs only on a Mac that may take that lane.
JUDGED_LANE = "QUEUEKEEPER_JUDGED_LANE"
# Seconds `qk doctor` waits for another Mac to report its Xcodes and runtimes.
SURVEY_TIMEOUT = 180
# Seconds `qk doctor` waits for the census of another Mac's leftover processes.
CENSUS_TIMEOUT = 60
# Seconds `qk doctor` waits for each of the farm's Macs to report the settings by which it takes work, read all at
# once, so that a Mac that is asleep costs doctor this long and no more (the owner's decision, 2026-11-19,
# vocaro/queuekeeper#224). A Mac that has not answered by then is unknown, never one that declines.
SETTINGS_TIMEOUT = 10
# The author and committer of a snapshot commit, which records a working tree rather than anyone's
# work, and needs no identity configured in the session's git.
SNAPSHOT_IDENTITY = {"GIT_AUTHOR_NAME": "queuekeeper snapshot", "GIT_AUTHOR_EMAIL": "snapshot@queuekeeper.invalid",
                     "GIT_COMMITTER_NAME": "queuekeeper snapshot", "GIT_COMMITTER_EMAIL": "snapshot@queuekeeper.invalid"}


# What every project's gates use on another Mac; a platform's own are in plugins.SETUP_FORMULAE.
SETUP_FORMULAE = ["python", "uv", "shellcheck", "zstd"]
# Where Homebrew's installer puts brew: Apple silicon, then Intel.
BREW = ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]
# The exit status of the setup script when another Mac has no Homebrew.
NO_HOMEBREW = 4
# Seconds `brew install` may take in `qk remote setup`, and the lock there that keeps two installers apart (detached.run).
SETUP_LIMIT, SETUP_LOCK = 5400, "tools"
# Seconds the clones of a project's sibling folders may take on another Mac, all together, and the lock they wait for.
CLONE_LIMIT, CLONE_LOCK = 3600, "checkouts"
FORMULA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+/-]*$")

# How messages name this Mac beside another Mac.
HERE = "this Mac"


class Lost(RuntimeError):
    """Another Mac took the work, the connection ended, and no result came back on any connection after it:
    unmeasured, not failed."""


class Unavailable(RuntimeError):
    """Another Mac did not take the work, and nothing of it ran there."""


class Busy(Unavailable):
    """Another Mac could not start the work in time, or at once when the work asked it not to wait:
    its queue or every checkout is in use. A busy Mac is no configuration problem, and this Mac
    takes the work while it is busy, if it can (overflow)."""


class Loaded(Busy):
    """Another Mac has no spare capacity for the work now, by its reading, while this Mac has, by its
    own (spare): nothing was offered, and this Mac takes the work. Its text is the reason, as the
    receipt's hereBecause gives it, naming another Mac's CPU busy share when that is it (#168, #200).
    Another Mac is read again before each later offer (Offer.again), so that it takes the work once
    it has capacity before this Mac admits it."""


class Paused(Busy):
    """The Mac the work was to run on was paused (`qk farm pause`) before the work started there, and nothing of it
    ran. It goes to another Mac that can run it, or back to whoever sent it."""


class Misconfigured(Unavailable):
    """Another Mac's configuration kept the work from running there: the owner's to fix, and
    no reason to run it on this Mac without the owner's decision.
    problem says what is wrong, and fix what fixing it takes."""

    def __init__(self, problem, fix):
        super().__init__(f"{problem}; to fix it, {fix}")
        self.problem, self.fix = problem, fix


class ToolchainMisconfigured(Misconfigured):
    """A fresh required-tool check failed before any work started."""


class Unreachable(Unavailable):
    """Another Mac could not be reached, so nothing was sent: its name did not resolve, nothing
    answered on its ssh port, or ssh could not connect. An offline Mac is no configuration
    problem, and the work runs on this Mac instead (the owner's decision, 2026-10-27)."""

    def __init__(self, problem, fix):
        super().__init__(f"{problem}; to fix it, {fix}")
        self.problem, self.fix = problem, fix


class NoLocalNetwork(Unreachable):
    """This process cannot reach another Mac though another Mac may be up: macOS's Local Network privacy
    denies it, since the process macOS holds responsible for it is a Python of queuekeeper's own, not an app that holds the
    owner's grant (local_network_lost). Another process on this Mac may reach another Mac all the while."""


def ssh_failure(host, said, *context, sent=False):
    """What ssh's own failure, its exit of 255, makes of another Mac before any work started there. said
    is what ssh wrote, whose last line names the failure, and unreachable() describes it from said and
    context, such as asleep()'s reading when ssh started. A refused login is a configuration problem
    (Misconfigured). Before the work was sent, every other failure, or none said, is another Mac that
    cannot be reached (Unreachable). Once it was sent, only one in which ssh never logged in is: a last
    line that says ssh never connected (OFFLINE), or no SSH banner at all (NO_BANNER); the rest stops
    the work as unreachable() says, since the work may have started there."""
    line = last_line(said)
    banner = NO_BANNER in [entry.strip() for entry in (said or "").splitlines()]
    if line and LOGIN.search(line):
        return Misconfigured(f"ssh reached {host} but could not log in: {line}",
                             f"correct its entry in ~/.ssh/config, its host key in ~/.ssh/known_hosts or this Mac's key "
                             f"in its ~/.ssh/authorized_keys, until `ssh {host} true` succeeds without a prompt")
    stop = unreachable(host, said, *context)
    if sent and line and not OFFLINE.search(line) and not banner: return stop
    return Unreachable(stop.problem, stop.fix)


def never_connected(host, said, slept):
    """ssh's failure, when what it said shows that it never logged in, so that nothing sent can have started; else
    None, as when it said nothing."""
    if not last_line(said): return None
    failure = ssh_failure(host, said, slept, sent=True)
    return failure if isinstance(failure, Unreachable) or LOGIN.search(last_line(said) or "") else None


def reachable(host, found=None):
    """Check, before anything is sent, that ssh reaches host, within seconds when it cannot: its name
    resolves, an address of it answers on its ssh port within REACH_TIMEOUT, as connection() measures,
    and `ssh HOST true` finishes in its login shell within REACH_SECONDS. found is connection()'s
    measurement, when one was taken already. A host ssh reaches through a proxy is checked by ssh
    alone. Raise Unreachable when it cannot be reached, and Misconfigured when it answers but refuses
    the login or its login shell fails.

    A .local name that does not resolve, or that answers with another key, may be another Mac that
    macOS renamed (rediscover): one found under a new name is checked there, and every connection of
    this process to host then goes to that name. A name an address of which answered on its ssh port
    reaches a Mac, so no rename explains a check that then failed, such as an `ssh HOST true` that did
    not finish in time, and none is searched for: what Bonjour lists says nothing of why (vocaro/queuekeeper#25).
    A search that finds no Mac presenting the key adds nothing to the failure: only a Mac found is reported, on a
    line of its own (rediscover), apart from the verdict, which once read a search's empty result as a diagnosis
    (vocaro/queuekeeper#25)."""
    try:
        check(host, found)
    except (Unreachable, Misconfigured) as stop:
        if isinstance(stop, Misconfigured) and not OTHER_KEY.search(stop.problem): raise
        # A process that macOS denies the local network reaches nothing there, so no rename is searched for.
        lost = local_network_lost() if isinstance(stop, Unreachable) else None
        # Another Mac reached over a VPN is no part of the local network, so its outage is its own (#660).
        if lost and not off_local_network(host): raise NoLocalNetwork(f"{stop.problem}; {lost}", LOST_FIX) from None
        if getattr(stop, "answered", False): raise
        RENAMED.pop(host, None)
        if rediscover(host) is None: raise
        check(host)


def check(host, found=None):
    found = found if found is not None else connection(host, REACH_TIMEOUT)
    if "unresolved" in found:
        # In ssh's own words, so that unreachable() says what a .local name that does not resolve means.
        raise ssh_failure(host, f"ssh: Could not resolve hostname {found['hostname']}: {found['unresolved']}")
    addresses = found.get("addresses")
    if addresses is not None and not any(entry["outcome"] == "connected" for entry in addresses):
        tried = "; ".join(f"{entry['address']}: {entry['outcome']}" for entry in addresses)
        raise ssh_failure(host, f"nothing answered on port {found['port']} of {found['hostname']} "
                                f"({tried or 'it has no address'})")
    attempt = asleep()
    try:
        checked = ssh(host, "true", stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=REACH_SECONDS)
    except subprocess.TimeoutExpired:
        raise answered(ssh_failure(host, f"`ssh {host} true` did not finish in {REACH_SECONDS}s", attempt),
                       addresses) from None
    if checked.returncode == 255: raise answered(ssh_failure(host, checked.stderr, attempt), addresses)
    if checked.returncode:
        raise Misconfigured(f"{host}'s login shell could not run `true` (exit {checked.returncode}): "
                            f"{last_line(checked.stderr) or 'no output'}",
                            f"repair the login shell there, which every run uses, until `ssh {host} true` succeeds")


def answered(stop, addresses):
    """stop, marked as a failure after an address of another Mac answered on its ssh port, when connection()
    measured one that did (addresses), so that reachable() searches for no rename (vocaro/queuekeeper#25). Another
    key is a Misconfigured, and is searched for, since the name may now be another machine's."""
    stop.answered = isinstance(stop, Unreachable) and addresses is not None
    return stop


# What a process that macOS's Local Network privacy denies says ssh does: it connects nowhere on this Mac's network,
# and its connections fail at once with EHOSTUNREACH, "No route to host" (historical issue 282).
LOST_FIX = ("start the process again from a live Claude session, or from Terminal, whose app holds the owner's Local "
            "Network grant: a queue worker exits for that, and the next `qk land` or `qk queue wait` starts another")
# The executable names of a Python, as proc_pidpath gives them: Homebrew's Python.app runs .../MacOS/Python, and
# python3 and python3.14 run themselves.
PYTHON = re.compile(r"^[Pp]ython(\d+(\.\d+)*)?$")


# What responsible_for answers in place of asking macOS: `PID PATH`, or any other text for what macOS does not say.
# For tests, whose suite sets it for every queuekeeper it starts (tests/host_isolation.py), so that what a test finds
# does not depend on which process tree runs the suite. Run by a queue worker whose session had ended, each lane a
# test offered to a Mac that is not there read that its own process had lost the local network, and eight tests of
# the merge queue failed so in the queue's gate on this Mac on 2026-11-17 (vocaro/queuekeeper#220).
RESPONSIBLE = "QUEUEKEEPER_RESPONSIBLE_PROCESS"


def responsible_for(pid):
    """The PID that macOS holds responsible for pid, by whose app its privacy grants, Local Network access among
    them, are judged, and that app's executable, as (PID, path); None where macOS does not say. RESPONSIBLE names
    an answer to give instead of asking.

    The Claude app starts each session's claude through its disclaimer helper, which makes that claude responsible for
    everything it starts, a detached process too (start_new_session). Once that claude exits, macOS holds the process
    responsible for itself, a Python, which no grant covers: its every connection on the local network then fails with
    EHOSTUNREACH, while the session's own processes still connect (historical issue 282, 2026-11-07). A launchd agent
    that runs a Python is held responsible for itself too, and is denied the same way."""
    recorded = os.environ.get(RESPONSIBLE)
    if recorded is not None:
        held, _, path = recorded.partition(" ")
        return (int(held), path) if held.isdigit() and int(held) > 0 else None
    try:
        system = ctypes.CDLL(None)
        find, path_of = system.responsibility_get_pid_responsible_for_pid, system.proc_pidpath
    except (OSError, AttributeError):
        return None
    find.argtypes, find.restype = [ctypes.c_int], ctypes.c_int
    path_of.argtypes, path_of.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
    held = find(pid)
    if held <= 0: return None
    buffer = ctypes.create_string_buffer(4096)
    size = path_of(held, buffer, len(buffer))
    return held, buffer.raw[:size].decode(errors="replace") if size > 0 else ""


def local_network_lost(pid=None):
    """Why this process, or pid, probably has no Local Network access, for a connection to another Mac that
    failed; None while an app other than a Python is responsible for it, or macOS does not say (responsible_for)."""
    pid = pid or os.getpid()
    found = responsible_for(pid)
    if found is None: return None
    held, path = found
    if not PYTHON.match(Path(path).name): return None
    whose = "itself" if held == pid else f"PID {held}, {path},"
    return (f"macOS holds {whose} responsible for this process (PID {pid}), a Python with no app of its own, so its "
            "Local Network privacy denies it the local network, as it does once the Claude session that started a "
            "detached process ends: other processes on this Mac may reach another Mac all the while, which need "
            "not be away or asleep")


# Seconds `route` and `ifconfig` have to say how this Mac reaches an address.
ROUTE_SECONDS = 5


def off_local_network(host):
    """Whether macOS's Local Network privacy has no part in this Mac's connections to host, since every address ssh
    would use for it is reached through a VPN or a router, neither of which Apple's TN3179 counts as the local
    network (beyond_local_network). False where any address is on a network this Mac is attached to, and where how
    ssh reaches host cannot be read: a name that does not resolve, a proxy, a bound interface or address, or no
    route. A denied process reads all this as any other does, but cannot resolve a .local name."""
    settings = ssh_settings(host)
    if not settings or any(settings.get(key, "none") != "none"
                           for key in ("proxyjump", "proxycommand", "bindinterface", "bindaddress")):
        return False
    name, port, family = ssh_target(host, settings)
    try:
        resolved = socket.getaddrinfo(name, port, FAMILIES.get(family, socket.AF_UNSPEC), socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    return bool(resolved) and all(beyond_local_network(kind, address_name(kind, address))
                                  for kind, _type, _protocol, _canonical, address in resolved)


def beyond_local_network(kind, address):
    """Whether this Mac's route to address goes through a router, or out of a point-to-point interface such as a
    VPN's utun: TN3179's local network is the network of a broadcast-capable interface, which traffic reaches
    directly. False for a direct route on such a network, and for one that cannot be read."""
    def said(command):
        try:
            found = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   errors="replace", timeout=ROUTE_SECONDS)
        except (OSError, subprocess.SubprocessError):
            return ""
        return found.stdout if found.returncode == 0 else ""

    def flags(text):
        found = re.search(r"<([^<>]*)>", text)
        return set(found.group(1).split(",")) if found else set()

    six = ["-inet6"] if kind == socket.AF_INET6 else []
    route = dict(line.strip().split(": ", 1)
                 for line in said(["/sbin/route", "-n", "get", *six, address]).splitlines() if ": " in line)
    if "GATEWAY" in flags(route.get("flags", "")): return True
    if not route.get("interface"): return False
    interface = flags(said(["/sbin/ifconfig", route["interface"]]).partition("\n")[0])
    return "POINTOPOINT" in interface and "BROADCAST" not in interface


def moved(host):
    """The ssh options that reach host under the name rediscover found it renamed to, checking the key
    known_hosts holds for its old name; none while it keeps its name."""
    found = RENAMED.get(host)
    return ["-o", f"HostName={found['to']}", "-o", f"HostKeyAlias={found['keyAlias']}"] if found else []


def rediscover(host):
    """The new .local name of another Mac that macOS renamed, or None, after saying what it found.

    macOS renames a Mac whose .local name another machine on the network claims, adding or raising a
    -N suffix, and the old name then resolves to nothing, or to that other machine. Another Mac
    still offers ssh over Bonjour, under its computer name, so each Mac that does is resolved to its
    current name and asked, as ssh would ask the old name, to run `true` while presenting the key
    known_hosts holds for the old name. That key is another Mac's identity, not the name of either:
    exactly one Mac presenting it is another Mac, and RENAMED records it for every later connection
    of this process. None found, or more than one, leaves the name as it is: another Mac that is away."""
    settings = ssh_settings(host)
    old = (settings.get("hostname") or host).rstrip(".").lower()
    port = settings.get("port") or "22"
    if not old.endswith(".local"): return None
    alias = settings.get("hostkeyalias") or old
    here = offload_host.mac_name().lower()
    names = [name for name, offered in advertised() if offered == port and name not in {old, f"{here}.local"}]
    matches = [name for name in names[:CANDIDATES] if presents(host, name, alias)]
    if len(matches) != 1:
        if len(matches) > 1:
            print(f"queuekeeper: {old} does not reach {host}, and {', '.join(matches)} all present its key, so queuekeeper chose none",
                  file=sys.stderr, flush=True)
        return None
    RENAMED[host] = {"from": old, "to": matches[0], "keyAlias": alias}
    print(f"queuekeeper: {host} was renamed: {old} no longer reaches it, and {matches[0]}, which presents the key known_hosts "
          f"holds for {alias}, does, so this run uses {matches[0]}; {renamed_fix(host)}", file=sys.stderr, flush=True)
    return matches[0]


def renamed_fix(host):
    found = RENAMED[host]
    return (f"to keep it, set `HostName {found['to']}` under `Host {host}` in ~/.ssh/config, and `HostKeyAlias "
            f"{found['keyAlias']}` too, so a later rename needs no new known_hosts entry")


def presents(host, name, alias):
    """Whether name, reached as host is, logs in while presenting the key known_hosts holds for alias:
    ssh refuses any other key, and adds none."""
    command = ["ssh", "-o", f"ConnectTimeout={REACH_TIMEOUT}", "-o", f"HostName={name}", "-o", f"HostKeyAlias={alias}",
               "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-o", "CheckHostIP=no", *SSH[1:], host,
               "true"]
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, env=environment(),
                              timeout=REACH_SECONDS).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def advertised():
    """Each name and port that a Mac offering ssh over Bonjour resolves to, in the order browsed."""
    instances = []
    for line in watch(["dns-sd", "-B", "_ssh._tcp", "local."], BROWSE_SECONDS):
        found = BROWSED.match(line)
        if found and (found.group(2), found.group(1)) not in instances: instances.append((found.group(2), found.group(1)))
    names = []
    for instance, domain in instances:
        for line in watch(["dns-sd", "-L", instance, "_ssh._tcp", domain], RESOLVE_SECONDS, RESOLVED.search):
            found = RESOLVED.search(line)
            entry = (found.group(1).lower(), found.group(2)) if found else None
            if entry and entry not in names: names.append(entry)
    return names


def watch(command, seconds, until=None):
    """The lines command prints in seconds, or until one of them satisfies until; then it is stopped,
    since dns-sd browses and resolves until it is."""
    try:
        watching = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, errors="replace")
    except OSError:
        return []
    lines, found = queue.Queue(), []
    threading.Thread(target=lambda: [lines.put(line) for line in watching.stdout], daemon=True).start()
    deadline = time.monotonic() + seconds
    try:
        while (left := deadline - time.monotonic()) > 0:
            try: found.append(lines.get(timeout=left))
            except queue.Empty: break
            if until is not None and until(found[-1]): break
    finally:
        watching.kill()
        watching.wait()
    return found


def last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else None


def unreachable(host, detail, slept=None):
    """Another Mac that ssh could not reach, as ssh's lines, detail, say: the last names the failure.
    A .local name that did not resolve is multicast DNS, which only the Macs awake on one network
    answer. A timeout says whether another Mac's address answered at all. slept is asleep()'s
    reading when ssh started, if it was read: a connection that this Mac slept through times out
    whatever another Mac does, since a Mac asleep answers nothing, and that is said instead."""
    lines = [line.strip() for line in (detail or "").splitlines() if line.strip()]
    said = lines[-1] if lines else None
    unresolved = re.search(r"Could not resolve hostname (\S+?):", said or "")
    name = unresolved.group(1) if unresolved else None
    now = asleep() if slept is not None else None
    sleep = now - slept if now is not None else 0
    problem = f"{host} cannot be reached: {said or 'ssh exited 255'}"
    connected = bool(TIMED_OUT.match(said or ""))
    if NO_ANSWER.match(said or ""):
        problem += f"; nothing answered ssh's TCP connection in ConnectTimeout's {CONNECT_TIMEOUT} s"
    elif connected:
        problem += ("; ssh's TCP connection was made, so the address answered, and then "
                    + (f"no SSH banner came in ConnectTimeout's {CONNECT_TIMEOUT} s" if NO_BANNER in lines
                       else "the SSH exchange timed out"))
    if sleep >= SLEEP_NOTED:
        problem += (f"; this Mac slept for {sleep:.0f} s while ssh waited, and a Mac asleep answers nothing, so the "
                    f"timeout says nothing of {host}")
        return Misconfigured(problem, f"keep this Mac awake while queuekeeper connects to {host}; `ssh {host} true` shows "
                                      f"whether {host} answers now")
    remedy = (f"wake {host} and connect it to this Mac's network: {name} is a multicast DNS name, which resolves only "
              "while the Macs are awake on one network that passes multicast between them, as "
              f"`dscacheutil -q host -a name {name}` shows" if name and name.rstrip(".").lower().endswith(".local")
              else f"see whether {host} is overloaded or its sshd is stuck, as `ssh -v {host} true` shows" if connected
              else f"wake {host} and connect it to the network")
    return Misconfigured(problem, f"{remedy}, or correct its entry in ~/.ssh/config or its authorized_keys, until "
                                  f"`ssh {host} true` succeeds without a prompt")


def no_toolkit(host, status, detail):
    return Misconfigured(f"{host} could not run the toolkit (exit {status}): {detail or 'no output'}",
                         f"give {host}'s login shell a python3 that runs it: Homebrew's, which `qk remote setup` "
                         "installs, or the system's, which Xcode's command line tools provide")


def host_crashed(host, program, status, detail):
    """A host program that started on another Mac and gave no answer: its own failure, not that Mac's Python."""
    how = "crashed" if status else "gave no answer"
    return Misconfigured(f"{program} {how} on {host} (exit {status}): {detail or 'no output'}",
                         f"correct what that line names on {host}, or the fault in {program}")


def configured():
    """The Mac that `qk run` and `qk admit` send work to, as its SSH destination, or None for this Mac only: the
    first of the farm's Macs that takes work now (farm.destinations)."""
    return next(iter(farm.destinations()), None)


def chosen(host=None):
    """The SSH destination a command acts on: the farm's Mac that host names, or host itself, a destination; without
    one, the first Mac that takes work now. No Mac at all is refused."""
    found = farm.destination(host) if host else configured()
    if found is None: raise ValueError(f"no Mac to reach: {NO_MAC}")
    return found


def join(host, *, inspect=False, expected=None):
    """What the Mac at the SSH destination host says of itself as it joins the farm, its earlier directory moved to
    ROOT (offload_host.join). Inspection reads only its identity and name. With expected, a different identity
    stops the move as well as registration. One that cannot be reached raises as ask does."""
    request = {"inspect": True} if inspect else {"root": ROOT}
    if expected: request["expected"] = expected
    found = ask(host, {"join": request}, timeout=CENSUS_TIMEOUT)
    if expected and found.get("id") != expected:
        raise ValueError(f"{host} now reaches a different Mac, so it was not added")
    return found


def running_on(host):
    """The journaled runs this Mac sent to host whose dispatcher here still runs, by journal, as far as this Mac's
    records say."""
    found = []
    try: paths = sorted(dispatch_records().glob("*.json"))
    except OSError: return found
    for path in paths:
        try:
            record = json.loads(path.read_text())
            if record["host"] == host and not dispatcher_dead(record["pid"], record["start"], record.get("born")):
                found.append(str(record["journal"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


def environment():
    return {key: value for key, value in os.environ.items() if key not in GIT_LOCATION}


def git(root, *arguments, variables=None):
    result = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True,
                            errors="backslashreplace", env=variables or environment(), timeout=120)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(arguments)} in {root} failed: {result.stderr.strip()}"
                           f"{worktree_links.hint(root, result.stderr)}")
    return result.stdout.strip()


def snapshot(root):
    """The commit that holds the checkout's working tree, and HEAD: HEAD itself when the tree is
    HEAD's, otherwise a snapshot commit with HEAD as its parent, which no branch holds.

    `git add -A` takes the working tree into a temporary index, a copy of the checkout's own:
    tracked changes, deletions and nonignored untracked files, and no ignored file, as a commit
    would. The session's own index, HEAD, branch and working tree are untouched."""
    head = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    index = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    with tempfile.TemporaryDirectory(prefix="eng-snapshot-") as directory:
        variables = {**environment(), "GIT_INDEX_FILE": str(Path(directory) / "index")}
        # The copy keeps the index's file stats, so git add reads only the files that changed, and its
        # mtime: git reads a file whose entry is no older than the index, in whole seconds, since one
        # rewritten at its size within that second keeps its stats. A newer copy would trust them
        # and snapshot what was staged.
        if index.is_file(): shutil.copy2(index, variables["GIT_INDEX_FILE"])
        else: git(root, "read-tree", head, variables=variables)
        git(root, "add", "-A", variables=variables)
        tree = git(root, "write-tree", variables=variables)
    if tree == git(root, "rev-parse", f"{head}^{{tree}}"): return head, head
    commit = git(root, "commit-tree", tree, "-p", head, "-m", f"Snapshot of the working tree on {head}",
                 variables={**environment(), **SNAPSHOT_IDENTITY})
    return commit, head


def toolkit_gap(toolkit):
    """What to say when the toolkit a dispatch sends lacks commits of its origin/main as last fetched, or None.

    The run there executes that toolkit, so a project change that needs newer toolkit code fails, and only as
    an error from wherever it first reaches for it: on 2026-11-06 ExampleApp's driver stopped on "cannot import
    name 'capture_approvals'" while this Mac's shared checkout waited one landing behind for a process running
    from it to end. A dispatch says it only when it sends the checkout's own tree: a clean checkout on main that is
    only behind sends origin/main instead (followed)."""
    count = git_state.behind(toolkit)
    if not count: return None
    return (f"the toolkit sent, {toolkit} at {git_state.git(toolkit, 'rev-parse', '--short=12', 'HEAD')}, is "
            f"{count} commit{'s' * (count != 1)} behind its origin/main (last landed: {git_state.last_landed(toolkit)}): "
            "a project change that needs newer toolkit code fails there; the shared checkout follows each landing "
            "once nothing runs from it")


def followed(toolkit, commit, head):
    """origin/main's commit, as last fetched, when the toolkit checkout is clean (commit, its snapshot, is
    head), on main, and only behind origin/main; otherwise None.

    A dispatch then sends origin/main rather than the checkout's HEAD: the shared checkout waits behind
    while a process runs from it, and a project change that needs a just-landed toolkit API failed on every
    run sent from this Mac until it followed (owner's decision, 2026-11-07, historical issue 227, which
    replaces #104's rule that a dispatch sends what a run here would read). A dirty checkout, one on another
    branch, one current, or one with commits of its own sends its own tree, as before."""
    if commit != head: return None
    if git_state.git(toolkit, "symbolic-ref", "--quiet", "--short", "HEAD") != "main": return None
    upstream = git_state.git(toolkit, "rev-parse", "--verify", "--quiet", f"{git_state.UPSTREAM}^{{commit}}")
    if not upstream or upstream == head: return None
    if git_state.git(toolkit, "merge-base", "--is-ancestor", head, upstream) is None: return None
    return upstream


def following_line(kit):
    """What a dispatch says when it sends origin/main's toolkit rather than the checkout's HEAD (followed)."""
    count = kit["behind"]
    return (f"sending the toolkit at origin/main's {kit['commit'][:12]}, not the shared checkout's HEAD "
            f"{kit['checkoutHead'][:12]}, which is clean, on main and {count} commit{'s' * (count != 1)} behind it "
            "; a run on this Mac reads the checkout until it follows")


def kit_snapshot(kit):
    """Whether the toolkit sent is a snapshot of its checkout's working tree rather than its HEAD."""
    return bool(kit) and kit["commit"] != kit.get("head", kit["commit"])


def toolkit_identity(kit, commit):
    """A receipt's toolkit: the commit that ran, a snapshot when its checkout had changes, the HEAD it
    was made on, and the checkout's HEAD beside it, another commit only when origin/main was sent in its
    place (followed). The toolkit's own project runs as its own commit."""
    if not kit: return {"toolkit": commit}
    head = kit.get("head", kit["commit"])
    return {"toolkit": kit["commit"], "toolkitHead": head, "toolkitCheckoutHead": kit.get("checkoutHead", head),
            "toolkitSnapshot": kit_snapshot(kit)}


def moved_trees(root, offered):
    """The trees that work this Mac admitted after offering it to another Mac would read in place of what it
    sent, as [(checkout, commit sent, what, the changes)]: a run here reads the checkout's working tree as it is
    when the run starts, and that tree is no longer the commit sent. Empty for work for
    which nothing was sent, which runs the tree as it is."""
    sent = offered.sent if offered is not None else {}
    if sent.get("commit") is None: return []
    # The toolkit's tree too, which goes as a snapshot of its own when its checkout has changes. When
    # origin/main went in place of the checkout's HEAD (followed), a run here reads the checkout, as any run
    # here does, so the tree it must still hold is that HEAD's.
    kit = sent.get("kit") or {}
    kept = kit.get("checkoutHead") or kit.get("commit")
    moved = []
    for checkout, commit, what in [(root, sent["commit"], "working tree"),
                                   *([(TOOLKIT_ROOT, kept, "toolkit's working tree")] if kit else [])]:
        now, _head = snapshot(checkout)
        if git(checkout, "rev-parse", f"{now}^{{tree}}") == git(checkout, "rev-parse", f"{commit}^{{tree}}"): continue
        moved.append((checkout, commit, what, git(checkout, "diff", "--name-status", "--no-renames", commit, now)))
    return moved


def changed_since(root, offered):
    """Why work this Mac admitted after offering it to another Mac would not run what it sent, or None
    (moved_trees). A lane or a `qk admit` command then runs here from what it sent (sent_tree), and a lane whose
    toolkit alone changed with the toolkit it sent (sent_toolkit)."""
    moved = moved_trees(root, offered)
    return moved_reason(moved[0]) if moved else None


def moved_reason(move):
    """What changed in one of moved_trees's trees after it was sent, with the changed paths."""
    _checkout, commit, what, changes = move
    return (f"the {what} changed after {commit[:12]} was sent to another Mac, and a run here would read "
            f"the changed tree, not what was sent:\n{changes}")


# The prefix of the temporary directory in which `qk admit` runs a command from what it sent (sent_tree).
SENT_TREE_PREFIX = "eng-sent-"


def add_worktree(repository, path, commit):
    """A detached worktree of repository at commit, made at path: (repository, path, its private Git directory)."""
    git(repository, "worktree", "add", "--detach", "--quiet", str(path), commit,
        variables=offload_host.checkout_environment(environment()))
    return repository, path, Path(git(path, "rev-parse", "--absolute-git-dir"))


def remove_worktree(repository, path, private):
    """Remove a worktree add_worktree made, and its entry in the repository, whatever it holds."""
    removed = subprocess.run(["git", "-C", str(repository), "worktree", "remove", "--force", "--force", str(path)],
                             env=environment(), capture_output=True, timeout=120)
    if removed.returncode == 0 and not path.exists(): return
    shutil.rmtree(path, ignore_errors=True)
    shutil.rmtree(private, ignore_errors=True)


@contextlib.contextmanager
def sent_tree(root, sent, toolkit_moved=False):
    """The trees `qk admit` sent to another Mac, laid out here as another Mac lays them out, for this Mac
    to run the command from once the tree here is no longer what was sent (moved_trees; historical issue 276):
    (checkout, toolkit). The checkout is a detached worktree of the project at the commit sent, in a temporary
    directory under the main checkout's name, with the toolkit beside it, where a project's relative paths to
    the toolkit find it: the toolkit's checkout itself, by a symbolic link, while its tree is still what was
    sent, and otherwise a worktree of it at that commit too (toolkit_moved). The toolkit's own project is its own
    toolkit. Both worktrees and the directory are removed when the block ends, however it ends, and files the
    command left there that Git ignores, its build products among them, go with them."""
    base = Path(tempfile.mkdtemp(prefix=SENT_TREE_PREFIX)).resolve()
    made = []
    try:
        top = Path(git(root, "rev-parse", "--show-toplevel"))
        checkout = base / checkout_name(root)
        made.append(add_worktree(top, checkout, sent["commit"]))
        toolkit = checkout
        kit = sent.get("kit")
        if kit:
            toolkit = base / checkout_name(TOOLKIT_ROOT)
            if toolkit_moved:
                made.append(add_worktree(TOOLKIT_ROOT, toolkit, kit.get("checkoutHead") or kit["commit"]))
            else:
                toolkit.symlink_to(Path(TOOLKIT_ROOT).resolve(), target_is_directory=True)
        yield checkout, toolkit
    finally:
        for repository, path, private in reversed(made): remove_worktree(repository, path, private)
        shutil.rmtree(base, ignore_errors=True)


@contextlib.contextmanager
def sent_toolkit(sent):
    """A detached worktree of the toolkit at the commit a lane taken here after sending it would read (moved_trees),
    in a new temporary directory under the toolkit's name, for a lane to run with once the toolkit's tree here is no
    longer what was sent (vocaro/queuekeeper#33). The worktree and the directory are removed when the block ends,
    however it ends."""
    kit = sent["kit"]
    base = Path(tempfile.mkdtemp(prefix=SENT_TREE_PREFIX)).resolve()
    made = None
    try:
        made = add_worktree(TOOLKIT_ROOT, base / checkout_name(TOOLKIT_ROOT), kit.get("checkoutHead") or kit["commit"])
        yield made[1]
    finally:
        if made is not None: remove_worktree(*made)
        shutil.rmtree(base, ignore_errors=True)


def common_directory(root):
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def checkout_name(root):
    """The main checkout's directory name, from a linked worktree too."""
    common = common_directory(root)
    return common.parent.name if common.name == ".git" else Path(root).resolve().name


def origin(root, fallback=UPSTREAM):
    """The checkout's origin for another Mac's fetches, such as a policy refresh, with GitHub SSH URLs normalized to
    HTTPS and any account or token taken out of an HTTP URL: another Mac has its own credentials, and the URL is
    shown and stored there.

    Another Mac writes it into the repository that every checkout of that name there shares,
    so a path, such as a clone's origin naming the checkout it was cloned from, is refused: there it
    names another checkout, and every session's policy refresh fails until a dispatch sends a URL
    again. The fix names that checkout's own origin, when it has a URL, or
    fallback. The refusal is a RuntimeError, which send makes Unavailable."""
    try: url = git(root, "config", "--get", "remote.origin.url")
    except RuntimeError: return None
    if offload_host.local_url(url):
        source = Path(url[len("file://"):] if url.lower().startswith("file://") else url)
        if not source.is_absolute(): source = Path(root) / source
        try: upstream = git(source, "config", "--get", "remote.origin.url")
        except (RuntimeError, OSError): upstream = None
        upstream = fallback if not upstream or offload_host.local_url(upstream) else without_account(upstream)
        raise RuntimeError(f"{root}'s origin is {url}, a path on this Mac, from which another Mac cannot fetch the "
                           f"policy; set it with `git -C {shlex.quote(str(root))} remote set-url origin {upstream}` "
                           "and send the work again")
    return "https://github.com/" + url[len("git@github.com:"):] if url.startswith("git@github.com:") else \
        without_account(url)


def without_account(url):
    """url without the account, password or token an HTTP one may hold before its host."""
    return re.sub(r"^(https?://)[^/@]*@", r"\1", url, flags=re.IGNORECASE)


def project_origin(root):
    """The origin another Mac's checkout of the project at root is given, or None when it has none another Mac can
    fetch from (vocaro/queuekeeper#677). Most work fetches nothing, so it goes without one, and a path is said. A
    policy reader in this checkout fetches before anything runs, so then the work is not sent: the RuntimeError,
    which execute makes Unavailable, says why, and an automatic offer runs on this Mac."""
    needed = plugins.policy_reader_in(root)
    try: found = origin(root, "URL")
    except RuntimeError as path:
        if needed: raise RuntimeError(f"{path}, or run it on this Mac with --here") from path
        print(f"remote: the checkout on another Mac gets no origin, so a command that fetches from it fails there; "
              f"run that with `qk admit --here`: {path}", file=sys.stderr, flush=True)
        return None
    if found is None and needed:
        raise RuntimeError(f"{root} has no origin, from which the project's policy reader fetches on another Mac; add "
                           "one with `git remote add origin URL`, or run it on this Mac with --here")
    return found


def developer_directory():
    """The location a plugin selects its platform's toolchain at on this Mac, or None: what a dispatch and `qk doctor`
    pass on (plugins.SELECTED_LOCATION). The core knows no toolchain of its own."""
    return plugins.selected_location()


def dispatch_match(location):
    """What another Mac must match for work sent from here (plugins.DISPATCH_MATCH), for the plan's "matches", and
    what this Mac itself read for each of them, which its receipt records as the sending Mac's."""
    matches = plugins.dispatch_matches(location)
    return matches, {name: value for match in matches for name, value in (match.get("expected") or {}).items()}


def host_program(extended=False):
    """The text of the host program (offload_host.py), whole. With extended, the code plugins add to it
    (plugins.HOST_EXTENSIONS) goes in before its last statement, which chooses what to run by the request, so that
    what a plugin's code registers (offload_host.REAPERS) is there when the request is answered. A request that no
    plugin's code answers is sent the program as it is."""
    source = Path(offload_host.__file__).read_text()
    added = [text for _name, text in plugins.host_extensions()] if extended else []
    if not added: return source
    last = source.rindex('\nif __name__ == "__main__":')
    return source[:last] + "\n\n" + "\n\n".join(added) + "\n" + source[last:]


# The line a host program's Python writes on standard error before it runs it, by which ask and execute tell a program
# that failed from a Mac with no Python to run it.
HOST_STARTED = "queuekeeper: host program started"


def host_command(source, request, *, announce=False, python="python3"):
    """Compress the self-contained host program before the login shell's second quoting layer.
    The request remains the next argument, and standard input remains the dispatch control channel. With announce,
    a Python new enough for a host program, 3.9, writes HOST_STARTED before it runs it, from a line of its own: a
    traceback from Python 3.13 or newer quotes the line that failed, which must not repeat it."""
    packed = base64.b64encode(zlib.compress(source.encode("utf-8"), level=9)).decode("ascii")
    program = f"exec(__import__('zlib').decompress(__import__('base64').b64decode({packed!r})).decode('utf-8'))"
    if announce:
        program = (f"__import__('sys').version_info >= (3, 9) and print({HOST_STARTED!r}, file=__import__('sys').stderr, "
                   f"flush=True)\n{program}")
    return shlex.join([python, "-c", program, request])


# What offload_host.py runs for a plan and for a reattach: the two requests that are sent only their part of it.
PLAN_ENTRIES = ("main", "reattach")


@functools.lru_cache(maxsize=4)
def plan_program(source, entries=PLAN_ENTRIES):
    """The part of offload_host.py, source, that a plan or a reattach runs: the file with every function and class
    that entries never reach left out, a blank line in place of each of its lines, so that a traceback from another
    Mac names the file's own lines. A plan's JSON carries project metadata, pins and leases and has no fixed size,
    and the whole file with it had 205 bytes left of the half of an ssh packet kept for the command
    (vocaro/queuekeeper#216); a dispatch runs about a third of the file. The questions (`capacity`, `screen`,
    `admissionsNow`, `leftovers` and the rest) are short requests and are sent the whole file (ask).

    Whole comment lines are also blanked in the part sent, preserving the original source line numbers.
    What is kept is everything at the file's top level except its introductory docstring, functions and classes,
    and each function or class whose name is read, directly or through another kept one, by entries or by those statements. The file's
    last statement, which chooses what to run by the request, is kept and is no reader: of its branches a plan and
    a reattach take only entries'. Names are the whole of it because the file imports nothing of the toolkit and
    looks nothing up by a computed name. A source without entries, or one Python cannot parse, goes whole."""
    try: tree = ast.parse(source)
    except (SyntaxError, ValueError): return source
    named = lambda node: {part.id for part in ast.walk(node) if isinstance(part, ast.Name)}
    definitions, wanted = {}, list(entries)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): definitions[node.name] = node
        elif node is not tree.body[-1] or not isinstance(node, ast.If): wanted.extend(named(node))
    if not all(entry in definitions for entry in entries): return source
    kept = set()
    while wanted:
        name = wanted.pop()
        if name in definitions and name not in kept:
            kept.add(name)
            wanted.extend(named(definitions[name]))
    lines = source.splitlines(keepends=True)
    # The module's introductory documentation is for readers of the checkout, not the running host program.
    # Blank its lines too, retaining traceback line numbers and space for larger dispatch plans.
    if (ast.get_docstring(tree) is not None and tree.body[1].lineno > tree.body[0].end_lineno
            and "__doc__" not in named(tree)):
        for index in range(tree.body[0].lineno - 1, tree.body[0].end_lineno):
            lines[index] = "\n" if lines[index].endswith("\n") else ""
    for name, node in definitions.items():
        if name in kept: continue
        first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        # The comment directly above a function is about it, and goes with it.
        while first > 1 and lines[first - 2].startswith("#"): first -= 1
        for index in range(first - 1, node.end_lineno):
            lines[index] = "\n" if lines[index].endswith("\n") else ""
    # Remove only actual, whole-line comments, not a '#' inside an embedded script or other string.
    # The receiver still reports the original file's line numbers.
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT and not token.line[:token.start[1]].strip():
            index = token.start[0] - 1
            lines[index] = "\n" if lines[index].endswith("\n") else ""
    return "".join(lines)


def login(script):
    """Have another Mac's login shell run script, so its PATH is Terminal's, Homebrew's included."""
    return f'exec "$SHELL" -l -c {shlex.quote(script)}'


def ssh(host, script, **options):
    """Run script in host's login shell. When ssh's captured words say the name did not resolve or answered
    with another key, ssh logged in nowhere and nothing ran, so another Mac that macOS renamed is looked
    for (rediscover) and, once found, script runs there: every connection finds it, not only those after
    reachable(), such as a foreground lane's and `qk remote foreground`'s."""
    run = lambda: subprocess.run([*SSH, *moved(host), host, login(script)], env=environment(), **options)
    if UNANSWERED is not None and host in UNANSWERED and options.get("capture_output"):
        said = f"ssh: connect to host {host} port 22: not tried again, as it gave no answer earlier in this run"
        return subprocess.CompletedProcess([*SSH, host], 255, b"" if not options.get("text") else "",
                                           said.encode() if not options.get("text") else said)
    done = run()
    if done.returncode == 255 and host not in RENAMED and renamed_failure(done.stderr) and rediscover(host):
        done = run()
    if UNANSWERED is not None and done.returncode == 255 and options.get("capture_output") and not OTHER_KEY.search(
            str(last_line(done.stderr) or "")) and OFFLINE.search(str(last_line(done.stderr) or "")):
        UNANSWERED[host] = time.monotonic()
    return done


# Another Mac that gave no answer to ssh in this process, by its SSH destination, once a command that reads every Mac
# of the farm in turn (`qk doctor`) asks for it with remember_unanswered(); None otherwise, as in a worker that asks
# the Macs again within reprobe()'s seconds. A Mac away costs one connect timeout in such a command, not one for each
# of the readings that follow (vocaro/queuekeeper#207).
UNANSWERED = None


def remember_unanswered():
    """From now on in this process, ssh that captures its output is not tried again on a Mac that gave no answer."""
    global UNANSWERED
    if UNANSWERED is None: UNANSWERED = {}


def renamed_failure(said):
    """Whether ssh's own words, said, are those of a name that a rename may explain: one that did not
    resolve, or that answered with another key than the one known_hosts holds for it."""
    line = last_line(said) if isinstance(said, str) else None
    return bool(line and (re.search(r"Could not resolve hostname", line) or OTHER_KEY.search(line)))


def send(root, host, repository, commit, advertised=None, sends=None):
    """Push one commit by name to a bare repository on another Mac, without the push hooks:
    this is no publication, and a pre-push hook would run the gates this offloads. Return the push's
    record, which sends, a list, also gets before the push starts, so that a push that fails or is
    stopped leaves its record: its exit status and seconds, what its lines say it cost (pushed), its
    lines (said) beyond the progress and the ref's report, which it prints, and Git's push.negotiate
    setting, unset by default.

    advertised is what the repository there said its checkouts hold before the push
    (offload_host.advertise), or None when it said nothing. Git sends only what another Mac lacks
    of the commits it advertises that this Mac has too, so the push is warm when this Mac has one
    of them and cold, sending the commit's whole history, when it has none.

    Sessions that send one commit at once race for its ref, and the push that loses fails with
    "reference already exists" (RACED). The commit is then there all the same, so that push has sent
    it, once another Mac names it by the pushed ref or by a checkout's (holds). The winner's
    dispatch may already have placed it, deleting the pushed ref, and not yet named it as a
    checkout's; the push is then made again, up to RACE_PUSHES in all, and the record's attempts says
    how many it took and raced what the earlier ones said. A ref that names
    another commit, or a failure that is no race, stops the send.
    A push still running after SEND_TIMEOUT seconds, or when a stop is requested, ends with
    everything it started, and nothing of it enters another Mac's repository."""
    variables = {**environment(), "GIT_SSH_COMMAND": shlex.join([*SSH, *moved(host)])}
    known = advertised is not None and "commits" in advertised
    have = held(root, advertised["commits"]) if known and advertised["commits"] else []
    record = {"repository": repository, "commit": commit, "pushNegotiate": setting(root, "push.negotiate"),
              "advertised": len(advertised["commits"]) if known else None, "held": len(have),
              "transfer": ("warm" if have else "cold") if known else "unknown"}
    if sends is not None: sends.append(record)
    began, attempt = time.monotonic(), 0
    while True:
        attempt += 1
        if attempt > 1:
            record.setdefault("raced", []).append(record["said"])
            record["attempts"] = attempt
            time.sleep(RACE_PAUSE * (attempt - 1))
        if not push_once(root, host, repository, commit, variables, record, began): return record
        raced = any(RACED.search(line) for line in record["said"])
        found = holds(root, host, repository, commit, variables)
        if found["commit"]:
            record["race"] = "another session's push of the commit took its ref first"
            print(f"remote: {host} holds {commit[:12]} all the same: {record['race']}", file=sys.stderr, flush=True)
            return record
        if found["other"]:
            raise Misconfigured(f"{host} did not receive {commit[:12]} into ~/{repository}: its ref {REF}{commit} "
                                f"names {found['other'][:12]} instead",
                                f"delete that ref with `git --git-dir ~/{repository} update-ref -d {REF}{commit}` on "
                                f"{host} and send the work again")
        if not raced or attempt >= RACE_PUSHES: break
        print(f"remote: {commit[:12]} lost the race for its ref on {host}, which names it nowhere yet "
              f"({found['seen']}); pushing it again", file=sys.stderr, flush=True)
    if raced:
        raise Misconfigured(f"{host} did not receive {commit[:12]} into ~/{repository}: each of its {attempt} pushes lost "
                            f"the race for the commit's ref to another session's push of it, and then {host} named "
                            f"it neither by that ref nor by a checkout's ({found['seen']})",
                            "send the work again, or start dispatches of one commit a few seconds apart; nothing on "
                            f"{host} needs repair")
    raise Misconfigured(f"{host} did not receive {commit[:12]} into ~/{repository} (git push exited "
                        f"{record['status']}): {(record['said'] or ['no output'])[-1]}",
                        f"repair ~/{repository} on {host}, or free space there, until the push succeeds")


def push_once(root, host, repository, commit, variables, record, began):
    """Make one of send's pushes, updating its record, and return its exit status; a push stopped or
    timed out, SEND_TIMEOUT seconds after began, raises, as send says."""
    lines, started, stop = [], time.monotonic(), None
    pushing = subprocess.Popen(["git", "-C", str(root), "push", "--no-verify", "--progress",
                                "--receive-pack=git receive-pack", f"{host}:{repository}", f"{commit}:{REF}{commit}"],
                               env=variables, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    reader = threading.Thread(target=collect, args=(pushing.stdout, lines, started), daemon=True)
    reader.start()
    try:
        while stop is None:
            try:
                pushing.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            if processes.requested() is not None: stop = "stopped"
            elif time.monotonic() - began >= SEND_TIMEOUT: stop = "timedOut"
    finally:
        # In a session of its own, a terminal's interrupt reaches only queuekeeper, which ends the push here.
        if pushing.poll() is None: end(pushing)
    # What the push started could hold its output open; its record then ends with what came so far.
    reader.join(SEND_STOP_WAIT)
    if not reader.is_alive(): pushing.stdout.close()
    record.update(pushed(list(lines)), status=pushing.returncode, seconds=round(time.monotonic() - began, 3))
    if stop: record[stop] = True
    # A push that succeeds says nothing beyond its progress unless something is worth reading, such as
    # push.negotiate's failure.
    for line in record["said"]:
        if line != "Everything up-to-date": print(f"remote: git push said: {line}", file=sys.stderr, flush=True)
    if stop == "stopped":
        raise processes.Interrupted(processes.requested(), f"while sending {commit[:12]} to {host}, before that "
                                                           "Mac started the run")
    if stop == "timedOut":
        raise Misconfigured(f"the push of {commit[:12]} into ~/{repository} on {host} did not finish in {SEND_TIMEOUT}s "
                            f"and was stopped, so nothing ran there: {sending(record)}",
                            f"see whether the link between the Macs is slow, as Wi-Fi can be, or what keeps {host} from "
                            "taking the pack, as its disk or load; a push that completes leaves what it sent there, "
                            "so the next sends only what is new")
    return pushing.returncode


def holds(root, host, repository, commit, variables):
    """What another Mac's repository names commit by, after a push of it failed: commit, whether its
    pushed ref or a checkout's (offload_host.CACHE) names it; other, the commit its pushed ref names
    instead, if any; and seen, what `git ls-remote` showed, as queuekeeper says it."""
    refs = [f"{REF}{commit}", f"{offload_host.CACHE}{commit}"]
    try:
        listed = subprocess.run(["git", "-C", str(root), "ls-remote", "--upload-pack=git upload-pack",
                                 f"{host}:{repository}", *refs], env=variables, capture_output=True,
                                text=True, timeout=REACH_SECONDS)
    except subprocess.TimeoutExpired:
        return {"commit": False, "other": None, "seen": f"`git ls-remote` did not finish in {REACH_SECONDS}s"}
    if listed.returncode:
        said = last_line(listed.stderr) or "no output"
        return {"commit": False, "other": None, "seen": f"`git ls-remote` exited {listed.returncode}: {said}"}
    named = {words[1]: words[0] for words in map(str.split, listed.stdout.splitlines()) if len(words) >= 2}
    pushed_ref = named.get(refs[0])
    return {"commit": commit in named.values(), "other": pushed_ref if pushed_ref not in (None, commit) else None,
            "seen": "; ".join(f"{ref} at {oid[:12]}" for ref, oid in sorted(named.items()))
                    or "`git ls-remote` listed neither ref"}


def collect(stream, lines, started):
    """Append each line a push writes to lines, as (seconds since started, text), when it arrives:
    Git ends a progress line with a carriage return and redraws it."""
    pending = b""
    while True:
        try: chunk = os.read(stream.fileno(), 65536)
        except (OSError, ValueError): chunk = b""
        if not chunk: break
        pending += chunk
        *complete, pending = re.split(rb"[\r\n]", pending)
        moment = round(time.monotonic() - started, 3)
        lines.extend((moment, line.decode(errors="replace").rstrip()) for line in complete if line.strip())
    if pending.strip(): lines.append((round(time.monotonic() - started, 3), pending.decode(errors="replace").rstrip()))


def end(process):
    """End a process that runs in a session of its own and everything it started: SIGTERM to its
    group, then SIGKILL to what is left of it after SEND_STOP_WAIT seconds."""
    with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=SEND_STOP_WAIT)
    except subprocess.TimeoutExpired:
        pass
    # The group outlives its leader while ssh or pack-objects runs on.
    with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def pushed(lines):
    """What a push's lines, each (seconds since it started, text), say it cost, as far as they go.

    phases: connect, from the push's start to the first line of the pack Git makes, which follows another
    Mac's ref advertisement and Git's search for what to send; pack, until Git began to write
    the pack; transfer, until it wrote the pack's last byte, which another Mac indexes as it
    arrives; and receiver, until another Mac reported the ref, which takes the rest of its indexing,
    its check that every object is there and the ref's update. A phase whose end the lines do not
    show is left out. objects and bytes are as Git reports them, the bytes to Git's rounding, and
    written as Git writes them; negotiationFailed says that push.negotiate's exchange failed and the
    push went on without it; said holds every line but the progress and the ref's report."""
    marks = [("connect", next((moment for moment, text in lines if PROGRESS.match(text)), None)),
             ("pack", next((moment for moment, text in lines if text.startswith("Writing objects")), None)),
             ("transfer", next((moment for moment, text in lines if WRITTEN.match(text)), None)),
             ("receiver", next((moment for moment, text in lines if text.startswith("To ")), None))]
    phases, previous = {}, 0.0
    for name, moment in marks:
        if moment is None or previous is None:
            previous = None
            continue
        phases[name], previous = round(moment - previous, 3), moment
    found = {"phases": phases, "negotiationFailed": any(NEGOTIATION_FAILED in text for _moment, text in lines),
             "said": [text for _moment, text in lines if not PROGRESS.match(text) and not text.startswith(("To ", " "))]}
    for _moment, text in lines:
        written, total = WRITTEN.match(text), TOTAL.match(text)
        if written:
            found.update(bytes=round(float(written.group(1)) * UNITS[written.group(2)]),
                         written=f"{written.group(1)} {written.group(2)}")
        if total: found.update(objects=int(total.group(1)), reused=int(total.group(2)))
    return found


def sending(record):
    """A push's record, as queuekeeper says it."""
    phases = ", ".join(f"{name} {seconds:.2f} s" for name, seconds in record.get("phases", {}).items())
    if record.get("objects") == 0 or "Everything up-to-date" in record.get("said", []):
        sent = "it sent nothing, the commit being there"
    else:
        sent = f"it sent {record['objects']} objects in {record.get('written', '0 bytes')}" if "objects" in record \
            else "Git reported no count of what it sent"
    advertised, have = record["advertised"], record["held"]
    commits = f"{advertised} commit{'' if advertised == 1 else 's'}"
    cache = {"warm": f"warm: another Mac's checkouts hold {commits}, "
                     + ("which this Mac has" if have == advertised == 1 else f"{have} of them here too"),
             "cold": f"cold: another Mac's checkouts hold {commits}, none of them here" if advertised
             else "cold: another Mac's checkouts hold no commit",
             "unknown": "warm or cold unknown: another Mac said nothing of what its checkouts hold"}[record["transfer"]]
    return f"{record['seconds']:.2f} s, {cache}; {sent}" + (f" ({phases})" if phases else "")


def preparing(preparation, phases, receipt):
    """What came before the work's queue, and then the queue's wait, as queuekeeper says it: preparation is
    execute's, phases another Mac's, and receipt the work's own there, which gives queueSeconds."""
    here = preparation.get("seconds", {})
    parts = [f"{label} {here[key]:.2f} s" for key, label in
             (("staging", "staging"), ("connection", "the preparing connection"), ("send", "the pushes")) if key in here]
    there = [f"{label} {phases[key]:.2f} s" for key, label in
             (("claim", "the wait for a checkout"), ("place", "placing the commits"), ("provision", "the provision lane"))
             if key in phases]
    queued = (receipt or {}).get("queueSeconds")
    return ((f"sent at the first offer, after {', '.join(parts)}; " if preparation.get("offeredAgain")
             else f"before the queue: here, {', '.join(parts)}; ")
            + f"there, {', '.join(there) or 'nothing timed'}; "
            + (f"then the queue's wait, {queued:.2f} s" if queued is not None else "its wait in the queue was not measured"))


def final_object(found):
    """The JSON object that a finished command's output ends with, or an empty one."""
    try: answered = json.loads(last_line(found.stdout))
    except (TypeError, ValueError): return {}
    return answered if isinstance(answered, dict) else {}


def setting(root, key):
    """A Git setting as the push in root reads it, or None when it is unset."""
    found = subprocess.run(["git", "-C", str(root), "config", "--get", key], capture_output=True, text=True,
                           env=environment(), timeout=60)
    return found.stdout.strip() if found.returncode == 0 else None


def held(root, commits):
    """Those of commits that root's repository holds as commits."""
    found = subprocess.run(["git", "-C", str(root), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                           input="".join(f"{commit}\n" for commit in commits), capture_output=True, text=True,
                           env=environment(), timeout=60)
    return [line.split()[0] for line in found.stdout.splitlines() if line.endswith(" commit")]


def store(root):
    return common_directory(root) / "queuekeeper/remote"


@contextlib.contextmanager
def results_lock(base, name):
    """An flock under which one dispatch of a name at a time files its results in base."""
    base.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(base / f".{name}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def preserve_results():
    """The caller's opt-in to preserving selected dispatch results on this Mac."""
    value = os.environ.get(PRESERVE_RESULTS_VARIABLE, "0")
    if value not in {"0", "1"}:
        raise ValueError(f"{PRESERVE_RESULTS_VARIABLE} must be 0 or 1, got {value!r}")
    return value == "1"


def release_results(root, lane, dispatch):
    """Release a private dispatch's preservation under the same lock as filing and pruning; delete no results."""
    if any(not part or part in {".", ".."} or Path(part).name != part for part in (lane, dispatch)):
        raise ValueError("lane and dispatch must each name one directory")
    base = (Path(root) / ".build/queuekeeper/remote").resolve()
    run = base / DISPATCHES / lane / dispatch
    with results_lock(base, lane):
        if run.resolve() != run or not run.is_dir():
            raise ValueError(f"no private dispatch directory {run}")
        marker = run / PRESERVE_RESULTS
        if not os.path.lexists(marker):
            print(f"remote: {run} was not preserved; ordinary state-based cleanup already applies")
            return 0
        marker.unlink()
        print(f"remote: released preservation of {run}; ordinary state-based cleanup applies on a later dispatch")
    return 0


def file_results(base, name, dispatch, staging=None, receipt=None, latest=True, preserve=None):
    """Keep a dispatch's results in a directory of their own under base/DISPATCHES/NAME/, named for
    the dispatch, and return it: staging's, moved there whole, or, for a dispatch that ran nothing,
    one that holds its receipt alone. With latest, base/NAME becomes a copy of them too, its files
    linked to the dispatch's own, in place of the previous dispatch's at once, and each earlier
    dispatch of the name that superseded says is done with goes, named as it goes: no age or count
    decides it. A caller selecting preservation marks its private directory
    under the same lock, before another dispatch may consider pruning it.

    Dispatches of one name file their results in turn. Two that each removed base/NAME and renamed
    their own into its place could interleave, and the second rename then failed with "Directory not
    empty" (Errno 66) and left that dispatch's results unfiled."""
    if preserve is None: preserve = preserve_results()
    with results_lock(base, name):
        runs = base / DISPATCHES / name
        runs.mkdir(parents=True, exist_ok=True)
        own, count = runs / dispatch, 1
        while own.exists():
            count += 1
            own = runs / f"{dispatch}.{count}"
        if staging is not None:
            # Mark before the rename: even a sender that dies immediately afterwards leaves selected
            # results preserved, including a passing receipt already returned in staging.
            if preserve: (staging / PRESERVE_RESULTS).touch()
            staging.rename(own)
        else:
            own.mkdir()
            if preserve: (own / PRESERVE_RESULTS).touch()
        if receipt is not None: (own / "source.json").write_text(json.dumps(receipt, indent=2) + "\n")
        if preserve:
            release = shlex.join(["qk", "remote", "release-results", name, own.name])
            print(f"remote: preserving {own}; after archiving it, release with `{release}`", file=sys.stderr, flush=True)
        if latest:
            fresh, previous = (base / f".{name}.{os.getpid()}.{part}" for part in ("latest", "previous"))
            for path in (fresh, previous): shutil.rmtree(path, ignore_errors=True)
            shutil.copytree(own, fresh, copy_function=os.link)
            with contextlib.suppress(FileNotFoundError): (base / name).rename(previous)
            fresh.rename(base / name)
            shutil.rmtree(previous, ignore_errors=True)
            for old in sorted(runs.iterdir()):
                if old == own or not superseded(old): continue
                shutil.rmtree(old, ignore_errors=True)
                print(f"remote: removed {old}: it passed, and {own.name} has filed its results since", file=sys.stderr,
                      flush=True)
    return own


def superseded(run):
    """Whether a dispatch's directory may go once a later dispatch of its name has filed its results as the latest
    (file_results), by its state alone: its receipt says its work passed, and the process that sent it, which its
    name ends with, has ended, so that nothing still files or reads it (lane_report reads its own after filing). A
    failed, stopped or unmeasured dispatch, one that only prepared, a lost one with no receipt, and anything that
    cannot be read stay until the worktree goes: they are what a session diagnoses."""
    if os.path.lexists(run / PRESERVE_RESULTS): return False
    process = run.name[17:].split(".")[0] if run.name[16:17] == "-" else ""
    if not process.isdigit() or lane_wait.alive(int(process)): return False
    try: receipt = json.loads((run / "source.json").read_text())
    except (OSError, ValueError): return False
    return run_passed(receipt)


def run_passed(receipt):
    """Whether a run's receipt, a dispatch's or one kept by commit, says its work passed."""
    result = receipt.get("result") if isinstance(receipt, dict) else None
    if not isinstance(result, dict) or result.get("exitStatus") != 0 or result.get("stopped"): return False
    if result.get("stage", "work") != "work" or result.get("outcome", "passed") != "passed": return False
    return count_history.lane_receipt(receipt).get("outcome", "passed") == "passed"


def passed(root, lane, revision="HEAD"):
    """The receipt of a passing run of the whole lane at exactly revision's commit, kept by commit in the
    repository's Git directory, or None: a run on another Mac, whose ranOn is `second Mac`, or
    `build host` in a receipt written before historical issue 58, or a run on this Mac in any worktree
    of the repository, whose ranOn is `this Mac` (keep_here, historical issue 198). The receipt is the
    last such run's, on any Mac, so a later failure at the commit replaces a pass.

    A snapshot's run never counts, for HEAD or for the snapshot itself: no branch holds it. Nor
    does a run on a snapshot of the toolkit's working tree, nor a group's serial reference."""
    commit = git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    try:
        receipt = json.loads((store(root) / commit / f"{lane}.json").read_text())
    except (OSError, ValueError):
        return None
    # A run on this Mac counts by its judged verdict, which a zero exit that ran too few tests is not.
    return receipt if count_history.passing(receipt, commit, lane, HERE) else None


# A receipt's ranOn for a run on this Mac, as cli.placement writes it.
HERE = "this Mac"
# The working-changes digest config.source_identity gives a checkout with none.
CLEAN = hashlib.sha256().hexdigest()


# The most of a run's results/ kept by commit beside its receipt; a run that wrote more keeps them only in its
# dispatch's or checkout's results, and says so. A landing gate's iOS shards keep about 1 MB.
KEPT_RESULTS_LIMIT = 64 * 1024 * 1024


def kept_results(kept, lane):
    """Where the store keeps, beside the lane's receipt at a commit, what its run wrote in results/."""
    return kept / f"{lane}.results"


def kept_attempts(kept, lane):
    """Where the store keeps, beside the lane's receipt at a commit, the results of the lane's earlier runs there:
    a numbered folder for each, ATTEMPT/receipt.json and ATTEMPT/results/, numbered from 1 in the order they ran
    (keep_attempt). A rerun at the same commit appends an attempt in place of replacing the earlier run's."""
    return kept / f"{lane}.attempts"


def attempts(folder):
    """The numbered attempts in a lane's attempts folder (kept_attempts), as [(number, folder)], oldest first."""
    try: found = [(int(path.name), path) for path in Path(folder).iterdir()
                  if path.name.isdigit() and path.is_dir() and not path.is_symlink()]
    except OSError: return []
    return sorted(found)


def keep_attempt(kept, lane):
    """Move the lane's kept results at a commit, with the receipt that names them, into the next numbered attempt
    (kept_attempts), so that the run replacing them leaves them readable. Two runs keeping at once each take a number
    of their own; one that finds the results already moved keeps nothing."""
    folder = kept_results(kept, lane)
    if not folder.is_dir() or folder.is_symlink(): return None
    base = kept_attempts(kept, lane)
    base.mkdir(exist_ok=True)
    number = (attempts(base) or [(0, None)])[-1][0] + 1
    while True:
        own = base / str(number)
        try:
            own.mkdir()
            break
        except FileExistsError:
            number += 1
    with contextlib.suppress(OSError): shutil.copy2(kept / f"{lane}.json", own / "receipt.json")
    try: folder.rename(own / "results")
    except OSError:
        shutil.rmtree(own, ignore_errors=True)
        return None
    return own


def kept_runs(folder):
    """Every run's kept results at one commit, for a folder all_kept_results lists, as [(attempt, results folder)],
    oldest first: each earlier attempt's (keep_attempt), then the latest run's, whose number follows theirs. A run
    kept before attempts were kept is attempt 1, and each run before it is lost."""
    lane = kept_lane(folder)
    earlier = attempts(kept_attempts(folder.parent, lane))
    runs = [(number, own / "results") for number, own in earlier if (own / "results").is_dir()]
    latest = kept_results(folder.parent, lane)
    if latest.is_dir() and not latest.is_symlink():
        runs.append(((earlier[-1][0] if earlier else 0) + 1, latest))
    return runs


def pruned_runs(base, lane):
    """How many of a lane's runs in a store (store(root)) kept results that are gone now, which pruning
    (KEPT_RESULTS_RULE) or a hand removal took: a receipt, which is never pruned, that names keptResults beside no
    results folder. The per-test outcomes of these runs can no longer be read (`qk apple results history` says so). A
    receipt that cannot be read is not counted."""
    gone = 0
    if not Path(base).is_dir(): return gone
    for commit in Path(base).iterdir():
        if commit.name.startswith(".") or not commit.is_dir() or commit.is_symlink(): continue
        receipts = [(commit / f"{lane}.json", kept_results(commit, lane))]
        receipts += [(own / "receipt.json", own / "results") for _, own in attempts(kept_attempts(commit, lane))]
        for receipt, results in receipts:
            try: named = json.loads(receipt.read_text()).get("keptResults")
            except (OSError, ValueError, AttributeError): continue
            if named and not results.is_dir(): gone += 1
    return gone


def kept_lane(folder):
    """The lane of a LANE.results or LANE.attempts folder."""
    name = Path(folder).name
    for suffix in (".results", ".attempts"):
        if name.endswith(suffix): return name[:-len(suffix)]
    return name


def kept_folders(folder):
    """A folder all_kept_results lists and, for LANE.results, its sibling LANE.attempts when there is one: all that
    is kept of the lane's results at that commit."""
    beside = kept_attempts(folder.parent, kept_lane(folder))
    return [folder] + ([beside] if beside != folder and beside.is_dir() and not beside.is_symlink() else [])


# The rule by which qk disk reclaims kept results, by state alone, never by age or count
# (historical issue 571; results_past_rule). Receipts are never pruned: they are small, and release workflows,
# checkpoints and `qk remote passed` read them.
KEPT_RESULTS_RULE = ("removes a run's results once it passed, a later commit's results for its lane are kept and the "
                     "process that kept them has ended, keeps those of a failed or unmeasured run, and never removes "
                     "a receipt")


def kept_results_at(folder):
    """When a commit's LANE.results/ or LANE.attempts/ was kept: its receipt's time, which keep replaces with it, else its own."""
    receipt = folder.parent / (kept_lane(folder) + ".json")
    try: return receipt.stat().st_mtime
    except OSError: return folder.stat().st_mtime


def all_kept_results(base):
    """Every LANE.results/ in a store, as {LANE: [folder, newest first]}, and every LANE.attempts/ at a commit whose
    latest run's results are not there, so that earlier attempts there are read and pruned too (kept_runs, kept_folders)."""
    found = {}
    if not Path(base).is_dir(): return found
    for commit in Path(base).iterdir():
        if commit.name.startswith(".") or not commit.is_dir() or commit.is_symlink(): continue
        for folder in commit.glob("*.results"):
            if folder.is_dir() and not folder.is_symlink():
                found.setdefault(kept_lane(folder), []).append(folder)
        for folder in commit.glob("*.attempts"):
            lane = kept_lane(folder)
            if folder.is_dir() and not folder.is_symlink() and not kept_results(commit, lane).is_dir() \
                    and any((own / "results").is_dir() for _, own in attempts(folder)):
                found.setdefault(lane, []).append(folder)
    for lane, folders in found.items():
        folders.sort(key=lambda folder: (kept_results_at(folder), folder.parent.name), reverse=True)
    return found


def run_place(results):
    """For a run's results folder that kept_runs names: its commit's directory in the store, its lane, and the
    receipt of that run."""
    if results.name == "results":  # COMMIT/LANE.attempts/N/results; a latest run's is COMMIT/LANE.results
        return results.parents[2], kept_lane(results.parents[1]), results.parent / "receipt.json"
    lane = kept_lane(results)
    return results.parent, lane, results.parent / f"{lane}.json"


def done_with(results):
    """Whether a run's kept results may go once a later commit's results for its lane are kept (results_past_rule),
    by its receipt: the run passed, and the process that kept it, keptByProcess, has ended, so that nothing still
    reads them as its own. A failed, stopped or unmeasured run, one whose receipt cannot be read and one that names
    no process stay."""
    try: receipt = json.loads(run_place(results)[2].read_text())
    except (OSError, ValueError): return False
    process = receipt.get("keptByProcess") if isinstance(receipt, dict) else None
    return type(process) is int and process > 0 and not lane_wait.alive(process) and run_passed(receipt)


def results_past_rule(base):
    """The runs' results folders in a store (store(root)) that KEPT_RESULTS_RULE removes. A commit is later than
    another for a lane when the lane's receipt there was kept after it, whatever their history."""
    past = []
    for folders in all_kept_results(base).values():
        later = False
        for folder in folders:  # newest first
            if later: past += [results for _, results in kept_runs(folder) if done_with(results)]
            later = later or folder.name.endswith(".results")
    return past


def prune_results(base):
    """Remove the runs' results that KEPT_RESULTS_RULE removes, leaving every receipt, and return their paths. Each
    is judged again under the lock keep holds, so that a run kept there meanwhile keeps its own."""
    pruned = []
    for results in results_past_rule(base):
        with results_lock(Path(base), run_place(results)[1]):
            if not done_with(results): continue
            shutil.rmtree(results, ignore_errors=True)
        if not results.exists(): pruned.append(results)
    return pruned


def prune_results_main(checkout, dry_run=False):
    """qk remote prune-results [CHECKOUT]: reclaim the repository's kept results by KEPT_RESULTS_RULE."""
    base = store(Path(checkout).resolve())
    if dry_run:
        gone = results_past_rule(base)
        for folder in gone: print(f"would prune {folder}")
    else:
        gone = prune_results(base)
        for folder in gone: print(f"pruned {folder}")
    print(f"{len(gone)} kept results {'past' if dry_run else 'pruned by'} the rule, which {KEPT_RESULTS_RULE}, in {base}")
    return 0


def keep(kept, lane, receipt, results=None):
    """Keep receipt as the lane's at the commit whose directory in the store is kept: whole or not at all,
    for a reader beside a run of the lane at this commit that ends at once. With results, the run's
    results/ folder, what it holds is kept beside it, in LANE.results/ (kept_results), in place of an
    earlier run's, and the receipt's keptResults names it: per-test lines and times that another Mac's
    checkout slot or the next run here would overwrite. An earlier run's kept
    results, with its receipt, become an attempt of their own (keep_attempt), so that a rerun at one
    commit adds to the per-test history rather than replacing it (vocaro/queuekeeper#2). A run that wrote
    nothing there, or more than KEPT_RESULTS_LIMIT, keeps none of its own. With results kept, keptByProcess
    is this process, whose end pruning waits for (done_with)."""
    kept.mkdir(parents=True, exist_ok=True)
    folder, pid = kept_results(kept, lane), os.getpid()
    fresh = kept / f".{lane}.results.{pid}"
    shutil.rmtree(fresh, ignore_errors=True)
    files = [path for path in Path(results).rglob("*") if path.is_file() and not path.is_symlink()] \
        if results is not None and Path(results).is_dir() else []
    size = sum(path.stat().st_size for path in files)
    if files and size <= KEPT_RESULTS_LIMIT:
        try:
            for path in files:
                (fresh / path.relative_to(results)).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, fresh / path.relative_to(results))
            receipt = {**receipt, "keptResults": folder.name, "keptByProcess": pid}
        except OSError as error:
            shutil.rmtree(fresh, ignore_errors=True)
            print(f"remote: {lane}'s results were not kept by commit in {folder}: {error}", file=sys.stderr, flush=True)
    elif files:
        print(f"remote: {lane}'s results, {size} bytes, are more than the {KEPT_RESULTS_LIMIT} kept by commit, so "
              f"they stay only in {results}", file=sys.stderr, flush=True)
    partial = kept / f".{lane}.json.{pid}"
    partial.write_text(json.dumps(receipt, indent=2) + "\n")
    # The receipt goes in before its results, so that no results stand beside an earlier run's receipt, by which
    # pruning would judge them.
    with results_lock(kept.parent, lane):
        count_history.retain_environment_counts(kept, lane, receipt)
        keep_attempt(kept, lane)
        partial.replace(kept / f"{lane}.json")
        if fresh.is_dir(): fresh.rename(folder)


def keep_here(root, lane, receipt, status, whole=True, results=None):
    """Keep a judged run of the whole lane on this Mac by commit in the repository's Git directory, beside
    another Mac's, and return its path, or None when it is no commit's run. Every worktree reads it
    there, as a release, a checkpoint and `qk remote passed` do: the merge queue's gate on this Mac ran
    in the queue's own checkout, whose receipt no session's checkout reads and the next round replaces
    (historical issue 198).

    It is kept only as a run on another Mac is: the whole lane, with no arguments, --expect or --serial
    (whole), at the checkout's commit with no working changes, by a toolkit with none, and run for this
    Mac, not for a Mac that sent it (DISPATCHER), which keeps the receipt itself. status is the lane's
    judged status, 0 only for a pass. A run with no verdict, interrupted or past its timeout, is not
    kept, and leaves what the store holds. results is the run's results/, kept beside the receipt (keep)."""
    if not whole or receipt.get("arguments") or receipt.get("ranOn") != HERE or os.environ.get(DISPATCHER):
        return None
    project, toolkit = receipt.get("project") or {}, receipt.get("toolkit") or {}
    commit = project.get("revision")
    if not isinstance(commit, str) or not commit or project.get("workingChangesSHA256") != CLEAN \
            or toolkit.get("workingChangesSHA256") != CLEAN:
        return None
    kept = {"ranOn": HERE, "mac": receipt.get("mac"), "checkout": str(Path(root).resolve()), "commit": commit,
            "head": commit, "snapshot": False, "toolkit": toolkit.get("revision"),
            "toolkitHead": toolkit.get("revision"), "toolkitCheckoutHead": toolkit.get("revision"),
            "toolkitSnapshot": False, "lane": lane, "arguments": [],
            "result": {"exitStatus": status, "outcome": receipt.get("outcome"), "stopped": False,
                       "receipt": receipt,
                       # As a dispatched run's result has it, the command's own time (cli.py's workSeconds).
                       **({"phases": {"work": receipt["workSeconds"]}} if isinstance(receipt.get("workSeconds"), (int, float)) else {})}}
    try:
        directory = store(root) / commit
        keep(directory, lane, kept, results)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"remote: {lane}'s result at {commit[:12]} was not kept by commit, so other worktrees cannot read "
              f"it: {error}", file=sys.stderr, flush=True)
        return None
    return directory / f"{lane}.json"


def held_to_history(root, lane, receipt, declared=(), falls=None):
    """Fail a whole lane's pass on another Mac, in its dispatch's receipt, that executed fewer tests than the lane's
    last passing whole run on main on that Mac, or on any Mac where it has none (count_history.dropped), saying why: its result's exitStatus becomes 2
    and the lane's own receipt says failed, with the reason under error, so that it is kept and returned as a failure.
    declared holds the falls that trailers declare for the lanes that ran within it (dispatched_lanes), and falls is
    given its own, as count_history.dropped takes them."""
    result = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    if result.get("exitStatus") != 0 or result.get("stopped") or result.get("stage", "work") != "work": return
    inner = count_history.lane_receipt(receipt)
    if not inner: return
    why = count_history.dropped(root, store(root), lane, {**inner, "project": {"revision": receipt.get("commit")}},
                                HERE, say=lambda words: print(f"remote: {words}", file=sys.stderr, flush=True),
                                declared=declared, falls=falls)
    if why is None: return
    print(f"queuekeeper: {why}", file=sys.stderr, flush=True)
    result["exitStatus"] = 2
    inner.update(outcome="failed", error=why)


def hand_up_lane(lane, receipt, *, group=False, serial=False):
    """Send a nested lane's receipt with the enclosing dispatch's results, even when it wrote no results."""
    outer = os.environ.get(parallel.RESULTS_VARIABLE)
    if not outer: return
    try:
        directory = Path(outer) / lane
        directory.mkdir(parents=True, exist_ok=True)
        prefix = count_history.GROUP_RECEIPT_PREFIX if group else count_history.LANE_RECEIPT_PREFIX
        path = directory / f"{prefix}{uuid.uuid4().hex}.json"
        path.write_text(json.dumps({"serial": serial, "receipt": receipt}) + "\n")
    except OSError as error:
        print(f"remote: {lane}'s receipt could not be copied into {outer}: {error}", file=sys.stderr, flush=True)


def group_held_to_history(root, config, store_path, group, inner, commit, declared=None, falls=None):
    """Judge the passed members of a group that ran for this Mac. Return the names whose counts fell. declared(name)
    gives the falls that trailers declare for the lanes that ran within the member name, and falls is given the
    members' own, as count_history.dropped takes them."""
    failed = []
    members = inner.get("lanes") or {}
    lanes = config["lanes"]
    for name in lanes[group]["parallel"]:
        member = members.get(name, {})
        if member.get("status") != 0 or member.get("outcome") != "passed" or lanes[name].get("exactTests"):
            continue
        why = count_history.dropped(root, store_path, name, {
            "mac": inner.get("mac"), "project": {"revision": commit}, "tests": count_history.member_tests(member)
        }, HERE, say=lambda words: print(f"remote: {words}", file=sys.stderr, flush=True), group=group,
            declared=declared(name) if declared else (), falls=falls)
        if why is not None:
            print(f"queuekeeper: {group}: {why}", file=sys.stderr, flush=True)
            member.update(status=2, outcome="failed", error=why)
            failed.append(name)
    if failed:
        inner.update(exitStatus=1, outcome="failed", error=members[failed[0]]["error"])
    return failed


def dispatched_lanes(root, config, store_path, receipt, staging, returned, falls=None):
    """Judge a dispatch's group and nested lanes. Return the nested passes eligible to keep by commit. falls, a list,
    is given the falls that trailers declare for the lanes that ran directly within the dispatched lane, or for its
    members when it is a group, which explain a fall of its own total (count_history.dropped). A lane nested deeper
    tells the lane it ran within, by the folder its receipt came back in, and so is judged before it."""
    result = receipt["result"]
    inner = count_history.lane_receipt(receipt)
    if result.get("exitStatus") != 0 or result.get("stopped") or result.get("stage", "work") != "work" or not inner:
        return []
    group = receipt["lane"]
    commit = receipt["commit"]
    lanes = config.get("lanes", {})
    if falls is None: falls = []
    if lanes.get(group, {}).get("parallel"):
        failed = group_held_to_history(root, config, store_path, group, inner, commit, falls=falls)
        for member in failed:
            path = staging / "lanes" / f"{member}.json"
            if path.is_file():
                saved = json.loads(path.read_text())
                saved.update({key: inner["lanes"][member][key] for key in ("status", "outcome", "error")})
                path.write_text(json.dumps(saved, indent=2) + "\n")
        if failed: result["exitStatus"] = 1

    passes = []
    # The declared falls of each nested lane or group, by the folder of results it ran with.
    told = {}
    def within(folder):
        return [each for inside, found in told.items() if inside.parent == folder for each in found]
    for file in sorted(returned, key=lambda file: -len(Path(file).parts)):
        relative = Path(file)
        prefix = relative.name
        is_group = prefix.startswith(count_history.GROUP_RECEIPT_PREFIX)
        if not file.startswith(RESULTS) or not (is_group or prefix.startswith(count_history.LANE_RECEIPT_PREFIX)):
            continue
        name = relative.parent.name
        lane = lanes.get(name)
        if lane is None or bool(lane.get("parallel")) != is_group: continue
        path = staging / relative
        try: nested = json.loads(path.read_text())
        except (OSError, ValueError): continue
        nested_inner = nested.get("receipt") if isinstance(nested, dict) else None
        if not isinstance(nested_inner, dict) or (nested_inner.get("project") or {}).get("revision") != commit:
            continue
        # A group's serial reference ran its lanes a second time, whose falls the run beside it has told.
        own = [] if nested.get("serial") else told.setdefault(relative.parent, [])
        if is_group:
            failed = group_held_to_history(root, config, store_path, name, nested_inner, commit,
                                           declared=lambda member: within(relative.parent / member), falls=own)
        else:
            why = None if lane.get("exactTests") else count_history.dropped(
                root, store_path, name, nested_inner, HERE,
                say=lambda words: print(f"remote: {words}", file=sys.stderr, flush=True),
                declared=within(relative.parent), falls=own)
            failed = why is not None
            if failed:
                print(f"queuekeeper: {why}", file=sys.stderr, flush=True)
                nested_inner.update(exitStatus=2, outcome="failed", error=why)
        if failed:
            path.write_text(json.dumps(nested) + "\n")
            result["exitStatus"] = 1 if is_group else 2
            inner.update(outcome="failed", error=nested_inner["error"])
        elif not nested.get("serial") and not nested_inner.get("checkoutChanged") and \
                nested_inner["project"].get("workingChangesSHA256") == CLEAN:
            passes.append((name, nested_inner, relative.parent))
    falls.extend(within(Path(RESULTS)))
    return passes


def ran_where(receipt):
    """Where a kept receipt's run ran, as a release workflow and `qk remote passed` say it."""
    if receipt.get("ranOn") == HERE:
        return f"on this Mac ({receipt.get('mac') or 'unnamed'}), in {receipt.get('checkout') or 'a worktree'}"
    return f"on {receipt.get('farmMac') or receipt.get('host') or 'another Mac'}, {describe(receipt['result']['host'])}"


def uncounted(root, lane):
    """Why a run of the lane from root now would be no commit's pass, naming the working tree's changes that
    make it so, or None when the tree has none. A run on such a tree runs a snapshot
    on another Mac, or the changes here, and neither a release workflow, a checkpoint nor `qk remote passed`
    counts it."""
    try:
        changed = git(root, "diff", "--name-only", "HEAD").splitlines()
        changed += git(root, "ls-files", "--others", "--exclude-standard").splitlines()
    except (RuntimeError, subprocess.SubprocessError):
        return None
    changed = sorted({path for path in changed if path})
    if not changed: return None
    shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
    return (f"{lane} runs the working tree's uncommitted changes ({shown}), so its result is no commit's pass "
            "for a release or checkpoint: commit them, or keep a file no lane reads, such as release notes, "
            "out of the checkout until the lane has run, then run it again for a pass that counts")


def write(stream, data):
    try: stream.buffer.write(data)
    except AttributeError: stream.write(data.decode(errors="replace"))
    stream.flush()


def describe(identity):
    # What a plugin's match read there (plugins.DISPATCH_MATCH), such as the Apple plugin's Xcode.
    read = [", ".join(str(value).splitlines()) for value in (identity.get("reads") or {}).values() if value]
    return (f"{identity.get('name')} ({identity.get('model')}, macOS {identity.get('macOS')} "
            f"({identity.get('build')}){''.join(', ' + value for value in read)})")


# What a lane's command writes under its results' results/ on another Mac, such as speech transcripts, comes
# back whole into the results' results/ here, however the run ended. The command finds that directory in
# parallel.RESULTS_VARIABLE; a group's lanes each find results/LANE/ of the group's, which comes back with it.
RESULTS = "results/"
# What `qk admit`'s command changed on another Mac in the checkout's files that Git does not ignore, as a binary
# patch against the commit sent, which comes back beside the dispatch's results (offload_host.gather_changes).
CHANGES = "changes.patch"
# `qk admit`'s status when its command ran on another Mac and the changes it made to the checkout could not be
# applied here: the tree here changed after it was sent, the patch does not apply, or it did not come back. The
# patch is kept under UNAPPLIED_DIRECTORY. sysexits' EX_CANTCREAT, which no other queuekeeper status uses.
UNAPPLIED = 73
UNAPPLIED_DIRECTORY = ".build/queuekeeper/remote/unapplied"
# How many of the files a command changed one line names.
FILES_NAMED = 20


def printable(text):
    """text, which another Mac may have written, with each character that does not print escaped."""
    return "".join(character if character.isprintable() else repr(character)[1:-1] for character in text)


def named_files(files, most=FILES_NAMED):
    """The names of files a command changed, for a line of output: the first most, and how many more."""
    shown = files if most is None else files[:most]
    return ", ".join(map(printable, shown)) + (f" and {len(files) - len(shown)} more" if len(files) > len(shown) else "")


def folded(name):
    """A name as a Mac's volume compares it: names that fold alike are one file there, unless it is case-sensitive."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold())


def leading(name):
    """A path and each folder above it, relative to the same place."""
    parts = name.split("/")
    return ["/".join(parts[:count]) for count in range(1, len(parts) + 1)]


def patch_files(top, commit, patch):
    """(files, why) for a patch against commit: every path it changes, read from the patch itself by applying it to
    an index of its own, and why it must not be applied to the checkout at top, or None. RuntimeError when it does
    not apply to commit."""
    with tempfile.TemporaryDirectory(prefix="eng-patch-") as directory:
        variables = {**environment(), "GIT_INDEX_FILE": str(Path(directory) / "index")}

        def run(*arguments):
            done = subprocess.run(["git", *arguments], cwd=top, env=variables, capture_output=True, timeout=120)
            if done.returncode:
                said = last_line(done.stderr.decode(errors="replace"))
                raise RuntimeError(f"git {arguments[0]} refused it: {printable(said or f'exit {done.returncode}')}")
            return [os.fsdecode(field) for field in done.stdout.split(b"\0") if field]

        run("read-tree", commit)
        before = {part for name in run("ls-files", "--cached", "-z") for part in leading(name)}
        run("apply", "--cached", "--binary", "--whitespace=nowarn", str(patch))
        fields = run("diff-index", "--cached", "--name-status", "--no-renames", "--ignore-submodules=none", "-z", commit)
        files = dict(zip(fields[1::2], fields[::2]))
        after = run("ls-files", "--cached", "-z")
        unwritable = sorted(name for name in files if any("\ud800" <= character <= "\udfff" for character in name))
        if unwritable: return sorted(files), f"it holds names that are not UTF-8: {named_files(unwritable)}"
        # Two names for one file here: git apply would write one and stop, or lose one, at the second.
        spellings = {}
        for part in {part for name in after for part in leading(name)}: spellings.setdefault(folded(part), set()).add(part)
        alike = sorted({spelled for name, status in files.items() if status == "A" for part in leading(name)
                        if part not in before and len(spellings[folded(part)]) > 1 for spelled in spellings[folded(part)]})
        if alike: return sorted(files), f"it holds more than one spelling of a name: {named_files(alike)}"
    return sorted(files), None


def overlapping(files, others):
    """Those of files that others change too: the same path, as a Mac's volume compares them, or a folder of one that
    is a file in the other."""
    names, folders = ({folded(name) for name in others}, {folded(part) for name in others for part in leading(name)[:-1]})
    return [name for name in files if folded(name) in folders or any(folded(part) in names for part in leading(name))]


def file_marks(top, files):
    """What tells whether each of files under top was written since: its inode, mode, size and time, or None."""
    marks = {}
    for name in files:
        try: found = os.lstat(Path(top) / name)
        except (OSError, ValueError): marks[name] = None
        else: marks[name] = (found.st_ino, found.st_mode, found.st_size, found.st_mtime_ns)
    return marks


def not_in_status(top, files):
    """Those of files that `git status` does not show in the checkout at top: a new one that Git ignores, or any
    where status.showUntrackedFiles is no, or one that the index marks as assumed unchanged or skipped, whose staged
    change alone it may show."""
    def run(*arguments, none=0):
        done = subprocess.run(["git", "--no-optional-locks", *arguments], cwd=top, env=environment(),
                              capture_output=True, timeout=120)
        if done.returncode not in (0, none):
            raise RuntimeError(f"git {arguments[0]} failed: {last_line(done.stderr.decode(errors='replace'))}")
        return [os.fsdecode(entry) for entry in done.stdout.split(b"\0") if entry]

    # git config exits 1 for a setting nobody made.
    untracked = "no" if [value.lower() for value in run("config", "-z", "--get", "status.showUntrackedFiles", none=1)] in (
        ["no"], ["false"], ["off"], ["0"]) else "all"
    shown = {folded(entry[3:].rstrip("/")) for entry in run(
        "status", "--porcelain", "-z", f"--untracked-files={untracked}", "--no-renames", "--ignore-submodules=none")}
    # ls-files -v writes a small letter for assumed unchanged, and S for skipped.
    shown -= {folded(entry[2:]) for entry in run("ls-files", "-v", "-z") if entry[0].islower() or entry[0] == "S"}
    return [name for name in files if folded(name) not in shown]


def brought_back(root, sent, status, products=True):
    """`qk admit`'s or `qk remote admit`'s status once what its command changed on another Mac is applied to the
    checkout here: its own status there, or UNAPPLIED, after saying why and where the patch is kept, when the changes
    cannot be applied.

    A session that edited the checkout meanwhile keeps its edits: the patch is applied beside them when it changes
    other files, and waits for it otherwise. It is applied only when it changes what the other Mac said
    (apply_changes). Files Git ignores, such as the command's build products, stay on another Mac, which is said in one line when products:
    `qk admit` chose that Mac for the command, while `qk remote admit` was sent there on purpose."""
    ran = sent.get("ran")
    if not ran: return status
    # The Mac it ran on, by its name in the farm.
    where = ran.get("mac") or "another Mac"
    if products:
        print(f"queuekeeper: the command ran on {where}, so its build products and other files Git ignores "
              f"stayed in {ran.get('checkout') or 'its checkout there'}"
              + ("; only a command whose products you need on this Mac takes `--here`" if status == 0 else ""),
              file=sys.stderr, flush=True)
    changes = ran.get("changes")
    # The command did not run there, as when another Mac declined it, or its provision lane failed.
    if changes is None: return status
    if changes.get("error"):
        print(f"queuekeeper: what the command changed in the checkout could not be gathered on {where}, so it stays "
              f"in {ran.get('checkout')} there: {printable(str(changes['error']))}", file=sys.stderr, flush=True)
        return UNAPPLIED
    files = changes.get("files") or []
    if not files: return status
    patch = Path(ran["results"]) / CHANGES
    if not isinstance(files, list) or not all(isinstance(name, str) for name in files): files = ["files it did not name"]
    if not ran.get("returned") or not patch.is_file():
        print(f"queuekeeper: the command changed {named_files(files)} on {where}, and the patch did not come back; that "
              f"Mac's copy is {ran.get('checkout')}/.build/queuekeeper/admit/{CHANGES}", file=sys.stderr, flush=True)
        return UNAPPLIED
    return apply_changes(root, sent, patch, files, f"on {where}", Path(ran["results"]).name, status)


def apply_changes(root, sent, patch, files, where, name, status):
    """status once the patch of what a command changed in a checkout of the commit sent, where says which, is applied
    to the checkout here, or UNAPPLIED once it is kept as UNAPPLIED_DIRECTORY/NAME.patch, after saying why: a file it
    changes has changed here since, the checkout is on a commit that does not hold the one it was sent from or in a
    rebase, git apply refused it, or it is not what it was said to be (brought_back).

    What changed here meanwhile in other files stays, as do commits made on top. The command did not see it, which is
    said, since a check that passed there says nothing about the two together.

    files is what the patch was said to change. What it does change is read from the patch (patch_files), and that is
    what is said here: a patch that changes anything else is not applied. A change that `git status` does not show, such
    as a new file that Git ignores here, is applied and named, and so is what git apply wrote before it failed."""
    top = git(root, "rev-parse", "--show-toplevel")
    # The project's tree alone, as changed_since reads it: the toolkit's is not what the patch applies to.
    sent_commit, why, named, once = sent["commit"], None, named_files(files), "once the tree allows"
    try:
        now, _head = snapshot(root)
        moved = changed_between(top, sent_commit, now)
        holds, why = patch_files(top, sent_commit, patch)
        named = named_files(holds)
        if set(holds) != set(files): why = f"it was sent as a change to other files: {named_files(files)}"
        if why: once = "once you have read it"
        elif moved:
            both = overlapping(holds, moved)
            if both: why = (f"the working tree here changed after {sent_commit[:12]} was sent, in files the command "
                            f"changed too: {named_files(both)}")
            elif not holds_commit(root, sent.get("head") or sent_commit):
                why = f"the checkout here is no longer on the commit that {sent_commit[:12]} was sent from, or one after it"
            elif rebasing(root): why = "a rebase is under way here, which would drop them if it is aborted"
            # Beside what is here now, which may hold another spelling of a new file's name.
            else: _holds, why = patch_files(top, now, patch)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error: why = str(error)
    if why is None:
        marks = file_marks(top, holds)
        done = subprocess.run(["git", "apply", "--binary", "--whitespace=nowarn", str(patch)], cwd=top,
                              env=environment(), capture_output=True)
        if done.returncode == 0:
            print(f"queuekeeper: applied here what the command changed {where}: {named}", file=sys.stderr, flush=True)
            try: unseen = not_in_status(top, holds)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"queuekeeper: whether `git status` shows all of it could not be read: {error}", file=sys.stderr,
                      flush=True)
            else:
                if unseen: print(f"queuekeeper: of those, `git status` does not show: {named_files(unseen, None)}",
                                 file=sys.stderr, flush=True)
            if moved: print("queuekeeper: the command did not see what changed here meanwhile, which stays: "
                            f"{named_files(moved)}", file=sys.stderr, flush=True)
            return status
        said = last_line(done.stderr.decode(errors="replace"))
        why = f"git apply refused it: {printable(said or f'exit {done.returncode}')}"
        # It checks the whole patch before it writes, but a write that fails leaves the ones before it.
        now_marks = file_marks(top, holds)
        written = [name for name in holds if now_marks[name] != marks[name]]
        if written:
            why += f"\nqueuekeeper: it had already changed these files here: {named_files(written, None)}"
            once = "once you have undone those changes"
    kept = Path(top) / UNAPPLIED_DIRECTORY / f"{name}.patch"
    kept.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(patch, kept)
    print(f"queuekeeper: what the command changed {where} ({named}) was not applied here: {why}\n"
          f"queuekeeper: the patch is {kept}; apply it with `git apply --binary {kept}` {once}, or run the "
          f"command again (exit {UNAPPLIED})", file=sys.stderr, flush=True)
    return UNAPPLIED


def changed_between(top, commit, other):
    """The paths that differ between two commits, relative to the checkout's top, as they are: a name may begin with a
    space or hold a line's end."""
    done = subprocess.run(["git", "diff-tree", "-r", "--name-only", "--no-renames", "--ignore-submodules=none", "-z",
                           commit, other], cwd=top, env=environment(), capture_output=True, timeout=120)
    if done.returncode: raise RuntimeError(f"git diff-tree failed: {last_line(done.stderr.decode(errors='replace'))}")
    return [os.fsdecode(path) for path in done.stdout.split(b"\0") if path]


def rebasing(root):
    """Whether a rebase stopped in the checkout, whose abort resets the working tree."""
    return any(Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", name)).exists()
               for name in ("rebase-merge", "rebase-apply"))


def holds_commit(root, commit):
    """Whether the checkout's HEAD is commit or one made after it."""
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, "HEAD"], env=environment(),
                          capture_output=True, timeout=120).returncode == 0


def brought_back_here(root, sent, checkout, status):
    """`qk admit`'s status once what its command changed in the worktree of what it sent (sent_tree) is applied to
    the checkout here, as brought_back applies what it changed on another Mac, or UNAPPLIED. The patch is
    gathered as another Mac gathers it (offload_host.gather_changes)."""
    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}-here"
    with tempfile.TemporaryDirectory(prefix="eng-changes-") as directory:
        patch = Path(directory) / CHANGES
        try:
            files = offload_host.gather_changes(checkout, patch)
        except (OSError, RuntimeError) as error:
            print(f"queuekeeper: what the command changed in the worktree of what was sent could not be gathered, and goes "
                  f"with the worktree: {error}", file=sys.stderr, flush=True)
            return UNAPPLIED
        if not files: return status
        return apply_changes(root, sent, patch, files, "in the worktree of what was sent", name, status)


def returned_path(path, returns):
    """Whether a file another Mac sends back is one the plan asked for: one of returns by its exact path, or a
    file under one of them that ends in /, by a relative path that leaves it nowhere."""
    if not isinstance(path, str) or not returns: return False
    parts = Path(path).parts
    return any(path == entry if not entry.endswith("/") else path.startswith(entry) and ".." not in parts
               and len(parts) > len(Path(entry).parts) for entry in returns)


def group_files(config, lane):
    """What comes back from a lane group's run beside its own output and receipt: each of its lanes'
    log and receipt, as paths relative to the group's results, lanes/LANE.log and lanes/LANE.json.
    None for a lane that is no group."""
    members = config.get("lanes", {}).get(lane, {}).get("parallel") if lane is not None else None
    return [f"lanes/{member}{suffix}" for member in members for suffix in (".log", ".json")] if members else None


def dropped_environment(config, lane, result, matches=()):
    """Names of caller variables relevant to the lane or members attempted on another Mac. matches are the plan's
    (plugins.DISPATCH_MATCH), whose environment the dispatch sends on its own."""
    receipt = result.get("receipt") or {}
    if result.get("stage") != "work" or not receipt:
        return []
    lanes = config.get("lanes", {})
    ran = receipt.get("lanes", {lane: receipt})
    # What a plugin's match gives the work's environment travels separately in the dispatch plan.
    given = {name: value for match in matches for name, value in (match.get("environment") or {}).items()}
    names = tuple(name for name in os.environ if name not in given or os.environ[name] != given[name])
    dropped = set()
    for member, outcome in ran.items():
        if member not in lanes or outcome.get("outcome") in (
                "not-run", "not run", "not-started", "build-failed", parallel.NOT_SELECTED, parallel.CUT_SHORT):
            continue
        settings = lanes[member]
        dropped.update(name for name in settings.get("environmentInputs", ()) if name in names)
        for relevant in plugins.REMOTE_ENVIRONMENT:
            dropped.update(relevant(settings, names))
    return sorted(dropped)


def asleep():
    """Seconds this Mac has slept since it started, or None where that cannot be read: a clock that runs
    through sleep less one that stops for it. On macOS those are CLOCK_MONOTONIC_RAW and CLOCK_UPTIME_RAW,
    which clock_gettime(3) describes as the same clock but for sleep; on Linux, CLOCK_BOOTTIME and
    CLOCK_MONOTONIC. Only a difference of two readings means anything."""
    return offload_host.asleep()


def heartbeat(channel, seconds):
    """Write a heartbeat to another Mac's standard input every this many seconds until the connection ends, from
    a thread of its own, so that a stalled reader of this run's output does not read there as this Mac's crash."""
    while channel.poll() is None:
        time.sleep(seconds)
        if channel.poll() is None: tell(channel, b"")


def dispatch_records():
    """Where this Mac records its running controllable dispatches: durable, so that a record outlasts a reboot of this
    Mac, and beside its admission log, so that a test's HEAVY_SLOT_DIR keeps its own."""
    return resources.log_path().parent / "dispatchers"


def remember_dispatch(journal, host, decline=False, withdraw_offer=False, control_only=False, wait=None):
    """Record this process as a remote run's dispatcher, and return the record's path, or None when it cannot be
    recorded: a run this Mac cannot then find again ends at its bound on another Mac, as any unattended run does.
    The record names who may withdraw the run's waiting request (withdraw_dispatch), and whether the run is an offer
    that declines when it cannot start, which the dispatcher then offers elsewhere. wait is what every dispatch of
    the same request shares: a later one, or the request's place in this Mac's queue, is found by it once this one has
    settled (settle_dispatch)."""
    # Settled records whose dispatcher is proved ended go here, not in settle_dispatch: that takes a process listing, which
    # can be slow, and the lock held there is the one every admission on this Mac needs.
    with contextlib.suppress(Exception): resources.sweep_waits(settled_dispatches())
    try:
        path, start = dispatch_records() / f"{journal}.json", resources.process_start(os.getpid())
        if start is None: raise OSError("this process's start time cannot be read")
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps({"journal": journal, "host": host, "pid": os.getpid(), "start": start,
                                       **resources.born_field(os.getpid()),
                                       "withdrawOwner": resources.withdrawal_owner(), "decline": bool(decline),
                                       **({"withdrawOffer": True} if withdraw_offer else {}),
                                       **({"wait": wait} if wait else {}),
                                       **({"controlOnly": True} if control_only else {})}))
        partial.rename(path)
        return path
    except OSError as error:
        print(f"remote: this dispatch is not recorded, so a crash of it would not stop its run early: {error}",
              file=sys.stderr, flush=True)
        return None


def dispatcher_dead(pid, start, born=None):
    """Whether the dispatcher a record names is proven gone: no process has its PID, or one that started at another
    time does, as after a reboot. A process that started when it did is alive, however long it has been asleep, and
    a PID that cannot be read proves nothing."""
    if type(pid) is not int or pid <= 0 or not resources.collapsed(start):
        return False
    try: return resources.ended({"pid": pid, "start": start, "born": born})
    except (OSError, OverflowError, ValueError, subprocess.SubprocessError): return False


def ask_stop(record, source):
    """Have the Mac a dispatch record names stop that run, by its own journal alone, and return whether it answered:
    `stopping`, `ended` or `gone` (offload_host.stop_journal), or None when it could not be asked. source is
    offload_host.py's part for a reattach (plan_program)."""
    request = json.dumps({"reattach": {"root": ROOT, "id": record["journal"], "stop": True,
                                       "controlOnly": bool(record.get("controlOnly"))}})
    try:
        done = ssh(record["host"], host_command(source, request), stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=STOP_DEAD_WAIT)
        state = final_object(done).get("stop") if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        state = None
    return state if state in ("stopping", "ended", "gone") else None


def run_ended(host, journal, source):
    """Whether host says that the run of a dispatch with devices, whose connection was lost, has ended there. It is
    asked, and the run stopped, until it says so, for DEVICES_WAIT, or once when a stop was asked for here."""
    limit, said = time.monotonic() + DEVICES_WAIT, False
    while True:
        if ask_stop({"host": host, "journal": journal, "controlOnly": True}, source) in ("ended", "gone"): return True
        if processes.requested() is not None or time.monotonic() >= limit: return False
        if not said:
            said = True
            print(f"remote: the connection to {host} ended. The run's devices stay marked in use until {host} says that "
                  "the run has ended there", file=sys.stderr, flush=True)
        moment = time.monotonic()
        while time.monotonic() - moment < REATTACH_PAUSE and processes.requested() is None: time.sleep(0.2)


def watch_dispatcher(path, seconds):
    """Start a process that stops the run of the dispatch record at path if this process dies before it settles the
    run (stop_when_dead), and return the descriptor release_watch takes, or None when it could not start.

    A task's stop ends every process descended from its shell within 1.5 s, ssh with the first signal, so this process
    may have no time to connect again and say the stop (vocaro/queuekeeper#723). The shell here exits at once, which
    leaves the watcher to launchd: a descendant of nothing that is stopped, in a session of its own, in no checkout,
    holding none of the caller's output. It reads a pipe that this process alone can write to and closes only in
    release_watch, so the pipe's end proves that this process died, however it did. While this Mac or this process
    only sleeps, the pipe stays open."""
    reader, writer = os.pipe()
    program = ("import sys; from queuekeeper import remote; "
               "remote.stop_when_dead(sys.argv[1], int(sys.argv[2]), float(sys.argv[3]))")
    try:
        subprocess.run(["/bin/sh", "-c", '"$@" &', "sh", sys.executable, "-c", program, str(path), str(reader),
                        str(seconds)], cwd="/", pass_fds=(reader,), start_new_session=True, check=True,
                       env={**environment(), "PYTHONPATH": os.pathsep.join(entry for entry in sys.path if entry)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return writer
    except (OSError, subprocess.SubprocessError) as error:
        os.close(writer)
        print(f"remote: nothing watches this dispatch, so a crash of it would not stop its run early: {error}",
              file=sys.stderr, flush=True)
        return None
    finally:
        os.close(reader)


def release_watch(writer):
    """End the watcher of a dispatch that this process has settled, before it does anything."""
    with contextlib.suppress(OSError): os.write(writer, b".")
    os.close(writer)


def stop_when_dead(path, reader, seconds):
    """The watcher watch_dispatcher starts. It waits for its dispatcher to release it or die, and in the second case
    stops the dispatch's run, trying again for at most seconds, after which the other Mac's own bound has ended a run
    that nobody attends. It ends sooner once the record has gone, which a later dispatch may have settled first."""
    # Read now: the checkout this runs from may be gone by then.
    path, source = Path(path), Path(offload_host.__file__).read_text()
    if os.read(reader, 1): return
    limit, pause = time.monotonic() + seconds, 0.2
    while time.monotonic() < limit:
        try: record = json.loads(path.read_text())
        except FileNotFoundError: return
        except (OSError, ValueError): record = None
        if record is not None and ask_stop(record, plan_program(source)):
            with contextlib.suppress(OSError): path.unlink()
            return
        time.sleep(pause)
        pause = min(2 * pause, REATTACH_PAUSE)


# How often stop_dead_dispatches says again that it could not stop one earlier dispatch's run.
UNSTOPPED_TELL_EVERY = 24 * 3600


def stop_dead_dispatches():
    """Stop each run on another Mac whose dispatcher on this Mac is proven dead, by its own journal alone, so that
    the run leaves admission and frees its checkout the usual way. A dispatch's own watcher does so first
    (watch_dispatcher); this is for a run whose watcher ended too, as with a restart of this Mac. Only a record
    another Mac has answered for is removed: one it could not be asked about stays for a later dispatch or worker,
    and says nothing was stopped."""
    try: paths = sorted(dispatch_records().glob("*.json"))
    except OSError: return
    source = None
    for path in paths:
        try:
            record = json.loads(path.read_text())
            journal, host, pid, start = record["journal"], record["host"], record["pid"], record["start"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not dispatcher_dead(pid, start, record.get("born")): continue
        source = source or plan_program(Path(offload_host.__file__).read_text())
        state = ask_stop(record, source)
        if state is None:
            # Housekeeping for an earlier dispatch, which every worker and dispatch tries again: said at most once a
            # day for each, with its age, so that it never reads as trouble with the run under way
            # (vocaro/queuekeeper#402).
            now = time.time()
            if now - float(record.get("toldUnstopped") or 0) >= UNSTOPPED_TELL_EVERY:
                began = f", started {' '.join(str(start).split())}" if start else ""
                print(f"remote: housekeeping for an earlier dispatch, not this run: dispatcher {pid} of {journal}"
                      f"{began} has died, and {host} could not be told to stop its run; later dispatches try again",
                      file=sys.stderr, flush=True)
                with contextlib.suppress(OSError):
                    path.write_text(json.dumps({**record, "toldUnstopped": now}))
            continue
        with contextlib.suppress(OSError): path.unlink()
        if state == "stopping":
            print(f"remote: dispatcher {pid} of {journal} has died; told {host} to stop its run", file=sys.stderr,
                  flush=True)


# Seconds `qk admissions withdraw` allows another Mac to answer a dispatch's withdrawal: the run's own wait for the
# receiving admission (offload_host.WITHDRAW_SECONDS) and the connection.
WITHDRAW_ASK_SECONDS = 90


@contextlib.contextmanager
def dispatch_coordination():
    """Order publication of a withdrawal intent against finalizing the offer on the sending Mac."""
    directory = resources.slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_EX)
        yield


def withdrawal_intent(journal):
    return dispatch_records() / "withdrawals" / f"{journal}.json"


def settled_dispatches():
    """The records of dispatches that ended with nothing run, whose request may go on. Beside the running ones, which
    alone crash recovery reads."""
    return dispatch_records() / "settled"


def settle_dispatch(record):
    """Move the record of a dispatch that ended with nothing run among the settled ones, in one step, so that its id
    goes on naming the request. The caller holds the coordination lock. One that cannot be kept is removed."""
    try:
        folder = settled_dispatches()
        folder.mkdir(mode=0o700, exist_ok=True)
        record.replace(folder / record.name)
    except OSError:
        with contextlib.suppress(OSError): record.unlink()


def settled_dispatch(journal):
    """The record of journal, a dispatch settled with nothing run, or None."""
    try: record = offload_host.read_json(settled_dispatches() / f"{journal}.json", 64 << 10)
    except (OSError, ValueError): return None
    return record if (isinstance(record, dict) and record.get("journal") == journal
                      and isinstance(record.get("host"), str) and isinstance(record.get("wait"), str)) else None


def ask_withdrawal(host, journal, receipt_only, source=None, control_only=False):
    """Ask for this dispatch's withdrawal or just reconcile its durable receipt."""
    source = source or plan_program(Path(offload_host.__file__).read_text())
    request = json.dumps({"reattach": {"root": ROOT, "id": journal, "withdraw": True, "receiptOnly": receipt_only,
                                        "controlOnly": control_only}})
    try:
        done = ssh(host, host_command(source, request), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   timeout=WITHDRAW_ASK_SECONDS)
        return (final_object(done) if done.returncode == 0 else None), done
    except (OSError, subprocess.SubprocessError) as error:
        return None, error


# Seconds between looks at whether the Mac a dispatch waits on has been paused.
PAUSE_LOOK = 10


class PauseWatch:
    """Takes a dispatch that still waits in a Mac's queue back out of it once that Mac is paused (`qk farm pause`).

    The receiving Mac decides, as for `qk admissions withdraw`: under its admission lock for work in its queue, and in
    the waiting run itself for work that waits for the screen (resources.leave_if_asked). So work that has started is
    left alone and work it withdraws never starts there. Work whose log or output has begun is running, and is not
    asked about again: a lane between two of its admissions must not lose the second. What the provision lane before
    it printed or was admitted for says nothing of that.

    A run that carries device reservations is taken out too, and never sent to another Mac by itself: another Mac may
    not reach its devices by a declared way. Its session keeps the reservations throughout, in this Mac's record, and
    sends the run again (control_only: such a run has a control endpoint there and no journal)."""

    def __init__(self, host, journal, frames, source, control_only=False):
        self.host, self.journal, self.frames, self.source = host, journal, frames, source
        self.control_only = control_only
        self.why, self.asked, self.receipt, self.ended = None, False, None, threading.Event()
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self.thread.start()

    def _started(self):
        before = self.frames.before_work
        return self.frames.result is not None or (
            before is not None and any(self.frames.held[kind] > before[kind] for kind in ("log", "output")))

    def _watch(self):
        # Nothing here may stop the work: a failure leaves it waiting where it is.
        with contextlib.suppress(Exception):
            while not self.ended.wait(PAUSE_LOOK):
                if self._started(): return
                why = farm.resting().get(self.host)
                if why is None: continue
                self.why, self.asked = why, True
                provisioning = self.frames.before_work is None
                answer, _done = ask_withdrawal(self.host, self.journal, False, self.source, self.control_only)
                state = answer.get("withdraw") if isinstance(answer, dict) else None
                if state == "withdrawn": self.receipt = answer
                # none is a run whose command has not reached the queue yet, and a lost answer may be asked for again. The
                # provision lane's admission is not the work's, which has its own wait after it.
                if state == "admitted" and provisioning: continue
                if state in ("withdrawn", "admitted", "ended", "gone"): return
                if state in ("unsupported", "refused"):
                    print(f"remote: {why}, and its queue keeps this work: {answer.get('message') or state}",
                          file=sys.stderr, flush=True)
                    return

    def took_back(self, result):
        """Why the work was taken out of that Mac's queue before it started, or None when it was not. Only that Mac's
        own receipt says so: an exit of BUSY alone may be the work's."""
        self.ended.set()
        if not self.asked or result is None or result.get("exitStatus") != BUSY: return None
        receipt = self.receipt
        if receipt is None:
            receipt, _done = ask_withdrawal(self.host, self.journal, True, self.source, self.control_only)
        if (isinstance(receipt, dict) and receipt.get("withdraw") == "withdrawn"
                and receipt.get("dispatch") == self.journal): return self.why
        return None


def unwithdrawable_offer(waiter):
    """Whether the process of waiter, a request of this Mac's queue that is offered to another Mac, records a dispatch
    that takes no withdrawal, as one sent by an older Queuekeeper: no repetition during that offer can then help."""
    for path in dispatch_records().glob("*.json"):
        try: record = offload_host.read_json(path, 64 << 10)
        except (OSError, ValueError): continue
        if (isinstance(record, dict) and record.get("pid") == waiter.get("pid") and record.get("decline")
                and not record.get("withdrawOffer")
                and offload_host.same_start(record.get("start"), waiter.get("start")) is not False): return True
    return False


# Seconds `qk admissions withdraw` goes on asking about a request that is between two states, such as one whose offer was
# just declined, and the pause between two tries.
FOLLOW_SECONDS, FOLLOW_PAUSE = 30, 0.5


def until_withdrawn(attempt, out=print):
    """attempt(out, verdict)'s status, tried again for at most FOLLOW_SECONDS while its verdict says "again": the
    request moved on, as from one offer to the next, while it was asked about. Only the last try is told."""
    limit = time.monotonic() + FOLLOW_SECONDS
    while True:
        lines, verdict = [], {}
        status = attempt(lines.append, verdict)
        if status == 0 or not verdict.get("again") or time.monotonic() >= limit:
            for line in lines: out(line)
            return status
        time.sleep(FOLLOW_PAUSE)


def withdraw_dispatch(journal, out=print):
    """Withdraw the request that the dispatch journal was sent for, by the id `qk remote` printed: through that dispatch
    while it is the current one (withdraw_exact), and, once it has settled with nothing run, through whatever the same
    request does now (withdraw_settled). Returns what `qk admissions withdraw` exits with."""
    def attempt(out, verdict):
        with dispatch_coordination():
            # Settling moves the record under this lock, so a dispatch is never read as neither.
            settled = None if (dispatch_records() / f"{journal}.json").exists() else settled_dispatch(journal)
        if settled is not None: return withdraw_settled(settled, out, verdict)
        status = withdraw_exact(journal, out, verdict)
        # One not recorded here is worth following only if it settled since the look above.
        if verdict.get("state") == "unknown": verdict["again"] = settled_dispatch(journal) is not None
        return status
    return until_withdrawn(attempt, out)


def withdraw_settled(settled, out, verdict):
    """Withdraw the request of a dispatch that ended with nothing run, by its record: its later dispatch, or its request
    in this Mac's queue. Both are found by the identity that only this request has (wait) and the process that made
    the offer, so an old id never reaches another request."""
    journal, host, wait, pid = settled["journal"], settled["host"], settled["wait"], settled.get("pid")
    owner = resources.withdrawal_owner()
    if not owner or not resources.same_owner(settled.get("withdrawOwner"), owner):
        out(f"Dispatch {journal} is not owned by this session. Nothing was changed.")
        return 1
    if dispatcher_dead(pid, settled.get("start"), settled.get("born")):
        out(f"{journal} ended on {host} with nothing run, and the command that sent it has ended too: no request of it "
            "waits. Nothing was changed.")
        return 1
    current = None
    with resources.locked_guard(out) as opened:
        if opened is None: return 1
        admitted = any(entry.get("pid") == pid for entry in opened[2].values())
        waiter = resources.queued_place(wait, pid)
        for path in dispatch_records().glob("*.json"):
            try: record = offload_host.read_json(path, 64 << 10)
            except (OSError, ValueError): continue
            if isinstance(record, dict) and record.get("wait") == wait and record.get("pid") == pid: current = path.stem
    lines, found, name = [], {}, journal
    if current is not None:
        name = current
        status = withdraw_exact(current, lines.append, found)
    elif waiter is not None:
        name = waiter["request"]
        status = resources.withdraw(name, out=lines.append, verdict=found)
    elif admitted:
        out(f"{journal} was an earlier offer, and the command that sent it has since been admitted on this Mac. It was "
            "left alone.")
        return 1
    else:
        verdict["again"] = True
        out(f"The offer {journal} ended on {host} with nothing run, but the command that sent it goes on. Its request is "
            "in no queue at the moment, as while its next offer is prepared or while it waits for the screen or for disk "
            f"space here. Nothing was changed. Repeat `qk admissions withdraw {journal}`, which goes on naming it.")
        return 1
    out(f"{journal} was an earlier offer of this request.")
    for line in lines: out(line)
    if status == 0: return 0
    # The queue entry can have gone, or not say yet whose it is, since it was read.
    verdict["again"] = bool(found.get("again")) or found.get("state") in ("absent", "unowned")
    if found.get("state") != "admitted":
        out(f"The request has not been withdrawn and may still run. Repeat `qk admissions withdraw {name}`, or the same "
            f"with {journal}, which goes on naming it.")
    return status


def withdraw_exact(journal, out, verdict):
    """Withdraw the request a dispatch of this session waits with in another Mac's queue, by the id `qk remote`
    printed for it, and return what `qk admissions withdraw` exits with: 0 for a request withdrawn there before it was
    admitted, 1 for any other outcome.

    The dispatch must belong to this session. Preserve its identity before asking, so the same session can
    recover an accepted withdrawal after the dispatcher ends. The receiving Mac decides under its admission lock, so
    a request admitted in the meantime is reported and left alone. If the reply is lost, the outcome is unknown
    until a receipt is recovered or the dispatcher reports its result. verdict gets "state", the receiving Mac's answer
    or unknown for a dispatch not recorded here, and "again" when the dispatch settled and its request may go on."""
    with dispatch_coordination():
        path = dispatch_records() / f"{journal}.json"
        # Separate from the active-dispatch records that the dispatcher and crash recovery remove.
        intent = withdrawal_intent(journal)
        receipt_only = False
        try:
            try:
                record = offload_host.read_json(path, 64 << 10)
            except FileNotFoundError:
                record = offload_host.read_json(intent, 64 << 10)
                receipt_only = True
            host = record["host"]
            if record["journal"] != journal or not isinstance(host, str) or not host: raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            verdict.update(state="unknown", again=True)
            out(f"No dispatch {journal} of this Mac is known. Nothing was changed. That does not say that its request has "
                "ended: `qk admissions now` lists the requests that still wait, with the id that withdraws each.")
            return 1
        owner = resources.withdrawal_owner()
        if not owner or not resources.same_owner(record.get("withdrawOwner"), owner):
            out(f"Dispatch {journal} is not owned by this session. Nothing was changed.")
            return 1
        if record.get("decline") and not record.get("withdrawOffer"):
            out(f"Dispatch {journal} is a declining offer without withdrawal support. Nothing was changed.")
            return 1
        if dispatcher_dead(record.get("pid"), record.get("start"), record.get("born")):
            if not intent.is_file():
                out(f"The dispatcher of {journal} has ended, so its run on {host} stops by itself. Nothing was changed.")
                return 1
            receipt_only = True
        if not receipt_only:
            try:
                intent.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                with contextlib.suppress(Exception):
                    resources.sweep_waits(intent.parent, keep=offload_host.JOURNAL_KEPT)
                resources.publish_guard(intent, record)
            except OSError as error:
                out(f"Cannot record the withdrawal of {journal}: {error}. Nothing was changed.")
                return 1
    answer, done = ask_withdrawal(host, journal, receipt_only, control_only=bool(record.get("controlOnly")))
    state = answer.get("withdraw") if isinstance(answer, dict) else None
    if state == "withdrawn":
        ending = ("Its dispatcher ends the request without making another offer." if record.get("decline")
                  else "Its dispatcher reports the run as ended without running.")
        doing = f" {answer['while']}," if isinstance(answer.get("while"), str) else ""
        out(f"Withdrawn: {host} ended the request of {journal}{doing} before it was admitted, and nothing ran there. "
            f"{ending}")
        return 0
    said = answer.get("message") if isinstance(answer, dict) else None
    # An offer that is over there may have been declined, with its dispatcher about to record that and go on.
    over = bool(record.get("decline")) and state in ("ended", "gone") and not receipt_only
    verdict.update(state=state, again=over or settled_dispatch(journal) is not None)
    if over:
        out(f"The offer {journal} is over on {host}, or has not started there yet. Nothing was changed, and its request "
            f"may go on. Repeat `qk admissions withdraw {journal}`, which goes on naming it.")
    elif state == "admitted":
        out(f"{journal} has already been admitted on {host}. It was left alone.")
    elif state == "none" and said == offload_host.NOT_STARTED:
        # Only a run sent by a Queuekeeper from before offload_host.Start says so.
        out(f"{journal} has no place in {host}'s queue yet: it waits for a checkout there or prepares one, and the older "
            "Queuekeeper that sent it cannot withdraw it before it reaches the queue. Nothing was changed. Repeating "
            "the withdrawal helps only from then on; until then, stopping the qk command that sent it ends it.")
    elif state == "none":
        out(f"{journal} has no request waiting on {host} now: its command is starting there, or runs without waiting for "
            "a slot. Nothing was changed. If it waits there later, repeat the withdrawal then.")
    elif state == "unheard":
        out(f"The run of {journal} on {host} did not take up the withdrawal in {offload_host.WITHDRAW_SECONDS} s, so it was "
            "taken back. Nothing was changed; it may still be admitted there. Repeat the withdrawal to try again.")
    elif state in ("ended", "gone") and receipt_only:
        out(f"{journal} is no longer running on {host}, and {offload_host.NO_RECEIPT} there: no withdrawal of it was "
            "accepted, or the Queuekeeper it ran with keeps no receipts. Its dispatcher's result says how it ended; "
            "repeating the withdrawal cannot help.")
    elif state == "gone":
        out(f"{host} has no run of {journal}: it has not started there yet, or has already ended. Nothing was changed. "
            "If its dispatcher is still sending it, repeat the withdrawal once it says that it can be withdrawn.")
    elif state == "ended":
        out(f"{journal} is no longer running on {host}: it ended before a withdrawal took effect. Nothing was changed; "
            "its dispatcher's result says how it ended.")
    elif state in ("unsupported", "refused"):
        out(f"{host} did not withdraw {journal}: {said or state}. Nothing was changed; it may still "
            "be admitted there.")
    elif state == "unanswered":
        out(f"{host} did not confirm withdrawal of {journal}: {said or state}. The outcome is "
            "unknown; repeat this withdrawal to recover its receipt, or follow the dispatcher to its result.")
    else:
        out(f"{host} could not be asked about {journal}"
            + (f" ({done})" if isinstance(done, Exception) else f" (ssh exited {done.returncode})")
            + ". Nothing was changed here; the withdrawal outcome there is unknown. Repeat this withdrawal to recover its "
            "receipt, or follow the dispatcher to its result.")
    return 1


def lost(host, status, said, dispatched, slept, output, journal=None, gone=False, unconfirmed=None):
    """What `qk remote` says of a run that returned no result: ssh's own last line, said, when it exits
    255 for a failure of its own; when the run was dispatched and lost, in UTC; and how long this Mac
    slept in between, of which slept is asleep()'s reading at the dispatch. journal is where another Mac
    keeps a run that outlives its connection, and gone says that its process there ended with no result. unconfirmed says
    of a run with devices whether another Mac did not say that it has ended there."""
    now, sleeping = time.time(), asleep()
    moment = lambda seconds: time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(seconds))
    cause = f"ssh exited {status}" + (f": {said}" if status == 255 and said else "")
    sleep = sleeping - slept if None not in (slept, sleeping) else 0
    return (f"No result from {host} ({cause}); dispatched at {moment(dispatched)} and lost at {moment(now)}"
            + (f", and this Mac slept for {sleep:.0f} s of that" if sleep >= SLEEP_NOTED else "")
            + (f". The run is unmeasured, and it has ended on {host}. " if unconfirmed is False else
               f". The run is unmeasured, and {host} did not say that it has ended there, so its devices stay marked in "
               f"use; `qk devices recover` frees them. " if unconfirmed else
               f". The run is unmeasured, and {host} stops it once its end of the connection closes. "
               if journal is None else
               f". The run is unmeasured: it ended on {host} and left no result in {journal}. " if gone else
               f". The run is unmeasured: no later connection collected it. Its status on {host} is unknown. "
               f"It may continue until its unattended bound. Look for its journal in {journal}. ")
            + f"Its output is in {output}")


def detached_seconds(config, lane, work, *, provision=True, checkout_wait=None):
    """How long a run on another Mac may last with nobody attending it: its own timeouts, each lane's,
    N times the lane's for a --repeat series as qk run limits it there, or the time limit work's `qk admit`
    carries, with UNATTENDED_WAIT for what comes before them. A command with an explicit admission timeout can
    wait for that long after its checkout wait. This bounds the receiving Queuekeeper if it never returns."""
    lanes = config.get("lanes", {})
    def own(name):
        entry = lanes.get(name, {})
        if "parallel" in entry: return sum(own(member) for member in entry["parallel"])
        return entry.get("timeout", processes.DEFAULT_LIMIT)
    head = work[:work.index("--")] if "--" in work else work
    limit = own(lane) * (lane_results.repeats_asked(work) or 1) if lane is not None else \
        float(head[head.index("--time-limit") + 1]) if "--time-limit" in head else processes.DEFAULT_LIMIT
    if provision and "provision" in lanes and lane != "provision": limit += own("provision")
    if lane is None and "--timeout" in head:
        admission_wait = float(head[head.index("--timeout") + 1])
        checkout_wait = offload_host.CLAIM_TIMEOUT if checkout_wait is None else checkout_wait
        return limit + checkout_wait + admission_wait + UNATTENDED_GRACE
    return limit + UNATTENDED_WAIT


def tell(channel, word):
    """Say a word to offload_host.py on another Mac (offload_host.watch), if the connection still takes it."""
    try:
        channel.stdin.write(word + b"\n")
        channel.stdin.flush()
    except (OSError, ValueError):
        pass


def hang_up(channel):
    """Close channel's standard input once its connection has ended. A word it could no longer take, such as a
    heartbeat that woke after a busy decline, stays in the writer's buffer, and closing tries it once more: that
    fails with a broken pipe, which here means only that another Mac's end has closed, as the connection's end
    already says. Left open, the writer's finalizer would try it again, in whichever thread drops the channel last,
    and print the failure as an ignored exception. Any other failure is raised."""
    try: channel.stdin.close()
    except BrokenPipeError: pass


def disconnect(channel, reader):
    """End channel, a connection whose output the thread reader reads, and close its pipes. The output is reader's
    to close once it has read to its end, since closing it under a read can block or crash: this closes it only for
    a reader that never started, and leaves one still reading, as of a child of ssh's that holds the pipe."""
    # Running only when what carried it raised.
    if channel.poll() is None:
        channel.terminate()
        try: channel.wait(offload_host.DRAIN_SECONDS)
        except subprocess.TimeoutExpired:
            channel.kill()
            channel.wait()
    if reader.ident is None: channel.stdout.close()
    else: reader.join(offload_host.DRAIN_SECONDS)
    hang_up(channel)


class Frames:
    """What one dispatch has heard from another Mac, in order, across every connection that carried it: the
    lane's log and the output, kept in log and output, and what came back in staging, the files in returned.

    A later connection sends the run's journal from its start (offload_host.reattach), so rewind skips the
    log, output and observations already heard, by the bytes of each. The files come again whole."""

    # `O` is the run's standard output and `S` what else it says, which this Mac prints on its standard error: its
    # own status lines and the command's standard error. Both go to output.log, the transcript.
    KINDS = (b"L ", b"R ", b"O ", b"S ", b"F ", b"D ", b"J ", b"E ", b"W ", b"M ", b"C ", b"G ")

    def __init__(self, staging, log, output, returns, host=None, progress=None):
        self.staging, self.log, self.output, self.returns = staging, log, output, returns
        # The Mac whose `W` frames these are, and the lane's Progress, which each sees a frame once.
        self.host, self.progress = host, progress
        self.result, self.stray, self.receiving = None, None, None
        # Whether the host program said it started (HOST_STARTED), and the last unframed line since.
        self.started, self.said = False, None
        self.framed, self.journaled, self.gone, self.again = False, False, False, False
        self.said_withdraw = False
        self.returned = []  # The files asked back that have arrived, in order.
        self.held = dict.fromkeys(("log", "output", "status", "wait", "member"), 0)
        self.skip = dict(self.held)
        # What was held as the run's own work began, after its provision lane, or None until then.
        self.before_work = None

    def once(self, which, data):
        """The part of data, the next bytes of the log or the output, not heard before a reconnection."""
        skipped = min(self.skip[which], len(data))
        self.skip[which] -= skipped
        self.held[which] += len(data) - skipped
        return data[skipped:]

    def rewind(self):
        """Forget what a replay of the journal brings again."""
        self.skip = dict(self.held)
        self.close()
        for path in self.returned: (self.staging / path).unlink(missing_ok=True)
        self.returned.clear()
        self.again = True
        if self.progress is not None: self.progress.observed_work(None)

    def close(self):
        if self.receiving is not None: self.receiving.close()
        self.receiving = None

    def take(self, line):
        """Take one line from the connection, and return its kind."""
        announcement = HOST_STARTED.encode() + b"\n"
        if line.endswith(announcement):
            # It is this Mac's to hear, neither output nor kept. What a login shell said with no newline runs into it.
            before = line.removesuffix(announcement)
            if before: self.take(before)
            self.started, self.said = True, None
            return None
        kind, data = line[:2], line[2:]
        if kind in self.KINDS and not line.endswith(b"\n"): return None  # The connection cut it short.
        self.framed = self.framed or kind in self.KINDS
        if kind == b"L ":
            fresh = self.once("log", data)
            self.log.write(fresh)
            if fresh and self.progress is not None: self.progress.arrived(fresh)
        elif kind == b"M ":
            fresh = self.once("member", data)
            if fresh and self.progress is not None: self.progress.group_stage(fresh)
        elif kind == b"R ":
            self.result = json.loads(data)
            if self.progress is not None: self.progress.observed_work(None)
        elif kind == b"W ":
            fresh = self.once("wait", data)
            if fresh:
                observe = self.progress.observed_work if self.progress is not None and not self.again else None
                status = lane_wait.relayed(fresh, self.host, observe_work=observe)
                if status is not None and self.progress is not None: self.progress.waited(status)
        elif kind == b"J ":
            self.journaled = True
        elif kind == b"C ":
            pass  # Live withdrawal control, without a journal to collect.
        elif kind == b"G ":
            if self.before_work is None: self.before_work = dict(self.held)
        elif kind == b"E ":
            self.gone = True
        elif kind == b"F ":
            self.close()
            try: path = json.loads(data)["path"]
            except (ValueError, TypeError, KeyError): path = None
            # Only a file the plan asked back, by its exact path, and each once.
            if returned_path(path, self.returns) and path not in self.returned:
                (self.staging / path).parent.mkdir(parents=True, exist_ok=True)
                self.receiving = (self.staging / path).open("wb")
                self.returned.append(path)
        elif kind == b"D ":
            if self.receiving is not None:
                try:
                    self.receiving.write(base64.b64decode(data))
                except binascii.Error:
                    self.close()
                    damaged = self.returned.pop()
                    (self.staging / damaged).unlink()
                    print(f"remote: {damaged} came back damaged and was not kept", file=sys.stderr, flush=True)
        elif kind in (b"O ", b"S ") or not self.again:
            stream = sys.stdout
            if kind == b"O ":
                data = self.once("output", data)
                if data and self.progress is not None: self.progress.group_output(data)
            elif kind == b"S ":
                data, stream = self.once("status", data), sys.stderr
            else:
                # The journal never replays unframed transport diagnostics, which are not the command's output.
                said = last_line(line.decode(errors="replace"))
                self.stray = said or self.stray
                if self.started: self.said = said or self.said
                data, stream = line, sys.stderr
            self.output.write(data)
            write(stream, data)
        return kind


# What a lane run on another Mac says while it runs. On 2026-11-08 a working 27-minute
# ExampleApp run wrote nothing here, a session took it for a stalled one, and stopping it lost its iPad result. The
# lines count for nothing: they go to this Mac's stderr, never into run.log or output.log, which stay what the second
# Mac wrote. The bound: a heartbeat each PROGRESS_INTERVAL seconds, 41 over the longest lane timeout measured then
# (12,300 s), and at most PROGRESS_LINES relayed lines, each cut at PROGRESS_WIDTH characters; the run.log keeps them all.
PROGRESS_INTERVAL = 300
PROGRESS_LINES = 200
PROGRESS_WIDTH = 300
# A lane's log line that says what it has reached: a project's iOS script's (ExampleApp's test-ios.sh, as of 2026-11-09)
# and the toolkit's own simulator pool's and qk apple simulator-tests's.
PROGRESS_LINE = re.compile(r"(?:Taking: |TOOK |Testing: |Passed: |Failed: |Unmeasured: |BUILD |BUILT |TEST |SHARD "
                           r"|PASS |FAIL |UNMEASURED )")
# The group launcher writes these member endings to stdout (parallel.lanes); member commands log to separate files.
GROUP_MEMBER_END = re.compile(r"(PASS|FAIL|UNMEASURED|NOT RUN|CUT SHORT|STOPPED|UNCERTAIN) "
                              r"(.+?) \(\d+s(?:, status -?\d+)?\): .+")
# What evidence.py counts wherever a log holds it, written in lower case in the copy a progress line shows, since a
# lane nested in another or the merge queue's gate log holds this output too: "Executed 6 tests" there is a second count.
COUNTED_PHRASE = re.compile(r"Executed (?=\d)|Test run with (?=\d)|Test skipped - Unmeasured:")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]+")
PROGRESS_WAIT = {lane_wait.ADMISSION: "a wait for admission", lane_wait.SCREEN: "a wait for an unlocked screen",
                 lane_wait.SPACE: "a wait for free disk space", lane_wait.FOREGROUND: "a wait for the foreground",
                 "admitted": "admission"}


def progress_text(data):
    """The copy of a lane's log line (bytes) that a progress line shows: on one line, cut at PROGRESS_WIDTH, and such
    that no reader of a log takes it for a test count or an unmeasured test, or only its first word if it still would."""
    text = CONTROL_CHARACTERS.sub(" ", data.decode(errors="replace")).strip()[:PROGRESS_WIDTH]
    text = COUNTED_PHRASE.sub(lambda match: match.group(0).lower(), text)
    return text.split()[0] if lane_results.counted(text) is not None or lane_results.unmeasured_tests(text) else text


def spelled_seconds(seconds):
    """A span of seconds for a progress line: 45s, or 27m 03s."""
    seconds = int(seconds)
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"


def clock_line(config, lane, arguments=(), slowest=None):
    """The direct lane's timeout, its test allowance when supplied by a plugin or else declared by the lane
    (testAllowance, for a script that sets its own), its slowest measured step when it has one (slowest, as
    lane_timing.slowest_step gives it), and the heartbeat cadence."""
    settings = config.get("lanes", {}).get(lane, {})
    limits = f"its timeout is {parallel.lane_timeout(settings, arguments):g}s"
    words = settings.get("command")
    if not isinstance(words, list): words = []
    allowance = plugins.lane_test_allowance(words, arguments)
    declared = settings.get("testAllowance") if isinstance(settings, dict) else None
    if allowance is not None:
        limits += f" and the default test allowance is set to {allowance}s"
    elif type(declared) is int and declared > 0:
        limits += f" and its declared test allowance is {declared}s"
    said = f"{lane}'s log is arriving: {limits}; a heartbeat every {PROGRESS_INTERVAL:g}s says whether the log has grown"
    if slowest is not None:
        said += f", and names a quiet interval longer than its slowest measured step, " \
                f"{spelled_seconds(slowest['seconds'])} over its last {slowest['samples']} passing runs there"
    return said


class Progress:
    """A lane's run on another Mac, as this Mac sees it arrive: its progress lines relayed with the time they came,
    and a heartbeat that says only what is known, whether its log grew. An open connection is no progress, so a heartbeat
    never says a run is working: a reader compares its numbers. Nothing here can end the run: a stderr that has closed
    ends these lines, not the lane (a redirect's reader that left, say). A group's launcher reports member starts
    and ends. Only recognized device stages are relayed from member logs as they grow; the complete logs come back
    when the group ends (group_files). A single lane's heartbeat names a wait for its next progress line longer than
    its slowest measured step (slowest, lane_timing.slowest_step on host): the longest such wait in its recent passing
    runs, which widest_step() measures for this run. That is a report, never a stop: ending a stalled lane is
    vocaro/queuekeeper#70's measured policy. A connection that was lost (disconnected) neither judges nor measures, since
    its log's lines then arrive late or in a burst."""
    def __init__(self, lane, host, members, clock_said, clock=time.monotonic, slowest=None):
        self.lane, self.host, self.clock_said, self.clock = lane, host, clock_said, clock
        self.slowest = slowest if not members else None
        self.first, self.widest, self.lost = None, 0.0, False
        self.members, self.started, self.ended = frozenset(members), {}, set()
        self.member_stages = {}
        self.last_member_end = None
        self.began = self.beaten = clock()
        self.lines, self.lines_at_beat, self.latest = 0, 0, None
        self.relayed, self.last, self.closed = 0, None, False
        self.wait_status = None
        self.work_observation = None

    def tell(self, kind, text):
        if self.closed: return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try: print(f"remote: {kind} {stamp}: {text}", file=sys.stderr, flush=True)
        except (OSError, ValueError): self.closed = True

    def arrived(self, data):
        """Note a line of the lane's log (bytes), and relay it if it is a progress line."""
        moment = self.clock()
        if not self.lines and not self.members: self.tell("clock", self.clock_said)
        if self.first is None: self.first = moment
        self.lines, self.latest = self.lines + 1, moment
        text = progress_text(data)
        if (match := PROGRESS_LINE.match(text)) is None: return
        self.widest = max(self.widest, moment - self.quiet_since())
        device = offload_host.device_stage(data)
        report = f"{device[0]}: {device[1]}" if device else match[0].strip(" :")
        direct_status.observe(host=self.host, state=direct_status.PROGRESS, stage=report)
        self.last = (text, moment)
        self.reported(text)

    def quiet_since(self):
        """When the wait for the next progress line began: the last one's arrival, else the log's first line's."""
        return self.last[1] if self.last is not None else self.first

    def disconnected(self):
        """The connection ended before the run did: from here its lines arrive late, so nothing is judged or measured."""
        self.lost = True

    def widest_step(self):
        """The longest wait between progress lines over this run's log, its end included, in seconds; None when this
        run cannot measure one: a group, a log with no progress line, or a connection that was lost."""
        if self.members or self.lost or self.last is None or self.latest is None: return None
        return max(self.widest, self.latest - self.last[1])

    def reported(self, text):
        if self.relayed < PROGRESS_LINES:
            self.tell("progress", text)
        elif self.relayed == PROGRESS_LINES:
            logs = "the member logs hold" if self.members else "the run's log holds"
            self.tell("progress", f"{PROGRESS_LINES} progress lines shown; the heartbeat quotes only the latest from here, "
                                  f"and {logs} them all")
        self.relayed += 1

    def group_output(self, data):
        """Track the group launcher's reports for declared members, without interpreting their command output."""
        if not self.members: return
        line = data.decode(errors="replace").rstrip("\r\n")
        if line.startswith("RUN ") and (name := line[4:]) in self.members:
            if name not in self.started and name not in self.ended:
                self.started[name] = self.clock()
            return
        if line.startswith("NOT SELECTED "):
            outcome, name = "NOT SELECTED", line.removeprefix("NOT SELECTED ")
        elif ending := GROUP_MEMBER_END.fullmatch(line):
            outcome, name = ending.groups()
        else:
            return
        if name in self.members and name not in self.ended:
            self.started.pop(name, None)
            self.member_stages.pop(name, None)
            self.ended.add(name)
            self.last_member_end = (name, outcome.lower(), self.clock())

    def group_stage(self, data):
        """Accept only recognized device stages for members in this dispatch's plan."""
        try: record = json.loads(data)
        except ValueError: return
        if not isinstance(record, dict): return
        name, stage, device = (record.get(key) for key in ("member", "stage", "device"))
        if not all(isinstance(field, str) for field in (name, stage, device)): return
        if name not in self.members or name in self.ended or stage not in offload_host.MEMBER_STAGES \
                or len(device) > 80 or not offload_host.MEMBER_DEVICE.fullmatch(device):
            return
        words = f"{stage}: {device}"
        self.member_stages[name] = (words, self.clock())
        report = f"{progress_text(name.encode())[:45]}: {words}"
        direct_status.observe(host=self.host, state=direct_status.PROGRESS, stage=report)
        self.reported(report)

    def member_heartbeat(self, name, began, moment):
        shown = progress_text(name.encode())[:45]
        age = spelled_seconds(moment - began)
        if name in self.member_stages:
            words, heard = self.member_stages[name]
            return f"{shown} ({age} ago; last stage {words}, {spelled_seconds(moment - heard)} ago)"
        return f"{shown} ({age} ago)"

    def waited(self, status):
        """Remember the receiver's reported state, without copying its reason into the heartbeat."""
        words = PROGRESS_WAIT.get(status)
        if words: direct_status.observe(host=self.host, state=f"receiver reported {words}")
        if not words: self.wait_status = None
        elif self.wait_status is None or words != self.wait_status[0]:
            self.wait_status = (words, self.clock())

    def observed_work(self, record):
        """Keep the latest elapsed-work snapshot from this dispatch's original connection."""
        if record is None:
            self.work_observation = None
        elif not self.members and isinstance(record, dict) and record.get("lane") == self.lane:
            elapsed = record.get("elapsedSeconds")
            if type(elapsed) is int and 0 <= elapsed <= 2**31 \
                    and (self.work_observation is None or elapsed > self.work_observation[0]):
                self.work_observation = (elapsed, self.clock())

    def beat(self):
        """Say what has arrived since the last heartbeat, when one is due. Called only when no line is arriving, so
        that a heartbeat does not fall inside a block of the run's own output, such as the lanes' times."""
        moment = self.clock()
        if moment - self.beaten < PROGRESS_INTERVAL: return
        self.beaten, grew, self.lines_at_beat = moment, self.lines - self.lines_at_beat, self.lines
        since = spelled_seconds(moment - self.began)
        if self.members:
            said = "its member logs come back when it ends"
            if self.last_member_end is not None:
                name, outcome, ended = self.last_member_end
                shown = progress_text(name.encode())[:45]
                said += f"; member end reports: {len(self.ended)} of {len(self.members)}, " \
                        f"latest {shown} ({outcome}, {spelled_seconds(moment - ended)} ago)"
            if self.started:
                active = list(self.started.items())
                shown = ", ".join(self.member_heartbeat(name, began, moment) for name, began in active[:4])
                more = f" and {len(active) - 4} more" if len(active) > 4 else ""
                said += f"; members reported started, with no end yet: {shown}{more}"
            else:
                said += "; no member starts without an end report"
        elif self.latest is None:
            said = "no line of its log yet"
            if self.wait_status is not None:
                words, observed = self.wait_status
                said += f"; receiver reported {words} {spelled_seconds(moment - observed)} ago"
            else:
                said += ", so it has not started or has written nothing"
        elif grew:
            said = f"its log grew by {grew} line{'' if grew == 1 else 's'}, the latest {spelled_seconds(moment - self.latest)} ago"
        else:
            said = f"its log has not grown for {spelled_seconds(moment - self.latest)}, so nothing shows it moving"
        if self.work_observation is not None:
            elapsed, heard = self.work_observation
            age = moment - heard
            if elapsed > 0 and 0 <= age <= offload_host.WORK_OBSERVATION_SECONDS * 2:
                said += f"; last receiver observation (heard {spelled_seconds(age)} ago): " \
                        f"at least {spelled_seconds(elapsed)} of lane work had elapsed"
        if self.last is not None:
            said += f"; last progress line {spelled_seconds(moment - self.last[1])} ago: {self.last[0]}"
        if self.slowest is not None and not self.lost and self.first is not None \
                and (quiet := moment - self.quiet_since()) > self.slowest["seconds"]:
            said += f"; no progress line for {spelled_seconds(quiet)}, longer than its slowest measured step of " \
                    f"{spelled_seconds(self.slowest['seconds'])} over its last {self.slowest['samples']} passing runs " \
                    f"on {self.host}, so it may have stalled; nothing here stops it"
            direct_status.observe(host=self.host, state=direct_status.QUIET)
        self.tell("heartbeat", f"{self.lane} on {self.host}, {since} in: {said}")


def slowest_step(root, config, lane, host):
    """Lane's slowest measured step on host from this Mac's timing history (lane_timing.slowest_step), or None,
    as when the history cannot be read."""
    from . import lane_timing
    try:
        return lane_timing.slowest_step(git_state.project_name(root, config), lane, host)
    except Exception:  # noqa: BLE001 - a history that cannot be read judges nothing
        return None


def record_step(root, config, lane, host, seconds):
    """Keep a passing run's longest wait between progress lines in this Mac's timing history; never fails the run."""
    from . import lane_timing
    try:
        lane_timing.record_step(git_state.project_name(root, config), lane, host, seconds)
    except Exception:  # noqa: BLE001 - lane_timing.append says on stderr why a history was not written
        pass


def timing_marks(root, config):
    """The newest stale mark of each lane of the project in this Mac's timing history (lane_timing.stale_marks), or
    nothing when it cannot be read."""
    from . import lane_timing
    try:
        return lane_timing.stale_marks(git_state.project_name(root, config))
    except Exception:  # noqa: BLE001 - a mark that cannot be read sends nothing
        return {}


def judged_lane(config):
    """The lane whose failed test this command reruns for the merge queue (JUDGED_LANE), or None."""
    lane = os.environ.get(JUDGED_LANE)
    return lane if lane in config.get("lanes", {}) else None


class Eligibility:
    """Whether a Mac may take a lane, or a command with labels, by what its settings' labels do not say: its owner's
    exclusions, and a fresh check of the declared toolchains the work needs (vocaro/queuekeeper#706). With both, it is a
    rerun of the lane's failed test, which goes only where the lane may."""
    def __init__(self, root, config, *, lane=None, labels=()):
        lanes = config.get("lanes", {})
        self.config, self.project = config, git_state.project_name(root, config)
        self.lanes = [lane, *lanes.get(lane, {}).get("parallel", [])] if lane else []
        self.tools = toolchains.required(config, dict.fromkeys(
            [*(needed_toolchains(lanes, lane) if lane else ()), *labels]))

    def excluded(self, reading):
        """Why the owner of the Mac read as reading keeps the work off it, or None."""
        return offload_host.excluded(reading, self.project, self.tools, self.lanes)

    def refusal(self, host, reading, *, recorded=False, revision=None):
        """Why the Mac read as reading does not take the work, as an Unfit, or None."""
        if why := self.excluded(reading): return Unfit(f"{farm.named(host) if host else HERE}: {why}")
        failure = toolchain_refusal(host, self.config, self.tools, revision=revision, recorded=recorded)
        return Unfit(failure) if failure else None

    def known(self, host, reading):
        """refusal by the Mac's last check, which runs nothing there. None too where no check was kept: placement's
        fresh check then decides."""
        if why := self.excluded(reading): return Unfit(f"{farm.named(host) if host else HERE}: {why}")
        failure = toolchain_refusal(host, self.config, self.tools, recorded=True)
        return None if failure is None or isinstance(failure, Unchecked) else Unfit(failure)


class Unchecked(str):
    """A toolchain_refusal without a whole check behind it, which says nothing of the Mac's tools."""


def toolchain_check(host, labels):
    """The command that checks the toolchains labels on the Mac at host, or with None on the Mac it is run on."""
    return shlex.join(["qk", "remote", "setup", "--check", *[word for label in labels for word in ("--toolchain", label)],
                       "--host", farm.named(host) if host else farm.THIS_MAC[0]])


def toolchain_refusal(host, config, labels, *, revision=None, recorded=False, independent=False, found=None):
    declarations = toolchains.required(config, labels)
    if not declarations:
        return None
    mac = farm.named(host) if host else HERE
    try:
        if host:
            checks = ask(host, {"project": config["name"], "revision": revision, "toolchains": declarations,
                               "combined": not independent, "recorded": recorded}, program=toolchains.__file__,
                         unsent=True, timeout=30 + 15 * sum(len(entry["tools"]) for entry in declarations.values()))
        elif recorded:
            checks = toolchains.recorded(config["name"], declarations)
        else:
            checks = (toolchains.verify_each(declarations, os.environ) if independent else
                      toolchains.verify(declarations, toolchains.environment(declarations, os.environ)))
            toolchains.keep(config["name"], revision, checks, declarations=declarations)
    except (Unavailable, OSError, ValueError) as error:
        return Unchecked(f"{mac}: toolchain check unavailable: {error}")
    if not toolchains.complete(declarations, checks):
        return Unchecked(f"{mac}: toolchains {', '.join(declarations)} unverified; "
                         f"run `{toolchain_check(host, declarations)}`")
    if toolchains.passed(checks):
        if found is not None: found.update(checks)
        return None
    failed = [label for label, tools in checks.items() if not toolchains.passed({label: tools})]
    return f"{mac}: {'; '.join(toolchains.lines(checks))}; verify with `{toolchain_check(host, failed)}`"


def toolchain_readings(project, config, *, revision, recorded=False):
    """How config's declared toolchains read on this Mac and each Mac that takes work, each toolchain by itself: (what is
    wrong with the Macs that could not be read, {label: why each Mac that fails it or excludes it does}, {label: {the
    Mac, None for this one: its tools' readings}} for the Macs that pass). recorded reads the last checks kept."""
    problems, failures, passing = [], {}, {}
    for host in (None, *farm.destinations()):
        mac = farm.named(host) if host else HERE
        try:
            reading = capacity_there(host) if host else settings_here()
        except Unavailable as error:
            reading = str(error)
        if (why := settings_reading(reading)) is not None:
            problems.append(f"{mac}: declared toolchains unverified: {why}")
            continue
        for label in config["toolchains"]:
            if why := offload_host.excluded(reading, project, [label]):
                failures.setdefault(label, []).append(f"{mac}: {why}")
                continue
            found = {}
            if reason := toolchain_refusal(host, config, [label], revision=revision, recorded=recorded, independent=True,
                                           found=found):
                failures.setdefault(label, []).append(reason)
                continue
            passing.setdefault(label, {})[host] = found.get(label, {})
    return problems, failures, passing


def toolchain_doctor(root, config, *, check_only=False):
    """What `qk doctor` says of the declared toolchains, checking only landed declarations; inspection-only mode reads
    advisory evidence. A Mac that fails a check is no fault while another passes it, since work goes there. What is:
    a toolchain no Mac passes, and a tool whose version differs between the Macs that pass (vocaro/queuekeeper#706)."""
    declared = config.get("toolchains")
    if not declared:
        return []
    revision = git_state.git(root, "rev-parse", "--verify", "origin/main^{commit}")
    source = git_state.git(root, "show", f"{revision}:queuekeeper.json") if revision else None
    try:
        landed = json.loads(source) if source else {}
    except ValueError:
        landed = {}
    # Never execute newly introduced verification argv merely because doctor inspected a branch.
    recorded = check_only or not isinstance(landed, dict) or landed.get("toolchains") != declared
    warnings, failures, passing = toolchain_readings(git_state.project_name(root, config), config, revision=revision,
                                                     recorded=recorded)
    for label in declared:
        if label not in passing:
            warnings.append(f"no Mac passes the check of the toolchain {label}, so the work that needs it cannot run: "
                            + ("; ".join(failures.get(label, [])) or "none could be read"))
    for label, macs in passing.items():
        for tool in declared[label]["tools"]:
            found = {farm.named(host) if host else HERE: tools[tool]["version"] for host, tools in macs.items()
                     if tools.get(tool, {}).get("version")}
            if len(set(found.values())) > 1:
                warnings.append(f"{label}: {tool} differs between the Macs that pass its check ("
                                + ", ".join(f"{mac} {version}" for mac, version in found.items())
                                + "), so a lane's result may depend on the Mac; set verify.version, or run "
                                f"`qk remote setup --upgrade --toolchain {label}`, which shows what upgrading it would "
                                "change on each Mac")
    return warnings


def execute(root, config, host, work, *, lane=None, arguments=(), expect=None, decline=False, lease=None,
            serial=False, subdirectory=None, sent=None, changes=False, slot=None, slot_wait=None, explicit_run=False,
            strict_offer=False, admission_deadline=None, provision=True, queue_gate=False, sender_place=None,
            wait=None):
    """Run queuekeeper's work on another Mac and return its exit status, with the log and receipt kept here.

    work is another Mac's queuekeeper arguments: run [--serial] [--expect N] LANE [-- ARGUMENTS] or
    admit [--exclusive | --model] -- COMMAND, which runs in the checkout's root, or in its subdirectory
    when one is named. It runs at HEAD, or at a snapshot commit of the working tree when that has
    uncommitted changes. A lane group's lanes' logs and receipts come back under the results' lanes/
    once the run there ends, however it ended (group_files), and what a lane wrote under its results'
    results/ comes back under the results' results/ (RESULTS). Another Mac waits for a checkout and
    for its own admission; with decline, it refuses work it cannot start now instead, and Busy says
    why, as it does when no checkout came free in time. Unreachable says that ssh could not reach another
    Mac before the work was sent, and Misconfigured what of another Mac's configuration kept
    the work from running there, and what fixing it takes. Another Mac's device record defers
    physical devices to this Mac's, and lease gives the run the reservations it carries from here.
    serial says the work runs a group's lanes in turn: the serial reference, whose result, like a
    snapshot's, is no commit's pass. sent, when given, keeps what the first call sent: a later call
    with it offers the same commits again, without a snapshot, the preparing connection or a push,
    since another Mac holds them. With changes, what the command changed in the checkout's files that Git
    does not ignore comes back as a patch, CHANGES, beside the results (offload_host.gather_changes), and sent's
    ran says where the results are and what the patch holds (brought_back). With slot, only that checkout slot
    will do, and another Mac waits for it for slot_wait seconds (offload_host.claim); the receipt's
    checkoutSlot says which was asked for and given, where it is, and how long the wait for it took. An explicit_run
    (`qk remote run`) can qualify a Mac before labeling it and says the load of that Mac over the run, as its receipt
    there keeps it (lane_report.load_said). An automatically placed lane checks its labels again there. An automatic
    offer of a raw `qk admit` command sets provision=False, so the receiving Mac runs only the requested command.
    sender_place is the request's place in this Mac's queue, if it has one, and wait what all its dispatches share, by
    which the id of one that ran nothing still withdraws the request (withdraw_dispatch).

    The receipt's preparation records what came before another Mac's queue: the seconds of
    staging the commits, the preparing connection and the pushes here, each push's record (send),
    and each Mac's Git. The result's phases give another Mac's wait for a checkout, placing the
    commits there and each queuekeeper command, and the work's own receipt its queue's wait. A dispatch's
    results stay in a directory of their own as well as in the latest (file_results); a push that
    fails or is stopped leaves its preparation there, with nothing in the latest.
    """
    if "isolation" in config.get("lanes", {}).get(lane, {}):
        raise Misconfigured(f"{lane} requires isolation", "no isolation executor is available")
    from . import lane_timing
    options = work[:work.index("--")] if "--" in work else work
    labels = (needed_toolchains(config.get("lanes", {}), lane) if lane is not None else
              [word for flag, word in zip(options, options[1:]) if flag == "--label"])
    declared = toolchains.required(config, labels)
    if declared and (reason := toolchain_refusal(host, config, labels)):
        raise ToolchainMisconfigured(reason, "repair the named toolchain on the Mac")
    # Work sent to a Mac paused by now was sent there by name. A pause from here on finds it waiting, while the
    # commits are still being sent too, which can take minutes.
    if host:
        for mac in farm.read():
            if mac["ssh"] == host and (why := offload_host.scheduled_downtime(mac.get("downtime"))):
                raise Paused(f"{mac['name']} {why}")
    sent_to_paused = host in farm.resting()
    preserve = preserve_results()
    toolkit = Path(TOOLKIT_ROOT).resolve()
    dispatch = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}"
    name = lane if lane is not None else "admit"
    base = Path(root) / ".build/queuekeeper/remote"
    if sent:
        commit, head, project, kit, developer, local = (sent[key] for key in ("commit", "head", "project", "kit",
                                                                             "developer", "local"))
        matches = sent.get("matches", [])
        preparation = {**sent["preparation"], "offeredAgain": True} if sent.get("preparation") else None
    else:
        preparation = {"git": {"here": offload_host.output(["git", "--version"])}, "seconds": {}, "sends": []}
        # Staging: the snapshot, when the working tree has changes, and the toolkit's commit.
        began = time.monotonic()
        try:
            commit, head = snapshot(root)
            directory = checkout_name(root)
            kit = None
            project = {"directory": directory, "repository": f"repositories/{directory}.git", "commit": commit,
                       "ref": f"{REF}{commit}"}
            if toolkit == Path(root).resolve():
                project["origin"] = origin(root)
            else:
                # Its checkout there is a worktree of a bare repository, which has no origin unless it is given one.
                project["origin"] = project_origin(root)
                # The toolkit's working tree goes as the project's does, a snapshot when it has changes
                # (owner's decision, historical issue 104), but a clean checkout on main that is only
                # behind sends origin/main instead (owner's decision, historical issue 227).
                kit_commit, kit_head = snapshot(toolkit)
                kit_directory = checkout_name(toolkit)
                upstream = followed(toolkit, kit_commit, kit_head)
                sending_kit = upstream or kit_commit
                kit = {"directory": kit_directory, "repository": f"repositories/{kit_directory}.git",
                       "commit": sending_kit, "head": upstream or kit_head, "ref": f"{REF}{sending_kit}",
                       "origin": origin(toolkit)}
                if upstream:
                    kit.update(checkoutHead=kit_head, behind=git_state.behind(toolkit) or 0)
        except RuntimeError as error:  # Git cannot name a commit to send, so nothing is sent.
            raise Unavailable(str(error)) from error
        preparation["seconds"]["staging"] = round(time.monotonic() - began, 3)
        developer = developer_directory()
        matches, read = dispatch_match(developer)
        local = {**offload_host.identity(developer), "reads": read}
    kept = store(root) / commit
    members = group_files(config, lane)
    returns = [*(members or []), RESULTS] if lane is not None else [CHANGES] if changes else None
    # Only commits go to another Mac for the folders beside the project, so one its origin lacks cannot run there.
    unsent = pins.local(pins.held())
    if unsent:
        raise ValueError(f"{name} not sent to {host}: {' and '.join(unsent)} {'is' if len(unsent) == 1 else 'are'} "
                         "pinned for this run at a commit its origin does not hold, which another Mac cannot "
                         "fetch; push it, or run on this Mac with --here")
    screen = lane is not None and unlocked_screen(config.get("lanes", {}), lane)
    # A retry's --unlocked-screen is in this process's lane settings, not in the commit sent.
    # The receiving qk run must check and watch the screen even after placement.
    if screen and work[:1] == ["run"]:
        work = ["run", "--unlocked-screen", *work[1:]]
    plan = {"root": ROOT, "checkouts": CHECKOUTS, "project": project, "toolkit": kit, "work": work,
            # The folders beside the project its plugins load from, each at the commit this run pinned, which another
            # Mac takes from its own checkout of the folder (pins.dispatched, offload_host.place_siblings).
            "siblings": pins.dispatched(root, sibling_declarations(root)),
            "decline": decline, "busy": BUSY,
            **({"checkLaneLabels": True} if not explicit_run and lane is not None
               and needed_labels(config.get("lanes", {}), lane) else {}),
            "unlockedScreen": screen,
            **({"queueGate": True} if screen and queue_gate else {}),
            "provision": provision and "provision" in config.get("lanes", {}) and lane != "provision",
            **({"toolchainCheck": {"project": config["name"], "revision": commit,
                                  "toolchains": declared, "combined": True, "requirePassed": True}} if declared else {}),
            "location": developer, "matches": matches,
            "log": f".build/queuekeeper/{lane}/run.log" if lane is not None else None,
            "wait": lane_wait.relative(lane) if lane is not None else None,
            "receipt": f".build/queuekeeper/{name}/source.json",
            "returns": {"directory": f".build/queuekeeper/{name}", "paths": returns} if returns else None,
            "memberStages": bool(members),
            "changes": f".build/queuekeeper/{name}/{CHANGES}" if changes else None,
            **dict(zip(("deviceRecord", "deviceSetup"), device_keeping(host, local["name"]))),
            "lease": lease.plan(local["name"]) if lease is not None else None,
            "dispatcher": local["name"], "subdirectory": subdirectory, "silence": HEARTBEAT_SILENCE,
            # The lanes' timing history marked stale here, which that Mac's history does not hold (lane_timing).
            **({"timingStale": stale} if (stale := timing_marks(root, config)) else {}),
            **lane_timing.timeout_exclusion_fields(),
            # Its admissions there name the repository, branch, worktree and session here (resources.work_origin).
            **({"origin": sender} if (sender := resources.work_origin()) else {}),
            **({"checkoutSlot": slot, "checkoutWait": slot_wait} if slot is not None else {})}
    # A run that uses this Mac's device reservations ends with its connection (Lease). Any other outlives it, within
    # its own bound, for a later connection to collect (Frames, offload_host.Journal; historical issue 321).
    detached = detached_seconds(config, lane, work, provision=provision, checkout_wait=slot_wait) \
        if lease is None else None
    journal = f"{dispatch}-{uuid.uuid4().hex[:8]}"
    if detached is not None: plan["detach"] = {"id": journal, "seconds": detached}
    if strict_offer: plan["admissionOffer"] = journal
    can_withdraw = (not strict_offer and not queue_gate and not os.environ.get(QUEUE_GATE)
                    and not os.environ.get(DISPATCHER) and bool(resources.withdrawal_owner()))
    control_only = lease is not None and can_withdraw
    # Without a session that could withdraw it by hand too: a pause of the Mac ends its wait (PauseWatch).
    controlled = lease is not None and not strict_offer
    # Whether this session can withdraw the run by its dispatch id (withdraw_dispatch), and so is told how.
    withdrawable = can_withdraw if decline else bool(resources.withdrawal_owner())
    if controlled: plan["control"] = journal
    withdraw_offer = decline and (detached is not None or control_only) and can_withdraw
    if withdraw_offer: plan["withdrawOffer"] = True

    at = commit[:12] if commit == head else f"{commit[:12]}, a snapshot of the working tree on {head[:12]},"
    if kit_snapshot(kit):
        at += f" with the toolkit at {kit['commit'][:12]}, a snapshot of its working tree on {kit['head'][:12]},"
    if sent:
        print(f"remote: offering {at} to {host} again", file=sys.stderr, flush=True)
    else:
        # Before anything is sent, so that the slots and admission a crashed dispatcher's run holds come free for this.
        stop_dead_dispatches()
        # A snapshot's result is no commit's pass, which nothing else says until a release workflow stops for it
        # (historical issue 197).
        why = uncounted(root, lane) if lane is not None and commit != head and not arguments and expect is None \
            and not serial else None
        if why: print(f"remote: {why}", file=sys.stderr, flush=True)
        repositories = [f"{ROOT}/{part['repository']}" for part in (project, kit) if part is not None]
        # Two first dispatches of a project at once both create its repository, and one `git init` then
        # fails with "cannot mkdir ...: File exists"; once the other's has finished, a second leaves its
        # repository as it is.
        init = lambda path: f"git init --bare --quiet {shlex.quote(path)}"
        prepare = " && ".join([f"mkdir -p {shlex.quote(ROOT + '/repositories')}", *(
            f"{{ [ -d {shlex.quote(path)} ] || {init(path)} 2>/dev/null || {{ sleep 1; {init(path)}; }}; }}"
            for path in repositories)])
        print(f"remote: sending {at} to {host}", file=sys.stderr, flush=True)
        if kit is not None and kit.get("checkoutHead"):
            print(f"remote: {following_line(kit)}", file=sys.stderr, flush=True)
        elif kit is not None:
            gap = toolkit_gap(toolkit)
            if gap: print(f"remote: {gap}", file=sys.stderr, flush=True)
        # The connection that prepares the repositories also lists what earlier runs left running there,
        # before any work is sent: a connection to another Mac can take seconds of its own. It has
        # each repository name the commits its checkouts hold, which the pushes then need not send.
        attempt, moment = asleep(), time.monotonic()
        # It also fast-forwards another Mac's own toolkit checkout when it can, which no run there uses
        # (historical issue 203): bounded, and nothing of it stops the work.
        census = census_command(repositories, reap_request(root), update=update_request(),
                                siblings=sibling_requests(root))
        prepared = ssh(host, f"{prepare} || exit $?\n{census} || true",
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
        preparation["seconds"]["connection"] = round(time.monotonic() - moment, 3)
        # ssh's own failures, a name that does not resolve among them, exit 255. Nothing is sent yet.
        if prepared.returncode == 255: raise ssh_failure(host, prepared.stderr, attempt)
        if prepared.returncode:
            raise Misconfigured(f"{host} could not prepare ~/{ROOT} (exit {prepared.returncode}): "
                                f"{last_line(prepared.stderr) or 'no output'}",
                                f"make ~/{ROOT} writable there and install the Xcode this Mac uses, with its license "
                                "accepted and its first launch run")
        for line in reap_lines(host, final_object(prepared).get("reap"), listing=False):
            print(f"remote: {line}", file=sys.stderr, flush=True)
        for line in leftover_lines(host, *read_census(prepared)):
            print(f"remote: {line}", file=sys.stderr, flush=True)
        answered = final_object(prepared)
        updated, _ = toolkit_line(host, answered.get("toolkitCheckout"))
        if updated: print(f"remote: {updated}", file=sys.stderr, flush=True)
        for found in answered.get("siblingCheckouts") or []:
            updated, _ = toolkit_line(host, found, what="checkout")
            if updated: print(f"remote: {updated}", file=sys.stderr, flush=True)
        advertised = answered.get("advertised") if isinstance(answered.get("advertised"), dict) else {}
        preparation["git"]["there"] = answered.get("git")
        moment = time.monotonic()
        pushes = [(root, repositories[0], commit), *([(toolkit, repositories[1], kit["commit"])] if kit else [])]
        try:
            for checkout, repository, pushing in pushes:
                record = send(checkout, host, repository, pushing, advertised.get(repository), preparation["sends"])
                print(f"remote: sent {pushing[:12]} to ~/{repository} in {sending(record)}", file=sys.stderr, flush=True)
        except (Misconfigured, processes.Interrupted) as error:
            # What the preparation cost and how it ended stay, unique to this dispatch; the latest results stay whole.
            receipt = {"host": host, "commit": commit, "head": head, "snapshot": commit != head,
                       **toolkit_identity(kit, commit), "lane": lane, "arguments": list(arguments),
                       "work": work, "local": local, "preparation": preparation, "stage": "preparation",
                       "outcome": "failed-or-interrupted", "error": str(error)}
            own = file_results(base, name, dispatch, receipt=receipt, latest=False, preserve=preserve)
            print(f"remote: nothing ran on {host}; the record of what was sent is {own / 'source.json'}",
                  file=sys.stderr, flush=True)
            raise
        preparation["seconds"]["send"] = round(time.monotonic() - moment, 3)
        if sent is not None:
            sent.update(commit=commit, head=head, project=project, kit=kit, developer=developer, local=local,
                        matches=matches, preparation=preparation)
    if processes.requested() is not None:
        raise processes.Interrupted(processes.requested(), f"before {called(host)} started the run")

    results = base / name
    # Results are staged, so a refusal leaves the previous run's whole.
    staging = results.with_name(f".{name}.{os.getpid()}")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    started, slept = time.time(), asleep()
    # A plan and its reattach are sent only the part of the file they run (plan_program).
    source = plan_program(Path(offload_host.__file__).read_text())
    plan["requestAge"] = max(0, time.time() - resources.request_started())
    if sent is not None and "requestStarted" in sent:
        plan["requestStarted"] = sent["requestStarted"]
    # The place the work holds in that Mac's queue while it waits (Places), which its admissions there pass.
    if resources.request_place(): plan["heldPlace"] = resources.request_place()
    if admission_deadline is not None:
        left = admission_deadline - time.monotonic()
        if left <= 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise Busy("the admission wait expired before sending the lane")
        plan["admissionOfferSeconds"] = left
    command = [*SSH, *moved(host), host, login(host_command(source, json.dumps(plan), announce=True))]
    stopping, watcher = None, None
    record = remember_dispatch(journal, host, decline, withdraw_offer, control_only, wait) \
        if detached is not None or control_only else None
    if sender_place is not None:
        # Nothing is sent once a withdrawal was accepted, nor while it cannot be told whether one was.
        try: sender_place.bind_offer(journal if record is not None and withdrawable else None)
        except BaseException as error:
            if record is not None:
                with contextlib.suppress(OSError): record.unlink()
            shutil.rmtree(staging, ignore_errors=True)
            if isinstance(error, OSError):
                # Busy, so that a request that goes on waiting offers itself again.
                raise Loaded(f"the dispatch to {host} could not be recorded on this Mac: {error}") from error
            raise
    # A lane's log comes as it grows. An `qk admit` command's output comes on stdout, live, already.
    group = config.get("lanes", {}).get(lane, {}).get("parallel") or ()
    # Only a whole single lane's passing run measures its slowest step, so only one is judged against it.
    measured = lane is not None and not group and not arguments and expect is None and not serial
    slowest = slowest_step(root, config, lane, host) if measured else None
    progress = Progress(name, host, group, clock_line(config, lane, arguments, slowest), slowest=slowest) \
        if lane is not None else None
    lane_wait.sent(host)
    if progress is not None: direct_status.observe(host=host, state="offered", stage=None)
    with (staging / "run.log").open("wb") as log, (staging / "output.log").open("wb") as output:
        frames = Frames(staging, log, output, returns, host, progress)

        # Work sent to wait there, which no offer asks about again.
        watch = PauseWatch(host, journal, frames, source, controlled) \
            if (detached is not None or controlled) and not (decline or strict_offer or sent_to_paused) else None

        def stop_wanted():
            """Note a stop that has been asked for, once, and whether one has."""
            nonlocal stopping
            bounded = lease is not None and lease.expired()
            if (processes.requested() is not None or bounded) and stopping is None:
                stopping = time.monotonic()
                if bounded:
                    lease.timed_out = True
                    print(f"remote: the run reached its {lease.run['boundSeconds']}s bound, which its device "
                          f"reservations set; asking {host} to stop it", file=sys.stderr, flush=True)
                else:
                    print(f"remote: stop requested; asking {host} to stop the run", file=sys.stderr, flush=True)
            return stopping is not None

        def carry(channel, begun=None):
            """Take what channel brings, until its end, saying a stop to another Mac when one comes. begun is called
            before any of it is read. Return ssh's last diagnostic only if it failed without bringing any frames
            on this connection. The connection ends and its pipes close however this returns."""
            nonlocal watcher
            lines, told = queue.Queue(), False
            answered, last = False, None
            def relay():
                try:
                    with channel.stdout:
                        for line in iter(channel.stdout.readline, b""): lines.put(line)
                finally:
                    lines.put(None)
            reader = threading.Thread(target=relay, daemon=True)
            try:
                if begun is not None: begun()
                reader.start()
                while True:
                    if stop_wanted() and not told:
                        told = True
                        tell(channel, b"stop")
                    if stopping is not None and time.monotonic() - stopping > STOP_WAIT and channel.poll() is None:
                        print(f"remote: {host} did not finish stopping in {STOP_WAIT}s; closing the connection",
                              file=sys.stderr, flush=True)
                        channel.terminate()
                    try:
                        line = lines.get(timeout=0.1)
                    except queue.Empty:
                        if progress is not None and stopping is None: progress.beat()
                        continue
                    if line is None: break
                    kind = frames.take(line)
                    if not answered:
                        answered = kind in frames.KINDS
                        if not answered: last = line
                    if kind == b"J ":
                        # Before `attached`, which lets the run outlive this process.
                        if watcher is None and record is not None: watcher = watch_dispatcher(record, detached)
                        tell(channel, b"attached")
                    if kind in (b"J ", b"C "):
                        if not frames.said_withdraw and record is not None and withdrawable:
                            frames.said_withdraw = True
                            # True from here on, while it waits for a checkout there too (offload_host.Start).
                            print(f"remote: until {host} admits it, `qk admissions withdraw {journal}` withdraws it",
                                  file=sys.stderr, flush=True)
                    elif kind == b"R ": tell(channel, b"received")
                if channel.wait() == 255 and not answered and last:
                    return last.decode(errors="replace").strip()
            finally:
                disconnect(channel, reader)

        def collect():
            """Reconnect, as often as it takes, until a connection brings the run's result or says it has gone. This
            Mac's waking time counts, so that a sleep of any length leaves the tries it allows. A stop has its usual
            wait, within which a connection says it to another Mac."""
            print(f"remote: the connection to {host} ended. Reconnecting to collect the run's result",
                  file=sys.stderr, flush=True)
            if progress is not None: progress.disconnected()
            limit, tries, misses = time.monotonic() + detached + REATTACH_GRACE, 0, 0
            while frames.result is None and not frames.gone:
                if stop_wanted(): limit = min(limit, stopping + STOP_WAIT)
                if time.monotonic() >= limit: break
                if tries:
                    moment = time.monotonic()
                    while time.monotonic() - moment < REATTACH_PAUSE and not stop_wanted():
                        if progress is not None and stopping is None: progress.beat()
                        time.sleep(0.2)
                tries += 1
                frames.rewind()
                failure = carry(subprocess.Popen(
                    [*SSH, *moved(host), host, login(host_command(source, json.dumps(
                        {"reattach": {"root": ROOT, "id": journal}})))],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment()))
                if queue_gate and failure and not stop_wanted() and paused_gate_unreachable(host, failure):
                    misses += 1
                    if misses >= PAUSED_GATE_MISSES and not stop_wanted() and host in farm.resting():
                        print(f"remote: {host} is paused and its ssh port did not answer {misses} consecutive "
                              "reconnects or their probes. Returning the gate to the queue without a verdict",
                              file=sys.stderr, flush=True)
                        break
                else:
                    misses = 0
            return tries

        channel = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   env=environment())
        def connected():
            if lease is not None: lease.connected(channel.pid)
            threading.Thread(target=heartbeat, args=(channel, HEARTBEAT_SECONDS), daemon=True).start()
        carry(channel, connected)
        ended, said = channel.returncode, frames.stray
        lost_at, reconnections = time.time(), None
        if frames.result is None and frames.journaled: reconnections = collect()
        frames.close()
        rested = watch.took_back(frames.result) if watch is not None and stopping is None else None
        if watch is not None: watch.ended.set()
    result, framed, returned = frames.result, frames.framed, frames.returned
    # Its devices are free only once the run has ended there, which a lost connection does not say (vocaro/queuekeeper#740).
    if controlled and result is None and (frames.started or framed
                                          or ended == 255 and never_connected(host, said, slept) is None):
        lease.unconfirmed = not run_ended(host, journal, source)
    # Only a receiver's explicit pre-start refusal of this offer lets the bisect try another Mac.
    if strict_offer and result is not None and result.get("refused") and result.get("notStarted") != journal:
        result = None
    # An intent published before settlement can still be accepted remotely. A lost offer with an unresolved
    # withdrawal must end unmeasured rather than fall back. A confirmed busy decline is safe to retry.
    pending_withdrawal = False
    if record is not None:
        with dispatch_coordination():
            asked = withdrawal_intent(journal).is_file()
            # A direct dispatch can lose its result and the withdrawal reply just as an offer can.
            pending_withdrawal = result is None and asked
            # Taken back for a pause and withdrawn by its session at once: the session may have been told that nothing
            # will run, so the work goes to no other Mac.
            if asked: rested = None
            if result is not None or (not (strict_offer or pending_withdrawal)
                                      and (frames.gone or not frames.journaled)):
                idle = (bool(result.get("refused")) or rested is not None if result is not None
                        else not framed and stopping is None)
                if idle and wait is not None and can_withdraw: settle_dispatch(record)
                else:
                    with contextlib.suppress(OSError): record.unlink()
                if idle and sender_place is not None:
                    with contextlib.suppress(OSError, ValueError): sender_place.offer_settled()
    if pending_withdrawal:
        # The result frames may be lost even though the receiver published the binding cancellation. Query
        # only that receipt; this never asks the receiver to withdraw a newly admitted command.
        answer, _done = ask_withdrawal(host, journal, True, source, control_only=control_only)
        if (isinstance(answer, dict) and answer.get("withdraw") == "withdrawn"
                and answer.get("dispatch") == journal):
            result = {"exitStatus": BUSY, "withdrawn": journal, "withdrawalReceipt": answer, "stopped": False}
            with dispatch_coordination():
                with contextlib.suppress(OSError): record.unlink()
    # A stop that never reached the other Mac is left to the watcher, which goes on once this process has ended. A run
    # that was lost without one keeps its journal for whoever looks for it.
    if watcher is not None and (result is not None or stopping is None): release_watch(watcher)
    if result is None and not (strict_offer or pending_withdrawal) and not framed and stopping is None:
        # offload_host.py sent no frame, so nothing ran there unless its first words were lost.
        shutil.rmtree(staging, ignore_errors=True)
        if ended == 255: raise ssh_failure(host, said, slept, sent=True)
        if frames.started: raise host_crashed(host, Path(offload_host.__file__).name, ended, frames.said)
        raise no_toolkit(host, ended, said)
    if sent is not None and result is not None and "requestStarted" in result:
        # An opaque timestamp on this host: send it back unchanged, even after a checkout refusal.
        # Reconstructing it from elapsed age on every retry would add connection latency each time.
        sent["requestStarted"] = result["requestStarted"]
    if result is not None and result.get("refused"):
        shutil.rmtree(staging, ignore_errors=True)
        if result.get("busy"): raise Busy(f"{host} did not take it: {result['refused']}")
        # Its repository there is another project's: no fault of that Mac's settings, and this Mac can run it.
        if result.get("otherProject"): raise Unavailable(f"{host} did not take it: {result['refused']}; {result['fix']}")
        # Only this Mac knows the name that its farm gives the other.
        if result.get("toolchainRefusal"):
            raise ToolchainMisconfigured(f"{host} refused it: {result['refused']}",
                                         f"repair the tools and run `{toolchain_check(host, declared)}`")
        raise Misconfigured(f"{host} refused it: {result['refused']}",
                            result.get("fix") or f"repair on {host} what that names")
    if result is None:
        # A lost dispatch has no receipt. Keep its destination beside the log for queue diagnostics.
        with contextlib.suppress(OSError):
            (staging / DISPATCH_HOST).write_text(host + "\n")
        own = file_results(base, name, dispatch, staging, preserve=preserve)
        kept = f"~/{ROOT}/{offload_host.JOURNALS}/{journal}" if (frames.journaled or strict_offer or (pending_withdrawal and not control_only)) else None
        raise Lost(lost(host, ended, said, started, slept, own / "output.log", journal=kept, gone=frames.gone,
                        unconfirmed=lease.unconfirmed if controlled else None))
    # commit is what ran there: HEAD, or a snapshot of the working tree on it. ranOn and mac say where, as
    # a run on this Mac's receipt does, so that the share of each Mac's work can be counted.
    receipt = {"ranOn": farm.named(host), "mac": (result.get("host") or {}).get("name"), "host": host,
               **farm_mac(host),
               "commit": commit, "head": head, "snapshot": commit != head,
               **toolkit_identity(kit, commit), "lane": lane, "arguments": list(arguments),
               "expect": expect, "work": work, "local": local, "result": result, "dispatched": started,
               "preparation": preparation,
               **({"connection": {"lostAt": lost_at, "reconnections": reconnections, "ssh": ended}}
                  if reconnections is not None else {}),
               **({"serial": True} if serial else {}), **({"returned": returned} if members or returned else {}),
               **({"subdirectory": subdirectory} if subdirectory else {})}
    wait = (result.get("phases") or {}).get("claim")
    if slot is not None:
        receipt["checkoutSlot"] = {"requested": slot, "assigned": result.get("slot"), "path": result.get("checkout"),
                                   "waitSeconds": wait}
    if rested is not None:
        receipt["pausedThere"] = rested
        own = file_results(base, name, dispatch, staging, receipt, latest=False, preserve=preserve)
        print(f"remote: {name} left {farm.named(host)}'s queue before it started; record in {own}", file=sys.stderr,
              flush=True)
        raise Paused(rested)
    # A run withdrawn before its first command there says what it was doing, whichever kind it is.
    doing = result.get("withdrawnWhile")
    if (withdraw_offer or control_only or doing or pending_withdrawal) and result.get("withdrawn") == journal \
            and result.get("exitStatus") == BUSY:
        own = file_results(base, name, dispatch, staging, receipt, latest=False, preserve=preserve)
        print(f"remote: {name} withdrawn on {host}{f' {doing}' if doing else ''}; "
              f"{'no further offer or local admission' if withdraw_offer or control_only else 'nothing ran'}; "
              f"record in {own}", file=sys.stderr, flush=True)
        if lease is not None: raise resources.Withdrawn(f"{journal} was withdrawn on {host}")
        return BUSY
    # A whole lane's pass is held to its count's history here, where the repository's kept runs are: the Mac that ran
    # it holds none of this repository's (count_history).
    nested_passes = []
    if lane is not None and not arguments and expect is None:
        declared, own_falls = [], []
        nested_passes = dispatched_lanes(root, config, kept.parent, receipt, staging, returned, falls=declared)
        if commit == head and not serial and not members:
            held_to_history(root, lane, receipt, declared=declared, falls=own_falls)
        # A lane sent from within another run here tells that run, as one run here does (cli.held_to_history).
        count_history.declare_up(lane, declared if config.get("lanes", {}).get(lane, {}).get("parallel") else own_falls)
    own = file_results(base, name, dispatch, staging, receipt, preserve=preserve)
    if sent is not None:
        sent["ran"] = {"mac": farm.named(host), "results": str(own), "checkout": result.get("checkout"), "changes": result.get("changes"),
                       "returned": CHANGES in returned}
    # A snapshot's result stays here: no branch holds it, so it is no commit's pass. Nor is a group's
    # serial reference: the group's pass is its lanes' side by side.
    if lane is not None and not arguments and expect is None and commit == head and not serial \
            and not kit_snapshot(kit):
        keep(kept, lane, receipt, own / RESULTS)
        if result["exitStatus"] == 0:
            for nested_name, inner, results_path in nested_passes:
                nested_result = {"exitStatus": 0, "outcome": "passed", "stopped": False, "receipt": inner}
                keep(kept, nested_name, {**receipt, "lane": nested_name, "outerLane": lane, "result": nested_result},
                     own / results_path)
    if slot is not None and result.get("slot") is not None:
        print(f"remote: checkout slot {slot}, as requested, at {result.get('checkout')}, after {wait}s waiting for it",
              file=sys.stderr, flush=True)
    if preparation:
        print(f"remote: {preparing(preparation, result.get('phases') or {}, result.get('receipt'))}", file=sys.stderr,
              flush=True)
    if result.get("error"):
        raise RuntimeError(f"{host}: {result['error']}")
    status = result["exitStatus"]
    remote = result["host"]
    if measured and status == 0 and not result.get("stopped") and result.get("stage") == "work" \
            and reconnections is None and (widest := progress.widest_step()) is not None:
        record_step(root, config, lane, host, widest)
    if lane is not None and not (sent or {}).get("saidDroppedEnvironment"):
        if dropped := dropped_environment(config, lane, result, matches):
            print(f"remote: {lane} was dispatched to {called(host)} without sending this Mac's environment variables "
                  f"{', '.join(dropped)}; use a lane argument after -- if the runner takes one, or "
                  f"qk run --here {lane} to use this Mac's environment", file=sys.stderr, flush=True)
            if sent is not None: sent["saidDroppedEnvironment"] = True
    verdict = "stopped" if result["stopped"] else f"exit {status}"
    if reason := result.get("stopReason"): verdict += f" ({reason})"
    print(f"remote: {name} at {at} on {describe(remote)} in {result.get('checkout')}: "
          f"{verdict}; results in {results}, and this dispatch's alone in "
          f"{own}", file=sys.stderr, flush=True)
    if explicit_run and lane is not None and work[:1] == ["run"] and result.get("stage") == "work":
        # The load of the Mac that ran the lane, a group's or one lane's, over its admitted run, as its own receipt
        # there keeps it, passed or not (vocaro/queuekeeper#133). lane_report imports this module.
        from . import lane_report
        said = lane_report.load_said(result.get("receipt"), exit_status(result) == 0)
        if said: print(f"remote: load on {called(host)} while {name} ran: {said}", file=sys.stderr, flush=True)
    files = [path for path in returned if path.startswith(RESULTS)]
    if files:
        # A group's lanes each write under results/LANE/.
        group = config["lanes"][lane].get("parallel") or () if members else ()
        wrote = sorted({Path(path).parts[1] for path in files if len(Path(path).parts) > 2} & set(group))
        print(f"remote: {len(files)} file{'s' if len(files) != 1 else ''} the run wrote in its {RESULTS} came back in "
              f"{results / RESULTS}" + (f", from {', '.join(wrote)}" if wrote else ""), file=sys.stderr, flush=True)
        # This dispatch's own: another run of the lane from this checkout may since have filed its own as the latest.
        plugins.report_results(own / RESULTS)
    if members and result.get("stage") == "work":
        members = config["lanes"][lane]["parallel"]
        came = [member for member in members if f"lanes/{member}.log" in returned]
        if came:
            print(f"remote: the logs and receipts of {name}'s lanes are in {results / 'lanes'}: {', '.join(came)}",
                  file=sys.stderr, flush=True)
        if len(came) < len(members):
            print(f"remote: no log came back for {', '.join(member for member in members if member not in came)}",
                  file=sys.stderr, flush=True)
    if (remote.get("macOS"), remote.get("build")) != (local.get("macOS"), local.get("build")):
        print(f"remote: {called(host)} runs macOS {remote.get('macOS')} ({remote.get('build')}) and this Mac "
              f"{local.get('macOS')} ({local.get('build')}): the result qualifies that Mac's platform",
              file=sys.stderr, flush=True)
    if result.get("stage") == "provision" and status and not result["stopped"]:
        # One that got no admission was refused as busy above (offload_host.command_exited), so its command ran.
        raise Misconfigured(f"{host} {UNPROVISIONED}: the provision lane exited {status} in "
                            f"{result.get('checkout')}, so {name} did not run there; its log is {own / 'run.log'}",
                            f"give {host} what provisioning needs, which that log names, such as a tool "
                            "`qk remote setup` installs or the git-credentials token for private dependencies")
    return exit_status(result)


def interrupted_lane(result):
    """An unsolicited termination of a qk unittest lane. Keep the command status for other tools,
    explicit cancellations and commands which returned 143 on their own."""
    if not isinstance(result, dict) or result.get("stage") != "work" or result.get("stopped") is not False:
        return None
    receipt, detached = result.get("receipt"), result.get("detached")
    if detached is not None and (not isinstance(detached, dict) or detached.get("overran") is not False): return None
    if (result.get("exitStatus") == -signal.SIGTERM
            and result.get("stopReason") == "the run process exited by SIGTERM (sender unknown)"
            and isinstance(receipt, dict) and receipt.get("outcome") == "failed-or-interrupted"
            and queuekeeper_at(receipt.get("command"), "unittest") is not None):
        return result["stopReason"]
    return None


def exit_status(result):
    """The status a dispatch returns for offload_host.py's result: the work's. A stop that came before the work
    began, once the provision lane had passed, leaves only that lane's 0, which says nothing of the work: such
    a run, like one stopped before any command, is 1."""
    status = result.get("exitStatus")
    if status is None or (status == 0 and result.get("stopped") and result.get("stage") != "work"): return 1
    if interrupted_lane(result): return lane_results.UNMEASURED
    # A command a signal ended has a negative status; a shell reports it as 128 plus the signal.
    return 128 - status if status < 0 else status


def checkout_request(args):
    """The checkout slot --checkout-slot names and the seconds to wait for it, as (slot, wait), or (None, None)
    without one. A value another Mac's pool does not hold is a refusal here, before anything is sent."""
    slot, wait = args.checkout_slot, args.checkout_wait
    if slot is None:
        if wait is not None: raise ValueError("--checkout-wait bounds the wait for a slot: add --checkout-slot")
        return None, None
    if not (slot.isascii() and slot.isdigit() and int(slot) < CHECKOUTS):
        raise ValueError(f"--checkout-slot {slot} names no checkout: another Mac keeps slots 0 to {CHECKOUTS - 1}")
    if wait is None: wait = offload_host.CLAIM_TIMEOUT
    if not (math.isfinite(wait) and wait >= 0):
        raise ValueError("--checkout-wait needs a number of seconds, 0 or more")
    return int(slot), wait


# Seconds exclusive work sent with `qk remote admit --exclusive` is offered to another Mac to start at once,
# before it takes a place in another Mac's queue (exclusive_offers).
EXCLUSIVE_PARK_SECONDS = 900


def exclusive_offers(name, offer, park, park_after=None, clock=time.monotonic, sleep=time.sleep, where="another Mac"):
    """offer()'s status once another Mac starts the exclusive work at once, or park()'s, its status after
    waiting in another Mac's queue, once EXCLUSIVE_PARK_SECONDS of offers it declined have passed.

    Exclusive work queued on a Mac holds back every later request there while the slots it needs drain
    (resources.Admission). Queued from the start, a gate suite sent as exclusive work
    kept another Mac at under 20% CPU, refusing every lane for 12 minutes while one lane drained, and those
    lanes all went to this Mac (2026-11-12). So it is offered first as `--if-free` work: another Mac starts it
    only while every slot is free and no request queued ahead of it waits, carrying the work's arrival from the
    first offer (requestStarted), so it never starts before older work; a declined offer leaves no place behind,
    since another Mac's admit leaves its place as its process ends. Offers come OVERFLOW_WAIT apart, doubling
    to OVERFLOW_WAIT_MAX. Work that keeps finding a slot busy would wait forever that way, so after park_after
    seconds it queues there at its first arrival, and slots drain toward it as before."""
    deadline = clock() + (EXCLUSIVE_PARK_SECONDS if park_after is None else park_after)
    window, said = OVERFLOW_WAIT, None
    while True:
        try:
            return offer()
        except Paused:
            raise
        except Busy as busy:
            left = deadline - clock()
            if left <= 0: break
            if str(busy) != said:
                print(f"queuekeeper: {name} waits to start on {where} with every slot free, asked again every "
                      f"{OVERFLOW_WAIT_MAX}s or sooner, holding no place in its queue for {int(left)}s more: {busy}",
                      file=sys.stderr, flush=True)
                said = str(busy)
            sleep(min(window, left))
            window = min(2 * window, OVERFLOW_WAIT_MAX)
    print(f"queuekeeper: {name} takes its place in {where}'s queue after {EXCLUSIVE_PARK_SECONDS if park_after is None else park_after:g}s "
          "of offers it declined, and its slots drain toward it", file=sys.stderr, flush=True)
    return park()


@contextlib.contextmanager
def farm_request(label):
    """A request that waits only for other Macs, published on this one while the block runs, without a place here
    (resources.Place.register_remote_wait): the place, and what each offer of the work runs inside. A withdrawal
    accepted between two offers raises Withdrawn as the next begins."""
    place = resources.Place()
    place.register_remote_wait(label)
    try: yield place, lambda: place.kept(lambda: False, every=0)
    finally: place.leave()


def not_run_if_busy(name, send, where="another Mac"):
    """send()'s status, or BUSY, after saying so, when a named slot's wait ran out: nothing ran, as with
    cli.admitted_here, and Busy raised would be queuekeeper's own error, exit 2."""
    try:
        return send()
    except Busy as busy:
        print(f"queuekeeper: {name} not run on {where}: {busy}", file=sys.stderr, flush=True)
        return BUSY


def command_labels(args):
    """The explicit host labels of an admitted one-off command."""
    labels = tuple(dict.fromkeys(getattr(args, "label", None) or ()))
    if any(not LABEL.fullmatch(label) for label in labels):
        raise ValueError("--label names a host label: lowercase words joined by hyphens, such as unity-license")
    return labels


def command_label_arguments(labels):
    return [word for label in labels for word in ("--label", label)]


def main(root, config, args):
    if args.operation == "run" and "isolation" in config.get("lanes", {}).get(args.lane, {}):
        print(f"queuekeeper: {args.lane} requires isolation. No isolation executor is available. Nothing ran",
              file=sys.stderr, flush=True)
        return MISCONFIGURED
    if args.operation == "passed":
        receipt = passed(root, args.lane, args.commit)
        if receipt is None:
            print(f"No passing run of the whole {args.lane} lane at {args.commit} kept by commit, from any Mac")
            return 1
        print(f"{args.lane} passed at {receipt['commit']} {ran_where(receipt)}")
        if receipt.get("keptResults"):
            print(f"Its results are kept in {store(root) / receipt['commit'] / receipt['keptResults']}")
        return 0
    # A setup of declared toolchains also takes the Mac it runs on, which host None stands for.
    here = args.operation == "setup" and (args.host or "").lower() in farm.THIS_MAC
    host = None if here else chosen(args.host)
    if args.operation == "setup":
        named = getattr(args, "toolchain", None)
        revision = getattr(args, "rev", None)
        declared = config.get("toolchains") and not args.formulae
        json_output = getattr(args, "json", False)
        approved = getattr(args, "allow_shared_changes", False)
        if approved and (args.check or not named):
            raise ValueError(f"{toolchain_safety.APPROVE} goes with an install of declared toolchains: name them with --toolchain")
        if getattr(args, "upgrade", False):
            if args.check or getattr(args, "plan", False) or json_output or args.host or args.formulae:
                raise ValueError("--upgrade compares the declared toolchains of every Mac and shows the plan itself; omit "
                                 "--check, --plan, --json, --host and formulae")
            from . import toolchain_upgrade
            return toolchain_upgrade.main(root, named, revision, approved=approved)
        if getattr(args, "plan", False):
            if args.check or args.formulae:
                raise ValueError("--plan only reviews declared toolchains; omit --check and formulae")
            if approved: raise ValueError(f"{toolchain_safety.APPROVE} goes with an install; --plan says whether it is needed")
            return plan_declared_toolchains(root, host, named, revision, json_output=json_output)
        if here and not (named or revision or declared or json_output):
            raise ValueError(f"--host {args.host} goes with declared toolchains only: declare them in queuekeeper.json, and "
                             "omit formulae")
        if named or revision or declared or json_output:
            if args.formulae:
                raise ValueError("Declared toolchain setup cannot be combined with formulae")
            if args.check:
                return check_declared_toolchains(root, host, named, revision, json_output=json_output)
            from . import toolchain_install
            return toolchain_install.install(root, host, named, revision, json_output=json_output, approved=approved)
        return setup(host, args.formulae, args.check, root=root)
    asked = plugins.asked(args)
    if args.operation in ("run", "admit") and asked.devices:
        # Devices the owner declared go to a Mac that reaches them by a declared way: the one asked for, when it does,
        # or else the farm's Mac that takes work now and reaches them by the ways he declared first
        # (vocaro/queuekeeper#211). Their reservations stay this Mac's and go with the run.
        reached = plugins.DEVICES.placement(list(asked.devices), args.lane if args.operation == "run" else "the command",
                                            away=True, on=called(host) if args.host else None,
                                            among=None if args.host else [called(each) for each in farm.destinations()])
        if reached is not None:
            for line in reached["lines"]: print(line, file=sys.stderr, flush=True)
            if reached["status"] == "hold": return MISCONFIGURED
            if reached["status"] is not None: return resources.BUSY
            host = farm.destination(reached["mac"])
    slot, slot_wait = checkout_request(args)
    if args.operation == "run":
        lane = config.get("lanes", {}).get(args.lane)
        if lane is None: raise ValueError(f"No configured lane: {args.lane}")
        if args.expect is not None and args.expect < 1: raise ValueError("--expect needs at least 1 test")
        if args.serial and "parallel" not in lane:
            raise ValueError(f"--serial runs a lane group, and {args.lane} is not one")
        extra = [*plugins.lane_arguments(args), *(args.passed or [])]
        # Another Mac runs a group's lanes in turn under its own admission, as `qk run --serial` does here.
        work = ["run", "--here", *(["--serial"] if args.serial else []),
                *(["--expect", str(args.expect)] if args.expect else []), args.lane, *(["--", *extra] if extra else [])]
        budget = lane.get("timeout") if "parallel" not in lane else None
        held = plugins.DEVICES.lease(list(asked.devices), asked.device_owner, extra, root=root, budget=budget)
        # A leased run sent again, after a notification reached it, offers the same commits (carrying).
        sent = {}
        send = lambda: execute(root, config, host, work, lane=args.lane, arguments=extra, expect=args.expect,
                               lease=held, serial=args.serial, sent=sent, slot=slot, slot_wait=slot_wait,
                               explicit_run=True)
        if slot is not None:
            sending = send
            send = lambda: not_run_if_busy(args.lane, sending, called(host))
        with direct_status.tracking(root, args.lane), processes.forwarding_signals():
            return plugins.DEVICES.carrying(held, root, host, work, args.lane, lambda: offering_here(
                f"qk run --here {args.lane}", send) if lane.get("foreground") else send())
    # Without a leading --, argparse collected the command, and a later -- belongs to it.
    command = args.command + ([] if args.passed is None else ["--", *args.passed]) if args.command else args.passed
    if not command:
        raise ValueError("Name the command: qk remote admit [--exclusive | --model] -- COMMAND")
    if args.timeout is not None and not (math.isfinite(args.timeout) and args.timeout >= 0):
        raise ValueError("--timeout needs a number of seconds, 0 or more")
    if args.time_limit is not None and args.time_limit <= 0:
        raise ValueError("--time-limit needs a positive number of seconds")
    kind =(["--exclusive"] if args.exclusive else ["--model"] if args.model else []) + \
        plugins.forwarded(args) + (["--time-limit", f"{args.time_limit:g}"] if args.time_limit is not None else [])
    refused = exclusive_refusal(config, command) if args.exclusive else None
    if refused: raise ValueError(f"qk remote admit --exclusive refused: {refused}")
    labels = command_labels(args)
    if undeclared := [label for label in labels if label not in config.get("toolchains", {})]:
        # Check before preparing a checkout or running its provision lane. The receiving admit checks again.
        try:
            missing = unfit(capacity_there(host), called(host), labels=undeclared)
        except Unavailable as error:
            missing = f"cannot verify required host labels on {called(host)}: {error}"
        if missing is not None:
            print(f"queuekeeper: the command not run: {missing}", file=sys.stderr, flush=True)
            return lane_results.UNMEASURED
    kind += command_label_arguments(labels)
    if args.timeout is not None:
        kind += ["--timeout", str(args.timeout)]
    # The caller chose another Mac, so the command goes there all the same (vocaro/queuekeeper#716).
    if names := caller_variables(config, command):
        print(f"queuekeeper: the command goes to another Mac, but {read_from_shell(names)}. Give a value that holds there "
              "in the command: `qk remote admit -- env NAME=VALUE COMMAND`", file=sys.stderr, flush=True)
    held = plugins.DEVICES.lease(list(asked.devices), asked.device_owner, command, root=root,
                                 budget=args.time_limit, commits=asked.commits)
    work = ["admit", *kind, "--", *command]
    sent = {}
    # What the command changed in the checkout there comes back and is applied here, and the checkout there is
    # restored for the next run, as for `qk admit`'s offered command (brought_back; vocaro/queuekeeper#80).
    send = lambda: brought_back(root, sent, execute(root, config, host, work, lease=held, sent=sent, slot=slot,
                                                    slot_wait=slot_wait, changes=True), products=False)
    if args.exclusive and not asked.foreground:
        # Offered while it can start at once, and only then queued there (exclusive_offers).
        by_name = host in farm.resting()
        free = ["admit", *kind, "--if-free", "--", *command]
        label = " ".join(command)
        def unless_paused(offer):
            # Paused between two offers, the Mac is asked no more. A leased command that ran there once and is run
            # again after a notification (carrying) stays.
            if not by_name and "ran" not in sent: not_paused(host)
            return offer()
        def send():
            # Its request is listed on this Mac between the offers too, so that it can be withdrawn there.
            with farm_request(label) as (place, offering):
                def sending(work, **options):
                    with offering():
                        return brought_back(root, sent, execute(
                            root, config, host, work, lease=held, sent=sent, slot=slot, slot_wait=slot_wait,
                            changes=True, sender_place=place, wait=place.identity, **options), products=False)
                return exclusive_offers("the command", lambda: unless_paused(lambda: sending(free, decline=True)),
                                        lambda: unless_paused(lambda: sending(work)), where=called(host))
    if slot is not None:
        sending = send
        send = lambda: not_run_if_busy("the command", sending, called(host))
    try:
        with processes.forwarding_signals():
            return plugins.DEVICES.carrying(held, root, host, work, "admit", lambda: offering_here(
                f"{shlex.join(['qk', 'admit', *plugins.forwarded(args)])} -- COMMAND", send) if asked.foreground else send())
    except resources.Withdrawn as error:
        print(f"queuekeeper: the command not run: {error}", file=sys.stderr, flush=True)
        return BUSY


def foreground_lane(root, config, lane, arguments, expect, *, exclude=None, queue_gate=False):
    """Run a foreground lane on a Mac of the farm that takes foreground work (foreground_hosts), as `qk remote run`
    does, where queuekeeper waits for its foreground and holds it for the run (foreground.slot): for a lane started
    on a Mac that takes none by its own settings, a workstation, whose foreground needs its owner's window first
    and then `qk run --here`. It never falls back to that Mac: a Mac of the farm that is not configured or cannot
    be reached stops the lane. One paused while the lane waits there, for its screen or its heavy queue, gives the
    lane back, for another Mac that takes foreground work, where it joins the end of the line for the screen."""
    wait = uuid.uuid4().hex
    while True:
        try:
            return _foreground_lane(root, config, lane, arguments, expect, exclude=exclude, queue_gate=queue_gate,
                                    wait=wait)
        except Paused as paused:
            print(f"queuekeeper: {lane} looks for another Mac: {paused}", file=sys.stderr, flush=True)
            if not foreground_hosts(exclude=exclude): raise


def _foreground_lane(root, config, lane, arguments, expect, *, exclude, queue_gate, wait=None):
    if "isolation" in config.get("lanes", {}).get(lane, {}):
        print(f"queuekeeper: {lane} requires isolation. No isolation executor is available. Nothing ran",
              file=sys.stderr, flush=True)
        return MISCONFIGURED
    away = []
    hosts = foreground_hosts(away, exclude=exclude) if exclude is not None else foreground_hosts(away)
    if not hosts and exclude is not None:
        print(f"queuekeeper: {lane} not run: no other Mac can take foreground work beside {called(exclude)}",
              file=sys.stderr, flush=True)
        return BUSY
    if not hosts and away:
        # A Mac that may take it could not be asked: its failure says why, and what to do meanwhile.
        def unreached(): raise away[0]
        return offering_here(f"qk run --here {lane}", unreached)
    if not hosts:
        none = NO_MAC if not farm.destinations() else \
            (f"no Mac of the farm takes foreground work, by its own settings ({offload_host.MAC_SETTINGS}): mark one "
             "with `qk farm foreground NAME`")
        raise ValueError(f"{lane} takes a Mac's screen, and {none}. This Mac's foreground needs a "
                         "window the owner agrees first, then "
                         f"`qk run --here {lane}`")
    host = waiting_host(hosts, config["lanes"][lane], needed_labels(config["lanes"], lane),
                        Eligibility(root, config, lane=lane))
    print(f"queuekeeper: {lane} takes a Mac's screen, so it runs on {called(host)}, under its foreground",
          file=sys.stderr, flush=True)
    work = ["run", "--here", *(["--expect", str(expect)] if expect else []), lane,
            *(["--", *arguments] if arguments else [])]
    with processes.forwarding_signals():
        return offering_here(f"qk run --here {lane}",
                             lambda: execute(root, config, not_paused(host), work, lane=lane, arguments=arguments,
                                             expect=expect, queue_gate=queue_gate, wait=wait))


def foreground_hosts(away=None, *, exclude=None):
    """The SSH destinations of the farm's Macs a foreground lane may go to, in the farm's order: each that takes
    work now and whose own settings say it takes foreground work (takes.foreground in its mac-settings.json, as its
    capacity reading gives it), and no other: the foreground mark alone, on any Mac (the owner's decision,
    2026-11-17, vocaro/queuekeeper#211). `qk farm foreground NAME` writes the mark there (mark_foreground). Until
    then the farm's own file marked a Mac, and while it marked none its first Mac took foreground work. A Mac that
    cannot be reached or read now is none, since a lane could not be sent to it either, and away, a list, is given
    why each such Mac could not be asked."""
    hosts = []
    for host in farm.destinations():
        if host == exclude: continue
        try:
            reachable(host)
            reading = capacity_there(host)
        except Unavailable as error:
            if away is not None: away.append(error)
            continue
        if placement.takes_foreground(reading): hosts.append(host)
    return tuple(hosts)


def environments(mac, operation, **options):
    """Read or edit the receiver's registry, never a copy in farm.json. Verify identity at both ends."""
    if not mac.get("id"): raise ValueError(f"cannot confirm {mac['name']}'s hardware UUID")
    if operation != "list": offload_host.environment_operator()
    request = {"environments": dict(options, operation=operation, parentId=mac["id"],
                                    version=offload_host.ENVIRONMENT_VERSION)}
    # A list sends no work, so a Mac that is away is Unreachable, which offline() may judge.
    found = (ask(mac["ssh"], request, timeout=CENSUS_TIMEOUT, unsent=operation == "list") if mac["ssh"]
             else offload_host.answer(request))
    if isinstance(found, dict) and found.get("error"): raise ValueError(f"{mac['name']}: {found['error']}")
    if not (isinstance(found, dict) and found.get("parentId") == mac["id"]
            and type(found.get("version")) is int and found["version"] == offload_host.ENVIRONMENT_VERSION
            and type(found.get("revision")) is int and found["revision"] >= 0
            and isinstance(found.get("registrations"), list)):
        raise ValueError(f"{mac['name']} did not confirm its hardware UUID and environment registry version")
    registrations = []
    for item in found["registrations"]:
        if not isinstance(item, dict): raise ValueError("invalid environment response")
        registrations.append(offload_host.environment_registration(
            item, found["revision"], item.get("inUse"), item.get("uncertain")))
    return {**{k: found[k] for k in ("version", "parentId", "revision")}, "registrations": registrations}



def environment_attempt(mac, identifier):
    """Reattach to the same parent and attempt after a lost reply, without a new reservation."""
    if not mac.get("id") or not offload_host.environment_label(identifier):
        raise ValueError("invalid parent hardware UUID or environment attempt identifier")
    request = {"environments": {"operation": "attempt", "parentId": mac["id"],
                                "version": offload_host.ENVIRONMENT_VERSION, "attempt": identifier}}
    found = ask(mac["ssh"], request, timeout=CENSUS_TIMEOUT) if mac["ssh"] else offload_host.answer(request)
    if isinstance(found, dict) and found.get("error"): raise ValueError(f"{mac['name']}: {found['error']}")
    item = found.get("attempt") if isinstance(found, dict) else None
    if not (isinstance(item, dict) and found.get("parentId") == item.get("parentId") == mac["id"]
            and found.get("version") == offload_host.ENVIRONMENT_VERSION
            and offload_host.attempt_id(item.get("id")) and identifier in (item["id"], item.get("dispatch"))
            and item.get("state") in offload_host.ATTEMPT_STATES):
        raise ValueError("the receiver did not confirm the environment attempt")
    return item

def mark_foreground(host, on=True):
    """Have the settings of the Mac at host say that it takes foreground work, or with on false say nothing of it,
    and return what it then takes (offload_host.mark_foreground). With host None, this Mac's own. A Mac that
    cannot be reached raises as ask does, and settings that cannot be read there raise ValueError with what is
    wrong."""
    if host is None: return {"mac": offload_host.mac_name(), **offload_host.mark_foreground(on)}
    found = ask(host, {"markForeground": bool(on)}, timeout=CENSUS_TIMEOUT)
    if not isinstance(found, dict) or found.get("error") or not isinstance(found.get("takes"), dict):
        why = found.get("error") if isinstance(found, dict) else None
        raise ValueError(f"{called(host)}'s settings were not changed: {why or 'it gave no answer this toolkit reads'}")
    return found


def exclude(host, kind, name, reason):
    """Have the settings of the Mac at host, or of this one with None, keep the work of the project, toolchain or lane
    name off it for reason, or with None take it again (offload_host.exclude)."""
    if host is None: return {"mac": offload_host.mac_name(), **offload_host.exclude(kind, name, reason)}
    found = ask(host, {"exclude": {"kind": kind, "name": name, "reason": reason}}, timeout=CENSUS_TIMEOUT)
    if not isinstance(found, dict) or found.get("error") or not isinstance(found.get("excludes"), dict):
        why = found.get("error") if isinstance(found, dict) else None
        raise ValueError(f"{called(host)}'s settings were not changed: {why or 'it gave no answer this toolkit reads'}")
    return found


def keep_runtime(host, build=None, reason=None):
    """Have the settings of the Mac at host, or of this one with None, keep the simulator runtime of build for reason, or
    with None no longer keep it (offload_host.keep_runtime). Without build, only read them."""
    request = {"keepRuntime": {"build": build, "reason": reason} if build else {}}
    found = offload_host.answer(request) if host is None else ask(host, request, timeout=CENSUS_TIMEOUT)
    if not isinstance(found, dict) or found.get("error") or not isinstance(found.get(offload_host.KEEP_RUNTIMES), dict):
        why = found.get("error") if isinstance(found, dict) else None
        raise ValueError(f"{called(host) if host else 'This Mac'}'s settings were not {'changed' if build else 'read'}: "
                         f"{why or 'it gave no answer this toolkit reads'}")
    return found


def zsh_lines(host, add=False):
    """The lines that zsh lacks on the Mac at host, or on this one with None (offload_host.zsh_lacks). With add, add them
    to ~/.zshenv there and return those added."""
    request = {"zshLines": "add" if add else "read"}
    found = offload_host.answer(request) if host is None else ask(host, request, timeout=CENSUS_TIMEOUT)
    if found.get("error"): raise ValueError(f"{called(host) if host else 'This Mac'}: {found['error']}")
    return found["added" if add else "lacks"]


def farm_mac(host):
    """What a record keeps of the farm's Mac at host beside its SSH destination: its name in the farm (farmMac) and
    its hardware UUID (macId), which stays the Mac's own when the owner renames it; nothing for a destination the
    farm does not have."""
    with contextlib.suppress(ValueError):
        for mac in farm.read():
            if mac["ssh"] == host: return {"farmMac": mac["name"], **({"macId": mac["id"]} if mac.get("id") else {})}
    return {}


def called(host):
    """What a message calls the farm's Mac at host: its name in the farm."""
    return farm.named(host)


def waiting_host(hosts, lane=None, labels=(), eligible=None):
    """The one of hosts, Macs of the farm, that work which runs on no other Mac goes to and waits on: the first with
    spare capacity for lane, a lane's settings, when there are several and one has; else the first that can be
    reached; else the first, whose failure says why. A Mac whose settings decline the lane, by its kind or by
    labels, the labels it needs (unfit), or by eligible, its Eligibility, is none to wait on: when every Mac reached declines it, Declined says why
    each does."""
    if lane and "isolation" in lane:
        settings = {**lane, "labels": list(set([*lane.get("labels", []), *labels]))}
        placed = isolated_placement({"lane": settings}, "lane", hosts=hosts, here=False)
        if placed.ready: return placed.ready[0][2]["ssh"]
        if placed.waiting: return placed.waiting[0]
        raise Declined(placed.words())
    if len(hosts) == 1 and eligible is None and (lane is None or not (lane.get("wholeHost") or lane.get("resource") == "exclusive"
                                                 or lane.get("model") or lane.get("foreground") or labels)):
        return hosts[0]
    def judged_macs():
        for host in hosts:
            try:
                reachable(host)
                # Work that asks nothing of the Mac waits on the first it reaches.
                if lane is None: reason = "reached"
                else:
                    reading = capacity_there(host)
                    reason = spare(reading, farm.named(host), bool(lane.get("wholeHost")),
                                   lane.get("resource") == "exclusive", model=bool(lane.get("model")), labels=labels,
                                   foreground=bool(lane.get("foreground")), width=lane_width(lane) or 0)
                    if eligible is not None and not isinstance(reason, Unfit):
                        reason = eligible.refusal(host, reading) or reason
            except Unavailable:
                continue
            yield host, reason
    host, declined = placement.waiting_choice(hosts, judged_macs())
    if declined: raise Declined(f"no Mac takes it: {'; '.join(declined)}")
    return host


def there_lane(root, config, lane, arguments, expect, why, hosts=None, *, queue_gate=False):
    """Run a lane that must run on another Mac of the farm there, as `qk remote run` does, where it waits for its
    admission: on one of hosts, the Macs that may run it, else the farm's first (waiting_host). It never falls back
    to this Mac: a Mac that cannot be reached stops the lane. Paused while the lane still waits there, that Mac gives
    it back, and it goes to another of hosts that can run it; with none left, Paused or Declined says why."""
    hosts = tuple(filter(None, [configured()])) if hosts is None else hosts
    if not hosts: raise ValueError(f"{lane} runs only on another Mac of the farm ({why}), and {NO_MAC}")
    work = ["run", "--here", *(["--expect", str(expect)] if expect else []), lane,
            *(["--", *arguments] if arguments else [])]
    wait = uuid.uuid4().hex
    while True:
        resting = farm.resting()
        said = "; ".join(resting[host] for host in hosts if host in resting)
        usable = tuple(host for host in hosts if host not in resting)
        if not usable: raise Paused(f"it runs only on another Mac of the farm ({why}), and {said}")
        try:
            host = waiting_host(usable, config.get("lanes", {}).get(lane, {}),
                                needed_labels(config.get("lanes", {}), lane), Eligibility(root, config, lane=lane))
        except Declined as error:
            raise Declined(f"it runs only on another Mac of the farm ({why}), and {'; '.join(filter(None, [str(error), said]))}"
                           ) from None
        print(f"queuekeeper: {lane} runs only on {' or '.join(dict.fromkeys(map(called, usable)))} ({why})",
              file=sys.stderr, flush=True)
        try:
            with processes.forwarding_signals():
                return execute(root, config, not_paused(host), work, lane=lane, arguments=arguments, expect=expect,
                               queue_gate=queue_gate, wait=wait)
        except Paused as paused:
            print(f"queuekeeper: {lane} looks for another Mac: {paused}", file=sys.stderr, flush=True)


def not_paused(host):
    """host, a Mac just chosen for work, or Paused when it was paused meanwhile: reading several Macs takes seconds."""
    if host in (resting := farm.resting()): raise Paused(resting[host])
    return host


def offering_here(here, send):
    """send()'s status, for foreground work bound for a Mac of the farm that takes it. When that Mac cannot be
    reached, the Unreachable it raises also says that the owner can approve a window on this Mac's foreground, within
    which here runs the work, since foreground work never moves by itself to a Mac whose settings do not take it:
    without that, a session read waking another Mac as the only fix and stopped without asking (2026-10-31)."""
    try:
        return send()
    except Unreachable as away:
        raise type(away)(away.problem, f"{away.fix}; or ask the owner for a window on this Mac's foreground, "
                                        "saying what would run there and for how long, since foreground work never "
                                        "moves to this Mac without one, and within it reserve mac-foreground and run "
                                        f"`{here}`") from None


def foreground_readiness(probe):
    """What the Mac desktop plugin's readiness program says of a Mac's screen (its report), or None when no such
    program is here (providers.readiness_program). probe(program, request) runs the program on that Mac, whose
    foreground no run holds, and returns its answer."""
    program = providers.readiness_program()
    return None if program is None else probe(program, {"foreground": {"held": False}})


# Said instead of readiness where no rules can judge it, so that nothing reads as ready.
UNJUDGED = ("foreground readiness was not checked: the Mac desktop plugin, which holds its rules, is not installed "
            "with this Queuekeeper; install queuekeeper-mac-desktop")


def formulae():
    """The formulae `qk remote setup` installs for this project whatever it is asked: the core's and its plugins'."""
    return [*SETUP_FORMULAE, *plugins.SETUP_FORMULAE]


def find_homebrew(where="that Mac"):
    """Shell that sets brew to Homebrew's, or ends with NO_HOMEBREW and nothing changed: installing Homebrew itself
    needs that Mac's password, which only the owner types."""
    candidates = " ".join(shlex.quote(candidate) for candidate in BREW)
    return f"""set -u
brew=$(command -v brew || true)
for candidate in {candidates}; do
    if [ -z "$brew" ] && [ -x "$candidate" ]; then brew=$candidate; fi
done
if [ -z "$brew" ]; then
    echo "setup: Homebrew is not installed on {where}. Its installer asks for that Mac's password, so install it there yourself (https://brew.sh), then run qk remote setup again." >&2
    exit {NO_HOMEBREW}
fi
"""


def linked_python_probe():
    return host_command(Path(toolchain_safety.__file__).read_text(), '{"linkedPython":true}', python="/usr/bin/python3")


def install_script(formulae, where="that Mac", *, missing_only=False, approved=False, explicit_python=False):
    """Find Homebrew, put it first on the login shell's PATH in ~/.zprofile, and install formulae."""
    prepare = find_homebrew(where) + f"""\
# Homebrew's bin must come before /usr/bin, or the system's python3 3.9 shadows Homebrew's, as it
# did in the build host's login shell, which found brew after /usr/bin (2026-10-26).
prefix=$("$brew" --prefix)
first=no
for entry in $(printf '%s' "$PATH" | tr ':' ' '); do
    if [ "$entry" = "$prefix/bin" ]; then first=yes; break; fi
    if [ "$entry" = /usr/bin ]; then break; fi
done
if [ "$first" = no ]; then
    line='eval "$('"$brew"' shellenv)"'
    grep -qxF "$line" "$HOME/.zprofile" 2>/dev/null || printf '\\n%s\\n' "$line" >> "$HOME/.zprofile"
    eval "$("$brew" shellenv)"
    echo "setup: put Homebrew first on the login shell's PATH in ~/.zprofile"
fi
"""
    if missing_only:
        # Inventory under the detached installer's lock. Homebrew otherwise upgrades named tools on a retry.
        request = json.dumps({"common": formulae, "approved": approved, "explicitPython": explicit_python})
        return prepare + host_command(Path(toolchain_safety.__file__).read_text(), request, python="/usr/bin/python3")
    prepare += f"set -- {shlex.join(formulae)}\n"
    if not explicit_python and "python" in formulae:
        others = shlex.join([name for name in formulae if name != "python"])
        prepare += f"if {linked_python_probe()}; then set -- {others}; fi\n"
    return prepare + """\
if [ "$#" -gt 0 ]; then
    echo "setup: brew install $*"
    "$brew" install "$@"
fi
"""


FORMULA_VERSION_RECORD = "formula-version\t"


def formula_info(formula):
    # `brew info` follows an alias such as python to its formula, where `brew list` refuses it.
    return f"HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1 brew info --json=v2 {shlex.quote(formula)} 2>/dev/null"


def formula_version_probe(formula):
    """Read the installed kegs, including versions kept alongside the current one."""
    read = ('import json, sys; kegs = json.load(sys.stdin)["formulae"][0]["installed"]; '
            'print(", ".join(sorted({keg["version"] for keg in kegs}))); sys.exit(not kegs)')
    return f"{formula_info(formula)} | /usr/bin/python3 -c {shlex.quote(read)} 2>/dev/null"


def formula_version_record(formula):
    return f"printf '%s\\t%s\\n' {shlex.quote(FORMULA_VERSION_RECORD + formula)} \"$versions\""


def report_formula_versions(host, formulae, there):
    script = "\n".join(f'if versions=$({formula_version_probe(formula)}); then '
                       f'{formula_version_record(formula)}; fi' for formula in formulae)
    result = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, errors="replace")
    here = dict(line.removeprefix(FORMULA_VERSION_RECORD).split("\t", 1)
                for line in result.stdout.splitlines() if line.startswith(FORMULA_VERSION_RECORD))
    mac = called(host)
    for formula in formulae:
        local, distant = here.get(formula), there.get(formula)
        print(f"{formula}: this Mac {local or 'unavailable'}, {mac} {distant or 'unavailable'}")
        if local and distant and local != distant:
            print(f"setup: warning: {formula} versions differ (this Mac {local}, {mac} {distant})", file=sys.stderr)


def verify_script(formulae, siblings=(), checks=(), versioned=(), *, explicit_python=False):
    """One `ok` or `MISSING` line for each thing the gates need, read by a fresh login shell, as
    `qk remote` reads another Mac; exit 1 when anything is missing. checks are plugin probes whose
    output the caller checks. siblings are sibling_sources's, whose checkouts there it checks."""
    lines = ["fail=0",
             "prefix=$(brew --prefix 2>/dev/null) || { echo \"MISSING Homebrew on the login shell's PATH\"; exit 1; }",
             'echo "ok      Homebrew at $prefix"',
             "python=$(command -v python3 || true)",
             'case "$python" in "$prefix"/*) echo "ok      python3 is $python, $(python3 --version 2>&1)" ;;',
             "    *) echo \"MISSING Homebrew's python3 first on the login shell's PATH (found ${python:-none})\"; fail=1 ;;",
             "esac",
             # Queuekeeper needs Python 3.14 or newer, on every Mac that runs it.
             "if python3 -c 'import sys; sys.exit(sys.version_info < (3, 14))' >/dev/null 2>&1; then "
             'echo "ok      python3 is 3.14 or newer"; '
             'else echo "MISSING python3 3.14 or newer (found $(python3 --version 2>&1))"; fail=1; fi']
    # The system's Python reads the JSON, which Homebrew's may not yet be there to do.
    installed = "/usr/bin/python3 -c 'import json, sys; sys.exit(not json.load(sys.stdin)[\"formulae\"][0][\"installed\"])'"
    for formula in formulae:
        found = f'echo "ok      {formula}"'
        if formula in versioned:
            probe = f"versions=$({formula_version_probe(formula)})"
            found += f"; {formula_version_record(formula)}"
        else:
            probe = f"{formula_info(formula)} | {installed}"
            if formula == "python" and not explicit_python:
                probe += f" || {linked_python_probe()}"
        lines.append(f'if {probe}; then {found}; else echo "MISSING {formula}"; fail=1; fi')
    lines.extend(sibling_checks(siblings))
    lines.extend(checks)
    lines.append("exit $fail")
    return "\n".join(lines) + "\n"


CHECKOUT_ROOT = """checkout_root=${QUEUEKEEPER_CHECKOUTS_DIR:-"$HOME/Development"}
case "$checkout_root" in /*) ;; *) echo "MISSING: QUEUEKEEPER_CHECKOUTS_DIR must be absolute"; exit 1 ;; esac"""


def sibling_checks(siblings):
    """Shell lines that say whether a Mac has its own checkout of each of siblings (sibling_sources), and set fail."""
    lines = [CHECKOUT_ROOT]
    for name, clone, origin, unsent in siblings:
        missing = f"MISSING checkout {name}, which the project loads from there: " + (
            f"setup does not clone it, as {unsent}. Make it there with {clone}" if unsent else
            f"setup without --check or --plan clones it, or make it there with {clone}")
        bare = (f"MISSING checkout {name} has no .git: "
                + offload_host.bare_folder_advice(name, shlex.quote(origin) if origin else None))
        lines.append(f'if [ -e "$checkout_root/"{shlex.quote(name)}/.git ]; then '
                     f'echo {shlex.quote(f"ok      checkout {name}")}; '
                     f'elif [ -d "$checkout_root/"{shlex.quote(name)} ]; then echo {shlex.quote(bare)}; fail=1; '
                     f'else echo {shlex.quote(missing)}; fail=1; fi')
    return lines


def clone_script(siblings):
    """Shell that clones each of siblings, (name, origin), that a Mac has nothing of under its name. Whatever is there
    stays as it is. Git clones into a folder of its own, which takes the name only once it is whole, so a clone that
    fails or is stopped leaves no half-made checkout for a lane to load from. It never prompts and runs no hook."""
    clones = "\n".join(f"clone {shlex.quote(name)} {shlex.quote(origin)}" for name, origin in siblings)
    return CHECKOUT_ROOT + f"""
export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="${{GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=10}}"
mkdir -p "$checkout_root" || exit 1
part= fail=0
trap 'if [ -n "$part" ]; then rm -rf "$part"; fi' EXIT
trap 'exit 143' HUP INT TERM
clone() {{
    target="$checkout_root/$1"
    if [ -e "$target" ] || [ -L "$target" ]; then return; fi
    part=$(mktemp -d "$checkout_root/.queuekeeper-clone.XXXXXX") || {{ part=; fail=1; return; }}
    echo "setup: git clone $2 into $target"
    if git -c core.hooksPath=/dev/null clone --quiet -- "$2" "$part/$1" </dev/null; then
        if [ -e "$target" ] || [ -L "$target" ]; then echo "setup: $target appeared meanwhile and is left as it is"
        else mv "$part/$1" "$target" || fail=1; fi
    else
        echo "setup: $1 was not cloned, for Git's reason above"
        fail=1
    fi
    rm -rf "$part"
    part=
}}
{clones}
exit $fail
"""


def clone_siblings(host, siblings):
    """Clone on the Mac at host those of siblings (sibling_sources) that it lacks and whose origin may be sent, apart
    from the connection (detached.run). Returns whether each clone it tried was made; sibling_checks says what is there."""
    wanted = [(name, origin) for name, _, origin, unsent in siblings if not unsent]
    if not wanted: return True
    try:
        status, _ = detached.run(host, ["/bin/sh", "-c", clone_script(wanted)], limit=CLONE_LIMIT, lock=CLONE_LOCK,
                                 show=lambda line: print(line, flush=True))
    except (Lost, Unavailable) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return False
    return status == 0


def setup_siblings(host, siblings, install):
    """Check that the Mac at host has its own checkout of each of siblings (sibling_sources), with install after cloning
    those it lacks. Prints a line for each and returns an exit status."""
    if not siblings: return 0
    cloned = not install or clone_siblings(host, siblings)
    found = ssh(host, "\n".join(["fail=0", *sibling_checks(siblings), "exit $fail"]), capture_output=True, text=True)
    print(found.stdout, end="")
    if found.returncode not in (0, 1):
        print(f"queuekeeper: could not check {host} (ssh exited {found.returncode}): {found.stderr.strip()}", file=sys.stderr)
    return int(not cloned or found.returncode != 0)


def plan_declared_toolchains(root, host, names, revision=None, *, json_output=False):
    """Print the plan of the committed toolchains for the Mac at host, or with None for this one."""
    plan = toolchain_plan.build(root, host or farm.THIS_MAC[0], names, revision)
    sent = toolchain_plan.for_target(plan)
    plan["knownProjects"] = sorted(entry["project"] for entry in sent["known"])
    try:
        safety = ask(host, {"plan": sent}, program=toolchain_safety.__file__,
                     timeout=120 + 10 * len(plan["steps"])) if host else toolchain_safety.report(sent, os.environ)
        if not isinstance(safety, dict) or not all(isinstance(safety.get(key), list)
                                                   for key in ("requirements", "uncertainties", "conflicts", "approvals")):
            raise ValueError("receiver returned an incomplete safety inventory")
    except (Unavailable, ValueError) as error:
        if not host: raise
        safety = {"requirements": [], "uncertainties": [str(error)], "approvals": [],
                  "conflicts": [f"{host}: cannot establish compatibility: {error}; restore receiver access and replan"]}
    plan["safety"] = safety
    if json_output:
        print(json.dumps(plan))
    else:
        print("\n".join(toolchain_plan.lines(plan)))
    return 1 if safety["conflicts"] else 0


def check_declared_toolchains(root, host, names, revision=None, *, json_output=False):
    """Check the selected committed declaration with no installer or checkout: in a login shell of the Mac at host,
    or with None on this Mac, in the environment that work started here has."""
    project, commit, tools = toolchain_plan.committed(root, names, revision)
    there, host = host, host or farm.THIS_MAC[0]
    source = "explicit revision" if revision else "origin/main"
    print(f"setup: {project} at {commit} ({source}), host {host}",
          file=sys.stderr if json_output else sys.stdout, flush=True)
    if there:
        result = ask(host, {"project": project, "revision": commit, "toolchains": tools}, program=toolchains.__file__,
                     timeout=30 + 15 * sum(len(entry["tools"]) for entry in tools.values()))
    else:
        result = toolchains.verify_each(tools, os.environ)
        try: toolchains.keep(project, commit, result, declarations=tools)
        except OSError as error: print(f"queuekeeper: could not keep advisory toolchain checks: {error}", file=sys.stderr)
    if not toolchains.complete(tools, result):
        message = f"{host} returned an incomplete toolchain check"
        if json_output:
            print(json.dumps({"schemaVersion": 1, "project": project, "host": host, "revision": commit, "source": source,
                              "passed": False, "error": message}))
        else:
            print(f"queuekeeper: {message}", file=sys.stderr)
        return 1
    ready = toolchains.passed(result)
    if json_output:
        print(json.dumps({"schemaVersion": 1, "project": project, "host": host, "revision": commit, "source": source,
                          "passed": ready, "toolchains": result}))
    else:
        for line in toolchains.lines(result):
            print(line)
    return 0 if ready else 1


def setup(host, named, check, root=None, *, missing_only=False, approved=False):
    """Install what the gates use on another Mac, then check it as `qk remote` will see it.
    With check, also report installed versions of named formulae on both Macs and warn on differences.
    With root, it also checks that the other Mac has its own checkout of each folder beside the project that the
    project loads from, and without check clones those it lacks (vocaro/queuekeeper#777)."""
    for name in named:
        if not FORMULA.match(name): raise ValueError(f"Not a Homebrew formula name: {name}")
    wanted = list(dict.fromkeys([*formulae(), *named]))
    if not check:
        # Apart from the connection, so that this Mac's sleep cannot cut brew off partway (vocaro/queuekeeper#739).
        # Homebrew is looked for first, since a Mac without it may have no Python either.
        try:
            script = install_script(wanted, called(host), missing_only=missing_only, approved=approved,
                                    explicit_python="python" in named)
            installed, _ = detached.run(host, ["/bin/sh", "-c", script], limit=SETUP_LIMIT,
                                        lock=SETUP_LOCK, show=lambda line: print(line, flush=True),
                                        before=find_homebrew(called(host)), refusal=NO_HOMEBREW)
        except (Lost, Unavailable) as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return 1
        if installed == NO_HOMEBREW: return 1
        if installed:
            print(f"queuekeeper: brew install on {host} exited {installed}", file=sys.stderr)
            return 1
    siblings = sibling_sources(root, sibling_folders(root)) if root else []
    cloned = check or clone_siblings(host, siblings)
    # A new login shell, so a PATH line just written to ~/.zprofile is read as qk remote reads it.
    checks = [check() for check in plugins.REMOTE_SETUP_CHECKS]
    versioned = tuple(dict.fromkeys(named)) if check else ()
    script = verify_script(wanted, siblings=siblings, checks=[probe for _, probe, _ in checks],
                           versioned=versioned, explicit_python="python" in named)
    pending = {prefix for prefix, _, _ in checks}
    result = ssh(host, script, capture_output=True, text=True)
    status = 0 if result.returncode == 0 and cloned else 1
    versions, lines = {}, result.stdout.splitlines()
    for line in lines:
        if versioned and line.startswith(FORMULA_VERSION_RECORD):
            formula, version = line.removeprefix(FORMULA_VERSION_RECORD).split("\t", 1)
            versions[formula] = version
            continue
        for prefix, _probe, report in checks:
            if line.startswith(prefix):
                pending.discard(prefix)
                line, passed = report(line.removeprefix(prefix))
                if not passed: status = 1
                break
        print(line)
    required = {"ok      python3 is 3.14 or newer", *(f"ok      {formula}" for formula in wanted)}
    if missing_only and not status and (pending or not required.issubset(lines)):
        print(f"queuekeeper: incomplete setup checks from {host}", file=sys.stderr)
        status = 1
    if result.returncode not in (0, 1):
        print(f"queuekeeper: could not check {host} (ssh exited {result.returncode}): {result.stderr.strip()}", file=sys.stderr)
    if versioned:
        report_formula_versions(host, versioned, versions)
    print(f"{host} is ready for qk remote" if status == 0 else f"{host} is not ready: install what is MISSING")
    return status


# What an older Apple plugin reads here for runtime images, their staging and downloads, which that plugin now holds
# (queuekeeper_apple/simulators/runtimes.py and runtime_host.py): a read of one is refused by name (__getattr__).
MOVED_TO_PLUGINS = {name: "the Apple plugin's simulators.runtimes" for name in
                    ("runtime_images", "send_runtime", "fetch_runtime", "download_runtime", "runtime_pins",
                     "runtime_lock", "PINNED_BUILDS", "RUNTIME_STAGING", "LOCAL_RUNTIME_STAGING")}


def __getattr__(name):
    """Refuse a name in MOVED_TO_PLUGINS by saying where it went, as an older plugin's caller reads it."""
    if name in MOVED_TO_PLUGINS:
        raise AttributeError(f"queuekeeper.remote.{name} moved to {MOVED_TO_PLUGINS[name]}; use the core and its "
                             "plugins from the same Queuekeeper revision")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def first(root, config, lane, arguments, expect, fallback=True, queue_gate=False, exclude=None, *, hosts=None):
    """Offer a lane to another Mac to start now, once (Offer.make), and return the Offer.

    With fallback, the offer first reads each Mac's capacity for the lane (Offer.attempt): a whole-host
    lane needs every guaranteed slot of its Mac, an exclusive one every slot. Another Mac runs the
    lane only if it can start it now: its queue admits the lane within FREE_WAIT (`qk run --if-free`
    there) and one of the project's checkouts there is free. A tree with uncommitted changes goes as a
    snapshot commit (execute), and so does the toolkit's. Another Mac cannot run a lane whose
    arguments name a physical device of this Mac's record, nor any lane when Git cannot name the
    commits to send. With queue_gate, for a queue worker's own `qk run` of a gate's lane, a process that lost Local
    Network access ends with LOST_ACCESS rather than the work running on this Mac (Offer.lost_access).
    Every Mac of the farm that takes work now is asked, in the farm's order (Offer.attempt); a queue gate leaves out
    exclude, the Mac the active batch runs on, when stacking. An explicit hosts tuple limits the offer and retries
    to that part of the farm (a stack beside two remote halves).
    """
    offered = lane_offer(root, config, lane, arguments, expect, fallback, queue_gate, exclude, hosts)
    offered.make(fallback)
    return offered


def lane_offer(root, config, lane, arguments, expect, fallback, queue_gate, exclude, hosts, *, strict=False):
    """Build the offer for a lane that starts only when the receiving Mac can admit it."""
    work = ["run", "--here", "--if-free", *(["--expect", str(expect)] if expect else []), lane,
            *(["--", *arguments] if arguments else [])]
    # A run that names a physical device uses it here, or there only by `qk remote run --device`.
    named = plugins.DEVICES.reserved_devices(arguments)
    refused = (f"its arguments name the physical device of {', '.join(named)}, which another Mac uses only under "
               "a reservation `qk remote run --device` carries from here") if named else None
    settings = config.get("lanes", {}).get(lane, {})
    def send(host, sent):
        options = {"strict_offer": True, "admission_deadline": offered.deadline} if strict else {}
        if offered.place is not None: options["sender_place"] = offered.place
        return execute(root, config, host, work, lane=lane, arguments=arguments, expect=expect, decline=True, sent=sent,
                       queue_gate=queue_gate, wait=offered.wait, **options)
    offered = Offer(lane, f"`qk run --here {lane}`", send, refused,
                    whole_host=bool(settings.get("wholeHost")), exclusive=settings.get("resource") == "exclusive",
                    screen=unlocked_screen(config.get("lanes", {}), lane), queue_gate=queue_gate, fallback=fallback,
                    exclude=exclude if queue_gate else None, hosts=hosts, **lane_needs(config.get("lanes", {}), lane))
    # A lane that may take a place on another Mac names the project whose checkouts go with it (places_for).
    if offered.whole_host or offered.width: offered.checkout_root = root
    offered.eligible = Eligibility(root, config, lane=lane)
    return offered


# Where the system tools a command starts or uses as an interpreter live, the same on the Macs: a path under one of
# these names no file of this Mac's alone (local_paths). /dev too, for /dev/null in a shell's redirection.
# A root itself, spelled without its slash as PATH=/usr/bin:/bin spells it, is shared too (#379), though /binary is not.
SHARED_PATHS = ("/usr/", "/bin/", "/sbin/", "/dev/", "/opt/homebrew/", "/Library/Developer/")
SHARED_ROOTS = tuple(path.rstrip("/") for path in SHARED_PATHS)
# What separates paths within one word of a command: a shell's words in `sh -c '…'`, an option's value after = or :.
PATH_SEPARATOR = re.compile(r"""[\s'"=:;&|()<>]+""")


def _path_words(command):
    """Command words for path checks, reading Python -c source as Python rather than shell words.

    Only string and bytes literals can spell a path in that source: pathlib's / operators and variable names
    are no paths. Keep argv and unrecognized or unparseable source unchanged, and never evaluate Python."""
    words = list(map(str, command))
    if not words or not PYTHON.fullmatch(Path(words[0]).name): return words
    index = 1
    while index < len(words):
        option = words[index]
        if option == "--check-hash-based-pycs":
            index += 2
            continue
        if not option.startswith("-") or option.startswith("--") or option == "-": return words
        for position, flag in enumerate(option[1:], 1):
            if flag == "c":
                attached = position < len(option) - 1
                source_index = index if attached else index + 1
                if source_index >= len(words): return words
                source = option[position + 1:] if attached else words[source_index]
                try:
                    tree = ast.parse(source)
                except (SyntaxError, ValueError, RecursionError):
                    return words
                literals = sorted((node for node in ast.walk(tree)
                                   if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))),
                                  key=lambda node: (node.lineno, node.col_offset))
                values = [os.fsdecode(node.value) for node in literals]
                try:
                    if any(b"\0" in os.fsencode(value) for value in values): return words
                except UnicodeError:
                    return words  # Escaped literals may be valid Python but invalid filesystem paths.
                return words[:source_index] + values + words[source_index + 1:]
            if flag in ("W", "X"):
                if position == len(option) - 1: index += 1  # Its value is the next word.
                break
            if flag not in "bBdEiIOPqRsSuvx": return words  # A module, script or unknown option is not -c source.
        index += 1
    return words


def local_paths(command, top):
    """Why another Mac cannot run command as it runs here because a word names a path of this Mac's alone, or
    None: an absolute path outside the checkout, such as a session's scratchpad, /private/tmp, /tmp or the toolkit's
    checkout, or one under ~, none of which another Mac has. A path in the checkout says this checkout's path. The
    system tools a command starts or uses as an interpreter are on the Macs: a path under SHARED_PATHS or that a
    plugin says they share (plugins.SHARED_PATHS), and
    one that is what PATH resolves its name to."""
    for word in _path_words(command):
        for part in PATH_SEPARATOR.split(word):
            if part.startswith("~"):
                return f"it names {part}, under this Mac's home, which another Mac's checkout does not hold"
            # A URL's //host/path, split at its scheme's colon, is no path.
            if not part.startswith("/") or part == "/" or part.startswith("//"): continue
            if part.startswith(SHARED_PATHS) or part in SHARED_ROOTS: continue
            if any(shared(part) for shared in plugins.SHARED_PATHS): continue
            found = shutil.which(Path(part).name)
            if found and os.path.realpath(found) == os.path.realpath(part): continue
            resolved = Path(os.path.realpath(part))
            if resolved == top or top in resolved.parents:
                return f"it names this checkout's path {part}, which another Mac's checkout is not"
            return f"it names {part}, a path outside the checkout, which another Mac does not have"
    return None


# What a shell script writes rather than reads: the target of an output redirection (>, >>, 2>, &>, >|, attached or
# not; 2>&1 names no file), and the files tee writes, with its options, up to the next operator.
OUTPUT_REDIRECTION = re.compile(r"""(?:\d+|&)?>>?[|&]?\s*[^\s;&|()<>'"]*""")
TEE_OUTPUTS = re.compile(r"""(?:^|(?<=[\s|;&(]))tee(?:\s+[^\s;&|()<>]+)*""")


def ignored_inputs(command, top, directory):
    """Why another Mac cannot run command as it runs here because a word names, relative to directory, a file
    in the checkout that exists now and Git ignores, such as a session's scratch script under .build (#390), or
    None. The commit sent leaves out every file Git ignores. A directory keeps nothing here: one Git ignores is most
    often build output the command makes there itself, such as DerivedData or a scratch path. A tracked file Git
    would otherwise ignore is sent, and so goes there. A script's output targets, after a redirection or tee, are
    no input: a log under .build that an earlier run wrote keeps nothing here; a < redirection's file is input."""
    top, directory, candidates = Path(top), Path(directory), {}
    for word in map(str, command):
        word = TEE_OUTPUTS.sub(" ", OUTPUT_REDIRECTION.sub(" ", word))
        for part in PATH_SEPARATOR.split(word):
            # An absolute path or one under ~ is local_paths'; an option is no path.
            if not part or part.startswith(("/", "~", "-")): continue
            path = Path(os.path.normpath(directory / part))
            try:
                relative = path.relative_to(top).as_posix()
            except ValueError:
                continue
            try:
                if relative != "." and path.is_file(): candidates.setdefault(relative, part)
            except OSError:
                continue
    if not candidates: return None
    found = subprocess.run(["git", "-C", str(top), "check-ignore", "-z", "--stdin"], env=environment(),
                           input="\0".join(candidates) + "\0", capture_output=True, text=True)
    ignored = [name for name in found.stdout.split("\0") if name in candidates] if found.returncode == 0 else []
    if not ignored: return None
    return (f"it names {candidates[ignored[0]]}, a file Git ignores, which the commit sent to another Mac lacks; "
            "a command that runs or reads one runs here")


def local_environment(environment=None):
    """Why another Mac cannot run a command as it runs here because of this Mac's environment, or None. Its login
    shell has none of this Mac's variables: an xcodebuild TEST_RUNNER_ variable would not reach the tests there.
    What a plugin matches goes with every dispatch (plugins.DISPATCH_MATCH), and another Mac refuses the work as
    misconfigured when it differs there, which only an ssh call could compare beforehand; a plugin keeps a command
    here that selects one of its own (plugins.LOCAL_ENVIRONMENT, as the Apple plugin does for DEVELOPER_DIR)."""
    environment = os.environ if environment is None else environment
    runner = sorted(key for key in environment if key.startswith("TEST_RUNNER_"))
    if runner:
        return f"its environment sets {', '.join(runner)}, which another Mac's login shell does not have"
    return plugins.local_environment(environment)


def left_of_shell(words, environ):
    """What a command whose words start with these gets of the variables in environ: all but those that an env among the
    words sets, which travel with the command, or takes away."""
    names = [Path(word).name for word in words]
    if "env" not in names: return environ
    kept, rest = dict(environ), iter(words[names.index("env") + 1:])
    for word in rest:
        if word in ("-", "-i"): kept.clear()
        elif word == "-u": kept.pop(next(rest, None), None)
        elif not word.startswith("-"):
            name, given, _ = word.partition("=")
            if not given: break
            kept.pop(name, None)
    return kept


def caller_variables(config, command):
    """The names of the variables that the plugin's runner command starts reads from this shell and would lack on
    another Mac (plugins.CALLER_VARIABLES), or []. A runner is found after any launcher of Queuekeeper's, and what it
    reads is in the settings of the project its --project names, by its path from here, else in config. One that a
    script starts, as in `sh -c`, is not seen."""
    for runner, reads in plugins.CALLER_VARIABLES.items():
        at = queuekeeper_at(command, *runner)
        if at is None: continue
        before = command[:at + 1 - len(runner)]
        option, _, project = before[-1].partition("=")
        if before[-2:-1] == ["--project"]: option, project = before[-2:]
        if option == "--project":
            try: config = load_config(project)
            except (OSError, ValueError): return []
        return reads(config, left_of_shell(before, os.environ))
    return []


def read_from_shell(names):
    # Names alone: a value can be a secret.
    return f"it reads {', '.join(names)} from this shell, whose variables do not go to another Mac"


def kept_for_variables(config, command):
    """Why command, a runner's started by hand or one after `qk admit --`, stays on this Mac for the variables it reads
    from the shell (caller_variables), or None. Without them on another Mac, a test that skips itself for want of one
    would count as passed (vocaro/queuekeeper#703, #716)."""
    names = caller_variables(config, command)
    return (f"{read_from_shell(names)}. To let it run on either, give a value that holds on both in the command: "
            "`qk admit -- env NAME=VALUE COMMAND`") if names else None


# How a command's output says an executable was not found, each form with the name in group 1: Python's
# FileNotFoundError, zsh's `command not found: X`, bash's `X: command not found` and env's `env: X: No such file or
# directory`. Only a bare name counts: a path, or a message about a file, says nothing of a missing tool.
NAME = r"([A-Za-z0-9_][A-Za-z0-9_.+-]*)"
NOT_FOUND = tuple(re.compile(form, re.MULTILINE) for form in (
    rf"^FileNotFoundError: \[Errno 2\] No such file or directory: '{NAME}'\s*$",
    rf"^(?:[^:\n]+: )*command not found: {NAME}\s*$",
    rf"^(?:[^:\n]+: )*{NAME}: command not found\s*$",
    rf"^env: {NAME}: No such file or directory\s*$"))
# How much of the end of a command's output is read for them.
NOT_FOUND_BYTES = 1 << 20


def missing_tool(output):
    """The executable a failed command's output says was not found, when it says so of one name alone in one of
    the forms of NOT_FOUND and this Mac has that name on its PATH, so that the Mac that ran it is the one that
    lacks it; else None. Output that names no executable, names several, or names one this Mac lacks too says
    nothing of the Mac that ran it, and its verdict stands."""
    names = {match.group(1) for form in NOT_FOUND for match in form.finditer(output)}
    if len(names) != 1: return None
    name = next(iter(names))
    return name if shutil.which(name, path=environment().get("PATH")) else None


def lacked_there(sent):
    """The executable a command that ran on another Mac (sent["ran"]) did not find there and this Mac has, or None
    (missing_tool). Read from the output that came back with its results."""
    try:
        with (Path(sent["ran"]["results"]) / "output.log").open("rb") as output:
            output.seek(0, os.SEEK_END)
            output.seek(max(output.tell() - NOT_FOUND_BYTES, 0))
            return missing_tool(output.read().decode(errors="replace"))
    except (KeyError, TypeError, OSError):
        return None


def missing_tool_advice(config, tool, mac):
    """How to let mac run what needs tool, which it lacks, rather than keep that work on this Mac."""
    for label, entry in (config or {}).get("toolchains", {}).items():
        for name, settings in entry["tools"].items():
            verify = settings["verify"]
            if tool in (name, verify.get("python"), Path((verify.get("command") or [""])[0]).name):
                return (f"the toolchain `{label}` declares `{tool}`: use `qk admit --label {label} -- COMMAND`, which "
                        f"only a Mac that has it takes, and `qk remote setup --plan --toolchain {label} --host {mac}` "
                        f"to see what {mac} needs")
    return (f"to use {mac} for this, declare `{tool}` in a toolchain under `toolchains` in queuekeeper.json, install it "
            f"with `qk remote setup --toolchain LABEL --host {mac}`, and use `qk admit --label LABEL -- COMMAND`")


def first_command(root, config, command, kind, *, labels=()):
    """Offer `qk admit`'s command to another Mac to start now, once, as first() offers a lane,
    to run in the directory of its checkout that matches the current one here; return the Offer. Another
    Mac cannot run it as it runs here when its directory is outside the checkout or one Git
    ignores, which the commit sent lacks, or when its words name this checkout's path, what a plugin keeps
    here (plugins.kept_here), such as a simulator by its identifier, or a hardware UDID (devices.named), all of
    which are this Mac's, a path of this Mac's
    alone (local_paths) or a file Git ignores (ignored_inputs), or when this Mac's environment sets TEST_RUNNER_ variables or DEVELOPER_DIR
    (local_environment), or a variable that the runner it starts reads from the shell (kept_for_variables); a device goes
    to another Mac only under a reservation `qk remote admit --device` carries. kind is
    --exclusive or --model, if either, and --time-limit when the command has a limit of its own.

    A command that failed there says where it ran and where its log is, once: its failure counts as one here does,
    and running it again here is seldom the remedy (vocaro/queuekeeper#706). When its output says an
    executable was not found that this Mac has (missing_tool), the Offer's lacks names it instead, for a caller that
    reports no verdict and runs the command again on this Mac (vocaro/queuekeeper#464)."""
    top, directory, words = Path(root).resolve(), Path.cwd().resolve(), " ".join(command)
    try:
        relative = directory.relative_to(top).as_posix()
    except ValueError:
        relative = None
    refused, named = None, sorted(plugins.DEVICES.named_devices(command, top))
    if relative is None:
        refused = f"its directory {directory} is outside the checkout {top}"
    elif relative != "." and subprocess.run(["git", "-C", str(top), "check-ignore", "-q", relative], env=environment(),
                                            capture_output=True).returncode == 0:
        refused = f"its directory {relative} is one Git ignores, which another Mac's checkout lacks"
    elif str(top) in words:
        refused = f"it names this checkout's path {top}, which another Mac's checkout is not"
    elif kept := plugins.kept_here(command):
        refused = kept
    elif named:
        refused = (f"it names the hardware UDID {', '.join(named)}, which another Mac uses only under a "
                   "reservation `qk remote admit --device` carries from here")
    else:
        refused = (local_paths(command, top) or ignored_inputs(command, top, directory) or local_environment()
                   or kept_for_variables(config, command))
    # Another Mac's admission takes it now or declines it, as `qk run --if-free` does a lane. There it runs
    # where it was sent, since it runs for the Mac that sent it (DISPATCHER).
    work = ["admit", *kind, *command_label_arguments(labels), "--if-free", "--", *command]

    def send(host, sent):
        # What the command changed in the checkout there comes back and is applied here (brought_back).
        options = {"sender_place": offered.place} if offered.place is not None else {}
        status = execute(root, config, host, work, decline=True, provision=False,
                         subdirectory=None if relative in (None, ".") else relative, sent=sent, changes=True,
                         wait=offered.wait, **options)
        applied = brought_back(root, sent, status)
        if status != 0 and sent.get("ran"):
            offered.lacks = lacked_there(sent)
            if offered.lacks is None:
                kept = sent["ran"].get("results")
                print(f"queuekeeper: this failed on {sent['ran'].get('mac') or 'another Mac'}, and counts as a failure "
                      "here would" + (f"; its log is {Path(kept) / 'output.log'}" if kept else ""),
                      file=sys.stderr, flush=True)
        return applied
    offered = Offer("the command", "`qk admit --here`", send, refused, exclusive="--exclusive" in kind,
                    model="--model" in kind,
                    labels=[label for label in labels if label not in config.get("toolchains", {})])
    offered.eligible = Eligibility(root, config, lane=judged_lane(config), labels=labels)
    offered.make()
    return offered


class Offer:
    """Work offered to another Mac to start now, which it runs or declines before anything runs.

    send(host, sent) runs the work there (execute), keeping in sent what it sent, so that the work
    can be offered again without a second snapshot or push. refused is why another Mac cannot run
    the work, if it cannot, and instead the command that runs it here when the owner so decides after a
    configuration problem stopped it. whole_host says the work needs every guaranteed slot of its Mac,
    exclusive every slot, and screen an unlocked console screen (spare). status, once made, is the work's status there, MISCONFIGURED or
    BUSY, or why the work runs on this Mac instead; busy is why another Mac did not take it, as the
    receipt gives it, while it has not: declined as busy, or not offered while it has no spare capacity
    and this Mac has (Loaded); and None once it ran there or can no longer take it."""

    def __init__(self, name, instead, send, refused=None, whole_host=False, exclusive=False, screen=False,
                 queue_gate=False, hosts=None, exclude=None, fallback=True, model=False, labels=(), foreground=False,
                 width=0, environment=None, guest_gui=False):
        self.started = resources.request_started()
        # What all its dispatches share, and its place in this Mac's queue once it has one (settle_dispatch).
        self.wait = uuid.uuid4().hex
        self.name, self.instead, self.send, self.refused = name, instead, send, refused
        self.whole_host, self.exclusive, self.screen = whole_host, exclusive, screen
        # The guaranteed slots a lane that declares a width needs free (spare), or 0, and every slot of each other Mac
        # (its slotsMax) as its capacity was last read: the lane is a whole-host lane where its width reaches them
        # (whole_on).
        self.width, self.slots_there = width, {}
        self.environment, self.guest_gui = environment, guest_gui
        # Whether the work is a model run and the labels it needs, by which a Mac's settings may decline it (unfit),
        # and why each Mac that declines it does: such a Mac is passed over, and holds no place for the work.
        self.model, self.labels, self.foreground, self.unfit = model, tuple(labels), foreground, {}
        self.status, self.busy, self.away = None, None, None
        # The executable the last run there did not find and this Mac has (missing_tool), once one failed so.
        self.lacks = None
        # Why another Mac did not take the work, as an offer already logged it, so that overflow does not log it again:
        # a first offer that could not reach another Mac said so, and overflow repeated it (vocaro/queuekeeper#25).
        self.told = None
        # The farm's Macs to ask, in order, as SSH destinations: those given, else, read by make, every Mac that
        # takes work now but exclude. host is the one asked last, and sent what was sent to it; each Mac keeps what
        # was sent to it (sents), since each is pushed its own commits.
        self.hosts, self.exclude, self.host, self.sents = hosts, exclude, None, {}
        # A queue worker's gate ends when the process lost Local Network access (lost_access) rather than run every
        # lane here: one that may run here, or one with several Macs to ask.
        self.gate, self.queue_gate = queue_gate, queue_gate and (fallback or (hosts is not None and len(hosts) > 1))
        # The offers again() made in a row that could not reach any Mac, and when the last of them failed
        # (an epoch time): away is set only once there are UNREACHABLE_AFTER (vocaro/queuekeeper#25).
        self.failed, self.failed_at = 0, None
        # Each Mac that the offers in a row could not reach, by SSH destination, with how many and when the last did
        # (an epoch time), while the work was offered to the farm's other Macs too: a Mac missed once is asked again
        # soon (soon), as one slow probe takes no Mac out of rotation, whichever Mac the work waits for meanwhile.
        self.missed = {}
        # Whether each offer may send the work to this Mac's queue instead, by this Mac's capacity (attempt): an offer
        # this Mac may take does, and --offload-only's, which never runs the work here, does not. Set by make.
        self.choosing = False
        self.neither = None
        # This Mac's queue place of the work while it waits here (resources.Place), set by
        # its admission here: this Mac's capacity reading does not count it as a request queued ahead (#186).
        self.place = None
        # The work's label in this Mac's admission, set with its place: what its places on other Macs are called.
        self.label = None
        # What else keeps a Mac from the work (Eligibility), set by whoever knows the project.
        self.eligible = None

    @property
    def sent(self):
        """What was sent to the Mac asked last, or nothing while none was asked."""
        return self.sents.get(self.host, {})

    @sent.setter
    def sent(self, kept):
        self.sents[self.host] = kept

    @property
    def remote_macs(self):
        """What a message calls the Macs the work is offered to: the one by its name in the farm, or the several."""
        macs = self.hosts if self.hosts is not None else tuple(filter(None, [self.host]))
        return farm.named(macs[0]) if len(macs) == 1 else "the farm's other Macs"

    def several(self):
        return self.hosts is not None and len(self.hosts) > 1

    def called(self, host):
        """What a message calls the Mac at host: its name in the farm."""
        return farm.named(host)

    def offer(self, host):
        self.host = not_paused(host)
        return self.send(host, self.sents.setdefault(host, {}))

    def whole_on(self, host):
        """Whether the work is a whole-host lane on host, another Mac: it says "wholeHost", or it declares a width that
        reaches every slot of that Mac, which its admission makes one (resources.Admission._widen), as placement
        judges it (spare). Each Mac sets its own slots, so one lane is a whole-host lane on a small Mac and a wide one
        on a larger. A Mac whose capacity no offer has read yet is not known to be one (vocaro/queuekeeper#690)."""
        if self.whole_host: return True
        slots = self.slots_there.get(host)
        # A width of 1 is ordinary work on any Mac, as admission has it.
        return self.width >= 2 and not self.exclusive and type(slots) is int and self.width >= slots

    def room(self, reading, mac):
        """Why mac, read as reading, has no spare capacity for the work now, or None while it has: the one test of
        room, which judges this Mac as it judges every other (spare). Until vocaro/queuekeeper#211 a slot beyond the
        guaranteed ones counted as room on another Mac of several and never on this Mac."""
        return spare(reading, mac, self.whole_host, self.exclusive, self.screen, self.model, self.labels,
                     self.foreground, self.width, **({"environment": self.environment, "guest_gui": self.guest_gui}
                                                     if self.environment is not None else {}))

    def attempt(self, *, skip_busy=False):
        """Offer the work once: its status on the Mac that took it, or Busy, Unreachable or Unavailable raised when
        none did.

        Every Mac that may run the work is a candidate, this Mac among them unless the work never runs here
        (--offload-only). Each is read for its capacity (room), and of those with spare capacity the one with the
        most headroom against its own CPU limit takes the work (headroom), the farm's order deciding between equals
        and this Mac, which the farm does not list, coming after the Macs it lists: another Mac is sent the work, and
        for this Mac the work goes to this Mac's queue (Loaded, with nothing offered). One that declines it as busy
        is passed over for the next. This took the place of "another Mac first, this Mac when no other has room"
        (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): each Mac's limit says how much it is to be loaded,
        and no rule names a Mac. When no Mac has spare capacity, the work goes to whichever admits it first, the
        first Mac reached asked first, as before the choice existed. With skip_busy, the work already has the right
        to wait on other Macs through Places, so rechecking capacity sends nothing to a Mac that reads full.
        Every Mac is for work: a session uses one with
        capacity and never asks the owner which. A Mac whose configuration stops the work
        stops it (Misconfigured), and so does this process's loss of the local network. An offer that never runs here,
        to a farm of one Mac, asks that Mac for its owner's exclusions alone, and lets it judge its own room."""
        if self.environment is not None:
            raise Misconfigured(f"{self.name} requires isolation", "no isolation executor is available")
        if self.refused is not None: raise Unavailable(self.refused)
        with processes.forwarding_signals(), \
                resources.request_order(self.started, getattr(self.place, "identity", None)):
            failures, reached = [], False
            # The Macs by what each reading says of the work (placement.Ranking).
            ranking = placement.Ranking()
            roomy, full, said = ranking.roomy, ranking.full, ranking.said
            # A Mac paused since this wait began is offered nothing, and is asked again once it is resumed.
            resting = farm.resting()
            for order, host in enumerate(self.hosts):
                if host in resting:
                    said.append(resting[host])
                    self.missed.pop(host, None)
                    continue
                try:
                    # A Mac that cannot be reached costs seconds here, and nothing is sent to it.
                    try:
                        reachable(host)
                    except Unreachable:
                        count, _last = self.missed.get(host, (0, None))
                        self.missed[host] = (count + 1, time.time())
                        raise
                    except Exception:
                        # Whatever else it said, it answered.
                        self.missed.pop(host, None)
                        raise
                    self.missed.pop(host, None)
                    # Reached again, it is no longer said to be unreachable, with its failed probes, while the offer
                    # goes on.
                    if not reached and self.away is not None and self.busy is not None:
                        lane_wait.waiting(lane_wait.OVERFLOW, self.busy)
                    reached = True
                    compared = self.choosing or self.several() or skip_busy or self.eligible and self.eligible.tools
                    if not (compared or self.eligible): return self.offer(host)
                    kept = self.sents.get(host, {})
                    reading = capacity_there(host, **({"started": kept["requestStarted"]} if "requestStarted" in kept else {}))
                    # The one Mac to ask says itself whether it has room. Its owner's exclusions only this Mac reads.
                    if not compared and not self.eligible.excluded(reading): return self.offer(host)
                    self.slots_there[host] = reading.get("slotsMax")
                    reason = self.room(reading, self.called(host))
                    if self.eligible and not isinstance(reason, Unfit):
                        reason = self.eligible.refusal(host, reading) or reason
                    ranking.judge(reason, reading, order, host, self.called(host))
                    # It does not take the work, by its settings: no wait there would end.
                    if isinstance(reason, Unfit): self.unfit[host] = reason
                    else: self.unfit.pop(host, None)
                except (NoLocalNetwork, Misconfigured):
                    raise
                except Unavailable as error:
                    failures.append(error)
                    said.append(self.words(error))
            here = None
            # This Mac is read whenever a Mac was: also when each of them declines the work by its settings.
            if self.choosing and (roomy or full or not failures):
                reading = offload_host.capacity(own=self.place.identity if self.place is not None else None,
                                                before=self.started)
                here = (f"this Mac's capacity cannot be read: {reading['error']}" if reading.get("error")
                        else self.room(reading, HERE))
                if self.eligible and not isinstance(here, Unfit):
                    here = self.eligible.refusal(None, reading) or here
                ranking.here(here, reading, len(self.hosts), HERE)
            if self.hosts and not self.choosing and all(host in resting for host in self.hosts):
                raise Paused(f"no other Mac can take it: {'; '.join(said)}")
            if not (roomy or full or failures):
                # Every Mac asked declines the work by its settings. This Mac's queue takes it when this Mac may
                # run it; otherwise no Mac will, and it stops for whoever sets what the Macs take.
                if self.choosing and not isinstance(here, Unfit): raise Loaded("; ".join(filter(None, [*said, here])))
                raise Misconfigured(f"no Mac takes {self.name}: {'; '.join(filter(None, [*said, here]))}",
                                    f"have a Mac take it, in its {offload_host.MAC_SETTINGS}, "
                                    "or change what the work needs")
            for at, (_under, _order, host, _name) in enumerate(ranking.order()):
                if host is None:
                    # This Mac's queue takes it; the Macs with less headroom, if any, are asked again from there.
                    # One Mac alone that had more and declined says so itself, as before the choice was by headroom.
                    if not roomy[at + 1:] and not full and len(failures) == 1 and isinstance(failures[0], Busy):
                        raise failures[0]
                    raise Loaded("; ".join(said + ([headroom_words(roomy[at:])] if roomy[at + 1:] else [])))
                try:
                    return self.offer(host)
                except ToolchainMisconfigured as error:
                    self.unfit[host] = error.problem
                    said.append(error.problem)
                    failures.append(error)
                except (NoLocalNetwork, Misconfigured):
                    raise
                except Unavailable as error:
                    failures.append(error)
                    said.append(self.words(error))
            if full:
                if self.choosing and here: said.append(here)
                if skip_busy: raise Loaded("; ".join(said))
            for host in full:
                if self.neither != tuple(said):
                    print(f"queuekeeper: no Mac has spare capacity for {self.name} "
                          f"now ({'; '.join(said)}), so it goes to whichever admits it first, {self.called(host)} asked "
                          "first", file=sys.stderr, flush=True)
                    self.neither = tuple(said)
                try:
                    return self.offer(host)
                except ToolchainMisconfigured as error:
                    self.unfit[host] = error.problem
                    failures.append(error)
                    said.append(error.problem)
            if failures and all(isinstance(error, ToolchainMisconfigured) for error in failures):
                if self.choosing and not isinstance(here, Unfit):
                    raise Loaded("; ".join(said))
                raise ToolchainMisconfigured("; ".join(said), "repair the named toolchains")
            if len(failures) == 1: raise failures[0]
            # No Mac was reached: the first says why, and the rest with it.
            if all(isinstance(error, Unreachable) for error in failures):
                raise type(failures[0])("; ".join(error.problem for error in failures), failures[0].fix)
            if any(isinstance(error, Busy) for error in failures): raise Loaded("; ".join(said))
            raise Unavailable("; ".join(said))

    @staticmethod
    def words(error):
        return error.problem if isinstance(error, Unreachable) else str(error)

    def declined(self, busy):
        """Why another Mac did not take the work, as the receipt and messages give it."""
        return str(busy) if isinstance(busy, Loaded) else f"{self.called(self.host)} is busy: {busy}"

    def make(self, fallback=True):
        """Offer the work once and set status. Without fallback, for a caller that runs the work itself
        when another Mac does not, every reason that it does not is BUSY, after saying why; the capacity
        of the Macs is not read for it, since the work never runs here (--offload-only)."""
        if self.environment is not None:
            print(f"queuekeeper: {self.name} requires isolation. No isolation executor is available. Nothing ran",
                  file=sys.stderr, flush=True)
            self.status = MISCONFIGURED
            return self.status
        macs = farm.destinations() if self.hosts is None else tuple(self.hosts)
        self.hosts = tuple(host for host in macs if host != self.exclude)
        self.choosing = fallback
        self.queue_gate = self.gate and (fallback or self.several())
        self.host = next(iter(self.hosts), None)
        if self.host is None:
            if macs:
                self.status = "no other build Mac is eligible" if fallback else BUSY
                return self.status
            if not fallback:
                print(f"queuekeeper: {self.name} not run: {NO_MAC}", file=sys.stderr, flush=True)
            self.status = "the farm has no other Mac that takes work now" if fallback else BUSY
            return self.status
        try:
            self.status = self.attempt()
        except Misconfigured as stop:
            self.stopped(stop)
        except Busy as busy:
            # This Mac takes work another Mac is too busy to start now, when it can (overflow).
            self.busy = said = self.declined(busy)
            print(f"queuekeeper: {f'trying {self.name} on this Mac' if fallback else f'{self.name} not run'}: {said}",
                  file=sys.stderr, flush=True)
            self.status = said if fallback else BUSY
        except Unavailable as reason:
            if self.lost_access(reason): return self.status
            said = reason.problem if isinstance(reason, Unreachable) else str(reason)
            if fallback and isinstance(reason, Unreachable):
                # The first offer that could not reach another Mac is no verdict on it: the work waits in this Mac's
                # queue, which may admit it at once, and the Macs are asked again within reprobe()'s seconds, as after
                # any other offer that could not reach them (again). Until then one slow `ssh HOST true` at the first
                # offer kept another Mac out of rotation for the whole wait (vocaro/queuekeeper#25).
                self.failed, self.failed_at = 1, time.time()
                print(f"queuekeeper: running {self.name} on this Mac: {said}; {self.remote_macs} is asked again within "
                      f"{self.reprobe()}s while it waits here, as one offer that could not reach it does not make it "
                      "unreachable", file=sys.stderr, flush=True)
                self.busy = self.status = self.told = said
                return self.status
            print(f"queuekeeper: {f'running {self.name} on this Mac' if fallback else f'{self.name} not run'}: {said}",
                  file=sys.stderr, flush=True)
            self.status = said if fallback else BUSY
        return self.status

    def lost_access(self, reason):
        """Whether reason, why another Mac did not take the work, ends a queue worker's gate: this process has lost
        Local Network access, as it does once the session that started the worker ends, so another Mac need not be
        away, and every lane of the gate would run on this Mac. Status is then LOST_ACCESS,
        and nothing runs here. Any other `qk run` keeps its fallback, and so does another Mac that is only away."""
        if not self.queue_gate or not isinstance(reason, NoLocalNetwork): return False
        print(f"queuekeeper: {self.name} not run, here or there: {reason.problem}\nqueuekeeper: a queue worker's gate gives no verdict "
              f"for this, and the worker exits for a live session to start another (exit {LOST_ACCESS})",
              file=sys.stderr, flush=True)
        self.busy, self.status = None, LOST_ACCESS
        return True

    def stopped(self, stop):
        print(f"queuekeeper: {self.name} not run: {stop.problem}\nqueuekeeper: to fix it, {stop.fix}\nqueuekeeper: a misconfigured shared host "
              f"stops the work that depends on it. Running {self.name} on this Mac "
              f"instead takes the owner's decision, then {self.instead}.", file=sys.stderr, flush=True)
        self.busy, self.status = None, MISCONFIGURED
        return MISCONFIGURED

    def again(self, *, skip_busy=False):
        """Offer the work to another Mac once more, while it was busy: its status when it ran there,
        MISCONFIGURED when another Mac's configuration stopped it, or None while another Mac is
        still busy or cannot be reached, and from then on when it can no longer take the work. A second
        Mac that cannot be reached is asked again within reprobe() seconds, since one slow answer, or one
        that went offline during a long wait, may come back before it ends. It counts as unreachable only
        after UNREACHABLE_AFTER offers in a row could not reach it: one that times out once stays in
        rotation, as the busy Mac it was (vocaro/queuekeeper#25). away says why it could not be reached,
        while it counts as unreachable. LOST_ACCESS when a queue worker's gate lost Local Network access
        meanwhile (lost_access)."""
        if self.busy is None: return None
        try:
            self.status = self.attempt(skip_busy=skip_busy)
            self.busy = self.away = None
            self.failed, self.failed_at = 0, None
            return self.status
        except Misconfigured as stop:
            return self.stopped(stop)
        except Busy as busy:
            self.busy, self.away = self.declined(busy), None
            self.failed, self.failed_at = 0, None
        except Unreachable as away:
            if self.lost_access(away): return self.status
            self.failed, self.failed_at = self.failed + 1, time.time()
            if self.failed < UNREACHABLE_AFTER:
                print(f"queuekeeper: {self.name} asks {self.remote_macs} again within {self.reprobe()}s, as one offer that "
                      f"could not reach it does not make it unreachable: {away.problem}", file=sys.stderr, flush=True)
                return None
            if away.problem != self.away:
                print(f"queuekeeper: {self.name} waits for this Mac, and asks {self.remote_macs} again within {self.reprobe()}s, "
                      f"after {self.failed} offers in a row could not reach it: {away.problem}", file=sys.stderr, flush=True)
            self.away = self.status = away.problem
        except Unavailable as reason:
            said = str(reason)
            print(f"queuekeeper: {self.name} waits for this Mac alone: {said}", file=sys.stderr, flush=True)
            lane_wait.waiting(lane_wait.ALONE, said)
            self.busy, self.status = None, said
        return None

    def unreached(self):
        """The Macs the last probes missed, as SSH destinations: every Mac asked after offers that reached none,
        else each Mac of several in missed."""
        if self.failed: return set(self.hosts or ()) | set(filter(None, [self.host]))
        return set(self.missed)

    def reprobe(self):
        """Seconds at most until another Mac is asked again after failed offers in a row that could not reach it:
        REPROBE_WAIT after the first, doubling to REPROBE_WAIT_MAX."""
        return min(REPROBE_WAIT * 2 ** max(self.failed - 1, 0), REPROBE_WAIT_MAX)

    def soon(self):
        """Seconds at most until the Macs are asked again after a probe that could not reach one, or None when none
        calls for it: reprobe()'s after offers that reached no Mac, and REPROBE_WAIT after one that missed a Mac of
        several only the first time in a row it did. A Mac missed again counts as away, and is asked again only
        when the others are offered the work again, since each offer to them costs them a checkout claim."""
        if self.failed: return self.reprobe()
        if any(count < UNREACHABLE_AFTER for count, _last in self.missed.values()): return REPROBE_WAIT
        return None

    def probes(self):
        """The failed offers in a row and when the last failed, for the wait record (lane_wait.waiting): those that
        reached no Mac, or else those of the Mac of several missed most often, named (mac)."""
        if self.failed: return {"failed": self.failed, "last": self.failed_at}
        if not self.missed: return None
        host, (count, last) = max(self.missed.items(), key=lambda item: item[1])
        return {"failed": count, "last": last, "mac": self.called(host)}


# Seconds this Mac's admission waits between offers to another Mac while the Macs are busy: at
# first, after its FREE_WAIT, and at most. The wait doubles from one offer to the next.
OVERFLOW_WAIT, OVERFLOW_WAIT_MAX = 15, 120
# Seconds at most until another Mac is asked again after an offer could not reach it: at first, and after more
# offers in a row that could not. An offer that cannot reach it costs it nothing, since nothing is sent; one ssh
# probe that did not finish in 30 s while `ssh worker true` answered in 0.2 s from a shell on the same Mac kept
# another Mac out of rotation for about six minutes (2026-11-12, vocaro/queuekeeper#25).
REPROBE_WAIT, REPROBE_WAIT_MAX = 30, 60
# Offers in a row that could not reach another Mac before it counts as unreachable.
UNREACHABLE_AFTER = 2
# Seconds `qk run` and `qk admit` wait in all for one Mac or the other to admit the work.
OVERFLOW_TIMEOUT = 5400


# Seconds at most between readings of the Macs while the work holds a place in the other Macs' queues (Places): a
# reading sends nothing, and a Mac whose guaranteed slots have drained toward the work should not stand idle for the
# two minutes that offers which send something are kept apart.
PLACED_WAIT = 30
# Seconds a place holder on another Mac is given to end once it is told to leave, before its connection is ended.
PLACE_LEAVE = 5


class Places:
    """The places a waiting whole-host lane holds in the admission queues of the farm's other Macs.

    A gate that waits takes a place in the queue of each Mac that can run it, runs on the first to admit it and gives
    up the others (the owner's decision, 2026-11-17, vocaro/queuekeeper#211). Until then it waited in this Mac's queue
    alone, where the guaranteed slots drain toward it, and other Macs were only offered it to start at once or not at
    all, so nothing drained there: on 2026-11-15 a whole-host lane held this Mac for 40% of the day and another Mac
    for 11%, and two thirds of six gates' waiting was one gate behind another.

    A place there is a holder, a process on that Mac that keeps a queued whole-host request of the lane's arrival in
    its queue (place_holder.hold_place). It claims no checkout and runs nothing. A keeper thread here writes to each
    holder every third of HEAVY_PLACE_SECONDS while the lane still waits, which renews the place, and starts a
    holder again where one has ended. This process's end closes each holder's connection, which takes its place out
    at once, and a sender that only falls silent lets it lapse within HEAVY_PLACE_SECONDS.

    The lane never runs twice. This process alone starts it, in one place at a time: it waits in this Mac's queue
    or offers the lane to another Mac, never both at once (overflow), and an offer names the place (identity), so
    that the Mac's reading does not count it as a request queued ahead and the run's own admissions there pass it.
    The places are given up before a command admitted here starts, and within one keeper's turn of another Mac
    starting the lane, as the lane's record says it (unplaced).

    A lane that needs an unlocked screen (screen) has a holder on each Mac too, which keeps the place only while
    that Mac's screen reads unlocked and says each change (vocaro/queuekeeper#214): a locked Mac cannot run the
    lane, and a place there would keep its guaranteed slots from work it can run.

    A lane that is a whole-host lane by its width is one only on a Mac whose slots the width reaches (whole, which
    says so of a Mac by its SSH destination; Offer.whole_on). It has its place on each such Mac, from the keeper's
    turn after the Mac's capacity was first read, and gives it up on a Mac whose slots outgrow its width: a wide
    lane's admission there keeps only the slots of its width, and a whole-host place would keep them all
    (vocaro/queuekeeper#690)."""

    def __init__(self, name, identity, label, started, hosts, every=None, screen=False, checkout_pool=None, whole=None,
                 source=None):
        self.name, self.identity, self.started, self.hosts = name, identity, started, tuple(hosts)
        self.whole = whole
        # Why the lane takes the whole Mac, as its place's record there says it (slot_sources).
        self.source = source or {}
        self.screen = bool(screen)
        self.checkout_pool = checkout_pool
        self.label = f"{label} (waiting, sent by {offload_host.mac_name()})"
        if every is None:
            try: every = float(os.environ.get("HEAVY_PLACE_SECONDS", str(resources.PLACE_SECONDS))) / 3
            except ValueError: every = resources.PLACE_SECONDS / 3
        self.every = every
        # Each Mac's holder, the Macs said to hold a place or to have none, and whether no Mac has taken the work.
        self.holders, self.said, self.unplaced = {}, {}, lambda: True
        # The Macs a probe missed, which hold no place until one reaches them again (hold).
        self.skipped = frozenset()
        self.lock, self.ended, self.keeper = threading.Lock(), threading.Event(), None

    def hold(self, skip=()):
        """Take a place on each Mac, or keep the ones held, from a keeper thread, so that a Mac that is slow to
        answer never keeps this Mac's admission waiting. It changes nothing while the keeper runs, but for skip: the
        Macs a probe missed (Offer.unreached), whose places are given up at once and taken again once a probe
        reaches them. Such a Mac is not offered the work until it is asked again, so a place there kept its
        guaranteed slots from other work meanwhile (vocaro/queuekeeper#25)."""
        skip = frozenset(skip) & frozenset(self.hosts)
        if skip != self.skipped:
            with self.lock:
                self.skipped = skip
                for host in skip: self._drop(host)
        if self.every <= 0 or (self.keeper is not None and self.keeper.is_alive()): return
        self.ended.clear()
        self.keeper = threading.Thread(target=self._keep, daemon=True)
        self.keeper.start()

    def _keep(self):
        # Nothing here may stop the work: a failure ends the keeping, and the places lapse.
        with contextlib.suppress(Exception):
            while self.unplaced() is True:
                with self.lock:
                    if self.ended.is_set(): return
                    # A paused Mac's slots are kept for nothing; its place is taken again once it is resumed.
                    resting = farm.resting()
                    for host in self.hosts:
                        if host in resting: self._drop(host, f"while {resting[host]}, and takes it again once resumed")
                        elif host in self.skipped: continue
                        elif self.whole is not None and not self.whole(host):
                            self._drop(host, "now that its width no longer reaches every slot of that Mac")
                        else: self._renew(host)
                if self.ended.wait(self.every): return
        self._release()

    def _renew(self, host):
        """Say to host's holder that the lane still waits, or start one where none runs. The caller holds the lock."""
        holder = self.holders.get(host)
        if holder is not None and holder.poll() is None:
            try:
                holder.stdin.write(b"still\n")
                holder.stdin.flush()
                return
            except OSError:
                pass
        if holder is not None: self._close(holder)
        request = {"identity": self.identity, "label": self.label, "from": offload_host.mac_name(),
                   "age": max(0.0, time.time() - self.started), **({"unlockedScreen": True} if self.screen else {}),
                   **self.source}
        if self.checkout_pool is not None: request["checkoutPool"] = self.checkout_pool
        # The holder's own file, sent by itself: it needs nothing of offload_host.py, which every dispatch carries.
        try:
            holder = subprocess.Popen(self._command(host, request), env=environment(), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            self._say(host, f"has no place in {self._called(host)}'s queue: ssh could not start: {error}")
            self.holders.pop(host, None)
            return
        self.holders[host] = holder
        threading.Thread(target=self._answered, args=(host, holder), daemon=True).start()

    def _command(self, host, request):
        return [*SSH, *moved(host), host, login(host_command(Path(place_holder.__file__).read_text(), json.dumps(request)))]

    def _drop(self, host, why="while a probe cannot reach that Mac, and takes it again once one does"):
        """Give up the place on host, a Mac a probe missed or one that is paused, if one is held. The caller holds
        the lock."""
        holder = self.holders.pop(host, None)
        if holder is None: return
        self._close(holder)
        self._say(host, f"gives up its place in {self._called(host)}'s queue {why}")
        threading.Thread(target=self._reap, args=(holder,), daemon=True).start()

    @staticmethod
    def _reap(holder):
        with contextlib.suppress(Exception):
            try:
                holder.wait(timeout=PLACE_LEAVE)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=PLACE_LEAVE)
            holder.stdout.close()

    def _answered(self, host, holder):
        """Say what host's holder answers, each answer once: that it holds the place, that it holds none while that
        Mac's screen does not read unlocked, for a lane that needs it unlocked, or why the lane has none there."""
        with contextlib.suppress(Exception):
            answer = None
            # Each answer is a line of JSON; whatever that Mac's login shell prints before one is passed over. A
            # holder for a lane that needs an unlocked screen answers again whenever its Mac's screen changes.
            for line in iter(holder.stdout.readline, b""):
                try: found = json.loads(line)
                except ValueError: continue
                if not (isinstance(found, dict) and ("place" in found or "error" in found)): continue
                answer = found
                if answer.get("place") == "held":
                    self._say(host, f"holds a place in {self._called(host)}'s queue while it waits, {self.HELD}")
                elif answer.get("place") == "none":
                    self._say(host, f"holds no place in {self._called(host)}'s queue while that Mac's screen is "
                                    f"{answer.get('screen') or 'unknown'}"
                                    + (f" ({answer['why']})" if answer.get("why") else "")
                                    + ", since the lane needs it unlocked: it takes its place there once the screen "
                                      "reads unlocked")
                else:
                    break
            if (answer is None or answer.get("error")) and self.holders.get(host) is holder and not self.ended.is_set():
                # A holder this process let go, or replaced, ended as it was told to, and says nothing of that Mac.
                why = answer["error"] if answer is not None and answer.get("error") else \
                    "it could not be reached, or its holder said nothing"
                self._say(host, f"has no place in {self._called(host)}'s queue, and is offered to it as before: {why}")

    # What a place does for the lane, as said once it is held.
    HELD = "so that its guaranteed slots drain toward it: it runs on whichever Mac admits it first"

    @staticmethod
    def _called(host):
        return HERE if host is None else called(host)

    def _say(self, host, words):
        if self.said.get(host) == words: return
        self.said[host] = words
        print(f"queuekeeper: {self.name} {words}", file=sys.stderr, flush=True)

    @staticmethod
    def _close(holder):
        """Tell a holder to leave, which takes its place out of that Mac's queue, and end its connection."""
        with contextlib.suppress(OSError, ValueError):
            holder.stdin.write(b"leave\n")
            holder.stdin.flush()
        with contextlib.suppress(OSError, ValueError): holder.stdin.close()

    def _release(self):
        with self.lock:
            holders, self.holders = list(self.holders.values()), {}
            for holder in holders: self._close(holder)
            deadline = time.monotonic() + PLACE_LEAVE
            for holder in holders:
                try:
                    holder.wait(timeout=max(deadline - time.monotonic(), 0))
                except subprocess.TimeoutExpired:
                    # Its connection ends, which hangs the holder up: the place goes with it.
                    holder.kill()
                    with contextlib.suppress(Exception): holder.wait(timeout=PLACE_LEAVE)
                with contextlib.suppress(OSError, ValueError): holder.stdout.close()

    def leave(self):
        """Give up every place: before a command admitted here starts, once another Mac ran the work, or when the
        work stops waiting for any other reason."""
        self.ended.set()
        # Nothing here may stop the work or change how it ended: a holder this could not end loses its connection
        # when this process ends, and its place lapses before that.
        with contextlib.suppress(Exception):
            if self.keeper is not None and self.keeper.is_alive(): self.keeper.join(resources.KEEPER_JOIN)
            self._release()

    @contextlib.contextmanager
    def offering(self):
        """While the work is away on an offer, the places are kept only while its record says that no Mac has started
        it (lane_wait.taken_there), as this Mac's own place is (resources.Place.kept)."""
        self.unplaced = lambda: lane_wait.taken_there() is False
        try: yield
        finally: self.unplaced = lambda: True


class EnvironmentPlaces(Places):
    """The places a lane that needs a VM holds while it waits for a Mac that can start one (vocaro/queuekeeper#736).

    Such a lane is sent to a Mac only once a survey finds room there (wait_isolated), so until then nothing in that
    Mac's queue said that it waits, and whole-Mac work that arrived later was admitted first each time. Its place
    records what its own request there would, by width (placement.environment_place), so that it keeps back what that
    request would and no more. The Macs are those the latest survey named (want): one whose VM itself has no room and
    one that is paused have none. One that could not be read, often a busy Mac that answers late, keeps the place it
    has for HEAVY_PLACE_SECONDS after its last reading. This Mac, None, is one of them when it has the VM.

    Once a Mac has room the lane is sent there. The place on it stays, no longer renewed, until the lane's own request
    takes over from it (hand_over): the receiver takes it out once it admits the lane, or the end of this process or of
    the delivery does."""

    HELD = "so that work that needs the whole Mac and arrives later does not start before it"

    def __init__(self, name, identity, started):
        super().__init__(name, identity, name, started, ())
        self.shapes, self.named = {}, {}

    def want(self, shapes, unread=()):
        """Hold a place on each Mac of shapes, by what it records there, and on no other but those of unread, the Macs
        the survey could not read, that shapes named within the last HEAVY_PLACE_SECONDS."""
        now = time.monotonic()
        with self.lock:
            self.named.update(dict.fromkeys(shapes, now))
            shapes = {**{host: self.shapes[host] for host in unread if host in self.shapes
                         and now - self.named[host] < self.every * 3}, **shapes}
            for host in [host for host in self.hosts if shapes.get(host) != self.shapes.get(host)]:
                self._drop(host, "to take one of another width" if host in shapes else
                           "since that Mac's capacity could not be read for a while, and takes it again once it is"
                           if host in unread else "since it cannot use that Mac's slots now")
            # A place dropped for another width is taken by the keeper's next turn, once its holder has left.
            new = [host for host in shapes if host not in self.shapes]
            self.shapes, self.hosts = dict(shapes), tuple(shapes)
            # The keeper's turn may be a minute away. Where none runs, its first turn is now.
            if self.every > 0 and self.keeper is not None and self.keeper.is_alive():
                for host in new: self._renew(host)
        if shapes: self.hold()

    def _renew(self, host):
        self.source = {**self.shapes[host], "foreground": False}
        super()._renew(host)

    def _command(self, host, request):
        if host is not None: return super()._command(host, request)
        return [sys.executable, "-I", place_holder.__file__, json.dumps(request)]

    def hand_over(self, host):
        """Give up every place but the one on host, which the lane is now sent to, and renew that one no more."""
        self.ended.set()
        with self.lock:
            for other in [other for other in self.holders if other != host]:
                self._drop(other, f"since {self._called(host)} has room for it")


def places_for(offered, once, hosts=None):
    """The Places a waiting offer is to hold on the other Macs, or None: for a whole-host lane that waits here for
    whichever Mac admits it first. A lane is one on every Mac when it says "wholeHost", and on each Mac whose slots
    its declared width reaches (Offer.whole_on): it has its place on those Macs only, and none, so far, while no
    Mac read is one, which a caller that waits asks again after each offer. Until vocaro/queuekeeper#690 a lane that
    was a whole-host lane by its width alone took no place. A lane that needs an unlocked screen has its place on a
    Mac only while that Mac's screen reads unlocked (vocaro/queuekeeper#214). Not for exclusive work, which holds
    every later request back where it queues and has its own bound (exclusive_offers); nor foreground work, whose
    foreground queue must first make it eligible; nor work asked once (--if-free); nor work whose label this Mac's
    admission did not give. With hosts, the Macs to hold them on, in place of those the offer asks now, for a
    caller that itself leaves out, each time it holds the places, a Mac that declines the lane (wait_beside): such
    a Mac has its place again once it takes the lane.

    Once the lane has a place on some Mac, a full Mac is sent nothing (overflow's skip_busy), also one where the
    lane is only wide and has no place: that Mac is read every PLACED_WAIT seconds at most and offered the lane
    when the reading shows room for its width, as placement offers every wide lane. Before, when it came first in
    the farm, it was offered the lane to queue for FREE_WAIT at each offer, OVERFLOW_WAIT_MAX apart at most."""
    place, label = getattr(offered, "place", None), getattr(offered, "label", None)
    if once or place is None or not label or offered.exclusive or getattr(offered, "foreground", False): return None
    whole = None if offered.whole_host else getattr(offered, "whole_on", lambda host: False)
    # No place on a Mac whose settings decline the lane (Offer.unfit): it would keep slots for work it never runs.
    if hosts is None: hosts = [host for host in offered.hosts or () if host not in getattr(offered, "unfit", {})]
    hosts = tuple(hosts)
    if not hosts or (whole is not None and not any(whole(host) for host in hosts)): return None
    pool = None
    if root := getattr(offered, "checkout_root", None):
        # A local-only project may have no Git checkout; a place must only be taken for
        # work whose project identity can actually be sent to the receiving Mac.
        try: pool = {"project": checkout_name(root), "count": CHECKOUTS}
        except (OSError, RuntimeError): return None
    return Places(offered.name, place.identity, label, place.started, hosts, screen=offered.screen,
                  checkout_pool=pool, whole=whole,
                  source={"slotSource": slot_sources.WHOLE_HOST_LANE if offered.whole_host else slot_sources.LANE_WIDTH,
                          **({} if offered.whole_host else {"askedWidth": offered.width}), "foreground": False})


def wait_on_farm(root, config, lane, arguments, expect, hosts, label, timeout=OVERFLOW_TIMEOUT, *, queue_gate=False):
    """Run a lane on the first of several eligible remote Macs to admit it, never this Mac.

    As in overflow, a whole-host lane keeps its place on each eligible Mac so their slots drain toward it,
    but only one offer sends the work at a time. Other lanes keep their arrival order across offers.
    """
    offered = lane_offer(root, config, lane, arguments, expect, False, queue_gate, None, hosts)
    offered.place, offered.label = resources.Place(offered.wait), label
    offered.place.started = offered.started
    deadline, window, said = time.monotonic() + timeout, OVERFLOW_WAIT, None
    places = None
    offered.place.register_remote_wait(label)
    try:
        while True:
            try:
                with offered.place.kept(lambda: False, every=0), \
                        (places.offering() if places else contextlib.nullcontext()):
                    return offered.attempt(skip_busy=places is not None)
            except resources.Withdrawn as error:
                print(f"queuekeeper: {lane} not run: {error}", file=sys.stderr, flush=True)
                return BUSY
            except Paused:
                # No Mac is left that could take it: it goes back to whoever sent it.
                raise
            except Busy as error:
                left = deadline - time.monotonic()
                if left <= 0: raise
                reason = offered.declined(error)
                lane_wait.waiting(lane_wait.OVERFLOW, reason)
                if reason != said:
                    print(f"queuekeeper: {lane} waits for another Mac to admit it: {reason}", file=sys.stderr,
                          flush=True)
                    said = reason
            if places is None: places = places_for(offered, once=False)
            bound = window
            if places is not None:
                places.hold(offered.unreached() | offered.unfit.keys())
                bound = min(bound, PLACED_WAIT)
            time.sleep(min(left, bound))
            window = min(2 * window, OVERFLOW_WAIT_MAX)
    finally:
        if places is not None: places.leave()
        offered.place.leave()


def wait_beside(offered, admit, timeout, companion, release):
    """Wait as one placement owner. Add the companion's Mac only after its gate is known to have ended."""
    hosts, home = (() if offered.refused else offered.hosts), offered.choosing
    # With only the older half's Mac configured, the normal serial bisect gates the newer half on the
    # updated main. Waiting beside it would gate once on the old base with no chance of running in parallel.
    if not (home and companion != HERE) and not any(host != companion for host in hosts):
        reason = offered.refused or ("no other eligible Mac for the bisect" if hosts else NO_MAC)
        print(f"queuekeeper: {offered.name} not run: {reason}", file=sys.stderr, flush=True)
        return BUSY
    deadline = offered.deadline = time.monotonic() + timeout
    places = places_for(offered, once=False) if hosts else None
    window, said = FREE_WAIT, None
    aborted = release.with_suffix(".aborted")
    try:
        while not aborted.is_file() and time.monotonic() < deadline:
            if processes.requested() is not None:
                raise processes.Interrupted(processes.requested(), "while waiting for a bisect gate")
            resting = farm.resting()
            if hosts and not home and all(host in resting for host in hosts):
                print(f"queuekeeper: {offered.name} not run: no other Mac can take it: "
                      f"{'; '.join(resting[host] for host in hosts)}", file=sys.stderr, flush=True)
                return BUSY
            blocked = None if release.is_file() else companion
            offered.hosts = tuple(host for host in hosts if host != blocked)
            offered.choosing = home and blocked != HERE
            # A lane that is a whole-host lane by its width has its places once a Mac was read to be one for it.
            if places is None and hosts: places = places_for(offered, once=False, hosts=hosts)
            if places is not None:
                places.hold({blocked, *offered.unreached(), *offered.unfit})
            reason = "the other half is still using the only eligible Mac"
            if offered.hosts:
                try:
                    with offered.place.kept(lane_wait.unplaced), \
                            places.offering() if places else contextlib.nullcontext():
                        return offered.attempt(skip_busy=True)
                except Misconfigured as error:
                    can_expand = blocked in hosts or (home and blocked == HERE)
                    if not can_expand or not all(host in offered.unfit for host in offered.hosts):
                        return offered.stopped(error)
                    reason = str(error)
                except Unavailable as error:
                    if offered.lost_access(error): return offered.status
                    reason = offered.words(error)
            if aborted.is_file(): break
            if reason != said:
                print(f"queuekeeper: {offered.name} waits for a Mac beside the bisect: {reason}",
                      file=sys.stderr, flush=True)
                said = reason
            lane_wait.waiting(lane_wait.OVERFLOW, reason)
            remaining = max(0, deadline - time.monotonic())
            if offered.choosing and remaining:
                offered.status = reason if offered.hosts else "no other eligible Mac is available beside the bisect"
                admitted = admit(min(window, remaining))
                if admitted is not None: return admitted
            elif remaining:
                # A release noticed between offers makes the newly free Mac eligible without resetting the wait.
                time.sleep(min(FREE_WAIT, remaining))
            window = min(PLACED_WAIT, 2 * window) if offered.choosing else FREE_WAIT
        reason = ("the older half ended without a verdict" if aborted.is_file()
                  else f"no eligible Mac admitted it in {timeout:g}s")
        print(f"queuekeeper: {offered.name} not run: {reason}", file=sys.stderr, flush=True)
        return BUSY
    finally:
        if places is not None: places.leave()


def overflow(offered, admit, timeout=OVERFLOW_TIMEOUT, once=False, refused=(), *, on_timeout=None):
    """This Mac's admission of work another Mac declined as busy, the work's status when another Mac
    took it after all or its configuration stopped it, or BUSY when no Mac admitted it in timeout
    seconds, after saying so.

    admit(seconds) is this Mac's admission of the work, or None when none came in that time. The work
    comes here once another Mac has not taken it, declined as busy or not offered while it had no
    spare capacity and this Mac had (Offer.attempt): this Mac's admission waits FREE_WAIT, as the second
    Mac's did, then, while the Macs keep it waiting, OVERFLOW_WAIT doubling to OVERFLOW_WAIT_MAX, and
    between those waits the Macs are read again and another Mac is offered the work again when the
    reading allows (Offer.again). The wait in this Mac's queue is the backoff between offers, so the
    work starts on whichever Mac admits it first, and another Mac is asked again at least every
    OVERFLOW_WAIT_MAX seconds: each offer costs it a checkout claim, the project's provision lane and
    a policy refresh, so not every few seconds. After an offer that could not reach it, which cost it
    nothing, it is asked again within Offer.reprobe()'s seconds instead. Each of this Mac's waits that ends unadmitted is logged
    as withdrawn, as a declined offer is there. All kinds keep their arrival across local waits
    (resources.Place) and remote retries (elapsed age in the dispatch plan). A retained place holds
    later work back only for HEAVY_PLACE_SECONDS after its last local attempt (#360), so during each offer
    the place is kept holding while the lane's record says that another Mac has not started it
    (Place.kept, lane_wait.taken_there): an offer can take longer than that, and a later whole-host gate
    then took the slots a waiting one had arrived first for (vocaro/queuekeeper#160). A whole-host lane whose first
    wait here ends unadmitted also takes a place in each other Mac's queue, kept while it waits and given up when
    it is admitted here, when another Mac runs it and when it stops waiting (Places, vocaro/queuekeeper#211); the
    Macs are then read again every PLACED_WAIT seconds at most. With once, as
    for --if-free, each Mac is asked once. refused holds why each of this Mac's waits ended unadmitted,
    the last of which the give-up line says."""
    deadline, window, said = time.monotonic() + timeout, FREE_WAIT, getattr(offered, "told", None)
    # The work's places in the other Macs' queues, once its first wait here has ended unadmitted (Places).
    places = None
    try:
        while True:
            # Once another Mac can no longer take it, this Mac's queue alone, for the rest of the time.
            bound = window if offered.busy is not None else deadline - time.monotonic()
            # An offer that could not reach another Mac is followed soon by another (Offer.soon).
            soon = offered.soon() if offered.busy is not None else None
            if soon is not None: bound = min(bound, soon)
            if places is not None:
                if offered.busy is not None and offered.away is None:
                    # The Macs are read again soon: one whose slots drained toward the work is offered it then. A Mac
                    # a probe missed keeps no place meanwhile (Offer.unreached).
                    places.hold(offered.unreached())
                    bound = min(bound, PLACED_WAIT)
                else:
                    # No other Mac can take the work now, so nothing is kept for it there.
                    places.leave()
            if offered.away is not None:
                lane_wait.waiting(lane_wait.UNREACHABLE, offered.away, probes=offered.probes())
            elif offered.busy is not None: lane_wait.waiting(lane_wait.OVERFLOW, offered.busy, probes=offered.probes())
            admission = admit(max(min(bound, deadline - time.monotonic()), 0))
            if admission is not None:
                # Admitted here, it gives up the others before its command starts.
                if places is not None: places.leave()
                return admission
            if once or time.monotonic() >= deadline:
                why = (f"no Mac admitted it {'now' if once else f'in {timeout:g}s'}"
                       + (f"; {offered.remote_macs} cannot be reached: {offered.away}" if offered.away
                          else f"; {offered.busy}" if offered.busy else "")
                       + (f"; this Mac's last wait: {refused[-1]}" if refused else ""))
                print(f"queuekeeper: {offered.name} not run: {why}", file=sys.stderr, flush=True)
                if on_timeout is not None: on_timeout(min(FREE_WAIT, timeout) if once else timeout, why)
                return BUSY
            if offered.busy is not None and offered.away is None and offered.busy != said:
                print(f"queuekeeper: {offered.name} waits for whichever Mac admits it first, {offered.remote_macs} asked again every "
                      f"{OVERFLOW_WAIT_MAX}s or sooner: {offered.busy}, and this Mac has not admitted it",
                      file=sys.stderr, flush=True)
                said = offered.busy
            if places is None: places = places_for(offered, once)
            place = getattr(offered, "place", None)
            with place.kept(lane_wait.unplaced) if place is not None else contextlib.nullcontext(), \
                    places.offering() if places is not None else contextlib.nullcontext():
                status = offered.again(skip_busy=places is not None)
            if status is not None: return status
            window = min(max(2 * window, OVERFLOW_WAIT), OVERFLOW_WAIT_MAX)
    finally:
        if places is not None: places.leave()


def ask(host, request, timeout=SURVEY_TIMEOUT, unsent=False, program=None):
    """offload_host.py's answer to request on another Mac, run by its login shell as a run there is. A second
    Mac ssh cannot reach raises Misconfigured, which qk doctor and the merge queue's wait report; with unsent,
    for a question asked before work is sent (capacity_there), it raises as execute's preparing connection does
    (ssh_failure): Unreachable, so that the work runs on this Mac, unless another Mac refused the login.

    With program, the path of a plugin's own host program, that program answers instead: one file that, like
    offload_host.py, imports only the standard library, runs on Python 3.9, takes the request as its one argument
    and prints its answer as a last line of JSON, such as the Apple plugin's runtime images
    (queuekeeper_apple/simulators/runtime_host.py). It is sent whole with each request, so another Mac's own
    toolkit and plugins need not match."""
    source = Path(program or offload_host.__file__)
    request = host_command(source.read_text(), json.dumps(request), announce=True)
    attempt = asleep()
    failed = lambda said, *context: ssh_failure(host, said, *context) if unsent else unreachable(host, said, *context)
    try:
        found = ssh(host, request, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise failed(f"it did not answer in {timeout}s", attempt) from None
    except OSError as error:
        raise failed(str(error)) from None
    lines = found.stderr.splitlines()
    said = "\n".join(line for line in lines if line != HOST_STARTED)
    if found.returncode == 255: raise failed(said, attempt)
    try:
        return json.loads(last_line(found.stdout))
    except (TypeError, ValueError):
        if HOST_STARTED not in lines: raise no_toolkit(host, found.returncode, last_line(said)) from None
        detail = last_line(said) or last_line(found.stdout)
        raise host_crashed(host, source.name, found.returncode, detail) from None


def survey(host, developer, *, timing_project=None):
    """Another Mac's offload_host.toolchain, read in its login shell as a run there reads it."""
    request = {"toolchain": developer}
    if timing_project is not None: request["timingProject"] = timing_project
    return ask(host, request)


def timing_histories(project, hosts):
    """Each of hosts' timing history of project, as `qk doctor` reads it (survey's timingHistory), for `qk timing
    --all-macs`: [(host, entries, problem)], where entries is None and problem says why for a Mac that cannot be
    reached or did not report one. It asks as compare_hosts does, and sends nothing else."""
    found, developer = [], developer_directory()
    for host in hosts:
        try:
            reachable(host, connection(host))
            entries = survey(host, developer, timing_project=project).get("timingHistory")
        except (Unreachable, Misconfigured) as away:
            if UNANSWERED is not None and isinstance(away, Unreachable) and not getattr(away, "answered", False):
                UNANSWERED.setdefault(host, time.monotonic())
            found.append((host, None, away.problem if hasattr(away, "problem") else str(away)))
            continue
        found.append((host, entries, None) if isinstance(entries, list) else
                     (host, None, "it did not report its timing history (its Queuekeeper may be older)"))
    return found


def screen_there(host):
    """Another Mac's console screen, as offload_host.screen reads it there, for `qk host screen --remote`. Another
    Mac that cannot be reached raises Misconfigured or Unreachable, as ask does."""
    return ask(host, {"screen": True}, timeout=CENSUS_TIMEOUT)


def recover_admission(host, owner=None):
    """Run the remote checkout's ordinary recovery in its login shell, without assuming sshd's PATH.
    No owner lists only; an owner goes through exactly the same census and refusal checks as a local call.
    A timeout leaves the outcome unknown: callers should list again before deciding what to do next."""
    return toolkit_qk(host, ["admissions", "recover", *([] if owner is None else [owner])])


def toolkit_qk(host, arguments, *, project=False, timeout=CENSUS_TIMEOUT):
    """Run host's own toolkit launcher with arguments in its login shell, print what it printed and return its
    status. A command ssh starts finds only sshd's PATH, whose python3 is the system's, too old for the launcher:
    on 2026-11-15 `ssh worker 'python3 --version'` answered Python 3.9.6, and the login shell's PATH has the one
    remote setup installed (vocaro/queuekeeper#145, #167). With project, the toolkit's checkout there is the
    project, whose plugins add their commands, such as the Apple plugin's `devices`."""
    checkout = '"${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper"'
    script = " ".join([f"python3 {checkout}/bin/qk", *([f"--project {checkout}"] if project else []),
                       *(shlex.quote(str(argument)) for argument in arguments)])
    script = ('case "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}" in /*) ;; '
              '*) echo "QUEUEKEEPER_CHECKOUTS_DIR must be absolute" >&2; exit 1 ;; esac; ' + script)
    found = ssh(host, script, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if found.stdout: print(found.stdout, end="")
    if found.stderr: print(found.stderr, end="", file=sys.stderr)
    return found.returncode


def capacity_there(host, *, diagnostic=False, started=None, timeout=CENSUS_TIMEOUT):
    """Another Mac's capacity for heavy work, as offload_host.capacity reads it there, in its login shell as a
    run there reads it, waiting timeout seconds for it. Another Mac that cannot be reached raises Unreachable, as
    the connection that prepares a run does, and one that does not answer with a reading Unavailable: the work then runs on this Mac, saying so. One whose admission limits cannot
    be read refuses every request there, which is its owner's to fix (Misconfigured)."""
    request = {"capacity": "diagnostic" if diagnostic else True}
    # The place the asking work holds in that Mac's queue (Places) is no request queued ahead of it.
    if resources.request_place(): request["own"] = resources.request_place()
    if started is not None:
        request["requestStarted"] = started
    elif resources._request_started.get() is not None:
        request["requestAge"] = max(0, time.time() - resources.request_started())
    answered = ask(host, request, timeout=timeout, unsent=True)
    if isinstance(answered, dict) and answered.get("error"):
        raise Misconfigured(f"{host} could not read its admission limits: {answered['error']}",
                            f"correct the limits file or variable it names on {host}")
    if not isinstance(answered, dict) or not all(isinstance(answered.get(key), int) for key in ("slots", "slotsMax")) \
            or not isinstance(answered.get("busy"), list) or not isinstance(answered.get("busyLimit"), (int, float)):
        raise Unavailable(f"{host} did not report its capacity: it answered {answered!r}")
    return answered


def admission_log_there(host, since):
    """Another Mac's admission log entries written at or after since, a datetime, as resources.read_log reads
    this Mac's, for `qk admissions usage`. Another Mac that cannot be reached or does not answer with its lines
    raises Unavailable, as capacity_there does."""
    answered = ask(host, {"admissionLog": since.timestamp()}, timeout=CENSUS_TIMEOUT, unsent=True)
    if not isinstance(answered, dict) or not isinstance(answered.get("lines"), list):
        raise Unavailable(f"{host} did not send its admission log: it answered {str(answered)[:200]!r}")
    return [entry for entry in map(resources.read_entry, answered["lines"]) if entry is not None]


def wait_log_there(host, since):
    """Another Mac's history of lanes' waits that ended at or after since, a datetime, as wait_history.read reads
    this Mac's, for `qk admissions waits` (vocaro/queuekeeper#233). Another Mac that cannot be reached or does not
    answer with its lines raises Unavailable, as admission_log_there does."""
    from queuekeeper import wait_history
    answered = ask(host, {"waitLog": since.timestamp()}, timeout=CENSUS_TIMEOUT, unsent=True)
    if not isinstance(answered, dict) or not isinstance(answered.get("lines"), list):
        raise Unavailable(f"{host} did not send its wait history: it answered {str(answered)[:200]!r}")
    return [entry for entry in map(wait_history.read_entry, answered["lines"]) if entry is not None]


# Seconds `qk admissions now` gives another Mac in all, connection included, and the most bytes it reads back.
ADMISSIONS_BUDGET, ADMISSIONS_BYTES = 10, 1 << 20
# Seconds each address of a Mac whose reading did not come in time then has to take a connection (unanswered).
ADMISSIONS_PROBE = 1


def admissions_there(host, budget=ADMISSIONS_BUDGET):
    """Who holds and who waits for admission on another Mac now, as offload_host.admissions_now reads it there, for
    `qk admissions now` (historical issue 342). One noninteractive connection, bounded in all by budget seconds: no
    search for a renamed Mac (ssh's rediscover), which could take longer, and nothing changed there. Another Mac that
    cannot be reached in time raises Unreachable, and one whose answer is no reading Unavailable. One that did not
    answer within budget is then tried on its ssh port alone, past that budget, for the reason to say whether it is
    there (unanswered)."""
    script = host_command(Path(offload_host.__file__).read_text(),
                         json.dumps({"admissionsNow": offload_host.NOW_SCHEMA}))
    seconds = max(1, int(budget))
    options = [f"ConnectTimeout={seconds}" if option.startswith("ConnectTimeout=") else option for option in SSH]
    try:
        found = subprocess.run([*options, *moved(host), host, login(script)], env=environment(), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=budget)
    except subprocess.TimeoutExpired:
        raise Unreachable(*unanswered(host, budget)) from None
    except OSError as error:
        raise Unreachable(f"ssh to {host} could not start: {error}", "check ssh on this Mac") from None
    if found.returncode == 255:
        raise Unreachable(f"ssh could not reach {host}: {last_line(found.stderr) or 'it said nothing'}",
                          "check that it is awake and on the network")
    if len(found.stdout) > ADMISSIONS_BYTES:
        raise Unavailable(f"{host} sent {len(found.stdout)} bytes, more than a reading's {ADMISSIONS_BYTES}")
    try: answered = json.loads(last_line(found.stdout) or "")
    except (TypeError, ValueError): answered = None
    if not (isinstance(answered, dict) and answered.get("schemaVersion") == offload_host.NOW_SCHEMA
            and answered.get("state") in ("observed", "partial", "unknown") and isinstance(answered.get("reasons"), list)):
        said = (answered or {}).get("error") if isinstance(answered, dict) else None
        raise Unavailable(f"{host} did not report its admissions: "
                          + (said or f"it answered {(last_line(found.stdout) or last_line(found.stderr) or 'nothing')[:200]!r}"))
    return answered


def unanswered(host, budget):
    """The problem and fix of a Mac whose reading did not come within budget seconds: whether its ssh port still
    takes a connection (connection) tells one that is there but slow to answer, as at a high load or over a slow
    link, from one that is away (#662). Which of the two made it slow is not measured, so neither is claimed. A Mac
    reached through a proxy is not tried."""
    problem = f"{host} did not answer in {budget:g}s"
    found = connection(host, ADMISSIONS_PROBE)
    taken = next((entry["seconds"] for entry in found.get("addresses") or [] if entry["outcome"] == "connected"), None)
    if taken is not None:
        return (f"{problem}, though its ssh port took a connection in {taken:.2f} s, so it is there but busy or its "
                "link slow", f"read it again later, or see its load with `ssh {host} uptime`")
    if "unchecked" not in found: problem += ", and nothing took a connection on its ssh port either"
    return problem, "read it again once it is awake and on the network"


def paused_gate_unreachable(host, failure):
    """Count a missed reconnect only if both ssh and a fresh probe found the paused Mac silent. Unlike
    offline(), this runs while the gate is still followed. Require a known address and a specific network
    failure on every address, since a probe we cannot make is no reason to give up on the journal."""
    silent = {os.strerror(code) for code in (errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ETIMEDOUT)}
    match = re.fullmatch(r"ssh: connect to host \S+ port \d+: (.+)", failure)
    if not match or match[1] not in silent or host not in farm.resting(): return False
    try:
        addresses = connection(host, ADMISSIONS_PROBE).get("addresses")
        if not addresses or local_network_lost() and not off_local_network(host): return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    silent.add(f"no answer in {ADMISSIONS_PROBE} s")
    return all(entry["outcome"] in silent for entry in addresses)


def offline(mac, error):
    """(why the farm's Mac is away as a paused Mac may be, None), or (None, what makes it a loss, if there is more to
    say than error): the one judgment of a deliberate absence (vocaro/queuekeeper#666). error is what reading it
    raised. A Mac is offline while it is paused, nothing takes or refuses a connection on its ssh port, and no run this
    Mac sent there is still followed here. Every other failure is a loss: of a Mac in service, of one that is there
    but fails, or of one that took work with it. A process that macOS denies the local network can say nothing of a
    Mac there, and one reached through a proxy cannot be tried."""
    if mac.get("state") != farm.PAUSED or not isinstance(error, Unreachable): return None, None
    host = mac["ssh"]
    if (sent := len(running_on(host))):
        return None, f"{sent} run{'' if sent == 1 else 's'} this Mac sent there had not ended"
    try: found = connection(host, ADMISSIONS_PROBE)
    except (OSError, ValueError, subprocess.SubprocessError) as failure:
        return None, f"its ssh port could not be tried: {failure}"
    if "unchecked" in found: return None, "it is reached through a proxy, so whether it is off cannot be told"
    if any(entry["outcome"] in ("connected", os.strerror(errno.ECONNREFUSED)) for entry in found.get("addresses") or []):
        return None, "something there still answers on its ssh port, so it is not off"
    lost = local_network_lost()
    if isinstance(error, NoLocalNetwork) or lost and not off_local_network(host):
        return None, lost or "this process has no Local Network access"
    return error.problem, None


class Declined(ValueError):
    """Every Mac that could run some work declines it by its own settings (unfit): nothing runs, and no wait would
    change it."""


def environment_candidate(reading, mac, environment, guest_gui=False, parent_id=None):
    """The exact registration in a physical host's survey, or its permanent or temporary refusal."""
    from . import isolation
    request = isolation.requirement("isolation", environment)
    provider = providers.BY_KIND[request.kind]
    inventory = reading.get("environments")
    if not isinstance(inventory, dict):
        return None, Unfit(f"{mac} has no environment inventory for {request} (unregistered or older host)")
    if inventory.get("error"):
        return None, Unfit(f"{mac}'s environment inventory is unavailable: {inventory['error']}")
    if not (isinstance(inventory, dict) and type(inventory.get("version")) is int
            and inventory["version"] == offload_host.ENVIRONMENT_VERSION
            and isinstance(inventory.get("parentId"), str) and inventory["parentId"]
            and type(inventory.get("revision")) is int and inventory["revision"] >= 0
            and isinstance(inventory.get("registrations"), list)):
        return None, Unfit(f"{mac} has no compatible environment inventory for {request}")
    if parent_id is not None and inventory["parentId"] != parent_id:
        return None, Unfit(f"{mac}'s reported environment parent hardware UUID differs")
    try:
        items = [offload_host.environment_registration(item, inventory["revision"], item.get("inUse"),
                                                       item.get("uncertain")) for item in inventory["registrations"]]
    except (ValueError, AttributeError, TypeError):
        return None, Unfit(f"{mac} reported an invalid environment inventory")
    matching = [item for item in items if (item["provider"], item["profile"]) == (provider, request.profile)]
    if len(matching) != 1:
        return None, Unfit(f"{mac} has no unique registered profile for {request}")
    item = matching[0]
    contract = item["contract"]
    if offload_host.environment_mode(contract) != request.mode:
        return item, Unfit(f"{mac}'s {request.profile} uses {offload_host.environment_mode(contract)} verification; {request.mode} required")
    if not request.matches(contract):
        return item, Unfit(f"{mac}'s {request.profile} System keychain policy differs; {request} required")
    if contract["runnerProtocol"] != offload_host.ENVIRONMENT_RUNNER_PROTOCOL:
        return item, Unfit(f"{mac}'s {request} has an incompatible runner protocol")
    if guest_gui and not contract["gui"]:
        return item, Unfit(f"{mac}'s {request} lacks guest GUI capability")
    if item["paused"] or not item["verifiedAt"] or item["uncertain"] or item.get("repairPending"):
        return item, Unfit(f"{mac}'s {request} is {item['state']}")
    cost_refusal = offload_host.environment_cost_refusal(reading.get("environmentPlacement"), provider, request.profile)
    if cost_refusal:
        permanent, reason = cost_refusal
        said = f"{mac}'s {request}: {reason}"
        return item, Unfit(said) if permanent else said
    if item["state"] == "full":
        return item, f"{mac}'s {request} pool is full"
    return item, None


def unfit(reading, mac, *needs, **fits):
    """placement.unfit, judging an isolated lane's registrations by environment_candidate."""
    return placement.unfit(reading, mac, *needs, candidate=environment_candidate, **fits)


def here_unfit(whole_host=False, exclusive=False, model=False, labels=(), foreground=False, width=0,
               environment=None, guest_gui=False):
    """Why this Mac does not take the work by its own settings, read now, or None when it does (unfit). Settings
    that cannot be read raise ValueError, as a limits file admission cannot read does."""
    found = offload_host.mac_settings()
    reading = {"takes": found["takes"], "labels": found["labels"], "settingsFile": found["file"]}
    if environment is not None:
        reading.update(offload_host.environment_inventory())
        reading.update(offload_host.environment_capacity())
    return unfit(reading, HERE, whole_host, exclusive, model, labels, foreground, width,
                 environment, guest_gui)


def isolated_placement(lanes, name, *, hosts=None, here=True, target=None, screen=False,
                       read_here=None, read_there=None, limit=SETTINGS_TIMEOUT, diagnostic=False, vm_placement="either"):
    """Read eligible physical Macs, preserving the farm's order, and place the lane among them (placement.isolated).
    The logical contract has one meaning across parents, even when their resource costs differ."""
    lane = lanes[name]
    needs = lane_needs(lanes, name)
    hosts, here = placement.isolated_scope(lane, needs, hosts, here, vm_placement)
    options = {"diagnostic": True} if diagnostic else {}
    if read_here is None:
        # As a reading of another Mac says them (capacity_there): the lane's own place and later arrivals are not ahead.
        order = {"before": resources.request_started(), "own": resources.request_place()} if resources.request_place() else {}
        read_here = functools.partial(offload_host.capacity, **order, **options)
    read_there = read_there or functools.partial(capacity_there, timeout=limit, **options)
    configured = farm.read() if hosts is None or hosts else []
    parents = [mac for mac in configured if hosts is None or mac["ssh"] in hosts]
    if here: parents.append(farm.environment_parent("here"))
    parents = placement.isolated_targets(parents, target)
    active = [mac for mac in parents if placement.readable(mac)]
    readings = read_macs([mac["ssh"] for mac in active if mac["ssh"]], read_there, limit, name=lambda ssh: ssh)
    if any(mac["ssh"] is None for mac in active): readings[None] = read_here()
    return placement.isolated(lane, needs, parents, readings, wanted=target or name, screen=screen,
                              diagnostic=diagnostic, candidate=environment_candidate, judge=spare)


def wait_isolated(survey, timeout, poll=30, tell=None, places=None):
    """Wait only for transient refusals. No offer owns an environment during this survey.
    A caller must pass its original arrival to the receiver's actual admission.
    tell is called with the survey's words when the wait starts and when its reason, numbers aside, changes.
    places, an EnvironmentPlaces, holds the lane's place in the queue of each Mac the latest survey says it may."""
    deadline = time.monotonic() + timeout
    told = None
    while True:
        if processes.requested() is not None:
            raise processes.Interrupted(processes.requested(), "while waiting for isolated placement")
        found = survey()
        if found.status != BUSY or time.monotonic() >= deadline: return found
        if places is not None: places.want(found.places, found.unread)
        if tell is not None and (reason := re.sub(r"\d+", "", words := found.words())) != told:
            told = reason
            tell(words)
        processes.stoppable_sleep(min(poll, deadline - time.monotonic()), "waiting for isolated placement")


def settings_here():
    """This Mac's own settings as a capacity reading carries them (offload_host.mac_settings), or why they cannot be
    read."""
    try: found = offload_host.mac_settings()
    except ValueError as error: return str(error)
    return {"takes": found["takes"], "takesSet": found["set"], "labels": found["labels"], "settingsFile": found["file"],
            "excludes": found["excludes"], "settingsIgnored": found["ignored"]}


def read_macs(hosts, read_there, limit, *, name=farm.named):
    """Each of hosts read by read_there all at once, keyed by name: its reading, or why it could not be
    read, as Unavailable's problem says it or that it did not answer within limit seconds. The whole takes about
    the slowest read, bounded by limit, never their sum (vocaro/queuekeeper#224). Any other failure is raised."""
    found, failed = {}, []

    def read(host):
        try: found[host] = read_there(host)
        except Unavailable as error: found[host] = str(getattr(error, "problem", error))
        except BaseException as error: failed.append(error)

    # Daemon threads, so that a read that outlives the limit, bounded by its own ssh timeout, never holds qk's exit.
    # Each reads in a copy of this context, which carries the asking work's arrival and place (resources.request_order).
    threads = [threading.Thread(target=contextvars.copy_context().run, args=(read, host), name=f"qk-settings-{host}",
                                daemon=True) for host in hosts]
    for thread in threads: thread.start()
    deadline = time.monotonic() + limit
    for thread in threads: thread.join(max(0, deadline - time.monotonic()))
    if failed: raise failed[0]
    return {name(host): found[host] if host in found else f"it did not answer in {limit:g}s"
            for host in hosts}


def unplaceable_lanes(config, read_here=settings_here, read_there=None, limit=SETTINGS_TIMEOUT, *, policy=None, include_isolation=True):
    """`qk doctor`'s warning for each admitted lane that no Mac of the farm takes by its own settings (unfit): its
    labels, as a group's are its lanes' too, that no Mac has, or its kind of work, whole-host gate, exclusive work,
    model run or foreground work, that every Mac declines. Run, such a lane ends as for a misconfigured Mac (exit
    78), and a queue holds for it; this says so beforehand (vocaro/queuekeeper#224). A lane that says "here" is
    judged by this Mac's settings alone. This Mac's settings are read once (read_here) and each of the farm's Macs
    that take work now once (read_there, capacity_there), all at once and within limit seconds (SETTINGS_TIMEOUT),
    only when some lane needs something a Mac may decline. A Mac that cannot be read, or does not answer in time,
    is unknown, never one that declines: a lane that only such a Mac might take is said to run only if it does."""
    read_there = read_there or functools.partial(capacity_there, timeout=limit)
    lanes = config.get("lanes") if isinstance(config.get("lanes"), dict) else {}
    if policy:
        from . import isolation
        lanes = dict(lanes)
        for name, request in policy.items():
            if name not in lanes: continue
            own = isolation.requirement(name, lanes[name]["isolation"]) if "isolation" in lanes[name] else None
            lanes[name] = {**lanes[name], "isolation": isolation.resolve(name, own, request)._asdict()}
    readings = {}

    def macs(here_only):
        if not readings:
            readings[HERE] = read_here()
            try: hosts = farm.destinations()
            except ValueError as error: hosts, readings["the farm's other Macs"] = (), str(error)
            readings.update(read_macs(hosts, read_there, limit))
        return {HERE: readings[HERE]} if here_only else readings

    found = []
    for name, lane in sorted(lanes.items()):
        if not isinstance(lane, dict) or unadmitted(lane): continue
        here_only = bool(lane.get("here")) or any(isinstance(lanes.get(member), dict) and lanes[member].get("here")
                                                  for member in lane.get("parallel", []))
        exclusive = lane.get("resource") == "exclusive"
        needs = {**lane_needs(lanes, name), "whole_host": bool(lane.get("wholeHost")), "exclusive": exclusive}
        if "environment" in needs:
            if not include_isolation: continue
            from . import isolation
            placed = isolated_placement(lanes, name, read_here=None if read_here is settings_here else read_here,
                                           read_there=read_there, limit=limit, vm_placement=isolation.vm_policy(config)["placement"])
            found.append(f"{name}: {placed.words()}. No isolation executor is available")
            continue
        # A lane that stays here and takes the foreground runs only within its owner's window, whatever the settings.
        if here_only: needs["foreground"] = False
        kinds = [offload_host.KINDS[kind] for kind, asked in (
            ("exclusive", exclusive), ("wholeHost", needs["whole_host"] and not exclusive), ("model", needs["model"]),
            ("foreground", needs["foreground"])) if asked]
        if not kinds and not needs["labels"]: continue
        declined, unknown = [], []
        for mac, reading in macs(here_only).items():
            why = settings_reading(reading)
            if why is not None:
                unknown.append((mac, why))
                continue
            reason = unfit(reading, mac, **needs)
            if reason is None: break
            has = [label for label in reading["labels"] if isinstance(label, str)]
            declined.append(str(reason) if not needs["labels"] or "lacks the label" in reason
                            else f"{reason} (its labels: {', '.join(has) or 'none'})")
        else:
            wanted = " and ".join(filter(None, [
                f"takes {', '.join(kinds)}" if kinds else "",
                f"has the label{'s' if len(needs['labels']) > 1 else ''} {', '.join(needs['labels'])}"
                if needs["labels"] else ""]))
            where = "this Mac, where the lane says it runs," if here_only else "a Mac of the farm"
            said = [*declined, *(f"whether {mac} takes it is unknown: {why}" for mac, why in unknown)]
            fix = (f"give a Mac what the lane needs in its {offload_host.MAC_SETTINGS}"
                   + (", or `qk farm foreground NAME` for foreground work" if needs["foreground"] else "")
                   + ", or correct the lane")
            if unknown:
                found.append(f"{name}: the lane needs {where} that {wanted}, and none that could be read does, so it "
                             f"runs only if {' or '.join(mac for mac, _ in unknown)} does: {'; '.join(said)}; "
                             f"if not, {fix}")
            else:
                found.append(f"{name}: the lane needs {where} that {wanted}, and none does, so the lane cannot run: "
                             f"{'; '.join(said)}; {fix}")
    return found


def spare(reading, mac, *needs, **fits):
    """placement.spare, judging an isolated lane's registrations by environment_candidate."""
    return placement.spare(reading, mac, *needs, candidate=environment_candidate, **fits)


def retry_macs(hosts, lanes, lane, screen=False, *, vm_placement="either", eligible=None):
    """([each Mac, one of the farm's by its SSH destination and this Mac as None], why them, to follow "next on")
    that a run of lanes' lane, about to start, could use, by each Mac's capacity now as Offer.attempt reads it: the
    merge queue's settle wait before a retry reads these. hosts are the farm's Macs the lane
    may go to, in order. The Mac cannot be known for certain beforehand, since it is chosen as the run starts: of the
    Macs with spare capacity for the lane, this Mac among them, the one with the most headroom against its own CPU
    limit (headroom), and whichever admits the lane first when none has, so then each could take it. Even a Mac's spare capacity is only its reading, and it can
    still decline the offer: then another takes the run. screen says the lane needs an unlocked screen, for this run
    if not by its configuration. eligible is its Eligibility, whose last checks say which Macs cannot take it."""
    settings = lanes[lane]
    if "isolation" in settings:
        placed = isolated_placement(lanes, lane, hosts=(hosts,) if isinstance(hosts, str) else hosts, screen=screen, vm_placement=vm_placement)
        return ([placed.ready[0][2]["ssh"]] if placed.ready else placed.waiting), placed.words()
    needs = bool(settings.get("wholeHost")), settings.get("resource") == "exclusive", screen or unlocked_screen(lanes, lane)
    fits = lane_needs(lanes, lane)
    hosts = (hosts,) if isinstance(hosts, str) else tuple(hosts)
    ranking = placement.Ranking()
    for order, host in enumerate(hosts):
        name = farm.named(host)
        try: reading = capacity_there(host)
        except Unavailable as away:
            ranking.said.append(f"{name}'s capacity cannot be read: {getattr(away, 'problem', away)}")
            continue
        reason = spare(reading, name, *needs, **fits)
        ranking.judge(eligible and eligible.known(host, reading) or reason, reading, order, host, name)
    if not ranking.full and not ranking.roomy: return [None], f"this Mac, since {'; '.join(ranking.said) or NO_MAC}"
    reading = offload_host.capacity()
    here = (f"this Mac's capacity cannot be read: {reading['error']}" if reading.get("error")
            else spare(reading, HERE, *needs, **fits))
    if eligible and not isinstance(here, Unfit): here = eligible.known(None, reading) or here
    ranking.here(here, reading, len(hosts), HERE)
    return placement.retry_choice(lane, ranking, here)


def pressure_there(host):
    """Another Mac's pressure as resources.pressure gives this Mac's, judged by resources.judged with the
    limit it sets there (offload_host.pressure), and its one-minute load, None when unavailable, which the merge
    queue logs beside it: what the merge
    queue's settle wait reads before a lane's retry that could use it (retry_macs). Another Mac that cannot be reached,
    or that does not answer with its reading, raises Unavailable, and the wait reads this Mac instead."""
    answered, busy = reading_there(host)
    load = answered.get("load")
    load = load if isinstance(load, (int, float)) else None
    return resources.judged(busy, answered["busyLimit"], lambda: answered.get("memory"),
                            limit_words(answered, "busyLimit", answered["busyLimit"], host)), load


def reading_there(host, health=False):
    """(offload_host's pressure answer from another Mac, its CPU busy share in percent or None when unavailable),
    or Unavailable when the Mac cannot be reached or does not answer with its busy limit. With health, the answer
    also carries its host_health reading under health, which a toolkit there older than it leaves out."""
    answered = ask(host, {"pressure": True, **({"health": True} if health else {})}, timeout=CENSUS_TIMEOUT)
    if not isinstance(answered, dict) or not isinstance(answered.get("busyLimit"), (int, float)):
        why = answered.get("error") if isinstance(answered, dict) and answered.get("error") else f"it answered {answered!r}"
        raise Unavailable(f"{host} did not report its CPU busy share: {why}")
    busy = answered.get("cpuBusy")
    return answered, busy if isinstance(busy, (int, float)) and not isinstance(busy, bool) else None


def busy_there(host):
    """(another Mac's CPU busy share in percent, None when unavailable; the busy limit it sets there): what the merge
    queue records beside a gate's wall time when the gate ran there. Unavailable as
    pressure_there raises it."""
    answered, busy = reading_there(host)
    return busy, float(answered["busyLimit"])


def dispatched(root, name, since):
    """Another Mac that ran the newest dispatch of name from root that started at or after since, an epoch
    time, or None when none did: the merge queue's record of where a lane it ran gave no verdict. A dispatch's
    directory is named for the second it started (execute); one that only prepared, whose receipt says so,
    ran nothing there. A lost dispatch records its destination beside the log."""
    return dispatch(root, name, since)[1]


def dispatch(root, name, since, pid=None):
    """(the directory of the newest dispatch of name from root that started at or after since and ran on the second
    Mac, that Mac), or (None, None): dispatched, with the directory whose run.log holds what the lane printed there.
    With pid, only a dispatch that process sent, whose directory execute names for it: two runs of one lane from one
    checkout side by side each send their own, and the newest since one began may be the other's
    (vocaro/queuekeeper#9)."""
    try: runs = sorted((Path(root) / ".build/queuekeeper/remote" / DISPATCHES / name).iterdir(), reverse=True)
    except OSError: return None, None
    for run in runs:
        try: started = calendar.timegm(time.strptime(run.name[:16], "%Y%m%dT%H%M%SZ"))
        except ValueError: continue
        if started < int(since): return None, None
        if pid is not None and run.name[16:].split(".")[0] != f"-{pid}": continue
        try: receipt = json.loads((run / "source.json").read_text())
        except FileNotFoundError:
            try: host = (run / DISPATCH_HOST).read_text().strip()
            except (OSError, ValueError): host = ""
            if host: return run, host
            receipt = {}
        except (OSError, ValueError): continue
        if not isinstance(receipt, dict) or receipt.get("stage") == "preparation": continue
        if receipt.get("host"): return run, receipt["host"]
        try: return run, configured()
        except ValueError: return None, None
    return None, None


def reap_request(root):
    """What a dispatch from root asks of offload_host.reap: the project's pool, besides those the second
    Mac's checkouts name."""
    pool = plugins.DEVICES.pool(root)
    return {"pools": [pool] if isinstance(pool, str) and pool else []}


def census_command(advertise=None, reap=None, update=None, stop_leftovers=True, siblings=None):
    """Another Mac's command that prints offload_host.leftovers, the census of what runs left
    running there, as its last line; with advertise, paths of repositories relative to the home
    there, it has each name the commits its checkouts hold, and says which, and its Git's version
    (offload_host.advertise); with reap, offload_host.reap's arguments, it first shuts down the stale pool
    simulators the census finds, and says which, and stops the leftovers it proves an ended run's, or with
    stop_leftovers false only lists them (offload_host.stop_leftovers); with update, update_request's, it
    fast-forwards another Mac's own toolkit checkout when it can, and says what became of it
    (offload_host.update_toolkit); with siblings, sibling_requests', it does the same for each folder a project's
    plugins load from, which that Mac links beside a dispatched checkout."""
    request = {"leftovers": ROOT, **({"advertise": list(advertise)} if advertise else {}),
               **({"reap": reap} if reap is not None else {}), **({"toolkitCheckout": update} if update else {}),
               **({"siblingCheckouts": siblings} if siblings else {}),
               **({} if stop_leftovers else {"leftoverStops": "list"})}
    return host_command(host_program(extended=reap is not None), json.dumps(request))


def update_request(want=True):
    """What a connection asks of offload_host.update_toolkit on another Mac: its own
    toolkit checkout, and with want, the commit this Mac's origin/main names, which spares the fetch there when
    that checkout holds it already. Without want, or when this Mac names none, it fetches."""
    request = {"path": offload_host.TOOLKIT_CHECKOUT, "root": ROOT}
    if want:
        try: request["want"] = git(TOOLKIT_ROOT, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}")
        except (RuntimeError, OSError, subprocess.SubprocessError): pass
    return request


def sibling_requests(root):
    """Ask another Mac's shared checkouts of floating siblings to follow origin/main.
    offload_host.place_siblings fetches exact revisions without moving those shared checkouts."""
    requests = []
    held = pins.held() or {}
    for name, entry in sibling_declarations(root).items():
        if isinstance(entry, dict) or "revision" in held.get(name, {}): continue
        request = {"path": f"Development/{name}", "root": ROOT}
        here = (git_state.main_checkout(root) or Path(root)).resolve().parent / name
        try: request["want"] = git(here, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}")
        except (RuntimeError, OSError, subprocess.SubprocessError): pass
        requests.append(request)
    return requests


def toolkit_line(host, found, what="toolkit checkout"):
    """What is said of offload_host.update_toolkit's answer from host, and whether it is the owner's to decide:
    (None, False) for a checkout already current, one at a release tag, which the owner moves to the next release
    (vocaro/queuekeeper#351), or one another connection is updating; (line, False) for one it updated;
    (line, True) for one it left as it is, or could not update, and why."""
    if not isinstance(found, dict) or found.get("state") in ("current", "release", "busy"): return None, False
    path = found.get('path') or offload_host.TOOLKIT_CHECKOUT
    where = f"{host}'s {what} {path if os.path.isabs(path) else '~/' + path}"
    if found.get("state") == "updated":
        count = found.get("behind")
        return (f"updated {where} from {str(found.get('head'))[:12]} to {str(found.get('to'))[:12]}, "
                f"{count} commit{'s' * (count != 1)} of origin/main"), False
    at = f" at {found['head'][:12]}" if found.get("head") else ""
    return (f"left {where}{at} as it is: {found.get('reason') or 'it gave no reason'}. queuekeeper fast-forwards it to "
            "origin/main only on main, clean, with no commit of its own and nothing running from it; the owner "
            "decides what becomes of it"), True


def update_there(host, siblings=()):
    """offload_host.update_toolkit's answer from host, for `qk doctor` (cli.fix_hosts), which fetches whatever
    this Mac's origin/main says; one that cannot be had is an answer of state unchecked, saying why. With it,
    which of siblings, the folders a project's plugins load from (config.sibling_folders), host has no checkout
    of (offload_host.missing_siblings), asked on the same connection (vocaro/queuekeeper#117): a list, or None when
    none were asked of or host did not say."""
    request = {"toolkitCheckout": update_request(want=False), **({"siblingFolders": list(siblings)} if siblings else {})}
    try:
        answered = ask(host, request, timeout=CENSUS_TIMEOUT + offload_host.UPDATE_SECONDS)
    except Unavailable as error:
        return {"state": "unchecked", "reason": str(error)}, None
    found = answered.get("toolkitCheckout") if isinstance(answered, dict) else None
    missing = answered.get("missingSiblings") if isinstance(answered, dict) and siblings else None
    found = found if isinstance(found, dict) else {"state": "unchecked", "reason": f"it answered {answered!r}"}
    bare = answered.get("bareSiblings") if isinstance(answered, dict) and siblings else None
    if isinstance(bare, list) and bare: found = {**found, "bareSiblings": bare}
    return found, missing if isinstance(missing, list) else None


def sibling_origin(root, name):
    """The origin this Mac's checkout of name names, shell-quoted, or None when it names none another Mac can reach."""
    here = (git_state.main_checkout(root) or Path(root)).resolve().parent / name
    try: origin = git(here, "remote", "get-url", "origin")
    except (RuntimeError, OSError, subprocess.SubprocessError): return None
    return shlex.quote(origin) if origin and not offload_host.local_url(origin) else None


def sibling_clone(root, name):
    """How another Mac's own checkout of name, a folder beside the project at root that its plugins load
    from, is made by hand: a `git clone` of the origin this Mac's checkout of it names, run there."""
    here = (git_state.main_checkout(root) or Path(root)).resolve().parent / name
    target = '"${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/"' + shlex.quote(name)
    try: origin = git(here, "remote", "get-url", "origin")
    except (RuntimeError, OSError, subprocess.SubprocessError): origin = ""
    if origin and not offload_host.local_url(origin): return f"git clone {shlex.quote(origin)} {target}"
    return f"git clone of the repository this Mac's {here} comes from, into {target}"


def sibling_sources(root, names):
    """For each of names, folders beside the project at root: (name, the command that makes it by hand (sibling_clone),
    its origin as this Mac's checkout names it, or None, and why setup sends no clone of it to another Mac, or None)."""
    beside, found = (git_state.main_checkout(root) or Path(root)).resolve().parent, []
    for name in names:
        by_hand = sibling_clone(root, name)
        try: origin = git(beside / name, "remote", "get-url", "origin")
        except (RuntimeError, OSError, subprocess.SubprocessError): origin = ""
        unsent = None
        if not origin: unsent = "this Mac has no checkout of it that names an origin"
        elif offload_host.local_url(origin): origin, unsent = None, "its origin here is a folder of this Mac"
        elif re.match(r"(?i)https?://[^/]*@|[a-z+]+://[^/@]*:[^/@]*@", origin):
            # A token or password in the URL would be written into that Mac's log and the new checkout.
            origin, unsent = None, "its origin here holds a credential"
            by_hand = f"a git clone of it at {name} in the checkout directory"
        found.append((name, by_hand, origin or None, unsent))
    return found


def read_census(found):
    """The census that a finished command's output ends with, and None; or None and why it is missing."""
    try:
        census = json.loads(last_line(found.stdout))
    except (TypeError, ValueError):
        return None, f"exit {found.returncode}: {last_line(found.stderr) or 'no output'}"
    if not isinstance(census, dict) or not isinstance(census.get("leftovers"), list):
        return None, census.get("error") if isinstance(census, dict) else f"it answered {census!r}"
    return census, None


def leftover_census(host):
    """Another Mac's census of leftover processes, read in its login shell as a run there reads
    it, and None; or None and why it is missing. Another Mac that cannot be reached raises; any
    other failure of the census is only reported, since it stops nothing."""
    attempt = asleep()
    try:
        found = ssh(host, census_command(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=CENSUS_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, f"it did not answer in {CENSUS_TIMEOUT}s"
    except OSError as error:
        raise unreachable(host, str(error)) from None
    if found.returncode == 255: raise unreachable(host, found.stderr, attempt)
    return read_census(found)


def reap_there(host, request, stop_leftovers=True):
    """offload_host.reap's report from another Mac, by the census's connection, with stop_leftovers as
    census_command takes it. A failure of any kind is the report's problem: nothing there was stopped that it
    does not name."""
    empty = {"stopped": [], "failed": [], "skipped": [], "eligible": [], "kept": [], "dryRun": request.get("dry_run")}
    try:
        found = ssh(host, census_command(reap=request, stop_leftovers=stop_leftovers), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=CENSUS_TIMEOUT + offload_host.REAP_SECONDS + offload_host.STOP_SECONDS)
    except subprocess.TimeoutExpired:
        return {**empty, "problem": f"it did not answer in "
                                    f"{CENSUS_TIMEOUT + offload_host.REAP_SECONDS + offload_host.STOP_SECONDS}s"}
    except OSError as error:
        return {**empty, "problem": str(error)}
    report = final_object(found).get("reap")
    if isinstance(report, dict): return report
    return {**empty, "problem": f"exit {found.returncode}: {last_line(found.stderr) or 'no output'}"}


def reap_lines(where, report, listing=True, held=False):
    """What is said of offload_host.reap's report for a Mac: each stop, failure, release and problem, and with
    listing, what it found and left running, as `qk apple simulator-pool reap` prints them. Nothing when it found
    nothing. A held entry whose process is gone is named with listing or held, and otherwise only when this
    reap stopped its simulator; its recover command runs on where unless where is HERE."""
    if not isinstance(report, dict): return []
    item_line = lambda item: f"{item['name']} ({item['udid']}), PID {item['pid']}"
    lines = [f"on {where}, stopped {item_line(item)}: {item['reason']} ({offload_host.REAP_LOG})" for item in report.get("stopped", [])]
    lines += [f"on {where}, failed to stop {item_line(item)}, which is not tried again in this run: {item['error']}"
              for item in report.get("failed", [])]
    lines += [f"on {where}, did not stop {item_line(item)}: {item['hold']}" for item in report.get("skipped", [])]
    if report.get("problem"):
        lines.append(f"on {where}, stopped no further simulator: {report['problem']}")
    if listing:
        lines += [f"on {where}, would stop {item_line(item)}: {item['reason']}" for item in report.get("eligible", [])]
        lines += [f"on {where}, keeps {item_line(item)}: {item['hold']}" for item in report.get("kept", [])]
    lines += [f"on {where}, {offload_host.released_line(item)}" for item in report.get("released", [])]
    # The leftovers it stopped as an ended run's, and those it kept with the evidence missing (stop_leftovers).
    found = report.get("processes") if isinstance(report.get("processes"), dict) else {}
    named = lambda item: f"PID {item['pid']}, started {item['start']} ({item.get('executable') or item['command']})"
    lines += [f"on {where}, stopped {named(item)}" + (", which had ended before SIGTERM" if item.get("ended") else "")
              + f": {item['reason']} ({offload_host.STOP_LOG})" for item in found.get("stopped", [])]
    lines += [f"on {where}, failed to stop {named(item)}, which is not tried again in this run: {item['error']}"
              for item in found.get("failed", [])]
    lines += [f"on {where}, did not stop {named(item)}: {item['hold']}" for item in found.get("kept", [])]
    if found.get("problem"): lines.append(f"on {where}, stopped no leftover process: {found['problem']}")
    # Only a dry run, or `qk doctor`'s listing, has any: said whatever the listing.
    lines += [f"on {where}, would stop {named(item)}: {item['reason']}" for item in found.get("eligible", [])]
    # Before a dispatch, only an entry whose simulator this reap stopped; a listing names every one.
    stopped = {item["udid"] for item in report.get("stopped", [])}
    # One not yet due is named only by a listing: most are a take's, which its session still holds.
    lines += [f"on {where}, {offload_host.recoverable_line(item, None if where == HERE else where, toolkit=TOOLKIT_ROOT)}"
              for item in report.get("recoverable", [])
              if listing or not item.get("early") and (held or str(item.get("device") or "").upper() in stopped)]
    return lines


def device_users(host, udid, since):
    """What on another Mac may still use the physical device a run there was given, since the
    epoch time since, as lines to show; none when nothing does (offload_host.device_users). A second
    Mac that cannot be reached or does not answer raises, and a recovery waits for it."""
    request = json.dumps({"device": {"udid": udid, "root": ROOT, "since": since}})
    attempt = asleep()
    try:
        found = ssh(host, host_command(Path(offload_host.__file__).read_text(), request),
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CENSUS_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Unavailable(f"{host} did not list its processes in {CENSUS_TIMEOUT}s") from None
    except OSError as error:
        raise unreachable(host, str(error)) from None
    if found.returncode == 255: raise unreachable(host, found.stderr, attempt)
    census, missing = read_census(found)
    if census is None: raise Unavailable(f"{host} did not list its processes: {missing}")
    return ([f"PID {row['pid']}, started {row['start']}, names {udid}: {row['command']}" for row in census["naming"]]
            + [f"PID {row['pid']}, started {row['start']} since the run did, left over from a run: {row['command']}"
               for row in census["leftovers"]])


def leftover_lines(host, census, missing):
    """What `qk remote` prints of the census before it sends work: nothing when no process is left over."""
    if census is None: return [f"could not list the processes left over from runs on {host}: {missing}"]
    lines = [f"on {host}, {item}" for item in census.get("unchecked", [])]
    rows = census["leftovers"]
    if rows:
        lines.append(f"{host} runs {len(rows)} process{'es' if len(rows) > 1 else ''} left over from runs, which no "
                     f"live run or admission there accounts for. These are still running. A session may stop a process "
                     f"after independently proving it belongs to ended work and no active run or shared service "
                     f"depends on it. Retain identity, start time, command line, ownership and dependency evidence. "
                     f"Recheck identity and ownership immediately before stopping and report the action and outcome. "
                     f"If attribution or dependencies remain uncertain, ask the owner before stopping. "
                     f"Use `qk apple simulator-pool reap` for stale pool simulators. See "
                     f"Processes left over from runs in the user guide:")
    for row in rows:
        written = row.get("written")
        rate = f", {disk.human(written / row['seconds'])}/s since it started" if written and row.get("seconds") else ""
        where = {"checkout": "a checkout", "temporary directory": "the temporary directory"}.get(
            row["place"], f"simulator {row.get('simulator') or 'with no device named'}")
        lines += [f"  PID {row['pid']}, parent {row['parent']}, started {row['start']}, has written "
                  f"{'an unknown amount' if written is None else disk.human(written)}{rate}, from {where}: {row['path']}",
                  f"    {row['command']}"]
        descendants = row.get("descendants") or []
        if descendants:
            most = descendants[0]
            total = sum(descendant["written"] or 0 for descendant in descendants)
            amount = "" if most["written"] is None else f" ({disk.human(most['written'])})"
            lines.append(f"    and {len(descendants)} descendant{'s' if len(descendants) > 1 else ''}, which have written "
                         f"{disk.human(total)}, the most PID {most['pid']}{amount}: {most['command']}")
    return lines


def ssh_settings(host):
    """What `ssh -G` says ssh would use to reach host, by lowercase keyword; empty when it says nothing."""
    try:
        found = subprocess.run(["ssh", "-G", host], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=10, env=environment())
    except (OSError, subprocess.SubprocessError):
        return {}
    settings = {}
    for line in found.stdout.splitlines() if found.returncode == 0 else []:
        key, _, value = line.strip().partition(" ")
        settings.setdefault(key.lower(), value.strip())
    return settings


def ssh_target(host, settings):
    """The name, port and AddressFamily ssh connects to host with, by its settings (ssh_settings): the new name of
    another Mac that was found renamed (rediscover)."""
    name = RENAMED[host]["to"] if host in RENAMED else settings.get("hostname") or host
    port = int(settings["port"]) if settings.get("port", "").isdigit() else 22
    return name, port, settings.get("addressfamily") or "any"


def reach(address, family, timeout):
    """The seconds a TCP connection to address took and None, or the seconds spent and why none was made."""
    started = time.monotonic()
    with socket.socket(family, socket.SOCK_STREAM) as attempt:
        attempt.settimeout(timeout)
        try:
            attempt.connect(address)
        except socket.timeout:
            return time.monotonic() - started, f"no answer in {timeout} s"
        except OSError as error:
            return time.monotonic() - started, error.strerror or str(error)
    return time.monotonic() - started, None


def address_name(family, address):
    """An address as ssh -v names it, with a link-local IPv6 address's interface."""
    name = address[0]
    if family == socket.AF_INET6 and "%" not in name and len(address) > 3 and address[3]:
        with contextlib.suppress(OSError): name += "%" + socket.if_indextoname(address[3])
    return name


def connection(host, timeout=CONNECT_TIMEOUT):
    """How ssh connects to host, as `qk doctor` reports it: the name and port `ssh -G` gives, and the
    addresses that name resolves to under its AddressFamily, in the order ssh tries them. Each is
    connected to in turn, as ssh does, for at most timeout seconds, until one answers; ssh tries none
    after that one. A host reached through a proxy is not measured, and unchecked says so; a name that
    does not resolve is reported in unresolved. Another Mac found renamed is measured under its new
    name (rediscover)."""
    settings = ssh_settings(host)
    name, port, family = ssh_target(host, settings)
    found = {"hostname": name, "port": port, "addressFamily": family}
    proxy = next((settings[key] for key in ("proxyjump", "proxycommand") if settings.get(key, "none") != "none"), None)
    if proxy is not None:
        found["unchecked"] = f"how ssh connects to {host}, which it reaches through {proxy}"
        return found
    try:
        resolved = socket.getaddrinfo(name, port, FAMILIES.get(family, socket.AF_UNSPEC), socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        found["unresolved"] = str(error)
        return found
    found["addresses"], answered = [], False
    for kind, _type, _protocol, _canonical, address in resolved:
        entry = {"address": address_name(kind, address)}
        if answered:
            entry["outcome"] = "not tried: ssh connects to the one before it"
        else:
            seconds, failure = reach(address, kind, timeout)
            answered = failure is None
            entry.update(seconds=round(seconds, 3), outcome=failure or "connected")
        found["addresses"].append(entry)
    return found


def slow_connection(host, found, timeout=CONNECT_TIMEOUT):
    """The error `qk doctor` reports when the first addresses ssh tries for host do not answer and keep
    each connection waiting before a later one does, as the build host's link-local IPv6 address did,
    10 s for each connection, until 2026-10-27; or None."""
    tried = [entry for entry in found.get("addresses") or [] if "seconds" in entry]
    if len(tried) < 2 or tried[-1]["outcome"] != "connected": return None
    dead, used = tried[:-1], tried[-1]
    if sum(entry["seconds"] for entry in dead) < 1: return None  # Refused at once, as ssh moves on at once.
    ipv6 = ":" in used["address"]
    if all((":" in entry["address"]) != ipv6 for entry in dead):
        fix = (f"add `AddressFamily {'inet6' if ipv6 else 'inet'}` under `Host {host}` in ~/.ssh/config, so ssh tries "
               f"only {'IPv6' if ipv6 else 'IPv4'}, or make the {'IPv4' if ipv6 else 'IPv6'} addresses answer")
    else:
        fix = f"make those addresses answer, or name in `Host {host}` in ~/.ssh/config a HostName that resolves to one that does"
    plural = len(dead) > 1
    waits = "; ".join(f"{entry['address']}, {entry['outcome']} ({entry['seconds']:.1f} s)" for entry in dead)
    return (f"ssh tries {len(dead)} address{'es' if plural else ''} of {found['hostname']} that {'do' if plural else 'does'} "
            f"not answer before {used['address']}, which answered in {used['seconds']:.2f} s: {waits}. So each "
            f"connection to {host}, several in every run, first waits up to ConnectTimeout's {timeout} s for "
            f"{'each' if plural else 'it'}, and an ssh without ConnectTimeout, such as a plain `ssh {host}`, waits out "
            f"the system's TCP connection timeout; to fix it, {fix}")


def keeps_device_record(keeper, host):
    """Whether keeper, the farm's Mac that keeps the device record (farm.device_record), is the Mac host reaches."""
    return keeper is not None and (keeper["ssh"] == host or keeper["name"].lower() == farm.named(host).lower())


def device_keeping(host, here):
    """The name of the Mac whose device record a run on host defers physical devices to, and the command that makes
    host's record defer them: this Mac, here, unless the farm names another keeper (farm.device_record), and
    neither when host is the keeper, whose own record holds them (the owner's decision, 2026-11-27,
    vocaro/queuekeeper#211)."""
    try:
        keeper = farm.device_record()
    except ValueError as error:
        raise Unavailable(str(error)) from None
    if keeps_device_record(keeper, host): return None, []
    name = keeper["name"] if keeper else here
    return name, plugins.DEVICES.remote_setup(name)


def compare_device_records(report, host, here, there):
    """Add to `qk doctor`'s report what the Macs' device records say of physical devices, which only the keeper's
    record holds: this Mac's unless the farm names another (farm.device_record). The keeper's record defers them to
    no Mac, and every other Mac's defers them to the keeper and holds none."""
    fix = "which Mac's record holds physical devices is the owner's decision"
    ours, theirs = here.get("deviceRecord") or {}, there.get("deviceRecord") or {}
    for side, found in [("this Mac", ours), (host, theirs)]:
        if found.get("error"): report["unchecked"].append(f"{side}'s device record {found.get('path')}: {found['error']}")
    try:
        keeper = farm.device_record()
    except ValueError as error:
        report["errors"].append(str(error))
        return
    kept_there = keeps_device_record(keeper, host)
    # The name each record defers to: the keeper's, which is this Mac's own name when this Mac keeps it.
    wanted = keeper["name"] if keeper else here.get("name")
    if keeper is None and ours.get("deferredTo"):
        report["errors"].append(
            f"this Mac's device record defers physical devices to {ours['deferredTo']}, so it refuses the paired "
            f"devices that only it should hold; {fix}, and `devices defer --end` here restores it")
    elif keeper is not None and not ours.get("error") and ours.get("deferredTo") != wanted:
        said = f"to {ours['deferredTo']}" if ours.get("deferredTo") else "to no Mac"
        replace = " --replace" if ours.get("deferredTo") else ""
        report["errors"].append(
            f"this Mac's device record defers physical devices {said}, but the farm names {wanted} as the Mac whose "
            f"record keeps them (`qk farm device-record`), so a device could be reserved in both; "
            f"`devices defer {wanted}{replace}` here makes it {wanted}")
    if keeper is not None and ours.get("physical"):
        report["errors"].append(
            f"this Mac's device record holds the physical device of {', '.join(ours['physical'])}, which only "
            f"{wanted}'s record may hold; release or recover it here")
    if theirs.get("physical") and not kept_there:
        holder = "this Mac" if keeper is None else wanted
        report["errors"].append(
            f"{host}'s device record holds the physical device of {', '.join(theirs['physical'])}, which only "
            f"{holder}'s record may hold, so qk remote refuses every run there; release or recover it there")
    if kept_there:
        if theirs.get("deferredTo"):
            report["errors"].append(
                f"{host}'s device record defers physical devices to {theirs['deferredTo']}, but the farm names it as "
                f"the Mac whose record keeps them (`qk farm device-record`), so no record holds them; {fix}, and "
                "`devices defer --end` there restores it")
        return
    if theirs.get("deferredTo") not in (None, wanted):
        mac = "this Mac" if keeper is None else "the farm's keeper"
        report["errors"].append(
            f"{host}'s device record defers physical devices to {theirs['deferredTo']}, not {mac} "
            f"({wanted}), so qk remote refuses every run there; {fix}, and `devices defer "
            f"{wanted} --replace` there makes it {wanted}")
    if not theirs.get("error") and theirs.get("deferredTo") is None:
        report["unchecked"].append(f"whether {host}'s device record refuses physical devices: it defers them to no "
                                   "Mac until the next qk remote run there")


def python_crash_notes(hosts):
    """Human-readable observations, separate from doctor's errors and its verdict."""
    notes = []
    for host, census in hosts.get("pythonCrashes", {}).items():
        label = "this Mac" if host == "local" else host
        for report in census.get("reports", []):
            frames = "; ".join(str(frame.get("symbol") or frame.get("imageOffset") or "unknown frame")
                               for frame in report.get("frames", [])) or "no frames recorded"
            notes.append(f"Python crash on {label}: {report.get('path', 'unknown path')}, "
                         f"{report.get('time') or 'unknown time'}, {report.get('signal') or 'unknown signal'}, "
                         f"parent {report.get('parentProcess') or 'unknown'}; {frames}")
        notes += [f"Python crash reports on {label}: {note}" for note in census.get("notes", [])]
    return notes


def qk_path_notes(hosts):
    """A note for a farm Mac whose login PATH has no `qk` (vocaro/queuekeeper#480). Not an error: work sent there runs a
    bare `qk` as the toolkit sent with it. Only a Mac whose toolkit reports its PATH is noted."""
    there = hosts.get("remote") or {}
    if "qkOnPath" not in there or there["qkOnPath"]: return []
    return [f"{hosts['host']} has no `qk` on its login PATH; `qk remote admit -- qk ...` still runs it there, as the "
            "toolkit sent, but a command typed on that Mac needs `python3 tools/install-checkout.py` run there in its "
            "Queuekeeper checkout"]


def zsh_notes(compared):
    """A note for each Mac whose zsh lacks a line of offload_host.ZSH_LINES: advice, since the lines also change the
    owner's own shells. A Mac that was not reached, or whose shell is not zsh, has none."""
    here = compared[0].get("local") or {}
    macs = [("this Mac", "here", here["zshLacks"] if "zshLacks" in here else offload_host.zsh_lacks())]
    macs += [(hosts["host"], hosts.get("name") or hosts["host"], hosts["remote"].get("zshLacks"))
             for hosts in compared if hosts.get("remote")]
    return [f"zsh on {mac} lacks {len(lacks)} of {len(offload_host.ZSH_LINES)} settings without which a command that an "
            f"agent wrote for bash can hang; `qk farm setup {name} --zsh-lines` adds them to ~/.zshenv there, which "
            "also changes your own terminals and scripts on that Mac (\"zsh settings for agents\" in the user guide)"
            for mac, name, lacks in macs if lacks]


def compare_hosts(host=None, *, timing_project=None):
    """Compare this Mac with one farm Mac for `qk doctor`, with optional plugin inventory checks.

    An unreachable Mac is unchecked, so work can keep running here. A refusal to log in, slow first
    address, or conflicting physical device record is an error. Leftover processes are listed without
    treating them as errors. Plugins compare the inventories before doctor applies optional repairs.
    """
    host = host or configured()
    report = {"host": host, "name": farm.named(host) if host else None, "errors": [], "unchecked": [],
              "pythonCrashes": {"local": offload_host.python_crash_reports()}}
    if host is None:
        report["unchecked"].append(f"{NO_MAC}, so this Mac was compared with none")
        return report
    # Measured first, so that it also says why another Mac that cannot be reached is not.
    reached = report["connection"] = connection(host)
    if reached.get("unchecked"): report["unchecked"].append(reached["unchecked"])
    slow = slow_connection(host, reached)
    if slow: report["errors"].append(slow)
    developer = developer_directory()
    here = report["local"] = offload_host.toolchain(developer)
    try:
        reachable(host, reached)
        if host in RENAMED: report["errors"].append(f"{host} was renamed from {RENAMED[host]['from']} to "
                                                    f"{RENAMED[host]['to']}, which queuekeeper finds again in each run; "
                                                    f"{renamed_fix(host)}")
        there = report["remote"] = survey(host, developer, timing_project=timing_project)
        report["pythonCrashes"][host] = there.get("pythonCrashes", {"notes": ["host did not report Python crashes"]})
    except Unreachable as away:
        if UNANSWERED is not None and not getattr(away, "answered", False): UNANSWERED.setdefault(host, time.monotonic())
        report["unchecked"].append(f"{host}, which cannot be reached, so work runs on this Mac until it can: "
                                   f"{away.problem}")
        # This Mac's side is still reported.
        read_inventories(report, host, developer)
        return report
    except Misconfigured as problem:
        report["errors"].append(str(problem))
    else:
        try:
            census, missing = leftover_census(host)
        except Misconfigured as problem:
            census, missing = None, problem.problem
        if census is None:
            report["unchecked"].append(f"the processes left over from runs on {host}, which it did not list: {missing}")
        else:
            report["leftovers"] = census["leftovers"]
            report["unchecked"] += [f"on {host}, {item}" for item in census.get("unchecked", [])]
        compare_device_records(report, host, here, there)
    read_inventories(report, host, developer)
    for compare in plugins.HOST_INVENTORY_CHECKS: compare(report, developer)
    return report


def read_inventories(report, host, developer):
    """Each plugin's inventory of this Mac and, when another Mac answered, of that Mac (plugins.HOST_INVENTORY_READS),
    added to the report's local and remote records."""
    for read in plugins.HOST_INVENTORY_READS:
        try:
            read(report, developer)
        except Unreachable as away:
            if UNANSWERED is not None and not getattr(away, "answered", False):
                UNANSWERED.setdefault(host, time.monotonic())
            report["unchecked"].append(f"{host}'s inventory a plugin reads, which cannot be reached: {away.problem}")
        except Misconfigured as problem:
            report["errors"].append(str(problem))
