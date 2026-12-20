"""The Queue tab: the round's gates and every entry waiting, then the last ones settled; and, as the page's first
view, every repository's at once (everywhere), each repository's own answer combined (combine)."""
import json
from pathlib import Path
import re
import stat
import threading
import time

from queuekeeper import views
from . import each
from .. import now as sections

TITLE, ORDER = "Now", 10  # the Now tab, whose address is still `queue`
ENTRY = ("id", "state", "subject", "note", "branch", "submitted", "settled", "landedAs", "why", "front", "noGate")
GATE = ("lane", "mac", "began", "waiting", "waitingSince", "stuck", "entries", "environmentAttempt", "environmentDispatch",
        "environmentParent", "environmentHost", "environment", "isolation")
# The ends an entry can come to that the Queues picture shows below main, newest first, LANDED of them a repository.
SETTLED, LANDED = ("landed", "failed", "conflict"), 5
# An entry that came back is Home's to mention for this long.
NEWS = 3600
# How far back the Queue tab's Needs attention looks for an entry that came back and a flaky test.
OPEN = 86400
# The busiest agents (agent) the flow map gives a node of their own; the others share one.
AGENTS = 4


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


def gate(role, found):
    shown = {"role": role, "name": sections.role_name(role), **{key: found[key] for key in GATE if found.get(key) is not None}}
    if found.get("log"): shown["log"] = Path(str(found["log"])).name
    phases = [record["phase"] for record in found.get("progress") or [] if isinstance(record, dict) and record.get("phase")]
    if phases: shown["phase"] = phases[-1]
    return shown


def lookup(repository, identifier, state):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,159}", identifier): return None
    for found in [*(state.get("waiting") or []), *(state.get("recent") or [])]:
        if found.get("id") == identifier: return found
    path = repository.directory / "entries" / f"{identifier}.json"
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024: return None
        found = json.loads(path.read_text())
        return found if isinstance(found, dict) and found.get("id") == identifier else None
    except (OSError, ValueError): return None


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


# Each coding agent's name as the flow map shows it, by its key in resources.CODING_AGENTS, and where its worktrees live.
AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
AGENT_WORKTREES = {"claude": "/.claude/worktrees/", "codex": "/.codex/worktrees/"}
PERSON = "Person"


def agent(entry):
    """Who submitted entry, as the flow map names them: the coding agent its submission recorded (resources.coding_agent);
    for one submitted before entries recorded it, the agent whose worktree it was submitted from; then its branch's
    prefix, claude/fix-it being Claude's and ann/fix-it ann's; and a Person for a branch with none. An entry as the page
    is given it (entry) carries this name as "by"."""
    entry = entry or {}
    if entry.get("by"): return entry["by"]  # named already, as entry shows it to the page
    if entry.get("agent") in AGENT_NAMES: return AGENT_NAMES[entry["agent"]]
    directory = str(entry.get("directory") or "") + "/"
    found = next((key for key, where in AGENT_WORKTREES.items() if where in directory), None)
    if found: return AGENT_NAMES[found]
    branch = str(entry.get("branch") or "")
    prefix = branch.split("/", 1)[0] if "/" in branch.strip("/") else None
    return AGENT_NAMES.get(prefix, prefix) if prefix else PERSON


def macs():
    """The farm's Macs as the flow map draws them, from the Farm panel's last reading: none without that panel or
    before its first reading."""
    from . import available, load
    if "farm" not in available(): return []
    farm = load("farm")
    reading = farm.current()[0]
    return [{"name": found.get("name"), "role": found.get("role"), **({"ssh": found["ssh"]} if found.get("ssh") else {}),
             "state": found.get("state"),
             **{key: shown["slots"][key] for key in ("used", "most")}}
            for found in (reading or {}).get("hosts", []) if found.get("state") != "notConfigured"
            for shown in (farm.host(found),)]


def flow(state, gates, now):
    """What the Queue tab's flow map draws: who has entries in the queue (agent), busiest first; the Macs,
    each with the roles of the round's gates that run on it; and the last entry to come back within NEWS, if one did."""
    counts, current = {}, set((state.get("round") or {}).get("entries") or [])
    for found in state.get("waiting") or []:
        testing = found.get("id") in current or found.get("state") in ("testing", "passed")
        one = counts.setdefault(agent(found), {"waiting": 0, "testing": 0})
        one["testing" if testing else "waiting"] += 1
    ranked = sorted(counts.items(), key=lambda item: (-sum(item[1].values()), item[0].casefold()))
    agents = [{"name": name, **one} for name, one in ranked[:AGENTS]]
    if ranked[AGENTS:]:
        rest = [one for _, one in ranked[AGENTS:]]
        agents.append({"name": f"{len(rest)} more", "waiting": sum(one["waiting"] for one in rest),
                       "testing": sum(one["testing"] for one in rest), "more": True})
    plain = lambda name: re.sub(r"^the ", "", str(name or "")).split(" (", 1)[0]
    # A gate's Mac is this Mac, or the farm's Mac its record names by its SSH destination (views.queue's ssh).
    on = lambda found, mac: (found.get("ssh") == mac["ssh"] if mac.get("ssh") and found.get("ssh")
                             else plain(found["mac"]) == plain(mac["name"]))
    farm = [{**mac, "gates": [role for role, found in gates if found.get("mac") and on(found, mac)]} for mac in macs()]
    back = next((found for found in reversed(state.get("recent") or []) if found.get("state") in ("failed", "conflict")
                 and now - (found.get("settled") or 0) < NEWS), None)
    return {"agents": agents, "macs": farm,
            "back": {"agent": agent(back), "id": back.get("id"), "subject": back.get("subject"),
                     "state": back.get("state"), "settled": back.get("settled")} if back else None}


DOCTORED = 60.0  # seconds doctor's findings serve the verdict before they are read again, in a thread of their own
DOCTOR, DOCTOR_LOCK = {}, threading.Lock()


def findings(repository):
    """doctor's findings for repository's queue (views.doctor), as last read; None before the first reading.
    Reading them reads git and the gate logs, so it runs in a thread, at most every DOCTORED seconds."""
    def read():
        found = views.doctor(repository.root)
        with DOCTOR_LOCK: DOCTOR[repository.root] = {"findings": found, "at": time.time(), "busy": False}
    with DOCTOR_LOCK:
        kept = DOCTOR.setdefault(repository.root, {"findings": None, "at": 0.0, "busy": False})
        if not kept["busy"] and time.time() - kept["at"] > DOCTORED:
            kept["busy"] = True
            threading.Thread(target=read, daemon=True).start()
        return kept["findings"]


# Whether this process reads no Mac and no device itself but takes what Queuekeeper keeps (command.from_kept), so
# that an idle queue's health is not left unknown before any is kept (health.assess's unasked).
UNASKED = False


def view(repository):
    """repository's queue view (views.queue): its snapshot with the core's judgments of it, its health judged from
    the Farm panel's last readings of the Macs and devices, which it keeps fresh, and doctor's last findings: the
    same verdict as `qk queue health`, without asking a Mac."""
    from . import available, load
    fleet = None
    if "farm" in available():
        farm = load("farm")
        reading, at, _ = farm.current()
        with farm.LOCK:
            fleet = {"at": at, "detail": dict(farm.STATE.get("detail") or {}), "devices": farm.STATE.get("devices"),
                     "environmentHosts": (reading or {}).get("hosts") or []}
    return views.queue(repository.root, state=repository.snapshot(), journal=repository.events(), fleet=fleet,
                       findings=findings(repository), unasked=UNASKED, kept=False)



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

def data(repository, query):
    from . import load
    state = view(repository)
    current = state.get("round") or {}
    gates = list((current.get("gates") or {}).items())  # in the order they land, as the view gives them
    found = {**({"detail": detail(repository, query, state)} if query.get("entry") or query.get("gate") else {}),
            "overview": load("home").data(repository, query, state["usualGate"]), "health": state["health"],
            "worker": bool(state.get("worker")), "held": state.get("held"),
            "round": {"name": current.get("round"), "base": current.get("base"), "entries": current.get("entries") or [],
                      "bisect": current.get("bisect"), "gates": [gate(role, found) for role, found in gates]}
            if current.get("round") else None,
            "waiting": [entry(found) for found in state.get("waiting") or []],
            "recent": [entry(found) for found in reversed(state.get("recent") or [])],
            "ungated": state.get("ungated") or [], "flow": flow(state, gates, time.time()),
            "attention": state["attention"],
            "actionableOutcomes": [actionable_outcome(one) for one in state.get("actionableOutcomes", [])],
            # The stack of when each may land, its entries as the page is given them (entry), with no path in them.
            "blocks": [{**block, "entries": [entry(one) for one in block["entries"]]} for block in state["blocks"]]}
    return finish(repository.name, found, query.get("session"))


def finish(name, found, session=None):
    """A repository's Queue answer found, completed by what it says of itself: each waiting entry's place, the flow map's
    counts, and the sections any UI draws (queuekeeper_dashboard.now), of one agent session's entries alone when
    session names it."""
    active, pending = split(found)
    for place, one in enumerate(pending, 1): one["place"] = place
    current = found.get("round") or {}
    return {**found, "flow": {**found["flow"], "waiting": len(pending),
                              "testing": len(current.get("entries") or []) if current.get("gates") else 0},
            "sections": sections.one(name, found, active, pending, session)}


def summary(repository):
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


def split(found):
    """(the entries of a repository's Queue answer found that are being tested, those waiting for a round)."""
    current = found.get("round") or {}
    inside = set(current.get("entries") or []) | {one for gate_ in current.get("gates") or [] for one in gate_.get("entries") or []}
    active = [one for one in found.get("waiting") or [] if one.get("id") in inside or one.get("state") in ("testing", "passed")]
    return active, [one for one in found.get("waiting") or [] if one not in active]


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
    queues, agents and Macs. An entry or gate carries its repository's name. Its sections (queuekeeper_dashboard.now)
    are of one agent session's entries alone when session names it."""
    now = time.time() if now is None else now
    read = [(name, found) for name, found, _ in parts if found]
    total = lambda key: sum(found["overview"]["counts"].get(key) or 0 for _, found in read)
    def summed(key):
        series = [found["overview"].get("trend", {}).get(key) or [] for _, found in read]
        return [sum(values) for values in zip(*series)] if series and all(series) else []
    rows, lines, rounds, active, pending, queues, counts, back = [], [], [], [], [], [], {}, None
    farm_line = None
    for name, found, why in parts:
        if found is None:
            rows.append({"name": name, "level": "warning", "headline": "Cannot be read", "detail": why, "error": why})
            continue
        overview, current = found["overview"], found.get("round")
        mine, waiting = split(found)
        tag = lambda entries: [{**one, "repository": name} for one in entries]
        active += tag(mine)
        pending += tag(waiting)
        median = (overview.get("trend") or {}).get("medianGateSeconds")
        if current:
            rounds.append({**current, "repository": name, "usualGateSeconds": sections.usual_gate(overview.get("trend")),
                           "gates": [{**one, "repository": name} for one in current.get("gates") or []]})
        rows.append({"name": name, "level": overview["level"], "headline": overview["headline"], "detail": overview["detail"],
                     "health": {key: (found.get("health") or {}).get(key) for key in ("level", "label", "verdict")},
                     "worker": found.get("worker"), "held": found.get("held"), "counts": overview["counts"],
                     "landedTrend": (overview.get("trend") or {}).get("landed") or [], "medianGateSeconds": median,
                     "testing": len(mine), "gates": len((current or {}).get("gates") or []), "blocks": found.get("blocks") or [],
                     "recent": [{**one, "repository": name} for one in found.get("recent") or []
                                if one.get("state") in SETTLED][:LANDED],
                     "settledToday": (overview["counts"].get("landed") or 0) + (overview["counts"].get("cameBack") or 0)})
        for line in overview.get("lines") or []:
            if line.get("level") not in ("danger", "warning"): continue
            if line.get("panel") == "farm": farm_line = farm_line or line
            else: lines.append({**line, "repository": name})
        queues.append({"name": name, "waiting": len(waiting), "testing": len(mine), "held": bool(found.get("held")),
                       "worker": bool(found.get("worker"))})
        for one, testing in [*((one, True) for one in mine), *((one, False) for one in waiting)]:
            agent_ = counts.setdefault(agent(one), {"waiting": 0, "testing": 0, "queues": []})
            agent_["testing" if testing else "waiting"] += 1
            if name not in agent_["queues"]: agent_["queues"].append(name)
        for one in found.get("recent") or []:
            if one.get("state") in ("failed", "conflict") and now - (one.get("settled") or 0) < NEWS \
                    and (back is None or one["settled"] > back["settled"]):
                back = {"agent": agent(one), "id": one.get("id"), "subject": one.get("subject"),
                        "state": one.get("state"), "settled": one.get("settled"), "repository": name}
    if farm_line: lines.append(farm_line)
    lines.sort(key=lambda line: line.get("level") != "danger")
    ranked = sorted(counts.items(), key=lambda item: (-(item[1]["waiting"] + item[1]["testing"]), item[0].casefold()))
    agents = [{"name": name, **one} for name, one in ranked[:AGENTS]]
    if ranked[AGENTS:]:
        rest = [one for _, one in ranked[AGENTS:]]
        agents.append({"name": f"{len(rest)} more", "waiting": sum(one["waiting"] for one in rest), "more": True,
                       "testing": sum(one["testing"] for one in rest),
                       "queues": list(dict.fromkeys(queue_ for one in rest for queue_ in one["queues"]))})
    macs_ = []
    for _, found in read:
        for mac in (found.get("flow") or {}).get("macs") or []:
            if not any((kept.get("role") or kept["name"]) == (mac.get("role") or mac["name"]) for kept in macs_):
                macs_.append({**mac, "gates": []})
    for name, found in read:
        for mac in (found.get("flow") or {}).get("macs") or []:
            kept = next(kept for kept in macs_ if (kept.get("role") or kept["name"]) == (mac.get("role") or mac["name"]))
            kept["gates"] += [{"repository": name, "role": role} for role in mac.get("gates") or []]
    submitted = lambda one: one.get("submitted") or 0
    answer = {"health": verdict(parts),
              "counts": {"waiting": total("waiting"), "landed": total("landed"), "cameBack": total("cameBack"),
                         "testing": len(active)},
              "trend": {key: summed(key) for key in ("waiting", "landed", "cameBack")},
              "worker": any(found.get("worker") for _, found in read),
              "repositories": rows, "lines": lines, "rounds": rounds,
              "attention": sorted([*({**one, "repository": name} for name, found in read for one in found.get("attention") or []),
                                   *(unreadable(name, why) for name, found, why in parts if found is None)],
                                  key=lambda one: ({"danger": 0, "warning": 1}.get(one["level"], 2), -(one.get("at") or now))),
              "active": sorted(active, key=submitted), "pending": sorted(pending, key=submitted),
              "flow": {"queues": queues, "agents": agents, "macs": macs_, "back": back}}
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


def flow_map(found, name=None):
    """What the Farm tab's flow map draws, from a Queue answer: one repository's (data), named name, or every
    repository's (combine) when name is None. It is {queues, agents, gates, macs, back, landed, moving}: a queue
    for each repository, each agent with the queues it has entries in, each gate of a round being tested and each
    Mac's gates with their repository, the last entry to come back within NEWS, the day's landings, and whether a
    worker moves the queue."""
    flow = found.get("flow") or {}
    if name is None:
        return {"queues": flow.get("queues") or [], "agents": flow.get("agents") or [], "macs": flow.get("macs") or [],
                "back": flow.get("back"), "landed": found["counts"]["landed"], "moving": bool(found.get("worker")),
                "gates": [{**gate, "round": current.get("name")} for current in found.get("rounds") or []
                          for gate in current.get("gates") or []]}
    current = found.get("round") or {}
    return {"queues": [{"name": name, "waiting": flow.get("waiting", 0), "testing": flow.get("testing", 0),
                        "held": bool(found.get("held")), "worker": bool(found.get("worker"))}],
            "agents": [{**one, "queues": [name]} for one in flow.get("agents") or []],
            "gates": [{**gate, "repository": name, "round": current.get("name")} for gate in current.get("gates") or []],
            "macs": [{**mac, "gates": [{"repository": name, "role": role} for role in mac.get("gates") or []]}
                     for mac in flow.get("macs") or []],
            "back": {**flow["back"], "repository": name} if flow.get("back") else None,
            "landed": found["overview"]["counts"]["landed"], "moving": bool(found.get("worker")) and not found.get("held")}


def everywhere(repositories, query):
    return combine(each(repositories, lambda repository: data(repository, {})), session=query.get("session"))
