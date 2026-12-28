"""What was ready to run on this Mac when its load was highest during a lane's command.

Both farm Macs repeatedly reached a one-minute load of 600 to 1,000 while admitted work ran, and nothing recorded what
was behind it (vocaro/queuekeeper#724). While a lane's command runs, Watch looks at the load every POLL seconds and, at
LIMIT or more, counts the threads ready to run by program and by process tree. The receipt keeps the reading with the
most (`hostReadings.peak`), and one line says it. Nothing here limits, places or slows work.

The load is Mach's five-second average (HOST_LOAD_INFO), not os.getloadavg: XNU multiplies vm.loadavg in 32 bits
(compute_averunnable), so that average starts again from 0 each time it would pass 1,024. The counts come from libproc
rather than ps, whose listing can stall for minutes under such a load (#596); reading 1,600 processes took about 10 ms
at a load of 500. macOS lets a process read only its own user's others, so the threads of the
rest are missing from the counts, and the receipt says how many processes were `unread`."""
import collections
import contextlib
import ctypes
import functools
import os
import sys
import threading
import time

from . import resources

LIMIT, POLL = 200.0, 5.0
# How long the end of a run waits for a reading still being taken.
JOIN = 2.0
PROGRAMS, TREES = 8, 4
HOST_LOAD_INFO, HOST_LOAD_WORDS, LOAD_SCALE = 1, 6, 1000
PROC_ALL_PIDS, PROC_PIDTBSDINFO, PROC_PIDTASKINFO = 1, 3, 4
# Sizes of proc_bsdinfo and proc_taskinfo (sys/proc_info.h), and where the fields read here begin.
BSD_SIZE, BSD_PARENT, BSD_COMMAND, BSD_NAME, BSD_NAME_END = 136, 16, 48, 64, 96
TASK_SIZE, TASK_RUNNING = 96, 88


def load():
    """This Mac's five-second load average, or None when it cannot be read."""
    if sys.platform != "darwin": return None
    try:
        library, host = resources._mach()
        info, count = (ctypes.c_uint * HOST_LOAD_WORDS)(), ctypes.c_uint(HOST_LOAD_WORDS)
        if library.host_statistics(host, HOST_LOAD_INFO, info, ctypes.byref(count)) != 0: return None
    except (OSError, AttributeError):
        return None
    return info[0] / LOAD_SCALE


@functools.lru_cache(maxsize=None)
def _libproc():
    return ctypes.CDLL("/usr/lib/libproc.dylib")


def processes():
    """{PID: (parent, name, threads ready to run or running, None when unread)} for the processes this user may read,
    and how many it may not."""
    library = _libproc()
    capacity = library.proc_listpids(PROC_ALL_PIDS, 0, None, 0) // 4 + 256
    pids = (ctypes.c_int * capacity)()
    size = library.proc_listpids(PROC_ALL_PIDS, 0, pids, ctypes.sizeof(pids))
    found, unread = {}, 0
    def number(raw, at): return int.from_bytes(raw[at:at + 4], sys.byteorder)
    for pid in pids[:max(size, 0) // 4]:
        if pid <= 0: continue
        about, task = ctypes.create_string_buffer(BSD_SIZE), ctypes.create_string_buffer(TASK_SIZE)
        if library.proc_pidinfo(pid, PROC_PIDTBSDINFO, ctypes.c_uint64(0), about, BSD_SIZE) != BSD_SIZE:
            unread += 1
            continue
        running = None
        if library.proc_pidinfo(pid, PROC_PIDTASKINFO, ctypes.c_uint64(0), task, TASK_SIZE) == TASK_SIZE:
            running = number(task.raw, TASK_RUNNING)
        else:
            unread += 1
        raw = about.raw
        name = raw[BSD_NAME:BSD_NAME_END].split(b"\0")[0] or raw[BSD_COMMAND:BSD_NAME].split(b"\0")[0]
        found[pid] = (number(raw, BSD_PARENT), name.decode(errors="replace"), running)
    return found, unread


def tree_top(pid, listed):
    """The ancestor of pid, or pid itself, that launchd started: the last one above it that is listed."""
    seen = set()
    while pid not in seen:
        seen.add(pid)
        parent = listed[pid][0]
        if parent <= 1 or parent not in listed: break
        pid = parent
    return pid


def take(at_load, read=processes, now=time.time):
    """The reading: when, the load, the threads ready to run, the programs with the most of them ({name: [processes,
    threads]}), the process trees with the most, by the name of the process at their top ({name: [trees, processes,
    threads]}), and the processes unread."""
    listed, unread = read()
    programs, trees = collections.defaultdict(lambda: [0, 0]), collections.defaultdict(lambda: [set(), 0, 0])
    total = 0
    for pid, (_, name, running) in listed.items():
        running = running or 0
        total += running
        program, top = programs[name], tree_top(pid, listed)
        program[0] += 1
        program[1] += running
        tree = trees[listed[top][1]]
        tree[0].add(top)
        tree[1] += 1
        tree[2] += running
    def most(items, count): return sorted((item for item in items if item[1][-1]), key=lambda item: -item[1][-1])[:count]
    return {"time": round(now(), 1), "load": round(at_load, 1), "runnable": total,
            "programs": {name: counts for name, counts in most(programs.items(), PROGRAMS)},
            "trees": {name: [len(tops), count, running]
                      for name, (tops, count, running) in most(trees.items(), TREES)},
            "unread": unread}


class Watch:
    """While entered, keeps in `peak` the reading with the most threads ready to run of those taken at LIMIT or more,
    or None. A reading that fails is left out, and one that stalls is left behind."""
    def __init__(self, *, load=load, take=take, poll=POLL):
        self.load, self.take, self.poll = load, take, poll
        self.peak = None
        self.ended = threading.Event()
        self.thread = threading.Thread(target=self.watch, daemon=True, name="load-peak")

    def look(self):
        try:
            current = self.load()
            if current is None or current < LIMIT: return
            found = self.take(current)
        except Exception:  # noqa: BLE001 - a reading only: it never stops a lane
            return
        if self.peak is None or found["runnable"] > self.peak["runnable"]: self.peak = found

    def watch(self):
        while not self.ended.wait(self.poll): self.look()

    def __enter__(self):
        with contextlib.suppress(Exception): self.thread.start()
        return self

    def __exit__(self, *_):
        self.ended.set()
        with contextlib.suppress(Exception): self.thread.join(JOIN)
        return False


def words(peak):
    """The reading in one line, after the host's prefix."""
    trees = ", ".join(f"{running} under {name} ({tops} {'tree' if tops == 1 else 'trees'}, {count} "
                      f"{'process' if count == 1 else 'processes'})" for name, (tops, count, running) in peak["trees"].items())
    at = time.strftime("%H:%M:%S", time.localtime(peak["time"]))
    return (f"highest load, over 5 s: {peak['load']:g} at {at}, with {peak['runnable']} threads of this user's ready to run"
            + (f": {trees}" if trees else ""))
