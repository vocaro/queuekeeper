"""The Logs tab: the queue's logs, newest first, each named by its round, commit and lane with how its run ended, and
one of them read in chunks of whole lines with an index of where its failures, suites and heartbeats are (the logs
view, queuekeeper.views.logs, which reads and judges them). present adds what the page says of them.

Every repository's logs are listed at once too (everywhere), each with its repository's name, and one of them is read
by that name and its own."""
from queuekeeper import views
from . import each
from queuekeeper_sections import now as words

TITLE, ORDER = "Logs", 100
TAB = False  # a page reached from a lane on the Activity tab, a failure or an entry, not a tab of its own
WORKER = "worker.log"
WHERE = ("offset", "before", "at", "line")  # what the page may say of where a chunk starts or ends, each a number


def number(query, key):
    try: return int(query[key])
    except ValueError: raise LookupError(f"{key} is a number" + ("" if key == "line" else " of bytes")) from None


def listed(repository):
    """The repository's logs (the logs view), each with what the core judges of it."""
    return views.logs(repository.root, journal=repository.events())["logs"]


def facts(repository, query):
    """The logs (the logs view); and with name, a chunk of that log, where the query says, with ask echoed so the page
    can tell which of its requests this answers."""
    name = query.get("name")
    if not name: return {"logs": listed(repository)}
    known = query.get("known")
    found = views.logs(repository.root, name, **{key: number(query, key) for key in WHERE if key in query},
                       find=query.get("find"), known=int(known) if known and known.isdigit() else None,
                       journal=repository.events())
    found.pop("schemaVersion")
    return {**found, "ask": query.get("ask")}


def everywhere(repositories, query):
    """Every repository's logs, newest first, each with its repository's name; and with name and repository, a
    chunk of that repository's log, as data gives it, with every repository's logs beside it."""
    found = each(repositories, listed)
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


# How the page marks a run by how it ended (its outcome): its tone, its glyph, and its words.
MARKS = {"passed": ("good", "✓", "passed"), "unmeasured": ("unknown", "?", "unmeasured"), "flaky": ("warn", "≈", "failed, then passed on rerun"),
         "failed": ("bad", "✕", None), "running": ("run", "◐", "running"), "unknown": ("plain", "·", "no result recorded")}
LANES = ("gate", "docs")  # the lanes listed first, in this order; the rest by name
# What the queue's own lanes are for; any other lane is a project's own command, by the name it gave it.
MEANING = {"gate": "the tests every entry must pass", "docs": "documentation checks",
           "pre-push": "the check before a push", "carry": "a check after carrying a change over"}


def mark(log):
    tone, glyph, said = MARKS[log.get("outcome") or "unknown"]
    return {"tone": tone, "glyph": glyph, "said": said or f"exited {log.get('status')}"}


def lane_order(lane):
    return (LANES.index(lane) if lane in LANES else len(LANES), lane.lower(), lane)


def row(log, label, several):
    """A log as a row of the list: its mark, label, what it took or its size, and its title."""
    found = mark(log)
    if record := log.get("isolation"): label += " · " + words.environment(record)
    return {**log, "mark": found, "label": label, "meta": words.span(log["seconds"]) if words.number(log.get("seconds")) else words.size(log.get("size")),
            "title": (f"{log.get('repository')} · " if several else "") + f"{log['name']} · {found['said']}"}


def lane_option(lane, logs, several):
    owners = list(dict.fromkeys(log["repository"] for log in logs if log.get("lane") == lane and log.get("repository")))
    said = MEANING.get(lane) or (MEANING["carry"] if lane.startswith("carry-") and lane[6:].isdigit() else None)
    return {"value": lane, "text": lane + (f" · {said}" if said else "") + (
                f" ({f'{len(owners)} repositories' if len(owners) > 2 else ', '.join(owners)})" if several and owners else ""),
            "title": said or ("A lane these projects define in their queuekeeper.json" if len(owners) > 1
                              else f"A lane {owners[0] if owners else 'this project'} defines in its queuekeeper.json")}


def browse(logs, several):
    """The list of logs as the page shows it: the worker logs; each round's logs, newest round first, its lanes in
    order and its gate's reruns beneath its gate; the logs of no round; and the lanes to choose among."""
    groups, other, workers = {}, [], []
    for log in logs:
        if log["name"] == WORKER: workers.append(row(log, WORKER, several))
        elif not log.get("round"): other.append(row(log, log["name"], several))
        else: groups.setdefault((log.get("repository"), log["round"], log["commit"]), []).append(log)
    rounds = []
    for (repository, round_, commit), found in sorted(groups.items(), key=lambda item: item[0][1], reverse=True):
        reruns = sorted((log for log in found if log["lane"] == "rerun"), key=lambda log: (log["test"], log["attempt"]))
        main = []
        for log in sorted((log for log in found if log["lane"] != "rerun"), key=lambda log: lane_order(log["lane"])):
            own = reruns if log["lane"] == "gate" else []
            one = row(log, log["lane"], several)
            if own:
                passed = sum(rerun.get("outcome") == "passed" for rerun in own)
                one["reruns"] = [row(rerun, f"rerun {rerun['test']}.{rerun['attempt']}", several) for rerun in own]
                one["rerunSaid"] = (f"{words.plural(len(own), 'rerun')} of {words.plural(len({rerun['test'] for rerun in own}), 'test')} · "
                                    + ("all passed" if passed == len(own) else f"{passed} passed"))
            main.append(one)
        rounds.append({"repository": repository, "round": round_, "commit": commit, "at": found[0].get("at"), "logs": main})
    lanes = sorted({log["lane"] for log in logs if log.get("lane") and log["lane"] != "rerun"}, key=lane_order)
    return {"workers": workers, "workersSaid": words.plural(len(workers), "worker log"), "rounds": rounds, "other": other,
            "lanes": [lane_option(lane, logs, several) for lane in lanes]}


def header(answer):
    """What ran, how it ended and where, for the log being read."""
    log, count, failed, lines = answer["log"], answer.get("tests"), len(answer.get("failures") or ()), answer.get("lines")
    facts_ = [["Mac", log.get("mac") or "this Mac"] if log.get("lane") and log["lane"] != "rerun" and isinstance(log.get("status"), int) else None,
              ["Took", words.span(log["seconds"])] if words.number(log.get("seconds")) else None,
              ["Tests", f"{count:,}" + (f", {failed} failed" if failed else "")] if count is not None else None,
              ["Size", words.size(answer.get("size") or log.get("size") or 0) + (f", {lines:,} lines" if lines is not None else "")]]
    if record := log.get("isolation"): facts_.append(["Environment", words.environment(record, timings=True)])
    return {"title": f"rerun {log['test']}.{log['attempt']}" if log.get("lane") == "rerun" else log.get("lane") or log["name"],
            "mark": mark(log) if log.get("round") or isinstance(log.get("status"), int) else None,
            "at": log.get("at"), "commit": log.get("commit"), "facts": [one for one in facts_ if one]}


def failures(tests):
    """Each failing test with its reason, the way to its line, and what its reruns found; None without one."""
    if not tests: return None
    items = []
    for failure in tests:
        own, passed = failure["reruns"], failure["passed"]
        items.append({**{key: failure[key] for key in ("test", "line", "offset", "reason", "flaky") if key in failure},
                      "go": f"Go to line {failure['line']:,}",
                      "then": (f"{words.plural(own, 'rerun')}: " + ("passed every time" if passed == own else f"{passed} passed, {own - passed} failed") + ". ") if own else "",
                      "recorded": {"issue": words.issue(failure["issue"]) if failure["issue"] else None} if failure["recorded"] else None,
                      "said": bool(own) or failure["recorded"]})
    every = all(failure["flaky"] for failure in tests)
    return {"count": words.plural(len(tests), "test") + (", each passed on rerun" if every else ""), "items": items}


def overview(answer):
    """The words for the bar of the whole log, for a log of 200 lines or more; None for a shorter one."""
    if (answer.get("lines") or 0) < 200: return None
    fails = answer.get("failing") or []
    return {"label": f"{answer['lines']:,} lines" + (", failures at lines " + ", ".join(f"{line:,}" for line in fails[:5]) if fails else "")}


def present(answer, several=False):
    """answer as the page draws it: its list (browse) with each log's mark and words, and with name the log's header,
    failures, overview and notes."""
    logs = answer["logs"]
    said = {**answer, "browse": browse(logs, several),
            "empty": "No queue has logs yet." if several else "The queue has no logs yet.", "noMatch": "No log matches.",
            "unreadSaid": [f"{one['repository']} cannot be read: {one['error']}" for one in answer.get("unread") or []]}
    if not answer.get("name"): return said
    size = words.size(answer["size"])
    still = answer["writing"]
    return {**said, "header": header(answer), "failures": failures(answer["failures"]), "overview": overview(answer),
            "reading": f"{size}, reading…",
            "note": f"{size}, still being written; it follows new lines while you are at the bottom" if still else f"{size}, up to date"}
