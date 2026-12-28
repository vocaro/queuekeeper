"""What this Mac was holding as a lane's command started and ended: the swap in use and the simulators booted.

On 2026-12-10 twelve simulators stayed booted while swap grew to 59 GiB (vocaro/queuekeeper#514). Whether to place gates by
room, and where to put the limits, needs readings from representative gates, so each admitted lane run keeps them in
its receipt (`hostReadings`, as `start` and `end`) and says them in one line at its end. Nothing here limits, places
or slows work: a reading that cannot be taken is left out.

The count of booted simulators is a platform's knowledge, so the core asks the plugins (plugins.BOOTED_SIMULATORS);
a Mac or project without one records swap alone."""
import contextlib
import os
import time

from . import host_health, isolated_execution, offload_host, plugins

PREFIX = "queuekeeper host: "


def booted():
    """The simulators booted on this Mac, summed over the plugins that count them, or None when none counted.

    Not asked in a disposable VM: `simctl` starts Apple's simulator service, which stays, so a desktop VM would then
    report that the lane left a process running and give no verdict (vocaro/queuekeeper#586)."""
    if os.environ.get(isolated_execution.GUEST): return None
    counts = []
    for count in plugins.BOOTED_SIMULATORS:
        with contextlib.suppress(Exception):
            found = count()
            if isinstance(found, int) and not isinstance(found, bool) and found >= 0: counts.append(found)
    return sum(counts) if counts else None


def take():
    """{"time", "swapUsedBytes", "swapTotalBytes", "bootedSimulators"} for this Mac now, each key left out when it cannot
    be read; None only when nothing could be."""
    found = {}
    with contextlib.suppress(Exception):
        swap = offload_host.swap_usage(offload_host.output(["sysctl", "-n", "vm.swapusage"], timeout=10))
        if swap: found.update({"swapUsedBytes": swap[0], "swapTotalBytes": swap[1]})
    count = booted()
    if count is not None: found["bootedSimulators"] = count
    if not found: return None
    return {"time": round(time.time(), 1), **found}


def words(readings):
    """One line for a run's `hostReadings` ({"start": reading, "end": reading}), or None when it holds nothing."""
    start, end = (readings or {}).get("start") or {}, (readings or {}).get("end") or {}
    parts = []
    for key, name, say in (("swapUsedBytes", "swap used", host_health.size), ("bootedSimulators", "simulators booted", str)):
        first, last = start.get(key), end.get(key)
        if first is None and last is None: continue
        parts.append(f"{name} {say(first) if first is not None else 'unread'} at start, "
                     f"{say(last) if last is not None else 'unread'} at end")
    return PREFIX + "; ".join(parts) if parts else None
