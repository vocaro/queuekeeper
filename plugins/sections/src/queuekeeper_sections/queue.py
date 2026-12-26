"""The queues as the dashboards show them: the round's gates and every entry waiting, then the last ones settled; and, as the page's first
view, every repository's at once (everywhere), each repository's own answer combined (combine)."""
import heapq
from pathlib import Path
import re
import time

from queuekeeper import views
from . import flow as flows, now as sections, overview, sources
from .flow import NEWS, agent, gate, split
from .repository import each

ENTRY = ("id", "state", "subject", "note", "branch", "submitted", "settled", "landedAs", "why", "front", "noGate")
# The ends an entry can come to that the Queues picture shows below main, newest first, LANDED of them a repository.
SETTLED, LANDED = ("landed", "failed", "conflict"), 5
# How far back the Queue tab's Needs attention looks for an entry that came back and a flaky test.
OPEN = 86400


def entry(found):
    shown = {key: found[key] for key in ENTRY if found.get(key) is not None}
    if found.get("log"): shown["log"] = Path(str(found["log"])).name
    if found.get("commits"): shown["commits"] = len(found["commits"])
    if found.get("flakes"): shown["flakes"] = len(found["flakes"])
    if found.get("ungated"): shown["ungated"] = True
    if requests := views.environment_requests(found): shown["requests"] = requests
    if attempts := views.environment_history(found): shown["attempts"] = attempts
    shown["by"] = agent(found)
    if found.get("agentSession"): shown["session"] = found["agentSession"]
    if found.get("landing"): shown["landing"] = found["landing"]  # when it may land, as the queue view gives it
    return shown


def lookup(repository, identifier, state):
    """The record of the entry identifier (views.entry), or None when there is none to show."""
    return views.entry(repository.root, identifier, state=state, directory=repository.directory)["entry"]


def detail(repository, query, state):
    if query.get("entry"):
        identifier = query["entry"]
        found = lookup(repository, identifier, state)
        if found is None: return {"kind": "missing", "id": identifier}
        shown = {**entry(found), "tip": found.get("tip"), "base": found.get("base"), "commitList": found.get("commits") or []}
        return {"kind": "entry", "entry": shown, "facts": sections.entry_facts(shown, repository.name)}
    current = state.get("round") or {}
    role = query.get("gate")
    found = (current.get("gates") or {}).get(role)
    if not found or (query.get("round") and query["round"] != current.get("round")):
        return {"kind": "missing", "id": query.get("round") or role}
    entries = []
    for identifier in found.get("entries") or []:
        record = lookup(repository, identifier, state)
        entries.append(entry(record) if record else {"id": identifier, "subject": identifier, "state": "unknown"})
    shown = gate(role, found)
    return {"kind": "gate", "gate": shown, "round": current.get("round"), "entries": entries,
            "facts": sections.gate_facts(shown, repository.name), "notes": sections.gate_notes(shown),
            "rows": [sections.entry_row(one, repository.name) for one in entries]}


def view(repository, source):
    """repository's queue view judged with source's readings (sources.view)."""
    return sources.view(repository, source)


def actionable_outcome(found):
    """Only the inbox facts the dashboard draws, with commands relative to its named repository."""
    recovery = found["recovery"]
    commands = []
    for command in recovery.get("suggestedCommands", []):
        if command[:2] == ["qk", "--project"] and len(command) >= 3:
            command = [command[0], *command[3:]]
        commands.append(command)
    return {**found, "recovery": {"responsibleParty": recovery.get("responsibleParty"), "message": recovery["message"],
                                  "suggestedCommands": commands}}


def data(repository, query, source=None, lines=None):
    """A repository's Queue answer. lines(repository, source) gives the lines of its overview (overview.macs_line)."""
    source = source or sources.LIVE
    state = view(repository, source)
    current = state.get("round") or {}
    gates = list((current.get("gates") or {}).items())  # in the order they land, as the view gives them
    found = {**({"detail": detail(repository, query, state)} if query.get("entry") or query.get("gate") else {}),
            "overview": overview.data(repository, query, state["usualGate"], source, lines), "health": state["health"],
            "worker": bool(state.get("worker")), "held": state.get("held"),
            "round": flows.round_of(current),
            "waiting": [entry(found) for found in state.get("waiting") or []],
            "testing": state["testing"], "pending": state["pending"],
            "recent": [entry(found) for found in reversed(state.get("recent") or [])],
            "ungated": state.get("ungated") or [], "flow": flows.of(state, gates, source.fleet().reading, time.time()),
            "attention": state["attention"],
            "actionableOutcomes": [actionable_outcome(one) for one in state.get("actionableOutcomes", [])],
            # The stack of when each may land, its entries as the page is given them (entry), with no path in them.
            "blocks": [{**block, "entries": [entry(one) for one in block["entries"]]} for block in state["blocks"]]}
    return finish(repository.name, found, query.get("session"))


def finish(name, found, session=None):
    """A repository's Queue answer found, completed by what it says of itself: each waiting entry's place, the flow map's
    counts, and the sections any UI draws (queuekeeper_sections.now), of one agent session's entries alone when
    session names it."""
    active, pending = split(found)
    for place, one in enumerate(pending, 1): one["place"] = place
    return {**found, "flow": flows.counted(found["flow"], active, pending),
            "sections": sections.one(name, found, active, pending, session)}


def summary(repository, source=None):
    """What needs the owner, when something does: a hold, entries waiting with no worker, a gate that looks stuck,
    or an entry that came back within the hour."""
    state, now = repository.snapshot(), time.time()
    if state.get("held"): return {"title": "Needs you", "text": f"The queue is held {state['held']}", "level": "danger"}
    if state.get("waiting") and not state.get("worker"):
        return {"title": "Needs you", "text": f"{len(state['waiting'])} waiting with no worker", "level": "warning"}
    stuck = [found["stuck"] for found in ((state.get("round") or {}).get("gates") or {}).values() if found.get("stuck")]
    if stuck: return {"title": "Needs you", "text": stuck[0], "level": "warning"}
    back = [found for found in state.get("recent") or [] if found.get("state") in ("failed", "conflict")
            and now - found.get("settled", 0) < NEWS]
    if back:
        last = max(found["settled"] for found in back)
        return {"title": "Came back", "level": "warning", "at": last,
                "text": f"{len(back)} {'entry' if len(back) == 1 else 'entries'} came back within the hour"}
    return None


plural = sections.plural
SHARED = ("macs", "devices")  # the signs that are every repository's, since the Macs and devices are


def unreadable(name, why):
    """The Needs attention item of a repository whose queue cannot be read: a few words for why, such as that its
    folder is no longer a Git checkout, with the whole error behind them."""
    if "not a git repository" in why.lower(): brief = "Its folder is no longer a Git checkout."
    elif "no such file or directory" in why.lower(): brief = "Its folder is gone."
    else:
        brief = re.sub(r"`[^`]*` exited \d+: ", "", why).split("\n")[0].strip()
        brief = (brief if len(brief) <= 80 else brief[:79].rstrip() + "…")
        brief = brief[:1].upper() + brief[1:]
    return {"level": "warning", "title": "Cannot read", "text": "Its queue could not be read", "reason": brief,
            "detail": why, "repository": name}


def verdict(parts):
    """The health of every repository's queue at once (views.everywhere), from parts as combine takes them."""
    return views.everywhere([(name, found["health"] if found else None, why) for name, found, why in parts
                             if found is None or found.get("health")])["health"]


def combine(parts, now=None, session=None):
    """Every repository's Queue at once, from parts, [(name, its Queue answer (data), None)] or (name, None, why
    it cannot be read): its health, the day's numbers summed, what needs the owner in any of them, a row for each
    repository, the rounds being tested, the entries in progress and waiting oldest first, and the flow map's
    queues, agents and Macs. An entry or gate carries its repository's name. Its sections (queuekeeper_sections.now)
    are of one agent session's entries alone when session names it."""
    now = time.time() if now is None else now
    read = [(name, found) for name, found, _ in parts if found]
    total = lambda key: sum(found["overview"]["counts"].get(key) or 0 for _, found in read)
    def summed(key):
        series = [found["overview"].get("trend", {}).get(key) or [] for _, found in read]
        return [sum(values) for values in zip(*series)] if series and all(series) else []
    rows, lines, rounds, active, pending = [], [], [], [], []
    farm_line = None
    for name, found, why in parts:
        if found is None:
            rows.append({"name": name, "level": "warning", "headline": "Cannot be read", "detail": why, "error": why})
            continue
        shown, current = found["overview"], found.get("round")
        mine, waiting = split(found)
        tag = lambda entries: [{**one, "repository": name} for one in entries]
        active.append(tag(mine))
        pending.append(tag(waiting))
        median = (shown.get("trend") or {}).get("medianGateSeconds")
        if current:
            rounds.append({**current, "repository": name, "usualGateSeconds": sections.usual_gate(shown.get("trend")),
                           "gates": [{**one, "repository": name} for one in current.get("gates") or []]})
        rows.append({"name": name, "level": shown["level"], "headline": shown["headline"], "detail": shown["detail"],
                     "health": {key: (found.get("health") or {}).get(key) for key in ("level", "label", "verdict")},
                     "worker": found.get("worker"), "held": found.get("held"), "counts": shown["counts"],
                     "landedTrend": (shown.get("trend") or {}).get("landed") or [], "medianGateSeconds": median,
                     "testing": len(mine), "gates": len((current or {}).get("gates") or []), "blocks": found.get("blocks") or [],
                     "recent": [{**one, "repository": name} for one in found.get("recent") or []
                                if one.get("state") in SETTLED][:LANDED],
                     "settledToday": (shown["counts"].get("landed") or 0) + (shown["counts"].get("cameBack") or 0)})
        for line in shown.get("lines") or []:
            if line.get("level") not in ("danger", "warning"): continue
            if line.get("panel") == "farm": farm_line = farm_line or line
            else: lines.append({**line, "repository": name})
    if farm_line: lines.append(farm_line)
    lines.sort(key=lambda line: line.get("level") != "danger")
    submitted = lambda one: one.get("submitted") or 0
    answer = {"health": verdict(parts),
              "counts": {"waiting": total("waiting"), "landed": total("landed"), "cameBack": total("cameBack"),
                         "testing": sum(map(len, active))},
              "trend": {key: summed(key) for key in ("waiting", "landed", "cameBack")},
              "worker": any(found.get("worker") for _, found in read),
              "repositories": rows, "lines": lines, "rounds": rounds,
              "attention": sorted([*({**one, "repository": name} for name, found in read for one in found.get("attention") or []),
                                   *(unreadable(name, why) for name, found, why in parts if found is None)],
                                  key=lambda one: ({"danger": 0, "warning": 1}.get(one["level"], 2), -(one.get("at") or now))),
              # Oldest first across repositories, each repository's own order kept, as merge takes only the heads.
              "active": list(heapq.merge(*active, key=submitted)), "pending": list(heapq.merge(*pending, key=submitted)),
              "flow": flows.combined(read, now)}
    return {**answer, "sections": sections.everywhere(answer, session), "tower": tower(answer, now),
            "ownerInbox": sections.owner_inbox(read, [name for name, found, _ in parts if found is None]) if not session else None}


# The Queues picture: a column shows its first SHOWN blocks and folds the rest into one; the idle queues are named,
# the first IDLE of them.
SHOWN, IDLE = 6, 8
BLOCKS = {"testing": "testing", "waiting": "testing waiting", "late": "testing late", "queued": "queued"}


def tower_block(block, name, now):
    """A block of a column as the page draws it: its style, its minutes, its entries' subjects, when it lands, and
    how far its run has got (share) where one is running."""
    entries, state = block["entries"], block["state"]
    began = block.get("began")
    share = None
    if state in ("testing", "late") and sections.number(began):
        share = 1 if state == "late" else max(0, min(1, (now - began) / max(60, block["top"] - began)))
    when = ("waiting for a Mac" if state == "waiting" else "past its usual time" if state == "late"
            else ["lands ", sections.at(block["lands"], "minute")] if block["lands"] else "time unknown")
    first = entries[0]
    return {"kind": BLOCKS[state], "minutes": (block["top"] - block["from"]) / 60, "subject": first.get("subject") or first["id"],
            "title": "\n".join(one.get("subject") or "" for one in entries), "when": when, "late": state == "late", "share": share,
            "plus": f"+{len(entries) - 1}" if len(entries) > 1 else None, "link": sections.to_entry(name, first["id"]), "entries": len(entries)}


def settled_row(one, name, said_landed):
    back = one.get("state") != "landed"
    return {"repository": one.get("repository") or name, "id": one.get("id"), "subject": one.get("subject"), "back": back,
            "said": ["came back " if back else said_landed, sections.at(one.get("settled"), "roughly")],
            "link": sections.to_entry(one.get("repository") or name, one.get("id"))}


def tower(answer, now):
    """The Queues picture of every repository's queue, as the page draws it: a column for each queue with something
    testing or waiting or a hold, its blocks stacked by when each may land (views.queue's blocks) and below main
    the last LANDED that landed or came back; the idle queues named; or, when every queue is idle, the last LANDED
    that landed or came back anywhere."""
    repositories = [row for row in answer["repositories"] if not row.get("error")]
    if not repositories: return {"empty": "No repository has a queue yet. One appears here once qk land or qk queue add is run in it."}
    columns, idle, midnight = [], [], time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    for row in repositories:
        name = row["name"]
        blocks = row.get("blocks") or []
        drawn = [tower_block(block, name, now) for block in blocks]
        if len(blocks) > SHOWN:
            rest = blocks[SHOWN - 1:]
            more = sum(len(block["entries"]) for block in rest)
            drawn[SHOWN - 1:] = [{"kind": "queued more", "minutes": (rest[-1]["top"] - rest[0]["from"]) / 60, "subject": f"+{more} more",
                                  "title": "\n".join(one.get("subject") or "" for block in rest for one in block["entries"]),
                                  "when": ["last lands ", sections.at(rest[-1]["top"], "minute")] if all(block["lands"] for block in rest) else "times unknown",
                                  "late": False, "share": None, "plus": None, "link": sections.to_panel("queue", name), "entries": more, "more": True}]
        jobs = sum(len(block["entries"]) for block in blocks)
        if not jobs and not row.get("held"):
            idle.append(row)
            continue
        stopped = not row.get("worker") and jobs > 0
        recent = row.get("recent") or []
        landed = [settled_row(one, name, "") for one in recent[:LANDED]]
        today = max(0, (row.get("settledToday") or 0) - sum((one.get("settled") or 0) >= midnight for one in recent[:LANDED]))
        columns.append({"name": name, "link": sections.to_panel("queue", name), "held": bool(row.get("held")),
                        "state": "held" if row.get("held") else "no worker" if stopped else sections.plural(jobs, "job"),
                        "tone": "danger" if row.get("held") else "warning" if stopped else None, "blocks": drawn,
                        "nothing": "held, nothing waiting" if row.get("held") else "nothing waiting", "landed": landed,
                        "more": {"text": f"+{today} more today", "link": sections.to_panel("history", name)} if today else None})
    named = {"queues": [{"name": row["name"], "link": sections.to_panel("queue", row["name"])} for row in idle[:IDLE]],
             "rest": f" and {len(idle) - IDLE} more" if len(idle) > IDLE else ""}
    landed = answer["counts"].get("landed")
    picture = {"columns": columns, "idle": named if idle else None, "lead": "Idle: " if columns else "",
               "main": "main", "mainToday": "main" + (f" · {landed} landed today" if sections.number(landed) else "")}
    if columns: return picture
    last = sorted(({**one, "repository": one.get("repository") or row["name"]} for row in idle for one in row.get("recent") or []),
                  key=lambda one: -(one.get("settled") or 0))[:LANDED]
    return {**picture, "quiet": "The queue is idle: nothing is testing or waiting." if len(idle) == 1
            else f"Every queue is idle: nothing is testing or waiting in any of the {len(idle)}.",
            "last": [settled_row(one, one["repository"], "landed ") for one in last], "queues": "Queues: " if len(idle) > 1 else None}


def everywhere(repositories, query, source=None, lines=None):
    return combine(each(repositories, lambda repository: data(repository, {}, source, lines)), session=query.get("session"))
