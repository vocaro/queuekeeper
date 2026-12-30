"""Queuekeeper's public read API: the answers every UI goes through.

A view is one question a dashboard, a conversation pane, a notifier or a script asks, answered with the core's
judgments as versioned JSON: no wording, order or tone, which each UI chooses for itself. `qk view NAME --json`
prints exactly what the view returns, so the command and every UI give the same answer by construction.

A UI in Queuekeeper's Python (the dashboard, notify, watch) reads the core through this module alone; the
architecture tests (tests/architecture/test_queuekeeper_imports.py) refuse any other read of the core's. A UI in
another process reads `qk view NAME --json`, or another `qk ... --json` command, as the Claude pane and the MCP
server do. A judgment a UI needs that no view gives is added here, in the core, never made in the UI: a UI that
judges for itself can disagree with `qk`, as the Farm tab once called a cable-attached iPad disconnected while
`qk devices status` said it was reached.

Each view takes no arguments it does not need and returns a dict with "schemaVersion". A field is added, never
renamed or removed, without raising SCHEMA."""
import json
import os
from pathlib import Path
import re
import stat
import time

from . import __version__, environment_views, health, host_health, landing_estimate, lane_timing, plugins, queue_order, readings, resources, slot_sources, \
    round_feed, trends as figures

SCHEMA = 1
# Environment that puts a process in an admission namespace of its own, such as a test's, which is this Mac's alone.
ISOLATED = ("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE")
# The entry ids entry answers for: no separator and no leading dot or dash, so that one never leaves entries/.
ENTRY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,159}")
RECORD_LIMIT = 1024 * 1024  # the most bytes of one of the queue's records a view reads


def devices():
    """The physical devices the active device provider records (plugins.DEVICES.observations): each one's reservation
    condition (released, held, active, orphan or uncertain), how the farm's Macs reach it (connection: connected,
    undeclaredWay, unavailable, notDetected or unknown; transport; mac, the Mac that reaches it; here, whether that
    is this Mac), its kind and model, its declaration's absence when declared, and its standing (health.device_standing:
    good, reserved, warning, offline, bad, or None when not known). Beside them: deferredTo, the Mac that manages them
    when another does; error; connectionError; checkedAt; declared, each declared device's absence as the devices
    health sign reads it; and declaredError."""
    found = plugins.DEVICES.observations()
    return {"schemaVersion": SCHEMA, **found,
            "devices": [{**row, "standing": health.device_standing(row)} for row in found.get("devices") or []]}


def macs(read=None, read_conditions=None, *, previous=None, now=None):
    """The farm's Macs: each one's admission reading (resources.admissions_now: name, role, state, reasons, limits,
    slots, holders, waiters), with what the core judges of it. Each holder and waiter carries its admissionKind,
    ordinary, wholeHost or exclusive (resources.admission_kind), its slotReason, why it takes the whole Mac, None when
    not known or it does not (slot_sources.words), and its slug, a short ref-safe name for it
    (merge_queue.admission_slug), and each waiter the brief of why it waits
    (resources.waiting_brief). condition is what admission judges it by
    (host_health.condition: CPU busy share and limit, load, memory, screen, health, shortage, hardware), or None when
    not read; standing is good, warning, bad or offline (host_health.standing); holdingBack lists what holds work back there,
    each of cpu, memory, shortage and screen (host_health.holding_back); overLimit says whether its CPU is at or over
    the busy share at which admission opens no slot (host_health.over_limit). Beside them: error, why the admission
    reading failed; conditions, each Mac's condition by role, as the health signs read them (readings.for_health);
    unread, the Macs admission could not read; and heldBack, {Mac: holdingBack} of each Mac something holds back.
    read and read_conditions read the admission reading and the conditions, by default as `qk` does; a reading that
    fails leaves the answer's read false with its error, and conditions that fail leave them None."""
    from . import merge_queue
    read = read or (lambda: resources.admissions_now(here_only=any(os.environ.get(name) for name in ISOLATED), include_paused=True))
    if previous is None: previous = (readings.kept().get("fleet") or {}).get("environmentHosts") or []
    error, reading, conditions = None, None, None
    try: reading = read()
    except Exception as failure:  # noqa: BLE001 - a reading that fails is unknown, never idle
        error = str(failure) or type(failure).__name__
    try: conditions = (read_conditions or readings.read_detail)()
    except Exception:  # noqa: BLE001 - the Macs' conditions are then not known
        conditions = None
    now = time.time() if now is None else now
    hosts = []
    found_hosts = (reading or {}).get("hosts") or []
    # The dashboard keeps the no-active-Mac reading if every paused Mac is filtered out below.
    if len(found_hosts) > 1 and all(host.get("paused") for host in found_hosts if host.get("role") != "here"):
        found_hosts = [*found_hosts, resources.unknown_host("the farm's other Macs", "farm",
                                                           "the farm has no other Mac that takes work now", "notConfigured")]
    for found in found_hosts:
        old = next((item.get("environmentView") for item in previous if
                    (found.get("id") and found["id"] == item.get("id")) or
                    (found.get("role") == item.get("role") == "here")), None)
        environment = environment_views.received(found, now, old)
        # The dashboard includes paused Macs only for registered environments.
        if found.get("paused") and not environment: continue
        if environment and environment.get("state") == "observed" and not environment.get("profiles") and not environment.get("attempts") and not environment.get("userPools"):
            environment = None
            if found.get("paused"): continue
        found = {key: value for key, value in found.items() if key != "environmentInventory"}
        condition = (conditions or {}).get(found.get("role"))
        holders = [{**one, "admissionKind": resources.admission_kind(one), "slotReason": slot_sources.words(one),
                    "slug": merge_queue.admission_slug(one)}
                   for one in found.get("holders") or []]
        waiters = [{**{key: value for key, value in one.items() if key not in ("environment", "environmentJob")},
                    **environment_views.waiter_fields(one), "admissionKind": resources.admission_kind(one),
                    "slotReason": slot_sources.words(one), "slug": merge_queue.admission_slug(one),
                    "brief": resources.waiting_brief(one["reason"]) if one.get("reason") else None}
                   for one in found.get("waiters") or []]
        hosts.append({**found, **({"holders": holders} if "holders" in found else {}),
                      **({"waiters": waiters} if "waiters" in found else {}),
                      **({"environmentView": environment} if environment else {}),
                      "condition": condition, "standing": host_health.standing(found.get("state"), condition),
                      "holdingBack": host_health.holding_back(condition) if condition else [],
                      "overLimit": host_health.over_limit(condition)})
    if any(host.get("paused") for host in hosts):
        hosts = [host for host in hosts if host.get("state") != "notConfigured"]
    return {"schemaVersion": SCHEMA, "error": error, "read": reading is not None, "hosts": hosts, "conditions": conditions,
            "unread": [found["name"] for found in hosts if found.get("state") not in ("observed", "notConfigured", "offline")],
            "heldBack": {found["name"]: found["holdingBack"] for found in hosts if found["holdingBack"]}}



def fleet(last=None, read_macs=None, read_devices=None):
    """The Macs (macs) and the devices (devices) read together, as the dashboard's Farm tab reads them, and kept for
    every process to share (readings.store_fleet), so that `qk dashboard now` has them without asking a Mac. When
    the admission reading is made but the Macs' conditions cannot be read, last, the conditions of an earlier
    reading, stand in for them, judged as macs judges them. read_macs and read_devices read them, by default as
    `qk view macs` and `qk view devices` do; devices that cannot be read are {"error": why}. Returns {macs, devices,
    kept}, kept saying whether the conditions were kept."""
    found = (read_macs or macs)()
    if found["read"] and found["conditions"] is None and last:
        hosts = []
        for host in found["hosts"]:
            condition = last.get(host.get("role"))
            hosts.append({**host, "condition": condition, "standing": host_health.standing(host.get("state"), condition),
                          "holdingBack": host_health.holding_back(condition) if condition else [],
                          "overLimit": host_health.over_limit(condition)})
        found = {**found, "hosts": hosts, "conditions": last,
                 "heldBack": {host["name"]: host["holdingBack"] for host in hosts if host["holdingBack"]}}
    try: inventory = (read_devices or devices)()
    except Exception as error:  # noqa: BLE001 - the devices are then unknown, with why
        inventory = {"schemaVersion": SCHEMA, "error": str(error) or type(error).__name__, "devices": []}
    kept = False
    environments = environment_hosts(found)
    if found["conditions"] is not None:
        try: readings.store_fleet(found["conditions"], inventory, environment_hosts=environments)
        except OSError: pass
        else: kept = True
    elif environments:
        try: readings.store_environments(environments)
        except OSError: pass
    return {"schemaVersion": SCHEMA, "macs": found, "devices": inventory, "kept": kept}


def environment_hosts(found):
    """Keep only the environment facts with their physical parent, not a second admissions reading."""
    if not found.get("read"): return None
    return [{key: host[key] for key in ("name", "role", "mac", "id", "environmentView") if key in host}
            for host in found.get("hosts", []) if "environmentView" in host]


def gate_environment(hosts, found, repository, round_, peers=()):
    """One gate's observed guest or wait, when the receiver can identify it."""
    return environment_views.gate(hosts, found, repository, round_, peers)


def environment_requests(entry):
    """The declared requests alone do not establish placement."""
    return [{"lane": lane, **request._asdict(), "state": "requested"}
            for lane, value in (entry.get("isolationRequirements") or {}).items()
            if (request := environment_views.requirement(value))]


def environment_history(entry):
    """One public row per dispatch, including entries older than the snapshot window."""
    return environment_views.history(entry)


def age_environment_hosts(hosts, *, lost=False):
    """Let last-known guests stand, but never present an expired reading as current."""
    return [{**host, "environmentView": environment_views.age(host["environmentView"], time.time(), lost=lost)}
            if "environmentView" in host else host for host in hosts]


def snapshot(root, recent=20):
    """The queue's state at root as `qk queue status --json` prints it (merge_queue.snapshot), with its last recent
    settled entries: the worker, any hold, the round's account, the entries waiting, and who closed it and why; and
    testing and pending, the ids of the waiting entries as testing_order sorts them."""
    from . import merge_queue
    found = merge_queue.snapshot(root, recent)
    return {"schemaVersion": SCHEMA, **found, **testing_order(found)}


def testing_order(state):
    """The ids of state's waiting entries, state being a queue's snapshot: testing, those in the round or in any of
    its gates, or whose own state is testing or passed, in the order the snapshot has them; and pending, those that
    wait for a round, in the order the worker takes them (queue_order.round_order). Every UI shows the two as given."""
    waiting, current = state.get("waiting") or [], state.get("round") or {}
    inside = set(current.get("entries") or []) | {
        one for gate in (current.get("gates") or {}).values() for one in gate.get("entries") or []}
    testing = [one for one in waiting if one.get("id") in inside or one.get("state") in ("testing", "passed")]
    pending = queue_order.round_order(one for one in waiting if one not in testing)
    return {"testing": [one.get("id") for one in testing], "pending": [one.get("id") for one in pending]}


def _read_record(path, follow=True):
    """The text of one of the queue's records, a regular file of RECORD_LIMIT bytes at most. It raises
    FileNotFoundError for none, OSError for one that cannot be read, and ValueError, whose first argument is
    notAFile, oversized or unreadable, for one that is not such a record. It never follows a link when not follow,
    and never waits on a pipe."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode): raise ValueError("notAFile")
        with os.fdopen(descriptor, "rb", closefd=False) as stream: found = stream.read(RECORD_LIMIT + 1)
    finally: os.close(descriptor)
    if len(found) > RECORD_LIMIT: raise ValueError("oversized")
    try: return found.decode()
    except UnicodeDecodeError: raise ValueError("unreadable") from None


def entry(root, identifier, state=None, directory=None):
    """One entry of the queue at root by its id, however long ago it settled: entry, its record, or None with
    problem, why there is none: unsafeId, an id no entry can have (ENTRY_ID); missing; notAFile, a link or anything
    else that is not a regular file; oversized, over RECORD_LIMIT bytes; or unreadable, one that cannot be read or
    is not this entry's record. state, a snapshot or queue view the caller holds, is looked in first, its waiting and
    recent entries, so that one it has is answered as it has it. directory names the queue's folder in place of
    root's (place), for a process given only that."""
    found = lambda record=None, problem=None: {"schemaVersion": SCHEMA, "id": identifier, "entry": record, "problem": problem}
    if not isinstance(identifier, str) or not ENTRY_ID.fullmatch(identifier): return found(problem="unsafeId")
    for one in [*((state or {}).get("waiting") or []), *((state or {}).get("recent") or [])]:
        if one.get("id") == identifier: return found(one)
    directory = Path(place(root)["queue"]) if directory is None else Path(directory)
    path = directory / "entries" / f"{identifier}.json"
    try:
        # A record that is a link is not read, whatever it names.
        if stat.S_ISLNK(path.lstat().st_mode): return found(problem="notAFile")
        record = json.loads(_read_record(path, follow=False))
    except FileNotFoundError: return found(problem="missing")
    except ValueError as failure:
        return found(problem=failure.args[0] if failure.args[0] in ("notAFile", "oversized") else "unreadable")
    except (OSError, RecursionError): return found(problem="unreadable")
    if not isinstance(record, dict) or record.get("id") != identifier: return found(problem="unreadable")
    return found(record)


def hold(root, directory=None):
    """The queue's hold now, read from the queue at root: held, why it is held, or None when it is not; and error,
    why the hold could not be read, which leaves held None and says nothing of whether there is one. directory names
    the queue's folder in place of root's (place), for a process given only that."""
    directory = Path(place(root)["queue"]) if directory is None else Path(directory)
    held, error = None, None
    try: held = _read_record(directory / "hold").strip()
    except FileNotFoundError: pass
    except (OSError, ValueError) as failure: error = str(failure) or type(failure).__name__
    return {"schemaVersion": SCHEMA, "held": held, "error": error}


def kept(*roots, begin=None):
    """The Macs', the devices' and doctor's readings as Queuekeeper last kept them (readings.ask), for a UI that must
    answer at once: fleet, {at, detail, devices} or None before any is kept, and doctor, {root: findings or None}
    for each of roots. When they are old for roots, a reading starts in a process of its own (by begin, if given),
    which the next to ask has."""
    found = readings.ask(list(roots), begin=begin)
    fleet = found.get("fleet")
    if fleet and fleet.get("environmentHosts"):
        fleet = {**fleet, "environmentHosts": [{**host, "environmentView": environment_views.age(host["environmentView"], time.time())}
                                               for host in fleet["environmentHosts"]]}
    return {"schemaVersion": SCHEMA, "fleet": fleet,
            "doctor": {str(root): readings.doctor_of(found, root) for root in roots}}


def about():
    """Which Queuekeeper this is: its version, the checkout it runs from (restartable.code_checkout), None for an
    installed copy, and the commit that checkout's next process would run (restartable.head), None without one."""
    from . import restartable
    checkout = restartable.code_checkout()
    try: commit = restartable.head(checkout) if checkout else None
    except Exception: commit = None  # noqa: BLE001 - a checkout Git cannot read has no commit to say
    return {"schemaVersion": SCHEMA, "version": __version__, "checkout": str(checkout) if checkout else None, "commit": commit}


def range_words(low, high):
    """How Queuekeeper says a range of seconds (lane_timing.range_words: 18m–20m, 1h–1h 5m, or 12m when both ends
    round alike), so that a UI says a usual time as `qk` does. Wording, no judgment."""
    return lane_timing.range_words(low, high)

RECENT = 20  # the settled entries the queue view carries, newest last
ORDER = {"batch": 0, "older half": 1, "newer half": 2, "stacked": 3}  # a round's gates in the order they land


def landing(found, now):
    """When an entry may land, from its snapshot's estimate (landing_estimate.estimates, seconds from the snapshot):
    {"from", "to", "rounds", "basis"} as clock times, or {"unknown": why, "brief": a few words for it
    (landing_estimate.brief)}; None for an entry with no estimate."""
    if not isinstance(found, dict): return None
    if "unknown" in found: return {"unknown": found["unknown"], "brief": landing_estimate.brief(found["unknown"])}
    return {"from": round(now + found["low"]), "to": round(now + found["high"]), "rounds": found["rounds"], "basis": found["basis"]}


def place(folder):
    """Where the queue of the repository holding folder is: root, its main checkout (git_state.main_checkout, so a
    linked worktree's is its main checkout's), its name, and queue, the folder that holds the queue and its journal,
    with exists, whether that folder is there yet. error says why folder is in no repository, whose root is then
    folder itself."""
    from pathlib import Path
    from . import git_state, merge_queue
    root, error = git_state.main_checkout(folder), None  # a linked worktree's, read without running Git
    directory = root and health.queue_directory(root)
    if root is None:
        try:
            found = merge_queue.Queue(folder)  # Git's answer, from a folder inside a checkout or a bare repository too
            root, directory = found.main_checkout, found.directory
        except (OSError, ValueError, RuntimeError) as failure:
            root, error = Path(folder), str(failure) or type(failure).__name__
            directory = root / ".git" / "queuekeeper-queue"
    return {"schemaVersion": SCHEMA, "root": str(root), "name": root.name, "queue": str(directory),
            "exists": directory.is_dir(), "error": error}


def journal(root, most=None, known=None, directory=None):
    """The queue's journal at root (events.read), oldest first: its last most events (every one for None), and mark,
    which changes whenever the journal does. With known, a mark the reader has, events is None when the journal has
    not changed since. directory names the queue's folder in place of root, for a process given only that."""
    from . import events
    directory = health.queue_directory(root) if directory is None else directory
    try:
        status = events.path_of(directory).stat()
        mark = [status.st_ino, status.st_size, status.st_mtime_ns]
    except OSError: mark = None
    if known is not None and mark is not None and list(known) == mark: return {"schemaVersion": SCHEMA, "mark": mark, "events": None}
    found = events.read(directory)
    return {"schemaVersion": SCHEMA, "mark": mark, "events": found if most is None else found[-most:] if most > 0 else []}


def diagnosis(root):
    """What `qk queue doctor` finds of the queue at root (merge_queue.diagnose): its findings, each with its signal,
    diagnosis and remedy, or None with error, why the look could not finish."""
    from . import merge_queue
    try: return {"schemaVersion": SCHEMA, "findings": merge_queue.diagnose(root)[0], "error": None}
    except Exception as failure:  # noqa: BLE001 - a look that fails says why, and finds nothing
        return {"schemaVersion": SCHEMA, "findings": None, "error": str(failure) or type(failure).__name__}


def doctor_errors(root):
    """The errors `qk doctor` fails on that its plugins' checks find (plugins.DOCTOR_CHECKS), each read as `qk doctor
    --check-only` reads it, so that nothing is repaired: errors, each in the check's words, and unrun, each check that
    could not run ({check, error}), which finds nothing. The project's plugins are loaded first (config.load_project_plugins), for
    a process that has not loaded them; loadError says why they could not be."""
    from . import config as configuration, environment_doctor, isolation, merge_queue
    try:
        skipped = configuration.load_project_plugins(Path(root))
        load_error = (f"not approved to run here: {', '.join(module for module, _ in skipped)}; `qk plugins allow` in "
                      "the project approves them") if skipped else None
    except Exception as failure: load_error = str(failure) or type(failure).__name__  # noqa: BLE001
    errors, unrun = [], []
    try: config = merge_queue.config_at(root, merge_queue.MAIN)
    except Exception: config = {}  # noqa: BLE001 - these checks also read the Macs and the device record
    if config.get("lanes"):
        try:
            rows = environment_doctor.inspect_lanes(config, isolation.operator(root), root=root)
            errors += [f"{row['lane']}: {row['reason']}" for row in rows if row["severity"] == "error"]
        except (ValueError, OSError) as failure:
            unrun.append({"check": "isolation", "error": str(failure)})
    if plugins.DOCTOR_CHECKS:
        for check in plugins.DOCTOR_CHECKS:
            pure = plugins.DOCTOR_WITHOUT_REPAIRS.get(check)
            if pure is None: continue
            try: errors += pure(root, config)[0]
            except Exception as failure:  # noqa: BLE001
                unrun.append({"check": getattr(check, "__name__", str(check)), "error": str(failure) or type(failure).__name__})
    return {"schemaVersion": SCHEMA, "errors": errors, "unrun": unrun, "loadError": load_error}


def doctor(root):
    """doctor's findings for the queue at root (diagnosis), kept for every process that reads them
    (readings.store_doctor); None when they cannot be read."""
    import contextlib
    found = diagnosis(root)["findings"]
    with contextlib.suppress(OSError): readings.store_doctor(root, found)
    return found


def queue(root, state=None, journal=None, fleet=None, findings=None, unasked=None, now=None, kept=None):
    """One repository's queue: its snapshot (merge_queue.snapshot: held, closed, worker, round, waiting, recent,
    ungated), with what the core judges of it. Each waiting entry carries landing, when it may land as clock times
    (landing), and each gate of the round ssh, the farm Mac it runs on by its SSH destination, None for this Mac
    (lane_wait.host_of). Beside them: health, the verdict `qk queue health` gives (health.assess); attention, what is
    open and needs someone (health.attention); usualGate, the range a gate usually takes (health.usual_range), None
    with too few runs; testing and pending, the ids of the entries being tested and of those waiting for a round
    (testing_order); and
    blocks, the stack of when each may land (landing_estimate.stack).

    state and journal are the queue's snapshot and events, read from root when not given. fleet is the Macs' and
    devices' kept reading ({at, detail, devices}, as readings keeps it) and findings doctor's; with neither given, both
    are what Queuekeeper keeps (readings.ask), read as `qk dashboard now` reads them, asking no Mac (unasked), unless
    kept is False, as for a caller that keeps its own and has none yet."""
    from . import events, git_state, landing_estimate, lane_wait, merge_queue
    now = time.time() if now is None else now
    root = git_state.main_checkout(root) or root  # the queue is the main checkout's, as the dashboard names it
    state = merge_queue.snapshot(root, RECENT) if state is None else state
    journal = events.read(health.queue_directory(root)) if journal is None else journal
    if kept is None: kept = fleet is None and findings is None
    if kept:
        kept = readings.ask([root])
        fleet, findings = kept.get("fleet") or {}, readings.doctor_of(kept, root)
        unasked = True if unasked is None else unasked
    found = readings.for_health({"at": (fleet or {}).get("at"), "detail": dict((fleet or {}).get("detail") or {})}) if fleet else None
    waiting = [{**one, "landing": landing(one.get("landingEstimate"), now)} for one in state.get("waiting") or []]
    current = state.get("round") or {}
    gates = {role: {**gate, "ssh": lane_wait.host_of(gate.get("mac"))} for role, gate in
             sorted((current.get("gates") or {}).items(), key=lambda item: (ORDER.get(item[0], 9), item[0]))}
    repository = Path(root).name
    hosts = [{**host, "environmentView": environment_views.age(host["environmentView"], now)}
             if host.get("environmentView") else host for host in (fleet or {}).get("environmentHosts", [])]
    peers = [dict(gate, role=role, repository=repository, round=current.get("round")) for role, gate in gates.items()]
    for peer in peers:
        gate = gates[peer["role"]]
        if not gate.get("environment"):
            requests = {one["isolationRequirements"][gate["lane"]] for one in waiting
                        if one.get("id") in (gate.get("entries") or []) and gate.get("lane") in (one.get("isolationRequirements") or {})}
            if len(requests) == 1 and (request := environment_views.requirement(requests.pop())):
                gate["environment"] = request._asdict()
        if match := gate_environment(hosts, {**gate, "role": peer["role"]}, repository, current.get("round"), peers):
            gate["isolation"] = match
            if match.get("attempt"): gate["environmentAttempt"] = match["attempt"]
    if current: state = {**state, "round": {**current, "gates": gates}}
    verdict = health.assess(state, journal, now=now, readings=found, record=(fleet or {}).get("devices"), findings=findings,
                            unasked=bool(unasked))
    order = testing_order({"waiting": waiting, "round": {**current, "gates": gates}})
    by_id = {one.get("id"): one for one in waiting}
    testing, pending = [by_id[one] for one in order["testing"]], [by_id[one] for one in order["pending"]]
    usual = health.usual_range(journal)
    blocks = landing_estimate.stack([{**gate, "role": role} for role, gate in gates.items()], testing, pending,
                                    (usual or {}).get("low") or 300, now)
    attention = health.attention(state, journal, now)
    for gate in gates.values():
        match = gate.get("isolation")
        if not match or not (match.get("next") or match["state"] == "waiting"): continue
        for entry in waiting:
            if entry.get("id") not in (gate.get("entries") or []): continue
            attention.append({"level": "warning", "entry": entry["id"], "session": entry.get("agentSession"),
                              "title": gate.get("lane"), "text": "", "isolation": match,
                              "log": Path(gate["log"]).name if gate.get("log") else None})
    for entry in waiting + (state.get("recent") or []):
        history = environment_history(entry)
        if not history: continue
        last = history[-1]
        if last["outcome"] == "passed": continue
        item = next((one for one in attention if one.get("entry") == entry.get("id")), None)
        if item is not None:
            if "isolation" not in item and (not item.get("log") or item["log"] == last.get("log")):
                item["isolation"] = last
        elif entry in waiting and not any(entry["id"] in gate.get("entries", []) for gate in gates.values()):
            attention.append({"level": "warning", "entry": entry["id"], "session": entry.get("agentSession"),
                              "title": last["lane"], "text": "", "isolation": last, "log": last.get("log")})
    return {"schemaVersion": SCHEMA, **state, "waiting": waiting,
            "round": {**current, "gates": gates} if state.get("round") is not None else None,
            "health": verdict, "attention": attention, "usualGate": usual,
            **order, "blocks": blocks}


def everywhere(parts):
    """Every repository's queue health at once (health.everywhere), from parts, [(name, its verdict, None)] or (name,
    None, why it cannot be read): {"health": the combined verdict, or None with no part}."""
    return {"schemaVersion": SCHEMA, "health": health.everywhere(parts)}


ROUNDS = round_feed.ROUNDS  # the rounds the activity view carries unless more are asked for


def journal_of(root, journal):
    """journal, or the queue's at root, the main checkout's (health.queue_directory), when it is None."""
    from . import events
    return events.read(health.queue_directory(root)) if journal is None else journal


def activity(root, most=ROUNDS, journal=None, now=None):
    """What one repository's queue did, newest first (round_feed.feed): its last most rounds, each with its entries
    and how each ended, whether any came back (cameBack) or landed (landed), its lanes, each with how it ended
    (outcome), and its flaky tests; and the holds, resumes, closures and reopenings among them, each a notice with its
    kind (notice), by, why, was and level. Beside them: total, how many rounds the journal holds, and rounds, most.
    journal is the queue's events, read from root when not given."""
    journal = journal_of(root, journal)
    return {"schemaVersion": SCHEMA, "rounds": most, "total": sum(1 for event in journal if event["kind"] == "round.began"),
            "feed": round_feed.feed(journal, time.time() if now is None else now, most)}


def trends(root, journal=None, now=None):
    """One repository's figures over time, by its journal (queuekeeper.trends): the totals from local midnight to now
    (today) and yesterday's to this time of day (yesterday), today's lane runs (gates), landings by day and hour
    (landings), the seconds of its recent passing gates (gateSeconds), each day's counts (daily), and each lane's
    timing baseline on this Mac beside its recent passing runs (baselines), with the fewest runs a baseline needs
    (fewest); and what the core judges of them (trends.judged): the periods (spans, periods), each run's outcome and
    Mac, the Macs (macs), the gates' durations, each baseline's points and sinceStale, and landedChange."""
    from . import lane_timing
    journal, now = journal_of(root, journal), time.time() if now is None else now
    return {"schemaVersion": SCHEMA, **figures.judged({
        "today": figures.totals(journal, now), "yesterday": figures.totals(journal, now - 86400),
        "gates": figures.gate_runs(journal, now), "landings": figures.landings(journal, now),
        "gateSeconds": figures.gate_seconds(journal), "daily": figures.daily(journal, now),
        "baselines": figures.baselines(root), "fewest": lane_timing.FEWEST})}


def trends_everywhere(parts):
    """Every repository's figures at once (trends.combined), from parts, [(name, its trends view, None)] or (name,
    None, why it cannot be read): the trends view's fields, summed, with repositories, a row for each, its day beside
    yesterday's, landedChange and busyness, or its error."""
    return {"schemaVersion": SCHEMA, **figures.combined(parts)}


def logs(root, name=None, offset=None, before=None, at=None, line=None, find=None, known=None, journal=None, now=None):
    """One repository's queue logs (queue_logs): its worker.log and its newest logs, newest first, each with what its
    name and the journal say of it (round, commit, lane; for a rerun, test and attempt; status, seconds, mac, None for
    this Mac, ended, running) and what the core judges of it: outcome (passed, unmeasured, flaky, failed, running or
    unknown), failed and at. With name, a chunk of that log as queue_logs.read gives it (offset, before, at and line
    say where it starts or ends, find what to look for, known the size whose index the reader already has), with its
    row (log), its reruns, flaky, each line's kinds, and of the whole log lines, tests, failures, failing and writing.
    journal is the queue's events, read from root when not given; a name that is none of the queue's logs is a
    LookupError."""
    from . import queue_logs
    directory, journal = health.queue_directory(root), journal_of(root, journal)
    if name is None: return {"schemaVersion": SCHEMA, "logs": queue_logs.described(directory, queue_logs.listing(directory), journal, now)}
    return {"schemaVersion": SCHEMA, **queue_logs.read(directory, journal, name, offset, before, at, line, find, known, now)}


# Each view by the name `qk view` takes; those in PROJECT take the project's root.
VIEWS = {"devices": devices, "macs": macs, "fleet": fleet, "queue": queue, "activity": activity, "trends": trends, "logs": logs,
         "place": place, "journal": journal, "diagnosis": diagnosis, "doctor-errors": doctor_errors,
         "snapshot": snapshot, "hold": hold, "kept": kept, "about": about}
PROJECT = {"queue", "activity", "trends", "logs", "place", "journal", "diagnosis", "doctor-errors", "snapshot", "hold", "kept"}


def lines(name, answer):
    """A view's answer as plain lines, for a person at a terminal: the same facts, no judgment of their own."""
    if name == "devices":
        if answer.get("error"): return [f"devices could not be read: {answer['error']}"]
        if answer.get("deferredTo"): return [f"devices are managed on {answer['deferredTo']}"]
        found = []
        for row in answer["devices"]:
            where = f" by {row['transport']}" if row.get("transport") else ""
            where += f" on {row['mac']}" if row.get("mac") and not row.get("here") else ""
            absence = f"; {row['absence']['said']}" if (row.get("absence") or {}).get("state") not in (None, "reached") else ""
            found.append(f"{row['name']}: {row['connection']}{where}; {row['state']}; standing {row['standing']}{absence}")
        if answer.get("connectionError"): found.append(f"connections could not be read: {answer['connectionError']}")
        return found or ["no physical devices recorded"]
    if name == "macs":
        if not answer["read"]: return [f"the Macs could not be read: {answer['error']}"]
        found = []
        for host in answer["hosts"]:
            slots = host.get("slots") or []
            used = sum(1 for slot in slots if slot.get("holder") or slot.get("environmentReserved"))
            line = f"{host['name']}: {host.get('state')}; standing {host['standing']}"
            if slots: line += f"; {used} of {(host.get('limits') or {}).get('slotsMax') or len(slots)} slots held"
            if host["holdingBack"]: line += f"; held back by {', '.join(host['holdingBack'])}"
            if host.get("reasons"): line += f"; {'; '.join(host['reasons'])}"
            found.append(line)
            if environment := host.get("environmentView"):
                found.append(f"  VM inventory: {environment['state']}" + (f"; {environment['reason']}" if environment.get("reason") else ""))
                capacity = environment.get("capacity")
                if capacity: found.append(f"  VM slots: {capacity['used']} of {capacity['limit']} (last observed)")
                for profile in environment.get("profiles", []):
                    contract = profile["contract"]
                    found.append(f"  VM {profile['profile']}: {profile['state']}; {profile['inUse']} of {profile['capacity']} leases; "
                                 f"revision {profile['revision']}; {contract.get('os') or 'OS unknown'}, {contract.get('toolchain') or 'toolchain unknown'}")
                    if profile.get("reason"): found.append(f"    {profile['reason']}")
                    if profile.get("next"): found.append(f"    Next check: {profile['next']}")
                for attempt in environment.get("attempts", []):
                    if attempt["state"] == "released": continue
                    job = attempt.get("job") or {}
                    owner = " / ".join(job[key] for key in ("repository", "round", "lane") if key in job) or "job unknown"
                    found.append(f"    guest {attempt['id']}: {attempt['profile']} {attempt['state']}, {owner}, "
                                 f"{resources.duration(attempt['elapsedSeconds'])}; admission {attempt.get('admission') or 'unknown'}")
        return found
    if name == "about":
        return [f"Queuekeeper {answer['version']}" + (f" at {answer['commit'][:12]} from {answer['checkout']}" if answer["commit"] else "")]
    if name == "snapshot":
        return [f"{len(answer.get('waiting') or [])} waiting, {len(answer.get('recent') or [])} recently settled"
                + ("; held" if answer.get("held") else "") + ("; idle" if answer.get("idle") else "")]
    if name == "hold":
        if answer["error"]: return [f"the hold could not be read: {answer['error']}"]
        return [f"held: {answer['held']}" if answer["held"] is not None else "not held"]
    if name == "kept":
        fleet = answer["fleet"]
        found = [f"the Macs and devices kept at {fleet['at']}" if fleet else "the Macs and devices are not kept yet"]
        return found + [f"{root}: doctor's findings " + ("not kept yet" if findings is None else f"kept, {len(findings)}")
                        for root, findings in answer["doctor"].items()]
    if name == "fleet":
        kept = "kept for every process" if answer["kept"] else "not kept: the Macs' conditions were not read"
        return [*lines("macs", answer["macs"]), *lines("devices", answer["devices"]), kept]
    if name == "queue":
        verdict = answer["health"]
        found = [f"{verdict['label']}: {verdict['sentence']}"]
        found += [f"{sign_['title']}: {sign_['level']}, {sign_['short']}" for sign_ in verdict["signs"]]
        usual = answer.get("usualGate")
        found.append(f"a gate usually takes {usual['low']}s to {usual['high']}s" if usual else "too few gate runs for a usual time")
        found.append(f"{len(answer['testing'])} testing, {len(answer['pending'])} waiting")
        found += [f"{one['level']}: {one['title']}: {one['text']}" for one in answer["attention"]]
        return found
    if name in ("activity", "trends"):  # the words `qk queue activity` and `qk queue trends` print
        from . import queue_views
        if name == "trends": return queue_views.trends_lines({**answer, "period": answer["periods"][str(answer["spans"][0])]})
        return [line for one in answer["feed"] for line in queue_views.row_lines(one)] or ["No round has run yet."]
    if name == "logs":
        found = []
        for log in answer["logs"]:
            what = " ".join(str(log[key]) for key in ("lane", "test", "attempt") if log.get(key) is not None)
            found.append(f"{log['name']}: " + (f"{what}, {log['outcome']}" if what else f"{log['size']} bytes"))
        return found or ["the queue has no logs yet"]
    if name == "place":
        return [f"{answer['name']}: queue at {answer['queue']}" + ("" if answer["exists"] else ", not made yet")
                + (f"; {answer['error']}" if answer.get("error") else "")]
    if name == "journal":  # the words `qk queue events` prints
        from . import events
        return [events.words(event) for event in answer["events"] or []]
    if name == "diagnosis":
        if answer["error"]: return [f"the queue's doctor could not finish: {answer['error']}"]
        return [f"{one.get('signal')}: {one.get('diagnosis')}" for one in answer["findings"]] or ["doctor finds nothing wrong"]
    if name == "doctor-errors":
        return ([f"error: {words}" for words in answer["errors"]] + [f"{one['check']} could not run: {one['error']}" for one in answer["unrun"]]
                + ([f"plugins could not be loaded: {answer['loadError']}"] if answer.get("loadError") else [])) or ["no doctor errors"]
    raise KeyError(name)
