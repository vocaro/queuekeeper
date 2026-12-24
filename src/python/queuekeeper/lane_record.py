"""The lane-result record: what a test runner says it ran, in a form no one has to read from its prose.

A producer, such as a plugin's runner, writes one JSON record for each part it runs, a device or a shard, under
lane-results/ in the results folder `qk run` gives its lane (RESULTS_VARIABLE), so the record comes back from another
Mac with the rest of the lane's results. `write` is the supported way to write one, `read` and `measure` to read them;
the developer guide's "The lane-result record" gives the fields, the producer's obligations and what the core does with
missing, malformed, partial and unknown-version data. A lane with no record is read from its log alone, as
lane_results reads it.

The record names no platform and holds no platform's files: a producer translates its own, and refers to the raw ones
under `artifacts`.
"""
from collections import Counter
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import uuid
from typing import NamedTuple

from . import lane_results

SCHEMA = "queuekeeper.lane-result"
VERSION = 1
# The folder of records within a results folder.
FOLDER = "lane-results"
# The variable that gives a lane's command the absolute path of its results/ directory (parallel.RESULTS_VARIABLE).
RESULTS_VARIABLE = "QUEUEKEEPER_RESULTS_DIR"
# A value of its own for each lane's run, which `qk run` gives its command beside RESULTS_VARIABLE and each record
# keeps, so that a record another run's process wrote into this run's results is left out (settle).
RUN_VARIABLE = "QUEUEKEEPER_RUN_TOKEN"
# The counts a record states. Each test it ran is in exactly one; an expected failure is a pass.
OUTCOMES = ("passed", "failed", "skipped", "unmeasured")
# The most of a record that is read.
LIMIT = 4 * 1024 * 1024


def validate(record):
    """Raise ValueError, naming what is wrong, unless record is a whole lane-result record of this version. Fields
    it does not name are allowed, and ignored."""
    def need(found, what):
        if not found: raise ValueError(what)
    def text(value):
        return isinstance(value, str) and bool(value.strip())
    def count(value):
        return type(value) is int and value >= 0
    def items(key, *required, optional=()):
        found = record.get(key, [])
        need(isinstance(found, list), f"{key} is not a list")
        for item in found:
            need(isinstance(item, dict) and all(text(item.get(name)) for name in required)
                 and all(item.get(name) is None or isinstance(item[name], str) for name in optional),
                 f"an entry of {key} needs {', '.join(required)}")
        return found
    need(isinstance(record, dict) and record.get("schema") == SCHEMA, f"it is no {SCHEMA} record")
    need(type(record.get("schemaVersion")) is int and record["schemaVersion"] == VERSION,
         f"its schemaVersion is {record.get('schemaVersion')!r}, and this Queuekeeper reads {VERSION}")
    need(text(record.get("producer")) and text(record.get("part")), "it names no producer and part")
    need(record.get("run") is None or text(record["run"]), "run is not a name")
    need(type(record.get("complete")) is bool, "complete is not true or false")
    counts = record.get("counts")
    need(counts is None and not record["complete"] or isinstance(counts, dict)
         and all(count(counts.get(outcome)) for outcome in OUTCOMES), "counts needs " + ", ".join(OUTCOMES))
    failures = items("failures", "name", optional=("location",))
    need(not failures or (counts or {}).get("failed"), "it names failures and counts none failed")
    items("unmeasuredTests", "name", optional=("reason",))
    for artifact in items("artifacts", "kind", "path"):
        path = PurePosixPath(artifact["path"])
        need(not path.is_absolute() and ".." not in path.parts, "an artifact's path leaves the results folder")
    echoed = record.get("echoed", [])
    need(isinstance(echoed, list) and all(isinstance(line, str) for line in echoed), "echoed is not a list of lines")
    need(type(record.get("wholeLane", False)) is bool, "wholeLane is not true or false")
    need(type(record.get("countedApart", False)) is bool, "countedApart is not true or false")
    need(type(record.get("superseded", False)) is bool, "superseded is not true or false")
    need(type(record.get("passed", False)) is bool, "passed is not true or false")
    need(record.get("repeats") is None or count(record["repeats"]), "repeats is not a count")
    need(record.get("incompleteBecause") is None or isinstance(record["incompleteBecause"], str),
         "incompleteBecause is not text")


def path_of(results, producer, part):
    """Where the record of producer's part is kept in a results folder."""
    name = re.sub(r"[^\w.-]+", "-", part).strip(".-")[:80]
    digest = hashlib.sha256(json.dumps([producer, part]).encode()).hexdigest()[:8]
    return Path(results) / FOLDER / f"{name}-{digest}.json"


def write(producer, part, *, complete, counts=None, failures=(), unmeasured_tests=(), artifacts=(), echoed=(),
          whole_lane=False, repeats=None, incomplete_because=None, counted_apart=False, results=None, environment=None):
    """Write the record of one part, replacing an earlier one of the same producer and part, and return its path;
    None, writing nothing, when no lane gave a results folder.

    Call it with complete=False before the part's work starts, and again with complete=True once every test's outcome
    is in counts: a producer that is killed between the two leaves the run unmeasured. counts holds each of OUTCOMES;
    failures are {name, location?} of failed tests, location as FILE:LINE; unmeasured_tests are {name, reason?};
    artifacts are {kind, path} of raw files, each path relative to results; echoed is every line the producer printed
    to the lane's output that states a count or an outcome this record holds, as printed, so that it is counted once;
    whole_lane says that every count in the lane's log repeats the records, as when a script printed the whole output
    of the tool they were read from; repeats is how many runs of a `--repeat` series the record covers, whose tests
    counts holds for every run; counted_apart says that the part's tests are a selection of its own, so that its count is
    held to its own history beside the lane's total (Measured.apart).

    Raises ValueError for a record the schema refuses and OSError when it cannot be written."""
    environment = os.environ if environment is None else environment
    results = results if results is not None else environment.get(RESULTS_VARIABLE)
    if not results: return None
    record = {"schema": SCHEMA, "schemaVersion": VERSION, "producer": producer, "part": part,
              "run": environment.get(RUN_VARIABLE) or None, "complete": complete,
              "counts": None if counts is None else dict(counts), "failures": [dict(item) for item in failures],
              "unmeasuredTests": [dict(item) for item in unmeasured_tests],
              "artifacts": [dict(item) for item in artifacts],
              # One entry for each line printed, since each is taken out of the log once.
              "echoed": [line for said in echoed for line in str(said).splitlines() if line.strip()],
              "wholeLane": whole_lane, "repeats": repeats, "incompleteBecause": incomplete_because,
              **({"countedApart": True} if counted_apart else {})}
    validate(record)
    path = path_of(results, producer, part)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Whole or absent: a reader never finds half a record.
    rewrite(path, record)
    return path


def rewrite(path, record):
    """Replace the record at path whole."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(record, indent=1) + "\n")
        temporary.replace(path)
    finally:
        with contextlib.suppress(OSError): temporary.unlink()


def load(path):
    """The record a file holds, or raise OSError, ValueError or RecursionError saying why it is none."""
    if path.stat().st_size > LIMIT: raise ValueError(f"it is larger than {LIMIT} bytes")
    record = json.loads(path.read_text())
    validate(record)
    # An incomplete record may leave its counts out, as a producer that does not write through write can.
    record.setdefault("counts", None)
    return record


def records_in(paths):
    """Each of paths that holds a record, with it."""
    found = []
    for path in paths:
        with contextlib.suppress(OSError, ValueError, RecursionError):
            found.append((path, load(path)))
    return found


def change(path, record):
    """rewrite, saying so rather than raising when it cannot."""
    try: rewrite(path, record)
    except OSError as error:
        print(f"queuekeeper: a nested lane's result record could not be rewritten: {path}: {error}",
              file=sys.stderr, flush=True)


def supersede(folder):
    """Make way under folder, where a nested lane's earlier runs left their records, for those of its next run. The
    records of a run that passed (mark_passed) stay and count, under names the next run's do not take: it was a
    selection of its own. The others are marked superseded, as a retry replaces them: they count nothing more, and only
    their echoed lines are still taken out of the log that may hold them. Each keeps what it said; a file that is no
    record is set aside as NAME.json.superseded."""
    for path in sorted(Path(folder).rglob(f"{FOLDER}/*.json")):
        try:
            try: record = load(path)
            except (ValueError, RecursionError):
                path.replace(path.with_name(path.name + ".superseded"))
                continue
            if record.get("superseded"): continue
            if record.get("passed"):
                if ".passed-" not in path.name:
                    path.replace(path.with_name(f"{path.stem}.passed-{uuid.uuid4().hex[:8]}.json"))
                continue
            rewrite(path.with_name(f"{path.stem}.superseded-{uuid.uuid4().hex[:8]}.json"),
                    {**record, "superseded": True})
            path.unlink()
        except OSError as error:
            print(f"queuekeeper: an earlier run's lane result record was not set aside: {path}: {error}",
                  file=sys.stderr, flush=True)


def handed_up(paths):
    """The records at paths have just come up from a nested lane, whose run has not concluded: none has passed yet,
    whatever a lane nested further in said of it."""
    for path, record in records_in(paths):
        if record.pop("passed", None) is not None: change(path, record)


def mark_passed(results, target):
    """A nested lane passed: mark its records in target, where its results/ came up, as those of a passing run, so that
    its next run adds to them rather than replacing them (supersede)."""
    def identity(record):
        return record["producer"], record["part"], record.get("run")
    own = {identity(record) for _, record in records_in(sorted(Path(results).rglob(f"{FOLDER}/*.json")))}
    for path, record in records_in(sorted(Path(target).rglob(f"{FOLDER}/*.json"))):
        if identity(record) in own and not record.get("superseded"): change(path, {**record, "passed": True})


def nested_whole_lane(paths, said):
    """A nested lane's record for the whole lane speaks for that lane's log alone. As its records, at paths, come up into
    the lane around it, turn that into echoed lines: said, the lines of its log that state an outcome, so that they are
    counted once where the outer log holds them, and the rest of the outer log is read."""
    found = [(path, record) for path, record in records_in(paths) if not record.get("superseded")]
    whole = [(path, record) for path, record in found if record.get("wholeLane")]
    if not whole: return
    unlisted = Counter(line.strip() for line in said)
    unlisted -= Counter(line.strip() for _, record in found for line in record.get("echoed", []))
    for number, (path, record) in enumerate(whole):
        record["wholeLane"] = False
        if number == 0: record["echoed"] = [*record.get("echoed", []), *unlisted.elements()]
        change(path, record)


def run_token():
    """A value for one lane run's RUN_VARIABLE."""
    return uuid.uuid4().hex


def settle(environment):
    """After a lane's command has ended, set aside each record in its own lane-results/ that another run's process
    wrote, as NAME.json.stale, and say so. environment is the command's, with RESULTS_VARIABLE and RUN_VARIABLE. A
    record that names no run stays, and so do those of lanes nested in this one, which each settled its own."""
    results, run = environment.get(RESULTS_VARIABLE), environment.get(RUN_VARIABLE)
    if not results or not run: return
    for path in sorted((Path(results) / FOLDER).glob("*.json")):
        try:
            record = json.loads(path.read_text()) if path.stat().st_size <= LIMIT else None
            if not isinstance(record, dict) or record.get("run") in (None, run): continue
            path.replace(path.with_name(path.name + ".stale"))
        except (OSError, ValueError, RecursionError):
            continue  # read reports what cannot be read.
        print(f"queuekeeper: left out a lane result record that another run wrote: {path}.stale", file=sys.stderr,
              flush=True)


class Read(NamedTuple):
    """What a results folder holds: each valid record, and why each other one could not be read."""
    records: list
    problems: list


def scan(results):
    """(the records under a results folder, those superseded among them, why each other file could not be read, the
    records and the problems among those that are in the folder's own lane-results/). Only those are the lane's to
    judge: what a lane nested in it recorded, that lane's own run has judged."""
    records, superseded, problems, own, own_problems = [], [], [], [], []
    if results is None or not Path(results).is_dir(): return records, superseded, problems, own, own_problems
    for path in sorted(Path(results).rglob(f"{FOLDER}/*.json")):
        here = path.parent == Path(results) / FOLDER
        try: record = load(path)
        except (OSError, ValueError, RecursionError) as error:
            problems.append(f"{path.relative_to(results)} could not be read: {error}")
            if here: own_problems.append(problems[-1])
            continue
        if record.get("superseded"):
            superseded.append(record)
            continue
        records.append(record)
        if here: own.append(record)
    return records, superseded, problems, own, own_problems


def read(results):
    """The records under a results folder, those of the lanes nested in it among them."""
    records, _, problems, _, _ = scan(results)
    return Read(records, problems)


def without(text, records):
    """text with each line records say was echoed taken out once. Quoted log tails go first, while the lines that head
    them are there."""
    echoed = Counter(line.strip() for record in records for line in record.get("echoed", []))
    if not echoed: return text
    kept = []
    for line in lane_results.unquoted(lane_results.SERIES_RUN_RECAP.sub("", text)).split("\n"):
        if echoed[line.strip()] > 0: echoed[line.strip()] -= 1
        else: kept.append(line)
    return "\n".join(kept)


def partial(records, problems):
    """A line for each of records that did not finish and each of problems."""
    found = [f"{record['part']}: its result record is incomplete: "
             f"{record.get('incompleteBecause') or 'its producer did not finish it'}"
             for record in records if not record["complete"]]
    found += [f"the lane result record {problem}" for problem in problems]
    return [" ".join(line.split()) for line in found]


class Measured(NamedTuple):
    """A run's log and records read together, so that what a record holds is counted once."""
    text: str          # the whole log
    records: list
    superseded: list   # the records of nested lanes' earlier runs, which only account for lines of the log
    problems: list
    residual: str      # the log without what the records account for: the whole log when there are none
    own: list          # the records among them that are the lane's own, not a nested lane's
    own_problems: list

    @property
    def totals(self):
        """The records' summed counts, by outcome."""
        return {outcome: sum((record["counts"] or {}).get(outcome, 0) for record in self.records)
                for outcome in OUTCOMES}

    @property
    def counted(self):
        """(ran, skipped), as lane_results.counted gives a log's: the records' tests, an unmeasured one among the
        skipped as a log reports it, and whatever the log counts besides them. None when nothing counts a test."""
        rest = lane_results.counted(self.residual)
        if not self.records: return rest
        totals = self.totals
        ran, skipped = sum(totals.values()), totals["skipped"] + totals["unmeasured"]
        return (ran + rest[0], skipped + rest[1]) if rest else (ran, skipped)

    @property
    def apart(self):
        """{part: (ran, skipped)} of the parts whose records ask for a count of their own (countedApart), counted as
        counted does, records of one part together."""
        found = {}
        for record in self.records:
            if not record.get("countedApart") or record["counts"] is None: continue
            ran, skipped = found.get(record["part"], (0, 0))
            counts = record["counts"]
            found[record["part"]] = (ran + sum(counts[outcome] for outcome in OUTCOMES),
                                     skipped + counts["skipped"] + counts["unmeasured"])
        return found

    @property
    def own_failed(self):
        """The failed tests the lane's own records count."""
        return sum((record["counts"] or {}).get("failed", 0) for record in self.own)

    @property
    def gaps(self):
        """Why the records' evidence is partial, a line each: a part that did not finish, or a record unread. Those of
        nested lanes are among them, to be said; own_gaps alone decides."""
        return partial(self.records, self.problems)

    @property
    def own_gaps(self):
        return partial(self.own, self.own_problems)

    @property
    def unmeasured(self):
        """Why the run is unmeasured, a line each, empty when nothing says so: the log's lines for unmeasured tests,
        whoever printed them, the tests the lane's own records hold as unmeasured, and their gaps. A test the log
        names as [NAME] is not said again from its record."""
        found = lane_results.unmeasured_tests(self.text)
        logged = "\n".join(found)
        for record in self.own:
            tests = record.get("unmeasuredTests") or []
            part = record["part"]
            found += [" ".join(f"Unmeasured: {part}: {test['name']}: {test.get('reason') or 'no reason given'}".split())
                      for test in tests if f"[{test['name']}]" not in logged]
            others = (record["counts"] or {}).get("unmeasured", 0) - len(tests)
            if others > 0:
                found.append(" ".join(f"Unmeasured: {part}: {others} test(s) its record counts as unmeasured".split()))
        found += [f"Unmeasured: {gap}" for gap in self.own_gaps]
        return list(dict.fromkeys(found))

    @property
    def repeats(self):
        """The runs of a repeat series every record covers: the fewest any states, 0 when one states it and another
        does not, and None when none does."""
        said = [record.get("repeats") for record in self.records]
        if all(count is None for count in said): return None
        return 0 if None in said else min(said)

    @property
    def evidence(self):
        """Whether the records show that a test ran, failed or went unmeasured, or could not be read."""
        return bool(self.problems or any(self.totals.values())
                    or any(record.get("unmeasuredTests") for record in self.records))


def measure(text, results=None):
    """A run's log, text, with the records under its results folder."""
    records, superseded, problems, own, own_problems = scan(results)
    # Only the lane's own record speaks for its whole log.
    if any(record.get("wholeLane") for record in own): rest = ""
    elif records or superseded:
        # What tests printed goes first, so that no line of theirs stands in for one a producer echoed.
        rest = without(lane_results.unquoted(lane_results.SERIES_RUN_RECAP.sub("", lane_results.collapsed(text))),
                       [*records, *superseded])
    else: rest = text
    return Measured(text, records, superseded, problems, rest, own, own_problems)
