"""How wide a lane really is, and feedback to the person who declared its width (vocaro/queuekeeper#494).

A lane declares how many of a Mac's slots (up to HEAVY_SLOTS_MAX) it counts as (`width`, or `wholeHost` for all of them), and what it says is
a guess. Each passing whole run of an admitted lane is measured over its process tree: the average cores it used (the
CPU time its tree used, user and system, over the wall time of its command), the cores it used in each sample (the
CPU time used between samples, over their wall time: that of the processes running below this one and of those that
have ended and been waited for, so that one that lives and ends between two samples counts in the later one), whose
95th percentile by nearest rank is the run's peak, and the most memory the tree held at once (the sum of its
processes' physical footprint). The Mac's own busy share is read beside
them every HOST_SECONDS, so that a run that shared the Mac with other work, which starves it and so measures it low, is
kept but not counted: its others' share, the Mac's mean busy share less the lane's own, is at or over OTHERS_POINTS
points. A run under MIN_WALL seconds measures nothing. Each run is one `footprint` line in this Mac's timing history
(lane_timing), by project and lane, so that a stale mark (`qk timing stale`) sets the counted runs apart from a lane that
has changed. A record without this PEAK_METHOD was sampled from running processes alone, which read the peak
low (vocaro/queuekeeper#638): it stays in the history and suggests nothing.

From the newest RECENT counted runs since that mark, once there are FEWEST of them, the suggested width covers the highest
peak of them in cores, and never less than the average they are reported with, rounded up, and in memory the share of
this Mac's memory they held against the share of its slots the width takes. `qk run` says it in one line at its end
(PREFIX, which `qk queue result` shows among
a gate's timing lines), and `qk queue doctor` notes a lane whose declared width is well off it (notes). Nothing here
changes a lane, its admission or its width, and nothing may stop or slow a lane: a measurement that cannot be read or
written is left out."""
import contextlib
import ctypes
import math
import os
import re
import resource
import threading
import time

from . import lane_timing, processes

# Seconds between samples of the tree, and between readings of the Mac's own busy share.
SAMPLE_SECONDS, HOST_SECONDS = 1.0, 5.0
# The newest counted runs a suggestion is taken over, and the fewest that make one.
RECENT, FEWEST = 10, 5
# The percentile of a run's samples that is its peak.
PEAK = 95
# How a record's samples were taken. 2 counts the processes that ended between samples; records before it have none.
PEAK_METHOD = 2
# The shortest command, in seconds, whose use is measured.
MIN_WALL = 30
# The share of the Mac, in percentage points, that other work may use during a run before the run is left out.
OTHERS_POINTS = 15
# A declared width is well off when it is at least TOO_WIDE times what would do and at least TOO_WIDE_SLOTS more, or when
# what would do is at least TOO_NARROW times it and at least one more.
TOO_WIDE, TOO_WIDE_SLOTS, TOO_NARROW = 1.5, 2, 1.25
EVENT = "footprint"
PREFIX = "queuekeeper width: "
LINE = re.compile(r"^" + re.escape(PREFIX) + r"(.+)$", re.M)

_libs = []


def _system():
    if not _libs:
        try: _libs.append((ctypes.CDLL("/usr/lib/libproc.dylib"), ctypes.CDLL(None)))
        except OSError: _libs.append((None, None))
    return _libs[0]


def timebase():
    """Nanoseconds of CPU time in one tick of the times proc_pid_rusage reads: 1 on an Intel Mac, 125/3 on Apple silicon."""
    class Timebase(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]
    _proc, libc = _system()
    found = Timebase()
    try:
        if libc is not None and libc.mach_timebase_info(ctypes.byref(found)) == 0 and found.denom:
            return found.numer / found.denom
    except (AttributeError, OSError): pass
    return 1.0


def usage_of(pid, ticks):
    """(CPU seconds the process has used, with those of the descendants it has waited for, its physical footprint in
    bytes), or None where they cannot be read."""
    from .offload_host import Usage
    proc, _libc = _system()
    if proc is None: return None
    found = Usage()
    try:
        if proc.proc_pid_rusage(pid, 4, ctypes.byref(found)) != 0: return None
    except (AttributeError, OSError): return None
    # rusage_info_v4's user and system times, its physical footprint, and its waited-for children's user and system times.
    used = sum(found.counters[index] for index in (0, 1, 10, 11))
    return used * ticks / 1e9, found.counters[7]


def percentile(values, share):
    ordered = sorted(values)
    return ordered[max(math.ceil(share / 100 * len(ordered)) - 1, 0)]


def children_seconds():
    """The CPU seconds, user and system, of every child this process has waited for and their reaped descendants."""
    found = resource.getrusage(resource.RUSAGE_CHILDREN)
    return found.ru_utime + found.ru_stime


class Meter:
    """The footprint of the process tree this process runs while it is entered: sampled by a thread, which a failure ends
    and which changes nothing it measures. `summary` says what was seen after it exits, or None where nothing was."""
    def __init__(self, directory=None, clock=time.monotonic, sample=SAMPLE_SECONDS):
        self.directory, self.clock, self.interval = directory, clock, sample
        self.cores, self.memory, self.host, self.seconds = [], 0, [], None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name="lane width", daemon=True)
        self.began = self.ended = self.children = None

    def __enter__(self):
        self.began, self.children = self.clock(), children_seconds()
        with contextlib.suppress(Exception): self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.ended = self.clock()
        self.stopped.set()
        with contextlib.suppress(Exception): self.thread.join(timeout=10)
        self.seconds = children_seconds() - self.children
        return False

    def host_share(self):
        from . import resources
        with contextlib.suppress(Exception):
            share = resources.cpu_busy(self.directory or resources.slot_directory())[0]
            if share is not None: self.host.append(share)

    def run(self):
        try:
            ticks, used, last, host_at = timebase(), {}, self.clock(), 0.0
            waited = self.children
            while not self.stopped.wait(self.interval):
                now = self.clock()
                # This process's waited-for children first, then each parent before its children (descendants' order), so
                # that a process ending during the reading is counted in the next sample and never twice.
                ended = children_seconds()
                total, waited = ended - waited, ended
                table = processes.snapshot()
                memory, seen = 0, {}
                for pid in processes.descendants(table, {os.getpid()}):
                    read = usage_of(pid, ticks)
                    if read is None: continue
                    seen[pid] = read[0]
                    total += read[0] - used.get(pid, 0.0)
                    memory += read[1]
                # A process gone since the last reading left all its time to whoever waited for it, so what was counted
                # of it is taken off again. One still listed but not read, such as one not yet waited for, is kept until
                # it goes; one launchd has adopted is dropped, since launchd's waits are counted nowhere here.
                for pid, seconds in used.items():
                    if pid not in table: total -= seconds
                    elif pid not in seen and table[pid][0] != 1: seen[pid] = seconds
                used = seen
                if now > last: self.cores.append(max(total, 0.0) / (now - last))
                self.memory, last = max(self.memory, memory), now
                if now - host_at >= HOST_SECONDS:
                    host_at = now
                    self.host_share()
        except Exception:  # noqa: BLE001 - a measurement only: nothing it raises may touch the run
            pass

    def summary(self, cpus=None):
        """What the run showed, or None for a run too short to measure or one whose tree was never read."""
        if self.began is None or self.ended is None or self.seconds is None: return None
        wall = self.ended - self.began
        if wall < MIN_WALL or not self.cores: return None
        cpus = cpus or os.cpu_count() or 1
        average = self.seconds / wall if self.seconds > 0 else sum(self.cores) / len(self.cores)
        found = {"wallSeconds": round(wall, 1), "avgCores": round(average, 2),
                 "peakCores": round(percentile(self.cores, PEAK), 2), "maxCores": round(max(self.cores), 2),
                 "peakMemoryBytes": self.memory, "samples": len(self.cores), "cpus": cpus, "peakMethod": PEAK_METHOD}
        if self.host:
            found["hostBusyMean"] = round(sum(self.host) / len(self.host), 1)
            found["hostBusyMax"] = round(max(self.host), 1)
        return found


def counted(found):
    """(whether the run counts for a suggestion, why not): not when other work used OTHERS_POINTS points or more of the
    Mac, which starves the lane and so measures it low (the gate budget leaves out a run at its CPU limit the same way,
    budgets.py). A run with no reading of the Mac counts."""
    if "hostBusyMean" not in found: return True, None
    own = found["avgCores"] / found["cpus"] * 100
    others = found["hostBusyMean"] - own
    if others >= OTHERS_POINTS:
        return False, f"other work used about {others:.0f}% of the Mac beside it (the Mac read {found['hostBusyMean']:.0f}% busy)"
    return True, None


def declared(lane, slots):
    """What the lane declares on a Mac of `slots` slots in all (its HEAVY_SLOTS_MAX): {"kind": "whole-host" | "wide" |
    "one-slot", "slots": the slots it counts as there, "asked": its width as written, None for whole-host}."""
    from .config import lane_width
    if lane.get("wholeHost"): return {"kind": "whole-host", "slots": slots, "asked": None}
    asked = lane_width(lane)
    if asked and asked >= slots: return {"kind": "whole-host", "slots": slots, "asked": asked}
    if asked and asked > 1: return {"kind": "wide", "slots": asked, "asked": asked}
    return {"kind": "one-slot", "slots": 1, "asked": asked or 1}


def record(project, lane, found, declaration, why=None, at=None):
    """One more measured run of lane in this Mac's timing history; `why` says why it does not count."""
    count, reason = counted(found)
    return lane_timing.append({"event": EVENT, "time": round(time.time() if at is None else at, 3), "project": project,
                               "lane": lane, **found, "declared": declaration, "counted": count,
                               **({"excluded": reason or why} if not count or why else {})}), count, reason


def memory_bytes():
    with contextlib.suppress(ValueError, OSError):
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return None


def advice(project, lane, entries=None, *, slots, memory=None):
    """What the lane's recent counted runs say of its width, or None before there are FEWEST of them: {"samples", "avg",
    "peak", "width", "limit", "peakMemoryBytes"}. The peak is the highest of the runs' own 95th percentiles; the
    suggested width covers it and the reported average, which bursts can put above it, by rounding up; `limit` says
    whether the CPU or the memory sets it, where memory is the share
    of this Mac's memory the runs held against the share of its guaranteed slots the width takes."""
    entries = lane_timing.read() if entries is None else entries
    since = lane_timing.stale_since(lane_timing.stale_marks(project, entries), lane) or 0
    runs = [entry for entry in entries if entry.get("event") == EVENT and entry.get("project") == project
            and entry.get("lane") == lane and entry.get("counted") is True and entry.get("peakMethod") == PEAK_METHOD
            and lane_timing.number(entry.get("avgCores"))
            and lane_timing.number(entry.get("peakCores")) and entry.get("time", 0) >= since][-RECENT:]
    if len(runs) < FEWEST: return None
    peak = max(entry["peakCores"] for entry in runs)
    held = max((entry.get("peakMemoryBytes") or 0) for entry in runs)
    average = sum(entry["avgCores"] for entry in runs) / len(runs)
    cpu_width = max(1, math.ceil(max(peak, average) - 1e-9))
    memory = memory_bytes() if memory is None else memory
    memory_width = max(1, math.ceil(held / memory * slots)) if memory and held else 1
    width, limit = (memory_width, "memory") if memory_width > cpu_width else (cpu_width, "CPU")
    return {"samples": len(runs), "avg": average, "peak": peak,
            "width": width, "limit": limit, "peakMemoryBytes": held, "memoryWidth": memory_width, "cpuWidth": cpu_width}


def well_off(counts, said):
    """How the declared width stands against the suggested one: "wide", "narrow" or None. A width in slots; whole-host
    counts as every guaranteed slot of the Mac."""
    if counts >= said * TOO_WIDE and counts - said >= TOO_WIDE_SLOTS: return "wide"
    if said >= counts * TOO_NARROW and said - counts >= 1: return "narrow"
    return None


def words(found, declaration):
    """The one line `qk run` ends with, for advice `found` and a lane's declaration."""
    kind = declaration["kind"]
    said = ("whole-host" + (f" ({declaration['slots']} slots)" if declaration["slots"] else "") if kind == "whole-host"
            else f"{declaration['slots']}" if kind == "wide" else "1")
    shown = f"declared {said}, used {found['avg']:.1f} avg / {found['peak']:.1f} p95 over the last {found['samples']} runs"
    if found["limit"] == "memory":
        gigabytes = found["peakMemoryBytes"] / 2**30
        why = f"; memory ({gigabytes:.1f} GB at most) sets it, not the CPU, which would do with {found['cpuWidth']}"
    else: why = ""
    if declaration["kind"] == "whole-host" and found["width"] >= declaration["slots"]:
        return f"{shown}; the whole Mac is about right{why}"
    if found["width"] == declaration["slots"]:
        return f"{shown}; width {found['width']} is about right{why}"
    if kind == "whole-host" and found["width"] < declaration["slots"]:
        return f"{shown}; width {found['width']} would do, in place of wholeHost: set \"width\": {found['width']} on the lane{why}"
    return f"{shown}; width {found['width']} would do{why}"


def line(project, lane, declaration, slots):
    """`qk run`'s ending line for the lane, with its prefix, or None while it has too few counted runs to say."""
    found = advice(project, lane, slots=slots)
    return None if found is None else PREFIX + f"{lane}: " + words(found, declaration)


def found_in(text):
    """The width lines a log holds, in order, each once."""
    seen = {}
    for matched in LINE.finditer(text): seen.setdefault(matched.group(0).strip(), matched.start())
    return [each for each, _ in sorted(seen.items(), key=lambda item: item[1])]


def notes(project, lanes, slots, entries=None):
    """`qk queue doctor`'s notes: a line for each admitted lane that declares a width, or wholeHost, well off what its recent
    counted runs say, and says what would do. A lane that stays one slot is not read: a one-slot lane that used more
    than one core is a gap, but not one this reports (it declares nothing to be off)."""
    found = []
    entries = lane_timing.read() if entries is None else entries
    for name, lane in sorted(lanes.items()):
        if not isinstance(lane, dict) or lane.get("resource") == "self": continue
        declaration = declared(lane, slots)
        if declaration["kind"] == "one-slot" and not lane.get("width"): continue
        said = advice(project, name, entries, slots=slots)
        if said is None: continue
        off = well_off(declaration["slots"], said["width"])
        if off is None: continue
        found.append(f"{name}: " + words(said, declaration) + (" (it counts as more than it uses)" if off == "wide"
                                                               else " (it counts as less than it uses: a Mac can be overpacked)"))
    return found
