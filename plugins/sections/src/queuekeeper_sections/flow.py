"""The flow of the queues, as any panel draws it: who has entries in them, the Macs their gates run on, the entry that
last came back, and the flow map of one repository or of all.

It takes the queue view's ordered classification as given (testing and pending, views.testing_order) and never sorts
an entry into either itself. It reads a repository through `repository` and a source (sources), and knows no panel."""
from pathlib import Path
import re
import time

from . import now as sections, sources

GATE = ("lane", "mac", "began", "waiting", "waitingSince", "stuck", "entries", "environmentAttempt", "environmentDispatch",
        "environmentParent", "environmentHost", "environmentSince", "environment", "isolation")
# An entry that came back is mentioned for this long.
NEWS = 3600
# The busiest agents (agent) the flow map gives a node of their own; the others share one.
AGENTS = 4
# Each coding agent's name as the flow map shows it, by its key in resources.CODING_AGENTS, and where its worktrees live.
AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
AGENT_WORKTREES = {"claude": "/.claude/worktrees/", "codex": "/.codex/worktrees/"}
PERSON = "Person"


def agent(entry):
    """Who submitted entry, as the flow map names them: the coding agent its submission recorded (resources.coding_agent);
    for one submitted before entries recorded it, the agent whose worktree it was submitted from; then its branch's
    prefix, claude/fix-it being Claude's and ann/fix-it ann's; and a Person for a branch with none. An entry as the page
    is given it (queue.entry) carries this name as "by"."""
    entry = entry or {}
    if entry.get("by"): return entry["by"]  # named already, as entry shows it to the page
    if entry.get("agent") in AGENT_NAMES: return AGENT_NAMES[entry["agent"]]
    directory = str(entry.get("directory") or "") + "/"
    found = next((key for key, where in AGENT_WORKTREES.items() if where in directory), None)
    if found: return AGENT_NAMES[found]
    branch = str(entry.get("branch") or "")
    prefix = branch.split("/", 1)[0] if "/" in branch.strip("/") else None
    return AGENT_NAMES.get(prefix, prefix) if prefix else PERSON


def split(found):
    """(the entries of a repository's found.waiting that are being tested, those waiting for a round), each in the
    order the queue view gives their ids (found's testing and pending)."""
    by_id = {one.get("id"): one for one in found.get("waiting") or []}
    return tuple([by_id[one] for one in found[key] if one in by_id] for key in ("testing", "pending"))


def gate(role, found):
    """A gate of the round, as the page is given it."""
    shown = {"role": role, "name": sections.role_name(role), **{key: found[key] for key in GATE if found.get(key) is not None}}
    if found.get("log"): shown["log"] = Path(str(found["log"])).name
    phases = [record["phase"] for record in found.get("progress") or [] if isinstance(record, dict) and record.get("phase")]
    if phases: shown["phase"] = phases[-1]
    return shown


def round_of(current):
    """The round of a queue view (current, its "round") with its gates in the order they land, or None without one."""
    if not current.get("round"): return None
    return {"name": current.get("round"), "base": current.get("base"), "entries": current.get("entries") or [],
            "bisect": current.get("bisect"), "gates": [gate(role, found) for role, found in (current.get("gates") or {}).items()]}


def slots(found):
    """A Mac's admission slots in the macs view (found): how many are used, guaranteed and there at most."""
    held = found.get("slots") or []
    limits = found.get("limits") or {}
    return {"used": sum(1 for slot in held if slot.get("holder") or slot.get("environmentReserved")),
            "guaranteed": limits.get("slots"), "most": limits.get("slotsMax") or len(held)}


def macs(reading):
    """The farm's Macs as the flow map draws them, from a source's reading: none before the first."""
    return [{"name": found.get("name"), "role": found.get("role"), **({"ssh": found["ssh"]} if found.get("ssh") else {}),
             "state": found.get("state"),
             **{key: shown[key] for key in ("used", "most")}}
            for found in (reading or {}).get("hosts", []) if found.get("state") != "notConfigured"
            for shown in (slots(found),)]


def ranked(counts):
    """counts, {agent: {"waiting", "testing", and any lists such as "queues"}}, as the flow map lists them: the AGENTS
    busiest by name, then the rest as one."""
    found = sorted(counts.items(), key=lambda item: (-(item[1]["waiting"] + item[1]["testing"]), item[0].casefold()))
    agents = [{"name": name, **one} for name, one in found[:AGENTS]]
    if found[AGENTS:]:
        rest = [one for _, one in found[AGENTS:]]
        name, waiting, testing = f"{len(rest)} more", sum(one["waiting"] for one in rest), sum(one["testing"] for one in rest)
        # The keys keep the order each answer has always had them in.
        if "queues" not in rest[0]: agents.append({"name": name, "waiting": waiting, "testing": testing, "more": True})
        else: agents.append({"name": name, "waiting": waiting, "more": True, "testing": testing,
                             "queues": list(dict.fromkeys(queue for one in rest for queue in one["queues"]))})
    return agents


def came_back(found):
    return {"agent": agent(found), "id": found.get("id"), "subject": found.get("subject"),
            "state": found.get("state"), "settled": found.get("settled")}


def of(state, gates, reading, now):
    """A repository's part of the flow map, from its queue view (state), its round's gates [(role, gate)] and a
    source's reading of the Macs: who has entries in the queue (agent), busiest first; the Macs, each with the roles of
    the gates that run on it; and the last entry to come back within NEWS, if one did."""
    counts, testing = {}, set(state.get("testing") or [])
    for found in state.get("waiting") or []:
        one = counts.setdefault(agent(found), {"waiting": 0, "testing": 0})
        one["testing" if found.get("id") in testing else "waiting"] += 1
    plain = lambda name: re.sub(r"^the ", "", str(name or "")).split(" (", 1)[0]
    # A gate's Mac is this Mac, or the farm's Mac its record names by its SSH destination (views.queue's ssh).
    on = lambda found, mac: (found.get("ssh") == mac["ssh"] if mac.get("ssh") and found.get("ssh")
                             else plain(found["mac"]) == plain(mac["name"]))
    farm = [{**mac, "gates": [role for role, found in gates if found.get("mac") and on(found, mac)]} for mac in macs(reading)]
    back = next((found for found in reversed(state.get("recent") or []) if found.get("state") in ("failed", "conflict")
                 and now - (found.get("settled") or 0) < NEWS), None)
    return {"agents": ranked(counts), "macs": farm, "back": came_back(back) if back else None}


def counted(flow, active, pending):
    """A repository's part of the flow map (of) with how many entries wait and are being tested (split)."""
    return {**flow, "waiting": len(pending), "testing": len(active)}


def combined(read, now):
    """Every repository's flow map at once, from read, [(name, its part or its Queue answer)]: a queue for each, the
    agents with the queues they have entries in, the Macs with each gate's repository, and the last entry to come back
    within NEWS."""
    queues, counts, back, kept = [], {}, None, []
    for name, found in read:
        mine, waiting = split(found)
        queues.append({"name": name, "waiting": len(waiting), "testing": len(mine), "held": bool(found.get("held")),
                       "worker": bool(found.get("worker"))})
        for one, testing in [*((one, True) for one in mine), *((one, False) for one in waiting)]:
            entry = counts.setdefault(agent(one), {"waiting": 0, "testing": 0, "queues": []})
            entry["testing" if testing else "waiting"] += 1
            if name not in entry["queues"]: entry["queues"].append(name)
        for one in found.get("recent") or []:
            if one.get("state") in ("failed", "conflict") and now - (one.get("settled") or 0) < NEWS \
                    and (back is None or one["settled"] > back["settled"]):
                back = {**came_back(one), "repository": name}
    same = lambda one, other: (one.get("role") or one["name"]) == (other.get("role") or other["name"])
    for _, found in read:
        for mac in (found.get("flow") or {}).get("macs") or []:
            if not any(same(one, mac) for one in kept): kept.append({**mac, "gates": []})
    for name, found in read:
        for mac in (found.get("flow") or {}).get("macs") or []:
            one = next(one for one in kept if same(one, mac))
            one["gates"] += [{"repository": name, "role": role} for role in mac.get("gates") or []]
    return {"queues": queues, "agents": ranked(counts), "macs": kept, "back": back}


def today(journal, now):
    """How many entries landed and came back since local midnight, by the journal."""
    start = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    kinds = [event["kind"] for event in journal if event.get("time", 0) >= start]
    return {"landed": kinds.count("entry.landed"),
            "cameBack": kinds.count("entry.failed") + kinds.count("entry.conflict")}


def part(repository, source):
    """The part of repository's Queue answer the flow map is drawn from, without the rest of that answer: what model
    and everywhere read."""
    state, now = sources.view(repository, source), time.time()
    current = state.get("round") or {}
    found = {"waiting": state.get("waiting") or [], "testing": state["testing"], "pending": state["pending"],
             "recent": list(reversed(state.get("recent") or [])), "round": round_of(current),
             "worker": bool(state.get("worker")), "held": state.get("held"),
             "overview": {"counts": today(repository.events(), now)}}
    flow = of(state, list((current.get("gates") or {}).items()), source.fleet().reading, now)
    return {**found, "flow": counted(flow, *split(found))}


def everywhere(read, now):
    """What model reads of every repository at once, from read, [(name, its part)]."""
    return {"flow": combined(read, now), "counts": {"landed": sum(found["overview"]["counts"]["landed"] for _, found in read)},
            "worker": any(found["worker"] for _, found in read),
            "rounds": [{**found["round"], "gates": [{**one, "repository": name} for one in found["round"]["gates"]]}
                       for name, found in read if found["round"]]}


def model(found, name=None):
    """The flow map of one repository named name, from its part (part) or its Queue answer (queue.data), or of every
    repository when name is None, from everywhere or queue.combine. It is {queues, agents, gates, macs, back, landed, moving}: a queue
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
