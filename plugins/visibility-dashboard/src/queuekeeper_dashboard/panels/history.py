"""The Trends tab, whose address is still `history`: what landed, came back and was found flaky over the last 7 or
30 days against the ones before, today's lane runs on each Mac, when work has landed by day and hour, how long
passing gates take, and each lane's timing baseline on this Mac beside its recent passing runs; and every
repository's at once (everywhere), each repository's own figures combined (combine). What is happening now is the
Now tab's (queue), and what happened, round by round, the Activity tab's (activity).

The trends view (queuekeeper.views.trends, and trends_everywhere for every repository) gives the journal's figures
and what the core judges of them; present adds what the page draws, in its words,
so that the page's script decides nothing (the developer guide's "Python decides, the page draws")."""
import math
from queuekeeper import views
from . import each
from queuekeeper_sections import now as words

TITLE, ORDER = "Trends", 40
TONES = {"passed": "good", "unmeasured": "unknown", "failed": "danger", "running": "active"}
SAID = {"passed": "passed", "unmeasured": "unmeasured"}


def facts(repository):
    """A repository's figures and what the core judges of them (the trends view)."""
    return views.trends(repository.root, journal=repository.events())


def combine(parts):
    """Every repository's figures at once (the trends view's trends_everywhere), from parts, [(name, its figures
    (facts), None)] or (name, None, why it cannot be read)."""
    return views.trends_everywhere(parts)


def data(repository, query):
    return present(facts(repository), query)


def everywhere(repositories, query):
    return present(combine(each(repositories, facts)), query, several=True)


# What the page draws, in its words.

def whole(value):
    """value rounded to a whole number, a half up, as the page has always shown it."""
    return math.floor(value + 0.5)


def chip(found, said, same, against):
    """A change (trends.change) as a chip beside a number: {text, tone, title}, or None for no change to show."""
    if not found: return None
    if found["direction"] == "same": return {"text": "same", "tone": "flat", "title": same}
    return {"text": ("▲ " if found["direction"] == "up" else "▼ ") + said(abs(found["by"])), "tone": found["tone"],
            "title": against}


def period(found, spans, several):
    """A period's numbers (the trends view's periods): each {label, value, caption, change, chart}, chart a
    sparkline's values, oldest first, whether it is bars, its tone and its title."""
    span = found["span"]
    same, against = f"The same as the {span} days before", f"Against the {span} days before"
    chart = lambda key, **more: {"values": found[key]["daily"], "title": f"Each of the last {span} days, oldest first", **more}
    percent = lambda value: "–" if value is None else f"{whole(value)}%"
    points = lambda value: f"{whole(value)} pts"
    count = lambda value: str(whole(value))
    last = found["last"] or {}
    usual = "of each repository's usual" if several else "of usual" + (
        f" · today {words.span(last['medianGateSeconds'])}" if last.get("medianGateSeconds") else "")
    landed, back, gate, flaky = (found[key] for key in ("landed", "cameBack", "gateTime", "flaky"))
    return {"span": span, "spans": spans, "heading": f"Over the last {span} days",
            "note": f" against the {span} before",
            "numbers": [
                {"label": "Landed per day", "value": "–" if landed["value"] is None else count(landed["value"]),
                 "caption": f"{landed['total']} in all", "change": chip(landed["change"], count, same, against),
                 "chart": chart("landed", bars=True, tone="good")},
                {"label": "Came back", "value": percent(back["value"]), "caption": "of what settled",
                 "change": chip(back["change"], points, same, against), "chart": chart("cameBack", tone="danger")},
                {"label": "Gate time", "value": percent(gate["value"]), "caption": usual,
                 "change": chip(gate["change"], points, same, against), "chart": chart("gateTime")},
                {"label": "Flaky tests", "value": str(flaky["value"]), "caption": "found",
                 "change": chip(flaky["change"], count, same, against), "chart": chart("flaky", bars=True, tone="warning")}]}


def runs(found, macs, several):
    """Today's lane runs (the trends view's gates) for the page's lanes of Macs: the Macs in order, and each run with
    its tone, whether it is the gate's, and what a pointer over it is told."""
    rows = []
    for run in found:
        ended = run["outcome"]
        rows.append({**run, "tone": TONES[ended],
                     "main": run.get("lane") == "gate",
                     "title": [f"{run['repository']} · " if several and run.get("repository") else "",
                               f"{run.get('lane')} {SAID.get(ended, 'exited ' + str(run.get('status')))} · "
                               f"{words.span(run['ended'] - run['began'])} · ended ", words.at(run["ended"], "clock")]})
        if record := run.get("isolation"): rows[-1]["title"].append(" · " + words.environment(record, timings=True))
    return {"macs": macs, "rows": rows,
            "repositories": sorted({run["repository"] for run in found if run.get("repository")}),
            "label": f"{words.plural(len(found), 'lane run')} today on {words.plural(len(macs), 'Mac')}",
            "empty": "No lane has finished today."}


def durations(found, seconds):
    """How long passing gates took (the trends view's durations), each bin with what a pointer over it is told."""
    note = f"Last {words.plural(len(seconds), 'passing run')}" if seconds else ""
    if not found: return {"note": note, "empty": "Too few passing gate runs to chart yet."}
    middle = words.span(found["middle"])
    return {**found, "note": note, "said": f"median {middle}", "label": f"Passing gate durations, median {middle}",
            "bins": [{**one, "title": f"{words.plural(one['count'], 'run')} of {one['from']}–{one['from'] + found['width']} min"}
                     for one in found["bins"]]}


def lane(one, fewest):
    """A lane's baseline (the trends view's baselines) as the Lane timing table says it."""
    found, stale = one.get("baseline"), one.get("staleSince")
    runs_ = one.get("runs") or []
    shown = {**one,
             "points": [{**point, "title": [f"{words.span(point['seconds'])} · ", words.at(point["at"], "clock")]}
                        for point in one["points"]],
             "label": f"{one['lane']}: {words.plural(len(runs_), 'recent passing run')}"
                      + (f", p90 {words.span(found['p90'])}" if found else ", no baseline yet"),
             "empty": "No passing run yet", "stale": ["Marked stale ", words.at(stale, "clock")] if stale else None}
    if found:
        shown["said"] = {"p90": words.span(found["p90"]), "p90Title": f"p90 {words.span(found['p90'])}",
                         "rest": f" · median {words.span(found['median'])} · {words.plural(found['samples'], 'run')}"}
    else:
        shown["said"] = {"none": f"Too few passing runs for a baseline: {one['sinceStale']} of {fewest}"
                                 + (" since it was marked stale" if stale else "")}
    if one.get("failSeconds"):
        shown["failing"] = {"value": words.span(one["failSeconds"]), "rest": f" ({one['fail']})",
                            "title": f"Fails past {words.span(one['failSeconds'])}"}
    elif one.get("fail"):
        shown["failing"] = {"pending": f"{one['fail']} after {one['minSamples']} runs",
                            "title": f"Applies once the baseline has {one['minSamples']} runs"}
    return shown


def repository_row(one):
    """A repository's row in By repository: its day beside yesterday's."""
    if one.get("error"): return {**one, "said": f"Cannot be read: {one['error']}"}
    today, yesterday = one["today"], one.get("yesterday") or {}
    return {**one, "landedChange": chip(one.get("landedChange"), str, "The same as yesterday at this time",
                                        f"{yesterday.get('landed')} yesterday at this time"),
            "medianGate": words.span(today["medianGateSeconds"]) if words.number(today.get("medianGateSeconds")) else "–"}


def present(answer, query, several=False):
    """answer (facts, or combine with several) with what the page draws in its words added: the period the page asks
    for (?span=7 or 30) as numbers, today's lane runs by Mac, the gate durations' bins, each lane's baseline and,
    with several, a row for each repository, those that cannot be read first, then the busiest today."""
    spans, periods = answer["spans"], answer["periods"]
    span = query.get("span") if str(query.get("span")) in periods else str(spans[0])
    fewest = answer["fewest"]
    shown = {**answer, "period": period(periods[str(span)], spans, several),
             "runs": runs(answer.get("gates") or [], answer.get("macs") or [], several),
             "durations": durations(answer.get("durations"), answer.get("gateSeconds") or []),
             "landings": [{**day, "titles": [f"{words.plural(count, 'landed', 'landed')}, {hour:02d}:00"
                                             for hour, count in enumerate(day["hours"])]} for day in answer.get("landings") or []],
             "landingsEmpty": "Nothing has landed yet.",
             "lanes": [lane(one, fewest) for one in answer.get("baselines") or []],
             "lanesEmpty": "No lane has a timing history on this Mac yet.",
             "lanesNote": f"On this Mac. The live warning comes past the p90 of a lane's newest passing runs since it was "
                          f"last marked stale; it needs {fewest} of them."}
    if several:
        rows = sorted(answer.get("repositories") or [],
                      key=lambda one: -1e9 if one.get("error") else -one["busyness"])
        shown["repositories"] = [repository_row(one) for one in rows]
    return shown


def summary(repository, source=None):
    landed = [event for event in repository.events() if event["kind"] == "entry.landed"]
    if not landed: return None
    last = landed[-1]
    return {"title": "Last landed", "text": last.get("subject") or last.get("entry") or "an entry", "at": last.get("time"),
            "level": "plain"}
