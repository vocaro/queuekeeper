"""Heavy-work admission interoperating with the existing PDF slot locks.

Admission records each job it admits in a guard, named by ExampleProject's former host gate lock:
QUEUEKEEPER_GATE_LOCK_FILE, `/tmp/queuekeeper-gate-suite.lock` by default, with `.warm-push-guard`
appended. ExampleProject's gate checks an inherited admission against that path, and tests isolate
admission by redirecting it; admission takes no lock there (#25). Exclusive work holds every old
PDF slot. A deadline is never a release. An owner whose process has ended, or that admission
cannot confirm still runs, loses its entry and its slots at the next attempt, which stops what is
left of it first (vocaro/queuekeeper#23).

HEAVY_SLOTS jobs are admitted while no exclusive request waits and the CPU's busy share is under
the host's limit, and the first of them whatever it reads, so that a host with nothing admitted
always admits one (Admission._over_limit, vocaro/queuekeeper#211). More, up to
HEAVY_SLOTS_MAX, are admitted one at a time while the CPU's busy share and memory pressure show
spare capacity: a fixed count left the host idle behind jobs waiting on simulators, while ten
unqueued builds starved watchdogd until the kernel panicked (2026-10-14). The busy share is the
part of the CPU's time, over about the last BUSY_WINDOW seconds, spent outside idle. It replaced
the one-minute load average, which on a Mac running simulators counts their many daemons' brief
wake-ups: another Mac read a load of 27 to 66 against a limit of 7.5 while its CPU was up to
half idle, and its extra slots opened almost only when it was idle anyway. Admission cannot
preempt a job that becomes heavy later. A whole-host lane, a gate that runs a project's suites
side by side, takes every guaranteed slot, so that two such lanes never run on one Mac at once
(two ExampleLibrary gates at once put a 10-core Mac at a load of 719 on 2026-11-04, #168), and while it
runs no other heavy work is admitted beside it, not even beyond them: a gate's load dips between
its phases, and another project's gate that squeezed in on 2026-11-05 left it unmeasured (#196).
Each limit can be set for a host in its limits file,
admission-limits.json beside the admission log, which every process there reads, as a number or
as a share of the cores; a limit's environment variable overrides it for one process. Without
the file the defaults stand (#49).

All requests queue in arrival order. Exclusive work waits for earlier ordinary requests as well
as work already running; later ordinary work waits behind it. While heavy jobs kept
taking freed slots, exclusive gates waited for hours (October 2026). A whole-host request joins
the same queue: exclusive and whole-host requests behind it wait their turn, and other heavy work
takes no guaranteed slot while it waits, only a slot beyond them, so that the guaranteed slots
drain toward it rather than a steady stream of heavy jobs keeping one busy for good (#174).
Admitted, exclusive work holds every slot and waits, bounded, for the CPU's busy share to read quiet before its
command starts, and tells the command what it read: the work it waited out still shows in every trailing measure
of the Mac (Admission._quiet, vocaro/queuekeeper#121).

A generative-model run takes one heavy slot and the host's model lock, an flock on `model` in
the slot directory, both or neither: two model runs exclude each other while builds and tests
run beside them. One model workload per machine is a limit of the hardware: two processes
driving one Mac's on-device model both stalled. Exclusive work holds the model with the host.

Each admission appends a line to the host's admission log, and its end another, so that an audit
can count admissions, waits and holds instead of guessing (#46); `qk admissions log` summarizes it.
A request that waited says why, which an audit could only infer from the holders logged beside it
(#49): how many of its attempts each kind of refusal refused, and the busy share, load and memory pressure
read; the load is kept for audits beside the busy share, though it no longer refuses.
Its waiting message names the limit that refused it and the limit's value, beside what it read.

Beside its guard entry, each admission keeps a process record: what supervision in the owner's
process, the toolkit's or a caller's own, saw of each command, its processes with their starts and
the process groups and sessions they used, appended at each sample that sees something new. Once
the owner has ended, `qk admissions recover` runs the end-of-run census against that record and
removes the entry only when nothing of an unsettled command still runs (#61). An entry without a
record is left for a check by hand, and `qk admissions remove`, which no allow rule matches, removes it once nothing
its owner may have started is found running. Admission writes the record's first line as it adds the entry, so that an
owner killed before its first command leaves a record too, and recovery then checks the owner's process group for
what it started (#315). Admission itself frees each entry it meets whose owner has ended or cannot be confirmed
running, at once: it sends SIGTERM, then SIGKILL, to what is left of the owner, each process checked by PID and start
first, removes the entry, frees its slots and the model, and logs why. Uncertainty about a holder never keeps a slot
held: jobs can be rerun, and the queue moving comes first (the owner's decision, 2026-11-13, vocaro/queuekeeper#23).
An uncertain entry whose owner still runs, its stop being carried out, admission recovers as `qk admissions recover`
would, and one recovery leaves counts as the slots it held, every slot for exclusive work, so that only work beyond
them waits (#89).
"""
import argparse
from collections import Counter
import contextlib
import contextvars
import errno
from datetime import datetime, timedelta, timezone
import fcntl
import functools
import json
import locale
import math
import os
from pathlib import Path
import pwd
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from . import backfill, lane_timing, lane_wait, slot_sources
from .config import qk_said

TOKEN = "QUEUEKEEPER_RESOURCE_TOKEN"
# `qk run --if-free` waits this many seconds for admission, then exits with BUSY (EX_TEMPFAIL)
# without running: how another Mac says it cannot take a lane now.
FREE_WAIT, BUSY = 5, 75
# The admission log and its previous generation. A line that would take the log past LOG_LIMIT
# bytes first makes the log the previous generation, and each older one the next older, of which
# offload_host.LOG_GENERATIONS are kept: about eight days of a busy Mac in at most 40 MiB, so that a week's waits can still be
# looked into (vocaro/queuekeeper#494). Only reports over a period read past the previous one.
LOG, PREVIOUS_LOG, LOG_LIMIT = "admissions.jsonl", "admissions.1.jsonl", 8 << 20
# The latest ended runs of a label whose median is its measured time (measured_seconds).
MEASURED_RUNS = 5
# The characters of a label that logs, queues and messages keep; the guard records it whole.
LABEL_LIMIT = 160
# The path that names the guard's namespace, unless QUEUEKEEPER_GATE_LOCK_FILE names another.
GATE_LOCK = "/tmp/queuekeeper-gate-suite.lock"
# The admissions this process holds, by identity: only the owner's own supervision writes an entry's
# process record. Nested work in another process reuses the admission and writes nothing to it.
_held = {}


def _kernel_start_matches_ps():
    # ps uses the subprocess's LC_TIME format, which can change both the words and their order.
    # The kernel formatter below has ps's C/US format. Keep ps for other locales rather than
    # treating an existing owner's differently formatted timestamp as another process's.
    selected = os.environ.get("LC_ALL") or os.environ.get("LC_TIME") or os.environ.get("LANG") or "C"
    if "@" in selected or selected.split(".", 1)[0] not in {"C", "POSIX", "en_US"}:
        return False
    try:
        return locale.getlocale(locale.LC_TIME)[0] in (None, "en_US")
    except (ValueError, locale.Error):
        return False


def born_field(pid):
    """offload_host.born_field: the start a record keeps beside its text, which no time zone changes."""
    from . import offload_host
    return offload_host.born_field(pid)


def process_start(pid):
    """When pid started, as `ps -o lstart=` prints it, or None when no such process runs.

    On macOS, use the kernel's record without starting ps when their timestamp formats match.
    Keep ps for other locales or when the kernel cannot answer. An app's sandbox may not start ps
    either, so keep the kernel fallback for that case too."""
    if sys.platform == "darwin" and type(pid) is int and pid > 0 and _kernel_start_matches_ps():
        try:
            return kernel_start(pid)
        except OSError:
            pass
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True)
    except OSError:
        if sys.platform != "darwin":
            raise
        return kernel_start(pid)
    return result.stdout.strip() if result.returncode == 0 else None


def kernel_start(pid):
    """process_start from sysctl's KERN_PROC_PID, with no process started: None when no such process
    runs, and OSError when the kernel refuses the question."""
    import ctypes
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    found = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(found))
    if libc.sysctl(mib, 4, found, ctypes.byref(size), None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"sysctl KERN_PROC_PID {pid}: {os.strerror(error)}")
    if size.value == 0:
        return None
    # A kinfo_proc begins with its extern_proc, whose first field is p_starttime (a timeval, seconds
    # first) and whose p_pid is at byte 40.
    if int.from_bytes(found.raw[40:44], sys.byteorder, signed=True) != pid:
        raise OSError(f"sysctl KERN_PROC_PID {pid} described another process")
    started = int.from_bytes(found.raw[0:8], sys.byteorder, signed=True)
    return time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(started))


def running(record):
    """Whether the process a guard owner or queued request recorded still runs as itself."""
    from . import offload_host
    if offload_host.same_process(record, process_start(record["pid"])) is False:
        return False
    try:
        os.kill(record["pid"], 0)
    except ProcessLookupError:
        return False
    return True


def guard_path(environment):
    """Admission's guard in this environment's namespace: its usual path, or the slot directory's while another account
    holds that name (offload_host.guard_file)."""
    from . import offload_host
    return offload_host.guard_file(environment, GATE_LOCK)


def guard_namespace(environment):
    """The guard's usual path, which names the namespace wherever the guard is kept now."""
    from . import offload_host
    return offload_host.guard_places(environment, GATE_LOCK)[0]


# The fields of a guard entry as admission writes it, each with its type. Every toolkit has written the first
# four; an entry may lack the others, which later toolkits added or which mark it. A field named in neither,
# such as a newer toolkit may add, is read past.
FIELDS, LATER = {"pid": int, "start": str, "label": str, "exclusive": bool}, {"model": bool, "admitted": str, "uncertain": bool,
                                                                                "wholeHost": bool, "width": int, "origin": dict,
                                                                                "directory": str, "progressRun": str,
                                                                                "limitEndsAt": str, "unmovedSeconds": int, "asleep": float,
                                                                                "born": int}
# Where work that asks for admission comes from, as JSON: another Mac's runs of a dispatch read it from the Mac that
# sent them (remote.dispatch), since their own checkout is a copy that names no session (work_origin).
ORIGIN = "QUEUEKEEPER_ADMISSION_ORIGIN"
# The fields of an origin, each a string, and the longest each keeps.
ORIGIN_FIELDS, ORIGIN_LIMIT = ("queue", "repository", "branch", "worktree", "session", "mac", "requester"), 300
# The round the merge queue's worker is running, as "round NAME (entries A, B)", in the environment of every lane it
# starts: work_origin records it as the origin's queue, so `qk admissions now` says a worker's lane is the queue's
# (vocaro/queuekeeper#459).
QUEUE_ROUND = "QUEUEKEEPER_MERGE_QUEUE_ROUND"


def clean_origin(found):
    """The origin fields of found that are nonempty strings, each cut to ORIGIN_LIMIT, or None when it has none."""
    if not isinstance(found, dict): return None
    kept = {field: found[field][:ORIGIN_LIMIT] for field in ORIGIN_FIELDS if isinstance(found.get(field), str) and found[field]}
    return kept or None


def work_origin(directory=None):
    """Where the work asking for admission comes from, for `qk admissions now` to name beside its label, which for a
    plain command is only the command: the repository (its main checkout's directory name),
    the branch, the worktree's path, the agent session that ran queuekeeper, and the Mac it ran on. Work another Mac runs for
    another Mac takes the sender's (ORIGIN). Each field it cannot read is left out; it never raises."""
    try:
        sent = clean_origin(json.loads(os.environ[ORIGIN])) if os.environ.get(ORIGIN) else None
    except ValueError: sent = None
    if sent: return sent
    found = {"requester": "merge-queue" if os.environ.get(QUEUE_ROUND) else "session",
             "queue": os.environ.get(QUEUE_ROUND),
             "session": os.environ.get("CLAUDE_CODE_HOST_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
                        or os.environ.get("CODEX_THREAD_ID"),
             "mac": os.uname().nodename.split(".")[0]}
    try:
        read = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
                               "--abbrev-ref", "HEAD"], cwd=directory, capture_output=True, text=True, timeout=5)
        top, common, branch = read.stdout.splitlines()[:3] if read.returncode == 0 else (None, None, None)
    except (OSError, ValueError, subprocess.SubprocessError): top = common = branch = None
    if common:
        common = Path(common)
        found["repository"] = (common.parent if common.name == ".git" else common).name
    found.update(worktree=top, branch=None if branch == "HEAD" else branch)
    return clean_origin(found)


# The coding agents whose sessions name themselves in the environment of what they run, each with the variables that
# name its session, first the one to record.
CODING_AGENTS = {"claude": ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID"), "codex": ("CODEX_THREAD_ID",)}


# Every variable a coding agent's session sets to say it is the one running a command, which a detached worker the
# session started must not inherit: its lanes would be recorded as the session's own (vocaro/queuekeeper#459).
AGENT_SESSION_VARIABLES = frozenset(variable for variables in CODING_AGENTS.values() for variable in variables) | {
    "CLAUDE_CODE_CHILD_NOTES_DIR"}


def coding_agent(environment=None):
    """The coding agent whose session runs this command, as {"agent": its key in CODING_AGENTS, "agentSession": its
    session}, read from the environment that session gave it; {} when none did, as for a person at a terminal."""
    environment = os.environ if environment is None else environment
    for name, variables in CODING_AGENTS.items():
        session = next((environment[variable] for variable in variables if environment.get(variable)), None)
        if session: return {"agent": name, "agentSession": session[:ORIGIN_LIMIT]}
    return {}


def withdrawal_owner():
    """A coding agent's session, or the process session and its leader's start for other commands."""
    if agent := coding_agent():
        return agent
    try:
        session = os.getsid(0)
        start = process_start(session) if session > 1 else None
    except (OSError, subprocess.SubprocessError):
        return {}
    return {"shellSession": session, "sessionStart": start} if start else {}


def same_owner(stored, owner):
    """Whether the withdrawal owner a request names is this one (withdrawal_owner): the same, but for a shell
    session whose leader's start reads in another zone than it did (offload_host.same_start). The record keeps no
    more than older versions compare whole."""
    if stored == owner: return True
    if not (isinstance(stored, dict) and isinstance(owner, dict) and "shellSession" in owner
            and {**stored, "sessionStart": None} == {**owner, "sessionStart": None}): return False
    from . import offload_host
    return offload_host.same_start(stored.get("sessionStart"), owner.get("sessionStart")) is not False


# The longest path a guard entry names for where its work runs (work_place); a longer one is left out, not cut.
PLACE_LIMIT = 1024


def work_place(environment=None):
    """Where the work a new admission runs writes as it goes, for `qk admissions now` and `qk queue doctor` to say when
    it last moved, though it declares no `stall` (offload_host.holder_activity, vocaro/queuekeeper#70): the directory
    it was admitted in (directory), under which `qk run` keeps its lanes' logs and `qk unittest` its progress folders
    (run_progress), and, for a runner admitted for a bare command, the progress folder it already keeps
    (run_progress.VARIABLE, progressRun). Each is an absolute path; one it cannot read, or longer than PLACE_LIMIT,
    is left out. It never raises."""
    from . import run_progress
    environment = os.environ if environment is None else environment
    found = {}
    with contextlib.suppress(OSError): found["directory"] = os.getcwd()
    folder = environment.get(run_progress.VARIABLE)
    if folder and os.path.isdir(folder): found["progressRun"] = os.path.abspath(folder)
    return {key: path for key, path in found.items() if os.path.isabs(path) and len(path) <= PLACE_LIMIT}


# How long, in whole seconds, the lane that `qk run` runs says the files its admitted work writes may go unchanged
# (config.unmoved_minutes), for the admission it or what it starts takes to record (unmoved_bound).
UNMOVED_VARIABLE = "QUEUEKEEPER_LANE_UNMOVED_SECONDS"


def asleep_reading():
    """{"asleep": seconds} of remote.asleep()'s reading as an admission begins, for its guard entry, from which `qk
    admissions now` says how long this Mac slept while it held (vocaro/queuekeeper#460); {} where it cannot be read.
    It never raises."""
    try:
        from . import offload_host
        reading = offload_host.asleep()
    except Exception: return {}  # noqa: BLE001
    return {"asleep": float(reading)} if isinstance(reading, (int, float)) else {}


def slept_while(reading):
    """Whole seconds this Mac slept since reading, an entry's asleep field, or 0 where it slept too little to name or a
    reading is missing (offload_host.slept_while). It never raises."""
    try:
        from . import offload_host
        return offload_host.slept_while(reading)
    except Exception: return 0  # noqa: BLE001


def unmoved_bound(environment=None):
    """{"unmovedSeconds": seconds} of the bound UNMOVED_VARIABLE names, for a guard entry, which queue doctor's note on
    an unmoved holder uses ahead of any other (merge_queue.unmoved_bound, vocaro/queuekeeper#70); {} when it names none
    or no positive whole number of seconds. It never raises."""
    found = (os.environ if environment is None else environment).get(UNMOVED_VARIABLE, "")
    return {"unmovedSeconds": int(found)} if re.fullmatch(r"[0-9]{1,9}", found) and int(found) > 0 else {}


def whence(origin):
    """An origin as a report line's words, or None."""
    origin = clean_origin(origin)
    if not origin: return None
    return ", ".join(f"the merge queue, {origin[field]}" if field == "queue" else f"{field} {origin[field]}"
                     for field in ORIGIN_FIELDS if field in origin)


def entries(state):
    """A guard's entries by identity, or None when the guard, parsed, is not in admission's format: the marker
    {"vocaroEngineering": 1}, and owners an object whose every entry has a positive PID, its start, its label
    and whether it is exclusive, and each field FIELDS and LATER name of its type. Admission refuses a guard
    not in that format and never overwrites it, as with one it cannot parse (#72)."""
    owners = state.get("owners") if isinstance(state, dict) and state.get("vocaroEngineering") == 1 else None
    if not isinstance(owners, dict):
        return None
    for entry in owners.values():
        if not (isinstance(entry, dict) and all(field in entry for field in FIELDS)
                and all(type(entry[field]) is kind for field, kind in {**FIELDS, **LATER}.items() if field in entry)
                and entry["pid"] > 0):
            return None
    return owners


def guard_owners(environment):
    """Each owner the guard in this environment records, as (PID, process start with its spacing
    collapsed), read as other readers read it, without the coordination lock. A missing or unreadable
    guard, or one without admission's marker and owners object, records none. An entry that names no
    PID and start records no owner, and those beside it still do, even where admission refuses the
    guard (#72): supervision that missed a live owner would signal its children, its samples among them."""
    from . import offload_host
    return {(owner["pid"], " ".join(owner["start"].split()))
            for state in offload_host.guard_states(environment, GATE_LOCK) for owner in state["owners"].values()
            if isinstance(owner, dict) and isinstance(owner.get("pid"), int) and isinstance(owner.get("start"), str)}


def record_path(guard, identity):
    """An admission's process record: beside its guard, named by the identity that keys its entry."""
    return Path(f"{guard}.{identity}.jsonl")


def own_record(guard, identity):
    """The process record of a guard's entry, or None: an identity that is not admission's names none, nor does a file
    of another account's. Where another account could have moved a file of this one's in (offload_host.exposed), it
    must also begin with this admission's own line, since what a record lists recovery may stop."""
    from . import offload_host
    if not re.fullmatch(r"[0-9a-f]{32}", identity): return None
    path = record_path(guard, identity)
    try:
        with offload_host.own_open(path) as stream:
            if offload_host.exposed(path):
                line = json.loads(stream.readline())
                if not isinstance(line, dict) or line.get("admission") != identity: return None
    except (OSError, ValueError): return None
    return path


def logged(identity):
    """What the admission log, which only this account can write, says of an admission: "open" for one it admitted
    whose guard entry has not gone, "gone" for one whose entry has, or None for one it does not name, as when the log
    could not be written. An end whose outcome is uncertain leaves the entry."""
    from . import offload_host
    needle, found = identity.encode(), None
    for name in offload_host.ADMISSION_LOGS:
        try: data = (log_path().parent / name).read_bytes()
        except OSError: continue
        if needle not in data: continue
        for text in data.splitlines():
            if needle not in text: continue
            try: line = json.loads(text)
            except ValueError: continue
            if not isinstance(line, dict) or line.get("identity") != identity: continue
            if line.get("event") in ("recovered", "reclaimed") \
                    or line.get("event") == "ended" and line.get("outcome") != "uncertain": return "gone"
            if line.get("event") in ("admitted", "ended"): found = "open"
    return found


def holding(environment):
    """The admission this process holds that the environment's token names, or None."""
    try:
        nonces = {item["nonce"] for item in json.loads(environment.get(TOKEN) or "{}").get("locks", [])}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return next((_held[nonce] for nonce in nonces if nonce in _held), None)


def slot_directory():
    if os.environ.get("HEAVY_SLOT_DIR"):
        return Path(os.environ["HEAVY_SLOT_DIR"])
    # Preserve the legacy macOS user-temp namespace even when a command uses a private TMPDIR.
    # A process-local temporary directory must not create another host-wide build budget.
    if sys.platform == "darwin":
        base = subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True, timeout=5)
        base = base.strip() if isinstance(base, str) else base
        # A relative answer would start another budget in whatever folder the process is in, and a test's mock of
        # subprocess.run answers with a mock, which names a folder MagicMock/ there (vocaro/queuekeeper#161).
        if not isinstance(base, str) or not os.path.isabs(base):
            raise RuntimeError("Cannot establish the host resource directory: getconf DARWIN_USER_TEMP_DIR answered "
                               f"{str(base)[:80]!r}, not an absolute path")
        return Path(base) / "queuekeeper-heavy-slots"
    return Path("/tmp/queuekeeper-heavy-slots")


def log_path():
    """The host's admission log. An isolated HEAVY_SLOT_DIR namespace keeps its own beside its slots.
    The default namespace's is in the account's durable state, which a reboot and the temporary-file
    cleaner leave alone, unlike the slot directory; a HOME private to one session must not start another."""
    if os.environ.get("HEAVY_SLOT_DIR"):
        return Path(os.environ["HEAVY_SLOT_DIR"]) / LOG
    state = "Library/Application Support" if sys.platform == "darwin" else ".local/state"
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / state / "queuekeeper" / LOG


def append_log(entry):
    """Append an entry to the admission log. The caller holds the coordination lock, which orders the
    lines as admission happened and lets one writer at a time make the log the previous generation.

    A failure is reported and never fails or holds up admission or release: O_NONBLOCK makes opening
    a FIFO that no process reads fail at once rather than wait for a reader.
    """
    try:
        path = log_path()
        line = (json.dumps({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}) + "\n").encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            size = path.stat().st_size
            if size and size + len(line) > LOG_LIMIT:
                from . import offload_host
                names = [*offload_host.admission_logs()]
                for older, newer in zip(names, names[1:]):
                    with contextlib.suppress(FileNotFoundError): path.with_name(newer).replace(path.with_name(older))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as error:
        with contextlib.suppress(Exception):
            print(f"heavy: the admission log was not written: {error}", file=sys.stderr, flush=True)


def ending(kind):
    """How an admission ended, from the type of the exception that ended it, if any. Every end but an
    uncertain one releases the owner's guard entry."""
    from queuekeeper.processes import Interrupted, NotStarted, TimedOut
    if kind is None:
        return "released"
    for failure, outcome in [(NotStarted, "not-started"), (Interrupted, "stopped"), (TimedOut, "timed-out")]:
        if issubclass(kind, failure):
            return outcome
    return "uncertain"


def take_slot(directory, slots, start=0, skip=()):
    """Compatibility API: one old-style slot descriptor, or None. Admission skips the slots it counts for a
    stranded guard entry, whose lock its ended owner no longer holds."""
    for slot in range(start, slots):
        if slot in skip: continue
        fd = os.open(Path(directory) / f"slot{slot}", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        return slot, fd
    return None


def last_admission(directory, slots):
    """When a holder last wrote its identity into a slot. Probing leaves new slot files empty."""
    latest = 0
    for slot in range(slots):
        try:
            status = (Path(directory) / f"slot{slot}").stat()
        except FileNotFoundError:
            continue
        if status.st_size:
            latest = max(latest, status.st_mtime)
    return latest


# The memory pressure levels macOS reports, by name. Only normal pressure lets an adaptive slot open.
PRESSURE = {1: "normal", 2: "warning", 4: "critical"}


def memory_level():
    """The memory pressure level macOS reports: 1 normal, 2 warning, 4 critical, or None when it cannot be read."""
    if sys.platform != "darwin":
        return None
    result = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
        capture_output=True, text=True)
    return int(result.stdout) if result.returncode == 0 and result.stdout.strip().isdigit() else None


def one_minute_load():
    """The one-minute load average as the log records it, or None when it is unavailable."""
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


# The CPU's busy share is read from the kernel's cumulative ticks, host_statistics' HOST_CPU_LOAD_INFO (user,
# system, idle and nice), which need no privilege. Every process on the host keeps its readings in CPU_SAMPLES in
# the slot directory, so that one reading spans about BUSY_WINDOW seconds without waiting for them: it is taken
# against the youngest kept sample at least BUSY_WINDOW seconds old, else the oldest at least BUSY_MINIMUM old. A
# one-off reading with none to take it against waits BUSY_QUICK seconds for its own. Samples are kept for
# BUSY_KEEP seconds, one a second at most. offload_host.py reads them the same way, which it cannot import.
CPU_SAMPLES, BUSY_WINDOW, BUSY_MINIMUM, BUSY_QUICK, BUSY_KEEP = "cpu-samples.json", 15.0, 5.0, 2.0, 120.0
HOST_CPU_LOAD_INFO, CPU_STATES = 3, 4


@functools.lru_cache(maxsize=None)
def _mach():
    """libSystem and this task's host port, once: each mach_host_self call adds a send right."""
    import ctypes
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    library.mach_host_self.restype = ctypes.c_uint
    return library, library.mach_host_self()


def cpu_ticks():
    """The CPU's cumulative ticks, user, system, idle and nice, or None when they cannot be read."""
    if sys.platform != "darwin":
        return None
    import ctypes
    try:
        library, host = _mach()
        info, count = (ctypes.c_uint * CPU_STATES)(), ctypes.c_uint(CPU_STATES)
        if library.host_statistics(host, HOST_CPU_LOAD_INFO, info, ctypes.byref(count)) != 0:
            return None
    except (OSError, AttributeError):
        return None
    return list(info)


def busy_share(earlier, later):
    """The percentage of the CPU's ticks between two readings spent outside idle, or None when none passed. The
    kernel's counters are 32-bit and wrap."""
    passed = [(after - before) % (1 << 32) for before, after in zip(earlier, later)]
    total = sum(passed)
    return None if total == 0 else round(100.0 * (total - passed[2]) / total, 1)


def cpu_busy(directory, wait=False, ticks=cpu_ticks, now=time.time, sleep=time.sleep):
    """The CPU's busy share now, as (percent, seconds it spans), from the samples every process keeps in the slot
    directory, adding this one. (None, None) when the ticks cannot be read; (None, seconds) when no kept sample is
    BUSY_MINIMUM old yet, unless wait, for a one-off reading, which then waits BUSY_QUICK seconds for its own."""
    current, at = ticks(), now()
    if current is None:
        return None, None
    path = Path(directory) / CPU_SAMPLES
    try:
        kept = [sample for sample in json.loads(path.read_text())
                if isinstance(sample, list) and len(sample) == 1 + CPU_STATES
                and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in sample)
                and at - BUSY_KEEP <= sample[0] <= at]
    except (OSError, ValueError, TypeError):
        kept = []
    if not kept or at - max(sample[0] for sample in kept) >= 1:
        # Written whole, under a name of its own, so that a reader never meets half a file; a lost race loses a sample.
        with contextlib.suppress(OSError):
            Path(directory).mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{CPU_SAMPLES}.{os.getpid()}.{threading.get_ident()}")
            partial.write_text(json.dumps(sorted(kept + [[round(at, 3), *current]])))
            os.replace(partial, path)
    old = [sample for sample in kept if at - sample[0] >= BUSY_MINIMUM]
    full = [sample for sample in old if at - sample[0] >= BUSY_WINDOW]
    base = max(full) if full else min(old) if old else None
    if base is None and wait:
        sleep(BUSY_QUICK)
        later, after = ticks(), now()
        if later is None:
            return None, None
        return busy_share(current, later), round(after - at, 1)
    if base is None:
        return None, round(at - min(sample[0] for sample in kept), 1) if kept else 0.0
    return busy_share(base[1:], current), round(at - base[0], 1)


# An exclusive admission settles before its command starts (vocaro/queuekeeper#121). Admitted the moment the work ahead
# of it ends, it holds every slot of a Mac whose trailing readings still count that work: on 2026-11-13 example-project's timed
# gates read a one-minute load of 25.9 against their limit of 13.5 with nothing admitted running, and voided. So it
# waits, holding the slots, while the CPU's busy share is at or above QUIET_LIMIT percent, for at most QUIET_SECONDS,
# and then starts its command however busy the Mac reads. HEAVY_QUIET_LIMIT and HEAVY_QUIET_SECONDS override them
# for one process; HEAVY_QUIET_SECONDS=0 starts at once. They are not keys of the limits file, which an older toolkit
# would refuse as misconfigured.
QUIET_LIMIT, QUIET_SECONDS = 25.0, 300.0
# What an exclusive command is told of the Mac as it starts, so that a project's check judges admission's reading
# rather than taking its own: the CPU's busy share in percent and the seconds that reading spans, the one-minute load,
# the seconds it waited for the Mac to settle, and whether the Mac read quiet (1) or not (0: it ran at the bound, or
# the busy share could not be read). A value that could not be read is left unset.
HOST_BUSY, HOST_BUSY_SECONDS, HOST_LOAD, HOST_SETTLED, HOST_QUIET = (
    "QUEUEKEEPER_HOST_BUSY", "QUEUEKEEPER_HOST_BUSY_SECONDS", "QUEUEKEEPER_HOST_LOAD", "QUEUEKEEPER_HOST_SETTLED_SECONDS",
    "QUEUEKEEPER_HOST_QUIET")
HOST_READING = (HOST_BUSY, HOST_BUSY_SECONDS, HOST_LOAD, HOST_SETTLED, HOST_QUIET)


# The host's admission limits, beside its admission log: the limits its owner chose for this host (#49).
LIMITS = "admission-limits.json"
# Each limit by its key in the limits file: the environment variable that overrides it, whether it counts
# slots, and its default and how the default is reached, given the cores and the guaranteed slots in force.
LIMIT_KEYS = {
    "slots": ("HEAVY_SLOTS", True, lambda cores, slots: (3, "3")),
    "slotsMax": ("HEAVY_SLOTS_MAX", True, lambda cores, slots: (max(slots, cores // 2), "half the cores, at least HEAVY_SLOTS")),
    "busyLimit": ("HEAVY_BUSY_LIMIT", False, lambda cores, slots: (90.0, "90, percent of the CPU's time")),
    "settleSeconds": ("HEAVY_SETTLE_SECONDS", False, lambda cores, slots: (30.0, "30")),
}


def limits_path():
    """The host's limits file. An isolated HEAVY_SLOT_DIR namespace keeps its own beside its slots, as it keeps its
    log, so that a test never reads the host's."""
    return log_path().with_name(LIMITS)


# The CPU limit setup writes for the Mac it runs on, which it takes to be its owner's workstation: lower than the
# default of LIMIT_KEYS, which a Mac added to the farm keeps. No rule of admission or placement names that Mac; its
# limits file alone says it is to be loaded less (the owner's decision, 2026-11-17, vocaro/queuekeeper#211). Until
# then every Mac's default was 75, and no command wrote a limits file.
SETUP_BUSY_LIMIT = 70


def setup_limits(path=None):
    """Give the Mac that setup runs on (tools/install-checkout.py) its CPU limit: busyLimit, SETUP_BUSY_LIMIT, written
    into its limits file beside whatever the file sets already. A file that sets busyLimit is its owner's and is
    left as it is, whatever it sets. Returns (whether the file was written, the busyLimit it now sets).

    A file admission cannot read raises ValueError naming it, as host_limits does, and is left for its owner. Only
    busyLimit is ever added: a key an older copy of the toolkit does not know makes that copy refuse all its work.
    The file appears whole or not at all, since every admission
    on the Mac reads it: a new one is linked into place, which fails rather than replace one made meanwhile."""
    path = limits_path() if path is None else Path(path)
    host_limits(path)
    try:
        data, existed = json.loads(path.read_text()), True
    except FileNotFoundError:
        data, existed = {}, False
    if not isinstance(data, dict) or "busyLimit" in data:
        # What was just read, which may be newer than what was checked above: read as admission reads it.
        return False, host_limits(path)["busyLimit"]
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps({**data, "busyLimit": SETUP_BUSY_LIMIT}, indent=2) + "\n")
        if existed:
            os.replace(staged, path)
        else:
            try:
                os.link(staged, path)
            except FileExistsError:
                # Its owner wrote one between the read and the write: theirs is read again, as any file is.
                return setup_limits(path)
    finally:
        staged.unlink(missing_ok=True)
    return True, float(SETUP_BUSY_LIMIT)


def host_limits(path=None, cores=None):
    """The limits the host's file sets, by key, each resolved against the cores: a number, or {"perCore": F}, F
    times the cores, which for a slot count is rounded down and at least 1. {} when there is no file. Anything else
    in it, an unknown key among them, raises ValueError naming the file: a host whose limits cannot be read is a
    configuration problem for its owner, never a reason to guess them."""
    path = limits_path() if path is None else Path(path)
    cores = (os.cpu_count() or 1) if cores is None else cores
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise ValueError(f"Invalid resource limits: {path} cannot be read: {error}") from None
    try:
        data = json.loads(text)
    except ValueError as error:
        raise ValueError(f"Invalid resource limits: {path} is not JSON: {error}") from None
    if not isinstance(data, dict):
        raise ValueError(f"Invalid resource limits: {path} holds no JSON object")
    unknown = sorted(set(data) - set(LIMIT_KEYS))
    if unknown:
        raise ValueError(f"Invalid resource limits: {path} names {', '.join(unknown)}, not one of "
                         f"{', '.join(LIMIT_KEYS)}")

    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0

    resolved = {}
    for key, value in data.items():
        counts = LIMIT_KEYS[key][1]
        if isinstance(value, dict) and set(value) == {"perCore"} and number(value["perCore"]) and value["perCore"] > 0:
            share = value["perCore"] * cores
            resolved[key] = max(1, int(share)) if counts else float(share)
        elif number(value) and (not counts or float(value).is_integer()):
            resolved[key] = int(value) if counts else float(value)
        else:
            raise ValueError(f"Invalid resource limits: {path} sets {key} to {json.dumps(value)}, not a "
                             f"{'whole ' if counts else ''}number at or above 0 or {{\"perCore\": F}} with F above 0")
    return resolved


def limits():
    """The admission limits in force, by key: each its value and where it came from. A limit's environment variable,
    set for one process, overrides the host's limits file, which every process on the host reads; without either,
    the default stands, which with no file keeps admission as it was before the file existed (#49)."""
    cores = os.cpu_count() or 1
    path = limits_path()
    configured = host_limits(path, cores)
    found, slots = {}, None
    for key, (variable, counts, default) in LIMIT_KEYS.items():
        if variable in os.environ:
            try:
                value = int(os.environ[variable]) if counts else float(os.environ[variable])
            except ValueError:
                raise ValueError(f"Invalid resource limits: {variable}={os.environ[variable]} is not a "
                                 f"{'whole ' if counts else ''}number") from None
            found[key] = value, variable
        elif key in configured:
            found[key] = configured[key], str(path)
        else:
            value, how = default(cores, slots)
            found[key] = value, f"default: {how}"
        if key == "slots":
            slots = found[key][0]
    (slots, slots_from), (maximum, maximum_from) = found["slots"], found["slotsMax"]
    if slots < 1 or maximum < slots or found["settleSeconds"][0] < 0:
        raise ValueError(f"Invalid resource limits: HEAVY_SLOTS={slots} ({slots_from}) must be at least 1, "
                         f"HEAVY_SLOTS_MAX={maximum} ({maximum_from}) at least HEAVY_SLOTS, and HEAVY_SETTLE_SECONDS "
                         f"at least 0")
    return found


def busy_limit():
    """The CPU's busy share, in percent, at or above which the host has no spare capacity: HEAVY_BUSY_LIMIT, or the
    host's limits file, or 90."""
    return float(limits()["busyLimit"][0])


def limit_source(source, path=None):
    """Where a Mac's admission limit comes from, in words, given its source as limits gives it or as
    offload_host.limits gives another Mac's: the limit's environment variable, the default (a source that
    begins with "default"), or the path of the Mac's limits file. path is that Mac's limits file, which a default
    names as where to set the limit. None when the source is unknown, as from an older toolkit
    (vocaro/queuekeeper#29)."""
    if not isinstance(source, str) or not source:
        return None
    if source in {variable for variable, _counts, _default in LIMIT_KEYS.values()}:
        return "set in the environment"
    if source.startswith("default"):
        return f"the default, since {path} does not set it" if path else "the default"
    return f"set in {source}"


def limit_words(key, value, source=None, path=None, mac="this Mac"):
    """A limit as a line quotes it: its variable and value, and whose limit it is and where it comes from
    (limit_source), so that a reader can tell it belongs to the Mac and which file or setting to look at without
    reading the guides. On 2026-11-12 "at or above HEAVY_BUSY_LIMIT=70%" was read as a project's limit; it was the
    Mac's, from its limits file, and not the default the guides quote (vocaro/queuekeeper#29)."""
    variable = LIMIT_KEYS[key][0]
    shown = f"{value:g}%" if key == "busyLimit" else f"{value:g}"
    whence = limit_source(source, path)
    return f"{variable}={shown} ({mac}'s limit{', ' + whence if whence else ''})"


def limits_words(found=None, mac="this Mac"):
    """limit_words for each limit in force on this Mac, by key, from limits' answer (found) or a new one, saying it is
    mac's."""
    found = limits() if found is None else found
    path = limits_path()
    return {key: limit_words(key, value, source, path, mac) for key, (value, source) in found.items()}


def limits_main(argv=None, out=print):
    """qk admissions limits: the admission limits in force for a process started like this one, and their sources."""
    parser = argparse.ArgumentParser(prog="qk admissions limits", description="Print the heavy-work admission "
        "limits in force here and where each comes from: its environment variable, the host's limits file or the "
        "default.")
    parser.parse_args(argv)
    try:
        found = limits()
    except ValueError as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2
    out(f"{os.cpu_count() or 1} cores; limits file {limits_path()}")
    for key, (value, source) in found.items():
        out(f"{LIMIT_KEYS[key][0]}={value:g}  ({key}; {source})")
    # What this Mac takes, beside how much (offload_host.mac_settings, vocaro/queuekeeper#211).
    from . import offload_host
    try:
        settings = offload_host.mac_settings()
    except ValueError as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2
    said = lambda kind: (f"{offload_host.KINDS[kind]} {'yes' if settings['takes'][kind] else 'no'}"
                         f" ({'set' if kind in settings['set'] else 'default'})")
    out(f"takes: {', '.join(said(kind) for kind in offload_host.KINDS)}; settings file {settings['file']}")
    out(f"labels: {', '.join(settings['labels']) or 'none'}")
    if settings[offload_host.KEEP_RUNTIMES]:
        out("keeps simulator runtimes: " + "; ".join(
            f"{build} ({why})" for build, why in sorted(settings[offload_host.KEEP_RUNTIMES].items())))
    if settings["ignored"]:
        out(f"ignored: {', '.join(settings['ignored'])}, which this toolkit does not know")
    return 0


def pressure(limit=None):
    """Why the host has no spare capacity now, by the CPU's busy share and memory pressure, as the refusal's kind,
    cpu or memory, and its reason, which names the limit and its value beside what was read; None when it has.
    The merge queue waits for it to clear before it runs a gate again that gave no verdict;
    admission judges its own attempt's reading the same way (Admission._extra_refusal)."""
    said = None
    if limit is None:
        found = limits()
        limit, said = float(found["busyLimit"][0]), limits_words(found)["busyLimit"]
    return judged(cpu_busy(slot_directory(), wait=True)[0], limit, memory_level, said)


def judged(busy, limit, level, said=None):
    """pressure's answer for a reading of a Mac: its CPU's busy share in percent, None when unavailable, the limit
    of that Mac, and level, a function that reads its memory pressure level, called only when the share is below
    the limit. said quotes the limit with whose it is and where it comes from (limit_words); without it the reason
    quotes the bare limit. The merge queue judges another Mac's reading by it too (remote.pressure_there)."""
    said = f"HEAVY_BUSY_LIMIT={limit:g}%" if said is None else said
    if busy is None:
        return "cpu", f"the CPU's busy share, which {said} bounds, is unavailable"
    if busy >= limit:
        return "cpu", f"the CPU is {busy:.0f}% busy, at or above {said}"
    level = level()
    if level is None:
        return "memory", "memory pressure, which must be level 1 (normal), cannot be read"
    if level != 1:
        named = f" ({PRESSURE[level]})" if level in PRESSURE else ""
        return "memory", f"memory pressure is level {level}{named}, not 1 (normal)"
    return None


def inherited(exclusive=False, model=False):
    raw = os.environ.get(TOKEN)
    if not raw:
        return False
    try:
        token = json.loads(raw)
        if token.get("schemaVersion") != 1 or not token.get("locks"):
            raise ValueError("Invalid admission token")
        for item in token["locks"]:
            held, path = os.fstat(item["fd"]), os.stat(item["path"])
            if (held.st_dev, held.st_ino) != (path.st_dev, path.st_ino):
                raise ValueError("Admission descriptor does not match its lock")
            if item["nonce"] not in os.pread(item["fd"], 4096, 0).decode():
                raise ValueError("Admission owner changed")
        nonces = {item["nonce"] for item in token["locks"]}
        if len(nonces) != 1:
            raise ValueError("Admission descriptors have different owners")
        guard = Path(token.get("guard", guard_path(os.environ)))
        from . import offload_host
        owners = entries(json.loads(offload_host.own_text(guard)))
        if owners is None:
            raise ValueError(f"the guard {guard} is unreadable or not in admission's format")
        owner = owners.get(next(iter(nonces)))
        if not owner or owner.get("uncertain"):
            raise ValueError("Admission owner has no active guard")
        if offload_host.same_process(owner, process_start(owner["pid"])) is False:
            raise ValueError("Admission owner identity changed")
        if any(bool(token.get(kind)) != bool(owner.get(kind)) for kind in ["exclusive", "model"]):
            raise ValueError("Admission capability differs from its owner")
        if exclusive and not owner.get("exclusive"):
            raise ValueError("Cannot acquire exclusive admission inside shared admission")
        # An exclusive owner holds the host, and with it the model.
        if model and not (owner.get("model") or owner.get("exclusive")):
            raise ValueError('Cannot acquire the on-device model inside admission that does not hold it. '
                             'Request it in the outer admission with `qk admit --model` or set "model": true '
                             'on the outer lane')
        return True
    except (KeyError, TypeError, OSError, ValueError) as error:
        raise RuntimeError(f"Invalid inherited resource admission: {error}") from error


def publish_guard(path, state):
    """Readers authenticate without the coordination lock, so publication is atomic."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".queuekeeper-guard-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream)
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


# Seconds a retained request holds later incompatible work back after its process last asked,
# including the gap between local waits while another Mac is offered the work (Place).
PLACE_SECONDS = 180
# Seconds between looks at whether another Mac has started the work of a place kept during an offer (Place.kept).
TAKEN_POLL = 2
# Backfill beside a waiting whole-host lane (the owner's decision, 2026-12-13, vocaro/queuekeeper#533): a later one-slot
# `qk run` lane may take a slot the lane keeps only when its usual time on this Mac, the p90 of its passing runs, and a
# margin end before every held slot is expected free. The margin is the larger of these seconds and this share of the
# p90. Its baselines are read again after BACKFILL_READ_SECONDS, since a waiting request asks every second.
BACKFILL_MARGIN_SECONDS = 60
BACKFILL_MARGIN_SHARE = 0.25
BACKFILL_READ_SECONDS = 60
# Passing queued exclusive work (the owner's decision, 2026-12-26, vocaro/queuekeeper#579): a later one-slot request may
# start ahead of it while work admitted before it asked still runs and has held its slot for at least this many seconds
# (Admission._pass).
EXCLUSIVE_PASS_SECONDS = 600
# What a refusal behind queued exclusive work adds after that work's label, before the running work it waits for
# (Admission._waited_for), which waiting_brief leaves out; the most holders it names; and why the end of one is
# unknown, by the reason Admission._expected_free gives (vocaro/queuekeeper#579).
EXCLUSIVE_WAITS_FOR = ", which needs every slot and waits for: "
HOLDERS_NAMED = 3
END_UNKNOWN = {"holderNoTimingLane": "no lane history", "holderTooLittleHistory": "too few passing runs of its lane here",
               "holderPastEstimate": "past its usual time"}
# All waiting requests, in the slot directory, changed only under its coordination lock.
QUEUE = "exclusive-queue.json"
# Seconds a caller waits for its place's keeper to end (Place.kept).
KEEPER_JOIN = 5


def queued_alive(record):
    """Retain an uncertain waiting process; only absence or a different known start removes it.

    This is queue sanitation, not permission to reclaim a guard owner's resources.
    """
    pid = record["pid"]
    if type(pid) is not int or pid <= 0 or not isinstance(record.get("start"), str):
        raise ValueError("invalid queued process identity")
    start = process_start(pid)
    if start is not None:
        from . import offload_host
        return offload_host.same_process(record, start) is not False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def queued_requests(queue):
    """The live queued requests, first come first. The caller holds the coordination lock.

    A queued request holds no slot and has started nothing, so the record of one whose
    process ended or whose identity changed is dropped, where a guard owner's is kept.
    """
    try:
        recorded = json.loads(Path(queue).read_text())["waiters"]
        if not isinstance(recorded, list): raise ValueError("the admission queue is not a list")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        # Only admission writes the queue, atomically. A requester can reconstruct its place;
        # an accepted withdrawal is also retained independently of this transient file.
        recorded = None
    live = []
    for waiter in recorded or []:
        try:
            if queued_alive(waiter): live.append(waiter)
        except (OSError, subprocess.SubprocessError):
            # Failure to inspect one process proves nobody dead. In particular it must not
            # discard another request's accepted withdrawal flag along with the whole queue.
            live.append(waiter)
        except (KeyError, TypeError, ValueError):
            continue  # A malformed entry establishes no request identity.
    if live != recorded:
        record_queue(queue, live)
    return live


def admitted_at(owner, now):
    """When a guard owner was admitted, or None when its entry gives no usable time: none, one without a time zone or
    one after now."""
    try: moment = datetime.fromisoformat(owner["admitted"])
    except (KeyError, ValueError, TypeError): return None
    return moment if moment.tzinfo is not None and moment <= now else None


def withdrawal_requested(directory, request, identity):
    """An accepted withdrawal survives removal/reconstruction of its transient queue entry.

    Match the exact request, place and live process incarnation: an old receipt cannot
    cancel another process or a later request that happens to reuse its PID.
    """
    try:
        receipt = json.loads((directory / "admission-withdrawals" / f"{request}.json").read_text())
    except FileNotFoundError:
        from . import offload_host
        dispatch = os.environ.get("QUEUEKEEPER_WITHDRAW_DISPATCH")
        receipt = offload_host.dispatch_withdrawal(dispatch) if dispatch else None
        if receipt is None:
            return False
    if not isinstance(receipt, dict) or receipt.get("schemaVersion") != 1:
        raise ValueError("the accepted admission withdrawal receipt is unreadable; nothing may run")
    if (receipt.get("request") != request or receipt.get("identity") != identity
            or receipt.get("pid") != os.getpid()):
        return False
    start = process_start(os.getpid())
    if start is None:
        raise RuntimeError("cannot verify the accepted admission withdrawal's process; nothing may run")
    from . import offload_host
    return offload_host.same_process(receipt, start) is not False


def leave_if_asked():
    """End a dispatched run's wait for this Mac's screen, by raising Withdrawn, when its dispatch was asked to be
    withdrawn (offload_host.screen_withdrawal). Such a wait holds no admission request, so `withdraw` finds none to end.
    The waiting process calls this itself before it tries to claim the screen, so a run that has the screen, or has
    started, is never ended by it."""
    dispatch = os.environ.get("QUEUEKEEPER_WITHDRAW_DISPATCH")
    if not dispatch: return
    from . import offload_host
    path = offload_host.dispatch_withdrawal_path(dispatch)
    asked = path.with_suffix(".asked")
    if not asked.exists(): return
    start = process_start(os.getpid())
    if start is None: return
    try:
        # Whoever removes the question has decided it: the asker takes back one it no longer waits on.
        asked.unlink()
        # No admission request matches the ids, as the run has none: the receipt says only that the run left.
        publish_guard(path, {"schemaVersion": 1, "request": uuid.uuid4().hex, "identity": "waiting for the screen",
                             "pid": os.getpid(), "start": start, **born_field(os.getpid()), "withdrawOwner": None,
                             "dispatch": dispatch, "withdraw": "withdrawn"})
    except OSError:
        return  # It waits on, and may be asked again.
    raise Withdrawn("the run was withdrawn while it waited for the screen; nothing ran")


def record_queue(queue, waiters):
    if waiters: publish_guard(Path(queue), {"vocaroEngineering": 1, "waiters": waiters})
    else: Path(queue).unlink(missing_ok=True)


# Each waiting request's observation record, for `qk admissions now` (historical issue 342): a file of its own in this
# folder beside the slot files, which only that request writes, from its first refusal until it stops waiting however
# it stops. Nothing in admission reads it: it is no place in the queue, holds nothing back and orders nothing. A request
# rewrites it at most every OBSERVE_SECONDS, and at most every SWEEP_SECONDS one request removes the records of waiters
# proven dead (sweep_waits). offload_host.admissions_now reads them, as WAITS and NOW_SCHEMA there name them.
WAITS, WAIT_SCHEMA, OBSERVE_SECONDS, SWEEP_SECONDS, SWEEP_LIMIT = "admission-waits", 1, 5, 60, 512


def sweep_waits(folder, keep=0):
    """Remove the observation records of waiters whose process is proven to have ended: by a ps that answered, its PID
    runs no more or runs another process. A record that cannot be read or whose process ps could not check is left.
    One request does it at a time, under a lock it does not wait for, at most every SWEEP_SECONDS and over at most
    SWEEP_LIMIT records; it touches nothing but those records. Each pass starts after the last name the one before
    reached (kept in the marker) and wraps, so that every record is reached though the first SWEEP_LIMIT stay live.
    With keep, retain even ended records for that many seconds for recovery."""
    from . import offload_host
    marker = folder / ".sweep"
    with open(folder / ".sweep.lock", "a+") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        with contextlib.suppress(FileNotFoundError):
            if time.time() - marker.stat().st_mtime < SWEEP_SECONDS: return
        marker.touch()
        names = sorted(name for name in os.listdir(folder) if name.endswith(".json") and not name.startswith("."))
        try: cursor = marker.read_text()
        except (OSError, UnicodeDecodeError): cursor = ""
        after = sum(1 for name in names if name <= cursor)
        chosen = (names[after:] + names[:after])[:SWEEP_LIMIT]
        records = {}
        for name in chosen:
            try:
                path = folder / name
                if keep and time.time() - path.stat().st_mtime < keep: continue
                record = offload_host.read_json(path, 64 << 10)
            except (OSError, ValueError): continue
            if isinstance(record, dict) and type(record.get("pid")) is int and isinstance(record.get("start"), str):
                records[name] = record
        listed = offload_host.census([record["pid"] for record in records.values()])
        if listed is None: return
        for name, record in records.items():
            if offload_host.process_state(record, listed) == "ended":
                with contextlib.suppress(OSError): (folder / name).unlink()
        # Only a pass that could check processes moves on; one that could not looks at the same records again.
        if chosen: marker.write_text(chosen[-1])


REQUEST_STARTED = "QUEUEKEEPER_ADMISSION_REQUEST_STARTED"
_request_started = contextvars.ContextVar("admission_request_started", default=None)
# The place in this Mac's queue that work sent here belongs to: the one its sender holds for it while it waits
# (place_holder.hold_place), by its identity. The sender's own offers carry it in _request_place, for each Mac's
# reading and dispatch (remote.capacity_there, remote.execute).
PLACE = "QUEUEKEEPER_ADMISSION_PLACE"
_request_place = contextvars.ContextVar("admission_request_place", default=None)


def request_started():
    """Arrival on this Mac's clock; dispatch carries elapsed age rather than another Mac's wall clock."""
    value = _request_started.get()
    if value is None:
        try: value = float(os.environ.get(REQUEST_STARTED, "nan"))
        except ValueError: value = float("nan")
    now = time.time()
    return min(value, now) if math.isfinite(value) else now


@contextlib.contextmanager
def request_order(started, place=None):
    """Carry a request's arrival, and the identity of the place it holds in other Macs' queues if it holds any, to
    what the block asks of them."""
    token, held = _request_started.set(started), _request_place.set(place)
    try: yield
    finally:
        _request_started.reset(token)
        _request_place.reset(held)


def request_place():
    """The identity of the place the asking work holds in other Macs' queues, or None."""
    return _request_place.get()


@contextlib.contextmanager
def child_requests():
    """Keep a dispatch's arrival local to its CLI step, while preserving inherited admission.

    A leaf command can request independent work, including each part of a self lane. Such new
    requests must not reuse their ancestor's arrival. The parent keeps its input until it ends.
    """
    before, place = os.environ.pop(REQUEST_STARTED, None), os.environ.pop(PLACE, None)
    token, held = _request_started.set(None), _request_place.set(None)
    try: yield
    finally:
        _request_started.reset(token)
        _request_place.reset(held)
        if before is None: os.environ.pop(REQUEST_STARTED, None)
        else: os.environ[REQUEST_STARTED] = before
        # Nor does what the command starts pass the place its lane was sent for.
        if place is None: os.environ.pop(PLACE, None)
        else: os.environ[PLACE] = place


class Place:
    """A request's arrival, retained across local attempts between remote offers (remote.overflow).

    Ordinary, exclusive and whole-host requests all keep their arrival order across retries (#360).

    An admission given a place leaves it there when its wait times out; its caller calls leave() once it no longer
    waits for this Mac, admitted or not, and admission removes it when admitted. While the process is away, between
    waits, its place holds nothing back once HEAVY_PLACE_SECONDS have passed since it last asked or last said that
    its work still waits (kept), and a place whose process has ended is dropped, as every queued request is."""

    def __init__(self, identity=None):
        """identity is what the work's offers already call it (remote.Offer.wait), so that an offer made before the
        work had a place here still leads to it."""
        self.identity = identity or uuid.uuid4().hex
        self.front = False
        self.started = request_started()
        # The request id its sender's `qk admissions withdraw` names, kept across this place's local waits (the first
        # wait's), and what a withdrawn line says of the work, both set by the Admission that waits in it.
        self.request, self.profile = None, None
        self.screen = False
        self.gate_timeout = False

    def register_remote_wait(self, label):
        """Publish a sender-owned farm-only request without reserving a place on this Mac.

        A zero freshness timestamp makes this an observable cancellation record only: it cannot
        hold any local admission back. Offers use kept() to arbitrate against withdrawal.
        """
        directory = slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        owner = ({} if os.environ.get("QUEUEKEEPER_DISPATCHED_FROM") or
                 os.environ.get("QUEUEKEEPER_QUEUE_GATE") else withdrawal_owner())
        start = process_start(os.getpid())
        if not start:
            raise OSError("the farm wait's process identity cannot be read")
        self.request = uuid.uuid4().hex
        origin = work_origin()
        self.profile = {"kind": "heavy", "label": label[:LABEL_LIMIT], "gateId": self.identity,
                        **({"origin": origin} if origin else {})}
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            waiters.append({"identity": self.identity, "request": self.request, "pid": os.getpid(),
                            "start": start, **born_field(os.getpid()), "label": label[:LABEL_LIMIT], "queuedAt": self.started,
                            "seen": 0, "ordinary": True, "withdrawOwner": owner,
                            **({"origin": origin} if origin else {})})
            record_queue(directory / QUEUE, waiters)

    def _offered(self, offering):
        """Mark under the coordination lock that this place's work is, or no longer is, offered to another Mac.
        A withdrawal accepted before the offer
        ends the request here instead: it logs it withdrawn, leaves the queue and raises Withdrawn, so that no offer
        is made. Nothing that goes wrong leaving an offer may stop the work."""
        directory = slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            mine = next((waiter for waiter in waiters if waiter["identity"] == self.identity), None)
            if not offering:
                if mine is not None and mine.pop("offer", None) is not None:
                    mine.pop("offerDispatch", None)
                    mine.pop("offerPreparing", None)
                    record_queue(directory / QUEUE, waiters)
                return
            self._end_if_withdrawn(directory, waiters, mine)
            # A remote offer may take the gate. Its own admission time then ends the
            # wait, even if much later this sender finally leaves the local queue.
            self.gate_timeout = False
            if mine is None: return
            mine["offer"] = True
            # Until bind_offer, this Mac alone decides a withdrawal (withdraw). An older Queuekeeper ignores the mark.
            mine["offerPreparing"] = True
            record_queue(directory / QUEUE, waiters)

    def _end_if_withdrawn(self, directory, waiters, mine):
        """End the request, by raising Withdrawn, if a withdrawal of it was accepted. The caller holds the queue lock."""
        if not ((self.request and withdrawal_requested(directory, self.request, self.identity))
                or (mine is not None and mine.get("withdrawRequested") is True)): return
        record_queue(directory / QUEUE, [waiter for waiter in waiters if waiter["identity"] != self.identity])
        append_log({"event": "withdrawn", "identity": self.request or self.identity, "pid": os.getpid(),
                    "outcome": "withdrawn", "waited": round(max(0.0, time.time() - self.started), 3),
                    "holders": None, "load": None, "busy": None, **(self.profile or {"kind": "heavy", "label": ""})})
        raise Withdrawn(f"admission request {self.request or self.identity} was withdrawn before it was "
                        "offered to another Mac; nothing ran")

    def bind_offer(self, journal):
        """Commit the current offer to one dispatch under the queue lock, just before it is sent. A withdrawal accepted
        while the offer was prepared raises Withdrawn, and the dispatch must not be sent. From here until
        offer_settled, only the dispatch can be withdrawn: journal names it, or is None when it takes no withdrawal."""
        directory = slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            mine = next((waiter for waiter in waiters if waiter["identity"] == self.identity), None)
            self._end_if_withdrawn(directory, waiters, mine)
            if mine is None or mine.get("offer") is not True: return
            mine.pop("offerPreparing", None)
            mine.pop("offerDispatch", None)
            if journal is not None and mine.get("request") == self.request: mine["offerDispatch"] = journal
            record_queue(directory / QUEUE, waiters)

    def offer_settled(self):
        """The bound dispatch ended with nothing run, so a withdrawal is this Mac's to decide again, until the next one
        is bound. The caller holds the queue lock."""
        queue = slot_directory() / QUEUE
        waiters = queued_requests(queue)
        mine = next((waiter for waiter in waiters if waiter["identity"] == self.identity), None)
        if mine is None or mine.get("offer") is not True: return
        mine.pop("offerDispatch", None)
        mine["offerPreparing"] = True
        record_queue(queue, waiters)

    def still_waiting(self):
        """Say that the work still waits for this Mac though its process is not asking now: the place goes on holding
        later work back as if it had just asked. `asked` keeps when it last did, for `qk admissions now`; its next
        attempt removes it. A place no longer in the queue, admitted or left, is not put back."""
        if self.screen:
            from . import offload_host
            if offload_host.screen(timeout=5)["state"] != "unlocked":
                self.leave()
                return
        directory = slot_directory()
        if not (directory / QUEUE).exists():
            return
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            mine = next((waiter for waiter in waiters if waiter["identity"] == self.identity), None)
            if mine is not None:
                if "seen" in mine: mine.setdefault("asked", mine["seen"])
                mine["seen"] = time.time()
                record_queue(directory / QUEUE, waiters)

    def stand_aside(self):
        """Hold nothing back from now on, as another Mac has started the work. The place keeps its arrival, and holds
        later work back again from its next attempt here, if that Mac hands the work back."""
        directory = slot_directory()
        if not (directory / QUEUE).exists():
            return
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            mine = next((waiter for waiter in waiters if waiter["identity"] == self.identity), None)
            if mine is not None and "seen" in mine:
                mine.setdefault("asked", mine["seen"])
                mine["seen"] = 0
                record_queue(directory / QUEUE, waiters)

    @contextlib.contextmanager
    def kept(self, unplaced, every=None):
        """Keep the place holding later work back while its process is away from this Mac's queue and unplaced()
        says that no Mac has taken the work: from a thread, every third of HEAVY_PLACE_SECONDS, it says the work
        still waits (still_waiting), until the block ends. It asks unplaced every TAKEN_POLL seconds, and stops for
        good the first time that does not say True. False says that another Mac started the work, and the place then
        holds nothing back at once (stand_aside): it used to for up to HEAVY_PLACE_SECONDS more, with slots free
        (vocaro/queuekeeper#494). None says that its placement cannot be told, and the place lapses
        HEAVY_PLACE_SECONDS after its last word. Without this an offer to the second
        Mac that kept a whole-host gate away for longer than HEAVY_PLACE_SECONDS let a later gate take the slots as
        they were freed (vocaro/queuekeeper#160). Nothing here may stop the work: a failure ends the keeping."""
        if every is None:
            try: every = float(os.environ.get("HEAVY_PLACE_SECONDS", str(PLACE_SECONDS))) / 3
            except ValueError: every = PLACE_SECONDS / 3
        done = threading.Event()

        def keep():
            with contextlib.suppress(Exception):
                said = time.monotonic()
                while not done.wait(min(every, TAKEN_POLL)):
                    placed = unplaced()
                    if placed is False: self.stand_aside()
                    if placed is not True: return
                    if time.monotonic() - said >= every:
                        self.still_waiting()
                        said = time.monotonic()
        keeper = threading.Thread(target=keep, daemon=True)
        self._offered(True)
        if every > 0: keeper.start()
        try: yield
        finally:
            done.set()
            # A keeper still waiting for the coordination lock changes nothing once the place has left the queue.
            if keeper.is_alive(): keeper.join(KEEPER_JOIN)
            with contextlib.suppress(Exception): self._offered(False)

    def leave(self):
        directory = slot_directory()
        if not (directory / QUEUE).exists():
            return
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = queued_requests(directory / QUEUE)
            if any(waiter["identity"] == self.identity for waiter in waiters):
                record_queue(directory / QUEUE, [waiter for waiter in waiters if waiter["identity"] != self.identity])
                if self.gate_timeout:
                    # The last local timeout became final. Do not count a second withdrawal.
                    append_log({"event": "gate-expired", "identity": self.identity, "pid": os.getpid(),
                                **self.profile})
                    self.gate_timeout = False


class AdmissionRecordError(RuntimeError):
    """An admission could not record its opening, before any command started."""


class AdmissionDeferred(RuntimeError):
    """A pending request temporarily cannot run here; its caller retains its arrival."""


class ForegroundDeferred(AdmissionDeferred):
    """A coordinated foreground request lost eligibility while waiting for host capacity."""


class Withdrawn(RuntimeError):
    """The caller withdrew this request before it received admission."""


class EnvironmentClaim:
    """The receiving host's claim for a surveyed registration. It never creates a guest or account.

    Every successful admission has a durable attempt, before any provider action is possible.
    The executor uses the attempt's prepare, run and dispose methods, then releases admission.
    """
    def __init__(self, registry, registration, *, parent_id, guest_gui=False, labels=(), attempt_id=None, dispatch=None):
        if not parent_id or registry.parent != parent_id:
            raise ValueError("the environment offer belongs to a different physical Mac")
        self.registry, self.registration = registry, registration
        self.parent_id = parent_id
        self.guest_gui, self.labels = guest_gui, tuple(labels)
        self.token, self.attempt = None, None
        from . import offload_host
        self.attempt_id = os.urandom(16).hex() if attempt_id is None else attempt_id
        self.dispatch = self.attempt_id if dispatch is None else dispatch
        if not offload_host.attempt_id(self.attempt_id) or not offload_host.environment_label(self.dispatch):
            raise ValueError("invalid environment attempt or dispatch identifier")
        self.replay()
        policy = offload_host.environment_limits()
        key = f"{registration['provider']}:{registration['profile']}"
        cost = policy["profiles"].get(key) if policy else None
        if cost is None: raise ValueError(f"no resource budget for {key}")
        self.width = cost["slots"]

    def replay(self):
        from . import offload_host
        existing = self.registry.attempt(self.attempt_id) or self.registry.attempt(self.dispatch)
        if existing is not None: raise offload_host.ExistingAttempt(offload_host.attempt_public(existing))

    def acquire(self, admission):
        from . import offload_host, remote
        from .environment_attempts import Attempt
        if offload_host.hardware_id() != self.parent_id:
            raise ValueError("the receiving Mac cannot confirm the offered physical hardware UUID")
        settings = offload_host.mac_settings()
        reading = {"takes": settings["takes"], "labels": settings["labels"], "settingsFile": settings["file"]}
        if reason := remote.unfit(reading, remote.HERE, admission.whole_host, admission.exclusive,
                                  admission.kind == "model", self.labels):
            raise ValueError(reason)
        if not admission.descriptors: raise ValueError("environment reservation needs physical host slots")
        item = self.registration
        width = admission.maximum if admission.exclusive or admission.whole_host else len(admission.descriptors)
        slots = list(range(admission.maximum)) if admission.exclusive or admission.whole_host else [
            slot for slot, _fd in admission.descriptors]
        self.token = self.registry.reserve_admitted(item, admitted_width=width, guest_gui=self.guest_gui,
                                            expected_provisioning=item.get("provisioningId", item.get("baseline", {}).get("provisioningId") if item.get("baseline") else None),
                                            attempt={"id": self.attempt_id, "dispatch": self.dispatch,
                                                     "owner": offload_host.environment_supervisor(), "slots": slots,
                                                     "model": admission.model, "admission": admission.identity,
                                                     "request": admission.request,
                                                     "job": offload_host.environment_job(admission.origin,
                                                                                         admission.wait_lane)})
        self.attempt = Attempt(self.registry, self.registry.attempt(self.attempt_id))

    def begin(self):
        if self.attempt is None: raise ValueError("environment allocation requires a host admission and reservation")
        self.attempt.begin()

    def confirm_end(self):
        if self.attempt is None or self.attempt.record["state"] != "released":
            raise ValueError("environment teardown needs provider-confirmed evidence and absence")

    def release(self):
        if self.token is not None:
            # If reading the opening record failed, a durable reservation may remain for recovery.
            from .processes import Unconfirmed
            if self.attempt is None:
                raise Unconfirmed("environment opening is unconfirmed; the host reservation remains held")
            self.attempt.abandon()
            self.token = None
            if self.attempt.record["state"] != "released":
                raise Unconfirmed("environment teardown is unconfirmed; the host reservation remains held")


class Admission:
    def __init__(self, label, exclusive=False, timeout=5400, model=False, whole_host=False, place=None, placement=None,
                 supervised=False, *, wait_lane=None, limit=None, timing_lane=None, width=1, environment=None,
                 eligibility=None, waiting_assertion=None, slot_source=None, foreground=False):
        self.eligibility, self.waiting_assertion = eligibility, waiting_assertion
        self.near_front = False
        self.label, self.exclusive, self.timeout = label, exclusive, timeout
        # The seconds its command may run, when its caller states a limit of its own (`qk admit --time-limit`): its
        # entry then says when that limit ends (limitEndsAt), which a waiter behind exclusive or whole-host work
        # judges its own deadline by (_late, vocaro/queuekeeper#255). None states nothing.
        self.limit = limit
        # A configured lane's timing identity, for a waiter's deadline warning.
        self.timing_lane = timing_lane
        # The owner holding the host at the latest refusal, and the holders whose late limit this wait said already.
        self.blocking_holder, self.said_late = None, set()
        # Whether this process starts every command of the admission through processes.supervise, as qk admit, qk run
        # and the resource CLI do, so that supervision records each before it starts it: then an entry whose record
        # names no command ended before its first, and recovery checks its owner's process group instead (#315). A
        # caller that runs its own commands, which may record none, leaves it False.
        self.supervised = supervised
        # Why the work is asking this Mac, for its admitted and withdrawn lines, or None: whether queuekeeper placed it
        # among the Macs and why it is here (offered, because), or the Mac that sent it (dispatchedFrom).
        # `qk admissions usage` counts it.
        self.placement = placement
        # Exclusive work holds the host, the model with it.
        self.model = model or exclusive
        # A whole-host lane, a gate that runs a project's suites side by side, takes every guaranteed slot, so
        # that a second such lane never runs beside it on this Mac; a lighter heavy lane still shares, beyond
        # them. Exclusive work holds every slot already.
        self.whole_host = bool(whole_host) and not exclusive
        # A lane that declares a width counts as that many guaranteed slots (vocaro/queuekeeper#494); see _widen.
        if type(width) is not int or width < 1: raise ValueError(f"Invalid admission width {width!r}")
        self.environment = environment
        lane_width = width
        if environment is not None: width = max(width, environment.width)
        self.asked_width, self.wide = width, 0
        # What asked for the whole Mac, when its caller says (slot_sources), or the width that _widen finds to; and
        # whether the request asked for the Mac's foreground, which takes no slot. Both are only recorded and said:
        # they decide nothing (vocaro/queuekeeper#735).
        self.slot_source = slot_source if self.exclusive or self.whole_host else None
        self.foreground = bool(foreground)
        self.kind = "exclusive" if exclusive else "model" if model else "heavy"
        # Where the work comes from, which its guard entry and wait record carry for `qk admissions now`.
        self.origin = work_origin()
        # When the request began to wait, and when it was admitted, by the monotonic clock.
        self.started, self.admitted = time.monotonic(), None
        self.held_seconds, self.asleep_began = None, None
        self.directory = slot_directory()
        # Each from its environment variable, the host's limits file or the default (#49).
        found = limits()
        self.slots, self.maximum = found["slots"][0], found["slotsMax"][0]
        if environment is not None and environment.width > self.maximum:
            raise ValueError("environment CPU width exceeds the physical Mac's maximum admission slots")
        self._widen()
        if self.slot_source == slot_sources.LANE_WIDTH and width > lane_width:
            self.slot_source = slot_sources.ENVIRONMENT_WIDTH
        self.busy_limit = float(found["busyLimit"][0])
        # Each limit as a refusal quotes it: whose it is and where it comes from (vocaro/queuekeeper#29). The Mac is
        # named, not "this Mac": another Mac's refusal is relayed to the Mac that offered it the work.
        from . import offload_host
        self.said = limits_words(found, offload_host.mac_name())
        self.wait_lane = offload_host.wait_lane_name(wait_lane)
        # The CPU's busy share, read over about BUSY_WINDOW seconds, shows a new job only once it has started work.
        self.settle = float(found["settleSeconds"][0])
        self.poll = float(os.environ.get("HEAVY_POLL_SECONDS", "1"))
        # How long a dead or uncertain entry that recovery left waits before it is checked again.
        self.recheck = float(os.environ.get("HEAVY_RECOVER_SECONDS", "60"))
        # How long a queued request holds later work back after it last asked (_holds).
        self.hold = float(os.environ.get("HEAVY_PLACE_SECONDS", str(PLACE_SECONDS)))
        # How quiet the Mac must read before an exclusive command starts, and how long it may wait for that (#121).
        self.quiet_limit = float(os.environ.get("HEAVY_QUIET_LIMIT", str(QUIET_LIMIT)))
        self.quiet_seconds = float(os.environ.get("HEAVY_QUIET_SECONDS", str(QUIET_SECONDS)))
        # What the settle found, for the ended line, and the reading variables it replaced, for the end to restore.
        self.settled, self.told = None, None
        if self.slots < 1 or self.maximum < self.slots or self.settle < 0 or self.poll <= 0 or timeout < 0 \
                or (limit is not None and not (math.isfinite(limit) and limit > 0)) \
                or self.recheck < 0 or self.hold < 0 or not math.isfinite(self.quiet_limit) or self.quiet_limit < 0 \
                or not math.isfinite(self.quiet_seconds) or self.quiet_seconds < 0:
            raise ValueError("Invalid resource limits")
        # Why the latest attempt was refused: its kind, which the log counts (#49), and the waiting message,
        # which names the limit that refused it and its value beside what the attempt read.
        # guard: the guard is unreadable or not in admission's format and needs inspection; stranded: a dead or
        # uncertain entry recovery left is counted among the busy slots, or as the model's holder (#89);
        # exclusive: exclusive work holds the host or is queued ahead; wholeHost: a whole-host request queued ahead
        # keeps the guaranteed slots, one of them free; model: another run holds the model; slots: every slot the request may take is busy; settle, cpu or memory: the settling time, the
        # CPU's busy share or memory pressure withholds a slot beyond the guaranteed ones; an older toolkit's
        # load, the load average that once did. An older toolkit's log
        # lines also count legacy, a gate holding ExampleProject's former host lock, which no longer refuses (#25).
        self.refusal = self.waiting = self.blocker = None
        # The dead or uncertain entries recovery left, by identity: when they were checked, and why they stayed.
        self.unrecovered = {}
        # The identities of the entries this request's attempts freed, their owners ended or unknown (free_holder).
        self.reclaimed = []
        # The latest attempt's stranded entries, those recovery left: by identity, the entry and why it stayed;
        # then, as counted, each one's identity, entry, why, the slots it is counted as and whether the model.
        self.stranded, self.counted = {}, []
        # The slots and records the latest attempt read from this Mac's environment journal; whether each record's
        # supervisor ran and when that was read; and those records that refused the attempt, for the log (#691).
        self.charged, self.supervisors, self.environment_records, self.mac = (set(), []), {}, [], None
        # For the log line: the refused attempts by kind, in the order the kinds first refused it; the holders
        # when it asked; the first, last and highest one-minute load its attempts read, and so of the CPU's busy
        # share; the latest attempt's busy share and the seconds it spans; and the highest memory pressure level
        # read beside its refusals.
        self.refusals, self.blockers = Counter(), Counter()
        # The refused attempts that a whole-host lane's kept slots refused backfill, by the cause the latest attempt
        # named (BACKFILL_REFUSAL_WORDS); backfill_cause is the latest attempt's, None when it was not refused so.
        self.backfill_refusals, self.backfill_cause = Counter(), None
        self.holders = self.loads = self.memory = None
        self.busies, self.busy = None, (None, None)
        # kept_aside: publishing at the usual path failed, so this request's guard goes in the slot directory.
        self.guard, self.said_aside, self.kept_aside = guard_path(os.environ), False, False
        # Whether an entry whose slots nothing holds was vouched for, and when that was read, by identity (_genuine).
        self.vouched = {}
        # All requests waiting for admission, first come first.
        self.queue = self.directory / QUEUE
        self.identity = uuid.uuid4().hex
        # The identity of its queued record: its place's, kept across this process's successive admissions, or its own.
        self.place = place
        self.ordered = place.started if place is not None else request_started()
        self.queued_as = place.identity if place is not None else self.identity
        # A receiver passes the sender's place. Keep its identity for observation too, even
        # when this Mac has enough slots to admit the same gate as a wide lane.
        # A VM lane's receiver starts no command of its own to carry it, so it has the place from its caller's block.
        self.kin = os.environ.get(PLACE) or (request_place() if environment is not None else None)
        self.gate_id = (self.kin or self.queued_as) if self.whole_host or self.wide else None
        # The id `qk admissions withdraw` names: its place's, the first wait's, kept across the place's waits and the
        # offers between them, or its own.
        if place is not None:
            if place.request is None: place.request = self.identity
            place.gate_timeout = False
            place.profile = {"kind": self.kind, "label": self.label[:LABEL_LIMIT], "wholeHost": self.whole_host,
                             **({"gateId": self.gate_id} if self.gate_id else {}),
                             **({"origin": self.origin} if self.origin else {}),
                             **({"width": self.wide} if self.wide else {}), **self.recorded_source}
        self.request = place.request if place is not None else self.identity
        # What supervision in this process sees of each command, for the entry's recovery, and
        # whether a line failed to reach it, which ends recording. Lane groups supervise in threads.
        self.process_record = record_path(self.guard, self.identity)
        self.unrecorded, self.recording = False, threading.Lock()
        # Why a write of this admission found the disk full (errno ENOSPC), once one has: what supervision then stops
        # its commands for (short_of_space, vocaro/queuekeeper#162).
        self.out_of_space = None
        self.descriptors = []
        # The model lock's descriptor while admission holds it.
        self.held_model = None
        self.caffeinate = None
        self.previous = None
        self.reused = False
        self.queued = False
        # This request's observation record while it waits (WAITS), when it last wrote it by the monotonic clock, and
        # whether writing it failed, which ends it for this request and changes nothing else.
        self.wait_record = self.directory / WAITS / f"{self.request}.json"
        self.observed_at, self.unobserved, self.owner_start = None, False, None
        self.withdraw_owner = {}
        # What this request was admitted on as backfill beside a waiting whole-host lane (_backfill), for its admitted
        # and ended lines, or None; and the timing baselines it judged by, with when each was read.
        self.backfill, self.baselines = None, {}
        # The queued exclusive requests this one-slot request passed, for its admitted line, or None (_pass).
        self.passed = None

    def _widen(self):
        """Settle the width the request asked for against this Mac's slots, which every Mac sets for itself. A lane that
        declares a width takes that many slots, the guaranteed ones first and then slots beyond them, and the rest of
        the Mac stays open to one-slot work. A width that reaches every slot up to HEAVY_SLOTS_MAX, or goes past them,
        is a whole-host lane: nothing on a Mac can be wider than all of it, and the clamp is this Mac's own, so one lane
        is whole-host on a small Mac and wide on a larger one. A whole-host lane takes the guaranteed slots and holds the
        rest of the Mac closed. Exclusive work holds every slot already, and a width of 1 is ordinary work."""
        if self.exclusive or self.whole_host or self.asked_width < 2: return
        if self.asked_width >= self.maximum: self.whole_host, self.slot_source = True, slot_sources.LANE_WIDTH
        else: self.wide = self.asked_width

    @property
    def recorded_source(self):
        """What every record of this request says of its slots' source and of the foreground (slot_sources)."""
        by_width = self.slot_source in (slot_sources.LANE_WIDTH, slot_sources.ENVIRONMENT_WIDTH)
        return {**({"slotSource": self.slot_source} if self.slot_source else {}),
                **({"askedWidth": self.asked_width} if by_width else {}), "foreground": self.foreground}

    @property
    def ordinary(self):
        """Whether the request is one-slot work: neither exclusive, whole-host nor wide."""
        return not (self.exclusive or self.whole_host or self.wide)

    @property
    def queue_kind(self):
        return "exclusive" if self.exclusive else "wholeHost" if self.whole_host else "wide" if self.wide else "ordinary"

    def _observe(self):
        """Publish what this waiting request waits for, for `qk admissions now`: at its first refusal, and then at most
        every OBSERVE_SECONDS. Never a reason to change admission: a failure is said once and ends the record."""
        now = time.monotonic()
        if self.unobserved or (self.observed_at is not None and now - self.observed_at < OBSERVE_SECONDS): return
        first = self.observed_at is None
        self.observed_at = now
        staged = None
        try:
            folder = self.wait_record.parent
            folder.mkdir(mode=0o700, exist_ok=True)
            if self.owner_start is None:
                self.owner_start = process_start(os.getpid())
                if self.owner_start is None: raise OSError("the waiting process's identity cannot be read")
                # A farm dispatch or a shared merge-queue gate is not its launching session's private request.
                if not (os.environ.get("QUEUEKEEPER_DISPATCHED_FROM") or os.environ.get("QUEUEKEEPER_QUEUE_GATE")):
                    self.withdraw_owner = withdrawal_owner()
            waited = now - self.started
            record = {"schemaVersion": WAIT_SCHEMA, "identity": self.queued_as, "request": self.request,
                      "pid": os.getpid(), "start": self.owner_start, **born_field(os.getpid()),
                      "label": self.label[:LABEL_LIMIT],
                      "queueKind": self.queue_kind, **({"width": self.wide} if self.wide else {}),
                      **self.recorded_source,
                      "model": self.model, "queuedAt": self.ordered, "startedAt": time.time() - waited,
                      "sampledAt": time.time(), "waited": round(waited, 3), "refusal": self.refusal,
                      "reason": self.waiting, **({"origin": self.origin} if self.origin else {})}
            if self.wait_lane: record["lane"] = self.wait_lane
            if self.environment is not None:
                record["environment"] = {key: self.environment.registration[key] for key in ("provider", "profile")}
            if self.withdraw_owner: record["withdrawOwner"] = self.withdraw_owner
            if dispatch := os.environ.get("QUEUEKEEPER_WITHDRAW_DISPATCH"):
                record["withdrawDispatch"] = dispatch
            with tempfile.NamedTemporaryFile("w", dir=folder, prefix=f".{self.request}.", delete=False) as stream:
                staged = Path(stream.name)
                json.dump(record, stream)
            staged.replace(self.wait_record)
            staged = None
            if first:
                # Another waiter's crash is no failure of this record.
                with contextlib.suppress(Exception): sweep_waits(folder)
        except Exception as error:
            self.unobserved = True
            with contextlib.suppress(Exception):
                print(f"heavy: what this request waits for was not recorded for `qk admissions now`: {error}",
                      file=sys.stderr, flush=True)
        finally:
            if staged is not None:
                with contextlib.suppress(OSError): staged.unlink()

    def _unobserve(self):
        """This request no longer waits, however its wait ended: its observation record goes."""
        if self.observed_at is None: return
        with contextlib.suppress(OSError): self.wait_record.unlink(missing_ok=True)

    def _recorded(self):
        """The published guard, whether or not its owners run, or None if it is unreadable or not in admission's
        format (entries)."""
        from . import offload_host
        try:
            value = json.loads(offload_host.own_text(self.guard))
        except (OSError, ValueError):
            return None
        return value if entries(value) is not None else None

    def _place_guard(self):
        """Where this request's guard entry goes, chosen again at each attempt under the coordination lock: another
        account may have taken the usual name since."""
        from . import offload_host
        usual, aside = offload_host.guard_places(os.environ, GATE_LOCK)
        self.guard = guard_path(os.environ)
        if aside is not None and self.guard == usual and (self.kept_aside or usual.exists() and self._recorded() is None):
            self.guard = aside
        self.process_record = record_path(self.guard, self.identity)
        if self.guard != usual and not self.said_aside:
            self.said_aside = True
            print(f"heavy: admission keeps its guard at {self.guard}, since {usual} is not a "
                  "guard it can use", file=sys.stderr, flush=True)

    def _guard(self):
        """The published guard, or None, with the refusal naming why, when it is unreadable or not in admission's
        format. A guard admission cannot read is never overwritten: whatever wrote it may still run what it records.

        An entry whose owner admission cannot confirm running, its process ended or unknown (liveness), is freed here
        at once, what is left of it stopped (free_holder): uncertainty about a holder never keeps a slot held (the
        owner's decision, 2026-11-13, vocaro/queuekeeper#23). An uncertain entry whose owner still runs is recovered
        here, as `qk admissions recover` would recover it. One recovery leaves is checked again after
        HEAVY_RECOVER_SECONDS. Until then it stays in self.stranded, and the attempt counts it as the slots it held
        (#89)."""
        self.stranded = {}
        if not self.guard.exists():
            return {"vocaroEngineering": 1, "owners": {}}
        value = self._recorded()
        if value is None:
            self.refusal, self.waiting = "guard", (f"the guard {self.guard} is unreadable or not in admission's format "
                                                   f"and requires inspection; `{qk_said('admissions recover')}` lists it")
            return None
        from . import offload_host
        exposed = offload_host.exposed(self.guard)
        for identity, owner in list(value["owners"].items()):
            condition, how = liveness(owner)
            if condition == "running" and exposed and not self._genuine(identity):
                # An old guard, put back: its process went on to other work.
                del value["owners"][identity]
                if value["owners"]: publish_guard(self.guard, value)
                else: self.guard.unlink(missing_ok=True)
                print(f"heavy: dropped an entry of {self.guard} that nothing shows as admitted now: "
                      f"{str(owner['label'])[:LABEL_LIMIT]}, PID {owner['pid']}", file=sys.stderr, flush=True)
                continue
            if condition != "running":
                line = free_holder(self.guard, self.directory, self.maximum, value, identity, condition, how,
                                   stop=not exposed or self._vouched(identity),
                                   by={"identity": self.identity, "pid": os.getpid(), "label": self.label[:LABEL_LIMIT]})
                self.unrecovered.pop(identity, None)
                self.reclaimed.append(identity)
                print(f"heavy: {reclaimed_words(line)}", file=sys.stderr, flush=True)
                continue
            if not owner.get("uncertain"):
                continue
            why = self._reclaim(value, identity)
            if why is not None:
                self.stranded[identity] = (owner, why)
        return value

    def _genuine(self, identity):
        """Whether an entry whose owner runs, in a guard another account could have put there, is an admission of now:
        something holds a slot whose file names it, or this account's own records vouch for it (_vouched), which are
        read again after HEAVY_RECOVER_SECONDS. The caller holds the coordination lock."""
        for name in self._named_by(identity):
            try: fd = os.open(self.directory / name, os.O_RDWR)
            except OSError: continue
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: return True
            finally: os.close(fd)
        now = time.monotonic()
        read = self.vouched.get(identity)
        if read is None or now - read[0] >= self.recheck: read = self.vouched[identity] = (now, self._vouched(identity))
        return read[1]

    def _named_by(self, identity):
        """The lock files of the slot directory that name this identity as their last holder."""
        return [name for name in ("model", *(f"slot{slot}" for slot in range(self.maximum))) if self._names(name, identity)]

    def _vouched(self, identity):
        """Whether what only this account can write shows an entry as an admission that has not gone: the admission log,
        or, where the log does not name it, a lock file that does."""
        said = logged(identity)
        return said == "open" or said is None and bool(self._named_by(identity))

    def _count_stranded(self):
        """Count each stranded entry as the slots it held: every slot up to HEAVY_SLOTS_MAX for exclusive work, and
        otherwise the slots whose files name its identity, as every admission writes them. An entry whose slot
        files no longer name it is counted as the lowest slot not already counted. An entry that held the model
        is counted as its holder. Returns the slots counted and whether the model is."""
        self.counted, reserved, unnamed = [], set(), []
        for identity, (owner, why) in self.stranded.items():
            if owner.get("exclusive"):
                slots = list(range(self.maximum))
            else:
                slots = [slot for slot in range(self.maximum) if self._names(f"slot{slot}", identity)]
                if not slots: unnamed.append(len(self.counted))
            reserved.update(slots)
            self.counted.append([identity, owner, why, slots, bool(owner.get("model") or owner.get("exclusive"))])
        for index in unnamed:
            free = [slot for slot in range(self.maximum) if slot not in reserved]
            if free:
                self.counted[index][3] = free[:1]
                reserved.add(free[0])
        return reserved, any(model for *_rest, model in self.counted)

    def _names(self, name, identity):
        """Whether the lock file of that name in the slot directory names this identity as its last holder."""
        try:
            written = (self.directory / name).read_text(errors="replace").split(" ", 2)
        except OSError:
            return False
        return len(written) > 1 and written[1] == identity

    def _stranded_text(self):
        """The stranded entries counted, for a waiting message: each with why recovery left it and what it is
        counted as, and the command that lists them."""
        def held(slots, model):
            named = f"slot{'s' if len(slots) > 1 else ''} {', '.join(map(str, slots))}" if slots else ""
            return " and ".join(part for part in [named, "the model" if model else ""] if part) or "nothing"
        described = [f"the guard entry of {str(owner.get('label') or 'an unnamed owner')[:LABEL_LIMIT]}, PID {owner['pid']}, is "
                     f"{'uncertain' if owner.get('uncertain') else 'dead'} and requires inspection ({why}), and is "
                     f"counted as {held(slots, model)}" for _identity, owner, why, slots, model in self.counted]
        return "; ".join(described) + (f"; `{qk_said('admissions recover')}` lists "
                                       f"{'it' if len(described) == 1 else 'them'}")

    def _refused_beside_stranded(self):
        """Name the stranded entries counted in the refusal the attempt just made, which they then count as."""
        if self.counted:
            self.refusal, self.waiting = "stranded", f"{self.waiting}; {self._stranded_text()}"

    def _refused_for_records(self, short):
        """Name the VM setup or guest records that refused the attempt, when it lacked `short`, "slots" or "model", only
        because this Mac's environment journal counts them as held (vocaro/queuekeeper#691): no lock is held for such a
        slot, so no holder is named for it. A slot that running work holds as well is that work's. A journal that cannot
        be read counts as everything held, and is named instead of busy slots. The recovery command is given only for a
        record whose supervisor is gone, with the Mac to run it on, since another Mac may show the message. A failure
        here leaves the refusal as it was, and is logged."""
        slots, charges = self.charged
        if short is None or not charges: return
        from . import environment_attempts
        try:
            if charges[0][0] == "journal":
                _kind, name, record = charges[0]
                mac = self._mac()
                self.refusal, self.blocker = short, "environmentRecord"
                self.waiting = (f"the environment journal of {mac}, {name}, cannot be read ({record['why']}), so every "
                                f"slot and the model are counted as held; `qk doctor` on {mac} checks it")
                self.environment_records = [{"record": "journal", "name": name, "why": record["why"]}]
                return
            if short == "model":
                # Exclusive work asks for the model first, and lacks every other record's slots as well.
                named = [charge for charge in charges if self.exclusive or charge[2]["model"]]
            else:
                idle = slots - set(self._busy_slots(slots))
                # With no guaranteed slot among them, only a request refused for a slot beyond those lacks one.
                if not idle or (min(idle) >= self.slots and (self.refusal != "slots" or self.blocker == "guaranteedSlots")):
                    return
                named = [charge for charge in charges
                         if any(slot in idle or slot >= self.maximum for slot in charge[2]["slots"])]
            said, records = [], []
            for kind, name, record in named:
                alive = self._supervisor_runs(name, record["owner"])
                recovery = environment_attempts.recovery_command(kind, record) if alive is False else None
                said.append(f"{environment_attempts.charge_words(kind, record)}; " + (
                    "its supervisor still runs" if alive else "whether its supervisor still runs is unknown"
                    if alive is None else f"its supervisor is gone: run `{recovery}` on {self._mac()}"))
                records.append({"record": kind, "name": name, "profile": record["profile"], "slots": record["slots"],
                                "model": record["model"],
                                "supervisor": {True: "running", False: "gone", None: "unknown"}[alive],
                                **({"recovery": recovery} if recovery else {})})
            if not records: return
            if len(said) > HOLDERS_NAMED: said[HOLDERS_NAMED:] = [f"and {len(said) - HOLDERS_NAMED} more"]
            self.waiting, self.blocker = f"{self.waiting}; {'; '.join(said)}", "environmentRecord"
            self.environment_records = records
        except Exception as error:  # Whatever fails, the request is refused as it would have been.
            self.environment_records = [{"error": str(error)}]

    def _mac(self):
        """This Mac's name, read once, since every refusal asks."""
        from . import offload_host
        if self.mac is None: self.mac = offload_host.mac_name()
        return self.mac

    def _supervisor_runs(self, name, owner):
        """Whether a record's supervisor runs: True, False once it is gone or was let go, or None when that cannot be
        read. Read again only after HEAVY_RECOVER_SECONDS, since it starts a process and every refusal asks."""
        if owner is None: return False
        from . import offload_host
        key, now = (name, owner["token"]), time.monotonic()
        read = self.supervisors.get(key)
        if read is None or now - read[0] >= self.recheck:
            read = self.supervisors[key] = (now, offload_host.supervisor_alive(owner))
        return read[1]

    def _reclaim(self, state, identity):
        """Recover a dead or uncertain entry: None once it is removed, or why it stays. An entry that stays is
        checked again only after HEAVY_RECOVER_SECONDS, since a census reads every process on the host."""
        now = time.monotonic()
        checked = self.unrecovered.get(identity)
        if checked is not None and now - checked[0] < self.recheck:
            return checked[1]
        removed, message, why = reclaim(self.guard, state, identity, automatic=True)
        if removed:
            self.unrecovered.pop(identity, None)
            print(f"heavy: {message}", file=sys.stderr, flush=True)
            return None
        self.unrecovered[identity] = (now, why)
        return why

    def _waiters(self):
        return queued_requests(self.queue)

    def _record(self, waiters):
        record_queue(self.queue, waiters)

    def _active(self, waiter):
        """A retained place counts only while it has asked or been renewed (Place.kept) within HEAVY_PLACE_SECONDS."""
        if waiter.get("withdrawRequested") is True: return False
        seen = waiter.get("seen")
        if "seen" not in waiter and not (waiter.get("wholeHost") or waiter.get("ordinary")):
            return True  # Older exclusive records have no freshness field.
        from . import offload_host
        return (isinstance(seen, (int, float)) and not isinstance(seen, bool) and time.time() - seen < self.hold
                and offload_host.checkout_place_ready(waiter))

    def _holds(self, waiter):
        """Ordinary requests can share slots with each other. Other active requests hold later work back."""
        return (waiter.get("front") or not (waiter.get("ordinary") and self.ordinary)) and self._active(waiter)

    def _log(self, event, **fields):
        """Append this request's line to the admission log. The caller holds the coordination lock."""
        append_log({"event": event, "identity": self.identity, "pid": os.getpid(), "kind": self.kind,
                    **({"gateId": self.gate_id} if self.gate_id else {}),
                    "label": self.label[:LABEL_LIMIT], **({"origin": self.origin} if self.origin else {}), **fields})

    def _seen(self):
        """What the request saw, for its admitted or withdrawn line (#49): the holders and the one-minute load
        when it asked, and, once an attempt was refused, why it waited."""
        fields = {"holders": self.holders, "load": self.loads[0] if self.loads else None,
                  "busy": self.busies[0] if self.busies else None, **self.recorded_source,
                  **({"placement": self.placement} if self.placement else {})}
        if self.counted:
            # The stranded entries recovery left, which the latest attempt counted as the slots they held (#89).
            fields["stranded"] = [{"identity": identity, "pid": owner["pid"], "label": str(owner.get("label"))[:LABEL_LIMIT],
                                   "uncertain": bool(owner.get("uncertain")), "why": why, "slots": slots, "model": model}
                                  for identity, owner, why, slots, model in self.counted]
        if self.environment_records:
            # The VM setup or guest records that refused the latest attempt (_refused_for_records).
            fields["environmentRecords"] = self.environment_records
        if self.reclaimed:
            # The entries its attempts freed, each with a `reclaimed` line of its own (vocaro/queuekeeper#23).
            fields["reclaimed"] = list(self.reclaimed)
        if self.refusals:
            last, peak = self.loads[1:] if self.loads else (None, None)
            busy_last, busy_peak = self.busies[1:] if self.busies else (None, None)
            fields["wait"] = {"refusals": dict(self.refusals), "blockers": dict(self.blockers),
                              "first": next(iter(self.refusals)), "last": self.refusal,
                              "load": {"last": last, "max": peak}, "busy": {"last": busy_last, "max": busy_peak},
                              "memory": self.memory,
                              **({"backfillRefusals": dict(self.backfill_refusals)} if self.backfill_refusals else {})}
        return fields

    def _count(self):
        """Count the refusal of the attempt just made by its kind, and read the memory pressure beside it."""
        self.refusals[self.refusal] += 1
        blocker = self.refusal if self.refusal == "stranded" else self.blocker or self.refusal
        if blocker == "guaranteedSlots":
            busy = self.busy[0]
            if busy is None:
                blocker += "CpuUnknown"
            else:
                blocker += "CpuUnder" if busy < self.busy_limit else "CpuAtLimit"
        self.blockers[blocker] += 1
        # _held_back can replace a provisional refusal with the exclusive holder (#600).
        if blocker == "wholeHostAhead" and self.backfill_cause:
            self.backfill_refusals[self.backfill_cause] += 1
        level = memory_level()
        if level is not None: self.memory = max(level, self.memory or 0)

    def _withdraw(self, error):
        """Log that this request stopped waiting without admission, and take it out of the queue if it is there."""
        from queuekeeper.processes import Interrupted
        with (self.directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            waiters = self._waiters() if self.queued else []
            mine = next((waiter for waiter in waiters if waiter.get("request") == self.request), None)
            if withdrawal_requested(self.directory, self.request, self.queued_as):
                error = self._withdrawn()
            # A withdrawal accepted before the timeout must end the run, including any further farm offers.
            if mine is not None and mine.get("withdrawRequested") is True and not isinstance(error, Withdrawn):
                error = self._withdrawn()
            outcome = ("withdrawn" if isinstance(error, Withdrawn)
                       else "stopped" if isinstance(error, (Interrupted, KeyboardInterrupt))
                       else "timed-out" if isinstance(error, TimeoutError)
                       else "ineligible" if isinstance(error, AdmissionDeferred) else "failed")
            if self.queued:
                # A timed-out wait keeps its place for another offer, with no active request left to withdraw.
                if self.place is not None and outcome == "timed-out":
                    self.place.gate_timeout = self.whole_host and not self.kin
                    # The request id stays, for `qk admissions withdraw` between waits and offers (#411); the owner
                    # goes with it, as the observation record that held it ends with this wait.
                    if mine is not None:
                        if self.withdraw_owner: mine["withdrawOwner"] = self.withdraw_owner
                        self._record(waiters)
                else:
                    self._record([waiter for waiter in waiters if waiter["identity"] != self.queued_as])
            self._log("withdrawn", outcome=outcome, waited=round(time.monotonic() - self.started, 3),
                      **({"retained": True} if self.gate_id and self.place and outcome == "timed-out" else {}),
                      wholeHost=self.whole_host, **({"width": self.wide} if self.wide else {}), **self._seen())
        self.queued = False
        return error

    def _withdrawn(self):
        return Withdrawn(f"admission request {self.request} was withdrawn while waiting; nothing ran")

    def _extra_refusal(self):
        """Why no slot beyond the guaranteed ones may be taken now, as the refusal's kind and its reason, or None.
        The reason names the limit that refuses and its value beside what was read (#49)."""
        if self.maximum == self.slots:
            return "slots", f"{self.said['slotsMax']} allows none beyond them"
        settling = time.time() - last_admission(self.directory, self.maximum)
        if settling < self.settle:
            return "settle", (f"the CPU does not yet show the job admitted {int(settling)}s ago, "
                              f"within HEAVY_SETTLE_SECONDS={self.settle:g}")
        busy, seconds = self.busy
        if busy is None and seconds is not None:
            # The samples kept do not span a reading yet: the next attempts' will.
            return "settle", f"the CPU has been read over {seconds:g}s, short of the {BUSY_MINIMUM:g}s a reading spans"
        return judged(busy, self.busy_limit, memory_level, self.said["busyLimit"])

    def _over_limit(self, state):
        """Why this Mac admits no more work into a guaranteed slot now, or None: its CPU reads at or above its limit
        while work admitted here runs. A Mac's CPU limit bounds every admission but the first: over it, a guaranteed
        slot opens only while nothing admitted runs here, so that load which never asks admission can delay work but
        never stop all of it (the owner's decision, 2026-11-17, vocaro/queuekeeper#211). It reversed the rule of
        2026-11-07 that a guaranteed slot admits at any reading, under which three wide lanes held a Mac over its
        limit. Only a reading refuses: a busy share that cannot be read, or that spans too little yet, admits as
        before. Work runs here while the guard records an admission, or another slot is held, as by a caller of the
        old slot API. An entry recovery left whose owner has ended is neither, since it could then hold every request
        back for good; it is counted as the slots it held, as before. The caller holds the coordination lock and has
        taken this request's slots."""
        busy = self.busy[0]
        if busy is None or busy < self.busy_limit:
            return None
        if not any(identity not in self.stranded for identity in state["owners"]) and not self._others_hold():
            return None
        return (f"the CPU is {busy:.0f}% busy, at or above {self.said['busyLimit']}, and admitted work runs here: over "
                "its CPU limit a Mac admits only its first job")

    def _others_hold(self):
        """Whether a slot this request did not take is held now: probed and let go at once, under the coordination
        lock."""
        mine = {slot for slot, _fd in self.descriptors}
        from . import offload_host
        if offload_host.environment_slots(self.maximum) - mine: return True
        for slot in range(self.maximum):
            if slot in mine: continue
            try:
                fd = os.open(self.directory / f"slot{slot}", os.O_RDWR)
            except FileNotFoundError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                os.close(fd)
        return False

    def _take_model(self):
        """The model lock's descriptor, or None with its holder named. The caller holds the coordination lock,
        under which every holder writes its identity, so the lock's holder is the one its file names."""
        fd = os.open(self.directory / "model", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.pread(fd, 4096, 0).decode(errors="replace").strip().split(" ", 2)
            os.close(fd)
            self.refusal, self.waiting = "model", ("the on-device model, one run at a time, is held by "
                                                   f"{holder[2] if len(holder) == 3 else 'an unnamed holder'}")
            return None
        return fd

    def _release(self):
        for _slot, fd in self.descriptors:
            os.close(fd)
        if self.held_model is not None:
            os.close(self.held_model)
        self.descriptors, self.held_model = [], None

    def _extra_slot(self, reserved=(), kept=None):
        """A slot beyond the guaranteed ones while the host shows spare capacity, or None. kept is the whole-host
        request queued ahead, for which the guaranteed slots are kept: a refusal then says so when one of them is
        free, as the kind wholeHost, since the request would otherwise have taken it."""
        refusal = self._extra_refusal()
        if refusal is None:
            taken = take_slot(self.directory, self.maximum, start=self.slots, skip=reserved)
            if taken is not None:
                return taken
            refusal = "slots", (f"so is every slot up to {self.said['slotsMax']}" if kept is None else
                                f"every slot beyond them up to {self.said['slotsMax']} is busy")
        kind, reason = refusal
        free = None
        if kept is not None:
            # Whether a guaranteed slot is free: probed and let go at once, under the coordination lock.
            free = take_slot(self.directory, self.slots, skip=reserved)
            if free is not None: os.close(free[1])
        if free is not None:
            self.blocker = "wholeHostAhead"
            self.refusal, self.waiting = "wholeHost", (f"a guaranteed slot is free but kept for a whole-host lane queued "
                                                       f"ahead of it: {kept['label']}{slot_sources.beside(kept)}; and {reason}")
        else:
            self.refusal, self.waiting = kind, f"all {self.slots} guaranteed slots are busy and {reason}"
        return None

    def _limit_ends(self):
        """When the command's stated limit ends at the latest, as ISO 8601 text: from its admission, after the most an
        exclusive command waits for the Mac to read quiet before it starts (_quiet), plus the limit."""
        settle = self.quiet_seconds if self.exclusive else 0
        return (datetime.now(timezone.utc) + timedelta(seconds=settle + self.limit)).isoformat(timespec="seconds")

    def _whole_host_holder(self, state):
        """The whole-host lane running on the host, if any: a live guard owner marked wholeHost."""
        return next((owner for identity, owner in state["owners"].items()
                     if owner.get("wholeHost") and not owner.get("width") and identity not in self.stranded), None)

    def _held_back(self, state, short=None):
        """Refuse the attempt at the model or a slot. Exclusive work holds both while its guard entry stands,
        so whatever refused the request there, it waits behind that work, which the message names; so does
        heavy work behind a running whole-host lane, which holds the slots beyond the guaranteed ones too (#196).
        short is what the attempt lacked, "slots" or "model", when it was refused for that."""
        holder = next((owner for identity, owner in state["owners"].items()
                       if owner.get("exclusive") and identity not in self.stranded), None)
        lane = self._whole_host_holder(state) if holder is None else None
        if holder is not None or (lane is not None and self.ordinary):
            self.blocking_holder = holder if holder is not None else lane
        if holder is not None:
            self.blocker = "exclusiveHolding"
            self.refusal, self.waiting = "exclusive", ("it waits behind exclusive work holding the host: "
                                                       f"{str(holder.get('label') or 'an unnamed owner')[:LABEL_LIMIT]}"
                                                       f"{slot_sources.beside(holder)}")
        elif lane is not None and self.ordinary:
            self.blocker = "wholeHostHolding"
            self.refusal, self.waiting = "wholeHost", ("it waits behind a whole-host lane holding the host: "
                                                       f"{str(lane.get('label') or 'an unnamed owner')[:LABEL_LIMIT]}"
                                                       f"{slot_sources.beside(lane)}")
        else:
            if lane is not None:
                self.blocker = "wholeHostHolding"
            self._refused_for_records(short)
            self._refused_beside_stranded()
        return False

    def _holding(self):
        """What holds what the latest refused attempt wanted, read now: {label of a running admission: its locks}, and
        the locks that are busy though their files name no running admission, such as a caller of the old slot API or
        a process that outlived its entry. Probed and let go at once, under the coordination lock (_extra_slot)."""
        recorded = self._recorded()
        running_now = {identity: owner for identity, owner in (recorded["owners"] if recorded else {}).items()
                       if identity not in self.stranded and not owner.get("uncertain") and running(owner)}
        held, unverified = {}, []
        with (self.directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            for lock in ["model"] if self.refusal == "model" else [f"slot{slot}" for slot in range(self.maximum)]:
                try:
                    fd = os.open(self.directory / lock, os.O_RDWR)
                except FileNotFoundError:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    written = os.pread(fd, 4096, 0).decode(errors="replace").split(" ", 2)
                    owner = running_now.get(written[1]) if len(written) > 1 else None
                    if owner is None: unverified.append(lock)
                    else: held.setdefault(str(owner.get("label") or "an unnamed owner")[:LABEL_LIMIT], []).append(lock)
                finally:
                    os.close(fd)
        return held, unverified

    def _late(self, holder, ends, started):
        """Say at once when the exclusive or whole-host work this request waits behind is expected to hold the host past
        this wait's deadline, ends, so this request may not be admitted in time (vocaro/queuekeeper#255, judged as the
        foreground wait judges a holder's expected release, #95). The expectation is the p90 of the holder lane's
        recent passing runs on this Mac, counted from its admission, when it has enough of them and the work has not
        outrun that yet: a stated time limit that ends after the deadline is no warning then, since the lane usually
        ends long before it (#469). Without that history, or once the work has outrun it, only the stated limit bounds
        the work, and the warning judges by it. The wait goes on to its deadline all the same, since the work may end
        well before; nothing shortens it. Returns the words the wait's TimeoutError adds, or "" when no warning is due."""
        from . import lane_timing
        label, due = str(holder.get("label") or "an unnamed owner")[:LABEL_LIMIT], holder.get("limitEndsAt")
        limit_ends = lane_wait.after_deadline(due, ends)
        if limit_ends is None: return ""
        now = datetime.now(timezone.utc)
        admitted = elapsed = None
        with contextlib.suppress(KeyError, ValueError, TypeError):
            admitted = datetime.fromisoformat(holder["admitted"])
            elapsed = (now - admitted).total_seconds()
            if elapsed < 0 or admitted.tzinfo is None: admitted = elapsed = None
        history = lane_timing.holder_baseline(holder.get("timingLane"))
        baseline = lane_timing.holder_baseline_words(holder.get("timingLane")) if history else None
        expected = None
        if history and elapsed is not None and elapsed <= history["p90"]:
            expected = admitted + timedelta(seconds=history["p90"])
            if expected <= ends: return ""
        held = f" It has held the host for {lane_timing.words(elapsed)}." if elapsed is not None else ""
        reached = limit_ends if expected is None else expected
        # A wait that outlasts it: from when this one began to the time reached, and a minute more.
        outlast = math.ceil(time.monotonic() - started + (reached - now).total_seconds()) + 60
        key = (holder["pid"], holder["start"], label, due)
        if key not in self.said_late:
            self.said_late.add(key)
            if expected is not None:
                said = (f"heavy: {label} usually holds the host until about {expected.isoformat(timespec='seconds')}, "
                        f"after this wait's deadline, {ends.isoformat(timespec='seconds')}: this request may not be "
                        f"admitted before its deadline. Its time limit, which ends at {due}, is only the worst case. "
                        f"It waits to its deadline all the same, in case that work ends early. To outlast its usual "
                        f"time, wait at least {outlast}s (`--timeout {outlast}`), or run the work on another Mac."
                        f"{held} Recent run timing for {baseline}.")
            else:
                timing = (f" Recent run timing for {baseline}, which it has already outrun, so only its time limit "
                          f"bounds it." if baseline else " No comparable passing timing is available.")
                said = (f"heavy: {label} holds the host with a time limit that ends at {due}, after this wait's "
                        f"deadline, {ends.isoformat(timespec='seconds')}: it may hold the host until then, so this "
                        f"request may not be admitted in time. It waits to its deadline all the same, in case that "
                        f"work ends early. To outlast the limit, wait at least {outlast}s (`--timeout {outlast}`), "
                        f"or run the work on another Mac.{held}{timing}")
            print(said, file=sys.stderr, flush=True)
        if expected is not None:
            return (f"; {label} usually holds the host until about {expected.isoformat(timespec='seconds')}, after "
                    f"this wait's deadline; a wait of {outlast}s outlasts it")
        return f"; {label}'s time limit ends at {due}, after this wait's deadline; a wait of {outlast}s outlasts it"

    def _gave_up(self, waited):
        """What a request that stops waiting says stopped it: which Mac, what held it, the time waited and that nothing
        ran (#270). Work known to be running only made it wait, so this says the queue was busy and names that work. The
        orphan wording stays for what no running admission vouches for: a guard admission cannot read, a stranded entry
        counted as the slots it held, or a slot or the model busy with no running admission named in its file."""
        from . import offload_host
        mac, held, unverified = offload_host.mac_name(), {}, []
        if self.refusal not in ("guard", "stranded", "exclusive", "wholeHost"):
            try:
                held, unverified = self._holding()
            except OSError as error:
                # A request that stops waiting fails as it would have: `qk run --if-free` tells a busy host by it.
                unverified = [f"the locks, unread: {error}"]
        if self.refusal in ("guard", "stranded") or unverified:
            busy = f"; busy with no running admission named: {', '.join(unverified)}" if unverified else ""
            return (f"Resource queue busy or an orphan requires inspection ({self.waiting}); no lock was reclaimed{busy}; "
                    f"waited {waited}s on {mac}; nothing ran")
        # The model's holder is in the waiting message already.
        named = ("; held by " + ", ".join(f"{label} ({', '.join(locks)})" for label, locks in held.items())
                 if held and self.refusal != "model" else "")
        return f"Resource queue busy on {mac}: {self.waiting}{named}; waited {waited}s; nothing ran"

    def _busy_beyond(self, reserved=()):
        """The slots beyond the guaranteed ones, up to HEAVY_SLOTS_MAX, that are held now, but for those counted as a
        stranded entry's (reserved)."""
        return self._busy_slots(slot for slot in range(self.slots, self.maximum) if slot not in reserved)

    def _busy_slots(self, slots):
        """Those of the slots whose lock is held now: probed and let go at once, under the coordination lock."""
        busy = []
        for slot in slots:
            try:
                fd = os.open(self.directory / f"slot{slot}", os.O_RDWR)
            except FileNotFoundError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy.append(slot)
            finally:
                os.close(fd)
        return busy

    def _baseline(self, identity):
        """lane_timing.holder_baseline(identity), read again after BACKFILL_READ_SECONDS: a waiting request asks every
        second under the coordination lock, and a lane's history changes only as runs end."""
        from . import lane_timing
        if not isinstance(identity, dict): return None
        key = json.dumps(identity, sort_keys=True, default=str)
        read = self.baselines.get(key)
        if read is None or time.monotonic() - read[0] >= BACKFILL_READ_SECONDS:
            read = self.baselines[key] = (time.monotonic(), lane_timing.holder_baseline(identity))
        return read[1]

    def _expected_free(self, owner, now):
        """Return the owner's expected release and, when unknown, the reason. As in _late,
        its estimate runs from admission through the p90 of its lane's passing runs here."""
        try:
            admitted = datetime.fromisoformat(owner["admitted"])
        except (KeyError, ValueError, TypeError):
            return None, "holderEndUnknown"
        if admitted.tzinfo is None or admitted > now: return None, "holderEndUnknown"
        if not owner.get("timingLane"): return None, "holderNoTimingLane"
        history = self._baseline(owner.get("timingLane"))
        if history is None: return None, "holderTooLittleHistory"
        if (now - admitted).total_seconds() > history["p90"]: return None, "holderPastEstimate"
        return admitted + timedelta(seconds=history["p90"]), None

    def _waited_for(self, state):
        """What a queued exclusive request waits for, for the refusal of a request behind it: the running work the guard
        records, the longest running first, each with when it was admitted and when it is usually done or why that is
        unknown (_expected_free), as local times. At most HOLDERS_NAMED are named, and only their lanes' histories are
        read, since every waiting request asks at each attempt. Empty with none recorded. It decides nothing."""
        now = datetime.now(timezone.utc)

        def clock(moment):
            moment = moment.astimezone()
            return moment.strftime("%H:%M" if moment.date() == now.astimezone().date() else "%Y-%m-%d %H:%M")

        # One whose admission time cannot be read comes last.
        holders = sorted((owner for identity, owner in state["owners"].items() if identity not in self.stranded),
                         key=lambda owner: admitted_at(owner, now) or datetime.max.replace(tzinfo=timezone.utc))
        named = []
        for owner in holders[:HOLDERS_NAMED]:
            since, (end, why) = admitted_at(owner, now), self._expected_free(owner, now)
            until = (f"usually done by {clock(end)}" if end is not None else
                     f"end unknown: {END_UNKNOWN[why]}" if why in END_UNKNOWN else "end unknown")
            named.append(f"{str(owner.get('label') or 'an unnamed owner')[:LABEL_LIMIT]} "
                         f"(since {clock(since) if since is not None else 'an unknown time'}, {until})")
        if len(holders) > HOLDERS_NAMED: named.append(f"and {len(holders) - HOLDERS_NAMED} more")
        return EXCLUSIVE_WAITS_FOR + "; ".join(named) if named else ""

    def _pass(self, waiters, own, state):
        """The queued exclusive requests this one-slot request may pass, as its admitted line records them, or None when
        any request that holds it back may not be passed: a whole-host or wide lane, a place held for another Mac's, or
        an exclusive request with no holder from before it (the owner's decision, 2026-12-26, vocaro/queuekeeper#579).

        An exclusive request may be passed while some admission from before it first asked still runs and has held its
        slot for EXCLUSIVE_PASS_SECONDS. Those holders are a fixed set that only shrinks, since neither its arrival
        (queuedAt, not asked, which moves) nor an admission's time changes, and work that passed is admitted after it. So
        once the last of them ends nothing new passes, what passed drains and the exclusive request starts. A time that
        cannot be read lets nothing pass."""
        now, holders = datetime.now(timezone.utc), []
        for identity, owner in state["owners"].items():
            since = admitted_at(owner, now) if identity not in self.stranded else None
            if since is not None and (now - since).total_seconds() >= EXCLUSIVE_PASS_SECONDS:
                holders.append((since, identity, owner))
        passed = []
        for waiter in waiters:
            if waiter["identity"] in own: break
            if not self._holds(waiter): continue
            asked = waiter.get("queuedAt")
            if (waiter.get("front") or waiter.get("wholeHost") or waiter.get("ordinary") or type(asked) not in (int, float)
                    or not math.isfinite(asked)): return None
            # The guard records whole seconds: one admitted in the second of the arrival may have come after it.
            before = [holder for holder in holders if holder[0].timestamp() + 1 <= asked]
            if not before: return None
            _since, identity, owner = min(before, key=lambda holder: holder[0])
            passed.append({"request": waiter.get("request") or waiter["identity"], "pid": waiter["pid"],
                           "label": str(waiter.get("label") or "an unnamed request")[:LABEL_LIMIT],
                           "askedAt": datetime.fromtimestamp(asked, timezone.utc).isoformat(timespec="milliseconds"),
                           "holder": {"identity": identity, "admitted": owner["admitted"],
                                      "label": str(owner.get("label") or "an unnamed owner")[:LABEL_LIMIT]}})
        return passed or None

    def _backfill_refusal(self, state, label):
        """Why this one-slot request may not backfill a slot kept for the whole-host lane label queued ahead, or
        None, having set what it is admitted on (backfill). It may when its own usual time on this Mac, the p90 of its
        lane's passing runs, with a margin, ends before every held slot is expected free: the latest expected end
        among the admissions holding slots here (_expected_free), as EASY backfilling judges a reservation (the
        owner's decision, 2026-12-13, vocaro/queuekeeper#533). Work with no such history, such as `qk admit`, and work
        beside a holder whose end cannot be said get none: the lane might start before it ends."""
        from . import lane_timing
        history = self._baseline(self.timing_lane)
        if history is None:
            self.backfill_cause = "tooLittleHistory" if self.timing_lane else "noTimingLane"
            return ("its lane has too few passing runs on this Mac to say when it ends" if self.timing_lane else
                    "only a `qk run` lane with timing history on this Mac may, and this request has none")
        now = datetime.now(timezone.utc)
        ends = []
        for identity, owner in state["owners"].items():
            if identity in self.stranded: continue
            end, self.backfill_cause = self._expected_free(owner, now)
            if end is None:
                held = str(owner.get("label") or "an unnamed owner")[:LABEL_LIMIT]
                return f"when {held} frees its slot cannot be estimated (no timing history, or it has outrun its usual time)"
            ends.append(end)
        if not ends:
            return f"{label} may start at once"
        free, usual = max(ends), history["p90"]
        margin = max(BACKFILL_MARGIN_SECONDS, BACKFILL_MARGIN_SHARE * usual)
        done = now + timedelta(seconds=usual + margin)
        if done > free:
            self.backfill_cause = "runsPastFree"
            return (f"its usual time here, {lane_timing.words(usual)}, and a margin of {lane_timing.words(margin)} end "
                    f"after {free.isoformat(timespec='seconds')}, when every held slot is expected free")
        self.backfill = {"expectedSeconds": round(usual, 3), "marginSeconds": round(margin, 3),
                         "slotsFreeAt": free.isoformat(timespec="seconds"), "beside": label[:LABEL_LIMIT]}
        return None

    def _backfill(self, state, reserved, kept):
        """A slot for one-slot work behind a waiting whole-host lane, kept, which keeps every slot from later work
        (#536), or None: a guaranteed slot first, then one beyond them by the usual tests (_extra_slot), and either only
        as backfill (_backfill_refusal)."""
        label = str(kept.get("label") or "an unnamed request")
        why = self._backfill_refusal(state, label)
        if why is None:
            taken = take_slot(self.directory, self.slots, skip=reserved)
            if taken is None: taken = self._extra_slot(reserved)
            if taken is not None:
                # The queue entry can be a place held over SSH, or the receiver's local
                # request for that place. Record the co-holders before adding ourselves.
                self.backfill.update(gateId=kept.get("gateId") or kept["identity"],
                                     otherHolders=[key for key in state["owners"] if key not in self.stranded])
                return taken
            self.backfill = None
            return None
        self.blocker = "wholeHostAhead"
        self.refusal, self.waiting = "wholeHost", (f"every slot is kept for a whole-host lane queued ahead of it: "
                                                   f"{label}{slot_sources.beside(kept)}; it may not backfill, since {why}")
        return None

    def _attempt(self):
        from . import offload_host
        self.directory.mkdir(parents=True, exist_ok=True)
        self.environment_records = []
        self.blocker = self.blocking_holder = None
        self.backfill = self.backfill_cause = self.passed = None
        with (self.directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            if offload_host.maintenance_pending():
                raise TimeoutError("this Mac has a pending farm restart; nothing ran")
            if self.environment is not None: self.environment.replay()
            load = one_minute_load()
            if load is not None:
                self.loads = [load, load, load] if self.loads is None else [self.loads[0], load, max(self.loads[2], load)]
            self.busy = cpu_busy(self.directory)
            if self.busy[0] is not None:
                busy = self.busy[0]
                self.busies = [busy, busy, busy] if self.busies is None else [self.busies[0], busy, max(self.busies[2], busy)]
            waiters = self._waiters()
            if withdrawal_requested(self.directory, self.request, self.queued_as):
                raise self._withdrawn()
            mine = next((waiter for waiter in waiters if waiter["identity"] == self.queued_as), None)
            if mine is not None and mine.get("request") == self.request and mine.get("withdrawRequested") is True:
                raise self._withdrawn()
            if mine is None:
                born = process_start(os.getpid())
                if born is None:
                    raise RuntimeError("Cannot establish the admission owner's process identity")
                mine = {"identity": self.queued_as, "pid": os.getpid(), "start": born, **born_field(os.getpid()),
                        "label": self.label[:LABEL_LIMIT], "queuedAt": self.ordered,
                        **({"gateId": self.gate_id} if self.gate_id else {}),
                        # A wide lane's record says whole-host too, so that an older toolkit, which reads a record that
                        # says neither as exclusive, holds the guaranteed slots back from later work as it does for a
                        # whole-host lane: the safe reading of a width it does not know.
                        **({"wholeHost": True} if self.whole_host or self.wide else {}),
                        **({"width": self.wide} if self.wide else {}), **self.recorded_source,
                        **({"ordinary": True} if self.ordinary else {}),
                        **({"environment": {key: self.environment.registration[key] for key in ("provider", "profile")},
                            "environmentDispatch": self.environment.dispatch} if self.environment is not None else {})}
                if self.place and self.place.front:
                    mine["front"] = True
                    waiters.insert(0, mine)
                else:
                    # A retry keeps its age, behind explicitly promoted requests.
                    index = next((index for index, waiter in enumerate(waiters)
                                  if not waiter.get("front") and waiter.get("queuedAt", float("-inf")) > self.ordered),
                                 len(waiters))
                    waiters.insert(index, mine)
            self.queued = True
            # It asks now: what its caller said while it was away (Place.still_waiting) is over.
            mine.pop("asked", None)
            for key in ("offer", "offerDispatch", "offerPreparing"): mine.pop(key, None)
            mine["request"] = self.request
            mine["seen"] = time.time()
            self._record(waiters)
            own = (self.queued_as, self.kin)
            if self.waiting_assertion is not None:
                # Ordinary requests can share slots, but only the first active request keeps the display awake.
                first = next(waiter for waiter in waiters if waiter["identity"] in own or self._active(waiter))
                self.near_front = first["identity"] in own
            self._place_guard()
            state = self._guard()
            if self.holders is None:
                # The admissions the guard records when the request asks, a dead or uncertain one among them.
                recorded = state or self._recorded()
                self.holders = len(recorded["owners"]) if recorded else None
            if state is None:
                return False
            if reason := offload_host.farm_pause_reason():
                self.refusal, self.waiting = "farmPause", reason
                return False
            if offload_host.individual_pause():
                self.refusal, self.waiting = "paused", offload_host.local_downtime() or "this Mac is paused until `qk farm resume here`"
                return False
            reserved, model_counted = self._count_stranded()
            guest_slots, guest_model, charges = offload_host.environment_charges(self.maximum)
            self.charged = guest_slots, charges
            reserved.update(guest_slots)
            # The first request queued ahead of this one that holds it back now, if any. Its own record ends the
            # search, and so does the place its sender holds here for it: what is queued behind either holds nothing
            # back from it (vocaro/queuekeeper#211).
            ahead = next((waiter for waiter in waiters if waiter["identity"] in own or self._holds(waiter)), None)
            if ahead is not None and ahead["identity"] in own:
                ahead = None
            # An exclusive request cannot be admitted while a stranded entry is counted as any slot, nor a whole-host
            # one while it is counted as a guaranteed slot, so one queued ahead then holds nothing back: work within
            # the free slots goes on beside the stranded entry (#89).
            if ahead is not None and (len(reserved) >= self.maximum if ahead.get("ordinary") else
                                      any(slot < self.slots for slot in reserved) if ahead.get("wholeHost") else reserved):
                ahead = None
            # One-slot work that may pass every request holding it back is judged as if none were queued (#579).
            if ahead is not None and self.ordinary:
                self.passed = self._pass(waiters, own, state)
                if self.passed: ahead = None
            # A whole-host request queued ahead keeps the guaranteed slots for itself, so that they drain toward it
            # while lighter heavy work goes on beyond them; exclusive and whole-host requests wait their turn (#174).
            kept = ahead if ahead is not None and ahead.get("wholeHost") and self.ordinary and not ahead.get("front") else None
            if ahead is not None and kept is None:
                # Work already admitted runs on; nothing new starts before the request queued ahead.
                if ahead.get("ordinary"):
                    self.blocker = "ordinaryAhead"
                    self.refusal, self.waiting = "slots", f"it waits behind ordinary work queued ahead of it: {ahead['label']}"
                elif ahead.get("wholeHost"):
                    self.blocker = "wholeHostAhead"
                    self.refusal, self.waiting = "wholeHost", (f"it waits behind a whole-host lane queued ahead of it: "
                                                               f"{ahead['label']}{slot_sources.beside(ahead)}")
                else:
                    self.blocker = "exclusiveAhead"
                    self.refusal, self.waiting = "exclusive", (f"it waits behind exclusive work queued ahead of it: {ahead['label']}"
                                                               f"{slot_sources.beside(ahead)}{self._waited_for(state)}")
                return False
            # The model first, so that a request it refuses names the model's holder.
            if self.model:
                if model_counted:
                    self.refusal, self.waiting = "stranded", "the on-device model, one run at a time, is counted as held"
                    return self._held_back(state)
                self.held_model = self._take_model()
                if self.held_model is None:
                    return self._held_back(state)
                if guest_model:
                    self._release()
                    self.refusal, self.waiting = "model", "the on-device model, one run at a time, is counted as held"
                    return self._held_back(state, "model")
            wanted = self.maximum if self.exclusive else self.slots if self.whole_host else self.wide or 1
            # A whole-host lane queued ahead keeps every slot, those beyond the guaranteed ones too, since it waits
            # for them to drain as well (#536); a wide lane's record keeps the guaranteed ones only, as before.
            keeps_all = kept is not None and not kept.get("width")
            # Why it needs the whole Mac, and that the foreground is asked for beside it, for a refusal to say.
            source = "".join(f"; {said}" for said in slot_sources.known(self.recorded_source))
            for _ in range(wanted):
                taken = None if kept is not None else take_slot(self.directory, self.maximum if self.exclusive else self.slots,
                                                                skip=reserved)
                # A lane wider than the guaranteed slots takes them all, then the rest of its width beyond them, as
                # one-slot work takes a slot beyond them: while the host shows spare capacity (vocaro/queuekeeper#494).
                if taken is None and self.wide > self.slots and len(self.descriptors) >= self.slots:
                    taken = self._extra_slot(reserved)
                # A running whole-host lane holds the slots beyond the guaranteed ones too: a gate's load dips
                # between its phases, which is no spare capacity for another heavy job (#196).
                if taken is None and self.ordinary and self._whole_host_holder(state) is None:
                    taken = self._backfill(state, reserved, kept) if keeps_all else self._extra_slot(reserved, kept)
                if taken is None:
                    busy = wanted - len(self.descriptors)
                    if self.exclusive:
                        self.refusal, self.waiting = "slots", (f"exclusive work needs every slot up to "
                                                               f"{self.said['slotsMax']} free, and {busy} "
                                                               f"{'is' if busy == 1 else 'are'} busy{source}")
                    elif self.whole_host:
                        self.blocker = "guaranteedSlots"
                        self.refusal, self.waiting = "slots", (f"a whole-host lane needs every guaranteed slot "
                                                               f"(HEAVY_SLOTS={self.slots}) free, and {busy} "
                                                               f"{'is' if busy == 1 else 'are'} busy{source}")
                    elif self.wide > self.slots and len(self.descriptors) >= self.slots:
                        # The guaranteed slots are its own: say what keeps the rest of its width from a slot beyond them.
                        self.waiting = self.waiting.replace(
                            f"all {self.slots} guaranteed slots are busy and",
                            f"a lane {self.wide} slots wide has the guaranteed slots and needs {self.wide - self.slots} "
                            f"beyond them, and", 1)
                    elif self.wide:
                        self.blocker = "guaranteedSlots"
                        need = min(self.wide, self.slots)
                        busy = need - len(self.descriptors)
                        self.refusal, self.waiting = "slots", (f"a lane {self.wide} slots wide needs {need} of the "
                                                               f"guaranteed slots (HEAVY_SLOTS={self.slots}) free, and "
                                                               f"{busy} more {'is' if busy == 1 else 'are'} busy")
                    self._release()
                    return self._held_back(state, "slots")
                self.descriptors.append(taken)
            # A whole-host lane runs alone: it waits for the slots beyond the guaranteed ones to drain too, as it
            # waits for the guaranteed ones (the owner's decision, 2026-12-13, vocaro/queuekeeper#536). A stranded
            # entry counted as one of them holds it back no more than it holds back one-slot work (#89).
            beyond = (self._busy_beyond(reserved) + [slot for slot in guest_slots if slot >= self.slots]) \
                if self.whole_host else []
            if beyond:
                self._release()
                self.blocker = "extraSlots"
                self.refusal, self.waiting = "slots", (
                    f"a whole-host lane runs alone, so it needs every slot beyond the guaranteed ones up to "
                    f"{self.said['slotsMax']} free too, and {len(beyond)} {'is' if len(beyond) == 1 else 'are'} busy{source}")
                return self._held_back(state, "slots")
            # The CPU limit bounds a guaranteed slot too, unless this is the Mac's first admission. A slot beyond them
            # was judged as it was taken (_extra_refusal), and exclusive work is admitted only with nothing running.
            over = None if self.exclusive or not any(slot < self.slots for slot, _fd in self.descriptors) else \
                self._over_limit(state)
            if over is not None:
                self._release()
                self.backfill = None
                self.refusal, self.waiting = "cpu", over
                return self._held_back(state)
            born = process_start(os.getpid())
            if born is None:
                self._release()
                raise RuntimeError("Cannot establish the admission owner's process identity")
            try:
                if self.environment is not None:
                    from . import offload_host
                    # Reading an original VM's disk can take most of a minute, before any attempt is recorded, so the
                    # queue says it for whoever asks what the request waits for (environment_views.gate, #736).
                    mine["checking"] = True
                    self._record(waiters)
                    try: self.environment.acquire(self)
                    except offload_host.EnvironmentBusy as busy:
                        mine.pop("checking")
                        self._record(waiters)
                        self._release()
                        self.refusal, self.waiting = "environment", str(busy)
                        return False
                # Publish a complete opening record before the guard. A write failure must leave no admission,
                # just as a kill before this publication must leave no reservation to recover (#315, #336).
                self._open_record(born)
                self.asleep_began = asleep_reading().get("asleep")
                state["owners"][self.identity] = {"pid": os.getpid(), "start": born, **born_field(os.getpid()),
                                                   "label": self.label,
                                                   "exclusive": self.exclusive, "model": self.model,
                                                   "admitted": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                   **({"limitEndsAt": self._limit_ends()} if self.limit else {}),
                                                   **({"asleep": self.asleep_began} if self.asleep_began is not None else {}),
                                                   **({"timingLane": self.timing_lane} if self.timing_lane else {}),
                                                   **({"wholeHost": True} if self.whole_host or self.wide else {}),
                                                   **({"width": self.wide} if self.wide else {}),
                                                   **self.recorded_source,
                                                   **({"origin": self.origin} if self.origin else {}),
                                                   **work_place(), **unmoved_bound()}
                publish_guard(self.guard, state)
            except BaseException as error:
                # An interrupt can follow the guard's atomic rename. Keep the opening record if the guard
                # refers to it or cannot be read, so recovery can still prove that no command started.
                with contextlib.suppress(OSError):
                    published = self._recorded()
                    if not self.guard.exists() or (published is not None and self.identity not in published["owners"]):
                        self.process_record.unlink(missing_ok=True)
                try:
                    if self.environment is not None: self.environment.release()
                finally:
                    self._release()
                if isinstance(error, (OSError, AdmissionRecordError)) and not self.kept_aside \
                        and offload_host.guard_places(os.environ, GATE_LOCK)[1] not in (None, self.guard):
                    # Another account may have taken a name as this wrote it: the next attempt writes in the slot
                    # directory, where a failure of this account's own still ends the request.
                    recorded = self._recorded()
                    if recorded is None or self.identity not in recorded["owners"]:
                        with contextlib.suppress(OSError): self.process_record.unlink(missing_ok=True)
                        self.kept_aside = True
                        self.refusal, self.waiting = "guard", f"admission's entry could not be written at {self.guard}: {error}"
                        return False
                raise
            if self.queued:
                # The next queued request waits for these slots, and every other behind it.
                self._record([waiter for waiter in waiters if waiter["identity"] != self.queued_as])
                self.queued = False
            held = [(f"slot{slot}", fd) for slot, fd in self.descriptors]
            if self.held_model is not None:
                held.append(("model", self.held_model))
            locks = []
            for name, fd in held:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()} {self.identity} {self.label[:LABEL_LIMIT]}\n".encode())
                os.set_inheritable(fd, True)
                locks.append({"fd": fd, "path": str(self.directory / name), "nonce": self.identity})
            self.previous = os.environ.get(TOKEN)
            os.environ[TOKEN] = json.dumps({"schemaVersion": 1, "exclusive": self.exclusive, "model": self.model,
                                            "wholeHost": self.whole_host, "guard": str(self.guard), "locks": locks})
            self.admitted = time.monotonic()
            self._log("admitted", slots=[slot for slot, _fd in self.descriptors],
                      waited=round(self.admitted - self.started, 3), **({"wholeHost": True} if self.whole_host else {}),
                      **({"width": self.wide} if self.wide else {}),
                      **({"backfill": self.backfill} if self.backfill else {}),
                      **({"passedExclusive": self.passed} if self.passed else {}), **self._seen())
            return True

    def __enter__(self):
        if withdrawal_requested(self.directory, self.request, self.queued_as):
            raise self._withdrawn()
        if inherited(self.exclusive, self.model):
            if self.environment is not None:
                raise ValueError("an isolated environment needs its own physical host admission")
            # A reused place may still have a waiting record. Arbitrate accepting its
            # withdrawal against returning inherited admission under the same lock.
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / "coordination.lock").open("a+") as bridge:
                fcntl.flock(bridge, fcntl.LOCK_EX)
                waiters = queued_requests(self.queue)
                mine = next((waiter for waiter in waiters if waiter["identity"] == self.queued_as), None)
                if (withdrawal_requested(self.directory, self.request, self.queued_as)
                        or (mine is not None and mine.get("request") == self.request
                            and mine.get("withdrawRequested") is True)):
                    raise self._withdrawn()
                if mine is not None:
                    record_queue(self.queue, [waiter for waiter in waiters if waiter["identity"] != self.queued_as])
                self.queued = False
                self.reused = True
                return self
        from queuekeeper.processes import Interrupted, requested
        started = self.started = time.monotonic()
        reported, said_progress, progress_at, progress_next = None, None, 0, 0
        # The wait's deadline as a time, to judge a holder's stated limit by (late), and the holder last judged.
        ends, judged, late = datetime.now(timezone.utc) + timedelta(seconds=self.timeout), None, ""
        assertion = contextlib.ExitStack()
        asserting = False
        try:
            while not self._attempt():
                # Only a near-front request on this Mac may hold a waiting assertion. A lock
                # removes the pending request, not just the slots it would have taken.
                if self.eligibility is not None: self.eligibility()
                if self.waiting_assertion is not None and self.near_front != asserting:
                    if self.near_front: assertion.enter_context(self.waiting_assertion())
                    else: assertion.close()
                    asserting = self.near_front
                self._count()
                if self.blocking_holder != judged:
                    judged = self.blocking_holder
                    late = self._late(judged, ends, started) if judged is not None else ""
                lane_wait.waiting(lane_wait.ADMISSION, self.waiting, stranded=self.refusal == "stranded")
                self._observe()
                # Nothing is published yet but the request's place in the queue,
                # so a stop or a timeout leaves nothing to release once it withdraws.
                if requested() is not None:
                    raise Interrupted(requested(), "while waiting for admission")
                if hasattr(self, "guard") and time.monotonic() >= progress_next:
                    from . import lane_progress
                    progress_next = time.monotonic() + 5
                    recorded = self._recorded()
                    observations = lane_progress.blockers(self.guard, recorded["owners"] if recorded else {})
                    shown = [lane_progress.words(item) for item in observations]
                    signature = [(r.get("run"), r.get("state")) for r in observations]
                    if shown and (signature != said_progress or time.monotonic() - progress_at >= 30):
                        print("heavy: running work: " + "; ".join(shown), file=sys.stderr, flush=True)
                        progress_at = time.monotonic()
                    said_progress = signature
                elapsed = time.monotonic() - started
                waited = int(elapsed)
                if reported is None or waited - reported >= 300:
                    print(f"heavy: waiting ({waited}s): {self.waiting}", file=sys.stderr, flush=True)
                    reported = waited
                if elapsed >= self.timeout:
                    raise TimeoutError(self._gave_up(waited) + late)
                before_sleep = time.monotonic()
                time.sleep(self.poll)
                if self.refusal == "farmPause":
                    # Preserve a bounded wait across an operator pause. An immediate probe still times out above.
                    suspended = time.monotonic() - before_sleep
                    started += suspended
                    ends += timedelta(seconds=suspended)
                if self.eligibility is not None: self.eligibility()
            if self.environment is not None and requested() is not None:
                raise Interrupted(requested(), "before environment allocation")
        except BaseException as error:
            try:
                if self.environment is not None and self.environment.token is not None:
                    # No command can have started before __enter__ returns. A stop or a late
                    # opening failure gives back the environment, guard and all the slots.
                    with (self.directory / "coordination.lock").open("a+") as bridge:
                        fcntl.flock(bridge, fcntl.LOCK_EX)
                        try: self.environment.release()
                        finally:
                            self._release()
                            self._settle(release=True)
                            os.environ.pop(TOKEN, None)
            finally:
                try:
                    ended = self._withdraw(error)
                except Exception:
                    # A queued request that cannot leave the queue says so. The log alone never changes
                    # how a request fails: `qk run --if-free` tells a busy host by its TimeoutError.
                    if self.queued: raise
                else:
                    if ended is not error: raise ended from None
            raise
        finally:
            # Admitted, timed out, stopped or failed: it waits no more.
            self._unobserve()
            assertion.close()
        _held[self.identity] = self
        lane_wait.running()
        print(f"heavy: slot {','.join(str(slot) for slot, _fd in self.descriptors)}"
              f"{' and the model' if self.held_model is not None else ''} after {int(time.monotonic() - started)}s: "
              f"{self.label[:LABEL_LIMIT]}", file=sys.stderr, flush=True)
        if self.counted:
            print(f"heavy: admitted beside a stranded entry: {self._stranded_text()}", file=sys.stderr, flush=True)
        try:
            self._prevent_idle_sleep()
            if self.exclusive: self._quiet()
        except BaseException as error:
            # Admission holds the slots but no command has started. A stop while the Mac settles releases
            # them as a stopped run does, and anything else as a command that could not start.
            from queuekeeper.processes import Interrupted, NotStarted
            self.__exit__(type(error) if isinstance(error, Interrupted) else NotStarted, error, error.__traceback__)
            raise
        return self

    def _prevent_idle_sleep(self):
        # A receiver can accept work during a maintenance wake and sleep again despite -i.
        # Add -s (effective on AC only) and tie both assertions to the owner in case it dies.
        try:
            self.caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            print(f"heavy: could not prevent system sleep: {error}", file=sys.stderr, flush=True)

    def _quiet(self):
        """Wait, holding every slot, until the CPU's busy share reads under HEAVY_QUIET_LIMIT, for at most
        HEAVY_QUIET_SECONDS, and then tell the command what admission read of the Mac (HOST_READING, #121). A busy
        share that cannot be read starts the command at once. HEAVY_QUIET_SECONDS=0 waits for nothing and says
        nothing, though the command is still told the reading."""
        from queuekeeper.processes import Interrupted, requested
        began, said = time.monotonic(), False
        deadline = began + self.quiet_seconds
        while True:
            busy, seconds = cpu_busy(self.directory)
            now = time.monotonic()
            quiet = None if busy is None and seconds is None else busy is not None and busy < self.quiet_limit
            if quiet is None or quiet or now >= deadline:
                break
            if requested() is not None:
                raise Interrupted(requested(), "while the Mac settled for exclusive work")
            if not said:
                shown = "has been read too briefly" if busy is None else f"is {busy:.0f}% busy"
                print(f"heavy: waiting for the Mac to settle: the CPU {shown}, at or above HEAVY_QUIET_LIMIT="
                      f"{self.quiet_limit:g}%; it starts within HEAVY_QUIET_SECONDS={self.quiet_seconds:g} either way",
                      file=sys.stderr, flush=True)
                said = True
            time.sleep(max(0, min(deadline - time.monotonic(), self.poll)))
        waited = round(now - began, 1)
        load = one_minute_load()
        if self.quiet_seconds > 0:
            self.settled = {"seconds": waited, "busy": busy, "quiet": bool(quiet)}
        if self.quiet_seconds > 0 and not quiet:
            why = ("the CPU's busy share cannot be read" if quiet is None else
                   f"the CPU is still {busy:.0f}% busy after {waited:g}s, at or above HEAVY_QUIET_LIMIT={self.quiet_limit:g}%"
                   if busy is not None else f"the CPU has not been read over {BUSY_MINIMUM:g}s after {waited:g}s")
            print(f"heavy: starting without a quiet Mac: {why}", file=sys.stderr, flush=True)
        elif said:
            print(f"heavy: the Mac settled after {waited:g}s: the CPU is {busy:.0f}% busy", file=sys.stderr, flush=True)
        self.told = {name: os.environ.get(name) for name in HOST_READING}
        reading = {HOST_BUSY: busy, HOST_BUSY_SECONDS: seconds if busy is not None else None, HOST_LOAD: load,
                   HOST_SETTLED: waited, HOST_QUIET: int(bool(quiet))}
        for name, value in reading.items():
            if value is None: os.environ.pop(name, None)
            else: os.environ[name] = f"{value:g}"

    def _open_record(self, born):
        """Begin the process record with its admission line, before the guard entry is published: the owner, its
        process group and session, the ancestors it was started under, and whether this process supervises every
        command it starts (supervised). Recovery of an entry whose record names no command checks the owner's group,
        and its session where the group leads it, for anything started since the owner, its ancestors aside (census).
        If it cannot be written, admission fails before publishing the guard. It reads ps itself,
        not processes.snapshot, which supervision's samples share."""
        try:
            listing = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True, text=True, check=True)
            listed = {int(parts[0]): (int(parts[1]), " ".join(parts[2:])) for parts in
                      (line.split() for line in listing.stdout.splitlines()) if len(parts) > 2}
            if os.getpid() not in listed:
                raise ValueError("ps did not list the admission owner")
            ancestors, parent = [], os.getppid()
            while parent > 1 and parent in listed and len(ancestors) < 64:
                ancestors.append([parent, listed[parent][1]])
                parent = listed[parent][0]
            line = {"admission": self.identity, "owner": [os.getpid(), born], **born_field(os.getpid()),
                    "group": os.getpgid(0),
                    "session": os.getsid(0), "ancestors": ancestors, "supervised": self.supervised}
            publish_guard(self.process_record, line)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise AdmissionRecordError(f"Cannot write the admission's opening process record; nothing ran: {error}") from error

    def observe(self, line):
        """Append a line to this admission's process record: what supervision in this process saw of a
        command (#61). processes.supervise writes it, and so does a caller that supervises its own
        commands, as ExampleProject's push keeper does: a dictionary with the command's own key as
        `command`, and `argv` before it starts, `root` and its `spaces` once started, the `processes`
        ([PID, start]) and `spaces` each sample sees first, `closed` updates ([space, close time or
        None if used again]), or `settled` once its end is confirmed.
        Recovery trusts a record only whole, so a line that cannot be written removes the record and
        ends recording, and recovery then leaves the entry for a check by hand. As with the log, a
        failure never fails or holds up the run."""
        with self.recording:
            if self.unrecorded: return
            try:
                data = (json.dumps(line) + "\n").encode()
                # Never made again: another account may take the name of one that has gone.
                fd = os.open(self.process_record, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if os.fstat(fd).st_uid != os.geteuid(): raise PermissionError("it belongs to another account")
                    if os.write(fd, data) != len(data): raise OSError("the line was cut short")
                finally:
                    os.close(fd)
            except Exception as error:
                self.unrecorded = True
                if isinstance(error, OSError) and error.errno == errno.ENOSPC:
                    self.out_of_space = f"writing the admission's process record failed: {error}"
                with contextlib.suppress(OSError): self.process_record.unlink(missing_ok=True)
                with contextlib.suppress(Exception):
                    print(f"heavy: the process record was not written, so recovering this entry needs a check by "
                          f"hand: {error}", file=sys.stderr, flush=True)

    def short_of_space(self, cwd=None):
        """Why a command this admission runs in cwd cannot go on for want of disk space, or None: a write of the
        admission found the disk full, or the data volume or cwd's has less free space than QUEUEKEEPER_RUN_FREE_GB
        (disk.RUN_FREE). processes.supervise asks it every SPACE_POLL seconds and stops the command once it says why,
        which the run reports as unmeasured, the host's fault (vocaro/queuekeeper#162). A floor that cannot be read,
        like a volume, stops nothing."""
        if self.out_of_space: return self.out_of_space
        from . import disk
        try:
            return disk.short_of_space(disk.RUN_FREE, (disk.DATA_VOLUME, *([cwd] if cwd else [])))
        except ValueError:
            return None

    def _settle(self, release):
        """Remove this job's entry, or mark it uncertain. The caller holds the coordination lock.

        Only this job's entry changes, whatever the other owners' state: a release that waited
        for a dead owner's recovery would leave this entry dead once this process ends. A guard
        that is unreadable or not in admission's format is never overwritten, so this entry stays
        in it, for inspection with the rest.
        """
        state = self._recorded()
        owners = state["owners"] if state is not None else None
        if owners is None or self.identity not in owners:
            return
        if release:
            del owners[self.identity]
            if owners: publish_guard(self.guard, state)
            else: self.guard.unlink(missing_ok=True)
            # After the entry, so that a release cut short never leaves an entry whose record is gone.
            with contextlib.suppress(OSError): self.process_record.unlink(missing_ok=True)
        else:
            owners[self.identity]["uncertain"] = True
            publish_guard(self.guard, state)

    def interrupted(self):
        """Mark this job's entry uncertain while a stop drains its command, in case SIGKILL follows."""
        if self.reused:
            return
        with (self.directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            self._settle(release=False)

    def __exit__(self, kind, _value, _traceback):
        if self.reused:
            return False
        try:
            return self._finish(kind)
        finally:
            # Reap the helper outside the coordination lock, even if releasing an environment failed.
            if self.caffeinate is not None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    if self.caffeinate.poll() is None: self.caffeinate.terminate()
                    try: self.caffeinate.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.caffeinate.kill()
                        self.caffeinate.wait(timeout=5)

    def _finish(self, kind):
        _held.pop(self.identity, None)
        if self.previous is None: os.environ.pop(TOKEN, None)
        else: os.environ[TOKEN] = self.previous
        for name, value in (self.told or {}).items():
            if value is None: os.environ.pop(name, None)
            else: os.environ[name] = value
        self.told = None
        with (self.directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            slots = [slot for slot, _fd in self.descriptors]
            try:
                if self.environment is not None: self.environment.release()
            except BaseException:
                self._settle(release=False)
                raise
            finally:
                self._release()
            # An exception may leave unobserved children. Retain the guard for inspection, unless
            # nothing is left to inspect: the command could not start (a mistyped name must not
            # stop the host), or a stop or a timeout saw the command and every observed descendant end.
            outcome = ending(kind)
            self._settle(release=outcome != "uncertain")
            self.held_seconds = round(time.monotonic() - self.admitted, 3)
            # Backfill that still held its slot when its usual time was up overran: the lane beside it may have waited
            # that much longer (#533), which `qk admissions log` counts.
            backfill = {**self.backfill, "overrunSeconds": round(max(0.0, self.held_seconds
                                                                     - self.backfill["expectedSeconds"]), 3)} \
                if self.backfill else None
            self._log("ended", outcome=outcome, slots=slots, held=self.held_seconds,
                      **({"backfill": backfill} if backfill else {}),
                      **({"sleptSeconds": slept} if (slept := slept_while(self.asleep_began)) else {}),
                      **({"settled": self.settled} if self.settled is not None else {}))
        return False

    def device_lane_passed(self, keys):
        """Add the verdict after coverage was judged, independently of releasing the slot."""
        if self.held_seconds is None:
            return  # An inherited admission has no timing of its own.
        try:
            with (self.directory / "coordination.lock").open("a+") as bridge:
                fcntl.flock(bridge, fcntl.LOCK_EX)
                self._log("device-lane-passed", held=self.held_seconds, devices=list(keys))
        except OSError as error:
            print(f"heavy: the device lane's timing was not recorded: {error}", file=sys.stderr, flush=True)


@contextlib.contextmanager
def heavy_slot(label, *, exclusive=False, timeout=5400, model=False, whole_host=False):
    with Admission(label, exclusive, timeout, model, whole_host):
        yield


def read_entry(line):
    """A log line with its time parsed, or None when it is not a whole entry. A line an older toolkit wrote
    lacks what the request saw, its holders, load and wait (#49), and reads as it is."""
    number = lambda value: value is None or isinstance(value, (int, float))
    try:
        entry = json.loads(line)
        entry["time"] = datetime.fromisoformat(entry["time"])
        # A recovery's line counts no seconds of its own.
        field = {"admitted": "waited", "withdrawn": "waited", "ended": "held", "recovered": None, "reclaimed": None,
                 "gate-expired": None,
                 "device-lane-passed": "held"}[entry["event"]]
        seconds = entry[field] if field else 0
        # What the request saw, as the summary reads it: the load, and the refusals of each kind and the
        # highest load of a request that waited.
        wait = entry.get("wait")
        seen = number(entry.get("load")) and (wait is None or (bool(wait["refusals"]) and number(wait["load"]["max"])
            and all(type(count) is int and count > 0 for count in wait["refusals"].values())))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if (entry["time"].tzinfo is None or not isinstance(seconds, (int, float)) or not seen
            or not all(isinstance(entry.get(key), str) for key in ["identity", "kind", "label"])
            or (entry["event"] in ("withdrawn", "ended") and not isinstance(entry.get("outcome"), str))):
        return None
    return entry


def read_log(paths=None, *, whole=False):
    """The entries of the logs named, or of this host's, oldest first, and how many lines could not be
    read. Of this host's it reads the log and its previous generation, or with whole every generation kept,
    as a report over a period does. They are opened under the coordination lock, so that the log cannot
    become the previous generation between two of them."""
    entries, unreadable = [], 0
    with contextlib.ExitStack() as stack:
        if paths is None:
            directory, path, streams = slot_directory(), log_path(), []
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "coordination.lock").open("a+") as bridge:
                fcntl.flock(bridge, fcntl.LOCK_EX)
                from . import offload_host
                for name in offload_host.admission_logs() if whole else [PREVIOUS_LOG, LOG]:
                    with contextlib.suppress(FileNotFoundError):
                        streams.append(stack.enter_context(path.with_name(name).open("rb")))
        else:
            streams = [stack.enter_context(Path(name).open("rb")) for name in paths]
        for stream in streams:
            for line in stream:
                entry = read_entry(line)
                if entry is None: unreadable += 1
                else: entries.append(entry)
    return entries, unreadable


def measured_seconds(label, paths=None, *, devices=None):
    """The median duration of the latest matching admissions, or None without a sample.

    A device lane uses only judged, whole passes for its device plan. A released slot by itself
    carries no verdict and is usable only for the estimate of an ad hoc command.
    """
    entries, _unreadable = read_log(paths)
    matching = [entry for entry in entries if entry["label"] == label[:LABEL_LIMIT]]
    if devices is None:
        held = [entry["held"] for entry in matching if entry["event"] == "ended" and entry["outcome"] == "released"]
    else:
        keys = list(devices)
        held = [entry["held"] for entry in matching
                if entry["event"] == "device-lane-passed" and entry.get("devices") == keys]
    return statistics.median(held[-MEASURED_RUNS:]) if held else None


# The calculations and wording of `qk admissions log` and `qk admissions usage` are in admission_reporting, which
# admission does not depend on and so which is loaded only when one of these names is used. Reading the logs and
# the Macs, and printing, stay here (report, usage, usage_main).
def _reporting():
    from . import admission_reporting
    return admission_reporting


# admission_reporting's names that resources still answers to, unchanged; the functions that need something from
# here are written out below.
_REPORTED = frozenset({
    "BACKFILL_REFUSAL_WORDS", "BLOCKER_WORDS", "LANE_LABEL", "LABELS_SHOWN", "LEGACY_BLOCKERS",
    "LEGACY_LOCAL_PATH_REASONS", "NOT_OFFERED", "SLICE_GAP", "UNENDED_SECONDS", "join_slices",
    "occupancy", "shares", "spans", "wait_scope", "window_lines"})


def __getattr__(name):
    if name in _REPORTED: return getattr(_reporting(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _capacity_rules():
    """What admission_reporting needs to say what a Mac's capacity reading means: placement's own decisions."""
    from queuekeeper import offload_host, remote
    return _reporting().CapacityRules(remote.spare, remote.settings_reading, offload_host.KINDS, PRESSURE, _most_headroom())


def duration(seconds):
    return _reporting().duration(seconds)


def summarize(entries, since=None, until=None, *, wait_breakdown=False, peers=()):
    """admission_reporting.summarize, with lane timing's percentile."""
    return _reporting().summarize(entries, since, until, percentile=lane_timing.percentile,
                                  wait_breakdown=wait_breakdown, peers=peers)


def _most_headroom():
    """The phrase placement writes of the Mac it chose, by which reporting knows it again. Imported here, as
    placement imports from this module."""
    from .placement import MOST_HEADROOM
    return MOST_HEADROOM


def placed(entry):
    return _reporting().placed(entry, _most_headroom())


def placement_lines(entries, since, until):
    return _reporting().placement_lines(entries, since, until, now=datetime.now(timezone.utc),
                                        most_headroom=_most_headroom())


def capacity_lines(readings):
    return _reporting().capacity_lines(readings, _capacity_rules())


def settings_cells(reading):
    return _reporting().settings_cells(reading, _capacity_rules())


def foreground_line(readings):
    return _reporting().foreground_line(readings, _capacity_rules())


def local_time(text):
    """An ISO 8601 date or time, taken as local unless it names a zone."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.astimezone()


def gate_endpoints(entries, there, live, out, since=None, until=None):
    """Read only the missing gate outcomes from other Macs. Their jobs never count as local holders."""
    if there: return read_log(there)[0]
    if not live: return []
    needed = backfill.unresolved(entries, since, until)
    if not needed: return []
    from . import farm, remote
    try: macs = farm.read()
    except ValueError as error:
        out(f"Cannot read the farm for gate outcomes: {error}")
        return []
    earliest = min(needed.values())
    peers = []
    for mac in macs:
        try: lines = remote.admission_log_there(mac["ssh"], earliest)
        except (remote.Unavailable, remote.Misconfigured, remote.Unreachable) as error:
            out(f"Cannot read gate outcomes on {mac['name']}: {error}")
            continue
        peers.extend(line for line in lines if backfill.gate_id(line) in needed and backfill.terminal(line))
    return peers


def report(paths=None, since=None, until=None, out=print, *, wait_breakdown=False, there=None):
    """Print a summary of the admission log, this host's or the copies named, and return 0."""
    reporting = _reporting()
    entries, unreadable = read_log(paths, whole=True)
    source = ", ".join(map(str, paths)) if paths else str(log_path())
    for line in reporting.log_lines(entries, source, since): out(line)
    if entries:
        peers = gate_endpoints(entries, there, not paths, out, since, until) if wait_breakdown else ()
        summary = summarize(entries, since, until, wait_breakdown=wait_breakdown, peers=peers)
        for line in reporting.request_lines(entries, summary, since, until, wait_breakdown=wait_breakdown): out(line)
    if unreadable: out(f"{unreadable} line(s) could not be read.")
    return 0


# `qk admissions usage`: whether another Mac is being used, and why work is on this Mac, read from each Mac's
# capacity and admission logs rather than from the sound of a fan.
USAGE_WINDOW = 3 * 3600


def usage(here, there, since, until, out=print, farm=True):
    """Print the usage report: here, and each of there, the farm's other Macs in order (or the one of them), is
    (name, short name, capacity reading or why unavailable, admission log entries or why unavailable). Without farm,
    there says only why the farm has no other Mac to read."""
    for line in _reporting().usage_lines(here, there, since, until, rules=_capacity_rules(),
                                         now=datetime.now(timezone.utc), farm=farm):
        out(line)
    return 0


def usage_main(argv=None, out=print):
    """qk admissions usage: whether another Mac is being used, and why work is on this Mac."""
    from queuekeeper import offload_host, remote
    parser = argparse.ArgumentParser(prog="qk admissions usage", description="Show each Mac's capacity now, side by "
        "side, with whether each has spare capacity for a heavy and for a whole-host lane; the share of the period "
        "each Mac spent at each count of admitted heavy jobs; and why this Mac's admissions ran here: never offered "
        "to another Mac, and why, or offered and declined, and why.")
    parser.add_argument("--since", type=local_time, metavar="WHEN", help="the period's start, an ISO 8601 date or "
                        "time, local unless it names a zone (default 3 hours before --until)")
    parser.add_argument("--until", type=local_time, metavar="WHEN", help="the period's end (default now)")
    parser.add_argument("--there", type=Path, action="append", metavar="LOG", help="a copy of another Mac's "
                        "admission log to read instead of asking it over ssh; name the previous generation first")
    args = parser.parse_args(argv)
    until = args.until or datetime.now(timezone.utc)
    since = args.since or until - timedelta(seconds=USAGE_WINDOW)
    if since >= until: parser.error("--since must come before --until")
    here = (f"this Mac ({offload_host.mac_name()})", "this Mac", offload_host.capacity(), read_log(whole=True)[0])
    from queuekeeper import farm
    try: macs = farm.active()
    except ValueError as error: macs, why = [], str(error)
    else: why = "the farm has no other Mac that takes work now"
    if not macs: return usage(here, ("the farm's other Macs", "another Mac", why, why), since, until, out, farm=False)
    there = []
    for index, mac in enumerate(macs):
        host = mac["ssh"]
        try: reading = remote.capacity_there(host)
        except (remote.Unreachable, remote.Unavailable, remote.Misconfigured) as error: reading = str(error)
        # A copy of a log is the first Mac's, the one the farm had when it had one.
        if args.there and index == 0: entries = read_log(args.there)[0]
        else:
            try: entries = remote.admission_log_there(host, since - timedelta(seconds=_reporting().UNENDED_SECONDS))
            except (remote.Unreachable, remote.Unavailable, remote.Misconfigured) as error: entries = str(error)
        there.append((farm_mac_name(mac, len(macs)), mac["name"], reading, entries))
    return usage(here, there, since, until, out)


def farm_mac_name(mac, count):
    """What a report calls one of the farm's Macs: by its name in the farm, with its SSH destination when that is
    another word."""
    return mac["name"] if mac["name"] == mac["ssh"] else f"{mac['name']} ({mac['ssh']})"


def unknown_host(name, role, why, state="unknown"):
    """A host `qk admissions now` could not read: unknown, never idle; notConfigured, a farm with no other Mac; or
    offline, a paused Mac that is away (remote.offline)."""
    return {"name": name, "role": role, "state": state, "reasons": [why], "observedAt": None, "limits": None,
            "slots": None, "model": None, "holders": None, "unattributed": None, "waiters": None, "reclaimed": None,
            "checkpoints": None}


def farm_role(mac, count):
    """The key a report gives one of the farm's Macs among its hosts: its name in the farm. This Mac's is `here`."""
    return mac["name"]


def admission_report(hosts):
    """Match running holders to the checkpoint's dedicated worktree, even when the lane was sent to another Mac."""
    by_tree = {}
    for host in hosts:
        for checkpoint in host.get("checkpoints") or []:
            tree = checkpoint.get("runsIn")
            if not tree:
                continue
            # A checkpoint preparing its first lane can already advertise this path.
            if tree in by_tree or not checkpoint.get("lane"):
                by_tree[tree] = None
            else:
                by_tree[tree] = {**checkpoint, "host": host["name"]}
    for host in hosts:
        for holder in host.get("holders") or []:
            tree = (holder.get("origin") or {}).get("worktree")
            if holder.get("process") == "running" and (checkpoint := by_tree.get(tree)):
                holder["checkpoint"] = checkpoint
    return {"schemaVersion": 1, "hosts": hosts}


def admissions_now(here_only=False, read_here=None, read_there=None, macs=None, include_paused=True):
    """{"schemaVersion": 1, "hosts": [...]}: this Mac's reading (offload_host.admissions_now) and, unless here_only,
    that of each of the farm's Macs, including paused Macs, in the farm's order. All start together,
    with remote.ADMISSIONS_BUDGET seconds to answer. Each remote Mac carries its name in the farm (mac), its
    hardware UUID (id) and its SSH destination (ssh), and its role is its key among the hosts (farm_role). A Mac
    that cannot be read is unknown with why, or offline while it is paused and away (remote.offline), and this Mac's reading stands beside it. A holder's originating
    worktree can associate it with a checkpoint on any of the Macs that answered."""
    from queuekeeper import farm, offload_host, remote
    read_here = read_here or offload_host.admissions_now
    read_there = read_there or remote.admissions_there
    found, extra = [], []
    if not here_only:
        try: found = (macs or (farm.read if include_paused else farm.active))()
        except ValueError as error:
            extra.append(unknown_host("the farm's other Macs", "farm", str(error)))
        else:
            if not found:
                extra.append(unknown_host("the farm's other Macs", "farm", "the farm has no other Mac that takes work now",
                                          "notConfigured"))

    def ask(index, mac, name, role):
        try:
            if mac is None:
                reading = {"name": f"this Mac ({offload_host.mac_name()})", "role": role, **read_here()}
            else:
                reading = {"name": name, "role": role, **read_there(mac["ssh"], budget)}
        except remote.Unavailable as error:
            away, loss = remote.offline(mac, error) if mac else (None, None)
            reading = unknown_host(name, role, away or "; ".join(filter(None, (str(error), loss))),
                                   "offline" if away else "unknown")
        except Exception as error:  # noqa: BLE001 - a reading that fails is unknown, never idle
            reading = unknown_host(name, role, f"its reading failed: {type(error).__name__}: {error}")
        readings[index] = reading

    # The sender can stall too. Give all observations one deadline, with a little longer for remote
    # timeout diagnostics (unanswered and offline). A late answer cannot change the returned snapshot.
    targets = [(None, "this Mac", "here")] + [(mac, farm_mac_name(mac, len(found)), farm_role(mac, len(found)))
                                               for mac in found]
    readings = [None] * len(targets)
    budget = remote.ADMISSIONS_BUDGET
    deadline = time.monotonic() + budget
    threads = [threading.Thread(target=ask, args=(index, *target), daemon=True) for index, target in enumerate(targets)]
    for thread in threads: thread.start()
    hosts = []
    for index, (mac, name, role) in enumerate(targets):
        limit = deadline + (2 * remote.ADMISSIONS_PROBE if mac else 0)
        threads[index].join(max(0, limit - time.monotonic()))
        reading = readings[index] or unknown_host(name, role, f"{name} did not answer in {budget:g}s")
        if mac:
            reading.update(mac=mac["name"], id=mac.get("id"), ssh=mac["ssh"])
            if mac.get("state") == farm.PAUSED: reading.update(paused=True, pause=farm.pause_record(mac))
        hosts.append(reading)
    return admission_report(hosts + extra)


def waiting_brief(reason):
    """The first of the reasons a request waits (a waiter's reason in admissions_now), without the parenthesis
    that ends it, for a list with no room for the whole: "No Mac has 4 slots free." of "No Mac has 4 slots free.;
    and ...". The running work that queued exclusive work waits for is left out too. Empty for none."""
    first = re.split(r";\s+(?:and\s+)?", str(reason or "").partition(EXCLUSIVE_WAITS_FOR)[0])[0]
    return re.sub(r"\s*\([^()]*\)\s*$", "", first)


def admission_kind(found):
    """How a holder or waiter (admissions_now) takes its Mac: "ordinary", "wholeHost" or "exclusive", by its own
    kind or its flags; None when it says nothing."""
    if found.get("kind") in ("ordinary", "wholeHost", "exclusive"): return found["kind"]
    return "exclusive" if found.get("exclusive") else "wholeHost" if found.get("wholeHost") else None


def kind_words(kind, found, model):
    """How a holder or waiter takes its Mac, for `qk admissions now`: kind, with why it takes the whole Mac when it
    does (`source unknown` when its record does not say), the model when model says to name it, and the foreground."""
    whole = kind in ("exclusive", "whole-host")
    beside = [name for name, taken in (("model", model),
                                       ("foreground", found.get("foreground") is True)) if taken]
    return kind + (f" ({slot_sources.words(found) or slot_sources.UNKNOWN})" if whole else "") \
        + (f" with the {' and the '.join(beside)}" if beside else "")


def activity_words(activity):
    """When the files a holder's work writes last changed (offload_host.holder_activity), in words, or None."""
    if not isinstance(activity, dict) or type(activity.get("quietSeconds")) not in (int, float): return None
    quiet, source = duration(activity["quietSeconds"]), activity.get("source")
    return (f"{source} last changed {quiet} ago" if isinstance(source, str)
            else f"nothing its work writes has changed in the {quiet} since it was admitted")


def progress_lines(holder):
    """A running holder's progress as its leaves observe it (offload_host.holder_progress), a line each, and when
    the files its work writes last changed (offload_host.holder_activity); that nothing is observed for one with
    neither; nothing for a holder that does not run, or whose reading has no progress, such as an older toolkit's.
    A quiet interval is evidence, never a verdict (vocaro/queuekeeper#70)."""
    if holder.get("process") != "running" or "progress" not in holder: return []
    observations, moved = holder["progress"], activity_words(holder.get("activity"))
    moved = [f"      progress: {moved}"] if moved else []
    if observations is None: return ["      progress: unknown", *moved]
    if not observations:
        return moved or ["      progress: not observed (no lane of it declares `stall`, and its entry names no "
                         "directory whose files to read)"]
    def seconds(value): return f"{value:.0f}s" if type(value) in (int, float) else "an unknown time"
    lines = []
    for record in observations:
        quiet, bound = record.get("quietSeconds"), record.get("thresholdSeconds")
        if record.get("state") == "quiet":
            now = f"quiet {seconds(quiet)}, past its {seconds(bound)} bound ({record.get('action') or 'report'})"
        elif type(quiet) in (int, float): now = f"quiet {seconds(quiet)} of its {seconds(bound)} bound"
        else: now = "unobservable now"
        last = record.get("lastProgressSeconds")
        lines.append(f"      progress: {record.get('lane') or 'a lane'} on {record.get('host') or 'an unnamed host'}: "
                     f"{now}; last progress {'at an unknown time' if last is None else seconds(last) + ' ago'}; "
                     f"longest quiet {seconds(record.get('maximumQuietSeconds'))}; {record.get('samples')} samples, "
                     f"{record.get('unobservableSamples')} unobservable")
    return lines + moved


def reclaimed_lines(reclaimed):
    """The holders admission reclaimed lately (offload_host.reclaimed_lately), a line each, for `qk admissions now`:
    each slot it held is free, and says so, with when, why and what was signaled (vocaro/queuekeeper#23). Nothing
    when there are none, or the reading, an older toolkit's, does not say."""
    if not reclaimed: return []
    lines = ["  reclaimed:"]
    for item in reclaimed:
        kind = kind_words("exclusive" if item.get("kind") == "exclusive" else "whole-host" if item.get("wholeHost")
                          else "heavy", item, item.get("model") and item.get("kind") != "exclusive")
        where = "every slot" if item.get("kind") == "exclusive" else \
            ", ".join(f"slot {slot}" for slot in item.get("slots") or []) or "no slot its files named"
        moment = item.get("reclaimedAt")
        when = (f"{duration(item['reclaimedSeconds'])} ago" if isinstance(item.get("reclaimedSeconds"), (int, float))
                else "at an unknown time") + (f", at {datetime.fromtimestamp(moment).strftime('%H:%M:%S')}"
                                               if isinstance(moment, (int, float)) else "")
        condition = {"ended": "its process had ended", "unknown": "its process could not be checked"}.get(
            item.get("process"), "its process could not be confirmed running")
        signaled = item.get("signaled") or []
        stopped = ("; signaled " + ", ".join(f"PID {each['pid']} ({' then '.join(each.get('signals') or [])})"
                                              for each in signaled) if signaled
                   else f"; {item['unsignaled']}" if item.get("unsignaled") else "; nothing of it still ran to signal")
        survived = f"; still running after SIGKILL: PID {', '.join(map(str, item['survived']))}" if item.get("survived") else ""
        lines.append(f"    {item.get('label')}: {kind}, {where} freed, PID {item.get('pid')}, reclaimed {when}: "
                     f"{condition}" + (f" ({item['why']})" if item.get("why") else "") + f"{stopped}{survived}")
    return lines


def checkpoint_description(checkpoint):
    current = (f"{checkpoint['lane']} ({checkpoint['index']} of {checkpoint['count']})"
               if checkpoint.get("lane") else "before its first lane")
    return f"{checkpoint['project']} at {checkpoint['commit'][:12]}, {current}"


def now_lines(reading, at=None):
    """`qk admissions now` in words, host by host."""
    from queuekeeper import farm
    lines = []
    for host in reading["hosts"]:
        name = host["name"]
        if host.get("paused"):
            name += f" (paused: {farm.described(host['pause'])})"
        state, reasons = host.get("state"), host.get("reasons") or []
        if state == "offline":
            lines.append(f"{name}: offline: {'; '.join(reasons)}; once it is back, `qk farm resume {host.get('mac')}`")
            continue
        if state in ("unknown", "notConfigured"):
            lines.append(f"{name}: {'unknown' if state == 'unknown' else 'not configured'}: {'; '.join(reasons)}")
            continue
        when = host.get("observedAt")
        read = f", read at {datetime.fromtimestamp(when).strftime('%H:%M:%S')}" if isinstance(when, (int, float)) else ""
        space = host.get("namespace") or {}
        isolated = "" if space.get("shared", True) else \
            f", isolated namespace {space.get('HEAVY_SLOT_DIR') or space.get('slotDirectory')}"
        lines.append(f"{name}{read}{isolated}" + (f": partial: {'; '.join(reasons)}" if state == "partial" else ""))
        found, holders = host.get("limits"), host.get("holders")
        slots = host.get("slots")
        if found and slots is not None:
            held = [slot for slot in slots if slot.get("holder")]
            guaranteed = sum(1 for slot in held if slot["guaranteed"])
            exclusive = any(holder["exclusive"] for holder in holders or [])
            guaranteed = found["slots"] if exclusive else guaranteed
            extra = found["slotsMax"] - found["slots"] if exclusive else len(held) - guaranteed
            model = (host.get("model") or {}).get("holder")
            owner = next((holder["label"] for holder in holders or [] if holder["identity"] == model), None)
            lines.append(f"  slots: {guaranteed} of {found['slots']} guaranteed and {extra} of "
                         f"{found['slotsMax'] - found['slots']} beyond them held; the model "
                         + (f"held by {owner}" if owner else "free"))
        if holders is None: lines.append("  holders: unknown")
        elif not holders: lines.append("  holders: none")
        else:
            lines.append("  holders:")
            for holder in holders:
                kind = kind_words("exclusive" if holder["exclusive"] else "whole-host" if holder["wholeHost"]
                                  else f"wide ({holder['width']} slots)" if holder.get("width") else "heavy", holder,
                                  holder["model"] and not holder["exclusive"])
                if holder["exclusive"]: where = "every slot"
                elif holder["slots"] is None: where = "a slot no file names"
                else:
                    where = ", ".join([f"slot {slot}" for slot in holder["guaranteed"]]
                                      + [f"slot {slot} (beyond the guaranteed)" for slot in holder["extra"]]) or "no slot"
                held = f"held {duration(holder['heldSeconds'])}" if holder.get("heldSeconds") is not None else "held for an unknown time"
                if holder.get("sleptSeconds") and holder.get("heldSeconds") is not None:
                    held += f" ({duration(holder['heldSeconds'] - holder['sleptSeconds'])} awake: this Mac slept " \
                            f"{duration(holder['sleptSeconds'])} of it)"
                # A holder whose process has ended or cannot be checked is freed at admission's next attempt
                # (vocaro/queuekeeper#23); an uncertain one whose owner still runs is counted until it is recovered.
                status = ("; its process has ended: admission frees its slots at its next attempt, stopping what is "
                          "left of it" if holder["process"] == "ended"
                          else "; its process could not be checked: admission frees its slots at its next attempt"
                          if holder["process"] == "unknown"
                          else f"; stranded: uncertain, counted until recovered (`{qk_said('admissions recover')}`)"
                          if holder.get("stranded") else "")
                lines.append(f"    {holder['label']}: {kind}, {where}, PID {holder['pid']}, {held}{status}")
                if whence(holder.get("origin")): lines.append(f"      from {whence(holder['origin'])}")
                if checkpoint := holder.get("checkpoint"):
                    lines.append(f"      checkpoint: {checkpoint_description(checkpoint)} from {checkpoint['host']}")
                lines += progress_lines(holder)
        checkpoints = host.get("checkpoints")
        if checkpoints is None: lines.append("  checkpoints: unknown")
        elif not checkpoints: lines.append("  checkpoints: none observed")
        else:
            lines.append("  checkpoints:")
            lines.extend(f"    {checkpoint_description(checkpoint)}" for checkpoint in checkpoints)
        lines += reclaimed_lines(host.get("reclaimed"))
        waiters = host.get("waiters")
        if waiters is None: lines.append("  waiting: unknown")
        elif not waiters: lines.append("  waiting: none")
        else:
            lines.append("  waiting:")
            for waiter in waiters:
                kind = {"exclusive": "exclusive", "wholeHost": "whole-host", "ordinary": "heavy"}.get(waiter["kind"], waiter["kind"])
                if waiter.get("width"): kind = f"wide ({waiter['width']} slots)"
                kind = kind_words(kind, waiter, waiter.get("model"))
                if waiter.get("position") is not None: kind += f", priority place {waiter['position']}"
                waited = f"waited {duration(waiter['waitedSeconds'])}" if waiter.get("waitedSeconds") is not None \
                    else "waited for an unknown time"
                reason = waiter.get("reason")
                if reason and waiter.get("stale"):
                    reason += f" (as of {duration(waiter['sampledSeconds'])} ago: stale)"
                if sender := waiter.get("heldFor"):
                    why = f"place held for work sent by {sender}"
                    if reason:
                        why += f"; {reason}"
                elif waiter.get("away"):
                    asked = waiter.get("lastAskedSeconds")
                    why = ("place kept while away, last asked " + (f"{duration(asked)} ago" if asked is not None else "at an unknown time")
                           + ("; it holds later work back" if waiter.get("holdsBack")
                              else "; it no longer holds later work back" if waiter.get("holdsBack") is False else "")
                           + "; no reason recorded")
                else:
                    why = reason or "asking, with no reason recorded (a toolkit older than its record, or before its first refusal)"
                status = "; its process could not be checked" if waiter.get("process") == "unknown" else ""
                request = (f"; request {waiter['request']}, offered to another Mac"
                           if waiter.get("offered") and waiter.get("request") else
                           f"; request {waiter['request']}" if waiter.get("withdrawable") else "")
                lines.append(f"    {waiter['label']}: {kind}, PID {waiter['pid']}, {waited}: {why}{status}{request}")
                if whence(waiter.get("origin")): lines.append(f"      from {whence(waiter['origin'])}")
    return lines


def now_main(argv=None, out=print, read=None):
    """qk admissions now: who holds and who waits for heavy-work admission on each Mac now. 0
    when every Mac asked about was read whole or is offline (paused and away), 1 when one is partial or unknown, 2 for a mistaken command line."""
    parser = argparse.ArgumentParser(prog="qk admissions now", description="Show who holds heavy-work admission on "
        "this Mac and the farm's other Macs now, and who waits for it, for how long and why, as each waiter says it. It changes "
        "nothing. A Mac that cannot be read is unknown, never idle, and exits 1; a paused one that is away is "
        "offline, which is no failure.")
    parser.add_argument("--json", action="store_true", help="print the readings as JSON")
    parser.add_argument("--here", action="store_true", help="read this Mac only, in this process's namespace")
    args = parser.parse_args(argv)
    isolated = [name for name in ("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE") if os.environ.get(name)]
    if isolated and not args.here:
        parser.error(f"{' and '.join(isolated)} name{'s' if len(isolated) == 1 else ''} an isolated namespace on this "
                     "Mac alone: add --here to read it")
    reading = (read or admissions_now)(here_only=args.here)
    if args.json: out(json.dumps(reading, indent=2))
    else:
        for line in now_lines(reading): out(line)
    return 0 if all(host.get("state") in ("observed", "notConfigured", "offline") for host in reading["hosts"]) else 1


def by_hand():
    """What recovery tells a person to do about an entry it leaves."""
    return ("check by hand that nothing its owner started still runs, then remove its entry with "
            f"`{qk_said(['admissions', 'remove', 'OWNER', '--why', 'TEXT'])}`")


# Why recovery leaves an entry it cannot prove finished, as reclaim says it: the entries `qk admissions remove` may
# remove once a person has checked them, unlike one whose owner or a process it names still runs.
UNRECORDED, UNVOUCHED = "it has no process record", "its process record cannot vouch for every command"


def entry_age(owner):
    """How long ago an entry's job was admitted, or, for an entry an older toolkit wrote, its owner started."""
    try: return f"admitted {duration(max(0, time.time() - datetime.fromisoformat(owner['admitted']).timestamp()))} ago"
    except (KeyError, TypeError, ValueError): pass
    try:
        began = owner["born"] if type(owner.get("born")) is int else \
            time.mktime(time.strptime(" ".join(owner["start"].split()), "%a %b %d %H:%M:%S %Y"))
        return f"its owner started {duration(max(0, time.time() - began))} ago"
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return "admitted at an unknown time"


# Seconds ended gives ps to read an owner's start before it asks the kernel instead.
ENDED_PS_SECONDS = 5


def liveness(owner):
    """Whether a guard entry's owner still runs as itself, as (state, why): running, why None; ended, its PID gone or
    running another process; or unknown, its PID runs but neither ps, within ENDED_PS_SECONDS, nor the kernel, which
    reads no process's arguments (kernel_start), gives its start (vocaro/queuekeeper#23)."""
    pid = owner["pid"]
    try: os.kill(pid, 0)
    except ProcessLookupError: return "ended", f"its PID {pid} is gone"
    except PermissionError: pass
    from . import offload_host
    born = offload_host.stated_birth(owner.get("born"), owner.get("start"), pid)
    now = None if born is None else offload_host.born_of(pid)
    if now == born and now is not None: return "running", None
    if now is not None: return "ended", f"its PID {pid} runs another process, started {start_now(pid)}"
    try:
        listed = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                                timeout=ENDED_PS_SECONDS, stdin=subprocess.DEVNULL)
        start = " ".join(listed.stdout.split()) if listed.returncode == 0 else ""
        failed = f"ps exited {listed.returncode}"
    except subprocess.TimeoutExpired: start, failed = "", f"ps took more than {ENDED_PS_SECONDS}s"
    except (OSError, subprocess.SubprocessError) as error: start, failed = "", f"ps failed: {error}"
    if not start:
        if sys.platform != "darwin":
            return "unknown", f"{failed}, and the kernel's record of a process is read only on macOS"
        try: start = kernel_start(pid)
        except OSError as error: return "unknown", f"{failed}, and the kernel could not say: {error}"
        if start is None: return "ended", f"its PID {pid} is gone"
        start = " ".join(start.split())
    if offload_host.same_start(str(owner["start"]), start) is False:
        return "ended", f"its PID {pid} runs another process, started {start}"
    return "running", None


def ended(owner):
    """Whether an entry's owner has certainly ended: its PID is gone, or another start is read there (liveness). When
    neither ps nor the kernel can say, the owner is left running, so that attended recovery, which `qk admissions
    recover` runs, never takes a live owner's entry. Admission frees such an entry itself (free_holder)."""
    return liveness(owner)[0] == "ended"


# Seconds a freed holder's processes have after SIGTERM before SIGKILL, and after SIGKILL before admission names those
# still running and goes on without them (vocaro/queuekeeper#23). Admission waits them out under its coordination
# lock, so they are short. Chosen, not measured.
RECLAIM_TERM_SECONDS, RECLAIM_KILL_SECONDS = 3.0, 2.0


def collapsed(start):
    """A process start with its spacing collapsed, as ps and the kernel give it, or None."""
    return " ".join(start.split()) if isinstance(start, str) else None


def start_now(pid):
    """The start the process at pid has now, spacing collapsed: None when no process runs there, "" when it cannot be
    read. The kernel first on macOS, which starts no process and works when ps fails; ps otherwise."""
    if sys.platform == "darwin":
        try: return collapsed(kernel_start(pid))
        except OSError: pass
    try: return collapsed(process_start(pid))
    except (OSError, subprocess.SubprocessError): return ""


def started_by(start, admitted):
    """A moment no later than the process of start had started, in seconds since the epoch, or None: its start read
    in this zone, but no later than admitted, when the record of its admission was made, since a start written in a
    zone to the east reads as later than it was (vocaro/queuekeeper#667). admitted is seconds, or an entry's text."""
    from queuekeeper.processes import birth_time
    began = birth_time(start)
    if isinstance(admitted, str):
        try: admitted = datetime.fromisoformat(admitted).timestamp()
        except ValueError: admitted = None
    if began is None or not isinstance(admitted, (int, float)): return began
    return min(began, int(admitted))


def held_processes(guard, identity, entry, start_of=None):
    """{PID: start} of an entry's owner and of every process its process record names, each as recorded: what is
    left of a holder, if anything, is among them and below them. A line that cannot be read is passed over.

    A command's root that the record names before any line gives its start, as when the owner was killed between
    starting its command and its first sample, is taken with the start it has now (start_of) when that start falls
    between the owner's and the record's last write, in whole seconds: the root was the owner's unreaped child when
    that line was written, so its PID could go to another process only after the owner ended, after that write. A
    root the bounds do not prove the command's is passed over (vocaro/queuekeeper#176)."""
    from queuekeeper import offload_host
    from queuekeeper.processes import birth_time
    born = offload_host.stated_birth(entry.get("born"), entry["start"])
    found = {entry["pid"]: collapsed(entry["start"])}
    # A process born at another moment took the owner's PID, whatever its start reads as.
    if born is not None and offload_host.born_of(entry["pid"]) not in (None, born): del found[entry["pid"]]
    path = own_record(guard, identity)
    try:
        lines = path.read_bytes().splitlines() if path is not None else []
        written = path.stat().st_mtime if path is not None else None
    except OSError: lines, written = [], None
    roots = set()
    for text in lines:
        try: line = json.loads(text)
        except ValueError: continue
        if not isinstance(line, dict): continue
        if type(line.get("root")) is int and line["root"] > 1: roots.add(line["root"])
        listed = line.get("processes")
        for item in listed if isinstance(listed, list) else []:
            if isinstance(item, list) and len(item) == 2 and type(item[0]) is int and item[0] > 1 \
                    and isinstance(item[1], str):
                found.setdefault(item[0], collapsed(item[1]))
    owner = born if born is not None else started_by(entry["start"], entry.get("admitted"))
    for root in sorted(roots - found.keys()) if owner is not None and written is not None else []:
        start = (start_of or start_now)(root)
        began = None
        if start: began = (born is not None and offload_host.born_of(root)) or birth_time(start)
        if began is not None and owner <= began <= written:
            found[root] = start
    return found


def lineage(current):
    """This process and its ancestors, which reclamation never signals, from a snapshot when there is one."""
    mine, pid = {os.getpid(), os.getppid()}, os.getpid()
    while current and pid in current and pid > 1 and len(mine) < 512:
        pid = current[pid][0]
        mine.add(pid)
    return mine


def stop_holder(guard, identity, entry, condition, *, listing=None, start_of=None, kill=None, clock=time.monotonic,
                sleep=time.sleep):
    """Stop what is left of a holder admission frees (free_holder): SIGTERM, then SIGKILL after RECLAIM_TERM_SECONDS,
    to each process held_processes names whose PID still has the start recorded for it, and to every process found
    below one of those by parent; each is checked again by PID and start just before each signal, so that a PID
    another process now has is never signaled. This process and its ancestors never are. A holder whose state is
    unknown, its start unreadable, is signaled nothing, nor anything under it: its PID is not proven its own. Returns
    what was signaled, [{pid, start, signals}], the PIDs still running RECLAIM_KILL_SECONDS after SIGKILL, and why
    nothing was signaled when that is so (vocaro/queuekeeper#23)."""
    import signal
    from queuekeeper.processes import descendants, snapshot
    listing, start_of, kill = listing or snapshot, start_of or start_now, kill or os.kill
    if condition != "ended":
        return {"signaled": [], "survived": [],
                "unsignaled": "its start could not be read, so its PID is not proven its holder's: neither it nor "
                               "anything under it was signaled"}

    def listed():
        try: return listing()
        except (OSError, subprocess.SubprocessError, ValueError): return None

    from . import offload_host
    mine = lineage(listed())
    known, elsewhere = {}, []
    for pid, start in held_processes(guard, identity, entry, start_of).items():
        if pid <= 1 or pid in mine or not start: continue
        now = start_of(pid)
        if now == start: known[pid] = start
        # Likely the holder's, read in another zone: named for a person, and not signaled on a guess.
        elif now and offload_host.same_start(start, now) is None: elsewhere.append(pid)
    signals = {}

    def sweep(number):
        """Find what runs below the known processes, and send number to each one still running as itself that has not
        had it (SIGKILL again each time); those still running, by PID."""
        current = listed()
        alive = {pid: start for pid, start in known.items() if start_of(pid) == start}
        if current is not None:
            for pid, (_parent, _group, began) in descendants(current, set(alive)).items():
                start = collapsed(began)
                if pid > 1 and pid not in mine and pid not in known and start:
                    known[pid] = alive[pid] = start
        for pid, start in alive.items():
            sent = signals.setdefault((pid, start), [])
            if number == signal.SIGTERM and sent: continue
            if start_of(pid) != start: continue  # it ended, or its PID went to another process, since it was found
            with contextlib.suppress(ProcessLookupError, PermissionError):
                kill(pid, number)
                sent.append(signal.Signals(number).name)
        return {pid for pid, start in alive.items() if start_of(pid) == start}

    alive = sweep(signal.SIGTERM) if known else set()
    deadline = clock() + RECLAIM_TERM_SECONDS
    while alive and clock() < deadline:
        sleep(0.05)
        alive = sweep(signal.SIGTERM)
    if alive:
        alive = sweep(signal.SIGKILL)
        deadline = clock() + RECLAIM_KILL_SECONDS
        while alive and clock() < deadline:
            sleep(0.05)
            alive = {pid for pid in alive if start_of(pid) == known[pid]}
    return {"signaled": [{"pid": pid, "start": start, "signals": sent} for (pid, start), sent in sorted(signals.items())
                          if sent],
            "survived": sorted(alive),
            **({"unsignaled": f"PID {', '.join(map(str, sorted(elsewhere)))} still runs and may be its own: its start "
                              "was recorded in another time zone, so it was not signaled"} if elsewhere else {})}


def free_locks(directory, maximum, identity):
    """Free the slots and the model whose files name identity as their holder, which the caller has just removed from
    the guard: the lock names of each, and of those whose lock something still held, which are replaced by a fresh
    file, so that the next admission takes it. What still holds the old one, which reclamation could not stop, keeps
    a lock that no longer guards anything (vocaro/queuekeeper#23). The caller holds the coordination lock."""
    named, replaced = [], []
    for name in [f"slot{slot}" for slot in range(maximum)] + ["model"]:
        path = Path(directory) / name
        try: written = path.read_text(errors="replace").split(" ", 2)
        except OSError: continue
        if len(written) < 2 or written[1] != identity: continue
        named.append(name)
        try: fd = os.open(path, os.O_RDWR)
        except OSError: continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with contextlib.suppress(OSError):
                path.unlink()
                replaced.append(name)
        finally:
            os.close(fd)
    return named, replaced


def logged_source(entry):
    """What a guard entry records of its slots' source and of the foreground, for a log line of it: nothing for a field
    it does not record."""
    from . import offload_host
    return {key: value for key, value in offload_host.source_of(entry).items() if value is not None}


def free_holder(guard, directory, maximum, state, identity, condition, why, by=None, stop=True):
    """Free a guard entry whose owner admission cannot confirm running, its state ended or unknown (liveness), at
    once: stop what is left of it (stop_holder), remove the entry, and the guard with its last one, and its process
    record, free its slots, every slot for exclusive work, and the model if it held it (free_locks), and log a
    `reclaimed` line with why and what was signaled. Uncertainty about a holder never keeps a slot held: when the
    queue cannot confirm that a holder's process still runs, it takes the process as ended (the owner's decision,
    2026-11-13, vocaro/queuekeeper#23). Without stop, for an entry nothing vouches for (Admission._vouched), nothing is
    signaled. Returns that line. The caller holds the coordination lock."""
    owners = state["owners"]
    entry = owners[identity]
    try: stopped = stop_holder(guard, identity, entry, condition) if stop else \
        {"signaled": [], "survived": [], "unsignaled": "neither the admission log nor a slot shows it as admitted still"}
    except Exception as error:  # noqa: BLE001 - a failure to stop it never keeps its slots held
        stopped = {"signaled": [], "survived": [], "unsignaled": f"stopping what is left of it failed: {error}"}
    del owners[identity]
    if owners: publish_guard(guard, state)
    else: guard.unlink(missing_ok=True)
    if re.fullmatch(r"[0-9a-f]{32}", identity):
        with contextlib.suppress(OSError): record_path(guard, identity).unlink(missing_ok=True)
    named, replaced = free_locks(directory, maximum, identity)
    line = {"event": "reclaimed", "identity": identity, "pid": entry["pid"],
            "kind": "exclusive" if entry.get("exclusive") else "model" if entry.get("model") else "heavy",
            "label": str(entry.get("label"))[:LABEL_LIMIT], "uncertain": bool(entry.get("uncertain")),
            **({"wholeHost": True} if entry.get("wholeHost") else {}), **logged_source(entry),
            "process": condition, "why": why,
            "slots": [int(name[4:]) for name in named if name.startswith("slot")],
            "model": bool(entry.get("model") or entry.get("exclusive")), "replaced": replaced, **stopped,
            **({"by": by} if by else {})}
    append_log(line)
    return line


def reclaimed_words(line):
    """What a `reclaimed` line says, for admission's own message: the holder, why and what was signaled."""
    signaled = line.get("signaled") or []
    stopped = ("; signaled " + ", ".join(f"PID {item['pid']} ({' then '.join(item['signals'])})" for item in signaled)
               + (f"; {line['unsignaled']}" if line.get("unsignaled") else "")
               if signaled else f"; {line['unsignaled']}" if line.get("unsignaled") else
               "; nothing of it still ran to signal")
    survived = f"; still running after SIGKILL: PID {', '.join(map(str, line['survived']))}" if line.get("survived") else ""
    replaced = f"; replaced, as something still held them: {', '.join(line['replaced'])}" if line.get("replaced") else ""
    held = ", ".join([f"slot {slot}" for slot in line.get("slots") or []] + (["the model"] if line.get("model") else []))
    return (f"reclaimed {' '.join(line['label'].split())} (PID {line['pid']}), {held or 'no slot its files name'}: "
            f"{'its process has ended' if line['process'] == 'ended' else 'its process could not be checked'} "
            f"({line['why']}){stopped}{survived}{replaced}")


class Unrecorded(ValueError):
    """A process record that names no command of a caller that runs its own: it vouches for nothing."""


def opening(line):
    """A process record's admission line (Admission._open_record), checked; a ValueError when it is not one."""
    owner, ancestors = line.get("owner"), line.get("ancestors")
    if not (isinstance(owner, list) and len(owner) == 2 and type(owner[0]) is int and isinstance(owner[1], str)
            and type(line.get("group")) is int and type(line.get("session")) is int
            and isinstance(line.get("supervised"), bool) and isinstance(ancestors, list)
            and all(isinstance(item, list) and len(item) == 2 and type(item[0]) is int and isinstance(item[1], str)
                    for item in ancestors)):
        raise ValueError("an unexpected admission line")
    return line


def owner_survivors(admission):
    """What may still run of an owner that ended before its first recorded command, as {PID: why}, with how many
    process groups and sessions were checked: each live process in the owner's process group, or in its session
    where the group leads the session, that started no earlier than the owner, other than the owner's recorded
    ancestors, a group's or session's leader, which the owner did not start, and this process and its children,
    such as the ps that lists them. Its own supervision would have recorded a command before starting it in a
    session of its own (processes.supervise), so what the owner started before its first is in its group, or its
    session, unless it left both. The owner's own PID is not checked here: recovery has found it ended or reused.

    It errs toward keeping the entry: work started after the owner by a sibling in the same group, such as another
    lane its shell started beside it, keeps it too until that work ends (#315)."""
    from queuekeeper import offload_host
    from queuekeeper.processes import birth_time, session, snapshot
    pid, start = admission["owner"]
    group, sid = admission["group"], admission["session"]
    spaces = {group} | ({sid} if sid == group else set())
    stated = offload_host.stated_birth(admission.get("born"), start)
    born = stated if stated is not None else started_by(start, admission.get("admitted"))
    ancestors = dict(admission["ancestors"])
    current, left = snapshot(), {}
    for other, (parent, other_group, began) in current.items():
        if other in spaces or other == pid or other == os.getpid() or parent == os.getpid() \
                or offload_host.same_start(ancestors.get(other), began) is not False:
            continue
        birth = (stated is not None and offload_host.born_of(other)) or birth_time(began)
        if born is not None and birth is not None and birth < born:
            continue
        if other_group in spaces:
            left[other] = f"in its owner's process group {other_group}, started since its owner"
        elif sid in spaces and session(other) == sid:
            left[other] = f"in its owner's session {sid}, started since its owner"
    # Its group, and its session when the group leads it, are checked: two, though one ID names both.
    return left, 2 if sid == group else 1


def made(path):
    """When a process record was made, with its admission, in seconds since the epoch, or None where unknown."""
    try: return getattr(path.stat(), "st_birthtime", None)
    except OSError: return None


def census(path):
    """What still runs of the commands an admission's process record leaves unsettled, as {PID: why}, with
    how many commands, recorded processes and process groups or sessions were checked. A ValueError says
    why the record cannot vouch for every command: a line that cannot be read, or a command whose
    process it never named; Unrecorded, that it names no command of a caller that runs its own.

    A record whose admission line (Admission._open_record) is followed by no command is of an owner that ended
    before its first: its owner's group is checked instead (owner_survivors), and the census reports no command
    and no recorded process beside the groups and sessions checked (#315).

    It is the census a run ends with (processes.survivors): each recorded process has ended, by PID and
    start, and no live process is in a group or session one was seen using, but for an ID that is now a
    live process's PID (#26) or a process born after the last recorded close of the space (#244).
    A command the record settled was confirmed ended by its own supervision.
    """
    from queuekeeper import offload_host
    from queuekeeper.processes import snapshot, survivors
    commands, admission = {}, None
    with path.open("rb") as stream:
        for number, text in enumerate(stream, 1):
            try:
                line = json.loads(text)
                if isinstance(line, dict) and "admission" in line and "command" not in line:
                    admission = {"admitted": made(path), **opening(line)}
                    continue
                if not isinstance(line["command"], str) or not isinstance(line.get("argv", []), list):
                    raise TypeError("an unexpected value")
                command = commands.setdefault(line["command"], {"argv": [], "root": None, "processes": set(),
                                                                "spaces": set(), "closed": {}, "settled": False})
                processes = {(pid, start) for pid, start in line.get("processes", [])}
                spaces, root = set(line.get("spaces", [])), line.get("root", command["root"])
                if not all(type(pid) is int and isinstance(start, str) for pid, start in processes) or \
                        not all(type(space) is int for space in spaces) or not (root is None or type(root) is int):
                    raise TypeError("an unexpected value")
                for space, when in line.get("closed", []):
                    if type(space) is not int or (when is not None and (
                            type(when) not in (int, float) or not math.isfinite(when))):
                        raise TypeError("an unexpected value")
                    if when is None:
                        command["closed"].pop(space, None)
                    else:
                        command["closed"][space] = when
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                raise ValueError(f"line {number} of {path} cannot be read") from None
            command["argv"], command["root"] = line.get("argv", command["argv"]), root
            command["processes"] |= processes
            command["spaces"] |= spaces
            command["settled"] = command["settled"] or "settled" in line
    if not commands and admission is None:
        raise ValueError("its process record is empty")
    if not commands and admission is not None:
        if not admission["supervised"]:
            raise Unrecorded("its caller runs its own commands without recording them")
        left, spaces = owner_survivors(admission)
        return left, 0, 0, spaces
    unsettled = [command for command in commands.values() if not command["settled"]]
    for command in unsettled:
        if command["root"] is None:
            raise ValueError(f"its command `{' '.join(map(str, command['argv']))[:LABEL_LIMIT]}` may have started before "
                             "the record named its process")
    current, left = snapshot(), {}
    spaces, unclosed, closed = set(), set(), {}
    for command in unsettled:
        for pid, start in command["processes"]:
            if pid in current and offload_host.same_start(start, current[pid][2]) is not False:
                left[pid] = "a recorded process, still running"
        if command["root"] in current and all(pid != command["root"] for pid, _start in command["processes"]):
            left.setdefault(command["root"], "its command's PID, whose start the record never saw, is in use")
        used = command["spaces"] | {command["root"]}
        spaces |= used
        # A process can be a leftover of any unsettled command that used the space.
        unclosed |= used - command["closed"].keys()
        for space in used & command["closed"].keys():
            when = command["closed"][space]
            closed[space] = max(closed.get(space, when), when)
    for pid, group, sid in survivors(spaces, {space: when for space, when in closed.items() if space not in unclosed}):
        left.setdefault(pid, f"group {group}, session {sid}")
    return left, len(unsettled), sum(len(command["processes"]) for command in unsettled), len(spaces)


def recover(owner=None, out=print):
    """List the guard's dead or uncertain entries, or recover the one whose owner's PID or identity is
    named: remove that entry alone, and the guard with its last one, once its owner has ended and a census
    against its process record finds nothing of its commands still running. Returns 0 when it listed the
    entries or removed one, and 1 when it removed nothing.

    A live owner's entry is never touched: the owner removes it, or leaves it, itself. An entry without a
    process record, written by an older toolkit or by a caller that runs its own commands without
    recording them, is left for a check by hand, as is a guard that is unreadable or not in admission's format,
    as admission refuses it: one whose owners are not all entries in admission's format among them (#72).
    """
    def shown(entry):
        """An entry's label on one line: an qk admit label is its command line, which can span several."""
        return " ".join(entry["label"].split())[:LABEL_LIMIT]

    with locked_guard(out) as opened:
        if opened is None:
            return 1
        guard, state, owners = opened

        def recorded(identity):
            """The entry's process record, or None: an identity that is not admission's names none."""
            return own_record(guard, identity)

        if owner is None:
            # The entries that refuse admission, as admission reads them.
            stranded = [(identity, entry) for identity, entry in owners.items()
                        if entry.get("uncertain") or not running(entry)]
            if not stranded:
                out(f"No entry of {guard} is dead or uncertain.")
                return 0
            out(f"{len(stranded)} entr{'y' if len(stranded) == 1 else 'ies'} of {guard} "
                f"{'is' if len(stranded) == 1 else 'are'} dead or uncertain:")
            for identity, entry in stranded:
                condition = ("uncertain, and its owner still runs" if running(entry) else
                             "uncertain, and its owner has ended" if entry.get("uncertain") else "its owner has ended")
                out(f"  {identity} {shown(entry)}: PID {entry['pid']}, {entry_age(entry)}, {condition}; "
                    f"{'a' if recorded(identity) else 'no'} process record")
            out(f"Recover one with `{qk_said('admissions recover OWNER')}`, OWNER its PID or identity.")
            return 0
        identity = named(guard, owners, owner, out)
        if identity is None:
            return 1
        removed, message, _why = reclaim(guard, state, identity)
        out(message)
        return 0 if removed else 1


@contextlib.contextmanager
def locked_guard(out):
    """The guard, its state and its entries, read under the coordination lock, which is held until the block ends;
    or None, said with out, when the guard is unreadable or not in admission's format, which recovery and removal
    leave alone (#72)."""
    guard = guard_path(os.environ)
    directory = slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_EX)
        from . import offload_host
        try: state = json.loads(offload_host.own_text(guard))
        except FileNotFoundError: state = {"vocaroEngineering": 1, "owners": {}}
        except (OSError, ValueError): state = None
        owners = entries(state)
        if owners is None:
            out(f"{guard} is unreadable or not in admission's format. Recovery leaves it alone; inspect it by hand.")
            yield None
        else:
            yield guard, state, owners


def named(guard, owners, owner, out):
    """The identity of the one entry whose owner's PID or identity is owner, or None, said with out."""
    found = [identity for identity, entry in owners.items() if identity == owner or str(entry["pid"]) == owner]
    if len(found) == 1:
        return found[0]
    out(f"No entry of {guard} has the PID or identity {owner}; nothing was changed." if not found else
        f"PID {owner} owns {len(found)} entries of {guard}; name one by its identity: {', '.join(found)}. "
        "Nothing was changed.")
    return None


def reclaim(guard, state, identity, automatic=False):
    """Recover one entry of a guard in admission's format: remove it, and the guard with its last one, once its
    owner has ended and a census against its process record finds nothing of its commands still running.
    Returns whether it removed the entry, what recovery prints of it, and, when it stays, why in a few words.
    The caller holds the coordination lock. Admission calls it automatically for each dead or uncertain entry,
    and its log line says so; the conditions are the ones a person's recovery checks, so nothing an attended
    recovery would leave is removed."""
    owners = state["owners"]
    entry = owners[identity]
    name = f"{' '.join(entry['label'].split())[:LABEL_LIMIT]} (PID {entry['pid']})"
    if not ended(entry):
        return False, (f"{name} still runs, so its entry stays: its owner removes the entry, or leaves it for recovery, "
                       "when it ends."), "its owner still runs"
    path = own_record(guard, identity)
    unrecorded = (f"{name} has no process record, so its entry stays: an older toolkit admitted it, its record could "
                  "not be written, or its caller runs its own commands without recording them, as an older push keeper "
                  "does; a push keeper's owner.json, in its checkout's transaction lock, lists each command it ran. To "
                  f"recover it, {by_hand()}."), UNRECORDED
    if path is None:
        return (False, *unrecorded)
    try:
        left, commands, processes, spaces = census(path)
    except Unrecorded:
        return (False, *unrecorded)
    except ValueError as error:
        return False, (f"{name}'s process record cannot vouch for every command, so its entry stays: {error}. To "
                       f"recover it, {by_hand()}."), UNVOUCHED
    if left:
        listing = subprocess.run(["ps", "-o", "pid,ppid,pgid,lstart,args", "-p", ",".join(map(str, sorted(left)))],
                                 capture_output=True, text=True).stdout.rstrip()
        return False, (f"{len(left)} process(es) of {name} still run, so its entry stays: "
            + "; ".join(f"PID {pid} ({why})" for pid, why in sorted(left.items())) + (f"\n{listing}" if listing else "")), \
            f"{len(left)} of its processes still run: PID {', '.join(map(str, sorted(left)))}"[:200]
    del owners[identity]
    if owners: publish_guard(guard, state)
    else: guard.unlink(missing_ok=True)
    with contextlib.suppress(OSError): path.unlink(missing_ok=True)
    append_log({"event": "recovered", "identity": identity, "pid": entry["pid"],
                "kind": "exclusive" if entry.get("exclusive") else "model" if entry.get("model") else "heavy",
                "label": entry["label"][:LABEL_LIMIT], "uncertain": bool(entry.get("uncertain")), **logged_source(entry),
                "commands": commands, "processes": processes, "spaces": spaces,
                **({"automatic": True} if automatic else {})})
    return True, (f"Recovered {name}: " + (f"nothing of its {commands} unsettled command(s) still runs, among {processes} "
        f"recorded processes and {spaces} process groups and sessions" if commands else
        "it ended before its first command, and nothing started since it still runs in its process group"
        + (" or session" if spaces > 1 else "") if spaces else
        "its process record shows every command it ran confirmed ended")
        + f". Its entry is removed{', and the guard with it' if not owners else ''}."), None


def remaining(path, entry):
    """What may still run of an entry's owner whose process record is missing or cannot vouch for every command, as
    {PID: why}: what of the record can be read is checked, and nothing more. Each recorded process still running as
    itself; each live process in a process group or session a recorded command used, as the run's census finds it,
    with no birth cutoff; and what the owner started before its first command (owner_survivors), in its recorded
    group or session, or, without an admission line, in a group or session the owner led. Without a record, an
    owner that led neither, as one a shell started in the shell's own group, leaves nothing here to check: that is
    the check by hand `qk admissions remove` asks for (#315)."""
    from queuekeeper import offload_host
    from queuekeeper.processes import snapshot, survivors
    admission, processes, spaces = None, set(), set()
    if path is not None and path.is_file():
        with path.open("rb") as stream:
            for text in stream:
                try: line = json.loads(text)
                except ValueError: continue
                if not isinstance(line, dict):
                    continue
                if "admission" in line and "command" not in line:
                    with contextlib.suppress(ValueError): admission = {"admitted": made(path), **opening(line)}
                    continue
                listed = line.get("processes")
                for item in listed if isinstance(listed, list) else []:
                    if isinstance(item, list) and len(item) == 2 and type(item[0]) is int and isinstance(item[1], str):
                        processes.add((item[0], " ".join(item[1].split())))
                used = line.get("spaces")
                spaces |= {space for space in (used if isinstance(used, list) else []) if type(space) is int}
                if type(line.get("root")) is int:
                    spaces.add(line["root"])
    if admission is None:
        admission = {"owner": [entry["pid"], entry["start"]], "group": entry["pid"], "session": entry["pid"],
                     "ancestors": [], "born": entry.get("born"), "admitted": entry.get("admitted")}
    left, _checked = owner_survivors(admission)
    current = snapshot()
    for pid, start in processes:
        if pid in current and offload_host.same_start(start, current[pid][2]) is not False:
            left[pid] = "a recorded process, still running"
    for pid, group, sid in survivors(spaces):
        left.setdefault(pid, f"group {group}, session {sid}")
    return left


def remove(owner, why, out=print):
    """Remove by hand the guard entry whose owner's PID or identity is named, once a person has checked that nothing
    its owner started still runs, and recovery cannot prove it: its process record is missing or cannot vouch for
    every command. Recovery runs first, so an entry it can prove finished is recovered, and one whose owner or a
    process it names still runs stays. Then the census of what of the record can be read (remaining) runs, and the
    entry stays while it names anything. Otherwise the entry is removed, and the guard with its last one, its record
    deleted, and a `recovered` line logged, as recovery logs one, marked `byHand`, with why recovery left it
    (`unproven`) and the person's reason (`why`). Returns 0 when it removed or recovered the entry, and 1 otherwise.

    It is a command of its own, not an option of `qk admissions recover`, so that this repository's allow rule for
    recovery, which removes only provably finished entries, does not match it: an agent's auto mode asks before it
    removes an entry nothing proves finished (owner's decision, 2026-11-08, #315)."""
    if not why.strip():
        out("Say with --why what you checked that shows nothing its owner started still runs. Nothing was changed.")
        return 1
    with locked_guard(out) as opened:
        if opened is None:
            return 1
        guard, state, owners = opened
        identity = named(guard, owners, owner, out)
        if identity is None:
            return 1
        removed, message, unproven = reclaim(guard, state, identity)
        if removed:
            out(message)
            return 0
        if unproven not in (UNRECORDED, UNVOUCHED):
            out(f"{message}\nNothing was removed.")
            return 1
        entry = owners[identity]
        name = f"{' '.join(entry['label'].split())[:LABEL_LIMIT]} (PID {entry['pid']})"
        path = own_record(guard, identity)
        left = remaining(path, entry)
        if left:
            listing = subprocess.run(["ps", "-o", "pid,ppid,pgid,lstart,args", "-p", ",".join(map(str, sorted(left)))],
                                     capture_output=True, text=True).stdout.rstrip()
            out(f"{len(left)} process(es) its owner may have started still run, so the entry of {name} stays: "
                + "; ".join(f"PID {pid} ({reason})" for pid, reason in sorted(left.items()))
                + (f"\n{listing}" if listing else "") + "\nStop or wait for them, then run it again. Nothing was removed.")
            return 1
        del owners[identity]
        if owners: publish_guard(guard, state)
        else: guard.unlink(missing_ok=True)
        if path is not None:
            with contextlib.suppress(OSError): path.unlink(missing_ok=True)
        append_log({"event": "recovered", "identity": identity, "pid": entry["pid"],
                    "kind": "exclusive" if entry.get("exclusive") else "model" if entry.get("model") else "heavy",
                    "label": entry["label"][:LABEL_LIMIT], "uncertain": bool(entry.get("uncertain")), **logged_source(entry),
                    "commands": 0, "processes": 0, "spaces": 0, "byHand": True, "unproven": unproven,
                    "why": why.strip()[:LABEL_LIMIT]})
        out(f"Removed {name} by hand: {unproven}, and nothing its owner may have started was found running. Its entry "
            f"is removed{', and the guard with it' if not owners else ''}, and the admission log records why.")
        return 0


def front_main(argv):
    parser = argparse.ArgumentParser(prog="qk admissions front", description="Move a waiting request first on this Mac.")
    parser.add_argument("request", metavar="REQUEST", help="request id from qk admissions now")
    request = parser.parse_args(argv).request
    if not re.fullmatch(r"[0-9a-f]{32}", request):
        parser.error("give the request id shown by qk admissions now")
    directory = slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_EX)
        queue = directory / QUEUE
        waiters = queued_requests(queue)
        matches = [item for item in waiters if item.get("request") == request]
        if len(matches) != 1 or matches[0].get("withdrawRequested"):
            print(f"No unique waiting request {request} on this Mac.", file=sys.stderr)
            return 1
        waiter = matches[0]
        waiters.remove(waiter)
        waiter["front"] = True
        waiters.insert(0, waiter)
        record_queue(queue, waiters)
    print(f"Moved admission request {request} to the front on this Mac.")
    return 0


def withdraw(request, out=print, session=None, verdict=None, dispatch=None):
    """Ask a live request on this Mac to stop waiting, using the same lock as admission.

    session is a process ID whose session holds the request, for the Mac that received a dispatch to withdraw the
    request its run waits with (offload_host.Journal.withdraw): then request is None, and the observation must name the
    dispatch as well as belong to the session, and verdict, a dict, gets "state": withdrawn, admitted, none or refused. Its caller is the dispatcher's
    own, which remote.withdraw_dispatch has proved owns the dispatch. For a request named here, "state" can also be
    absent, for one that is not queued, or unowned, for one whose owner is not recorded; and "again" says that its offer
    settled meanwhile, so that asking again reaches the request (remote.until_withdrawn)."""
    verdict = {} if verdict is None else verdict
    verdict["state"] = "refused"
    if session is None and not re.fullmatch(r"[0-9a-f]{32}", request):
        raise ValueError("give the request id shown by qk admissions now, not a PID or place id")
    directory = slot_directory()
    from . import offload_host
    held = lambda pid: type(pid) is int and pid > 0 and session_of(pid) == session
    with contextlib.ExitStack() as stack:
        opened = stack.enter_context(locked_guard(out))
        if opened is None:
            return 1
        _guard, _state, owners = opened
        if session is not None:
            if session_of(session) is None:
                verdict["state"] = "none"
                out(f"The run's session {session} has ended. Nothing was changed.")
                return 1
            if any(held(entry.get("pid")) for entry in owners.values()):
                verdict["state"] = "admitted"
                out("The run has already been admitted here. It was left alone.")
                return 1
        elif request in owners:
            verdict["state"] = "admitted"
            out(f"Admission request {request} has already been admitted. It was left alone.")
            return 1
        try:
            queue = json.loads((directory / QUEUE).read_text())
        except FileNotFoundError:
            queue = {"vocaroEngineering": 1, "waiters": []}
        waiters = queue.get("waiters") if isinstance(queue, dict) and queue.get("vocaroEngineering") == 1 else None
        if not isinstance(waiters, list) or not all(isinstance(waiter, dict) for waiter in waiters):
            raise ValueError("the admission queue is unreadable; nothing was changed")
        if session is not None:
            matches = [waiter for waiter in waiters if isinstance(waiter.get("request"), str) and held(waiter.get("pid"))]
            if not matches:
                verdict["state"] = "none"
                out("The run has no request waiting here. Nothing was changed.")
                return 1
            request = matches[0]["request"]
        else:
            matches = [waiter for waiter in waiters if waiter.get("request") == request]
        if len(matches) != 1:
            verdict["state"] = "absent"
            out(f"No unique active admission request {request} on this Mac. Nothing was changed. A request whose wait "
                "is placed on another Mac, with no place kept here, is withdrawn by the id `qk remote` printed for "
                "its dispatch.")
            return 1
        waiter = matches[0]
        try:
            record = offload_host.read_json(directory / WAITS / f"{request}.json", 64 << 10)
        except FileNotFoundError:
            record = None
        pid, start = waiter.get("pid"), waiter.get("start")
        # A request in the middle of a wait here has an observation record, which must agree with its queue entry. One
        # whose place is kept between waits and offers has none, and its entry carries the owner (Admission._withdraw).
        if record is not None:
            agreed = (isinstance(record, dict) and record.get("schemaVersion") == WAIT_SCHEMA
                      and record.get("request") == request and record.get("identity") == waiter.get("identity")
                      and record.get("pid") == pid
                      and offload_host.same_start(record.get("start"), start) is not False
                      and record.get("born") == waiter.get("born"))
            stored = record.get("withdrawOwner") if agreed else None
        else:
            agreed, stored = True, waiter.get("withdrawOwner")
        if (not agreed or type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start
                or offload_host.same_process(waiter, process_start(pid)) is False):
            out(f"Cannot verify admission request {request} is still waiting. Nothing was changed.")
            return 1
        owner = withdrawal_owner()
        # A dispatched run's request names no owner (Admission.still_waiting): the dispatcher's is proved by remote.
        if session is not None and stored:
            # The session form is for a dispatched run, whose request names no owner. One that names an owner is its own
            # session's to withdraw, by its request id.
            out(f"Admission request {request} names an owner, so it is not a dispatched run's. Nothing was changed.")
            return 1
        if session is not None and (not dispatch or not isinstance(record, dict)
                                    or record.get("withdrawDispatch") != dispatch):
            out(f"Admission request {request} is not bound to this dispatch. Nothing was changed.")
            return 1
        if session is None and (not owner or not same_owner(stored, owner)):
            if not stored: verdict["state"] = "unowned"
            out(f"Admission request {request} is not owned by this session or cannot be withdrawn here. "
                "Nothing was changed.")
            return 1
        # While an offer is prepared, nothing of it is sent: its dispatcher looks for the receipt below before it sends
        # any (Place.bind_offer).
        preparing = session is None and waiter.get("offer") is True and waiter.get("offerPreparing") is True
        if waiter.get("offer") is True and not preparing:
            from . import remote
            journal = waiter.get("offerDispatch")
            if session is not None or not isinstance(journal, str) or not re.fullmatch(offload_host.DISPATCH_ID, journal):
                if journal is None and remote.unwithdrawable_offer(waiter):
                    out(f"Admission request {request} is being offered to another Mac by a dispatch that takes no "
                        "withdrawal, as one that an older Queuekeeper sent. Nothing was changed. Repeating this during the "
                        "offer cannot help; if that Mac declines it, the request can be withdrawn while it waits here.")
                    return 1
                out(f"Admission request {request} is being offered but has no active withdrawable dispatch yet. "
                    "Nothing was changed; repeat the withdrawal as the offer progresses.")
                return 1
            # Never hold this Mac's admission lock while asking another Mac. The exact dispatch id is immutable;
            # the sender's record will refuse if the offer has already settled.
            stack.close()
            return remote.withdraw_exact(journal, out, verdict)
        receipt = {"schemaVersion": 1, "request": request, "identity": waiter.get("identity"),
                   "pid": pid, "start": start, "withdrawOwner": stored,
                   **({"born": waiter["born"]} if type(waiter.get("born")) is int else {})}
        if session is not None:
            # Publish the binding receipt itself in durable state. The pending admission checks it directly,
            # so there is no interval in which recovery could report success without a binding cancellation.
            path = offload_host.dispatch_withdrawal_path(dispatch)
            receipt.update(dispatch=dispatch, withdraw="withdrawn")
            keep = offload_host.JOURNAL_KEPT
        else:
            path = directory / "admission-withdrawals" / f"{request}.json"
            keep = 0
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only records whose process is proved ended may go; acceptance stays binding while it lives.
        with contextlib.suppress(Exception): sweep_waits(path.parent, keep=keep)
        publish_guard(path, receipt)
        verdict["state"] = "withdrawn"
        if waiter.get("withdrawRequested") is not True:
            waiter["withdrawRequested"] = True
            try:
                record_queue(directory / QUEUE, waiters)
            except OSError as error:
                # The receipt above already binds: the request stops at its next check whatever the queue says.
                out(f"Admission request {request} is withdrawn: its cancellation receipt is durable and binds, so it "
                    "will stop at its next check and nothing will run. Only its queue record could not be updated "
                    f"({error}), so `qk admissions now` may still list it until then.")
                return 0
        if preparing:
            out(f"Withdrawal requested for admission request {request}. Its next offer to another Mac has not been "
                "sent: it will stop before that is sent or before its next wait here, and nothing will run.")
        elif record is None:
            out(f"Withdrawal requested for admission request {request}. It is between waits here, with no offer to "
                "another Mac in progress: it will stop before its next wait or offer, and nothing will run.")
        else:
            out(f"Withdrawal requested for admission request {request}. It will stop waiting on its next check.")
        return 0


def queued_place(identity, pid):
    """This Mac's queue entry of the place identity, held by process pid, or None. The caller holds the queue lock."""
    try: waiters = json.loads((slot_directory() / QUEUE).read_text())["waiters"]
    except FileNotFoundError: return None
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("the admission queue is unreadable; nothing was changed") from None
    return next((waiter for waiter in waiters if isinstance(waiter, dict) and waiter.get("identity") == identity
                 and waiter.get("pid") == pid and isinstance(waiter.get("request"), str)), None)


def session_of(pid):
    """The session ID of process pid, or None when it has ended."""
    try: return os.getsid(pid)
    except OSError: return None


def withdraw_main(argv=None):
    parser = argparse.ArgumentParser(prog="qk admissions withdraw", description="Withdraw a still-waiting "
                                     "admission request owned by this session: on this Mac by its request id, or, by "
                                     "the dispatch id `qk remote` printed, one that this session sent to another Mac "
                                     "and that still waits, there or for its next offer. A request already admitted is "
                                     "reported and left alone.")
    parser.add_argument("request", metavar="REQUEST", nargs="?", help="the request id shown by qk admissions now "
                        "--here, or the dispatch id `qk remote` printed")
    # The receiving Mac's own form (offload_host.Journal.withdraw): the request its dispatched run waits with.
    parser.add_argument("--session-of", type=int, metavar="PID", help=argparse.SUPPRESS)
    parser.add_argument("--dispatch-id", help=argparse.SUPPRESS)
    # An older toolkit must refuse this form before cancelling: the sender requires a durable offer receipt.
    parser.add_argument("--offer-withdrawal", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.offer_withdrawal and (args.session_of is None or not args.dispatch_id):
            parser.error("--offer-withdrawal requires a dispatch and its session")
        if args.session_of is not None:
            verdict, lines = {}, []
            status = withdraw(None, out=lines.append, session=args.session_of, verdict=verdict, dispatch=args.dispatch_id)
            print(json.dumps({"withdraw": verdict["state"], "message": " ".join(lines)}))
            return status
        if not args.request: parser.error("give a request or dispatch id")
        from queuekeeper import remote
        if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{8}", args.request):
            return remote.withdraw_dispatch(args.request)
        return remote.until_withdrawn(lambda out, verdict: withdraw(args.request, out=out, verdict=verdict))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2


def remove_main(argv=None):
    """qk admissions remove OWNER --why TEXT: remove by hand an entry recovery cannot prove finished."""
    parser = argparse.ArgumentParser(prog="qk admissions remove", description="Remove by hand a guard entry that "
        "recovery cannot prove finished, its process record missing or unable to vouch for every command, once you "
        "have checked that nothing its owner started still runs. Recovery runs first: an entry it can prove finished "
        "is recovered, and one whose owner or a process it names still runs stays. Then it checks what of the process "
        "record can be read, and the owner's process group or session, and leaves the entry while anything there "
        "runs. The admission log records the removal and why. It exits 1 when it removes nothing. Unlike `qk "
        "admissions recover`, it is deliberately outside this repository's allow rule for recovery.")
    parser.add_argument("owner", metavar="OWNER", help="the PID or identity of the entry's owner, as `qk admissions "
                        "recover` lists it")
    parser.add_argument("--why", required=True, metavar="TEXT", help="what you checked that shows nothing its owner "
                        "started still runs; the admission log keeps it")
    args = parser.parse_args(argv)
    try:
        return remove(args.owner, args.why)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2


def recover_main(argv=None):
    """qk admissions recover [OWNER]: the guard's dead or uncertain entries, or the recovery of one."""
    parser = argparse.ArgumentParser(prog="qk admissions recover", description="List the guard's dead or uncertain "
        "entries, or recover one: remove that entry alone, and the guard with its last one, once its owner has ended "
        "and a census against its process record finds nothing of its commands still running. It exits 1 when it "
        "removes nothing, and leaves a live owner's entry, an entry without a process record and a guard that is "
        "unreadable or not in admission's format alone.")
    parser.add_argument("owner", nargs="?", metavar="OWNER", help="the PID or identity of the entry's owner, as the "
                        "listing names it; without it, list the guard's dead or uncertain entries")
    parser.add_argument("--host", metavar="HOST", help="list or recover on this SSH host, using its login shell "
                        "and its configured Queuekeeper checkout; without it, use this Mac")
    args = parser.parse_args(argv)
    try:
        if args.host:
            from queuekeeper import remote
            return remote.recover_admission(args.host, args.owner)
        return recover(args.owner)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument("--exclusive", action="store_true")
    kind.add_argument("--model", action="store_true")
    parser.add_argument("--whole-host", action="store_true", help="take every guaranteed slot, as a whole-host lane "
                        "does, so that no other such lane runs beside the command on this host")
    parser.add_argument("--width", type=int, default=1, metavar="N", help="count as N guaranteed slots, for a command "
                        "that runs N processes side by side; a width that reaches every guaranteed slot of this host is "
                        "a whole-host lane")
    parser.add_argument("--timeout", type=float, default=5400)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.width < 1: parser.error("--width needs at least 1")
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command: parser.error("a command is required")
    from queuekeeper.processes import forwarding_signals, supervise
    try:
        with forwarding_signals(), Admission(" ".join(command), args.exclusive, args.timeout, args.model,
                                             args.whole_host, supervised=True, width=args.width,
                                             slot_source=slot_sources.EXCLUSIVE_OPTION if args.exclusive else
                                             slot_sources.WHOLE_HOST_OPTION if args.whole_host else None) as admission:
            environment = dict(os.environ)
            return supervise(command, cwd=Path.cwd(), env=environment, on_stop=admission.interrupted)
    except (AdmissionRecordError, Withdrawn) as error:
        print(f"heavy: {error}", file=sys.stderr)
        return BUSY


def json_descriptors():
    token = json.loads(os.environ[TOKEN])
    return [(index, item["fd"]) for index, item in enumerate(token["locks"])]


if __name__ == "__main__":
    # The module as supervision imports it, not this copy run as __main__, so that supervision finds the
    # admission this process holds and writes its process record.
    from queuekeeper import resources
    raise SystemExit(resources.main())
