"""A lane's "display": true, which keeps a Mac's display awake for the lane's run.

A lane that says it waits for what the display's refresh times, such as a scroll view's animation. Its command
runs under a one-second caffeinate -u, which wakes a sleeping display, behind a lock too, and then caffeinate -d,
which keeps an awake one on but wakes none, and no other assertion. It unlocks nothing: a lane whose tests need an unlocked screen says "unlockedScreen" too."""
import contextlib
import ctypes
import ctypes.util
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from queuekeeper import offload_host, plugins, processes
from queuekeeper.config import unadmitted

KEY = "display"
# Seconds between readings of the display's power while the lane runs, between tries to wake a display that is off, and
# the time one off stretch may last before the lane is stopped, as it can then only end unmeasured (vocaro/queuekeeper#551).
POLL, WAKE_EVERY, GIVE_UP = 10, 20, 120
# "asleep" or "awake", to read in place of CoreGraphics, for tests, which never put a real display to sleep.
RECORDING = "QUEUEKEEPER_DISPLAY_POWER_RECORDING"
AWAKE = ["sh", "-c", 'caffeinate -u -t 1; exec caffeinate -d -- "$@"', "sh"]


class Display(plugins.LaneKey):
    # Such a lane's result depends on the screen, which is read on the Mac that runs it.
    reads_screen = True

    def check(self, name, lane):
        if type(lane[KEY]) is not bool:
            raise ValueError(f"{name}.{KEY} must be true or false")
        if lane[KEY] and unadmitted(lane):
            raise ValueError(f"{name}.{KEY} needs an admitted lane: only an admitted test run holds the display's "
                             "assertions, and a self lane is not admitted")

    def command(self, lane, command):
        """command under AWAKE when the lane says "display": true, where the receipt's command shows the
        assertions. caffeinate -d execs the command in its own process and holds the assertion from a child of
        it, which ends when the command does, so the command keeps the run's PID and status and the assertion
        ends with it, however it ends (this Mac, macOS 27.0.1, 2026-10-28)."""
        return [*AWAKE, *command] if lane.get(KEY) else command

    def watch(self, lane, receipt):
        """A Watch on the display's power for the lane's run."""
        return Watch()


def asleep():
    """CoreGraphics' CGDisplayIsAsleep for the main display, through ctypes: True or False. Raises OSError, AttributeError
    or ValueError when CoreGraphics cannot be loaded or called."""
    path = ctypes.util.find_library("CoreGraphics")
    if not path: raise OSError("CoreGraphics cannot be found")
    graphics = ctypes.cdll.LoadLibrary(path)
    graphics.CGMainDisplayID.restype = ctypes.c_uint32
    graphics.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
    graphics.CGDisplayIsAsleep.restype = ctypes.c_bool
    return bool(graphics.CGDisplayIsAsleep(graphics.CGMainDisplayID()))


def power(read=None, console=None):
    """Whether this Mac's main display is on now: {"state": "on" | "off" | "unknown"}, with a reason when unknown.
    read gives True when the display is asleep (asleep() by default). Any failure to load or call CoreGraphics is
    unknown, which lets the lane go on. So is an asleep reading while no one is logged in at the console (console,
    offload_host.console_user by default, gives root or None): CoreGraphics then reads asleep for a display that
    powerd and WindowServer hold on, and no wake request changes it (build-host, 2026-12-18 08:34, which stopped a
    gate's suite as off for 198 s; vocaro/queuekeeper#551). The environment's RECORDING, "asleep" or "awake", is read
    in place of CoreGraphics, for tests, which never put a real display to sleep."""
    recorded = os.environ.get(RECORDING)
    if recorded:
        if recorded not in ("asleep", "awake"):
            return {"state": "unknown", "reason": f"{RECORDING} must be asleep or awake"}
        return {"state": "off" if recorded == "asleep" else "on"}
    try:
        if not (read or asleep)(): return {"state": "on"}
    except (OSError, AttributeError, ValueError, TypeError) as error:
        return {"state": "unknown", "reason": f"the display's power could not be read: {error}"}
    user = (console or offload_host.console_user)()
    if user in (None, "root"):
        return {"state": "unknown", "reason": "CoreGraphics reads the display asleep while no one is logged in at the "
                                              "console, where that reading does not say whether the display is on"}
    return {"state": "off"}


def wake():
    """Ask for one second of user activity, which turns a display that is off on again, without holding the run's
    supervision for that second."""
    def ask():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["caffeinate", "-u", "-t", "1"], capture_output=True, timeout=5)
    threading.Thread(target=ask, daemon=True).start()


class Watch:
    """The display's power while a "display": true lane runs, read once per POLL and shared by the commands of one
    lane or group. A display that goes off is woken again, at most once per WAKE_EVERY, and the lane is stopped
    (processes.DisplayAsleep) when it stays off for GIVE_UP seconds. Each time off, and whether it was woken, is kept
    for the receipt as displayOff. read, wake, now and say are replaceable, so that no test touches a real display."""

    def __init__(self, read=power, wake=wake, now=time.monotonic, clock=time.strftime, say=None,
                 poll=POLL, wake_every=WAKE_EVERY, give_up=GIVE_UP):
        self.read, self.wake, self.now, self.clock = read, wake, now, clock
        self.say = say or (lambda line: print(f"queuekeeper: {line}", file=sys.stderr, flush=True))
        self.poll, self.wake_every, self.give_up = poll, wake_every, give_up
        self.next_read, self.events, self.open = now(), [], None
        self.next_wake, self.stopped, self.lock = 0, None, threading.Lock()
        self.unknown = set()

    def __call__(self):
        with self.lock:
            now = self.now()
            if self.stopped is None and now >= self.next_read:
                self.next_read = now + self.poll
                self.step(now)
            return self.stopped

    def step(self, now):
        reading = self.read()
        state = reading["state"]
        if state == "unknown":  # An unreadable display lets the command continue; each reason is said once.
            reason = reading.get("reason") or "the display's power could not be read"
            if reason not in self.unknown:
                self.unknown.add(reason)
                self.say(f"display: {reason}; the lane goes on unwatched while it stays so")
            return
        if state == "off":
            if self.open is None:
                self.open = {"off": self.clock("%H:%M:%S"), "wakes": 0}
                self.began = now
                self.events.append(self.open)
                self.say(f"display went off at {self.open['off']} while the lane runs; waking it")
            if now - self.began >= self.give_up:
                self.stopped = processes.DisplayAsleep(
                    f"the display has been off for {now - self.began:.0f} s and did not wake: the run can only end "
                    "unmeasured", self.events)
                self.open["stopped"] = True
                return
            if now >= self.next_wake:
                self.next_wake = now + self.wake_every
                self.open["wakes"] += 1
                self.wake()
        elif self.open is not None:
            self.open["on"] = self.clock("%H:%M:%S")
            self.say(f"display came back on at {self.open['on']} after {now - self.began:.0f} s "
                     f"({self.open['wakes']} wake request{'s' * (self.open['wakes'] != 1)})")
            self.open = None

    def finish(self, receipt):
        """Write the display's off stretches to the receipt as displayOff, and say them in the closing lines, once."""
        if self.events and "displayOff" not in receipt:
            receipt["displayOff"] = [dict(event) for event in self.events]
            words = "; ".join(f"off at {e['off']}, " + (f"back on at {e['on']}" if "on" in e else
                              "stopped the lane while off" if e.get("stopped") else "still off when the lane ended")
                              for e in self.events)
            self.say(f"display: {words}")


def warnings(root, config):
    """qk doctor's warning for each "display": true lane that does not say "unlockedScreen": "display" wakes the
    display and keeps it on, behind a lock too, but unlocks nothing, so queuekeeper may place the lane on a Mac whose screen
    is locked, where a test that reports a lock as unmeasured gives no verdict, and the merge queue sends its gate
    there again until it holds. A lane whose tests measure behind a lock says
    "unlockedScreen": false, which settles the question; only a lane that leaves it out is warned of."""
    lanes = config.get("lanes", {})
    found = []
    for name, lane in sorted(lanes.items()):
        if not isinstance(lane, dict) or not lane.get(KEY) or "unlockedScreen" in lane: continue
        groups = sorted(group for group, other in lanes.items() if isinstance(other, dict)
                        and name in (other.get("parallel") or []) and not other.get("unlockedScreen"))
        also = f", and so does each group that runs it, {', '.join(groups)}," if groups else ""
        found.append(f"{name} says \"display\": true, which wakes the display but does not unlock the screen, and "
                     "does not say \"unlockedScreen\", so queuekeeper may place it on a Mac whose screen is locked, where a "
                     "test that reports a lock as unmeasured gives no verdict: if its tests need an unlocked "
                     f"screen, it needs \"unlockedScreen\": true{also} and if they measure behind a lock, say "
                     "\"unlockedScreen\": false")
    return found


def register():
    """Add the key and its doctor check to the core."""
    if not isinstance(plugins.LANE_KEYS.get(KEY), Display): plugins.LANE_KEYS[KEY] = Display()
    if warnings not in plugins.DOCTOR: plugins.DOCTOR.append(warnings)
    plugins.DOCTOR_WITHOUT_REPAIRS[warnings] = warnings
