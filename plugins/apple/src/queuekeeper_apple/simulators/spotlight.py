"""Give a booting simulator's own Spotlight its normal role back when the simulator starts it in the background.

SpringBoard starts Spotlight a few seconds into a boot, under an assertion that lapses after about 2.25 s. On a
busy Mac the launch can begin later than that, and launchd_sim then spawns it in the Darwin-background role, at
priority 4. Every process the simulator registers meanwhile waits for that launch, so each test process's first
use of UIKit waits too, for minutes (vocaro/queuekeeper#543). setpriority(2) with PRIO_DARWIN_ROLE gives the
role back from the host, without privileges; `taskpolicy -B` exits 0 and changes nothing.

A Lift watches one member from its `simctl boot` on a thread of its own. Spotlight starts after `simctl bootstatus -b`
has ended (5 to 12 s after on an idle Mac, iOS 27.2 24B8117), so the watch outlasts the boot. It ends once
Spotlight has kept a normal role for KEPT seconds: the simulator puts a Spotlight that has finished launching in
the background by itself 3 to 8 s after it started, which is how it should be left.

Only children of the launchd_sim whose arguments name the member's UDID are looked at, so neither the Mac's own
Spotlight nor another member's can be touched. Whatever happens here changes no result; it is only said.
"""
import os
import re
import threading
import time

from . import host_processes

# Task roles (<mach/task_policy.h>): what launchd_sim gives a launch whose assertion lapsed, and one whose did not.
BACKGROUND, NORMAL = 6, 3
# launchd_sim spawns xpcproxy_sim, which becomes the job's program by exec and is given its role again.
PROXY = "xpcproxy_sim"
JOB = re.compile(rb"UIKitApplication:com\.apple\.Spotlight(?![\w.-])")
PROGRAM = "/Applications/Spotlight.app/Spotlight"
RUNTIME = re.compile(r"/([A-Za-z]+)[^/]*\.simruntime/")
# Seconds between looks, and how long Spotlight must keep a normal role before the watch ends.
POLL, KEPT = 0.25, 2
# Seconds the watch goes on once the boot has ended, and in all. A member's boot has a limit of its own.
AFTER_BOOT, LIMIT = 300, 1200
# Lifts of one member after which the role is left as it is: two are expected, one in each stage.
MOST_LIFTS = 8


class Lift:
    """say(words) is called at most once, from the watch's thread, with what was done. processes, clock and the
    limits are for tests."""

    def __init__(self, udid, say, *, processes=None, clock=time.monotonic, poll=POLL, kept=KEPT,
                 after_boot=AFTER_BOOT, limit=LIMIT):
        self.udid, self.say, self.processes, self.clock = udid.upper(), say, processes, clock
        self.poll, self.kept, self.after_boot, self.limit = poll, kept, after_boot, limit
        self.began = self.ended_boot = None
        self.launcher, self.lifts, self.failure, self.normal_since = None, [], None, None
        self.ending, self.done, self.outcome = threading.Event(), threading.Event(), None

    def start(self):
        self.began = self.clock()
        try: threading.Thread(target=self._watch, name=f"spotlight {self.udid}", daemon=True).start()
        except RuntimeError: self.done.set()
        return self

    def booted(self):
        """The member's boot ended, so its launchd_sim runs and Spotlight is due."""
        self.ended_boot = self.clock()

    def stop(self):
        """End the watch, as when its member goes back, and wait for its last words."""
        self.ending.set()
        return self.wait(5)

    def wait(self, seconds):
        """Whether the watch ended within seconds."""
        return self.done.wait(seconds)

    def _watch(self):
        try:
            self.processes = self.processes or host_processes.Processes()
            while (outcome := self._look()) is None:
                if self.ending.wait(self.poll):
                    # A boot that failed started no Spotlight, and its own report says why.
                    if self.ended_boot is None and not self.lifts: return self.done.set()
                    outcome = "the watch was stopped before its launch had finished"
                    break
        except Exception as error:
            outcome = f"the watch failed: {error or type(error).__name__}"
        self.outcome = self._said(outcome)
        try: self.say(self.outcome)
        except Exception: pass
        finally: self.done.set()

    def _since(self):
        return self.clock() - self.began

    def _said(self, outcome):
        if not self.lifts: lifted = ""
        else:
            lifted = "was in the background role and was given its normal one, as " + \
                ", ".join(f"{stage} {seconds:.1f} s" for stage, seconds in self.lifts) + " after the boot began; "
        return lifted + outcome + (f" (the last error: {self.failure})" if self.failure else "")

    def _look(self):
        """One look: None to go on, else how the watch ended."""
        booted = self.ended_boot
        if self.launcher is None or not self._is_launcher(self.launcher):
            lost, self.launcher = self.launcher is not None, self._find_launcher()
            if self.launcher is None and booted is not None:
                return "the member was shut down" if lost else "no launchd_sim of the member was found"
        children = self.processes.children(self.launcher) if self.launcher is not None else []
        others, normal = set(), False
        for pid in children:
            path = self.processes.path(pid)
            if path.endswith(PROGRAM): stage = "Spotlight"
            elif os.path.basename(path) == PROXY and JOB.search(self.processes.arguments(pid)): stage = PROXY
            else:
                others.update(RUNTIME.findall(path))
                continue
            role = self.processes.role(pid)
            if role == BACKGROUND:
                if len(self.lifts) >= MOST_LIFTS: return f"it was put back each time, so it was left after {MOST_LIFTS}"
                failure = self.processes.set_role(pid, NORMAL)
                if failure is None: self.lifts.append((stage, self._since()))
                else: self.failure = f"{stage}: {failure}"
            elif role is not None and stage == "Spotlight": normal = True
        if not normal: self.normal_since = None
        elif self.normal_since is None: self.normal_since = self.clock()
        elif self.clock() - self.normal_since >= self.kept:
            return "it kept it" if self.lifts else f"started in its normal role, {self._since():.1f} s after the boot began"
        if others and "iOS" not in others: return f"a {min(others)} simulator starts none"
        if booted is not None and self.clock() - booted >= self.after_boot:
            return f"its launch was not seen to finish within {self.after_boot} s of the boot's end"
        if self._since() >= self.limit: return f"its launch was not seen to finish within {self.limit} s"
        return None

    def _is_launcher(self, pid):
        return os.path.basename(self.processes.path(pid)) == "launchd_sim" and \
            f"/{self.udid}/".encode() in self.processes.arguments(pid).upper()

    def _find_launcher(self):
        """The member's launchd_sim. Between its fork and its exec a child of one has its path and arguments too."""
        found = [pid for pid in self.processes.own() if self._is_launcher(pid)]
        forked = {child for pid in found for child in self.processes.children(pid)}
        return next((pid for pid in found if pid not in forked), None)
