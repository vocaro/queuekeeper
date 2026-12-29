"""`qk queue health`: whether the queue is healthy, in one sentence, with the five signs it is judged by and a
forecast of when the entries waiting land. The dashboard's Queue tab shows the same verdict, from the same function.

It never assumes health. A sign is ok only when a fresh reading confirms it; one whose reading is missing, failed or
stale is unknown, never ok. A definite problem outranks an unknown one, and the verdict is good only when no sign is
unknown. When it cannot tell, it says so and why, and exits UNKNOWN, the agent interface's code for unmeasured, so that
a script never reads an unknown as healthy.

assess is pure: it judges the readings it is given. gather makes them, reading another Mac over SSH and the devices
through Xcode, for the command line; the dashboard passes the readings its Farm tab already keeps."""
import json
import math
import re
import statistics
import sys
import time
from pathlib import Path

OK, WARNING, DANGER, UNKNOWN, IDLE = "ok", "warning", "danger", "unknown", "idle"
RANK = {DANGER: 4, WARNING: 3, UNKNOWN: 2, OK: 1, IDLE: 0}
HEALTHY, ATTENTION, UNKNOWN_STATUS = 0, 1, 3  # exit statuses: 0 healthy or quiet, 1 needs attention, 3 cannot tell

GATES = 20         # the passing gate runs whose median is the usual gate time, newest first
MEDIAN_RUNS = 5    # fewer passing runs than this give no usual time
SLOW = 1.5         # a gate past this many times its usual time is slow
WAIT_LONG = 600    # seconds a gate or round may wait for a Mac, an unlocked screen or admission before it is slow
SILENT = 900       # seconds a running gate may show no movement before it is stuck: its log unchanged, which a
                   # remote gate's heartbeat changes every 300 seconds, and its run here not moved, which a
                   # `qk unittest` says in its own folder (run_progress.moved) and a lane's command in its lane's
                   # log (run_progress.logs_moved) while the gate's log stays as it was
STARTING = 300     # seconds the worker may take between rounds while entries wait
STALE = 90         # seconds after which a Mac's reading no longer says how it is now
CAME_BACK = 6      # the settled entries the came-back sign counts over
SIGNS = ("progress", "pace", "macs", "devices", "cameBack")
TITLES = {"progress": "Progress", "pace": "Pace", "macs": "Macs", "devices": "Devices", "cameBack": "Came back"}
PANELS = {"progress": "queue", "pace": "history", "macs": "farm", "devices": "farm", "cameBack": "history"}
MEMORY = {1: "normal", 2: "warning", 4: "critical"}


def span(seconds):
    """A duration as people say it: 45s, 12m, 1h 05m."""
    seconds = max(0, int(seconds))
    if seconds < 60: return f"{seconds}s"
    if seconds < 3600: return f"{seconds // 60}m"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def clock(at):
    """An epoch time as a local clock time, such as 1:10 PM."""
    return time.strftime("%I:%M %p", time.localtime(at)).lstrip("0")


def upper(text):
    return text[:1].upper() + text[1:]


def entries(count):
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def usual_gate(journal):
    """The median seconds of the last GATES passing runs of the gate lane, or None with fewer than MEDIAN_RUNS."""
    runs = [event["seconds"] for event in journal if event.get("kind") == "gate.ended" and event.get("lane") == "gate"
            and not event.get("isolation") and event.get("status") == 0 and isinstance(event.get("seconds"), (int, float))][-GATES:]
    return statistics.median(runs) if len(runs) >= MEDIAN_RUNS else None


def usual_range(journal):
    """The range a gate usually takes, {"low", "high"} seconds: the median (usual_gate) and the nearest-rank p90 of
    the last GATES passing runs of the gate lane; None with fewer than MEDIAN_RUNS, as for the pace sign."""
    runs = [event["seconds"] for event in journal if event.get("kind") == "gate.ended" and event.get("lane") == "gate"
            and not event.get("isolation") and event.get("status") == 0 and isinstance(event.get("seconds"), (int, float))][-GATES:]
    if len(runs) < MEDIAN_RUNS: return None
    return {"low": round(statistics.median(runs)), "high": round(sorted(runs)[max(math.ceil(0.9 * len(runs)) - 1, 0)])}


def sign(name, level, text, short=None):
    """A sign: its level, the clause the sentence uses, and a short form for a tile, the clause itself by default."""
    return {"name": name, "title": TITLES[name], "level": level, "text": text, "short": short or upper(text),
            "panel": PANELS[name]}


def worst(found):
    return max(found, key=lambda item: RANK[item[0]]) if found else (IDLE, "")


def progress(state, journal, usual, now, modified):
    """Whether the round's work is moving: each running gate against the usual gate time and by when it last moved,
    the later of its log's growth and its run's own progress (the gate's moved, GateWatch's), each wait by how long
    it has lasted, and, between rounds, how long the worker has taken to start the next."""
    if state.get("held"): return sign("progress", DANGER, "the queue is held")
    waiting, current = state.get("waiting") or [], state.get("round") or {}
    if waiting and not state.get("worker"): return sign("progress", DANGER, "no worker is running")
    gates = [(role, gate) for role, gate in sorted((current.get("gates") or {}).items()) if isinstance(gate, dict)]
    if not current.get("round"):
        if not waiting: return sign("progress", IDLE, "nothing to run")
        last = max((event.get("time", 0) for event in journal), default=0)
        if now - last < STARTING: return sign("progress", OK, "starting the next round")
        return sign("progress", WARNING, f"{entries(len(waiting))} wait, but no round has started for {span(now - last)}")
    found = []
    since = current.get("waitingSince")
    if current.get("waiting") and isinstance(since, (int, float)) and now - since >= WAIT_LONG:
        found.append((WARNING, f"the round has waited {span(now - since)} for {current['waiting']}"))
    if not gates and not found:
        began = current.get("started")
        if isinstance(began, (int, float)) and now - began >= WAIT_LONG:
            found.append((WARNING, f"the round began {span(now - began)} ago and no gate has started"))
        else: found.append((OK, "the round is starting"))
    for role, gate in gates:
        lane = gate.get("lane") or "lane"
        mac = gate.get("mac") or (gate.get("isolation") or {}).get("physicalHost") or "a Mac not yet chosen"
        # A lane named gate is the gate once: not "the gate gate".
        the = "the gate" if lane == "gate" else f"the {lane} gate"
        if gate.get("stuck"):
            found.append((DANGER, f"{the} is {gate['stuck']}", f"{upper(the)} is stuck"))
            continue
        environment = gate.get("isolation") or {}
        if environment.get("state") == "quarantined":
            found.append((DANGER, "an isolated gate has quarantined cleanup and no verdict", "Cleanup quarantined"))
            continue
        if environment.get("next"):
            found.append((WARNING, "an isolated gate needs a placement or recovery check", "Check isolation"))
            continue
        since = gate.get("waitingSince")
        if gate.get("waiting") and isinstance(since, (int, float)):
            level = WARNING if now - since >= WAIT_LONG else OK
            found.append((level, f"{the} has waited {span(now - since)} for {gate['waiting']}",
                          f"Waiting {span(now - since)} for a Mac"))
            continue
        began = gate.get("began")
        if not isinstance(began, (int, float)):
            found.append((UNKNOWN, f"when {the} began was not recorded"))
            continue
        elapsed = now - began
        changed = modified(gate.get("log"))
        if changed is None:
            found.append((UNKNOWN, f"{the}'s log cannot be read"))
            continue
        moved = gate.get("moved")
        if isinstance(moved, (int, float)) and math.isfinite(moved): changed = max(changed, min(moved, now))
        if now - changed >= SILENT:
            found.append((DANGER, f"{the} on {mac} has written nothing for {span(now - changed)}",
                          f"Silent for {span(now - changed)}"))
            continue
        if lane != "gate" or gate.get("environment"):
            found.append((OK, f"the {lane} lane on {mac} is {span(elapsed)} in"))
        elif usual is None:
            found.append((UNKNOWN, f"the gate on {mac} is {span(elapsed)} in, and there are fewer than {MEDIAN_RUNS} "
                                   "passing gate runs to say how long it usually takes"))
        elif elapsed > SLOW * usual:
            found.append((WARNING, f"the gate on {mac} is {span(elapsed)} in, {elapsed / usual:.1f}× its usual "
                                   f"{span(usual)}", f"{span(elapsed)} in, usually {span(usual)}"))
        else: found.append((OK, f"the gate on {mac} is {span(elapsed)} in, usually {span(usual)}",
                            f"{span(elapsed)} in, usually {span(usual)}"))
    level = worst(found)[0]
    chosen = [item for item in found if item[0] == level]
    return sign("progress", level, "; ".join(item[1] for item in chosen), "; ".join(item[2] for item in chosen if len(item) > 2) or None)


def pace(state, journal, usual, now):
    """Whether entries are landing: how long since the last landed, or since the oldest waiting entry was queued when
    that is later, against the usual gate time."""
    waiting = state.get("waiting") or []
    landed = [event["time"] for event in journal if event.get("kind") == "entry.landed"
              and isinstance(event.get("time"), (int, float))]
    start = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    if not waiting: return sign("pace", IDLE, f"{sum(1 for at in landed if at >= start)} landed today")
    queued = [entry.get("queued") or entry.get("submitted") for entry in waiting]
    queued = [at for at in queued if isinstance(at, (int, float))]
    since = max([max(landed, default=0), min(queued, default=0)])
    if not since: return sign("pace", UNKNOWN, "when the waiting entries were queued was not recorded")
    if usual is None:
        return sign("pace", UNKNOWN, f"there are fewer than {MEDIAN_RUNS} passing gate runs to judge the pace by")
    gap, said = now - since, "the last landed" if since in landed else "the oldest waiting entry was queued"
    if gap > 3 * usual + STARTING:
        return sign("pace", WARNING, f"nothing has landed for {span(gap)}, while a gate usually takes {span(usual)}",
                    f"None landed for {span(gap)}")
    return sign("pace", OK, f"{said} {span(gap)} ago", f"Last landed {span(gap)} ago" if since in landed else None)


def macs(readings, findings, now):
    """Whether each Mac can be read now and has the memory to work: readings is [{"name", "reading", "readAt"}], each
    reading offload_host.pressure's answer, or None when no Mac could be asked."""
    if not readings: return sign("macs", UNKNOWN, "no Mac's reading was made", "Macs not read")
    found = []
    for mac in readings:
        name, reading, at = mac["name"], mac.get("reading"), mac.get("readAt")
        if not isinstance(reading, dict) or reading.get("error"):
            why = reading.get("error") if isinstance(reading, dict) else mac.get("error") or "it did not answer"
            found.append((UNKNOWN, f"{name} could not be read: {why}", f"{name} not read"))
            continue
        if not isinstance(at, (int, float)) or now - at > STALE:
            found.append((UNKNOWN, f"{name} was last read {span(now - at) + ' ago' if isinstance(at, (int, float)) else 'never'}",
                          f"{name} not read lately"))
            continue
        memory = reading.get("memory")
        memory = MEMORY.get(memory, memory)
        short = [finding for finding in findings or [] if finding.get("mac") == name and finding.get("signal") == "short of memory"]
        if memory == "critical": found.append((DANGER, f"{name}'s memory pressure is critical"))
        elif short: found.append((WARNING, short[0].get("diagnosis") or f"{name} is short of memory", f"{name} is short of memory"))
        elif memory == "warning": found.append((WARNING, f"{name}'s memory pressure is at warning"))
        elif memory != "normal": found.append((UNKNOWN, f"{name}'s memory pressure could not be read"))
        else:
            load = reading.get("load")
            found.append((OK, f"{name} is up" + (f", load {load:.1f}" if isinstance(load, (int, float)) else "")))
    for finding in findings or []:
        if finding.get("signal") == "held back on a Mac with spare CPU":
            found.append((WARNING, f"a gate is held back on {finding.get('mac')}, which has spare CPU"))
    level = worst(found)[0]
    chosen = [item for item in found if item[0] == level]
    texts = [item[1] for item in chosen]
    if level == OK: texts = [f"{len(readings)} {'Mac' if len(readings) == 1 else 'Macs'} up, memory normal"]
    short = None if level == OK else (chosen[0][2] if len(chosen[0]) > 2 else None) if len(chosen) == 1 \
        else f"{len(texts)} Macs: see Farm"
    return sign("macs", level, "; ".join(texts), short)


def named(devices, said=""):
    """A few words naming devices, each by its name: one by name, two by both, more by how many; then said."""
    names = [str(device.get("name") or "a device") for device in devices]
    who = names[0] if len(names) == 1 else " and ".join(names) if len(names) == 2 else f"{len(names)} devices"
    return f"{who} {said}".strip()


def devices(record, state):
    """Whether the physical devices the round may need can be used: a device a running gate waits for that is not
    connected stops it; one that needs recovery is a warning. With no device recorded the sign is idle."""
    if record is None: return sign("devices", UNKNOWN, "the devices were not read", "Devices not read")
    if record.get("error"): return sign("devices", UNKNOWN, f"the devices could not be read: {record['error']}", "Devices not read")
    if record.get("deferredTo"): return sign("devices", IDLE, f"managed on {record['deferredTo']}")
    # A device the owner declared always reachable that no Mac has reached for the settle time is an error; one that
    # may be away is offline, which is said and alerts no one.
    declared = record.get("declared") or []
    errors = [device for device in declared if device.get("state") == "unreachable" and device.get("absent") == "error"]
    if errors: return sign("devices", DANGER, "; ".join(device["text"] for device in errors), named(errors, "can't be reached"))
    if record.get("declaredError"):
        return sign("devices", UNKNOWN, f"the declared devices could not be judged: {record['declaredError']}",
                    "Declared devices not judged")
    unknown = [device for device in declared if device.get("state") == "unknown" and device.get("absent") == "error"]
    if unknown: return sign("devices", UNKNOWN, "; ".join(device["text"] for device in unknown), named(unknown, "not yet reached"))
    unrecognized = [device for device in declared if device.get("state") == "unrecognized"]
    if unrecognized:
        return sign("devices", WARNING, "; ".join(device["text"] for device in unrecognized),
                    named(unrecognized, "not recognized"))
    offline = "".join(f"; {device['name']} offline since {device.get('since')}" for device in declared
                      if device.get("state") == "unreachable" and device.get("absent") == "offline")
    found = record.get("devices") or []
    if not found: return sign("devices", IDLE, "none recorded")
    waits = " ".join(str(gate.get("waiting") or "") for gate in ((state.get("round") or {}).get("gates") or {}).values()
                     if isinstance(gate, dict))
    needed = [device for device in found if device.get("name") and device["name"] in waits]
    if record.get("connectionError"):
        level = UNKNOWN if needed else IDLE
        return sign("devices", level, f"their connections could not be checked: {record['connectionError']}",
                    "Device connections not checked")
    missing = [device for device in needed if device.get("connection") != "connected"]
    if missing:
        return sign("devices", DANGER, "; ".join(f"a gate waits for {device['name']}, which is "
                                                 f"{'not detected' if device.get('connection') == 'notDetected' else device.get('connection') or 'not connected'}"
                                                 for device in missing), "A gate waits for " + named(missing))
    recovering = [device["name"] for device in found if device.get("state") in RECOVERING]
    if recovering:
        return sign("devices", WARNING, f"{', '.join(recovering)} needs recovery: `qk devices recover`",
                    named([{"name": name} for name in recovering], "needs recovery" if len(recovering) == 1 else "need recovery"))
    connected = sum(1 for device in found if device.get("connection") == "connected")
    return sign("devices", OK, f"{connected} of {len(found)} connected{offline}")


UNREACHED = ("notDetected", "disconnected", "unavailable", "undeclaredWay")
# A reservation's conditions (reservations.condition) that need recovery: its run ended holding it, or its
# restoration is unproven.
RECOVERING = ("orphan", "uncertain")


def device_standing(device):
    """How one recorded device stands (the devices provider's observations): warning when it needs recovery, is
    connecting, or a declared device has just gone unreached (settling); offline when its declaration allows it to be
    away and no Mac has reached it for the settle time; bad when it is not reached otherwise; reserved while it is
    reserved; good when it is connected and free; and None when its connection is not known."""
    absence = device.get("absence") or {}
    if device.get("state") in RECOVERING or device.get("connection") == "connecting" or absence.get("state") == "settling":
        return "warning"
    if absence.get("state") == "unreachable" and absence.get("absent") == "offline": return "offline"
    if device.get("connection") in UNREACHED: return "bad"
    if device.get("state") != "released": return "reserved"
    return "good" if device.get("connection") == "connected" else None


def came_back(journal):
    """How many of the last CAME_BACK changes settled came back, failed or with a conflict, and how. The patch ID
    counts one change once across retries and rebases (vocaro/queuekeeper#219). A change came back when any of its
    tries did, and failed when any failed. An older event falls back to its tip or entry if its patch is unknown.
    Attribute a failure only when every failed try records the same cause. A warning names up to three recent
    came-back tips in its window, when the journal has them."""
    events = [event for event in journal if event.get("kind") in ("entry.landed", "entry.failed", "entry.conflict")]
    # A legacy retry can share a modern record's patch ID when its exact tip identifies just one patch in the journal.
    patches = {}
    for event in events:
        tip, identity = event.get("tip"), event.get("patchId")
        if isinstance(tip, str) and tip and isinstance(identity, str) and identity:
            if patches.setdefault(tip, identity) != identity: patches[tip] = None
    commits = {}
    for index, event in enumerate(events):
        tip, identity = event.get("tip"), event.get("patchId")
        tip = tip if isinstance(tip, str) and tip else None
        identity = identity if isinstance(identity, str) and identity else patches.get(tip)
        key = ("patch", identity) if identity else ("tip", tip) if tip else ("entry", event.get("entry") or index)
        # Take the change out and put it back, so the window stays ordered by its last settlement.
        kinds, causes, came_back_tip = commits.pop(key, (set(), set(), None))
        kind = event["kind"]
        kinds.add(kind)
        if kind == "entry.failed":
            failure = event.get("failureKind")
            causes.add(failure if failure in ("test", "host") else None)
        commits[key] = kinds, causes, (tip or came_back_tip) if kind != "entry.landed" else came_back_tip
    settled = list(commits.values())[-CAME_BACK:]
    if not settled: return sign("cameBack", IDLE, "nothing settled yet")
    failed = sum(1 for _, causes, _ in settled if causes)
    conflict = sum(1 for kinds, causes, _ in settled if "entry.conflict" in kinds and not causes)
    text = f"{failed + conflict} of the last {len(settled)} commit{'s' if len(settled) != 1 else ''}"
    if failed + conflict < 3: return sign("cameBack", OK, text)
    tests = sum(1 for _, causes, _ in settled if causes == {"test"})
    hosts = sum(1 for _, causes, _ in settled if causes == {"host"})
    unknown = failed - tests - hosts
    how = ", ".join(words for count, words in ((tests, f"{tests} failed verified tests"),
                                               (hosts, f"{hosts} hit confirmed Mac faults"),
                                               (unknown, f"{unknown} failed the lanes"),
                                               (conflict, f"{conflict} conflicted with main")) if count)
    tips = list(dict.fromkeys(tip[:12] for _, _, tip in reversed(settled) if tip))[:3]
    if tips: how += f", recent commits {', '.join(tips)}"
    cause = ": a test, main or a Mac may be at fault" if unknown else ""
    return sign("cameBack", WARNING, f"{text} came back ({how}){cause}", f"{upper(text)} came back")


def forecast(state, usual, now, progressing):
    """When the entries waiting should have landed: what is left of the running gate's usual time, then one more round
    for those not in it, which the worker tests together. None when the usual time is unknown or the round is not
    moving. It assumes nothing comes back."""
    waiting = state.get("waiting") or []
    if not waiting or usual is None or progressing not in (OK, WARNING): return None
    current = state.get("round") or {}
    inside = set(current.get("entries") or [])
    pending = [entry for entry in waiting if entry.get("id") not in inside]
    began = [gate.get("began") for gate in (current.get("gates") or {}).values()
             if isinstance(gate, dict) and gate.get("lane") == "gate" and isinstance(gate.get("began"), (int, float))]
    left = max(usual - (now - min(began)), usual / 4) if began else (usual if inside else 0)
    clears = now + left + (usual if pending else 0)
    return {"waiting": len(waiting), "clearsAt": round(clears)}


def summary(verdict, sentence, found, held, waiting, expected, findings):
    """The verdict in a short plain sentence, from the signs' short forms, for a page's headline: the sentence's
    detail, such as times, Macs and commands, is the signs' own (their text)."""
    shorts = lambda level: [item["short"] for item in found if item["level"] == level]
    joined = lambda said: "; ".join([said[0], *(lower(one) for one in said[1:])]) if len(said) <= 2 \
        else f"{said[0]}; {lower(said[1])}; and {len(said) - 2} more"
    if verdict == "held":
        return "The queue is held for you." if str(held).startswith("for the owner") else "The queue is held."
    if verdict == "stopped": return f"{entries(len(waiting)).capitalize()} wait, but no worker is running."
    if verdict == "stuck": return joined(shorts(DANGER)) + "."
    if verdict == "slow":
        said = shorts(WARNING) + ([f"Doctor has {len(findings)} finding{'' if len(findings) == 1 else 's'}"] if findings else [])
        return joined(said) + "."
    if verdict == "unknown": return "Can't tell: " + lower(joined(shorts(UNKNOWN))) + "."
    return sentence


def lower(text):
    """text with its first letter small, unless its first word is a name, such as Mac or iPad."""
    word = text.split(" ", 1)[0]
    return text if word.startswith("Mac") or not word[1:2].islower() else text[:1].lower() + text[1:]


# What a sign an unasking caller did not read is of, in assess's sentence.
UNREAD = {"macs": "Macs", "devices": "devices"}


def assess(state, journal, now=None, readings=None, record=None, findings=None, modified=None, unasked=False):
    """The verdict on the queue from what was read: state is merge_queue.snapshot's, journal the events oldest first,
    readings each Mac's (macs), record the devices' (devices), findings doctor's (merge_queue.diagnose), modified a
    function from a log's path to when it last changed, or None when it cannot be read. unasked says that the caller
    asks no Mac and no device, as `qk dashboard now` does not: then, with nothing running or waiting, the Macs and
    devices it did not read (None, not a reading that failed) decide nothing, since no work needs them yet, and the
    queue is quiet with them said to be unread. `qk queue health` asks them, so a quiet queue is quiet only with its
    Macs confirmed. Returns {verdict, level, label, sentence, signs, forecast, findings, exitStatus}."""
    now = time.time() if now is None else now
    modified = modified or changed_at
    usual = usual_gate(journal)
    found = [progress(state, journal, usual, now, modified), pace(state, journal, usual, now),
             macs(readings, findings, now), devices(record, state), came_back(journal)]
    findings = [finding for finding in findings or [] if finding.get("signal") not in
                ("held", "no worker", "short of memory", "held back on a Mac with spare CPU")]
    by = lambda level: [item for item in found if item["level"] == level]
    waiting, held = state.get("waiting") or [], state.get("held")
    expected = forecast(state, usual, now, found[0]["level"])
    idle = not held and not waiting and not (state.get("round") or {}).get("round")
    unread = [item for item, input_ in ((found[2], readings), (found[3], record))
              if unasked and idle and input_ is None and item["level"] == UNKNOWN]
    unknown = "; ".join(item["text"] for item in by(UNKNOWN) if item not in unread)
    also = f" What could not be checked: {unknown}." if unknown else ""
    if held:
        owner = str(held).startswith("for the owner")
        verdict, level, label = "held", DANGER, "Waiting on you" if owner else "Held"
        sentence = f"The queue is held {held}. Nothing lands until it is resumed."
    elif waiting and not state.get("worker"):
        verdict, level, label = "stopped", DANGER, "Stopped"
        sentence = f"{entries(len(waiting)).capitalize()} wait, but no worker is running. `qk queue resume` starts one."
    elif by(DANGER):
        # Stuck when work is blocked; with nothing waiting or running, the danger blocks only what comes next.
        busy = waiting or (state.get("round") or {}).get("round")
        verdict, level, label = "stuck", DANGER, "Stuck" if busy else "Needs you"
        sentence = upper("; ".join(item["text"] for item in by(DANGER))) + "." + also
    elif by(WARNING) or findings:
        verdict, level, label = "slow", WARNING, "Slower than usual" if by(WARNING) else "Needs a look"
        said = [item["text"] for item in by(WARNING)]
        if findings:
            signals = sorted({finding['signal'] for finding in findings})
            said.append(f"doctor has {len(findings)} finding{'' if len(findings) == 1 else 's'} ({', '.join(signals)})")
        sentence = upper("; ".join(said)) + "."
        if expected: sentence += f" The {entries(expected['waiting'])} waiting should land around {clock(expected['clearsAt'])}."
        sentence += also
    elif unknown:
        verdict, level, label = "unknown", UNKNOWN, "Can't tell"
        sentence = f"Health can't be determined: {unknown}. Nothing else shows a problem, so the queue may be fine."
    elif waiting or (state.get("round") or {}).get("round"):
        verdict, level, label = "good", OK, "All good"
        sentence = "Everything is moving normally."
        if expected: sentence += f" At this pace the {entries(expected['waiting'])} waiting land by about {clock(expected['clearsAt'])}."
    else:
        verdict, level, label = "quiet", IDLE, "All quiet"
        landed = [event["time"] for event in journal if event.get("kind") == "entry.landed"]
        sentence = "Nothing is waiting." + (f" The last entry landed {span(now - max(landed))} ago." if landed else "") \
            + (f" The {' and '.join(UNREAD[item['name']] for item in unread)} were not read here." if unread else " The Macs are ready.")
    status = HEALTHY if verdict in ("good", "quiet") else UNKNOWN_STATUS if verdict == "unknown" else ATTENTION
    return {"verdict": verdict, "level": level, "label": label, "sentence": sentence, "signs": found,
            "summary": summary(verdict, sentence, found, held, waiting, expected, findings),
            "forecast": expected, "usualGateSeconds": round(usual) if usual else None, "findings": findings,
            "exitStatus": status}


OPEN = 86400  # how far back what needs attention looks for an entry that came back and a flaky test


def reason(why):
    """The first clause of why an entry came back, as a sentence: the queue's reasons go on with what to do, the
    load while the lane ran and each failed test."""
    first = re.split(r"(?<=[a-z0-9)])(?::\s|\.\s)", why.strip(), maxsplit=1)[0].rstrip(".")
    return first[:1].upper() + first[1:] + "." if first else why


def held_reason(why):
    """The first sentence of a hold's cause: merge_queue.worded puts whom the hold is for before it, and who resumes the
    queue after it."""
    cause = re.sub(r"^for (?:the owner|a session)[^:]*:\s*", "", why.strip())
    cause = re.sub(r"; (?:once it is fixed, any session|the session that fixes it, or any session)\b.*$", "", cause, flags=re.S)
    first = re.split(r"(?<=[a-z0-9)`])\.\s", cause, maxsplit=1)[0].rstrip(".")
    return first[:1].upper() + first[1:] + "." if first else why


def attention(state, journal, now=None):
    """What is open in a queue and needs someone, newest first within each level, danger first: a hold, a closure,
    entries waiting with no worker, a gate that looks stuck, each entry that came back within OPEN and whose branch has
    not been queued again since, and each test found flaky within OPEN with its issue. state is merge_queue.snapshot's
    and journal the events oldest first. Each is {level, title, text, at} with the entry, the log or the issue it is
    about when it has one."""
    now = time.time() if now is None else now
    found = []
    if state.get("held"): found.append({"level": DANGER, "title": "Held", "text": f"The queue is held {state['held']}"})
    closure = state.get("closed")
    if isinstance(closure, dict):
        # It reopens by itself at until (vocaro/queuekeeper#286); until then every `qk land` is refused.
        until = closure.get("until")
        found.append({"level": WARNING, "title": "Closed", "at": closure.get("at"),
                      "text": f"Closed to new entries by {closure.get('by') or 'someone'}: {closure.get('why') or 'no reason given'}"
                      + (f". It reopens by itself at {time.strftime('%H:%M', time.localtime(until))}, or sooner with "
                         "`qk queue reopen`" if isinstance(until, (int, float)) else "")})
    if state.get("waiting") and not state.get("worker"):
        found.append({"level": WARNING, "title": "No worker", "text": f"{len(state['waiting'])} waiting with no worker; "
                      "`qk queue resume` starts one"})
    for role, gate in ((state.get("round") or {}).get("gates") or {}).items():
        if gate.get("stuck"):
            found.append({"level": WARNING, "title": "Stuck", "text": f"The {role} {gate.get('lane') or 'lane'}: {gate['stuck']}",
                          **({"log": Path(str(gate["log"])).name} if gate.get("log") else {})})
    again = {}
    for one in [*(state.get("waiting") or []), *(state.get("recent") or [])]:
        if one.get("branch"): again[one["branch"]] = max(again.get(one["branch"], 0), one.get("submitted") or 0)
    for one in reversed(state.get("recent") or []):
        settled = one.get("settled") or 0
        if one.get("state") not in ("failed", "conflict") or now - settled > OPEN: continue
        if one.get("branch") and again.get(one["branch"], 0) > settled: continue
        found.append({"level": WARNING, "title": "Conflict" if one["state"] == "conflict" else "Came back", "at": settled,
                      "text": one.get("subject") or one.get("id") or "an entry",
                      **({"reason": reason(one["why"]), "detail": one["why"]} if one.get("why") else {}),
                      "entry": one.get("id"), **({"session": one["agentSession"]} if one.get("agentSession") else {}),
                      **({"log": Path(str(one["log"])).name} if one.get("log") else {})})
    flaky = {}
    for event in journal:
        if event["kind"] == "test.flaky" and now - event.get("time", 0) <= OPEN and isinstance(event.get("test"), str):
            flaky[event["test"]] = event
    for test, event in sorted(flaky.items(), key=lambda item: -item[1].get("time", 0)):
        found.append({"level": "notice", "title": "Flaky", "at": event.get("time"), "text": test,
                      **({"issue": event["issue"]} if isinstance(event.get("issue"), str) else {})})
    order = {DANGER: 0, WARNING: 1, "notice": 2}
    return sorted(found, key=lambda one: (order[one["level"]], -(one.get("at") or now)))


SHARED = ("macs", "devices")  # the signs that are every repository's, since the Macs and devices are


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def everywhere(parts):
    """The health of every repository's queue at once, from parts, [(name, its verdict (assess), None)] or (name,
    None, why it cannot be read): a sentence naming each repository that needs a look for a reason of its own, held,
    stopped or its own worst sign, then what the Macs and devices say and what could not be checked, said once since
    they are every repository's; the worst level of all that; each sign the worst of that sign's; and the latest
    forecast. None with no part."""
    rank = lambda level: RANK.get(level, 0)
    read = [(name, one) for name, one, _ in parts if one]
    unread = [(name, why) for name, one, why in parts if one is None]
    if not read and not unread: return None
    own = lambda one: max((sign_ for sign_ in one.get("signs") or [] if sign_["name"] not in SHARED),
                          key=lambda sign_: rank(sign_["level"]), default=None)
    def trouble_of(one):
        """(level, label, reason) of a repository's own trouble, or None."""
        if one["verdict"] in ("held", "stopped"):
            return one["level"], one["label"], (one.get("summary") or one["sentence"].split(". ")[0]).rstrip(".")
        worst = own(one)
        if worst and rank(worst["level"]) > rank(UNKNOWN):
            # assess says Stuck only while work waits or runs; an idle queue's danger needs the owner.
            danger = "Stuck" if one.get("label") == "Stuck" else "Needs you"
            return worst["level"], danger if worst["level"] == DANGER else "Slower than usual", worst["short"]
        if one.get("findings"): return WARNING, "Needs a look", f"doctor has {plural(len(one['findings']), 'finding')}"
        return None
    trouble = sorted([(name, found) for name, one in read if (found := trouble_of(one))], key=lambda item: -rank(item[1][0]))
    shared = {}
    for _, one in read:
        for sign_ in one.get("signs") or []:
            if sign_["name"] in SHARED and rank(sign_["level"]) > rank(shared.get(sign_["name"], {}).get("level", IDLE)):
                shared[sign_["name"]] = sign_
    shared_bad = [sign_ for sign_ in shared.values() if rank(sign_["level"]) > rank(UNKNOWN)]
    # A quiet queue's unknown signs are of what nothing needs, left unread by a caller that asks no Mac
    # (assess's unasked): said as not read, never Can't tell.
    unknown = list(dict.fromkeys(sign_["short"] for _, one in read if one["verdict"] != "quiet"
                                 for sign_ in one.get("signs") or [] if sign_["level"] == UNKNOWN))
    idle_unread = [name for name in UNREAD if any(sign_["name"] == name and sign_["level"] == UNKNOWN
                                                  for _, one in read if one["verdict"] == "quiet" for sign_ in one.get("signs") or [])]
    said, fine = [], len(read) - len(trouble)
    if trouble:
        said.append(f"{len(trouble)} of {len(parts)} {'needs' if len(trouble) == 1 else 'need'} a look: "
                    + "; ".join(f"{name}, {why[:1].lower() + why[1:]}" for name, (_, _, why) in trouble) + ".")
    if unread:  # each one's reason is its own item in what needs attention
        names = [name for name, _ in unread]
        said.append(f"{names[0]} cannot be read." if len(names) == 1
                    else f"{', '.join(names[:-1])} and {names[-1]} cannot be read.")
    said += [sign_["short"] + "." for sign_ in shared_bad]
    if unknown: said.append("Can't tell: " + "; ".join([unknown[0], *(lower(one) for one in unknown[1:])]) + ".")
    elif idle_unread: said.append(f"The {' and '.join(UNREAD[name] for name in idle_unread)} were not read here.")
    if trouble or unread:
        if fine: said.append(f"The other {fine} are fine." if fine > 1 else "The other one is fine.")
    elif any(one["verdict"] != "quiet" for _, one in read):
        said.insert(0, f"Every queue is moving normally{'' if len(read) == 1 else f', all {len(read)} of them'}.")
    else:
        said.insert(0, "Nothing is waiting in " + ("the one repository." if len(read) == 1 else f"any of the {len(read)} repositories."))
    levels = [found[0] for _, found in trouble] + [sign_["level"] for sign_ in shared_bad] \
        + ([UNKNOWN] if unknown or unread else [])
    level = max(levels, key=rank, default=OK if any(one["verdict"] != "quiet" for _, one in read) else IDLE)
    if trouble: label = trouble[0][1][1]
    elif shared_bad:
        label = ("Stuck" if any(one.get("label") == "Stuck" for _, one in read) else "Needs you") \
            if level == DANGER else "Needs a look"
    elif unknown or unread: label = "Can't tell"
    else: label = "All good" if level == OK else "All quiet"
    signs = []
    for title in SIGNS:
        found = [(name, sign_) for name, one in read for sign_ in one.get("signs") or [] if sign_["name"] == title]
        if not found: continue
        found.sort(key=lambda item: -rank(item[1]["level"]))
        name, worst_ = found[0]
        shorts = {sign_["short"] for _, sign_ in found}
        bad = [item for item in found if item[1]["level"] not in (OK, IDLE)]
        if len(shorts) == 1 or len(found) == 1: short, text = worst_["short"], worst_["text"]
        elif not bad: short = text = f"Fine in all {len(found)}"
        else:
            more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
            short, text = f"{name}: {worst_['short']}{more}", "; ".join(f"{one}: {sign_['text']}" for one, sign_ in bad)
        signs.append({**worst_, "short": short, "text": text})
    casts = [one["forecast"] for _, one in read if one.get("forecast")]
    forecast = {"waiting": sum(cast["waiting"] for cast in casts), "clearsAt": max(cast["clearsAt"] for cast in casts)} if casts else None
    return {"level": level, "label": label, "sentence": " ".join(said), "signs": signs, "forecast": forecast}


def queue_directory(root):
    """The folder holding the queue at root and its journal: its main checkout's, from a linked worktree too, whose
    .git is a file."""
    from . import git_state
    return (git_state.main_checkout(root) or Path(root)) / ".git" / "queuekeeper-queue"


def changed_at(path):
    """When the file at path last changed, or None when it cannot be read."""
    try: return Path(path).stat().st_mtime if path else None
    except OSError: return None


def gather(root):
    """Read what assess judges, now: the queue, its journal, doctor's findings, each Mac's pressure (another Mac's
    over SSH) and the devices."""
    from . import events, plugins, farm, lane_wait, merge_queue, offload_host, remote
    state = merge_queue.snapshot(root)
    journal = events.read(queue_directory(root))
    try: findings = merge_queue.diagnose(root)[0]
    except Exception: findings = []  # noqa: BLE001 - doctor's own checks never fail the verdict
    readings = [{"name": lane_wait.HERE, "reading": offload_host.pressure(), "readAt": time.time()}]
    try: hosts = farm.destinations()
    except ValueError: hosts = ()
    for host in hosts:
        try: answered = remote.reading_there(host)[0]
        except Exception as error:  # noqa: BLE001 - unknown, never well
            answered = {"error": str(getattr(error, "problem", None) or error)}
        readings.append({"name": lane_wait.farm_mac(host), "reading": answered, "readAt": time.time()})
    try: record = plugins.DEVICES.observations()
    except Exception as error:  # noqa: BLE001
        record = {"error": str(error)}
    return {"state": state, "journal": journal, "readings": readings, "record": record, "findings": findings}


GLYPHS = {OK: "✓", WARNING: "!", DANGER: "✕", UNKNOWN: "?", IDLE: "–"}


def main(root, as_json=False):
    """`qk queue health`: print the verdict, or with as_json the whole of assess's answer; exit 0 when the queue is
    healthy or quiet, 1 when it needs attention and 3 when its health cannot be determined."""
    found = assess(**gather(root))
    if as_json:
        print(json.dumps(found, indent=2))
        return found["exitStatus"]
    print(f"{found['label']}. {found['sentence']}")
    for item in found["signs"]:
        print(f"  {GLYPHS[item['level']]} {item['title']:<10} {item['text']}")
    if found["findings"]: print("`qk queue doctor` says what each finding means and what heals it")
    return found["exitStatus"]
