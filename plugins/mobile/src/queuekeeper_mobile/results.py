"""What a device test run keeps and reports of its tests, the same for every mobile platform.

A platform reads its own native results, a result bundle or an instrumentation's output, and hands them over in these
terms: a case per test, {"test", "outcome", "seconds", "reason"?}, and for each part a Tested. This module words the
per-test lines, keeps the per-part JSON files, replays them, and writes each part's lane-result record
(queuekeeper.lane_record; the developer guide's "Mobile test results"). Which tests passed, what failed them and
what a platform keeps beside them stay with the platform."""
from collections import Counter
import contextlib
import json
import os
from pathlib import Path
import time
from typing import NamedTuple

try:
    from queuekeeper import lane_record
except ImportError:  # a toolkit from before lane-result records: the lane is read from its log alone
    lane_record = None

# The outcomes a part's counts name (lane_record.OUTCOMES, which an older toolkit lacks).
OUTCOMES = ("passed", "failed", "skipped", "unmeasured")


class Tested(NamedTuple):
    """A part's tests, or a share of them, as a platform read them."""
    counts: dict = None        # {outcome: tests} over OUTCOMES, or None when nothing counts them
    failures: tuple = ()       # {"name", "location"?} of each failed test
    unmeasured: tuple = ()     # {"name", "reason"?} of each test left unmeasured
    artifacts: tuple = ()      # {"kind", "path"} of each raw file, path relative to the results folder
    incomplete: str = None     # why not every test has its outcome, or None when each has


def counted(cases):
    """A Tested's counts over cases. An expected failure is a pass; an outcome this does not know is unmeasured."""
    found = Counter("passed" if case["outcome"] == "expected failure" else
                    case["outcome"] if case["outcome"] in OUTCOMES else "unmeasured" for case in cases)
    return {outcome: found[outcome] for outcome in OUTCOMES}


def together(shares, missing=None):
    """One Tested of a part's shares, such as its shards; missing says why a share gave none, if one did not."""
    shares = list(shares)
    counted_shares = [share.counts for share in shares if share.counts is not None]
    counts = {outcome: sum(found[outcome] for found in counted_shares) for outcome in OUTCOMES} \
        if counted_shares else None
    why = next((share.incomplete for share in shares if share.incomplete), None) or missing
    def joined(name): return tuple(item for share in shares for item in getattr(share, name))
    return Tested(counts, joined("failures"), joined("unmeasured"), joined("artifacts"), why)


def elapsed(started):
    """Whole seconds since started, a time.monotonic()."""
    return round(time.monotonic() - started)


def case_line(name, case):
    """A kept test case on a line of its own, under name, its part or result file."""
    seconds = "no time" if case["seconds"] is None else f"{case['seconds']:.3f}s"
    reason = f" ({case['reason']})" if case.get("reason") else ""
    return f"{name}: {case['outcome']} {seconds} {case['test']}{reason}"


def totals_line(cases, outcomes=OUTCOMES):
    """How many of cases had each of outcomes: `2 passed, 1 failed, ...`."""
    totals = Counter(case["outcome"] for case in cases)
    return ", ".join(f"{totals[outcome]} {outcome}" for outcome in outcomes)


def write_kept(folder, name, kept_by, status, seconds, **fields):
    """Write folder/NAME.json, what kept_by keeps of the part called name: how it ended, then the platform's own
    fields, in the order given. Returns its path; raises OSError when it cannot be written."""
    path = Path(folder) / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run": name, "keptBy": kept_by, "status": status, "seconds": seconds, **fields},
                               indent=1) + "\n")
    return path


def replay(results, folder, kept_by, lines, out=print):
    """Print what kept_by kept under a lane's results/, in any folder of that name, a group's lanes' among them:
    lines(record) of each, and never a record another command kept."""
    for path in sorted(Path(results).rglob(f"{folder}/*.json")):
        try:
            record = json.loads(path.read_text())
            if not isinstance(record, dict): raise ValueError("expected a result record")
            if record.get("keptBy") != kept_by: continue
            found = lines(record)
        except (OSError, ValueError, KeyError, TypeError) as error:
            out(f"queuekeeper: {path} could not be read: {error!r}")
            continue
        out(f"queuekeeper: per-test results in {path}:")
        for line in found: out(line)


class PartRecord:
    """The lane-result record of one part, written incomplete as soon as it is made and again with each thing the
    part says. Outside a lane, or with a toolkit that has no records, it writes nothing. A write that fails is said
    and changes nothing else: an unfinished record left behind keeps the run from passing."""
    def __init__(self, producer, part, say, *, repeats=None, apart=False):
        self.producer, self.part, self.say, self.repeats, self.apart = producer, part, say, repeats, apart
        self.tested, self.why, self.echoed = None, None, []
        self.write()

    def update(self, tested=None, lines=(), why=None):
        """Take what the part's tests came to, and the lines it printed about them; why says why they are not all
        counted when tested does not."""
        self.tested, self.why = tested or self.tested, why or self.why
        self.echoed += lines
        self.write()

    def write(self):
        if lane_record is None: return
        tested = self.tested or Tested()
        complete = tested.counts is not None and tested.incomplete is None
        why = None if complete else tested.incomplete or self.why or "its run did not end"
        try:
            lane_record.write(
                self.producer, self.part, complete=complete, counts=tested.counts,
                # The schema takes no name of a failure beside a count of none.
                failures=tested.failures if (tested.counts or {}).get("failed") else (),
                unmeasured_tests=tested.unmeasured, artifacts=tested.artifacts,
                # A line is taken out of the log only when the record counts what it says.
                echoed=self.echoed if tested.counts is not None else (),
                repeats=self.repeats, incomplete_because=why,
                # An older toolkit has no such field.
                **({"counted_apart": True} if self.apart else {}))
        except (OSError, ValueError) as error:
            self.say(f"queuekeeper: {self.part}'s lane result record was not written: {error}")

    def drop(self):
        """Leave no record: the part had nothing to run."""
        results = None if lane_record is None else os.environ.get(lane_record.RESULTS_VARIABLE)
        if not results: return
        with contextlib.suppress(OSError): lane_record.path_of(results, self.producer, self.part).unlink()
