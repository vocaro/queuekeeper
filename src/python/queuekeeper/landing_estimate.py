"""When each entry in the merge queue may land: a range from the queue's own passing rounds of the same workload on
the same Mac, for `qk queue status`, its JSON, and wait progress (vocaro/queuekeeper#49).

A round that passes as an ordinary batch, one no bisect, stack, split, rerun or reused lane changed, writes how long
it took from its start to its pass into its `batch.passed` event in the queue's journal (events.py), with its
workload and the Mac that ran its last lane, its destination. The workload (workload) names the lanes the round ran,
the members of a lane group its paths selected, and a digest of those lanes' definitions in the configuration it ran
by, so that a round is only ever compared with rounds that ran the same lanes defined the same way. The journal is the
repository's own, so the history is the repository's too.

A round's history on a Mac is the nearest-rank p25 (LOW_PERCENTILE), median and p90 of its newest RECENT such rounds after the latest
`qk timing stale` mark of any of its lanes on this Mac, given FEWEST of them (spread). A round that has not reached
its last lane's Mac yet is given the widest range of the Macs that have such a history, from the lowest p25 to the
highest p90, rather than one Mac's guessed. The range runs from the p25 to the p90.

Each waiting entry's estimate (estimates) is the running round's remaining range, the round's p25 and p90 less
what it has run, followed by each round ahead of the entry, its own included, by the batching rules Worker.choose and
Worker.docs_ahead use: a passed batch is pushed first, an entry `qk land --front` put first gates alone, and entries
go in one batch up to the first that `--alone` or `--no-gate` puts on its own; docs-only entries go ahead of code in a
round of their own on the docs lanes. Ranges add: the lows give the earliest landing, the highs the latest. Each round
ahead is assumed to pass. An estimate that would need what the history cannot give, such as a round past its p90, a
bisect, a failed gate being weighed, a stacked gate or too few comparable rounds, is unknown with its reason, never a
guess. Host load and the wait for admission are not modeled apart: a past round's time includes the waits it had.
Nothing here may change or stop the queue: an estimate that cannot be made says why."""
import hashlib
import json
import statistics
import time

from . import lane_timing

# The newest passing rounds a range is taken over, and the fewest that make one.
RECENT, FEWEST = lane_timing.RECENT, lane_timing.FEWEST
KIND = "batch.passed"
# What the range's low end is: this nearest-rank percentile of a Mac's rounds, so that "earliest" is a time most rounds do
# not beat (vocaro/queuekeeper#467). The median made it a time about half of them beat.
LOW_PERCENTILE = 25
# The journal's record of each estimate shown (record), and how far a shown time moves before another is written: the
# larger of MARGIN seconds and SHARE of the estimate's own span.
ESTIMATE = "entry.estimated"
MARGIN, SHARE = 300, 0.2
HERE = "this Mac"


def workload(config, lanes, members=None):
    """The workload of a round that runs lanes, with members, {lane group: its lanes run}, by config's definitions:
    {"id", "lanes"} and "members" when some are named. id is a digest of all three."""
    lanes = [str(lane) for lane in lanes]
    members = {str(group): sorted(map(str, chosen)) for group, chosen in (members or {}).items() if chosen}
    named = sorted({*lanes, *(member for chosen in members.values() for member in chosen)})
    definitions = {name: (config.get("lanes") or {}).get(name) for name in named}
    text = json.dumps({"lanes": lanes, "members": members, "definitions": definitions}, sort_keys=True, default=str)
    return {"id": hashlib.sha256(text.encode()).hexdigest()[:16], "lanes": lanes, **({"members": members} if members else {})}


def destination(mac):
    """The Mac a record names, as the queue's records name it: HERE for this Mac in any of its spellings."""
    if not isinstance(mac, str) or not mac.strip(): return None
    mac = mac.strip().removeprefix("on ").strip()
    return HERE if mac.startswith(HERE) else mac


def samples(events):
    """The timed passing rounds the journal's events hold, oldest first: [{"time", "workload", "mac", "seconds"}]."""
    found = []
    for event in events:
        if event.get("kind") != KIND: continue
        seconds, load, mac = event.get("roundSeconds"), event.get("workload"), destination(event.get("mac"))
        if lane_timing.number(seconds) and seconds > 0 and isinstance(load, dict) and isinstance(load.get("id"), str) \
                and mac and lane_timing.number(event.get("time")):
            found.append({"time": event["time"], "workload": load["id"], "lanes": load.get("lanes") or [],
                          "mac": mac, "seconds": seconds})
    return found


def spread(values):
    """{"low", "median", "p90", "samples"} of the newest RECENT values, or None with fewer than FEWEST."""
    values = values[-RECENT:]
    if len(values) < FEWEST: return None
    return {"low": lane_timing.percentile(values, LOW_PERCENTILE), "median": statistics.median(values),
            "p90": lane_timing.percentile(values), "samples": len(values)}


def history(found, load, marks=None):
    """{Mac: spread} of the rounds of workload load (an id) in found (samples), each Mac with enough of them, leaving out
    rounds before the newest stale mark, by marks ({LANE or "*": epoch time}), of any of their lanes."""
    by_mac = {}
    for sample in found:
        if sample["workload"] != load: continue
        since = [lane_timing.stale_since(marks or {}, lane) for lane in sample["lanes"]] or [None]
        since = max((when for when in since if when is not None), default=None)
        if since is not None and sample["time"] <= since: continue
        by_mac.setdefault(sample["mac"], []).append(sample["seconds"])
    return {mac: found for mac, values in by_mac.items() if (found := spread(values))}


def round_range(found, load, mac=None):
    """(low, high, basis) for one round of workload load (an id) on mac, or on whichever Mac takes it when mac is None,
    by found (history); or (None, None, why not)."""
    if mac is not None:
        known = found.get(mac)
        if known is None:
            return None, None, f"fewer than {FEWEST} comparable passing rounds on {mac}"
        return known["low"], known["p90"], f"{known['samples']} passing rounds on {mac}"
    if not found: return None, None, f"fewer than {FEWEST} comparable passing rounds on any Mac"
    macs = sorted(found)
    return (min(found[mac]["low"] for mac in macs), max(found[mac]["p90"] for mac in macs),
            "whichever Mac takes it: " + " and ".join(f"{found[mac]['samples']} passing rounds on {mac}" for mac in macs))


def running_mac(state):
    """The Mac running the round's last lane, by its gate's record, or None while the round has not reached it."""
    lanes = (state.get("workload") or {}).get("lanes") or []
    gate = (state.get("gates") or {}).get("batch") or {}
    if lanes and gate.get("lane") == lanes[-1] and not gate.get("waiting"): return destination(gate.get("mac"))
    return None


def unknown(why):
    return {"unknown": why}


# The few words a list with no room for an unknown estimate's whole reason gives instead, by a phrase each reason
# above holds, the first that matches; any other reason is "can't tell yet".
BRIEF = (("bisect", "bisect under way"), ("gate failed", "a gate failed"), ("no worker", "no worker running"),
         ("stacked on", "tested ahead"), ("beside the running", "tested ahead"), ("past the p90", "past its usual time"),
         ("fewer than", "too little history"))


def brief(why):
    """A few words for why an estimate is unknown (BRIEF), for a list with no room for the whole reason."""
    return next((words for phrase, words in BRIEF if phrase in why), "can't tell yet")


def plan(waiting, kind_of):
    """The rounds the worker makes of waiting, its entries outside the running round in order, by Worker.choose and
    Worker.docs_ahead: [(kind, [entry, ...])], kind "push" for a passed batch, else kind_of(batch, alone)'s, one of
    "code", "docs" and "ungated", or None for a batch it cannot tell."""
    rounds, left = [], list(waiting)
    while left:
        passed = [entry for entry in left if entry["state"] == "passed"]
        if passed:
            rounds.append(("push", passed))
            left = [entry for entry in left if entry not in passed]
            continue
        first = next((entry for entry in left if entry.get("front") and entry.get("noGate")), None) \
            or next((entry for entry in left if entry.get("front")), None)
        if first is None and (left[0].get("noGate") or left[0].get("alone")): first = left[0]
        if first is not None: batch, alone = [first], True
        else:
            end = next((index for index, entry in enumerate(left) if entry.get("noGate") or entry.get("alone")), len(left))
            batch, alone = left[:end], False
        kind, batch = kind_of(batch, alone, left)
        rounds.append((kind, batch))
        left = [entry for entry in left if entry not in batch]
    return rounds


def span_words(low, high):
    return lane_timing.range_words(low, high, " to ")


def words(estimate, at=None):
    """What queue status and wait progress say of an entry's estimate."""
    if "unknown" in estimate: return f"landing estimate unknown: {estimate['unknown']}"
    at = time.time() if at is None else at
    clock = lambda seconds: time.strftime("%H:%M", time.localtime(at + seconds))  # noqa: E731
    rounds = estimate["rounds"]
    return (f"lands in roughly {span_words(estimate['low'], estimate['high'])} (about {clock(estimate['low'])} to "
            f"{clock(estimate['high'])}), after {rounds} round{'' if rounds == 1 else 's'}: "
            + "; ".join(estimate["basis"]))


def estimates(state, waiting, found, workload_of, kind_of=None, at=None, marks=None):
    """{entry ID: estimate} for each of waiting, the queue's waiting entries in order: {"low", "high", "rounds",
    "basis"} in seconds from at, or {"unknown": why}. state is the round's account, or None with no worker; found the
    journal's timed rounds (samples); workload_of(kind, batch) the workload id a round ahead of that kind would run,
    or None; kind_of(batch, alone, left) the kind and batch a round ahead makes of batch (plan)."""
    at = time.time() if at is None else at
    kind_of = kind_of or (lambda batch, alone, left: ("code", batch))
    if state is None: return {entry["id"]: unknown("no worker runs") for entry in waiting}
    if state.get("bisect"):
        return {entry["id"]: unknown("a bisect is under way, whose rounds depend on which entries fail")
                for entry in waiting}
    if isinstance(state.get("failure"), dict):
        return {entry["id"]: unknown("the round's gate failed, and the worker weighs the failure") for entry in waiting}
    stacked = set(((state.get("gates") or {}).get("stacked") or {}).get("entries") or [])
    current = set(state.get("entries") or []) if state.get("round") else set()
    found_for = lambda load: history(found, load, marks)  # noqa: E731
    low = high = 0
    basis, rounds, why = [], 0, None
    if current:
        load = (state.get("workload") or {}).get("id")
        if not load: why = "the running round recorded no workload to compare"
        else:
            mac = running_mac(state)
            median, p90, said = round_range(found_for(load), load, mac)
            elapsed = max(0.0, at - state["started"]) if lane_timing.number(state.get("started")) else None
            if median is None: why = f"the running round has {said}"
            elif elapsed is None: why = "the running round recorded no start"
            elif elapsed >= p90:
                why = f"the running round has run {lane_timing.words(elapsed)}, past the p90 of its {said}"
            else:
                low, high, rounds = max(0.0, median - elapsed), p90 - elapsed, 1
                basis.append(f"the running round has run {lane_timing.words(elapsed)}, against {said}")
    found_estimates = {}
    for entry in waiting:
        if entry["id"] in current:
            found_estimates[entry["id"]] = unknown(why) if why else \
                {"low": round(low), "high": round(high), "rounds": rounds, "basis": list(basis)}
    others = [entry for entry in waiting if entry["id"] not in current and entry["id"] not in stacked
              and entry["state"] != "testing"]
    for entry in waiting:
        if entry["id"] in stacked:
            found_estimates[entry["id"]] = unknown("it gates stacked on the running round, which no history times")
        elif entry["id"] not in current and entry["state"] == "testing":
            found_estimates[entry["id"]] = unknown("it gates beside the running round, which no history times")
    if why:
        for entry in others: found_estimates[entry["id"]] = unknown(why)
        return found_estimates
    for kind, batch in plan(others, kind_of):
        if why is None:
            if kind == "push":
                rounds += 1
                basis.append(f"a push of {len(batch)} passed entr{'y' if len(batch) == 1 else 'ies'}")
            elif kind is None: why = "a round ahead could not be planned"
            else:
                load = workload_of(kind, batch)
                if load is None: why = f"the workload of a {kind} round ahead could not be read"
                else:
                    median, p90, said = round_range(found_for(load), load)
                    if median is None: why = f"a {kind} round ahead has {said}"
                    else:
                        low, high, rounds = low + median, high + p90, rounds + 1
                        basis.append(f"a {kind} round of {len(batch)} entr{'y' if len(batch) == 1 else 'ies'}, "
                                     f"by {said}")
        for entry in batch:
            found_estimates[entry["id"]] = unknown(why) if why else \
                {"low": round(low), "high": round(high), "rounds": rounds, "basis": list(basis)}
    return found_estimates


def record(estimate):
    """The fields of the journal's `entry.estimated` event for an estimate (estimates): its low and high in seconds
    from the event's time, its rounds and basis, or its unknown reason."""
    if "unknown" in estimate: return {"unknown": estimate["unknown"]}
    return {"low": estimate["low"], "high": estimate["high"], "rounds": estimate["rounds"], "basis": estimate["basis"]}


def shown(event):
    """Whether an event of the journal is a well formed `entry.estimated`: a range with numbers, or a reason."""
    if event.get("kind") != ESTIMATE or not isinstance(event.get("entry"), str): return False
    if not lane_timing.number(event.get("time")): return False
    return isinstance(event.get("unknown"), str) or (lane_timing.number(event.get("low"))
                                                     and lane_timing.number(event.get("high")))


def moved(last, estimate, at):
    """Whether estimate, shown at at (epoch seconds), is worth a new journal line beside last, the entry's newest
    `entry.estimated` event, or None: the entry has none yet, the estimate became known or unknown, its reason or its
    rounds changed, or the time its low or high end names moved by more than the larger of MARGIN seconds and SHARE of
    its span."""
    if last is None: return True
    if ("unknown" in estimate) != ("unknown" in last): return True
    if "unknown" in estimate: return estimate["unknown"] != last["unknown"]
    if estimate["rounds"] != last.get("rounds"): return True
    margin = max(MARGIN, SHARE * (estimate["high"] - estimate["low"]))
    return any(abs((at + estimate[end]) - (last["time"] + last[end])) > margin for end in ("low", "high"))


def compare(found):
    """How the estimates the journal holds fared against the landings it holds, by its events (oldest first). Each
    entry that landed is judged by the first estimate it was shown, the promise made while it waited:
    {"entries": entries with an estimate, "landed": of them, how many landed, "known": landed with a range, "early",
    "inside", "late": how many of those landed before the range's low end, in it and after its high end, "unknown":
    {reason: count} of those landed whose first estimate was unknown, "revised": how many of the landed had their
    estimate journaled again, "rows": [{"entry", "landed", "after", "verdict", ...}]}, "after" being the seconds
    from the estimate to the landing."""
    first, count, landed = {}, {}, {}
    for event in found:
        entry = event.get("entry")
        if shown(event):
            count[entry] = count.get(entry, 0) + 1
            first.setdefault(entry, event)
        elif event.get("kind") == "entry.landed" and isinstance(entry, str) and lane_timing.number(event.get("time")):
            landed.setdefault(entry, event["time"])
    result = {"entries": len(first), "landed": 0, "known": 0, "early": 0, "inside": 0, "late": 0, "unknown": {},
              "revised": 0, "rows": []}
    for entry, event in first.items():
        when = landed.get(entry)
        if when is None or when < event["time"]: continue
        after = when - event["time"]
        row = {"entry": entry, "landed": when, "after": round(after, 1)}
        result["landed"] += 1
        result["revised"] += count[entry] > 1
        if "unknown" in event:
            result["unknown"][event["unknown"]] = result["unknown"].get(event["unknown"], 0) + 1
            row.update(verdict="unknown", why=event["unknown"])
        else:
            verdict = "early" if after < event["low"] else "late" if after > event["high"] else "inside"
            result["known"] += 1
            result[verdict] += 1
            row.update(low=event["low"], high=event["high"], verdict=verdict)
        result["rows"].append(row)
    return result


def compare_words(result):
    """`qk queue estimates`'s account of compare's result, a line each."""
    if not result["entries"]:
        return ["no estimate in the journal yet: the queue journals one when an entry's estimate is first shown"]
    known, landed = result["known"], result["landed"]
    share = lambda count: f"{count} ({count / known:.0%})"  # noqa: E731
    lines = [f"{result['entries']} entries with an estimate in the journal; {landed} landed, "
             f"{result['revised']} of them with the estimate journaled again after it changed"]
    if known:
        lines.append(f"of {known} landed with a range, judged by the first estimate shown: landed before its low end "
                     f"{share(result['early'])}, inside it {share(result['inside'])}, after its high end "
                     f"{share(result['late'])}")
    for why, count in sorted(result["unknown"].items(), key=lambda item: -item[1]):
        lines.append(f"landed with a first estimate unknown, {count}: {why}")
    return lines


def stack(gates, testing, waiting, usual, now):
    """When what a queue tests and what waits in it may land, as a stack: what is tested first, a block for each gate
    of the round with the entries it tests, then each waiting entry in the order it is taken, each block running from
    the top of the one below (from, now for the first) to when it lands (top). A block is {state, entries, from, top,
    lands, began}: state testing, waiting (its gate waits for a Mac), late (its estimate has passed), or queued; lands
    is when its estimate says it lands, None where it gives none. An entry's estimate is its landing's "to"; a block
    with none takes usual seconds, half of them for a testing one, and every block takes a minute at least.

    gates are the round's, each with the entries it tests; testing and waiting are the queue's entries, each with its
    landing estimate."""
    def lands(one):
        to = (one.get("landing") or {}).get("to")
        return to if isinstance(to, (int, float)) and not isinstance(to, bool) else None

    blocks, seen, floor = [], set(), now
    for gate in gates or []:
        mine = [one for one in testing if one["id"] in (gate.get("entries") or []) and one["id"] not in seen]
        seen.update(one["id"] for one in mine)
        if not mine: continue
        known = [at for at in map(lands, mine) if at]
        late = bool(known) and max(known) < now
        top = max(floor + 60, *known) if known and not late else floor + usual / 2
        state = "waiting" if gate.get("waiting") else "late" if late else "testing"
        blocks.append({"state": state, "entries": mine, "from": floor, "top": top,
                       "lands": top if known and state == "testing" else None, "began": gate.get("began")})
        floor = top
    for one in waiting:
        known = lands(one)
        top = max(floor + 60, known or floor + usual)
        blocks.append({"state": "queued", "entries": [one], "from": floor, "top": top, "lands": known, "began": None})
        floor = top
    return blocks
