"""Reconstruct when backfill alone occupied slots needed by a waiting gate (#600).

The slot timeline always belongs to one Mac. A second Mac can supply the end of a gate's
wait, never a slot interval on the Mac being measured. All times are journal times.
"""
from collections import Counter, defaultdict


def gate_id(entry):
    value = entry.get("gateId")
    return value if isinstance(value, str) and value else None


def terminal(entry):
    """Timing out one slice or declining a farm offer does not end the sender's wait."""
    if entry["event"] in ("admitted", "gate-expired"): return True
    if entry["event"] != "withdrawn" or entry.get("retained"): return False
    return entry.get("outcome") in ("withdrawn", "stopped", "failed", "timed-out")


def unresolved(entries, since, until):
    """Only a reservation with no local endpoint needs evidence from the other Macs."""
    known = {gate_id(entry) for entry in entries if terminal(entry)}
    needed = {}
    for entry in entries:
        info, at = entry.get("backfill"), entry["time"]
        if entry["event"] != "admitted" or not isinstance(info, dict): continue
        if (since and at < since) or (until and at >= until): continue
        key = gate_id(info)
        if key and key not in known: needed[key] = min(at, needed.get(key, at))
    return needed


def attributed(entry):
    """Old writers could count a reservation refusal even after an exclusive holder took
    precedence. Bound each slice before joining. Do not guess which of several causes survived.
    """
    wait = entry.get("wait") or {}
    causes = wait.get("backfillRefusals")
    if not isinstance(causes, dict): return entry
    blockers = wait.get("blockers")
    ahead = blockers.get("wholeHostAhead", 0) if isinstance(blockers, dict) else 0
    if type(ahead) is not int or ahead < 0: ahead = 0
    counts = {key: n for key, n in causes.items() if type(n) is int and n > 0}
    if sum(counts.values()) <= ahead: return entry
    if len(counts) == 1 and ahead:
        counts = {next(iter(counts)): ahead}
    else:
        counts = {}
    return {**entry, "wait": {**wait, "backfillRefusals": counts}}


def _legacy_gate(job, gates):
    """An older label can identify only a unique, continuous local wait covering admission.
    Never bridge a timeout, reconstruct a remote label or use the next start of that name.
    """
    beside = job["backfill"].get("beside")
    matches = [gate for gate in gates if gate["label"] == beside
               and 0 <= (gate["time"] - job["time"]).total_seconds() <= gate["waited"]]
    if len(matches) == 1 and terminal(matches[0]) and matches[0].get("outcome") != "timed-out":
        return matches[0]
    return None


def _seconds(jobs, stop, admissions, releases):
    """Sweep the starts and ends once per gate. A segment counts once if any of its
    backfills holds a slot and nothing else does. Missing evidence invalidates the gate.
    """
    first = jobs[0]["time"]
    if any(job["time"] > stop for job in jobs): return None
    targets = {job["identity"] for job in jobs}
    changes = Counter()
    others = Counter()
    for job in jobs:
        owners = job["backfill"].get("otherHolders")
        if owners is not None:
            if not isinstance(owners, list) or not owners: return None
            for owner in owners:
                if not isinstance(owner, str) or owner not in admissions or owner not in releases: return None
                if not admissions[owner]["time"] <= job["time"] <= releases[owner]["time"]: return None
        ended = releases.get(job["identity"])
        if ended is None or ended["event"] != "ended" or ended["time"] < job["time"]: return None
        changes[job["time"]] += 1
        changes[min(stop, ended["time"])] -= 1
    last = max(changes)
    witnessed = False
    for identity, entry in admissions.items():
        if identity in targets or entry["time"] >= last: continue
        ended = releases.get(identity)
        if ended is None:
            # An old unpaired admission is irrelevant if the guard snapshot at the first
            # backfill excludes it. A release during the interval cannot be assumed.
            if entry["time"] < first and jobs[0]["backfill"].get("otherHolders"): continue
            return None
        if entry["time"] <= first <= ended["time"]: witnessed = True
        if ended["time"] <= first: continue
        if ended["event"] != "ended" or ended["time"] < entry["time"]: return None
        others[entry["time"]] += 1
        others[ended["time"]] -= 1
    # Admission requires an existing holder. Without its opening record a rotated
    # journal could otherwise make an entire legacy backfill look like sole occupancy.
    if not witnessed and not jobs[0]["backfill"].get("otherHolders"): return None
    active = held = 0
    seconds, previous = 0.0, first
    for at in sorted(changes.keys() | others.keys()):
        if active and not held: seconds += (at - previous).total_seconds()
        active += changes[at]
        held += others[at]
        previous = at
    return seconds


def blocking(entries, peers, since, until):
    """Positive durations per affected gate and the number of unknown cases. Use the
    whole log for co-holders and endpoints, even when the request filter excludes them.
    """
    admissions, releases, endpoints = {}, {}, defaultdict(list)
    gates, groups = [], defaultdict(list)
    unknown = 0
    for entry in entries:
        event, identity = entry["event"], entry["identity"]
        if event == "admitted": admissions[identity] = entry
        if event in ("ended", "recovered", "reclaimed"): releases.setdefault(identity, entry)
        if event in ("admitted", "withdrawn") and entry.get("wholeHost"): gates.append(entry)
    for stream in (entries, peers):
        for entry in stream:
            if (key := gate_id(entry)) and terminal(entry): endpoints[key].append(entry)
    for job in sorted(admissions.values(), key=lambda e: e["time"]):
        info = job.get("backfill")
        if not isinstance(info, dict): continue
        if (since and job["time"] < since) or (until and job["time"] >= until): continue
        key = gate_id(info)
        if key is None:
            if "gateId" in info or "otherHolders" in info:
                # A damaged reservation ID cannot safely fall back to a label.
                unknown += 1
                continue
            gate = _legacy_gate(job, gates)
            if not gate:
                unknown += 1
                continue
            key = ("legacy", gate["identity"])
            endpoints[key] = [gate]
        groups[key].append(job)
    blocked = []
    for key, jobs in groups.items():
        ends = endpoints[key]
        seconds = _seconds(jobs, ends[0]["time"], admissions, releases) if len(ends) == 1 else None
        if seconds is None: unknown += 1
        elif seconds: blocked.append(seconds)
    return blocked, unknown
