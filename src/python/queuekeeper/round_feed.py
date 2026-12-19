"""What a queue did, newest first, from its journal: one row for each round it tested and one for each time it was
held, resumed, closed or reopened.

A round, by the journal, is what round.began names: the entries it tested, each with its subject and branch as
entry.queued gave them, and how each ended (landed, came back, conflicted or was removed) where the entry settled
before it was tested again, with why it came back and the first clause of that (health.reason); each lane it ran, from gate.ended, with how it ended, its log and how long it took, and
each lane begun and not yet ended as running; and the tests found flaky at its commit. Each round also carries
whether any of its entries came back (cameBack) or landed (landed), and each lane how it ended (outcome, trends.outcome).

These are judgments, not words: a UI, the dashboard's Activity tab among them, says them in its own way."""
import os

from . import health, trends

ROUNDS = 60  # the rounds a feed shows, newest first, unless more are asked for
NOTICES = ("queue.held", "queue.resumed", "queue.closed", "queue.renewed", "queue.lapsed", "queue.reopened")
STALE = 6 * 3600  # seconds after which a lane that began and never ended is no longer shown as running
SETTLED = {"entry.landed": "landed", "entry.failed": "back", "entry.conflict": "conflict", "entry.removed": "removed"}
CAME_BACK = ("back", "conflict")


def feed(journal, now, most=ROUNDS):
    """The last most rounds and the notices among them, newest first (see the module's docstring). A notice is
    {kind: "notice", time, notice: the event's kind, by, why, was, level: warning for a hold, else plain}."""
    queued, settled, began, lanes, running, flaky, notices = {}, {}, [], {}, {}, {}, []
    for order, event in enumerate(journal):
        kind, at = event["kind"], event.get("time")
        if not isinstance(at, (int, float)): continue
        if kind == "entry.queued" and isinstance(event.get("entry"), str):
            queued[event["entry"]] = {"subject": event.get("subject"), "branch": event.get("branch")}
        elif kind in SETTLED and isinstance(event.get("entry"), str):
            settled.setdefault(event["entry"], []).append({"at": at, "state": SETTLED[kind], "why": event.get("why"),
                                                          "landedAs": event.get("landedAs"), "subject": event.get("subject")})
        elif kind == "round.began" and isinstance(event.get("round"), str):
            began.append({**event, "order": order})
        elif kind == "gate.began" and isinstance(event.get("round"), str):
            running.setdefault(event["round"], {})[(event.get("lane"), event.get("role"))] = at
        elif kind == "gate.ended" and isinstance(event.get("round"), str):
            running.get(event["round"], {}).pop((event.get("lane"), event.get("role")), None)
            # A whole-lane retry has its own log prefix but belongs to the same batch.
            name = event["round"]
            if event.get("isolation"): name = name.removesuffix("-whole-rerun")
            lanes.setdefault(name, []).append({
                "lane": event.get("lane"), "role": event.get("role"), **trends.gate_result(event),
                "seconds": event.get("seconds"), "log": os.path.basename(event["log"]) if isinstance(event.get("log"), str) else None})
        elif kind == "test.flaky" and isinstance(event.get("commit"), str):
            flaky.setdefault(event["commit"], []).append({"test": event.get("test"), "issue": event.get("issue")})
        elif kind in NOTICES:
            notices.append({"kind": "notice", "time": at, "order": order, "notice": kind, "by": event.get("by"),
                            "why": event.get("why"), "was": event.get("was"), "level": "warning" if kind == "queue.held" else "plain"})
    # Each entry's rounds in order, so that an outcome belongs to the last round that began before it.
    tested = {}
    for event in began:
        for entry in event.get("entries") or []: tested.setdefault(entry, []).append(event["time"])
    shown = []
    for event in began[-most:]:
        name, at = event["round"], event["time"]
        entries = []
        for entry in event.get("entries") or []:
            later = [start for start in tested.get(entry, []) if start > at]
            until = min(later) if later else now + 1
            outcome = next((one for one in settled.get(entry, []) if at <= one["at"] < until), None)
            known = queued.get(entry, {})
            entries.append({"id": entry, "subject": known.get("subject") or (outcome or {}).get("subject"), "branch": known.get("branch"),
                            "state": outcome["state"] if outcome else "retested" if later else "testing",
                            **({"why": outcome["why"], "reason": health.reason(outcome["why"])} if outcome and outcome.get("why") else {}),
                            **({"landedAs": outcome["landedAs"]} if outcome and outcome.get("landedAs") else {})})
        ran = lanes.get(name, [])
        # A lane begun and not ended is running, unless it began so long ago that its end went unrecorded.
        still = [{"lane": lane, "role": role, "status": None, "seconds": now - start, "log": f"{name}-{lane}.log"}
                 for (lane, role), start in running.get(name, {}).items() if now - start < STALE]
        shown.append({"kind": "round", "time": at, "order": event["order"], "round": name, "head": event.get("head"), "entries": entries,
                      "lanes": ran + still, "flaky": flaky.get(event.get("head") or "", [])})
    # Newest first, and of two in the same moment the later in the journal; the order is the journal's alone.
    first = shown[0]["time"] if shown else now
    found = sorted(shown + [one for one in notices if one["time"] >= first], key=lambda one: (-one["time"], -one["order"]))
    for one in found:
        del one["order"]
        if one["kind"] == "round": judged(one)
    return found


def judged(round_):
    """round_ with what the core judges of it: whether any entry came back (cameBack) or landed (landed), and how
    each lane ended (outcome); round_ itself, changed."""
    round_.update(cameBack=came_back(round_), landed=landed(round_))
    for lane in round_.get("lanes") or []: lane["outcome"] = trends.outcome(lane.get("status"))
    return round_


def came_back(round_):
    """Whether any of a round's entries came back: failed or conflicted."""
    return any(entry.get("state") in CAME_BACK for entry in round_.get("entries") or [])


def landed(round_):
    """Whether any of a round's entries landed."""
    return any(entry.get("state") == "landed" for entry in round_.get("entries") or [])

