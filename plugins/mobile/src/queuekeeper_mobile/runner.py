"""What the simulator tests runner and the emulator tests runner share: one run's record of how each device kind,
or each shard of one, ended, the lines it says about that, and the shard timings it keeps for the next run.

A platform's Run subclasses RunBase and adds its own build, boot and test steps (queuekeeper_apple.simulators.matrix,
queuekeeper_android.emulator_tests). Parts run on threads, so say takes a lock: lines from two parts never mix."""
import threading

from queuekeeper.parallel import outcome
from . import shards


class RunBase:
    # How many of the last lines of a failed part's log finish adds to what it says; none by default.
    tail = 0

    def __init__(self, logs):
        self.logs = logs
        self.lock = threading.Lock()
        # Each part's status by label, its detail and its seconds, as finish records them.
        self.results, self.details, self.durations = {}, {}, {}
        # The listing of the units to shard has a lock of its own: say() takes self.lock, and the listing says what
        # it found.
        self.listing, self.listing_lock = None, threading.Lock()
        # Each unit's seconds in this run, which keep_timings merges into the file kept for the next run.
        self.seconds = {}

    def say(self, *lines):
        with self.lock: print(*lines, sep="\n", flush=True)

    def finish(self, kind, status, detail, log=None, seconds=None):
        """Record how a part ended, and say it on a line lane_results counts: OUTCOME KIND: DETAIL in Ns; log: LOG.
        A failed part's log adds its last self.tail lines."""
        self.results[kind] = status
        self.details[kind], self.durations[kind] = detail, seconds
        timing = f" in {seconds}s" if seconds is not None else ""
        lines = [f"{outcome(status)} {kind}: {detail}{timing}" + (f"; log: {log}" if log else "")]
        if self.tail and outcome(status) == "FAIL" and log is not None and log.exists():
            lines += ["    " + line for line in log.read_text(errors="replace").splitlines()[-self.tail:]]
        self.say(*lines)

    def keep_timings(self, name):
        """Merge this run's unit seconds into the timings file called name in the run's logs."""
        shards.keep_timings(self.logs / name, self.seconds)

    def read_timings(self, name):
        """{unit: seconds} the last run kept in the file called name."""
        return shards.read_timings(self.logs / name)
