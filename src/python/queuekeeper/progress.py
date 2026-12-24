"""Quiet-interval observations and the history-based default for one admitted lane."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

# A cadence, not a stopping bound. Three missed cadences invalidate the quiet interval; no
# conclusion about idleness is made across a host sleep or a delayed/unavailable observation.
INTERVAL = 1.0
DIAGNOSTIC_LIMIT = 1024
# How many of the slowest process censuses a retained receipt keeps.
CENSUS_SLOWEST = 5
# A process of Queuekeeper's that is supervising a command (processes.supervisors) polls it, which is not the command's
# progress. Its CPU counts only above this share of one core for each command it supervises, up to SUPERVISOR_CEILING:
# several times what a poll takes, and well below what work of its own takes. A poll took 0.9% of a core in the hang
# of vocaro/queuekeeper#654 and 3.9% where that was reproduced; it grows with the number of processes on the Mac.
SUPERVISOR_SHARE, SUPERVISOR_CEILING = 0.15, 0.50
# The longest window that share of a supervisor's covers when the monitor's own inspection kept it from looking: over a
# longer one, the share would add up to enough to hide work of the supervisor's own.
SUPERVISOR_WINDOW = 10 * INTERVAL
# How many processes the record of the last progress names.
PROGRESS_NAMED = 5


def policy(lane, label=None, group=None):
    """An explicit stall wins. Otherwise five released holds of this label on this Mac enable a stop.

    Use the doctor's same latest twenty holds and margin, without its fifteen-minute display floor.
    A self lane is a polling wrapper: watch its admitted work instead. No label means the caller
    has no comparable admission identity, so no default applies.
    """
    if "stall" in lane: return lane["stall"]
    if label is None or lane.get("resource") == "self": return None
    from . import offload_host
    held = offload_host.past_holds({label, group} if group is not None else {label})
    bound = offload_host.quiet_bound(None if held is None else held[label])
    # A group takes the admission, so members run only inside it may have no own holds.
    # Its whole hold also bounds every member's healthy quiet intervals conservatively.
    source = label
    if (not bound or bound["seconds"] is None) and group is not None:
        bound = offload_host.quiet_bound(None if held is None else held[group])
        source = group
    measured = bound and bound["seconds"]
    if measured is not None and measured > 0:
        return {"seconds": measured, "action": "stop",
                "reason": f"{offload_host.QUIET_MARGIN:g} times the longest of {bound['holds']} past released holds "
                          f"of {source} on this Mac "
                          f"({bound['longestSeconds']:g}s)"}
    return {"seconds": lane.get("unmovedMinutes", 15) * 60, "action": "report",
            "reason": "no measured comparable hold bound on this Mac; report only"}


def supervisor_share(supervised):
    """The part of a core that a process supervising this many commands may use without it counting as progress."""
    return min(SUPERVISOR_SHARE * max(supervised, 1), SUPERVISOR_CEILING)


def diagnostic_text(value):
    if not value: return ""
    prefix = value[:DIAGNOSTIC_LIMIT]
    if isinstance(prefix, bytes): prefix = prefix.decode(errors="replace")
    return prefix + (" [truncated]" if len(value) > DIAGNOSTIC_LIMIT else "")


def recorded(path):
    """A retained monitor observation for the lane's receipt, including after a remote run."""
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError): return None


# <sys/sysctl.h>'s kinfo_proc as KERN_PROC_PID gives it: p_starttime's seconds, p_stat and p_pid, and SZOMB.
_STARTED, _STATE, _PID, _ZOMBIE = 0, 36, 40, 5


class NativeUnavailable(Exception):
    """This Mac's kernel cannot be asked about one process as this module asks it: ps is."""


def native_libraries():
    """(libc, libproc, nanoseconds in one tick of the times proc_pid_rusage gives), or NativeUnavailable."""
    try:
        import ctypes
        from .lane_width import timebase
        libc, proc = ctypes.CDLL(None, use_errno=True), ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        libc.sysctl, proc.proc_pid_rusage
        return libc, proc, timebase()
    except (OSError, AttributeError) as error:
        raise NativeUnavailable(str(error))


def kernel_process(libc, pid):
    """(start as ps prints it, whether it is a zombie) of the process pid names now, or None when none does."""
    import ctypes
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    found = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(found))
    if libc.sysctl(mib, 4, found, ctypes.byref(size), None, 0) != 0: raise NativeUnavailable("sysctl refused")
    if size.value == 0: return None
    raw = found.raw
    if int.from_bytes(raw[_PID:_PID + 4], sys.byteorder, signed=True) != pid:
        raise NativeUnavailable("sysctl described another process")
    started = int.from_bytes(raw[_STARTED:_STARTED + 8], sys.byteorder, signed=True)
    return " ".join(time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(started)).split()), raw[_STATE] == _ZOMBIE


def cpu_seconds(nanoseconds):
    """The CPU time to the nearest hundredth of a second, as ps prints it, and read as cpu reads ps's words. ps adds
    up what only root may ask for most processes, and can print one hundredth more for the same process."""
    hundredths = (int(nanoseconds) // 1000 + 5000) // 10000
    minutes, rest = divmod(hundredths, 6000)
    return minutes * 60 + float(f"{rest // 100}.{rest % 100:02d}")


def read_process(libraries, pid):
    """One process: None when none runs as pid, else (start, seconds), with seconds None where only ps may read them,
    as for one that runs as another user. The start is read on both sides of the time, so that a PID used again
    between them is not given the other's time."""
    import ctypes, errno
    libc, proc, tick = libraries
    for _attempt in range(3):
        before = kernel_process(libc, pid)
        if before is None: return None
        start, zombie = before
        # ps gives a zombie no time, whatever the kernel still holds for it.
        if zombie: return start, 0.0
        usage = ctypes.create_string_buffer(512)  # rusage_info_v0, whose user and system times follow a 16-byte UUID
        refused = proc.proc_pid_rusage(pid, 0, usage) != 0
        error = ctypes.get_errno() if refused else 0
        after = kernel_process(libc, pid)
        if after is None: return None
        # It ended, or another took its PID, or it became a zombie meanwhile: read it again.
        if after != before: continue
        if error == errno.EPERM: return start, None
        if refused: raise NativeUnavailable(f"proc_pid_rusage: errno {error}")
        ticks = sum(int.from_bytes(usage.raw[at:at + 8], sys.byteorder) for at in (16, 24))
        return start, cpu_seconds(ticks * tick)
    raise NativeUnavailable("the process changed at every reading")


class NativeRead:
    """One reading of some processes, on a thread of its own: a kernel call cannot be given a time limit, and one can
    wait for as long as its process is starting another program, so the supervisor waits for the thread instead."""
    def __init__(self, pids):
        self.pids, self.pid, self.found, self.error = pids, None, {}, None
        self.done = threading.Event()

    def run(self):
        try:
            libraries = native_libraries()
            for pid in self.pids:
                self.pid = pid
                self.found[pid] = read_process(libraries, pid)
        except BaseException as error:
            self.error = error
        finally:
            self.done.set()


# The readings that outlived their wait and have not returned, and the lock over them.
_stuck, _stuck_lock = [], threading.Lock()


def native_readings(pids, timeout):
    """{PID: read_process's answer} from the kernel, or None where it cannot be asked and ps is to be. Raises
    TimeoutExpired once timeout has passed, without waiting for the call, and at once for a PID whose earlier reading
    has not returned yet, so that one process leaves at most one thread behind."""
    from .processes import kernel_locale
    # The starts that identify processes are in ps's words for the C locale only.
    if not kernel_locale(): return None
    with _stuck_lock:
        _stuck[:] = [job for job in _stuck if not job.done.is_set()]
        if any(job.pid in pids for job in _stuck): raise subprocess.TimeoutExpired("proc_pid_rusage", timeout)
    job = NativeRead(pids)
    try: threading.Thread(target=job.run, daemon=True, name="stall cpu").start()
    except RuntimeError: return None
    if not job.done.wait(timeout):
        with _stuck_lock: _stuck.append(job)
        raise subprocess.TimeoutExpired("proc_pid_rusage", timeout)
    return None if job.error is not None else job.found


def cpu(identities, *, unavailable=None, gone=None, proven=None):
    """Cumulative CPU readings for these exact PID/start identities; None if none is readable.

    On macOS each is asked of the kernel by itself (native_readings), which reads no table of every process, and ps is
    asked about one it refuses. Elsewhere, and where the kernel cannot be asked, one ps lists them all.

    A process that exited, or whose PID was reused, between the census that named it and this
    query is not evidence about the others: the tree of a gate churns short-lived children, and
    requiring every identity dropped most samples as unobservable. Its readings are omitted
    and `gone` is told which PIDs went. proven(pid, start), where given, says that the process at pid is the one whose
    start read as start, though it prints otherwise now, as after a change of time zone: its reading then carries the
    start asked for. The caller sees the changed set of readings as progress,
    never as quiet; when no identity at all can be read the sample stays unavailable. A process that runs and cannot be
    read in time leaves the whole sample unavailable: left out, its work would go unseen.
    """
    began = time.monotonic()

    def failed(reason, **evidence):
        if unavailable is not None:
            unavailable(reason, {"elapsedSeconds": time.monotonic() - began,
                                 "requested": [{"pid": pid, "start": start} for pid, start in sorted(identities.items())],
                                 **evidence})
        return None

    if not identities: return failed("no-identities")
    found, reused = {}, {}
    native = None
    if sys.platform == "darwin":
        try: native = native_readings(sorted(identities), INTERVAL)
        except subprocess.TimeoutExpired: return failed("process-read-timeout")
    if native is None:
        failure = listed_cpu(identities, sorted(identities), found, reused, INTERVAL, ("stall-cpu",), proven)
        if failure: return failed(failure[0], **failure[1])
    else:
        refused = []
        for pid, answer in native.items():
            if answer is None: continue
            start, seconds = answer
            if start != identities[pid] and not (proven is not None and proven(pid, identities[pid])):
                reused[pid] = diagnostic_text(start)
                continue
            start = identities[pid]
            if seconds is None: refused.append(pid)
            else: found[pid] = (start, seconds)
        # One ps for each, which asks the kernel for that process alone, all within the sample's one interval. A stuck
        # one is kept by its PID, so that it holds up no sample without that process.
        for pid in refused:
            left = began + INTERVAL - time.monotonic()
            if left <= 0: return failed("process-list-timeout")
            failure = listed_cpu(identities, [pid], found, reused, left, ("stall-cpu", pid), proven)
            # ps lists no such process: it ended after the kernel was asked.
            if failure and failure[0] != "missing-identity": return failed(failure[0], **failure[1])
    missing = sorted(identities.keys() - found.keys())
    if not found:
        if reused:
            pid = min(reused)
            return failed("changed-identity", pid=pid, observedStart=reused[pid], missingPids=missing)
        return failed("missing-identity", missingPids=missing)
    if missing and gone is not None: gone(missing, sorted(reused))
    return found


def listed_cpu(identities, pids, found, reused, timeout, reap_key, proven=None):
    """Read these PIDs of identities with one ps, adding to found {PID: (start, seconds)} and to reused {PID: the
    start seen instead}. Returns None, or (reason, evidence) when the listing answers nothing."""
    from . import offload_host
    try:
        listed = offload_host.listing_output(["ps", "-o", "pid=,lstart=,time=", "-p", ",".join(map(str, pids))],
                                            timeout, result=True, reap_key=reap_key)
    except subprocess.TimeoutExpired as error:
        return "process-list-timeout", {"stdout": diagnostic_text(error.stdout), "stderr": diagnostic_text(error.stderr)}
    except OSError as error:
        return "process-list-failed", {"error": diagnostic_text(str(error))}
    except ValueError as error:
        return "malformed-output", {"error": diagnostic_text(str(error))}
    if listed.returncode:
        # On macOS a valid selection with no live PIDs exits 1 without output on either stream.
        reason = ("missing-identity" if listed.returncode == 1 and not listed.stdout and not listed.stderr
                  else "process-list-failed")
        evidence = {"returncode": listed.returncode, "stdout": diagnostic_text(listed.stdout),
                    "stderr": diagnostic_text(listed.stderr)}
        if reason == "missing-identity": evidence["missingPids"] = sorted(identities.keys() - found.keys())
        return reason, evidence
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 7: return "malformed-output", {"row": diagnostic_text(line)}
        try:
            pid = int(parts[0])
            start = " ".join(parts[1:6])
            if pid not in pids: return "malformed-output", {"row": diagnostic_text(line)}
            if identities[pid] != start:
                if proven is None or not proven(pid, identities[pid]):
                    reused[pid] = diagnostic_text(start)
                    continue
                start = identities[pid]
            # ps uses MM:SS.hh, HH:MM:SS, and optionally a leading day count.
            days, separator, clock = parts[6].partition("-")
            seconds = 0
            for component in (clock if separator else parts[6]).split(":"):
                seconds = seconds * 60 + float(component)
            if separator: seconds += float(days) * 86400
            found[pid] = (start, seconds)
        except ValueError:
            return "malformed-output", {"row": diagnostic_text(line)}
    return None


def process_name(pid):
    """The name of pid's program as the kernel holds it, without starting a process, or None where it cannot be read."""
    if sys.platform != "darwin": return None
    try:
        import ctypes
        found = ctypes.create_string_buffer(256)
        length = ctypes.CDLL(None).proc_name(pid, found, len(found))
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return None
    return found.value.decode(errors="replace") if length > 0 else None


class Quiet:
    """Consecutive, observable quiet samples. A new process or changed output counts as progress."""
    def __init__(self):
        self.previous, self.since, self.wall, self.monotonic = None, None, None, None
        self.gap = False

    def sample(self, now, wall, state, *, inspected=False):
        """inspected says that the time since the last sample went on the monitor's own inspection of it, so that its
        length alone is no gap. A clock that went backwards is one still, as is a host that slept, which moves the wall
        clock on without the monotonic one."""
        if self.wall is None: self.gap = False
        elif wall < self.wall or now < self.monotonic: self.gap = True
        elif inspected: self.gap = abs((wall - self.wall) - (now - self.monotonic)) > 3 * INTERVAL
        else: self.gap = wall - self.wall > 3 * INTERVAL or now - self.monotonic > 3 * INTERVAL
        if state is None or self.gap:
            self.previous, self.since = None, None
        elif state != self.previous:
            self.previous, self.since = state, now
        self.wall, self.monotonic = wall, now
        return None if self.since is None else now - self.since


class Monitor:
    def __init__(self, settings, log, status):
        self.settings, self.log = settings, Path(log)
        self.status = Path(status) if status is not None else self.log.with_suffix(".progress.json")
        self.quiet, self.next, self.warned, self.last = Quiet(), 0, False, None
        self.run = f"{os.getpid()}-{time.time_ns()}"
        # cpu's proven, which the supervision sets (processes.Sightings).
        self.proven = None
        self.began = time.time()
        self.maximum, self.samples, self.unobservable = 0, 0, 0
        self.sampling_gaps = 0
        self.cpu_query_timing = {"samples": 0, "totalSeconds": 0.0, "maximumSeconds": 0.0}
        self.cpu_unavailable_samples, self.last_cpu_unavailable = {}, None
        self.cpu_gone = {"samples": 0, "identities": 0, "reused": 0, "last": None}
        self.census_timing = {"samples": 0, "failedSamples": 0, "slowSamples": 0, "totalWallSeconds": 0.0,
                              "maximumWallSeconds": 0.0, "totalThreadCpuSeconds": 0.0, "paths": {}, "slowest": []}
        self.log_unavailable_samples, self.last_log_unavailable = {}, None
        self.publication_failures, self.last_publication_failure = 0, None
        self.live_mirror_failures, self.last_live_mirror_failure = 0, None
        self.publication_failed = False
        from . import lane_progress
        self.live_paths = lane_progress.destinations(self.run, self.status)
        self.reporter_start = lane_progress.start(os.getpid()) if self.live_paths else None
        self.observed_seconds, self.maximum_gap, self.observed_previous = 0, 0, None
        self.previously_observable = False
        self.observed_wall = None
        self.root, self.wait = None, None
        # The state whose blockers were inspected last and what was found, so that a lane that has not changed since
        # is not inspected again; and whether the last observation asked for a stop, which the next one rechecks.
        self.inspection, self.reached = None, False
        # The paused reading of quiet (stall_shadow), which is recorded and never acted on. A fault in it ends it,
        # leaving only what it was, and nothing else.
        self.shadow, self.shadow_error = None, None
        self.shadowed(lambda _shadow: self.start_shadow())
        # Each supervisor's CPU reading that last counted, and the reading and time its next use is measured from.
        self.supervising = {}
        self.names, self.last_progress = {}, None
        # The processes the last observation left out as idle whether or not their tests run (processes.reporting).
        self.idle = set()
        # Set once a stop was called off with nothing but CPU, or nothing readable, to show for it: what saved
        # the evidence may have caused it, so no more is saved and the next bound stops the command.
        self.evidence_spent = False

    def start_shadow(self):
        from .stall_shadow import Paused
        self.shadow = Paused(self.settings["seconds"], self.began, supervisor_share)

    def shadowed(self, step):
        """step(the paused reading), unless it has failed: nothing it raises reaches the lane."""
        if self.shadow_error is not None: return
        try: step(self.shadow)
        except Exception as error:
            self.shadow, self.shadow_error = None, diagnostic_text(f"{type(error).__name__}: {error}")

    def shadow_record(self):
        found = []
        def take(shadow):
            record = shadow.record()
            json.dumps(record)  # one that cannot be written must not take the receipt with it
            found.append(record)
        self.shadowed(take)
        return found[0] if found else {"error": self.shadow_error}

    def counted(self, readings, supervisors, now, longest=None):
        """readings, with each supervisor's CPU held at the value that last counted: it moves only once the process
        has used more than its polling takes (SUPERVISOR_SHARE) over at least one INTERVAL, and at most longest seconds."""
        result = dict(readings)
        for pid, supervised in supervisors.items():
            if pid not in readings: continue
            start, seconds = readings[pid]
            held = self.supervising.get(pid)
            if held is None or held[0] != start:
                held = (start, seconds, seconds, now)
            _start, counted, from_seconds, since = held
            share = supervisor_share(supervised)
            # A window never shorter than one interval, so that the recheck just before a stop, moments after the
            # last sample, does not count one tick of ps's reading as work.
            window = max(now - since, INTERVAL)
            if longest is not None: window = min(window, longest)
            if seconds - from_seconds > share * window:
                counted, from_seconds, since = seconds, seconds, now
            elif now - since >= INTERVAL:
                from_seconds, since = seconds, now
            self.supervising[pid] = (start, counted, from_seconds, since)
            result[pid] = (start, counted)
        return result

    def name(self, pid, start):
        """pid's program name, read once for each process, so that one that has ended is still named."""
        if (pid, start) not in self.names: self.names[(pid, start)] = process_name(pid)
        return self.names[(pid, start)]

    def record_progress(self, previous, state, wall, idle=()):
        """Keep what moved between two samples that could be compared: the log or a file tests report to, and each
        process that used CPU, began or ended. One of idle, whose CPU is not counted, is not named; a file that tests
        stopped reporting to is, as ended."""
        (before, (log_before, reports_before)), (after, (log_after, reports_after)) = previous, state
        moved = []
        for pid in sorted(before.keys() | after.keys()):
            old, new = before.get(pid), after.get(pid)
            if old == new or pid in idle: continue
            start = (new or old)[0]
            change = "ended" if new is None else "new" if old is None or old[0] != new[0] else "cpu"
            moved.append({"pid": pid, "start": start, "name": self.name(pid, start), "change": change})
        reports_before, reports_after = dict(reports_before), dict(reports_after)
        written = sorted(path for path, stat in reports_after.items()
                         if path not in reports_before or reports_before[path] != stat)
        log = str(self.log) if log_before != log_after else written[0] if written else None
        ended = sorted(reports_before.keys() - reports_after.keys())
        self.last_progress = {"observedAt": wall, "log": log, "processes": moved[:PROGRESS_NAMED],
                              "processCount": len(moved), **({"testsEnded": ended} if ended else {})}

    def output(self, wall, reports=()):
        """What tells one state of the log, and of the files of reports that tests report to, from another, or None
        when the log cannot be read."""
        found = []
        for path in reports:
            try: stat = os.stat(path)
            except OSError: found.append((path, None))
            else: found.append((path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)))
        try:
            stat = self.log.stat()
        except OSError as error:
            reason = "missing-log" if isinstance(error, FileNotFoundError) else "log-stat-failed"
            self.log_unavailable_samples[reason] = self.log_unavailable_samples.get(reason, 0) + 1
            self.last_log_unavailable = {"reason": reason, "observedAt": wall, "error": diagnostic_text(str(error))}
            return None
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns), tuple(found)

    def resumed(self, look, pause):
        """Whether the stop that the last observation asked for is to be called off, after time was spent saving
        evidence. look() gives the lane's processes now, as (identities, excluded, supervisors, idle, outputs), the
        last two as observe takes them and optional. pause(seconds) waits
        and is true when something else now ends the run, which leaves the stop as it was.

        The log, and which processes there are, are compared with that last observation. CPU is compared only between
        two readings pause(INTERVAL) apart, both taken after what saved the evidence has ended: `sample` can cost its
        target CPU. A stop called off starts a new quiet interval. So does one that cannot be checked, since an
        observation that cannot be made stops nothing."""
        before, output_before = self.quiet.previous

        def read():
            identities, excluded, supervisors, *testing = look()
            idle, outputs = testing or (set(), ())
            return cpu({pid: " ".join(start.split()) for pid, start in identities.items()
                        if pid not in excluded and pid not in idle},
                       unavailable=self.record_cpu_unavailable, gone=self.record_cpu_gone,
                       proven=self.proven), supervisors, idle, outputs

        baseline = read()[0]
        began = time.monotonic()
        if pause(INTERVAL): return False
        later, supervisors, idle, outputs = read()
        elapsed = max(time.monotonic() - began, INTERVAL)
        wall = time.time()
        output = self.output(wall, outputs)
        observed = baseline is not None and later is not None and output is not None
        if observed:
            # What has become idle since is not among the processes that may be seen to move.
            reference = {pid: reading for pid, reading in before.items() if pid not in idle}
            current = dict(later)
            for pid, (start, seconds) in baseline.items():
                if pid in reference and reference[pid][0] == start: reference[pid] = (start, seconds)
            for pid, supervised in supervisors.items():
                if pid not in current or pid not in reference or current[pid][0] != reference[pid][0]: continue
                share = supervisor_share(supervised)
                if current[pid][1] - reference[pid][1] <= share * elapsed: current[pid] = reference[pid]
            if (current, output) == (reference, output_before): return False
            self.record_progress((reference, output_before), (current, output), wall, self.idle | set(idle))
            self.shadowed(lambda shadow: shadow.progressed(wall))
        started = lambda readings: {(pid, start) for pid, (start, _seconds) in readings.items()}
        if not observed or (output == output_before and started(later) == started(before)):
            self.evidence_spent = True
        self.quiet, self.supervising, self.next = Quiet(), {}, 0
        self.shadowed(lambda shadow: shadow.restart())
        self.previously_observable, self.warned, self.wait = False, False, None
        self.last.update(observedAt=wall, state="observing" if observed else "unobservable",
                         quietSeconds=0 if observed else None, lastProgressAt=wall if observed else None,
                         **({"lastProgress": self.last_progress} if observed else {}))
        self.publish()
        return True

    def observe(self, identities, excluded=(), force=False, supervisors=None, idle=(), outputs=(), recheck=False):
        """Sample the processes of identities but those excluded, and the log. supervisors, {PID: how many commands
        it supervises}, names those whose polling does not count (counted). idle names those whose CPU does not count
        while the tests that report to the files of outputs run (processes.registered_tests).

        recheck is the look just before a stop. When it follows the observation that reached the bound, the time between
        them went on inspecting that observation (waiting_on here, and the caller's own census), so that time is no
        gap: the stop stands if nothing differs, and is called off as at any other observation if something does, or
        cannot be read, or the host slept or a clock went backwards."""
        now, wall = time.monotonic(), time.time()
        if not force and not recheck and now < self.next: return None
        inspected, self.reached = recheck and self.reached, False
        self.next = now + INTERVAL
        work = {pid: " ".join(start.split()) for pid, start in identities.items()
                if pid not in excluded and pid not in idle}
        either_idle, self.idle = self.idle | set(idle), set(idle)
        query_began = time.monotonic()
        readings = cpu(work, unavailable=self.record_cpu_unavailable, gone=self.record_cpu_gone, proven=self.proven)
        supervisors = supervisors or {}
        measured = readings
        if readings is not None:
            for pid, (start, _seconds) in readings.items(): self.name(pid, start)
            readings = self.counted(readings, supervisors, now, SUPERVISOR_WINDOW if inspected else None)
            elapsed = max(0.0, time.monotonic() - query_began)
            self.cpu_query_timing["samples"] += 1
            self.cpu_query_timing["totalSeconds"] += elapsed
            self.cpu_query_timing["maximumSeconds"] = max(self.cpu_query_timing["maximumSeconds"], elapsed)
        output = self.output(wall, outputs)
        state = (readings, output) if readings is not None and output is not None else None
        previous = self.quiet.previous
        quiet = self.quiet.sample(now, wall, state, inspected=inspected)
        if previous is not None and state is not None and not self.quiet.gap and state != previous:
            self.record_progress(previous, state, wall, either_idle)
        if self.quiet.gap:
            self.sampling_gaps += 1
        self.shadowed(lambda shadow: shadow.sample(now, wall, state, measured, supervisors, quiet))
        added_coverage = 0
        if self.observed_previous is not None:
            gap = now - self.observed_previous
            self.maximum_gap = max(self.maximum_gap, gap, wall - self.observed_wall)
            if self.previously_observable and quiet is not None and 0 <= gap <= 3 * INTERVAL:
                added_coverage = gap
                self.observed_seconds += gap
        self.observed_previous, self.observed_wall = now, wall
        self.previously_observable = quiet is not None
        self.samples += 1
        if quiet is None: self.unobservable += 1
        else: self.maximum = max(self.maximum, quiet)
        threshold = self.settings["seconds"]
        stalled = quiet is not None and quiet >= threshold
        if not stalled: self.wait = None
        elif self.wait is None and self.root is not None:
            if self.inspection is None or self.inspection[0] != self.quiet.previous:
                from .progress_wait import waiting_on
                self.inspection = (self.quiet.previous, waiting_on(identities, self.root))
            self.wait = self.inspection[1]
        self.last = {"run": self.run, "host": socket.gethostname(), "phase": "running", "observedAt": wall,
                     "startedAt": self.began,
                     "quietSeconds": quiet, "thresholdSeconds": threshold, "action": self.settings.get("action", "report"),
                     "state": "quiet" if stalled else "observing" if quiet is not None else "unobservable",
                     "maximumQuietSeconds": self.maximum, "samples": self.samples,
                     "unobservableSamples": self.unobservable, "reason": self.settings.get("reason"),
                     "lastProgressAt": None if quiet is None else wall - quiet,
                     "processes": [{"pid": pid, "start": start,
                                    **({"supervising": supervisors[pid]} if pid in supervisors else {})}
                                   for pid, start in sorted(work.items())],
                     **({"lastProgress": self.last_progress} if self.last_progress is not None else {}),
                     **({"testReports": list(outputs), "idleProcesses": sorted(self.idle)} if outputs else {}),
                     "wait": self.wait or "unknown", "reporter": os.getpid(), "reporterStart": self.reporter_start,
                     "lane": self.log.stem if self.log.name != "run.log" else self.log.parent.name,
                     "observedSeconds": self.observed_seconds, "maximumObservationGapSeconds": self.maximum_gap}
        if not self.publish():
            # An optional observer must never turn its own I/O failure into a stop, or
            # preserve a quiet interval that it could not record for review.
            self.quiet.sample(now, wall, None)
            self.shadowed(lambda shadow: shadow.restart())
            self.previously_observable = False
            self.observed_seconds -= added_coverage
            self.last["observedSeconds"] = self.observed_seconds
            if quiet is not None: self.unobservable += 1
            self.last.update(state="unobservable", quietSeconds=None, lastProgressAt=None,
                             unobservableSamples=self.unobservable)
            self.publish_live()
            self.warned = False
            return None
        if not stalled:
            self.warned = False
            return None
        reports = (f"no test reported to {', '.join(outputs)}, and the CPU of PIDs "
                   f"{', '.join(map(str, sorted(self.idle))) or 'none'} is not counted while tests run; ") if outputs else ""
        detail = (f"no observed CPU or log progress for {quiet:.1f}s (bound {threshold:g}s; {reports}"
                  f"{self.settings.get('reason') or 'project stall setting'}); "
                  f"host {self.last['host']}; owned work PIDs {', '.join(map(str, sorted(work)))}; wait {self.last['wait']}; "
                  f"observations: {self.status}")
        if not self.warned:
            import sys
            print(f"supervise: quiet lane: {detail}; action {self.last['action']}", file=sys.stderr, flush=True)
            self.warned = True
        self.reached = self.last["action"] == "stop"
        return detail if self.reached else None

    def record_cpu_gone(self, missing, reused):
        """Identities that left the tree before the query: bounded counts, not a reason to drop the sample."""
        self.cpu_gone["samples"] += 1
        self.cpu_gone["identities"] += len(missing)
        self.cpu_gone["reused"] += len(reused)
        self.cpu_gone["last"] = {"observedAt": time.time(), "missingPids": missing[:16], "reusedPids": reused[:16]}

    def record_census(self, timing):
        """One process census (processes.timed_snapshot) by the path that ran: a count, totals, the maximum, and
        the slowest few with the wall seconds, this thread's CPU seconds and the underlying call's. A census
        slower than one interval is a slow sample. No PID is kept, as with the other counters."""
        census = self.census_timing
        wall = timing["wallSeconds"]
        census["samples"] += 1
        census["failedSamples"] += bool(timing.get("failed"))
        census["slowSamples"] += wall > INTERVAL
        census["totalWallSeconds"] += wall
        census["maximumWallSeconds"] = max(census["maximumWallSeconds"], wall)
        census["totalThreadCpuSeconds"] += timing["threadCpuSeconds"]
        path = timing.get("path", "unknown")
        by_path = census["paths"].setdefault(path, {"samples": 0, "totalWallSeconds": 0.0, "maximumWallSeconds": 0.0})
        by_path["samples"] += 1
        by_path["totalWallSeconds"] += wall
        by_path["maximumWallSeconds"] = max(by_path["maximumWallSeconds"], wall)
        slowest = census["slowest"]
        if len(slowest) < CENSUS_SLOWEST or wall > slowest[-1]["wallSeconds"]:
            slowest.append({"observedAt": time.time(), **{key: value for key, value in timing.items()
                                                          if isinstance(value, (bool, int, float, str))}})
            slowest.sort(key=lambda row: -row["wallSeconds"])
            del slowest[CENSUS_SLOWEST:]

    def record_cpu_unavailable(self, reason, evidence):
        self.cpu_unavailable_samples[reason] = self.cpu_unavailable_samples.get(reason, 0) + 1
        self.last_cpu_unavailable = {"reason": reason, "observedAt": time.time(), **evidence}

    def record_live_mirror_failure(self, error):
        self.live_mirror_failures += 1
        self.last_live_mirror_failure = {"observedAt": time.time(), "error": diagnostic_text(str(error))}

    def publish_live(self):
        if self.live_paths:
            from . import lane_progress
            unavailable = self.record_live_mirror_failure if self.last["phase"] == "running" else None
            lane_progress.publish(self.last, self.live_paths, unavailable=unavailable)

    def write(self):
        self.status.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.status.with_name(self.status.name + ".tmp-" + self.run)
        try:
            retained = {**self.last, "samplingGapSamples": self.sampling_gaps,
                        "cpuQueryTiming": self.cpu_query_timing,
                        "censusTiming": self.census_timing,
                        "cpuUnavailableSamples": self.cpu_unavailable_samples,
                        "cpuGoneIdentities": self.cpu_gone,
                        "logUnavailableSamples": self.log_unavailable_samples,
                        "publicationFailures": self.publication_failures,
                        "liveMirrorFailures": self.live_mirror_failures,
                        "pausedQuiet": self.shadow_record()}
            if self.last_cpu_unavailable is not None: retained["lastCpuUnavailable"] = self.last_cpu_unavailable
            if self.last_log_unavailable is not None: retained["lastLogUnavailable"] = self.last_log_unavailable
            if self.last_publication_failure is not None: retained["lastPublicationFailure"] = self.last_publication_failure
            if self.last_live_mirror_failure is not None: retained["lastLiveMirrorFailure"] = self.last_live_mirror_failure
            temporary.write_text(json.dumps(retained, indent=2) + "\n")
            temporary.replace(self.status)
        except OSError:
            try: temporary.unlink()
            except OSError: pass
            raise

    def publish(self):
        try:
            self.write()
        except OSError as error:
            self.publication_failures += 1
            self.last_publication_failure = {"observedAt": time.time(), "error": diagnostic_text(str(error))}
            if not self.publication_failed:
                import sys
                print("supervise: progress observations unavailable: could not write the retained receipt; "
                      "no stall stop requested",
                      file=sys.stderr, flush=True)
            self.publication_failed = True
            return False
        self.publication_failed = False
        self.publish_live()
        return True

    def finish(self, state, settled=True):
        if self.last is not None:
            self.last.update(phase="ended" if settled else "uncertain", state=state, finishedAt=time.time())
            self.publish()
            self.publish_live()
