"""`qk queue activity`, `qk queue log-summary` and `qk queue trends`: the core's judgments of what the queue did
(round_feed), a lane's log (log_index) and its figures over time (trends), printed for a program or a person with no
dashboard running (vocaro/queuekeeper#505).

The JSON is the core's own answer, with none of the dashboard's wording: the activity and trends views'
(views.activity, views.trends), so that these commands, `qk view` and the dashboard give one answer. The text is plain
sentences from it, which `qk view activity` and `qk view trends` print too."""
import json
import os
import sys
import time

from . import events, log_index, round_feed, trends, views

SCHEMA = 1
LISTED = 30  # the logs `qk queue log-summary` lists when no log is named, newest first


def activity_answer(journal, now, rounds=round_feed.ROUNDS):
    """The activity view (views.activity): {schemaVersion, rounds, total: the rounds the journal holds, feed: the last
    rounds and the notices among them, newest first (round_feed.feed)}."""
    return views.activity(None, rounds, journal=journal, now=now)


def ago(seconds):
    seconds = int(seconds)
    if seconds < 90: return f"{seconds}s"
    if seconds < 5400: return f"{round(seconds / 60)}m"
    return f"{seconds / 3600:.1f}h"


def clock(at): return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


def row_lines(one):
    """A feed row as lines of plain words."""
    if one["kind"] == "notice":
        return [f"{clock(one['time'])}  {one['notice']}" + (f" by {one['by']}" if one.get("by") else "")
                + (f": {one['why']}" if one.get("why") else "") + (f" (was held {one['was']})" if one.get("was") else "")]
    came = "came back" if one["cameBack"] else "landed" if one["landed"] else "tested"
    lines = [f"{clock(one['time'])}  round {one['round']} at {(one.get('head') or '?')[:12]}: {came}"]
    for entry in one["entries"]:
        lines.append(f"    {entry['id']} {entry['state']}: {entry.get('subject') or entry.get('branch') or ''}"
                     + (f" -> {entry['landedAs'][:12]}" if entry.get("landedAs") else "")
                     + (f" ({entry['why']})" if entry.get("why") else ""))
    for lane in one["lanes"]:
        how = "running" if lane.get("status") is None else "passed" if lane["status"] == 0 else f"exited {lane['status']}"
        took = f", {ago(lane['seconds'])}" if isinstance(lane.get("seconds"), (int, float)) else ""
        role = f"{lane['role']} " if lane.get("role") not in (None, "batch") else ""
        lines.append(f"    {role}{lane.get('lane')}: {how}{took}" + (f" ({lane['log']})" if lane.get("log") else ""))
    for flake in one["flaky"]: lines.append(f"    flaky: {flake.get('test')}" + (f" (#{flake['issue']})" if flake.get("issue") else ""))
    return lines


def activity(root, as_json=False, rounds=round_feed.ROUNDS, out=print):
    """`qk queue activity`: the round feed (round_feed.feed) as JSON or as words, newest first."""
    from . import merge_queue
    answer = activity_answer(events.read(merge_queue.Queue(root).directory), time.time(), rounds)
    if as_json: out(json.dumps(answer, indent=2))
    elif not answer["feed"]: out("No round has run yet.")
    else:
        for one in answer["feed"]:
            for line in row_lines(one): out(line)
        if answer["total"] > sum(one["kind"] == "round" for one in answer["feed"]):
            out(f"({answer['total']} rounds in the journal; --rounds N shows more)")
    return 0


def log_answer(logs, name, directory, journal, now=None):
    """The judgments for the log called name among logs (queue_logs.described): how its run ended (its outcome), its
    failing tests each with its line and the first line of its reason (queue_logs.failures), its tests' count and
    summary and, for a gate log, its reruns and whether each failed test passed on rerun. A LookupError for a name
    that is no log."""
    from . import queue_logs
    log = next((one for one in logs if one["name"] == name), None)
    if log is None: raise LookupError(f"the queue has no log named {name}")
    path, _ = queue_logs.path_of(directory, name)
    found = log_index.index(path, log["size"])
    reruns = queue_logs.reruns_of(logs, log)
    failures = [{"test": failure["test"], "line": failure["line"], "reason": failure.get("reason"), "reruns": failure["reruns"],
                 "passedOnRerun": failure["flaky"], "recordedFlaky": failure["recorded"]}
                for failure in queue_logs.failures(found, reruns, queue_logs.flaky(journal, log))]
    summary = (found or {}).get("summary")
    return {"schemaVersion": SCHEMA, "name": name, "round": log.get("round"), "commit": log.get("commit"), "lane": log.get("lane"),
            **trends.gate_result(log), "seconds": log.get("seconds"), "mac": log.get("mac"),
            "outcome": log["outcome"], "size": log["size"], "lines": (found or {}).get("lines"),
            "indexed": found is not None, "summary": summary, "tests": log_index.tests(summary), "failures": failures,
            "reruns": [{"name": one["name"], "test": one["test"], "attempt": one["attempt"], "status": one.get("status")} for one in reruns]}


def log_lines(answer):
    said = {"passed": "passed", "unmeasured": "ended unmeasured", "flaky": "failed, then passed on rerun",
            "failed": f"failed (exit {answer['status']})", "running": "running", "unknown": "has no result recorded"}[answer["outcome"]]
    lines = [f"{answer['name']}: {said}" + (f" in {ago(answer['seconds'])}" if isinstance(answer.get("seconds"), (int, float)) else "")]
    if answer["summary"]: lines.append(f"  {answer['summary']}")
    if not answer["indexed"]: lines.append("  too large to index: no failures are listed")
    for failure in answer["failures"]:
        then = (f"; {failure['reruns']} rerun(s), " + ("all passed" if failure["passedOnRerun"] else "not all passed")) if failure["reruns"] else ""
        lines.append(f"  failed: {failure['test']} (line {failure['line']}){then}" + (f"\n    {failure['reason']}" if failure.get("reason") else ""))
    return lines


def log(root, name=None, as_json=False, out=print):
    """`qk queue log-summary [NAME]`: how a queue log's run ended and its failures (log_index), or, with no NAME, how each
    recent log's run ended. Exit 1 for a name that is no log."""
    from . import merge_queue, queue_logs
    directory, now = merge_queue.Queue(root).directory, time.time()
    journal = events.read(directory)
    logs = queue_logs.described(directory, queue_logs.listing(directory, None), journal, now)
    if name is None:
        shown = [{"name": one["name"], "round": one.get("round"), "lane": one.get("lane"),
                  "outcome": one["outcome"] if one.get("round") else None} for one in logs[:LISTED]]
        if as_json: out(json.dumps({"schemaVersion": SCHEMA, "logs": shown}, indent=2))
        else:
            for one in shown: out(f"{one['name']}: {one['outcome'] or 'not a lane log'}")
        return 0
    try:
        if os.path.basename(name) != name: raise LookupError(f"{name!r} names no log")
        answer = log_answer(logs, name, directory, journal, now)
    except LookupError as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 1
    if as_json: out(json.dumps(answer, indent=2))
    else:
        for line in log_lines(answer): out(line)
    return 0


def trends_answer(root, journal, now, days=trends.SPANS[0]):
    """The core's period comparison and its daily figures, today's totals, gate durations and local lane baselines.
    Days are local calendar days, today last; the journal may hold fewer than the requested period. The trends view
    (views.trends), with when it was read (asOf) and the period days asks for (period)."""
    found = views.trends(root, journal=journal, now=now)
    return {**found, "asOf": now, "period": trends.period(found["daily"], days)}


def trends_lines(answer):
    """The period's measures with the previous period beside them; missing history stays unknown."""
    period = answer["period"]
    span = period["span"]
    lines = [f"Last {span} days ({period['days']} days in the journal), against the {span} before:"]
    def value(number, unit=""):
        return "unknown" if number is None else f"{number:g}{unit}"
    for key, label, unit in (("landed", "Landed per day", ""), ("cameBack", "Came back", "% of settled entries"),
                             ("gateTime", "Gate time", "% of usual"), ("flaky", "Flaky tests", "")):
        measure = period[key]
        change = measure["change"]
        moved = f"; {change['direction']}" if change else ""
        lines.append(f"  {label}: {value(measure['value'], unit)}; before {value(measure['before'], unit)}{moved}")
    today = answer["today"]
    lines.append(f"Today: {today['landed']} landed, {today['cameBack']} came back, {today['rounds']} rounds, "
                 f"{today['flaky']} flaky tests.")
    duration = answer["durations"]
    lines.append(f"Passing gate durations: {duration['count']} runs, middle {ago(duration['middle'])}." if duration
                 else f"Passing gate durations: {len(answer['gateSeconds'])} runs; too few for a distribution.")
    for one in answer["baselines"]:
        baseline = one["baseline"]
        lines.append(f"  {one['lane']} timing on this Mac: " +
                     (f"p90 {ago(baseline['p90'])}" if baseline else "too few passing runs for a baseline"))
    return lines


def history(root, as_json=False, days=trends.SPANS[0], out=print):
    """`qk queue trends`: the journal's period figures and timings, with no dashboard running."""
    from . import merge_queue
    answer = trends_answer(root, events.read(merge_queue.Queue(root).directory), time.time(), days)
    if as_json: out(json.dumps(answer, indent=2))
    else:
        for line in trends_lines(answer): out(line)
    return 0
