"""What the simulator tests runner and the emulator tests runner share: one run's record of how each device kind,
or each shard of one, ended, the lines it says about that, each part's lane-result record (results.py), and the shard
timings it keeps for the next run.

A platform's Run subclasses RunBase and adds its own build, boot and test steps (queuekeeper_apple.simulators.matrix,
queuekeeper_android.emulator_tests). Parts run on threads, so say takes a lock: lines from two parts never mix."""
import threading

from queuekeeper.parallel import outcome
from . import results, shards


class RunBase:
    # How many of the last lines of a failed part's log finish adds to what it says; none by default.
    tail = 0
    # The name a platform's runner gives its lane-result records.
    producer = None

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
        # Each part's lane-result record by label (begin), and what its tests came to, or a share of them
        # (results.Tested), as the platform read them.
        self.records, self.tested = {}, {}

    def say(self, *lines):
        with self.lock: print(*lines, sep="\n", flush=True)

    def begin(self, parts, *, repeats=None, apart=False):
        """Write each part's record as unfinished, before any of its work: a run stopped from here on leaves them so,
        and is not passed. repeats is how many runs the series they are of has. apart says that the parts'
        selections differ, so that each part's count is held to its own history beside the lane's total."""
        for part in parts:
            self.records[part] = results.PartRecord(self.producer, part, self.say, repeats=repeats, apart=apart)

    def say_part(self, part, *lines, why=None):
        """Say lines about a part, and keep them and self.tested[part] in its record, so that what they count is
        counted once. why says why its tests are not all counted, when nothing else does."""
        if lines: self.say(*lines)
        if part in self.records: self.records[part].update(self.tested.get(part), lines, why)

    def finish(self, kind, status, detail, log=None, seconds=None):
        """Record how a part ended, and say it on a line lane_results counts: OUTCOME KIND: DETAIL in Ns; log: LOG.
        A failed part's log adds its last self.tail lines."""
        self.results[kind] = status
        self.details[kind], self.durations[kind] = detail, seconds
        timing = f" in {seconds}s" if seconds is not None else ""
        line = f"{outcome(status)} {kind}: {detail}{timing}" + (f"; log: {log}" if log else "")
        quoted = []
        if self.tail and outcome(status) == "FAIL" and log is not None and log.exists():
            quoted = ["    " + said for said in log.read_text(errors="replace").splitlines()[-self.tail:]]
        self.say(line, *quoted)
        # The quoted tail is the log's, which the record does not count.
        if kind in self.records: self.records[kind].update(self.tested.get(kind), [line], detail)

    def keep_timings(self, name):
        """Merge this run's unit seconds into the timings file called name in the run's logs."""
        shards.keep_timings(self.logs / name, self.seconds)

    def read_timings(self, name):
        """{unit: seconds} the last run kept in the file called name."""
        return shards.read_timings(self.logs / name)
