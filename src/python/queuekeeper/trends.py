"""What a queue's journal says over time: the day's totals, each day's counts for a period and how a period compares
with the one before, today's lane runs, landings by day and hour, how long passing gates take, and each lane's
timing baseline beside its recent passing runs.

These are judgments, not words: a UI, the dashboard's Trends tab among them, says them in its own way. Everything
here is plain data. Times are seconds since the epoch, and a day is its local midnight."""
import math
import os
from pathlib import Path
import re
import statistics
import time

from . import config as configuration, farm, lane_results, lane_timing

PERIOD = 60  # the days daily covers, today last: twice the longest period set against the one before
SPANS = (7, 30)  # the periods a period may be: the last week, or the last month
DAYS = 7  # the days landings covers, today last
RUNS = 60  # the passing gate runs gate_seconds gives, newest
LANE_RUNS = 40  # the passing runs of each lane baselines gives, newest, before a stale mark among them
BINS = 12  # the most bins durations divides gate times into
SUMMED = ("landed", "cameBack", "failed", "conflict", "removed", "flaky", "rounds")


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def midnight(now):
    """Local midnight before now, in seconds."""
    return time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))


def middle(values):
    """The middle of values, the higher of the two middles of an even count, or None for none. Trends marks this
    middle on its charts, so that the mark falls on a run that happened."""
    values = sorted(value for value in values if number(value))
    return values[len(values) // 2] if values else None


def outcome(status):
    """How a lane run ended, by its exit status: passed, unmeasured or failed; running with no status yet."""
    if status is None: return "running"
    return "passed" if status == 0 else "unmeasured" if status == lane_results.UNMEASURED else "failed"


def gate_result(event):
    """Carry only the public receipt summary written with this exact log."""
    status, record = event.get("status"), event.get("isolation")
    if not record: return {"status": status}
    if record.get("state") != "released" or record.get("outcome") != ("passed" if status == 0 else "failed"):
        status = lane_results.UNMEASURED
    return {"status": status, "isolation": record}


def passing_gate(event):
    return (event["kind"] == "gate.ended" and event.get("lane") == "gate" and event.get("status") == 0
            and not event.get("isolation") and number(event.get("seconds")))


def totals(journal, now):
    """The totals from local midnight to now, by the journal."""
    start = midnight(now)
    day = [event for event in journal if start <= event.get("time", 0) <= now]
    kinds = [event["kind"] for event in day]
    gates = [event["seconds"] for event in day if passing_gate(event)]
    return {"landed": kinds.count("entry.landed"), "cameBack": kinds.count("entry.failed") + kinds.count("entry.conflict"),
            "failed": kinds.count("entry.failed"), "conflict": kinds.count("entry.conflict"), "removed": kinds.count("entry.removed"),
            "flaky": kinds.count("test.flaky"), "rounds": kinds.count("round.began"),
            "medianGateSeconds": round(statistics.median(gates)) if gates else None}


def summed(days):
    """Several repositories' totals (totals) as one: each count summed. A gate's time is its own repository's, so
    no median is taken across them."""
    return {**{name: sum(one.get(name) or 0 for one in days) for name in SUMMED}, "medianGateSeconds": None}


def mac_name(said, names):
    """A Mac as the journal names it, by its farm name where one is known, or None for this Mac. Earlier toolkits
    wrote "this Mac (HOST)" and "the second Mac (SSH DESTINATION)"; names maps a farm Mac's SSH destination to its
    name."""
    if not isinstance(said, str) or not said: return None
    found = re.fullmatch(r"(this Mac|the second Mac) \((.+)\)", said)
    if found and found[1] == "this Mac": return None
    said = found[2] if found else said
    return names.get(said, said)


def gate_mac(event, names):
    record = event.get("isolation")
    if record: return record.get("physicalHost") or record.get("parentId") or "Unknown Mac"
    return mac_name(event.get("mac"), names)


def gate_runs(journal, now):
    """Each lane run that ended today with its seconds, oldest first: when it began and ended, its lane, whether it
    passed (0), failed or went unmeasured (3), the Mac that ran it, None for this Mac, and its log's name."""
    start = midnight(now)
    try: names = {mac["ssh"]: mac["name"] for mac in farm.read()}
    except Exception:  # noqa: BLE001 - a farm list that cannot be read leaves each Mac as the journal names it
        names = {}
    return [{"began": event["time"] - event["seconds"], "ended": event["time"], "lane": event.get("lane"),
             **gate_result(event), "mac": gate_mac(event, names), "round": event.get("round"),
             "log": os.path.basename(event["log"]) if isinstance(event.get("log"), str) else None}
            for event in journal if event["kind"] == "gate.ended" and event.get("time", 0) >= start
            and number(event.get("seconds")) and event["seconds"] > 0]


THIS_MAC = "this Mac"


def macs(runs):
    """The Macs runs (gate_runs) ran on, this Mac first and the rest by name; this Mac is named THIS_MAC."""
    return sorted({run.get("mac") or THIS_MAC for run in runs}, key=lambda mac: (mac != THIS_MAC, mac))


def landings(journal, now):
    """How many entries landed in each hour of the last DAYS days, oldest day first, each day as its local midnight
    and 24 counts; days before the journal's first event are left out, since it cannot say."""
    today, first = midnight(now), min((event.get("time", now) for event in journal), default=now)
    days = [midnight(today - 86400 * back + 3600) for back in reversed(range(DAYS))]
    days = [day for day in days if day + 86400 > first]
    counts = {day: [0] * 24 for day in days}
    for event in journal:
        at = event.get("time")
        if event["kind"] != "entry.landed" or not number(at): continue
        day = midnight(at)
        if day in counts: counts[day][time.localtime(at).tm_hour] += 1
    return [{"day": day, "hours": counts[day]} for day in days]


def summed_landings(parts):
    """Several repositories' landings (landings) as one, each day's hours summed."""
    found = {}
    for days in parts:
        for one in days:
            hours = found.setdefault(one["day"], [0] * 24)
            for hour, count in enumerate(one["hours"]): hours[hour] += count
    return [{"day": day, "hours": found[day]} for day in sorted(found)]


def daily(journal, now):
    """Each of the last PERIOD days, oldest first, as its local midnight: how many entries landed and came back,
    how many tests were found flaky, the median of its passing gate runs' seconds, and each of those runs as a share
    of the median of every passing gate run over the PERIOD days, which a repository's runs are measured by alone,
    so that days, and repositories, whose gates differ in length can be set side by side. Days before the journal's
    first event are left out, since it cannot say what happened on them."""
    today, first = midnight(now), min((event.get("time", now) for event in journal), default=now)
    days = [day for day in (midnight(today - 86400 * back + 3600) for back in reversed(range(PERIOD))) if day + 86400 > first]
    found = {day: {"day": day, "landed": 0, "cameBack": 0, "flaky": 0, "gates": []} for day in days}
    for event in journal:
        at = event.get("time")
        if not number(at): continue
        one = found.get(midnight(at))
        if one is None: continue
        kind = event["kind"]
        if kind == "entry.landed": one["landed"] += 1
        elif kind in ("entry.failed", "entry.conflict"): one["cameBack"] += 1
        elif kind == "test.flaky": one["flaky"] += 1
        elif passing_gate(event) and event["seconds"] > 0: one["gates"].append(event["seconds"])
    usual = statistics.median([seconds for one in found.values() for seconds in one["gates"]] or [0]) or None
    for one in found.values():
        gates = one.pop("gates")
        one["medianGateSeconds"] = round(statistics.median(gates)) if gates else None
        one["gateShares"] = [round(seconds / usual, 2) for seconds in gates] if usual else []
    return [found[day] for day in days]


def summed_daily(parts):
    """Several repositories' days (daily) as one: the counts summed, and every repository's gate runs together as
    shares of their own repository's usual time."""
    found = {}
    for days in parts:
        for one in days:
            kept = found.setdefault(one["day"], {"day": one["day"], "landed": 0, "cameBack": 0, "flaky": 0,
                                                 "medianGateSeconds": None, "gateShares": []})
            for key in ("landed", "cameBack", "flaky"): kept[key] += one[key]
            kept["gateShares"] += one["gateShares"]
    return [found[day] for day in sorted(found)]


def change(now, then, better=None, close=0.0):
    """How now moved from then: {"by", "direction", "tone"}, direction up, down or same, and tone good or bad by
    whether better is "more" or "less", or flat when better is None or it did not move. A move smaller than close
    is the same. None when either is not a number."""
    if not number(now) or not number(then): return None
    by = now - then
    if not by or abs(by) < close: return {"by": by, "direction": "same", "tone": "flat"}
    direction = "up" if by > 0 else "down"
    tone = "flat" if better is None else "good" if (by > 0) == (better == "more") else "bad"
    return {"by": by, "direction": direction, "tone": tone}


def came_back_share(days):
    """The percentage of what settled over days that came back, or None when nothing settled."""
    back = sum(one["cameBack"] for one in days)
    settled = back + sum(one["landed"] for one in days)
    return 100 * back / settled if settled else None


def gate_share(days):
    """The middle (middle) of the gate runs over days as a percentage of their repository's usual, or None."""
    found = middle([share for one in days for share in one["gateShares"]])
    return None if found is None else 100 * found


def period(days, span):
    """The last span days of days (daily), against the span before: for each measure, its value over the period,
    its value over the one before, how it changed (change) and its value on each day, oldest first. Landed is per day,
    and more is better; came back is the share of what settled, gate time the middle gate run's share of its usual,
    and flaky the tests found so, and less of each is better. A move within half a percent of the value before is
    the same. last is the newest day, or None."""
    span = span if span in SPANS else SPANS[0]
    now, before = days[-span:], days[-2 * span:-span]
    per_day = lambda found: sum(one["landed"] for one in found) / len(found) if found else None
    flaky = lambda found: sum(one["flaky"] for one in found)
    close = lambda then: 0.005 * max(1, abs(then)) if number(then) else 0
    def measure(value, then, better, each):
        return {"value": value, "before": then, "change": change(value, then, better, close(then)), "daily": [each(one) for one in now]}
    gate_day = lambda one: gate_share([one]) or 0
    return {"span": span, "days": len(now), "last": now[-1] if now else None,
            "landed": {**measure(per_day(now), per_day(before), "more", lambda one: one["landed"]),
                       "total": sum(one["landed"] for one in now)},
            "cameBack": measure(came_back_share(now), came_back_share(before), "less",
                                lambda one: came_back_share([one]) or 0),
            "gateTime": measure(gate_share(now), gate_share(before), "less", gate_day),
            "flaky": measure(flaky(now), flaky(before) if before else None, "less", lambda one: one["flaky"])}


def gate_seconds(journal):
    """The seconds of the last RUNS passing runs of the gate lane, oldest first."""
    return [round(event["seconds"]) for event in journal if passing_gate(event)][-RUNS:]


def durations(seconds, fewest=3):
    """Passing gate runs' seconds as at most BINS bins of whole minutes, each {"from" minute, "count"}, every bin
    width minutes wide, with the middle run (middle); None for fewer than fewest runs."""
    seconds = [value for value in seconds if number(value)]
    if len(seconds) < fewest: return None
    minutes = sorted(value / 60 for value in seconds)
    low, high = math.floor(minutes[0]), math.ceil(minutes[-1]) + 1
    width = max(1, math.ceil((high - low) / BINS))
    bins = [{"from": start, "count": sum(1 for value in minutes if start <= value < start + width)}
            for start in range(low, high, width)]
    return {"middle": middle(seconds), "width": width, "low": low, "bins": bins, "count": len(seconds)}


def busyness(today):
    """How much a repository did today (totals), to set the busiest first."""
    return (today.get("landed") or 0) + (today.get("cameBack") or 0) + (today.get("rounds") or 0)


def counted(run, stale_since=None, counted_from=None):
    """Whether a lane's baseline counts run, [time, seconds]: not one from before its stale mark, nor one older
    than the newest lane_timing.RECENT since then, the oldest of which is counted_from."""
    return not (stale_since and run[0] <= stale_since) and not (counted_from and run[0] < counted_from)


def since_stale(runs, stale_since=None):
    """How many of runs came after the stale mark, all of them without one."""
    return sum(1 for run in runs if not stale_since or run[0] > stale_since)


def baselines(root, entries=None):
    """Each lane's timing baseline on this Mac (lane_timing), as `qk timing show` gives it, beside the seconds of
    its newest LANE_RUNS passing runs, oldest first, as [epoch time, seconds], those before its last stale mark among
    them, so that a UI can draw the baseline's p90 and the lane's fail threshold against them and mark where the
    history was marked stale. A lane with fewer than lane_timing.FEWEST passing runs since then has no baseline.
    countedFrom is the time of the oldest run the baseline counts, its newest lane_timing.RECENT since the mark, or
    None with none since it, so that a UI shows every run the baseline leaves out, for age as well as for the
    mark (counted, vocaro/queuekeeper#280)."""
    try:
        config = configuration.load(root)
        from . import cli
        project = cli.project_name(Path(root), config)
    except Exception:  # noqa: BLE001 - a configuration that cannot be read leaves no baselines
        return []
    entries = lane_timing.read() if entries is None else entries
    marks = lane_timing.stale_marks(project, entries)
    rows = []
    for name in lane_timing.lanes_of(config):
        settings = config["lanes"][name].get("timing")
        settings = settings if isinstance(settings, dict) else {}
        found = lane_timing.baseline(project, name, entries)
        try: limit = lane_timing.fail_seconds(settings, found)
        except ValueError: limit = None
        every = [[entry["time"], entry["seconds"]] for entry in entries if entry.get("event") == "run"
                 and entry.get("project") == project and entry.get("lane") == name
                 and lane_timing.number(entry.get("seconds"))]
        since = lane_timing.stale_since(marks, name)
        recent = [run for run in every if since is None or run[0] > since][-lane_timing.RECENT:]
        rows.append({"lane": name, "runs": every[-LANE_RUNS:], "baseline": found, "fail": settings.get("fail"),
                     "failSeconds": round(limit, 1) if limit else None,
                     "minSamples": settings.get("minSamples", lane_timing.MIN_SAMPLES) if "fail" in settings else None,
                     "staleSince": since, "countedFrom": recent[0][0] if recent else None})
    return rows


def judged(figures):
    """A repository's figures (totals today and yesterday, gate_runs, landings, gate_seconds, daily, baselines and
    fewest), or every repository's at once (combined), with what the core judges of them: the periods a UI may show
    (spans), each span's period (periods, by the span as text); each lane run's outcome, and its Mac, THIS_MAC when it
    names none; the Macs in their order (macs); the passing gates' durations, or None with too few; each baseline's
    runs as points, {at, seconds, counted}, and how many came after its stale mark (sinceStale); and how today's
    landings moved from yesterday's at this time (landedChange)."""
    daily, today, yesterday = figures.get("daily") or [], figures.get("today") or {}, figures.get("yesterday") or {}
    gates = [{**run, "mac": run.get("mac") or THIS_MAC, "outcome": outcome(run.get("status"))} for run in figures.get("gates") or []]
    return {**figures, "spans": list(SPANS), "periods": {str(span): period(daily, span) for span in SPANS},
            "gates": gates, "macs": macs(gates), "durations": durations(figures.get("gateSeconds") or []),
            "baselines": [{**one, "points": [{"at": at, "seconds": seconds,
                                              "counted": counted([at, seconds], one.get("staleSince"), one.get("countedFrom"))}
                                             for at, seconds in one.get("runs") or []],
                           "sinceStale": since_stale(one.get("runs") or [], one.get("staleSince"))}
                          for one in figures.get("baselines") or []],
            "landedChange": change(today.get("landed"), yesterday.get("landed"), "more")}


def combined(parts):
    """Every repository's figures at once, from parts, [(name, its figures, None)] or (name, None, why it cannot be
    read), judged (judged): the day's totals summed beside yesterday's, a row for each repository with its own day,
    yesterday, gate times, how its landings moved (landedChange) and how busy it was (busyness), every lane run on the
    Macs they share, landings summed by day and hour, and each day's counts summed with every repository's gate runs
    as shares of its own usual time. A run and a baseline carry their repository's name."""
    read = [(name, found) for name, found, _ in parts if found]
    rows = [{"name": name, "error": why} if found is None else
            {"name": name, "today": found["today"], "yesterday": found["yesterday"], "gateSeconds": found["gateSeconds"],
             "landedChange": change(found["today"].get("landed"), (found.get("yesterday") or {}).get("landed"), "more"),
             "busyness": busyness(found["today"])}
            for name, found, why in parts]
    tagged = lambda key: [{**one, "repository": name} for name, found in read for one in found.get(key) or []]
    return judged({"today": summed([found["today"] for _, found in read]),
                   "yesterday": summed([found["yesterday"] for _, found in read]), "repositories": rows,
                   "gates": sorted(tagged("gates"), key=lambda run: run["began"]),
                   "landings": summed_landings([found["landings"] for _, found in read]),
                   "daily": summed_daily([found["daily"] for _, found in read]),
                   "gateSeconds": [], "baselines": tagged("baselines"), "fewest": lane_timing.FEWEST})
