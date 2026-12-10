"""A lane's log, as Queuekeeper reads it: what a queue log's name says (when its round began, the commit it tested,
its lane, and for a rerun which failed test it reran and which try it was); an index of where each of its lines
starts and where its failures, suites, heartbeats and summary are; what kind each of its lines is; and how its run
ended, given what the journal says of it and of its reruns.

These are judgments, not words: a UI, the dashboard's Logs tab among them, says them in its own way."""
import bisect
import os
import re
import time

from . import lane_results

INDEXED = 32 << 20  # the largest log that is indexed; a larger one is read without line numbers or marks
MARKS, KEPT = 5000, 16
REASON = 300  # the characters of a failure's reason that are kept
WARM = 64 << 10  # the bytes before a stretch of a log that are read to know what its first line is part of
WRITING = 60  # seconds since a log last changed within which it is taken to be still being written

# A queue log's name: when its round began, the commit it tested, and its lane, a rerun's being rerun-TEST-TRY.
NAMED = re.compile(r"(\d{8}-\d{6})-([0-9a-f]{7,40})-(.+)\.log")
RERUN = re.compile(r"rerun-(\d+)-(\d+)")
FAILED = re.compile(rb"(FAIL|ERROR): \S+ \(([\w.]+)\)")
SUITE = re.compile(rb"== (.+?): (OK|FAILED)\b")
SUMMARY = re.compile(rb"\s*\S+ unittest: \d+ tests\b")
EXCEPTION = re.compile(rb"[A-Za-z_][\w.]*(Error|Exception|Failure|Interrupt|Exit)\b")
HEARTBEAT = b"remote: heartbeat "
TESTS = re.compile(r"(\d+) tests? \((\d+) skipped\)")
# The same, for a line of text.
LINE_FAILED = re.compile(r"(FAIL|ERROR): ")
LINE_SUITE = re.compile(r"== .+?: (OK|FAILED)\b")
LINE_SUMMARY = re.compile(r"\s*\S+ unittest: \d+ tests\b")
LINE_EXCEPTION = re.compile(r"[A-Za-z_][\w.]*(Error|Exception|Failure|Interrupt|Exit)\b")

CACHE = {}  # path -> ((size, mtime), index), at most KEPT of them


def remember(cache, key, value):
    if len(cache) >= KEPT: cache.pop(next(iter(cache)))
    cache[key] = value
    return value


def named(name):
    """What a queue log's name says: {round, commit, lane}, and test and attempt for a rerun (whose lane is rerun);
    None for a name that is not a queue log's."""
    found = NAMED.fullmatch(name)
    if not found: return None
    said = {"round": found[1], "commit": found[2], "lane": found[3]}
    rerun = RERUN.fullmatch(found[3])
    if rerun: said.update(lane="rerun", test=int(rerun[1]), attempt=int(rerun[2]))
    return said


def round_time(round_):
    """When a round began, from its name's local time (20261116-212941), in seconds; None for another name."""
    try: return time.mktime(time.strptime(round_ or "", "%Y%m%d-%H%M%S"))
    except ValueError: return None


def index(path, size):
    """Where each line of the log at path starts, and its marks, or None for a log larger than INDEXED: each
    failing test with its line, offset and the first line of its reason; each suite's result, heartbeat and
    summary as [line, kind]; and the last summary line. It is read again only when the log has changed."""
    if size > INDEXED: return None
    try: mark = (os.stat(path).st_size, os.stat(path).st_mtime_ns)
    except OSError: return None
    kept = CACHE.get(path)
    if kept and kept[0] == mark: return kept[1]
    starts, marks, failures, summary, offset, waiting = [], [], [], None, 0, None
    with open(path, "rb") as stream:
        for number, line in enumerate(stream, 1):
            starts.append(offset)
            if waiting is not None and EXCEPTION.match(line) and "reason" not in waiting:
                waiting["reason"] = line.decode(errors="replace").rstrip()[:REASON]
            if (failed := FAILED.match(line)):
                waiting = {"test": failed[2].decode(errors="replace"), "line": number, "offset": offset}
                failures.append(waiting)
                marks.append([number, "fail"])
            elif (suite := SUITE.match(line)): marks.append([number, "pass" if suite[2] == b"OK" else "failed"])
            elif line.startswith(HEARTBEAT): marks.append([number, "beat"])
            elif SUMMARY.match(line):
                summary = line.decode(errors="replace").strip()
                marks.append([number, "summary"])
            offset += len(line)
    found = {"starts": starts, "lines": len(starts), "marks": marks[-MARKS:], "failures": failures[:MARKS],
             "summary": summary, "size": offset}
    return remember(CACHE, path, (mark, found))[1]


def passed(summary):
    """Whether a run's summary line says it passed."""
    return summary.rstrip().endswith(("OK", "OK (command exit 0)"))


def tests(summary):
    """How many tests a summary line says ran, or None."""
    found = TESTS.search(summary or "")
    return int(found[1]) if found else None


def unique(failures):
    """Each failing test once, at its first failure."""
    seen = set()
    return [one for one in failures or [] if not (one["test"] in seen or seen.add(one["test"]))]


def outcome(log, reruns=(), now=None):
    """How a log's run ended: passed; unmeasured; flaky, where it failed and every rerun of its failures passed;
    failed; running, where the journal saw it begin and not end or it changed in the last WRITING seconds; or unknown,
    with no result recorded."""
    status = log.get("status")
    if status == 0: return "passed"
    if status == lane_results.UNMEASURED: return "unmeasured"
    if isinstance(status, int):
        return "flaky" if reruns and all(rerun.get("status") == 0 for rerun in reruns) else "failed"
    if log.get("running") or writing(log, now): return "running"
    return "unknown"


def writing(log, now=None):
    """Whether a log without a result is still being written: it is running, or it changed in the last WRITING seconds."""
    now = time.time() if now is None else now
    return bool(log.get("running") or now - (log.get("modified") or 0) < WRITING)


def kinds(lines, carry=None):
    """What kind each line is, and the state after the last, from carry, the state before the first (None at a log's
    start): [kind, block] for each, kind one of fail, suite-ok, suite-bad, summary, trace (a traceback or an
    exception), remote (a line from the Mac that ran it), beat (a heartbeat) or "", and block pass or failed for a
    line inside a suite that passed or failed, else None."""
    trace, block = carry or (False, None)
    found = []
    for line in lines:
        suite = LINE_SUITE.match(line)
        if suite: block = "pass" if suite[1] == "OK" else "failed"
        elif line.startswith("== ") or LINE_SUMMARY.match(line) or line.startswith("remote: "): block = None
        if line.startswith("Traceback"): trace = True
        elif trace and not line[:1].isspace(): trace = bool(LINE_EXCEPTION.match(line))
        kind = ("fail" if LINE_FAILED.match(line) else ("suite-ok" if suite[1] == "OK" else "suite-bad") if suite
                else "summary" if LINE_SUMMARY.match(line) else "trace" if trace or LINE_EXCEPTION.match(line)
                else ("beat" if line.startswith("remote: heartbeat ") else "remote") if line.startswith("remote: ") else "")
        if trace and LINE_EXCEPTION.match(line): trace = False
        found.append([kind, block])
    return found, (trace, block)


def runs(found):
    """kinds' lines as runs, [kind, block, count], for an answer to carry them in little room."""
    runs_ = []
    for kind, block in found:
        if runs_ and runs_[-1][0] == kind and runs_[-1][1] == block: runs_[-1][2] += 1
        else: runs_.append([kind, block, 1])
    return runs_


def carry_at(path, offset, found=None):
    """The state kinds takes before the line at offset of the log at path, from up to WARM bytes before it; found, the
    log's index, says where its lines start."""
    if offset <= 0: return None
    start = max(0, offset - WARM)
    if start and found and found["starts"]:
        at = bisect.bisect_left(found["starts"], start)
        start = found["starts"][at] if at < len(found["starts"]) and found["starts"][at] < offset else offset
    try:
        with open(path, "rb") as stream:
            stream.seek(start)
            text = stream.read(max(0, offset - start))
    except OSError: return None
    if start and not (found and found["starts"]): text = text[text.find(b"\n") + 1:] if b"\n" in text else b""
    return kinds(split(text.decode(errors="replace")))[1]


def split(text):
    """A stretch of a log's lines, as a page splits it: on each newline, with nothing after the last."""
    lines = text.split("\n")
    if lines and lines[-1] == "": lines.pop()
    return lines
