"""Bounded supervision of the process group this invocation creates."""
import contextlib
from functools import partial
import os
import json
from pathlib import Path
import re
import resource
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

# How ps prints a process's start (lstart), with its spacing collapsed.
STARTED = "%a %b %d %H:%M:%S %Y"
# Seconds an observed descendant may outlive the root before it is stopped, and then before
# SIGTERM becomes SIGKILL. Xcode's DTServiceHub can outlive xcodebuild by minutes, ignoring SIGTERM.
LINGER, KILL_AFTER = 60, 10
# Seconds a foreground run has between SIGTERM and SIGKILL instead: it restores what it changed on a Mac
# that keeps its state, VoiceOver first, then collects what it heard.
# On 2026-10-30 a stop at KILL_AFTER left VoiceOver on there. Chosen to cover a session's restoration and
# a lane's bounded collection of its end state; not measured.
FOREGROUND_KILL_AFTER = 120
# Seconds a stopped command's processes have after SIGKILL before the run is uncertain.
KILL_WAIT = 5
# Seconds queuekeeper lets a lane or an `qk admit` command run that declares no limit of its own, so that no run
# waits forever on a hang: ExampleApp's tests waited on a thumbnail request from 08:13 on 2026-10-31 with
# none. More than twice the longest admission the log held from 2026-10-27 to 2026-10-31, 53 min of
# ExampleProject's tests; a lane that runs longer says so with its own timeout.
DEFAULT_LIMIT = 7200
# Seconds beyond KILL_AFTER that SIGKILL waits while a live admission owner is among the processes,
# as a nested qk admit in a self lane's script is: it stops its own command, with a KILL_AFTER
# and KILL_WAIT of its own, then settles its guard entry, which SIGKILL would strand. It also
# bounds an owner that never settles.
SETTLE_WAIT = 30
# Seconds after a stop began that SIGKILL waits at most for a process that carries out its own stop (self_stopping).
# Its ordinary grace starts once that process ends. On 2026-12-16 a --voiceover run of two simulators took 18 s to
# clean up on a Mac whose load peaked at 779; like FOREGROUND_KILL_AFTER, the bound itself is chosen, not measured.
SELF_STOP_WAIT = 120
# Seconds between supervise's readings of free disk space while a command it watches for space runs (space).
SPACE_POLL = 10
# Seconds between supervise's readings of a running lane's place against its timing baseline (pace).
PACE_POLL = 1
# The signals forwarding_signals carries out as a supervised stop. SIGKILL cannot be caught.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_stops = []
# Seconds between two looks at whether a stop arrived while supervise waits for a listing of the processes (census_unless_hurried).
LISTING_POLL = 0.05
# Seconds a stop may wait before supervise acts on it without saying so: past it, the signal's arrival and what
# supervise was doing then are logged (vocaro/queuekeeper#76).
LATE_STOP = 1
# Keep host-wide evidence of blocked censuses even after their individual run directories are pruned (#76).
SLOW_CENSUS_SECONDS = 5
# When each stop signal arrived (time.time()) and what supervise was doing then, parallel to _stops.
_arrivals = []
_doing = [""]
# The signals a POSIX shell starts a `cmd &` job with ignored when it has no job control, as a non-interactive
# zsh or sh does. Every process inherits an ignored signal through exec (historical issue 47).
BACKGROUND_IGNORED = (signal.SIGINT, signal.SIGQUIT)
# Seconds supervise waits for a held command's exec once on_start has released it, which covers an
# interpreter start on a busy host; not measured. Past it the run goes on, and a failed exec then shows
# only as status 127, not NotStarted.
GATE_WAIT = 30
# What a command with an on_start starts as: it keeps the PID and start time through the exec, and runs
# nothing unless on_start returns, which a launcher's death prevents by closing the gate. The release is
# the command's environment, since macOS's framework Python adds to its own. An exec failure goes back
# on the second descriptor, which a successful exec closes. Python ignores these two signals at its
# start, and the command must not inherit that, as it does not from subprocess.
GATE = """
import json, os, signal, sys
gate, told = int(sys.argv[1]), int(sys.argv[2])
release = b""
while part := os.read(gate, 65536): release += part
if not release.endswith(b"\\n"): os._exit(1)
os.close(gate)
os.set_inheritable(told, False)
for name in ("SIGPIPE", "SIGXFSZ"): signal.signal(getattr(signal, name), signal.SIG_DFL)
try: os.execvpe(sys.argv[3], sys.argv[3:], json.loads(release))
except Exception as error:
    os.write(told, f"{sys.argv[3]}: {error}".encode())
    os._exit(127)
"""


# The kernel's process table, which ps reads, as sysctl's KERN_PROC_ALL gives it: one kinfo_proc of KINFO_SIZE bytes for
# each process, on arm64 and x86_64 alike. Its extern_proc begins with p_starttime (a timeval, seconds first) and has
# p_pid at byte 40; its eproc has e_ppid and e_pgid at bytes 560 and 564 of the whole (resources.kernel_start).
KINFO_SIZE, KINFO_PID, KINFO_PPID, KINFO_PGID = 648, 40, 560, 564
# Reuse the most recently successful table size, with room for new processes. A stale capacity only costs an
# extra size query; each call still reads its own fresh table and keeps no process data from another call.
_kernel_capacity = 0
# How wide ps pads the lstart column, which it prints left-justified even as the last column.
LSTART_WIDTH = 28
# The locales whose %c, which ps prints a start by, is C's: a process's start that this toolkit reads from the kernel is
# text ps would print, which recorded identities are compared with, only in them. en_GB's, for one, is "Sat 28 Nov".
C_TIMES = re.compile(r"(?:|C|POSIX|C\..*|en_US(?:\..*)?)")


# What the latest snapshot says of how it was taken, for timed_snapshot: the path that ran, and the seconds of the
# underlying call. It is per thread, because parallel lanes supervise on threads of one process (parallel.py), and
# one thread's census must not overwrite another's between snapshot() and its report.
_census = threading.local()


def census_detail():
    """This thread's snapshot detail, created empty on first use."""
    if not hasattr(_census, "detail"): _census.detail = {}
    return _census.detail


def kernel_locale():
    """Whether this Mac's locale prints a start as the kernel's reading of one does (see C_TIMES)."""
    return sys.platform == "darwin" and bool(C_TIMES.fullmatch(
        os.environ.get("LC_ALL") or os.environ.get("LC_TIME") or os.environ.get("LANG") or ""))


def kernel_table():
    """snapshot's listing from the kernel's process table, with no process started, or None when this Mac's locale
    would have ps print a start differently or the kernel cannot be read: ps then lists them.

    On 2026-11-28 a sample by ps took 24 ms of CPU, on a Mac with 700 processes, and supervision takes one about every
    80 ms for as long as each command runs, here and in every lane and test process under it: in one merge-queue test, 201
    samples took 10 s of its 24 (vocaro/queuekeeper#257). This one takes 2.4 ms. Rows are byte for byte ps's, its
    padding too, and the kernel's own PID 0, which ps -ax leaves out, is left out."""
    global _kernel_capacity
    if not kernel_locale(): return None
    import ctypes
    sysctl_began = time.monotonic()
    detail = census_detail()
    detail.update(sizeCallSeconds=0.0, readCallSeconds=0.0, sizeCalls=0, readCalls=0)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        mib = (ctypes.c_int * 4)(1, 14, 0, 0)  # CTL_KERN, KERN_PROC, KERN_PROC_ALL
        # KERN_PROC_ALL even walks the process list to count its rows (including taking a reference to each).
        # Usually a single fresh read into the last successful capacity suffices. If it has grown, ask its size
        # and retry as before, with room for more processes between the size query and the read (#76).
        capacity = _kernel_capacity
        for _attempt in range(4 if capacity else 3):
            if not capacity:
                size = ctypes.c_size_t(0)
                began = time.monotonic()
                status = libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0)
                detail["sizeCallSeconds"] += time.monotonic() - began
                detail["sizeCalls"] += 1
                if status != 0: return None
                capacity = size.value + 64 * KINFO_SIZE
            found = ctypes.create_string_buffer(capacity)
            size = ctypes.c_size_t(len(found))
            began = time.monotonic()
            status = libc.sysctl(mib, 4, found, ctypes.byref(size), None, 0)
            detail["readCallSeconds"] += time.monotonic() - began
            detail["readCalls"] += 1
            if status == 0: break
            capacity = 0
        else:
            return None
    except (OSError, AttributeError):
        return None
    census_detail()["callSeconds"] = time.monotonic() - sysctl_began
    if size.value == 0 or size.value % KINFO_SIZE: return None
    raw, result, number = found.raw[:size.value], {}, partial(int.from_bytes, byteorder=sys.byteorder, signed=True)
    for at in range(0, size.value, KINFO_SIZE):
        pid = number(raw[at + KINFO_PID:at + KINFO_PID + 4])
        if pid <= 0: continue
        started = time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(number(raw[at:at + 8])))
        result[pid] = (number(raw[at + KINFO_PPID:at + KINFO_PPID + 4]), number(raw[at + KINFO_PGID:at + KINFO_PGID + 4]),
                       started.ljust(LSTART_WIDTH))
    # A table without this process is not one this reading understood.
    if os.getpid() not in result: return None
    _kernel_capacity = size.value + 64 * KINFO_SIZE
    return result


def snapshot():
    """Every process on this Mac, {PID: (parent, group, start as ps -o lstart= prints it)}: from the kernel's table
    (kernel_table), or from ps where that cannot be read."""
    tried = time.monotonic()
    table = kernel_table()
    if table is not None:
        census_detail().update(path="kernel", processes=len(table))
        return table
    census_detail().update(path="ps", fallback="kernel-unreadable" if kernel_locale() else "locale",
                         kernelSeconds=time.monotonic() - tried)
    census_detail().pop("callSeconds", None)
    # A stop sent to this whole process tree, as an agent's task stop sends it, can end ps too.
    ps_began = time.monotonic()
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    for _attempt in range(3):
        listed = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True)
        if listed.returncode >= 0: break
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    census_detail().update(callSeconds=time.monotonic() - ps_began,
                         childCpuSeconds=(after.ru_utime + after.ru_stime) - (children.ru_utime + children.ru_stime))
    if listed.returncode:
        raise subprocess.CalledProcessError(listed.returncode, listed.args, listed.stdout, listed.stderr)
    output = listed.stdout
    result = {}
    for line in output.splitlines():
        parts = line.split(maxsplit=3)
        if len(parts) == 4:
            result[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3])
    census_detail()["processes"] = len(result)
    return result


def log_slow_census(timing, *, directory=None):
    """Keep bounded census evidence without starting another process listing or waiting for the log's lock."""
    from queuekeeper.offload_host import census_event
    census_event({"toolkit": __file__, **timing}, directory=directory)


def measured_snapshot():
    """(listing, error, timing): snapshot() and how it went, as timed_snapshot reports it. One of listing and error is
    None. It runs wherever it is called, so that a thread of its own can take it without the thread-local detail
    leaving it."""
    census_detail().clear()
    began, thread = time.monotonic(), time.thread_time()
    listed = error = None
    try: listed = snapshot()
    except BaseException as raised: error = raised
    timing = {"wallSeconds": max(0.0, time.monotonic() - began),
              "threadCpuSeconds": max(0.0, time.thread_time() - thread),
              "failed": error is not None, **census_detail()}
    if timing["wallSeconds"] >= SLOW_CENSUS_SECONDS:
        log_slow_census({"state": "completed", "thread": threading.get_native_id(), **timing})
    return listed, error, timing


def timed_snapshot(report):
    """snapshot(), with its timing told to report: the wall seconds around it, this thread's CPU seconds in
    it, the path that ran (kernel, or ps with why), and the seconds of the underlying call. Wall time well
    beyond the thread's CPU and the call means the supervisor was not running, which is scheduler delay;
    wall time in the call itself is the kernel or ps being slow, or the call being descheduled."""
    listed, error, timing = measured_snapshot()
    report(timing)
    if error is not None: raise error
    return listed


def census_unless_hurried(report, hurry, previous, pending):
    """timed_snapshot(report), except that when hurry() becomes true while the listing is still running it returns
    previous, the last listing, and the listing goes on in a thread of its own: its result is the next call's. A
    listing can stall for a minute on a loaded Mac (vocaro/queuekeeper#76), and a stop that waited behind one was
    acted on 27 s late. With no previous listing there is nothing to act on, so it waits. report is told each
    listing's timing from the calling thread, when the listing has finished. pending, a dict the caller keeps for one
    run and drops with it, holds the listing still running, so that no later run picks it up."""
    job = pending.get("job")
    if job is None:
        job = pending["job"] = {"done": threading.Event(), "began": time.monotonic()}
        def run():
            job["thread"] = threading.get_native_id()
            job["listed"], job["error"], job["timing"] = measured_snapshot()
            job["done"].set()
        threading.Thread(target=run, daemon=True, name="census").start()
    while not job["done"].wait(LISTING_POLL):
        if previous is not None and hurry(): return previous
        elapsed = time.monotonic() - job["began"]
        if elapsed >= SLOW_CENSUS_SECONDS and not job.get("reported"):
            job["reported"] = True
            log_slow_census({"state": "pending", "thread": job.get("thread"), "wallSeconds": elapsed})
    pending.clear()
    report(job["timing"])
    if job["error"] is not None: raise job["error"]
    return job["listed"]


def descendants(current, roots):
    """The processes of a snapshot below these PIDs by parent, whatever their process group or session, as
    {PID: (parent, group, start)}; the roots themselves are not included."""
    found, frontier = {}, set(roots)
    while frontier:
        frontier = {pid for pid, (parent, _group, _birth) in current.items()
                    if parent in frontier and pid not in found and pid not in roots}
        found.update({pid: current[pid] for pid in frontier})
    return found


def session(pid):
    """A live process's session, or None once it has ended. ps -o sess prints 0 on macOS."""
    try: return os.getsid(pid)
    except OSError: return None


def birth_time(start):
    """A start as ps prints it (lstart), in seconds since the epoch, or None."""
    try: return time.mktime(time.strptime(" ".join(start.split()), STARTED))
    except (AttributeError, TypeError, ValueError, OverflowError): return None


def birth_of(pid):
    """When the process at pid was born, to the microsecond, in the kernel's words, or None where that cannot be read.
    No time zone changes it."""
    from queuekeeper.offload_host import kernel_start
    try: return kernel_start(pid, precise=True)
    except (LookupError, OSError, ValueError, OverflowError): return None


def _prints_as(birth, start):
    """Whether this birth_of reading prints as start, as ps prints a start in the zone there is now."""
    printed = time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(int(birth.partition(".")[0])))
    return printed.split() == start.split()


class Sightings:
    """The start text each process of a run was first seen with, and the kernel's birth of it. A start prints as local
    time, so every process reads differently once the Mac's time zone has changed (vocaro/queuekeeper#667). restore
    puts the first text back into a listing for a process the kernel says is still the one first seen, so that the
    run goes on comparing texts exactly: a process with no proved birth keeps what the listing says, and is taken for
    another."""

    def __init__(self):
        self.held = {}  # {PID: (start first seen, birth or None)}

    def note(self, rows):
        """Keep what is new among these rows of a listing. A birth is kept only where it prints as the start listed,
        which one of a process that has taken the PID since does not."""
        for pid, row in rows.items():
            held = self.held.get(pid)
            if held is None or held[0] != row[2]:
                birth = birth_of(pid)
                self.held[pid] = (row[2], birth if birth is not None and _prints_as(birth, row[2]) else None)

    def proven(self, pid, start):
        """Whether the process at pid now is the one first seen there with the start text start."""
        held = self.held.get(pid)
        return (held is not None and held[1] is not None and held[0].split() == start.split()
                and birth_of(pid) == held[1])

    def restore(self, listed):
        """listed, a snapshot, with the start first seen in place of the one printed now for each process proved to
        be the same. Only a process whose text differs is asked about."""
        for pid, (start, _birth) in self.held.items():
            row = listed.get(pid)
            if row is not None and row[2] != start and self.proven(pid, start): listed[pid] = (row[0], row[1], start)
        return listed


def survivors(spaces, closed=None):
    """Every live process in these process groups and sessions, as (pid, group, session).

    The command and every process it was seen with have ended, and the kernel never gives a new
    process a PID that still names a group or session. An ID that is a live process's PID was
    therefore taken over after the command's group or session ended, and is skipped.

    closed gives, for a group or session, when the first sample found nothing of the command in it
    (time.time()). A process born after that is not counted for it: the kernel can give the ID's PID
    to a newcomer once the group is empty, and the newcomer can make a group of its own and exit, as
    the owner's Riot Client launcher did on 2026-11-07 (#240). A leftover born before is still found,
    and so is one born after that the command's own unseen leftover is in, by that leftover.
    """
    current = snapshot()
    spaces = spaces - current.keys()
    closed = closed or {}
    found = []
    for pid, (_parent, group, birth) in current.items():
        sid = session(pid)
        born = birth_time(birth)
        if any(space in spaces and (space not in closed or born is None or born <= closed[space])
               for space in (group, sid)):
            found.append((pid, group, sid))
    return found


def describe(pids, known, root, kill_after=KILL_AFTER, helpers=""):
    """The processes still running after the root, with the parent and group each was first seen with;
    with helpers, the name of the tool whose own programs these are, stopped without the grace."""
    pids = sorted(pids)
    listing = subprocess.run(["ps", "-o", "pid,ppid,pgid,lstart,args", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True).stdout.rstrip()
    seen = "; ".join(f"{pid} with parent {known[pid][0]}, group {known[pid][1]}" for pid in pids)
    when = (f"{helpers} program(s) that launchd adopted when the command (PID {root}) exited, without waiting "
            f"{LINGER:g}s," if helpers else f"process(es) still running {LINGER:g}s after the command (PID {root}) exited,")
    return (f"supervise: stopping {len(pids)} {when} with SIGTERM, then SIGKILL after {kill_after:g}s; first seen: "
            f"{seen}\n{listing}")


def adopted_helper(parent, command):
    """The name of the tool whose own program a descendant still running after the root is, once launchd has adopted
    it and nothing of the run waits on it (plugins.ADOPTED_HELPERS), or None. On 2026-11-04 every one of 44 stops of
    Xcode's in the queue's lane logs had waited out LINGER, each holding its lane and heavy slot about 70 s after the
    work ended."""
    if parent != 1 or not command: return None
    from queuekeeper import plugins
    return next((name for helper in plugins.ADOPTED_HELPERS if (name := helper(command))), None)


def commands(pids):
    """The command line of each of these processes that ps lists, by PID."""
    listed = subprocess.run(["ps", "-o", "pid=,args=", "-p", ",".join(map(str, sorted(pids)))],
                            capture_output=True, text=True).stdout
    return {int(parts[0]): parts[1] for parts in (line.split(maxsplit=1) for line in listed.splitlines())
            if len(parts) == 2 and parts[0].isdigit()}


def owners(identities, environment):
    """Those of these {PID: start} processes that the environment's admission guard records as owners."""
    from queuekeeper.offload_host import same_start
    from queuekeeper.resources import guard_owners
    recorded = guard_owners(environment)
    return sorted(pid for pid, start in identities.items()
                  if any(owner == pid and same_start(began, start) is not False for owner, began in recorded))


def beside_guard(environment, suffix):
    """The folder of that suffix beside the environment's admission guard, never another account's."""
    from queuekeeper import offload_host, resources
    return offload_host.guard_folder(environment, suffix, resources.GATE_LOCK)


def registered(environment, suffix, first):
    """The files registered in first and in the environment's other folders of that suffix (offload_host.guard_folders)."""
    from queuekeeper import offload_host, resources
    found = []
    for folder in offload_host.guard_folders(environment, suffix, first, resources.GATE_LOCK):
        with contextlib.suppress(OSError):
            found += [Path(entry.path) for entry in os.scandir(folder) if not entry.name.startswith(".")]
    return found


def make_folder(directory):
    """Make a folder beside the guard, or raise OSError when another account has taken its name."""
    from queuekeeper.offload_host import own_folder
    if not own_folder(directory, make=True): raise OSError(f"{directory} cannot be this account's own folder")


def self_stop_directory(environment):
    """Where the processes that carry out their own stop are registered, beside the environment's admission guard."""
    return beside_guard(environment, ".self-stopping")


@contextlib.contextmanager
def self_stopping():
    """Say, to every supervise above this process, that this process carries out its own stop: it ends the commands
    below it itself, and then runs more to put back what they changed, as a --voiceover run switches VoiceOver off
    and releases its simulators. A stop then goes to this process and not to the processes below it, and SIGKILL waits
    up to SELF_STOP_WAIT for it. Enter it inside forwarding_signals, before changing anything, and leave it only once
    everything is put back. Signaled as they started, such a run's own simctl and devicectl failed, and VoiceOver
    stayed on (vocaro/queuekeeper#545).

    The registration is a file named by PID that holds the process's start. One that cannot be written leaves
    the ordinary stop in place, and says so."""
    from queuekeeper.offload_host import same_start
    from queuekeeper.resources import process_start
    directory = self_stop_directory(os.environ)
    path, part = directory / str(os.getpid()), directory / f".{os.getpid()}.part"
    try:
        make_folder(directory)
        # What a killed process left.
        for left in directory.iterdir():
            if left.name.isdecimal() and same_start(left.read_text(), process_start(int(left.name))) is False:
                left.unlink(missing_ok=True)
        part.write_text(" ".join(process_start(os.getpid()).split()))
        part.replace(path)
    except (OSError, AttributeError) as error:
        print(f"supervise: a stop of PID {os.getpid()} will also signal the commands it runs to clean up: it could not "
              f"be registered: {error}", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        with contextlib.suppress(OSError): path.unlink(missing_ok=True)


def self_stoppers(identities, environment):
    """Those of these {PID: start} processes that carry out their own stop (self_stopping)."""
    from queuekeeper.offload_host import same_start
    found = set()
    for path in registered(environment, ".self-stopping", self_stop_directory(environment)):
        if not path.name.isdecimal() or int(path.name) not in identities: continue
        with contextlib.suppress(OSError):
            if same_start(path.read_text(), identities[int(path.name)]) is not False: found.add(int(path.name))
    return found


def supervisor_directory(environment):
    """Where the processes that are supervising a command are registered, beside the environment's admission guard."""
    return beside_guard(environment, ".supervising")


# How many commands this process is supervising, each on a thread of its own, and the lock over the count and its file.
_supervised, _supervised_lock = 0, threading.Lock()
# The folder it registered in, kept until its last supervision ends.
_supervised_in = None


def _supervising(change):
    """Say, to every supervise above this process, how many commands this process is supervising, so that its polling
    is not counted as the progress of the work (progress.Monitor.counted, vocaro/queuekeeper#654). change is 1 as a
    supervision begins and -1 as it ends. The registration is a file named by PID that holds the process's start and
    the count. One that cannot be written leaves this process's CPU counted as any other's, so that a stall of its
    command may be missed; it never stops work."""
    global _supervised, _supervised_in
    from queuekeeper.offload_host import same_start
    from queuekeeper.resources import process_start
    with _supervised_lock:
        if not _supervised or _supervised_in is None: _supervised_in = supervisor_directory(os.environ)
        directory = _supervised_in
        _supervised = max(_supervised + change, 0)
        path = directory / str(os.getpid())
        try:
            if not _supervised:
                path.unlink(missing_ok=True)
                # The last to end leaves nothing beside the guard; one that others still use is not empty.
                with contextlib.suppress(OSError): directory.rmdir()
                return
            make_folder(directory)
            if change > 0 and _supervised == 1:
                # What a killed process left.
                for left in directory.iterdir():
                    if left.name.isdecimal() and \
                            same_start(left.read_text().partition("\n")[0], process_start(int(left.name))) is False:
                        left.unlink(missing_ok=True)
            part = directory / f".{os.getpid()}.part"
            words = " ".join(process_start(os.getpid()).split()) + f"\n{_supervised}"
            try: part.write_text(words)
            except FileNotFoundError:
                # The last of the others removed the folder since it was made.
                make_folder(directory)
                part.write_text(words)
            part.replace(path)
        except (OSError, AttributeError, ValueError):
            # Also another process removing a stale entry at the same moment.
            pass
        except BaseException:
            # The caller takes a supervision that did not begin as one it need not end.
            if change > 0: _supervised -= 1
            raise


def supervisors(identities, environment):
    """{PID: how many commands it supervises} for those of these {PID: start} processes that registered that they are
    supervising (_supervising)."""
    from queuekeeper.offload_host import same_start
    found = {}
    for path in registered(environment, ".supervising", supervisor_directory(environment)):
        if not path.name.isdecimal() or int(path.name) not in identities: continue
        with contextlib.suppress(OSError, ValueError):
            recorded, _, count = path.read_text().partition("\n")
            if same_start(recorded, identities[int(path.name)]) is not False: found[int(path.name)] = int(count)
    return found


def testing_directory(environment):
    """Where the tests that report to a file of their own are registered, beside the environment's admission guard."""
    return beside_guard(environment, ".testing")


@contextlib.contextmanager
def reporting(output, idle=()):
    """Say, to every supervise above this process, that while this is held, tests that run outside this lane's own log
    report to the file output, and that the processes of idle, {PID: start}, run on whether or not those tests do, as
    an emulator does. Writing output is then the lane's progress, and the CPU of those processes, and of everything
    they started, is not (progress.Monitor, vocaro/queuekeeper#655). Create output first, and flush what is written
    to it: the monitor sees the file, not a buffer.

    The registration is a file of its own that names this process by PID and start, so it counts only while this
    process runs, and names each idle process the same way, so that a PID used again is left alone. One that cannot be
    written leaves every process's CPU counted and output unwatched, and says so: it never stops work."""
    from queuekeeper.resources import process_start
    from queuekeeper.offload_host import same_start
    directory = testing_directory(os.environ)
    path = directory / f"{os.getpid()}-{uuid.uuid4().hex}"
    part = directory / f".{path.name}.part"
    try:
        words = json.dumps({"pid": os.getpid(), "start": " ".join(process_start(os.getpid()).split()),
                            "output": os.path.abspath(output),
                            "idle": {str(pid): " ".join(start.split()) for pid, start in dict(idle).items() if start}})
        make_folder(directory)
        # What a killed process left.
        for left in directory.iterdir():
            pid = left.name.partition("-")[0]
            if pid.isdecimal() and left.name != path.name:
                with contextlib.suppress(OSError, ValueError):
                    if same_start(json.loads(left.read_text())["start"], process_start(int(pid))) is False:
                        left.unlink(missing_ok=True)
        try: part.write_text(words)
        except FileNotFoundError:
            # The last of the others removed the folder since it was made.
            make_folder(directory)
            part.write_text(words)
        part.replace(path)
    except (OSError, AttributeError, ValueError) as error:
        print(f"supervise: the tests PID {os.getpid()} runs are not registered, so a stall of them may be missed: "
              f"{error}", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
            # One that others still use is not empty.
            directory.rmdir()


def registered_tests(identities, current, environment):
    """(idle, outputs) of the registrations (reporting) made by those of these {PID: start} processes that registered:
    idle, those of identities that a registration names as idle and everything below them in the snapshot current,
    and outputs, the sorted files their tests report to."""
    from queuekeeper.offload_host import same_start
    named, outputs = set(), set()
    for path in registered(environment, ".testing", testing_directory(environment)):
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
            entry = json.loads(path.read_text())
            pid = entry["pid"]
            if pid not in identities or same_start(entry["start"], identities[pid]) is False: continue
            outputs.add(str(entry["output"]))
            for other, start in entry["idle"].items():
                other = int(other)
                if other in identities and same_start(start, identities[other]) is not False: named.add(other)
    below = set(descendants(current, named)) & identities.keys()
    return named | below, tuple(sorted(outputs))


def held_locks(environment):
    """The descriptors of the admission locks that the environment's token names and this process
    holds, for the command to inherit: each open on the lock file its entry names, which names the
    entry's owner.

    A token can reach a process without its descriptors, as a plain subprocess call starts its
    child, and its numbers then name nothing or another file; `qk unittest` started each module's
    process so until it passed these on too. Passed on, a closed one stopped a lane from starting
    with EBADF, and an open one gave the command that file (#70). The command keeps the token, so a
    nested admission in it refuses the token rather than taking a slot.
    """
    try:
        locks = json.loads(environment.get("QUEUEKEEPER_RESOURCE_TOKEN") or "{}").get("locks", [])
    except (ValueError, AttributeError):
        return ()
    held = []
    for item in locks if isinstance(locks, list) else []:
        try:
            opened, named = os.fstat(item["fd"]), os.stat(item["path"])
            if (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino) and \
                    item["nonce"] in os.pread(item["fd"], 4096, 0).decode(errors="replace"):
                held.append(item["fd"])
        except (KeyError, TypeError, ValueError, OSError):
            continue
    return tuple(held)


class NotStarted(OSError):
    """The command could not be started, so it left no process to wait for."""


class Interrupted(Exception):
    """A stop signal ended the run, leaving none of its observed processes running."""

    def __init__(self, signum, detail):
        super().__init__(f"Stopped by {signal.Signals(signum).name} {detail}")
        self.signum = signum


class TimedOut(TimeoutError):
    """The run's timeout expired, and then the command and every observed descendant ended."""


class Unconfirmed(RuntimeError):
    """The command ended, or was ended, but not every process it was seen using is confirmed ended, so its
    reservation is retained. timed_out says whether its timeout or quiet bound ended it: such a run is unmeasured,
    as a TimedOut one is, not failed. On 2026-11-15 a gate another Mac's full swap slowed past its limit, with
    2235 tests passed and none failed, left one process its cleanup could not see end, and the queue sent the entry
    back as failed."""

    def __init__(self, message, timed_out=False, stop_reason=None):
        super().__init__(message)
        self.timed_out = timed_out
        self.stop_reason = stop_reason


class Canceled(TimedOut):
    """The caller canceled the run (supervise's cancel), and then the command and every observed descendant ended,
    as after a timeout: the merge queue throws away a gate stacked on a batch that did not land."""


class ScreenLocked(TimedOut):
    """A confirmed lock stopped the command that required an unlocked screen."""

    def __init__(self, reading):
        super().__init__("the screen is locked")
        self.reading = reading


class DisplayAsleep(TimedOut):
    """A lane that declared "display": true was stopped because its display stayed off past the time Queuekeeper
    allows, after it tried to wake it: the lane could only end unmeasured (vocaro/queuekeeper#551)."""

    def __init__(self, message, events=()):
        super().__init__(message)
        self.events = list(events)


class Stalled(TimedOut):
    """A lane's explicit quiet bound stopped it, and ownership cleanup confirmed every process ended."""


class TooSlow(TimedOut):
    """A lane ran past its fail threshold over its timing baseline (supervise's pace, lane_timing.Pace), and then the
    command and every observed descendant ended. Unlike a timeout, it is the lane's failure: a lane that became that
    much slower than its own recent passing runs is a change's to explain."""


class OutOfSpace(TimedOut):
    """The disk ran short of space while the command ran (supervise's space), and then the command and every observed
    descendant ended, as after a timeout: the host's fault, which says nothing of the work, so the run is unmeasured,
    not failed. On 2026-11-14 a gate that ran out of space hung for about 90 minutes instead (vocaro/queuekeeper#162)."""


def default_background_signals():
    """Put back the default for each of BACKGROUND_IGNORED this process ignores, so that the commands it starts do
    not inherit how it was launched: a merge-queue worker that `qk land &` started passes SIG_IGN for SIGINT to every
    gate lane, and a test that sends its helper SIGINT then fails. Only from the main thread, as signal requires;
    a handler someone installed stays."""
    if threading.current_thread() is not threading.main_thread(): return
    for number in BACKGROUND_IGNORED:
        if signal.getsignal(number) == signal.SIG_IGN: signal.signal(number, signal.SIG_DFL)


def request_stop(signum, _frame=None):
    """Record a stop for supervision to carry out. It never raises: an exception raised between
    publishing an admission and entering its context would strand the admission's entry."""
    _stops.append(signum)
    _arrivals.append((time.time(), _doing[0]))


def requested():
    """The first stop signal received while forwarding_signals is in effect, or None."""
    return _stops[0] if _stops else None


def stoppable_sleep(seconds, what):
    """Sleep for seconds, as time.sleep does, but end it by raising Interrupted as soon as a stop signal has arrived:
    request_stop only records the signal, so a plain sleep of a poll's length (cli.SPACE_POLL, cli.SCREEN_POLL) held a
    stopped lane's wait until the supervisor's SIGKILL, 10 s after its SIGTERM (vocaro/queuekeeper#532)."""
    end = time.monotonic() + max(seconds, 0)
    while True:
        if requested() is not None:
            raise Interrupted(requested(), f"while {what}")
        left = end - time.monotonic()
        if left <= 0: return
        time.sleep(min(STOP_POLL, left))


def end_by(number):
    """End this process by the signal number, once what it printed is written, so that its caller reads that signal."""
    with contextlib.suppress(OSError, ValueError):
        sys.stdout.flush()
        sys.stderr.flush()
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)
    raise SystemExit(128 + number)


@contextlib.contextmanager
def forwarding_signals():
    """Carry out SIGTERM, SIGINT and SIGHUP as a supervised stop, then end by the first one.

    Supervision forwards the signal to the command, and admission is left, before this process
    ends by the same signal. A signal the caller ignores, as nohup ignores SIGHUP, stays ignored.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}
    for number in STOP_SIGNALS:
        if signal.getsignal(number) not in (signal.SIG_IGN, None):
            previous[number] = signal.signal(number, request_stop)
    try:
        yield
    finally:
        for number, handler in previous.items(): signal.signal(number, handler)
        if _stops:
            number = _stops[0]
            _stops.clear()
            _arrivals.clear()
            end_by(number)


def released(on_start, pid, environment, go, told):
    """Run on_start for the held process, then release it through GATE; why its exec failed, or nothing."""
    try:
        try:
            on_start(pid)
            # A stop can have ended it already, which the supervision sees.
            with contextlib.suppress(BrokenPipeError), os.fdopen(os.dup(go), "wb") as gate:
                gate.write(json.dumps(environment).encode() + b"\n")
        finally:
            os.close(go)
        ready, _, _ = select.select([told], [], [], GATE_WAIT)
        return os.read(told, 4096).decode(errors="replace") if ready else ""
    finally:
        os.close(told)


def logged(log, line):
    """Print line, a stop supervise makes for time, on stderr, and in log too when it is a file of the command's own
    output, such as a lane's run.log: a log a timeout cut off then says why where it stops, on another Mac as on
    this one, where stderr goes only to the dispatch's output.log (vocaro/queuekeeper#37)."""
    print(line, file=sys.stderr, flush=True)
    if log is None or log in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__) or not hasattr(log, "fileno"): return
    # Through the descriptor the command shares, at the end of what it has written, past any buffer of this process.
    with contextlib.suppress(OSError, ValueError): os.write(log.fileno(), f"{line}\n".encode())


def clock(moment=None):
    """The wall-clock time of moment (time.time() by default), to the second with its UTC offset, as the supervise
    lines that time a stop carry it, so that a slow stop says which stage the wait was in (vocaro/queuekeeper#532)."""
    return time.strftime("%H:%M:%S%z", time.localtime(moment))


def supervise(command, *, cwd, stdout=None, timeout=None, env=None, on_stop=None, on_start=None,
              kill_after=KILL_AFTER, cancel=None, progress=None, space=None, pace=None, stop_when=None):
    """Wait for the owned root and observed descendants, including separate process groups.

    on_start(pid) runs once the root's process exists and before its command does, so the command
    finds whatever on_start records (#94); if it raises, or this process dies first, the command
    never runs.

    PID start identities prevent signaling a reused PID. An uncertain run raises so admission
    retains its orphan guard. A confirmed terminal exit keeps its status. A run that fails, is
    stopped or times out is confirmed only once a census of the process groups and sessions it was
    seen using finds nothing left in them.
    Descendants still running LINGER seconds after the root exits are reported on stderr and
    stopped, or at once when each is a tool's own program that launchd adopted, such as
    Xcode's DTServiceHub (adopted_helper); the root's status stands once they are gone, and one that survives SIGKILL is
    still awaited. A timeout bounds only the root: one that exits in time keeps its status
    through that grace. A command that cannot start raises NotStarted, which admission releases.

    A stop that forwarding_signals records calls on_stop, then goes to the root's group and to
    each observed descendant, becoming SIGKILL after kill_after seconds (KILL_AFTER unless the caller
    gives more, as a foreground run does). Once the root and every observed descendant have ended,
    the run raises Interrupted, which admission releases; any still running KILL_WAIT seconds after
    SIGKILL leave it uncertain.
    A timeout that finds the root still running is carried out the same way with SIGTERM, without
    on_stop, and the run raises TimedOut, which admission also releases. If a delayed sample first
    discovers the root's exit after the deadline, its exit status stands because poll gives no exit time.
    With a progress monitor, a confirmed quiet bound uses that same stop and cleanup,
    raising Stalled only once the owned tree ended. Missing samples never establish a stall.
    space, called every SPACE_POLL seconds while the root runs, says why the disk is too full to go on, or None;
    once it says why, the same stop and cleanup follow, and the run raises OutOfSpace.
    pace, a lane's timing baseline (lane_timing.Pace), is asked every PACE_POLL seconds while the root runs: a line it
    gives goes to the log and standard error, and once it says the lane ran past its fail threshold the same stop and
    cleanup follow, and the run raises TooSlow.
    Inside an admission this process holds, space defaults to the admission's own (resources.Admission.short_of_space).
    stop_when may return a TimedOut subclass instance describing a condition that stops the command.
    It is checked before launch and while the root runs, and raised only if no command started or cleanup confirmed.
    Any SIGKILL waits up to SETTLE_WAIT seconds more while the root or an observed descendant is
    an admission owner the guard records: a nested admission stops its own command and then
    settles its entry, which SIGKILL would strand. After the first SIGTERM or stop signal, such an
    owner's new children are left to it.
    A process that registered that it carries out its own stop (self_stopping) is signaled, but nothing below it is
    while it runs, not even by the first signal. SIGKILL waits for it until SELF_STOP_WAIT seconds after the stop
    began, and then for the ordinary grace, at most KILL_AFTER, from its end.

    The command inherits the admission lock descriptors that the token in env names and this
    process holds (held_locks), so that nested work reuses the admission.

    Inside an admission this process holds, the admission's process record gets the command before
    it starts, then its root, each process and each process group or session at the first sample
    that sees it, when each group or session is found without the command or used again, and a
    confirmed end, so that `qk admissions recover` can run this census once this process has gone.
    """
    if requested() is not None:
        raise Interrupted(requested(), "before its command started")
    if stop_when is not None and (reason := stop_when()) is not None:
        logged(stdout, f"supervise: the command did not start because {reason}")
        raise reason
    environment = dict(os.environ) if env is None else env
    descriptors = held_locks(environment)
    from queuekeeper.resources import holding
    admission, key = holding(environment), uuid.uuid4().hex
    # Bound apart from the parameter: the loop below names each process group or session `space`.
    room = partial(admission.short_of_space, cwd) if space is None and admission is not None else space

    def note(**observed):
        """Append what was seen of this command to the process record, if it runs in an admission held here."""
        if admission is not None: admission.observe({"command": key, **observed})

    # First, so that a record without this command's root says it may have started.
    note(argv=[str(part) for part in command])
    launch, passed, held_gate, go, told, tell = command, descriptors, None, None, None, None
    if on_start is not None:
        held_gate, go = os.pipe()
        told, tell = os.pipe()
        launch = [sys.executable, "-I", "-S", "-c", GATE, str(held_gate), str(tell), *command]
        passed = (*descriptors, held_gate, tell)
    try:
        child = subprocess.Popen(launch, cwd=cwd, env=environment, stdout=stdout,
            stderr=subprocess.STDOUT if stdout is not None else None, start_new_session=True,
            pass_fds=passed)
    except (OSError, ValueError) as error:
        # Popen reaps a child whose exec failed before it raises; nothing else ran.
        if on_start is not None: os.close(go); os.close(told)
        note(settled="not-started")
        raise NotStarted(f"Command did not start: {error}") from error
    finally:
        if on_start is not None: os.close(held_gate); os.close(tell)
    note(root=child.pid, spaces=[child.pid])
    if progress is not None: progress.root = child.pid
    census_timing = progress.record_census if progress is not None else (lambda _timing: None)
    # Each observed descendant's (parent, group, start) when first seen, for its identity and report.
    known, born, exited, stopping = {}, None, None, set()
    # Their starts as first seen, which every later listing is put back to, whatever zone it prints in.
    sightings = Sightings()
    if progress is not None: progress.proven = sightings.proven
    # The latest listing of the processes; None before the first.
    current, pending_listing = None, {}
    # When the first SIGTERM went to descendants that outlived the root, which starts their kill_after.
    lingered = None
    # Each descendant's command line once the root has exited, by (PID, start): read once, for adopted_helper.
    lines = {}
    # The process groups and sessions the command was seen using, for the census at its end. The
    # root's own are its PID. Never every observed PID: the PID space can wrap during a long run.
    spaces = {child.pid}
    # When the first sample found nothing of the command in each of them, by group or session.
    closed = {}
    started = time.monotonic()
    # When the timeout expired and when a stop was first seen, whether the signal reached the
    # root's group, and who else had it.
    expired, stopped, group_forwarded, forwarded = None, None, False, set()
    canceled, stalled, exhausted, spaced = False, None, None, time.monotonic()
    slow, paced = None, time.monotonic()
    stop_reason = None
    # Whether the stop's or timeout's first signal went out, and when its SIGKILL began.
    signaled, killed = False, None
    # Each process seen as an admission owner, as (PID, start), and the PIDs SIGKILL was reported waiting for.
    recognized, reported = set(), set()
    # When a process that carries out its own stop was last seen while SIGKILL waited for it, and those reported.
    eased, announced = None, set()
    # Each process the process record holds, as (PID, start).
    noted = set()

    def recognize(identities):
        """Those of these {PID: start} processes that are admission owners. One that has settled
        its guard entry is an owner until it ends."""
        recognized.update((pid, identities[pid]) for pid in owners(identities, environment))
        return {pid for pid, start in recognized if identities.get(pid) == start}

    def progress_controls(identities):
        ignored = recognize(identities)
        # Opt-in role declaration, never a name/CPU heuristic. root_active established this
        # exact child's start identity; its descendant work still supplies CPU and output.
        # No descendants means no readable work, not evidence of idleness. Serial callers
        # and primary-process computation must retain the ordinary policy.
        if progress.settings.get("primaryControl") is True:
            ignored.add(child.pid)
        return ignored

    def unowned(pids, identities):
        """These processes but the children of an admission owner among these processes. The owner
        forwards a stop to its command itself, and its other children are its own samples, which a
        signal would end: three in a row fail its supervision and strand its entry."""
        parents = {known[pid][0] for pid in pids} & identities.keys()
        found = recognize({pid: identities[pid] for pid in parents}) if parents else set()
        return {pid for pid in pids if known[pid][0] not in found}

    def left_to_stop(identities, since):
        """The processes below one that carries out its own stop, to leave to it. While one runs, SIGKILL's grace is
        held back (overdue), until SELF_STOP_WAIT seconds after since, when the stop began."""
        nonlocal eased
        stoppers = self_stoppers(identities, environment)
        if not stoppers: return stoppers, set()
        now = time.monotonic()
        if now - since < SELF_STOP_WAIT: eased = now
        if stoppers - announced:
            announced.update(stoppers)
            logged(stdout, f"supervise: PID {', '.join(map(str, sorted(stoppers)))} carries out its own stop; the "
                   f"processes below it are left to it, and SIGKILL waits for it up to {SELF_STOP_WAIT:g}s")
        below = set()
        for pid in identities:
            above, seen = known[pid][0] if pid in known else None, {pid}
            while above is not None and above not in seen:
                if above in stoppers:
                    below.add(pid)
                    break
                seen.add(above)
                above = known[above][0] if above in known else None
        return stoppers, below

    def overdue_by(since):
        """Seconds SIGKILL is past due, below 0 until it is, for a stop that began at since."""
        due = since + kill_after
        if eased is not None: due = max(due, eased + min(kill_after, KILL_AFTER))
        return time.monotonic() - due

    def held(beyond, identities):
        """Whether SIGKILL, due this many seconds ago, waits for an admission owner among these processes."""
        if beyond >= SETTLE_WAIT: return False
        found = recognize(identities)
        if found - reported:
            reported.update(found)
            print(f"supervise: admission owner(s) PID {', '.join(map(str, sorted(found)))} still running; SIGKILL "
                  f"waits up to {SETTLE_WAIT:g}s more for them to stop their commands, settle their guard entries "
                  "and end", file=sys.stderr, flush=True)
        return bool(found)

    def tree(identities):
        """These processes that still run, and what they have started, listed now."""
        try: latest = sightings.restore(timed_snapshot(census_timing))
        except (OSError, subprocess.TimeoutExpired): latest = {}
        fresh = {pid: start for pid, start in identities.items() if latest.get(pid, (None, None, None))[2] == start}
        fresh.update({pid: row[2] for pid, row in descendants(latest, fresh).items()})
        return fresh, latest

    def hurried():
        """Whether something other than a stall now ends the command."""
        return (requested() is not None or (cancel is not None and cancel.is_set()) or child.poll() is not None
                or (timeout is not None and time.monotonic() - started >= timeout))

    def paused(seconds):
        until = time.monotonic() + seconds
        while not hurried():
            if time.monotonic() >= until: return False
            time.sleep(0.05)
        return True

    registered = False
    try:
        _supervising(1)
        registered = True
        if on_start is not None:
            failure = released(on_start, child.pid, environment, go, told)
            if failure:
                note(settled="not-started")
                raise NotStarted(f"Command did not start: {failure}")
        while True:
            # Before the sample, so that a process born after it is born after this moment too: lstart
            # drops the fraction of its second.
            moment = time.time()
            _doing[0] = "listing the processes"
            current = census_unless_hurried(census_timing, lambda: requested() is not None or (cancel is not None and cancel.is_set()),
                              current, pending_listing)
            sightings.restore(current)
            row = current.get(child.pid)
            if born is None and child.returncode is None and row is not None and row[:2] == (os.getpid(), child.pid):
                born = row[2]
                sightings.note({child.pid: row})
            root_active = child.returncode is None and row == (os.getpid(), child.pid, born)
            parents = ({child.pid} if root_active else set()) | {
                pid for pid, seen in known.items() if pid in current and current[pid][2] == seen[2]}
            if root_active:
                for pid, (_parent, group, _birth) in current.items():
                    if pid not in parents and group == child.pid:
                        known[pid] = current[pid]
                        parents.add(pid)
            below = descendants(current, parents)
            parents.update(below)
            known.update(below)
            sightings.note({pid: known[pid] for pid in parents if pid in known})
            live = {pid for pid, seen in known.items() if pid in current and current[pid][2] == seen[2]}
            sampled = {space for pid in live for space in (current[pid][1], session(pid)) if space is not None}
            identities = {pid: known[pid][2] for pid in live} | ({child.pid: born} if root_active else {})
            # When each group or session was first found without the command (survivors).
            using = sampled | ({child.pid} if root_active else set())
            reopened = closed.keys() & using
            newly_closed = spaces - using - closed.keys()
            for space in reopened:
                del closed[space]
            closed.update(dict.fromkeys(newly_closed, moment))
            _doing[0] = "writing the process record"
            if admission is not None:
                # Record a renewed use in the same line as any new process that shows it.
                fresh, opened = sorted(set(identities.items()) - noted), sorted(sampled - spaces)
                closed_updates = [(space, None) for space in sorted(reopened)]
                closed_updates.extend((space, moment) for space in sorted(newly_closed))
                if fresh or opened or closed_updates:
                    note(processes=[(pid, " ".join(start.split())) for pid, start in fresh], spaces=opened,
                         closed=closed_updates)
                noted.update(fresh)
            spaces |= sampled
            _doing[0] = "checking its stop conditions"
            signum = requested()
            if signum is not None and stopped is None:
                # Before the checks below, which a stop does not wait behind once it is here (they all run only
                # while nothing has stopped the command); one that blocked while it arrived is named.
                stopped = time.monotonic()
                # First, in case SIGKILL follows before the processes are gone.
                if on_stop is not None: on_stop()
                print(f"supervise: {signal.Signals(signum).name} received; forwarding it to the command "
                      f"(PID {child.pid}) and its observed descendants, then SIGKILL after {kill_after:g}s",
                      file=sys.stderr, flush=True)
                if _stops and len(_arrivals) >= len(_stops):
                    arrived, busy = _arrivals[-len(_stops)]
                    if time.time() - arrived >= LATE_STOP:
                        print(f"supervise: the signal arrived at {clock(arrived)}, {time.time() - arrived:.1f}s before "
                              f"this was acted on, while supervise was {busy or 'between checks'}",
                              file=sys.stderr, flush=True)
            if stop_when is not None and root_active and expired is None and stopped is None and child.poll() is None:
                reason = stop_when()
                # A sample delayed past the command's own exit must not replace its verdict.
                if reason is not None and child.poll() is None:
                    expired, stop_reason = time.monotonic(), reason
                    logged(stdout, f"supervise: {reason}; sending SIGTERM to the command (PID {child.pid}) "
                           f"and its observed descendants, then SIGKILL after {kill_after:g}s")
            _doing[0] = "observing the command's progress"
            if progress is not None and root_active and expired is None and stopped is None:
                # A nested admission's polling is control work, not evidence its command progresses.
                observation = progress.last
                idle, outputs = registered_tests(identities, current, environment)
                detail = progress.observe(identities, progress_controls(identities),
                                          supervisors=supervisors(identities, environment), idle=idle, outputs=outputs)
                if progress.last is not observation: note(progress=progress.last)
                if detail and child.poll() is None:
                    # Recheck CPU/output immediately before committing to the stop. A completed
                    # command keeps its real verdict, and a new observation can invalidate the interval.
                    # Blocker inspection can take time, which the recheck does not count as a gap. Include work born
                    # since that observation, and discard exited/reused identities, rather than checking the old tree again.
                    fresh, listing = tree(identities)
                    idle, outputs = registered_tests(fresh, listing, environment)
                    detail = progress.observe(fresh, progress_controls(fresh), recheck=True,
                                              supervisors=supervisors(fresh, environment), idle=idle, outputs=outputs)
                    if detail and child.poll() is None and not progress.evidence_spent:
                        said = stall_evidence(fresh, progress, environment, hurried)
                        # Saving it took time, in which the work may have gone on: look again before the stop.
                        def look():
                            now, listed = tree(fresh)
                            idle, outputs = registered_tests(now, listed, environment)
                            return now, progress_controls(now), supervisors(now, environment), idle, outputs
                        if said and not hurried() and progress.resumed(look, paused):
                            detail = None
                            said.append("supervise: the lane made progress, or could not be observed, while the "
                                        "evidence was saved; the stall stop is called off")
                            note(progress=progress.last)
                        # Only now: a line in the log before that look would be taken for the command's output.
                        for line in said: logged(stdout, line)
                    if detail and child.poll() is None:
                        expired, stalled = time.monotonic(), detail
                        logged(stdout, f"supervise: stalled: {detail}; sending SIGTERM to the command (PID {child.pid}) "
                               f"and its observed descendants, then SIGKILL after {kill_after:g}s")
            # Before the timeout, which is the backstop past it: a sample that a loaded host stalls for longer than
            # the timeout, as ps can, still stops a run past its fail threshold as too slow (vocaro/queuekeeper#283).
            _doing[0] = "reading its timing baseline"
            if pace is not None and root_active and expired is None and stopped is None \
                    and time.monotonic() - paced >= PACE_POLL:
                paced = time.monotonic()
                said, failed = pace.observe()
                if said:
                    logged(stdout, said)
                    print(said, file=sys.stderr, flush=True)
                if failed and child.poll() is None:
                    expired, slow = time.monotonic(), failed
                    logged(stdout, f"supervise: past its timing threshold: {failed}; sending SIGTERM to the command "
                           f"(PID {child.pid}) and its observed descendants, then SIGKILL after {kill_after:g}s")
            # A delayed sample can cross the deadline after the root has already exited.
            if timeout is not None and exited is None and expired is None \
                    and time.monotonic() - started >= timeout and child.poll() is None:
                expired = time.monotonic()
                logged(stdout, f"supervise: timed out after {timeout:g}s; sending SIGTERM to the command (PID {child.pid}) "
                       f"and its observed descendants, then SIGKILL after {kill_after:g}s")
            _doing[0] = "reading the free disk space"
            if room is not None and root_active and expired is None and stopped is None \
                    and time.monotonic() - spaced >= SPACE_POLL:
                spaced = time.monotonic()
                short = room()
                if short and child.poll() is None:
                    expired, exhausted = time.monotonic(), short
                    logged(stdout, f"supervise: out of disk space: {short}; sending SIGTERM to the command (PID "
                           f"{child.pid}) and its observed descendants, then SIGKILL after {kill_after:g}s")
            if cancel is not None and exited is None and expired is None and cancel.is_set():
                # Carried out as a timeout is, and reported as the caller's cancel.
                expired, canceled = time.monotonic(), True
                # The time the caller saw its reason (Removal.seen), when it keeps one, apart from this one.
                seen = getattr(cancel, "seen", None)
                logged(stdout, f"supervise: canceled; sending SIGTERM to the command (PID {child.pid}) and its observed "
                       f"descendants, then SIGKILL after {kill_after:g}s (sent at {clock()}"
                       + (f", the reason was seen at {clock(seen)}" if seen else "") + ")")
            _doing[0] = "carrying out a stop"
            ending = min(moment for moment in (expired, stopped) if moment is not None) \
                if expired is not None or stopped is not None else None
            if ending is not None:
                # A later signal does not hasten SIGKILL: a task stop can deliver its SIGTERM twice.
                stoppers, below = left_to_stop(identities, ending)
                due = overdue_by(ending)
                if killed is None and due >= 0 and not held(due, identities):
                    killed = time.monotonic()
                    logged(stdout, f"supervise: sending SIGKILL at {clock()}, {killed - ending:.0f}s after the stop began "
                           f"(grace {kill_after:g}s)")
                kill = killed is not None
                number = signal.SIGKILL if kill else signum if signum is not None else signal.SIGTERM
                # The stop's or timeout's signal once for each process, then SIGKILL until it is gone.
                if root_active and (kill or not group_forwarded):
                    # The root's group can hold commands of a process that carries out its own stop, so then the
                    # signal goes to the root alone here and to each of the others by PID.
                    try: (os.kill if stoppers and not kill else os.killpg)(child.pid, number)
                    except (ProcessLookupError, PermissionError): pass
                    group_forwarded = True
                fresh = {pid for pid in live - below if (pid, known[pid][2]) not in forwarded}
                for pid in live if kill else unowned(fresh, identities) if signaled else fresh:
                    try: os.kill(pid, number)
                    except (ProcessLookupError, PermissionError): pass
                # Not those left to a process above them: one that outlives it is signaled then.
                forwarded.update((pid, known[pid][2]) for pid in live - below)
                signaled = True
            result = child.poll()
            cause = (f"Stopped by {signal.Signals(signum).name}" if signum is not None
                     else "Canceled" if canceled else f"Stalled: {stalled}" if stalled is not None
                     else f"Out of disk space: {exhausted}" if exhausted is not None
                     else f"Past its timing threshold: {slow}" if slow is not None
                     else str(stop_reason) if stop_reason is not None
                     else f"Timed out after {timeout:g}s" if expired is not None
                     else f"{command[0]} exited with status {result}")
            # Ended by its own timeout or quiet bound, a backstop a busy host can reach, not by a stop.
            bounded = signum is None and not canceled and (stalled is not None or expired is not None)
            if result is not None and not live:
                # Sampling cannot prove that a failed, stopped or timed-out command orphaned nothing
                # between two samples, so its groups and sessions must hold nothing. A passing
                # command has no census: a daemon it starts on purpose must not stop the host.
                left = []
                if ending is not None:
                    logged(stdout, f"supervise: the command and its observed descendants ended at {clock()}, "
                           f"{time.monotonic() - ending:.0f}s after the stop began")
                if result or ending is not None:
                    # A group or session the last sample still found the root in closed once poll found it gone.
                    final_closures = dict.fromkeys(sorted(spaces - closed.keys()), time.time())
                    if final_closures:
                        note(closed=list(final_closures.items()))
                        closed.update(final_closures)
                    left = survivors(spaces, closed)
                if left:
                    raise Unconfirmed(f"{cause}, but {len(left)} process(es) remain in process groups or "
                                       "sessions it was seen using: " + ", ".join(
                                           f"PID {pid} (group {group}, session {sid})" for pid, group, sid in left)
                                       + "; reservation retained", bounded, stop_reason)
                # Confirmed, so recovery has nothing of this command to check.
                note(settled="stopped" if signum is not None else "stalled" if stalled is not None
                     else "out-of-space" if exhausted is not None else "too-slow" if slow is not None
                     else "condition-lost" if stop_reason is not None
                     else "timed-out" if expired is not None else "exited")
                if signum is not None: raise Interrupted(signum, "after its command and observed descendants ended")
                if canceled:
                    raise Canceled(f"Owned command was canceled: {command[0]}; it and its observed descendants ended")
                if stalled is not None:
                    raise Stalled(f"Owned command stalled: {command[0]}; {stalled}; it and its observed descendants ended")
                if exhausted is not None:
                    raise OutOfSpace(f"Owned command stopped as the disk ran short of space: {command[0]}; {exhausted}; "
                                     "it and its observed descendants ended")
                if slow is not None:
                    raise TooSlow(f"Owned command ran past its timing threshold: {command[0]}; {slow}; it and its "
                                  "observed descendants ended")
                if stop_reason is not None:
                    raise stop_reason
                if expired is not None:
                    raise TimedOut(f"Owned command timed out after {timeout:g}s: {command[0]}; it and its observed "
                                   "descendants ended")
                return result
            if killed is not None and time.monotonic() - killed > KILL_WAIT:
                raise Unconfirmed(f"{cause}, but owned descendants have no confirmed terminal result; "
                                  "reservation retained", bounded, stop_reason)
            if result is not None and expired is None and stopped is None:
                if exited is None: exited = time.monotonic()
                helpers = ""
                if lingered is None:
                    unread = {pid for pid in live if (pid, known[pid][2]) not in lines}
                    if unread:
                        read = commands(unread)
                        lines.update({(pid, known[pid][2]): read.get(pid) for pid in unread})
                    # A tool's own programs left to launchd need no grace; anything else beside them keeps it.
                    named = [adopted_helper(current[pid][0], lines[(pid, known[pid][2])]) for pid in live]
                    helpers = " and ".join(sorted(set(named))) if all(named) else ""
                overdue = time.monotonic() - exited - (0 if helpers or lingered is not None else LINGER)
                if overdue >= 0:
                    # SIGTERM once for each process, then SIGKILL, which cannot be caught, until it is gone.
                    if lingered is None: lingered = time.monotonic()
                    _stoppers, below = left_to_stop(identities, lingered)
                    fresh = {pid for pid in live - below if (pid, known[pid][2]) not in stopping}
                    if stopping: fresh = unowned(fresh, identities)
                    if fresh: print(describe(fresh, known, child.pid, kill_after, helpers), file=sys.stderr, flush=True)
                    stopping.update((pid, known[pid][2]) for pid in fresh)
                    # Timed from that SIGTERM, not from LINGER: a sample a busy host delays past
                    # LINGER and kill_after together must still send SIGTERM first (#90).
                    due = overdue_by(lingered)
                    kill = due >= 0 and not held(due, identities)
                    for pid in live if kill else fresh:
                        try: os.kill(pid, signal.SIGKILL if kill else signal.SIGTERM)
                        except (ProcessLookupError, PermissionError): pass
            _doing[0] = ""
            time.sleep(0.05)
    finally:
        _doing[0] = ""
        try: stop(child)
        finally:
            if registered: _supervising(-1)


# Seconds the plugins' commands that save evidence of a stall may take together, before the stop goes on without them.
EVIDENCE_WAIT = 15


def stall_evidence(identities, monitor, environment, hurry):
    """Run what the plugins ask to run before a stall stops these {PID: start} processes, such as a stack sample of a
    hung build tool (plugins.STALL_EVIDENCE), for at most EVIDENCE_WAIT seconds and no longer than hurry() is false.
    Its files go to the run's results folder, or beside its log. Nothing here may stop or fail the stop: a command
    that cannot start is said and left out, and one still running is killed and not waited for. The lines to say of
    it are returned, none when no plugin asked for anything."""
    started, said = [], []
    try:
        from queuekeeper import plugins, progress as observations
        from queuekeeper.lane_record import RESULTS_VARIABLE
        if not plugins.STALL_EVIDENCE or hurry(): return said
        folder = Path(environment.get(RESULTS_VARIABLE) or monitor.log.parent)
        folder.mkdir(parents=True, exist_ok=True)
        named = {pid: observations.process_name(pid) for pid in identities}
        for provider in plugins.STALL_EVIDENCE:
            try:
                for command, path in provider(named, folder, monitor.log.stem):
                    said.append(f"supervise: saving evidence of the stall before the stop: {path}")
                    started.append(subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                    stderr=subprocess.DEVNULL))
            except Exception as error:
                said.append(f"supervise: evidence of the stall was not saved: {error}")
        deadline = time.monotonic() + EVIDENCE_WAIT
        while any(process.poll() is None for process in started) and time.monotonic() < deadline and not hurry():
            time.sleep(0.05)
    except Exception as error:
        said.append(f"supervise: evidence of the stall was not saved: {error}")
    finally:
        for process in started:
            if process.poll() is None:
                said.append(f"supervise: PID {process.pid}, saving evidence, is killed unfinished")
                with contextlib.suppress(OSError): process.kill()
    return said


def stop(process):
    if process.poll() is not None:
        return
    for sig, limit in [(signal.SIGINT, 10), (signal.SIGTERM, 5), (signal.SIGKILL, 5)]:
        try:
            os.killpg(process.pid, sig)
        # macOS says EPERM for a group whose only member has ended and is not yet reaped.
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=limit)
            return
        except subprocess.TimeoutExpired:
            pass
    raise RuntimeError(f"Owned process {process.pid} has no confirmed terminal result")


def waited(child, timeout, stop=None):
    """child's status once it ends, as child.wait(timeout) gives it; with stop, a callable, the wait also ends with
    TimeoutExpired as soon as stop() is true, checked every STOP_POLL seconds."""
    if stop is None: return child.wait(timeout=timeout)
    deadline = time.monotonic() + timeout
    while not stop():
        try: return child.wait(timeout=max(min(STOP_POLL, deadline - time.monotonic()), 0))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline: raise
    raise subprocess.TimeoutExpired(child.args, timeout)


# Seconds between looks for a stop while a wait sleeps (stoppable_sleep, waited, and bounded's stop), and the
# kill_after a stopped command has instead of its own when that is longer: whoever stopped the run that started it
# gives that run KILL_AFTER to end, and it reports what it left undone after its commands have ended
# (parallel.unittest_main). Not measured.
STOP_POLL = 0.2
STOPPED_KILL_AFTER = 2


def bounded(command, *, cwd=None, timeout, pass_fds=(), kill_after=KILL_AFTER, stop=None, env=None):
    """Run command in a session of its own, its output in a file, and return (status, output): status
    is None once it ran past timeout seconds, or once stop(), when given, became true, after which it was
    stopped (end_tree). For many short commands side by side, such as test processes, where supervise's
    sampling would cost too much: the processes are listed only once the timeout has expired, so a
    descendant that left the root's tree before then, as a daemon does, is not followed."""
    with tempfile.TemporaryFile("w+", errors="replace") as output:
        child = subprocess.Popen(command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
                                 start_new_session=True, pass_fds=pass_fds)
        status = _bounded_wait(child, timeout, kill_after, stop)
        output.seek(0)
        return status, output.read()


def _bounded_wait(child, timeout, kill_after, stopping):
    try:
        try:
            return waited(child, timeout, stopping)
        except subprocess.TimeoutExpired:
            grace = min(kill_after, STOPPED_KILL_AFTER) if stopping is not None and stopping() else kill_after
            end_tree(child, grace)
            return None
    except BaseException:
        stop(child)
        raise


def end_tree(child, kill_after=KILL_AFTER):
    """Stop a timed-out root, its process group and every descendant listed below it by parent in its own group
    or session, as swiftpm-testing-helper runs below `swift test` (historical issue 387): SIGTERM, then SIGKILL
    after kill_after seconds, or as soon as each has ended. The descendants are listed before the first signal,
    so that one the root's end leaves to launchd is still known, and again at each poll, so that one born
    since is found below a live one. Each is known by PID and start, and a PID that names another process
    by then is never signaled. RuntimeError when the root, or any such descendant, survives SIGKILL."""
    known, signaled, sightings = {}, set(), Sightings()

    def sweep(number):
        """List the processes, note the descendants, and send number to each one outside the root's group that has
        not had it yet (SIGKILL again each time); those still running, by PID."""
        current = sightings.restore(snapshot())
        alive = lambda: {pid for pid, start in known.items() if current.get(pid, (0, 0, None))[2] == start}
        # Unreaped, the root keeps its PID, so that the snapshot's listing under it is the root's own.
        roots = alive() | ({child.pid} if child.returncode is None else set())
        below = descendants(current, roots)
        sightings.note(below)
        known.update({pid: row[2] for pid, row in below.items()})
        outside = {pid for pid in alive() if current[pid][1] != child.pid}
        for pid in outside:
            if number == signal.SIGKILL or (pid, known[pid]) not in signaled:
                with contextlib.suppress(ProcessLookupError, PermissionError): os.kill(pid, number)
                signaled.add((pid, known[pid]))
        return outside

    # Listed first: SIGTERM can end the root and leave its other descendants to launchd.
    outside = sweep(signal.SIGTERM)
    with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + kill_after
    while time.monotonic() < deadline:
        with contextlib.suppress(subprocess.TimeoutExpired): child.wait(timeout=0.2)
        outside = sweep(signal.SIGTERM)
        if child.returncode is not None and not outside: break
    # The root may have gone on SIGTERM and left the rest of its group running.
    with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(child.pid, signal.SIGKILL)
    # The first census may be slow. Descendants get the full wait after being sent SIGKILL.
    outside = sweep(signal.SIGKILL)
    deadline = time.monotonic() + KILL_WAIT
    while outside:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed-out command {child.pid}'s descendant(s) PID "
                               f"{', '.join(map(str, sorted(outside)))} survived SIGKILL")
        time.sleep(0.05)
        outside = sweep(signal.SIGKILL)
    child.wait(timeout=KILL_WAIT)


def run(command, *, cwd, log_path, timeout=None, env=None, on_stop=None, kill_after=KILL_AFTER, cancel=None,
        stall=None, progress_path=None, space=None, pace=None, stop_when=None):
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if stall is not None:
        from .progress import Monitor
        monitor = Monitor(stall, path, progress_path)
    else:
        monitor = None
    with path.open("w") as log:
        try:
            result = supervise(command, cwd=cwd, stdout=log, timeout=timeout, env=env, on_stop=on_stop,
                               kill_after=kill_after, cancel=cancel, space=space, pace=pace,
                               **({"stop_when": stop_when} if stop_when is not None else {}),
                               **({"progress": monitor} if monitor else {}))
        except BaseException as error:
            if monitor is not None:
                monitor.finish(type(error).__name__, settled=isinstance(error, (TimedOut, Interrupted, NotStarted)))
            raise
        else:
            if monitor is not None: monitor.finish(f"exit-{result}")
            return result
