"""The queue's logs as a UI reads them: the logs in its logs folder and its worker.log, newest first, each with what
its name and the journal say of it and how its run ended; and one of them read in chunks of whole lines, with what
the core judges of the stretch read (each line's kind) and of the whole log (its tests, its failures and their
reruns, where it failed, and whether it is still being written).

Only a file in the queue's own logs folder, or its worker.log, is read, by a name with no folder in it. The views
(queuekeeper.views.logs) answer from here; these are judgments, not words."""
import bisect
import os
import stat
import time

from . import farm, lane_results, log_index, trends

MOST, TAIL, CHUNK, BACK = 100, 64 << 10, 256 << 10, 8 << 10
WORKER = "worker.log"
MATCHES = 2000
FOUND = {}  # (path, size, text) -> matches, at most log_index.KEPT of them


def listing(directory, most=MOST):
    """The logs of the queue in directory: the newest most (every one for None) in its logs folder, after its
    worker.log, each with its name, size and when it last changed."""
    found, logs = [], directory / "logs"
    try: names = os.listdir(logs)
    except OSError: names = []
    for name in names:
        try: status = os.lstat(logs / name)
        except OSError: continue
        if stat.S_ISREG(status.st_mode) and not name.startswith("."):
            found.append({"name": name, "size": status.st_size, "modified": status.st_mtime})
    found = sorted(found, key=lambda log: log["modified"], reverse=True)[:most]
    try:
        status = os.lstat(directory / WORKER)
        if stat.S_ISREG(status.st_mode): found.insert(0, {"name": WORKER, "size": status.st_size, "modified": status.st_mtime})
    except OSError: pass
    return found


def described(directory, found, journal, now=None):
    """found, each log with what its name and the journal say of it: its round, commit and lane, and, for a lane
    run the journal saw end, its status, seconds and Mac (None for this Mac), and running for one it saw begin and
    not end; a rerun says which failed test it reran and which try it was, and whether it passed by its own summary
    line; and each, what the core judges of it (judged)."""
    ended, began = {}, set()
    for event in journal:
        if event["kind"] == "gate.ended" and isinstance(event.get("log"), str): ended[os.path.basename(event["log"])] = event
        if event["kind"] in ("gate.began", "gate.ended"):
            (began.add if event["kind"] == "gate.began" else began.discard)(f"{event.get('round')}-{event.get('lane')}.log")
    names = {}
    if ended:
        try: names = {mac["ssh"]: mac["name"] for mac in farm.read()}
        except Exception:  # noqa: BLE001 - a farm list that cannot be read leaves each Mac as the journal names it
            names = {}
    for log in found:
        said = log_index.named(log["name"])
        if not said and log["name"] in ended and ended[log["name"]].get("isolation"):
            said = {"lane": ended[log["name"]].get("lane")}
        if not said: continue
        log.update(said)
        if log["lane"] == "rerun":
            summary = (log_index.index(directory / "logs" / log["name"], log["size"]) or {}).get("summary")
            if summary: log["status"] = 0 if log_index.passed(summary) else 1
        if log["name"] in began: log["running"] = True
        event = ended.get(log["name"])
        if event:
            log.update(**trends.gate_result(event), seconds=event.get("seconds"), mac=trends.gate_mac(event, names),
                       ended=event.get("time"))
    return judged(found, now)


def judged(logs, now=None):
    """logs, each with what the core judges of it: outcome (log_index.outcome, a gate's by its reruns), failed,
    whether its run ended with a failing status, flaky or not, and at, when its round began."""
    now = time.time() if now is None else now
    for log in logs:
        own = reruns_of(logs, log)
        log.update(outcome=log_index.outcome(log, own, now),
                   failed=isinstance(log.get("status"), int) and log["status"] not in (0, lane_results.UNMEASURED))
        if log.get("round"): log["at"] = log_index.round_time(log["round"])
    return logs


def reruns_of(logs, log):
    """The reruns among logs of a gate log's failed tests, by test and try; none for another log."""
    if log.get("lane") != "gate": return []
    own = [other for other in logs if other.get("lane") == "rerun" and other.get("round") == log["round"]
           and other.get("commit") == log["commit"]]
    return sorted(own, key=lambda other: (other["test"], other["attempt"]))


def flaky(journal, log):
    """The tests the journal recorded flaky for log's commit, the full commit or the short one its name gives, each
    with its record's issue: {test: issue}."""
    if not log.get("commit"): return {}
    return {event["test"]: event.get("issue") for event in journal if event["kind"] == "test.flaky"
            and isinstance(event.get("test"), str) and str(event.get("commit", "")).startswith(log["commit"])}


def path_of(directory, name):
    """The log named name of the queue in directory, and its size, or a LookupError for a name that is none of the
    queue's logs."""
    if not name or os.path.basename(name) != name or name.startswith("."): raise LookupError(f"{name!r} names no log")
    path = directory / WORKER if name == WORKER else directory / "logs" / name
    try: status = os.lstat(path)
    except OSError: raise LookupError(f"the queue has no log named {name}") from None
    if not stat.S_ISREG(status.st_mode): raise LookupError(f"{name} is not a log file")
    return path, status.st_size


def line_start(found, offset):
    """The start of the line holding offset, and its number from 1, by the index found; offset itself and None
    without one."""
    if not found or not found["starts"]: return offset, (1 if offset == 0 else None)
    at = max(0, bisect.bisect_right(found["starts"], offset) - 1)
    return found["starts"][at], at + 1


def aligned(found, offset):
    """offset moved back to the start of its line, unless that line starts more than BACK before it."""
    start = line_start(found, offset)[0]
    return start if offset - start <= BACK else offset


def matches(path, size, text):
    """Each line of the log holding text, ignoring case, as [line, offset], at most MATCHES of them, and how many
    there are."""
    key = (path, size, text.lower())
    if key in FOUND: return FOUND[key]
    wanted, lines, count = text.lower().encode(), [], 0
    with open(path, "rb") as stream:
        offset = 0
        for number, line in enumerate(stream, 1):
            if wanted in line.lower():
                count += 1
                if len(lines) < MATCHES: lines.append([number, offset])
            offset += len(line)
    return log_index.remember(FOUND, key, {"text": text, "lines": lines, "count": count})


def failures(found, reruns, recorded):
    """Each failing test of the log indexed as found, once, with its line, offset and reason, and what the core judges
    of it: reruns and passed, how many reruns of it ran and passed; flaky, whether it ran again and passed every time;
    recorded, whether the journal recorded it flaky for this commit; and issue, that record's issue."""
    items = []
    for number, failure in enumerate(log_index.unique((found or {}).get("failures")), 1):
        own = [rerun for rerun in reruns if rerun.get("test") == number]
        passed = sum(rerun.get("status") == 0 for rerun in own)
        items.append({**failure, "reruns": len(own), "passed": passed, "flaky": bool(own) and passed == len(own),
                      "recorded": failure["test"] in recorded, "issue": recorded.get(failure["test"])})
    return items


def read(directory, journal, name, offset=None, before=None, at=None, line=None, find=None, known=None, now=None):
    """A chunk of the log name of the queue in directory, with every log beside it (logs). The chunk starts at offset
    when given, ends at before, starts BACK before at or before the start of line number line, or is otherwise the
    log's last TAIL bytes. All but offset start where a line does, unless that line is longer than BACK, and a chunk
    cut at CHUNK ends where a line does. With the log's index (index) unless known is the size the reader already has
    it for, and with find's matches (found).

    Beside it, what the core judges: the log's own row (log); its reruns and the tests the journal recorded flaky for
    its commit (flaky, {test: issue}); kinds, each line's kind (log_index.kinds) as runs; and of the whole log, lines,
    tests (how many its summary says ran), failures (failures), failing (the lines where a test or suite failed) and
    writing, whether it is still being written."""
    now = time.time() if now is None else now
    logs = described(directory, listing(directory), journal, now)
    path, size = path_of(directory, name)
    found = log_index.index(path, size)
    end = size
    if offset is not None: offset = min(max(0, offset), size)
    elif before is not None:
        end = min(max(0, before), size)
        offset = aligned(found, max(0, end - CHUNK))
        if offset == end and end: offset = aligned(found, end - 1)
    elif at is not None: offset = aligned(found, max(0, min(at, size) - BACK))
    elif line is not None and found and found["starts"]:
        start = found["starts"][min(max(1, line), len(found["starts"])) - 1]
        offset = aligned(found, max(0, start - BACK))
    else:
        offset = aligned(found, max(0, size - TAIL))
    with open(path, "rb") as stream:
        stream.seek(offset)
        chunk = stream.read(min(CHUNK, end - offset))
    if end == size and len(chunk) == CHUNK and b"\n" in chunk[:-1]: chunk = chunk[:chunk.rindex(b"\n") + 1]
    text = chunk.decode(errors="replace")
    carry = log_index.carry_at(path, offset, found)
    log = next((one for one in logs if one["name"] == name), None)
    if log is None:
        # An entry can link to an older attempt beyond the list window.
        log = described(directory, [{"name": name, "size": size, "modified": path.stat().st_mtime}], journal, now)[0]
    reruns = reruns_of(logs, log)
    recorded = flaky(journal, log) if log.get("round") else {}
    answer = {"name": name, "size": size, "offset": offset, "next": offset + len(chunk), "line": line_start(found, offset)[1],
              "text": text, "path": str(path), "logs": logs, "log": log, "reruns": reruns, "flaky": recorded,
              "kinds": log_index.runs(log_index.kinds(log_index.split(text), tuple(carry) if carry else None)[0]),
              "lines": found["lines"] if found else None, "tests": log_index.tests((found or {}).get("summary")),
              "failures": failures(found, reruns, recorded),
              "failing": [number for number, kind in (found or {}).get("marks") or [] if kind in ("fail", "failed")],
              "writing": log.get("status") is None and log_index.writing(log, now)}
    if found and known != found["size"]:
        answer["index"] = {key: found[key] for key in ("lines", "marks", "failures", "summary", "size")}
    if find: answer["found"] = matches(path, size, find[:200])
    return answer
