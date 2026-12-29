"""What a queue is doing in one line, three numbers for the day with the trend behind each, and the lines that go
with them."""
import time

from . import farm, sources
from .flow import today


def headline(state, now):
    """(level, what the queue is doing, a sentence of detail)."""
    waiting = len(state.get("waiting") or [])
    held = state.get("held")
    if held:
        return "danger", "Held for you" if held.startswith("for the owner") else "Held for an agent", held
    current = state.get("round") or {}
    if state.get("worker") and current.get("round"):
        testing = len(state.get("testing") or [])
        gates = list((current.get("gates") or {}).values())
        detail = "Its round is starting."
        if gates:
            first = gates[0]
            guest = first.get("isolation") or {}
            mac = first.get("mac") or guest.get("physicalHost")
            doing = "is waiting for a VM" if not mac and guest.get("state") == "waiting" else \
                f"is running on {mac or 'a Mac not yet chosen'}"
            detail = f"The {first.get('lane')} lane {doing}."
        if waiting > testing: detail += f" {waiting - testing} more waiting."
        return "active", f"Testing {testing} {'entry' if testing == 1 else 'entries'}", detail
    if state.get("worker"): return "active", "Worker running", f"{waiting} waiting."
    if waiting: return "warning", f"{waiting} waiting with no worker", "`qk queue resume` starts one."
    return "idle", "Idle", "Nothing is waiting."


HOURS = 24
GATES = 20  # the passing gate runs the gate's trend and median are taken over, newest first
JOINED, SETTLED = ("entry.queued",), ("entry.landed", "entry.failed", "entry.conflict", "entry.removed")


def trend(journal, waiting, now, usual=None):
    """Each of the last HOURS hours, oldest first, by the journal: how many entries waited at its end, counted back
    from the `waiting` now, and how many landed and came back in it; the seconds of the last GATES passing runs
    of the gate lane, oldest first; and the range a gate usually takes, usual as the queue view gives it
    (views.queue's usualGate: its median and nearest-rank p90, None with too few runs to say)."""
    start = now - HOURS * 3600
    hour = lambda event: min(HOURS - 1, int((event["time"] - start) // 3600))
    landed, came_back, change = [0] * HOURS, [0] * HOURS, [0] * HOURS
    for event in journal:
        at = event.get("time")
        if not isinstance(at, (int, float)) or at < start: continue
        kind = event["kind"]
        if kind == "entry.landed": landed[hour(event)] += 1
        if kind in ("entry.failed", "entry.conflict"): came_back[hour(event)] += 1
        change[hour(event)] += 1 if kind in JOINED else -1 if kind in SETTLED else 0
    depth, after = [0] * HOURS, 0
    for index in reversed(range(HOURS)):
        depth[index] = max(0, waiting - after)
        after += change[index]
    gates = [event["seconds"] for event in journal if event["kind"] == "gate.ended" and event.get("lane") == "gate"
             and event.get("status") == 0 and isinstance(event.get("seconds"), (int, float))][-GATES:]
    return {"waiting": depth, "landed": landed, "cameBack": came_back, "gateSeconds": [round(seconds) for seconds in gates],
            "medianGateSeconds": (usual or {}).get("low"), "p90GateSeconds": (usual or {}).get("high")}


def macs_line(repository, source):
    """The lines beside a repository's overview that every dashboard needs: the Macs'. One with more
    to say gives its own lines to data instead."""
    return ordered([("farm", farm.ORDER, lambda: farm.summary(repository, source))])


def ordered(asked):
    """The lines of asked, [(panel, its order, () -> its line or None)]: what needs the owner first, then in order.
    One that raises is a line that says so."""
    found = []
    for name, order, ask in asked:
        try: line = ask()
        except Exception as error:  # noqa: BLE001
            line = {"title": name.capitalize(), "text": f"This panel has a fault: {error}", "level": "warning"}
        if line: found.append({"panel": name, "order": order, **line})
    return sorted(found, key=lambda line: (line.get("level") not in ("danger", "warning"), line["order"]))


def data(repository, query, usual=None, source=None, lines=None):
    """What the queue is doing, the day's numbers and their trends, and the lines that lines(repository, source)
    gives, this module's own by default; usual is the range a gate usually takes (views.queue's usualGate)."""
    source, asked = source or sources.LIVE, lines or macs_line
    now, state = time.time(), repository.snapshot()
    level, said, detail = headline(state, now)
    began = min((found["began"] for found in ((state.get("round") or {}).get("gates") or {}).values()
                 if isinstance(found.get("began"), (int, float))), default=None)
    waiting, journal = len(state.get("waiting") or []), repository.events()
    return {"level": level, "headline": said, "detail": detail, "began": began,
            "counts": {"waiting": waiting, **today(journal, now)}, "trend": trend(journal, waiting, now, usual),
            "lines": asked(repository, source)}


def listing(repositories):
    """The repositories, each by its name with what its queue is doing: {name, level, headline, detail, waiting}, as
    the server's /api/repositories and `qk dashboard now` list them."""
    found = []
    for name, one in repositories.items():
        try:
            state = one.snapshot()
            level, said, detail = headline(state, None)
            found.append({"name": name, "level": level, "headline": said, "detail": detail, "waiting": len(state.get("waiting") or [])})
        except Exception as error:  # noqa: BLE001
            found.append({"name": name, "level": "warning", "headline": "Cannot be read", "detail": str(error), "waiting": 0})
    return found
