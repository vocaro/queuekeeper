"""The Logs tab: the queue's logs, newest first, each named by its round, commit and lane with how its run ended, and
one of them read in chunks of whole lines with an index of where its failures, suites and heartbeats are.

Every repository's logs are listed at once too (everywhere), each with its repository's name, and one of them is read
by that name and its own.

Only a file in the queue's own logs folder, or its worker.log, is read, by a name with no folder in it."""
import bisect
import os
import stat
import time

from queuekeeper import farm, lane_results, log_index, trends
from . import each
from .. import now as words

TITLE, ORDER = "Logs", 100
TAB = False  # a page reached from a lane on the Activity tab, a failure or an entry, not a tab of its own
MOST, TAIL, CHUNK, BACK = 100, 64 << 10, 256 << 10, 8 << 10
WORKER = "worker.log"
MATCHES, KEPT = 2000, 16
INDEXED = log_index.INDEXED
CACHE = log_index.CACHE  # each log's index, as log_index keeps it
FOUND = {}  # (path, size, mtime, text) -> matches, at most KEPT of them
index = log_index.index
remember = log_index.remember


def listing(repository):
    found = []
    try: names = os.listdir(repository.logs)
    except OSError: names = []
    for name in names:
        try: status = os.lstat(repository.logs / name)
        except OSError: continue
        if stat.S_ISREG(status.st_mode) and not name.startswith("."):
            found.append({"name": name, "size": status.st_size, "modified": status.st_mtime})
    found = sorted(found, key=lambda log: log["modified"], reverse=True)[:MOST]
    try:
        status = os.lstat(repository.directory / WORKER)
        if stat.S_ISREG(status.st_mode): found.insert(0, {"name": WORKER, "size": status.st_size, "modified": status.st_mtime})
    except OSError: pass
    return found


def described(repository, found):
    """found, each log with what its name and the journal say of it: its round, commit and lane, and, for a lane
    run the journal saw end, its status, seconds and Mac (None for this Mac), and running for one it saw begin and
    not end; a rerun says which failed test it
    reran and which try it was, and whether it passed by its own summary line."""
    ended, began = {}, set()
    for event in repository.events():
        if event["kind"] == "gate.ended" and isinstance(event.get("log"), str): ended[os.path.basename(event["log"])] = event
        if event["kind"] in ("gate.began", "gate.ended"):
            (began.add if event["kind"] == "gate.began" else began.discard)(f"{event.get('round')}-{event.get('lane')}.log")
    if ended:
        try: names = {mac["ssh"]: mac["name"] for mac in farm.read()}
        except Exception:  # noqa: BLE001 - a farm list that cannot be read leaves each Mac as the journal names it
            names = {}
        mac_name = trends.mac_name
    for log in found:
        said = log_index.named(log["name"])
        if not said: continue
        log.update(said)
        if log["lane"] == "rerun":
            summary = (index(repository.logs / log["name"], log["size"]) or {}).get("summary")
            if summary: log["status"] = 0 if log_index.passed(summary) else 1
        if log["name"] in began: log["running"] = True
        event = ended.get(log["name"])
        if event:
            log.update(status=event.get("status"), seconds=event.get("seconds"), mac=mac_name(event.get("mac"), names),
                       ended=event.get("time"))
    return found


def path_of(repository, name):
    """The log named name, or a LookupError for a name that is none of the queue's logs."""
    if not name or os.path.basename(name) != name or name.startswith("."): raise LookupError(f"{name!r} names no log")
    path = repository.directory / WORKER if name == WORKER else repository.logs / name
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


def matches(path, size, text, found):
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
    return remember(FOUND, key, {"text": text, "lines": lines, "count": count})


def number(query, key):
    try: return int(query[key])
    except ValueError: raise LookupError(f"{key} is a number" + ("" if key == "line" else " of bytes")) from None


def facts(repository, query):
    """The logs; and with name, a chunk of that log. The chunk starts at offset when given, ends at before, starts
    BACK before at or before the start of line number line, or is otherwise the log's last TAIL bytes. All but
    offset start where a line does, unless that line is longer than BACK, and a chunk cut at CHUNK ends where a
    line does. With the log's index unless known gives the size the page already has it for, with find's matches,
    and with ask echoed so the page can tell which of its requests this answers."""
    logs = described(repository, listing(repository))
    name = query.get("name")
    if not name: return {"logs": logs}
    path, size = path_of(repository, name)
    found = index(path, size)
    end = size
    if "offset" in query: offset = min(max(0, number(query, "offset")), size)
    elif "before" in query:
        end = min(max(0, number(query, "before")), size)
        offset = aligned(found, max(0, end - CHUNK))
        if offset == end and end: offset = aligned(found, end - 1)
    elif "at" in query: offset = aligned(found, max(0, min(number(query, "at"), size) - BACK))
    elif "line" in query and found and found["starts"]:
        at = found["starts"][min(max(1, number(query, "line")), len(found["starts"])) - 1]
        offset = aligned(found, max(0, at - BACK))
    else:
        offset = aligned(found, max(0, size - TAIL))
    with open(path, "rb") as stream:
        stream.seek(offset)
        chunk = stream.read(min(CHUNK, end - offset))
    if end == size and len(chunk) == CHUNK and b"\n" in chunk[:-1]: chunk = chunk[:chunk.rindex(b"\n") + 1]
    answer = {"name": name, "size": size, "offset": offset, "next": offset + len(chunk), "line": line_start(found, offset)[1],
              "text": chunk.decode(errors="replace"), "path": str(path), "ask": query.get("ask"), "logs": logs,
              "log": next((log for log in logs if log["name"] == name), {"name": name, "size": size}), "reruns": [], "flaky": {},
              "carry": log_index.carry_at(path, offset, found), "whole": found}
    if found and query.get("known") != str(found["size"]):
        answer["index"] = {key: found[key] for key in ("lines", "marks", "failures", "summary", "size")}
    if query.get("find"): answer["found"] = matches(path, size, query["find"][:200], found)
    log = answer["log"]
    if log.get("round"):
        answer["reruns"] = [other for other in logs if other.get("lane") == "rerun" and other.get("round") == log["round"]
                            and other.get("commit") == log["commit"]]
        answer["flaky"] = {event["test"]: event.get("issue") for event in repository.events() if event["kind"] == "test.flaky"
                           and isinstance(event.get("test"), str) and str(event.get("commit", "")).startswith(log["commit"])}
    return answer


def everywhere(repositories, query):
    """Every repository's logs, newest first, each with its repository's name; and with name and repository, a
    chunk of that repository's log, as data gives it, with every repository's logs beside it."""
    found = each(repositories, lambda repository: described(repository, listing(repository)))
    logs = sorted(({**log, "repository": name} for name, listed, _ in found for log in listed or []),
                  key=lambda log: (log["name"] != WORKER, -log["modified"]))
    unread = [{"repository": name, "error": why} for name, listed, why in found if listed is None]
    if not query.get("name"): return present({"logs": logs, "unread": unread}, several=True)
    name = query.get("repository")
    if name not in repositories: raise LookupError(f"no repository is named {name}" if name else "a log is named with its repository")
    answer = facts(repositories[name], query)
    return present({**answer, "repository": name, "log": {**answer["log"], "repository": name},
            "reruns": [{**log, "repository": name} for log in answer["reruns"]], "logs": logs, "unread": unread}, several=True)


def data(repository, query):
    return present(facts(repository, query))


# How the page marks a run by how it ended (log_index.outcome): its tone, its glyph, and its words.
MARKS = {"passed": ("good", "✓", "passed"), "unmeasured": ("unknown", "?", "unmeasured"), "flaky": ("warn", "≈", "failed, then passed on rerun"),
         "failed": ("bad", "✕", None), "running": ("run", "◐", "running"), "unknown": ("plain", "·", "no result recorded")}
LANES = ("gate", "docs")  # the lanes listed first, in this order; the rest by name
# What the queue's own lanes are for; any other lane is a project's own command, by the name it gave it.
MEANING = {"gate": "the tests every entry must pass", "docs": "documentation checks",
           "pre-push": "the check before a push", "carry": "a check after carrying a change over"}


def mark(log, reruns=(), now=None):
    tone, glyph, said = MARKS[log_index.outcome(log, reruns, now)]
    return {"tone": tone, "glyph": glyph, "said": said or f"exited {log.get('status')}"}


def lane_order(lane):
    return (LANES.index(lane) if lane in LANES else len(LANES), lane.lower(), lane)


def row(log, label, several, reruns=(), now=None):
    """A log as a row of the list: its mark, label, what it took or its size, and its title."""
    found = mark(log, reruns, now)
    return {**log, "mark": found, "label": label, "meta": words.span(log["seconds"]) if words.number(log.get("seconds")) else words.size(log.get("size")),
            "title": (f"{log.get('repository')} · " if several else "") + f"{log['name']} · {found['said']}",
            "failed": isinstance(log.get("status"), int) and log["status"] not in (0, lane_results.UNMEASURED)}


def lane_option(lane, logs, several):
    owners = list(dict.fromkeys(log["repository"] for log in logs if log.get("lane") == lane and log.get("repository")))
    said = MEANING.get(lane) or (MEANING["carry"] if lane.startswith("carry-") and lane[6:].isdigit() else None)
    return {"value": lane, "text": lane + (f" · {said}" if said else "") + (
                f" ({f'{len(owners)} repositories' if len(owners) > 2 else ', '.join(owners)})" if several and owners else ""),
            "title": said or ("A lane these projects define in their queuekeeper.json" if len(owners) > 1
                              else f"A lane {owners[0] if owners else 'this project'} defines in its queuekeeper.json")}


def browse(logs, several, now=None):
    """The list of logs as the page shows it: the worker logs; each round's logs, newest round first, its lanes in
    order and its gate's reruns beneath its gate; the logs of no round; and the lanes to choose among."""
    groups, other, workers = {}, [], []
    for log in logs:
        if log["name"] == WORKER: workers.append(row(log, WORKER, several, now=now))
        elif not log.get("round"): other.append(row(log, log["name"], several, now=now))
        else: groups.setdefault((log.get("repository"), log["round"], log["commit"]), []).append(log)
    rounds = []
    for (repository, round_, commit), found in sorted(groups.items(), key=lambda item: item[0][1], reverse=True):
        reruns = sorted((log for log in found if log["lane"] == "rerun"), key=lambda log: (log["test"], log["attempt"]))
        main = []
        for log in sorted((log for log in found if log["lane"] != "rerun"), key=lambda log: lane_order(log["lane"])):
            own = reruns if log["lane"] == "gate" else []
            one = row(log, log["lane"], several, own, now)
            if own:
                passed = sum(rerun.get("status") == 0 for rerun in own)
                one["reruns"] = [row(rerun, f"rerun {rerun['test']}.{rerun['attempt']}", several, now=now) for rerun in own]
                one["rerunSaid"] = (f"{words.plural(len(own), 'rerun')} of {words.plural(len({rerun['test'] for rerun in own}), 'test')} · "
                                    + ("all passed" if passed == len(own) else f"{passed} passed"))
            main.append(one)
        rounds.append({"repository": repository, "round": round_, "commit": commit, "at": log_index.round_time(round_), "logs": main})
    lanes = sorted({log["lane"] for log in logs if log.get("lane") and log["lane"] != "rerun"}, key=lane_order)
    return {"workers": workers, "workersSaid": words.plural(len(workers), "worker log"), "rounds": rounds, "other": other,
            "lanes": [lane_option(lane, logs, several) for lane in lanes]}


def header(answer, found, now=None):
    """What ran, how it ended and where, for the log being read."""
    log = answer["log"]
    summary = (found or {}).get("summary")
    count, failed = log_index.tests(summary), len(log_index.unique((found or {}).get("failures")))
    facts_ = [["Mac", log.get("mac") or trends.THIS_MAC] if log.get("lane") and log["lane"] != "rerun" and isinstance(log.get("status"), int) else None,
              ["Took", words.span(log["seconds"])] if words.number(log.get("seconds")) else None,
              ["Tests", f"{count:,}" + (f", {failed} failed" if failed else "")] if count is not None else None,
              ["Size", words.size(answer.get("size") or log.get("size") or 0) + (f", {found['lines']:,} lines" if found else "")]]
    return {"title": f"rerun {log['test']}.{log['attempt']}" if log.get("lane") == "rerun" else log.get("lane") or log["name"],
            "mark": mark(log, answer.get("reruns") or (), now) if log.get("round") or isinstance(log.get("status"), int) else None,
            "at": log_index.round_time(log.get("round")), "commit": log.get("commit"), "facts": [one for one in facts_ if one]}


def failures(found, reruns, flaky):
    """Each failing test with its reason, the way to its line, and what its reruns found; None without one."""
    tests = log_index.unique((found or {}).get("failures"))
    if not tests: return None
    items, every = [], True
    for number, failure in enumerate(tests, 1):
        own = [rerun for rerun in reruns or [] if rerun.get("test") == number]
        passed = sum(rerun.get("status") == 0 for rerun in own)
        every = every and bool(own) and passed == len(own)
        recorded = failure["test"] in (flaky or {})
        items.append({**failure, "go": f"Go to line {failure['line']:,}", "flaky": bool(own) and passed == len(own),
                      "then": (f"{words.plural(len(own), 'rerun')}: " + ("passed every time" if passed == len(own) else f"{passed} passed, {len(own) - passed} failed") + ". ") if own else "",
                      "recorded": {"issue": words.issue(flaky[failure["test"]]) if flaky[failure["test"]] else None} if recorded else None,
                      "said": bool(own) or recorded})
    return {"count": words.plural(len(tests), "test") + (", each passed on rerun" if every else ""), "items": items}


def overview(found):
    """The words for the bar of the whole log, for a log of 200 lines or more; None for a shorter one."""
    if not found or found["lines"] < 200: return None
    fails = [line for line, kind in found["marks"] if kind in ("fail", "failed")]
    return {"label": f"{found['lines']:,} lines" + (", failures at lines " + ", ".join(f"{line:,}" for line in fails[:5]) if fails else "")}


def present(answer, several=False, now=None):
    """answer as the page draws it: its list (browse) with each log's mark and words, and with name the log's header,
    failures, overview, notes and each of its lines' kinds (log_index.kinds), as runs."""
    now = time.time() if now is None else now
    logs = answer["logs"]
    said = {**answer, "browse": browse(logs, several, now),
            "empty": "No queue has logs yet." if several else "The queue has no logs yet.", "noMatch": "No log matches.",
            "unreadSaid": [f"{one['repository']} cannot be read: {one['error']}" for one in answer.get("unread") or []]}
    if not answer.get("name"): return said
    found = said.pop("whole", None) or answer.get("index")
    lines, _ = log_index.kinds(log_index.split(answer["text"]), tuple(answer["carry"]) if answer.get("carry") else None)
    said.pop("carry", None)
    log, size = answer["log"], words.size(answer["size"])
    still = log.get("status") is None and log_index.writing(log, now)
    return {**said, "kinds": log_index.runs(lines), "header": header(answer, found, now),
            "failures": failures(found, answer.get("reruns"), answer.get("flaky")), "overview": overview(found),
            "reading": f"{size}, reading…",
            "note": f"{size}, still being written; it follows new lines while you are at the bottom" if still else f"{size}, up to date"}
