"""The farm: the Macs beside this one that take work, as their owner lists them.

One file on the Mac that sends work, farm.json beside its admission log, names each Mac of the farm: the name
queuekeeper calls it by, the SSH destination that reaches it, its hardware UUID and whether it takes work now. The
owner adds a Mac with `qk farm add`, renames it, pauses it while it is out for a while, and removes it for good;
nothing else names a Mac, neither an SSH alias queuekeeper looks for nor a variable. A Mac's name is its own, the
local host name it gave when it was added unless the owner chose another, and can change: its hardware UUID is
what a record keeps, so that a renamed Mac's history stays its own. The Macs are tried in the file's order.

The file also says which Mac keeps the farm's device record, the one record that reserves physical devices
(`deviceRecord`, a Mac of the farm by its hardware UUID and name). Without it, this Mac keeps it, as the Mac that sends work always did.
The owner sets it with `qk farm device-record NAME` on a Mac that sends work but is not the keeper (the owner's
decision, 2026-11-27, vocaro/queuekeeper#211).

A HEAVY_SLOT_DIR namespace keeps its own farm.json, as it keeps its own admission log, so a test's farm is its own.
"""

import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import json
import os
import re
import subprocess
import sys

from . import downtime, offload_host, trial

FILE = "farm.json"
VERSION = 1
ACTIVE, PAUSED = "active", "paused"
# The key of a paused Mac that records its pause: {"reason", "owner", "at"}, the reason or owner None when not given.
# pausedBecause repeats the reason, "" for none: a Queuekeeper from before this key shows that one, and takes it out
# or replaces it, leaving this one, when it resumes or pauses the Mac. A record is believed only while they agree
# (believed), so that a later pause is never put down to the session that made an earlier one.
PAUSE = "pause"
# A Mac's name: what a local host name may be, so that the name a Mac gives of itself serves.
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")
# Words a command already gives another meaning.
RESERVED = {"here", "this", "none", "off", "all"}
# An SSH destination, as ssh takes it: an alias of ~/.ssh/config, a host name or USER@HOST. Never an option.
DESTINATION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*")


def path():
    return offload_host.admission_directory() / FILE


def contents():
    """The farm file's object, None when there is none or a trial runs (trial.py). Its Macs are read()'s to check."""
    if trial.active(): return None
    try:
        found = json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"{path()} cannot be read as the farm's Macs: {error}") from None
    return found if isinstance(found, dict) else {"macs": None}


# What read() and device_record() take for the farm file when they are to read it themselves.
UNREAD = object()


def read(found=UNREAD):
    """The farm's Macs, in the order they are tried: each {"id", "name", "ssh", "state", "added"}, and
    "pausedBecause" and PAUSE while paused. No file is no Mac. A file that is not a farm stops whatever reads it, with what is
    wrong, rather than sending work past the Macs it names. A trial's farm has no Mac (trial.py)."""
    effective = found is UNREAD
    found = contents() if effective else found
    if found is None: return []
    macs = found.get("macs")
    if not isinstance(macs, list) or found.get("version") != VERSION:
        raise ValueError(f"{path()} is not a version {VERSION} farm: write it with `qk farm add`")
    for mac in macs:
        if not (isinstance(mac, dict) and isinstance(mac.get("name"), str) and NAME.fullmatch(mac["name"])
                and isinstance(mac.get("ssh"), str) and DESTINATION.fullmatch(mac["ssh"])
                and mac.get("state") in (ACTIVE, PAUSED)):
            raise ValueError(f"{path()} holds a Mac without a name, an SSH destination or a state: {mac!r}")
    if len({mac["name"].lower() for mac in macs}) != len(macs):
        raise ValueError(f"{path()} names two Macs alike")
    for mac in macs:
        if PAUSE in mac and not believed(mac): del mac[PAUSE]
        if effective and mac["state"] == ACTIVE and (why := offload_host.scheduled_downtime(mac.get("downtime"))):
            mac.update(state=PAUSED, pausedBecause=why)
    return macs


def believed(mac):
    """Whether the Mac's PAUSE is of the pause it is under, and is one this toolkit wrote."""
    found = mac[PAUSE]
    return (mac["state"] == PAUSED and isinstance(found, dict) and isinstance(found.get("at"), str)
            and all(found.get(key) is None or isinstance(found[key], str) for key in ("reason", "owner"))
            and mac.get("pausedBecause") == (found.get("reason") or ""))


def pause_record(mac):
    """Why, by which session and when a paused Mac was paused: {"recorded", "reason", "owner", "at"}. recorded is
    False for a pause that kept neither a session nor a time, as an earlier Queuekeeper's does not."""
    found = mac.get(PAUSE)
    reason = mac.get("pausedBecause")
    return {"recorded": found is not None, "reason": reason if isinstance(reason, str) and reason else None,
            "owner": (found or {}).get("owner"), "at": (found or {}).get("at")}


def paused():
    """The Macs that are paused, in order."""
    return [mac for mac in read() if mac["state"] == PAUSED]


def active():
    """The Macs that take work now, in order."""
    return [mac for mac in read() if mac["state"] == ACTIVE]


def destinations():
    """The SSH destinations of the Macs that take work now, in order."""
    return tuple(mac["ssh"] for mac in active())


def resting():
    """The paused Macs by SSH destination, each with what a message says of its pause. Work that already waits reads
    it before each offer, as its list of Macs is from when its wait began. A farm file that cannot be read rests no
    Mac: whatever starts next stops on it and says what is wrong."""
    try: return {mac["ssh"]: f"{mac['name']} is paused ({described(pause_record(mac))})" for mac in paused()}
    except (OSError, ValueError): return {}


def find(name, macs=None):
    """The Mac of that name, whatever its case."""
    macs = read() if macs is None else macs
    for mac in macs:
        if mac["name"].lower() == name.lower(): return mac
    known = ", ".join(mac["name"] for mac in macs) or "none: add one with `qk farm add DESTINATION`"
    raise ValueError(f"the farm has no Mac named {name} (its Macs: {known})")


def destination(name):
    """The SSH destination of the farm's Mac of that name; or name itself, an SSH destination, when the farm has no
    such Mac, as for a Mac the owner reaches before adding it."""
    for mac in read():
        if mac["name"].lower() == name.lower(): return mac["ssh"]
    return name


def named(host):
    """The name of the farm's Mac that the SSH destination host reaches, or host when it reaches none of them."""
    with contextlib.suppress(ValueError):
        for mac in read():
            if mac["ssh"] == host: return mac["name"]
    return host


class Macs(list):
    """The farm's Macs as changing() gives them, with settings, what the file says beside them, to change too."""
    settings = None


@contextlib.contextmanager
def changing():
    """The farm's Macs, to change in place, written back whole when the block ends without raising, with what the
    file says beside them (Macs.settings). One process changes the farm at a time."""
    directory = path().parent
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "farm.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        found = contents()
        macs = Macs(read(found))
        macs.settings = settings = {key: value for key, value in (found or {}).items()
                                    if key not in ("version", "macs")}
        yield macs
        # What the file says beside its Macs stays, the device record's keeper among it, renamed with its Mac and
        # gone with it.
        keeper = settings.get(DEVICE_RECORD)
        if isinstance(keeper, dict):
            match = next((mac for mac in macs if mac.get("id") == keeper.get("id")), None)
            if match is None: settings.pop(DEVICE_RECORD)
            else: keeper["name"] = match["name"]
        partial = path().with_suffix(".partial")
        partial.write_text(json.dumps({"version": VERSION, "macs": macs, **settings}, indent=2) + "\n",
                           encoding="utf-8")
        os.replace(partial, path())


# The key of the farm file that names the Mac whose device record keeps physical-device reservations.
DEVICE_RECORD = "deviceRecord"


def device_record(found=UNREAD):
    """The farm's Mac whose device record keeps physical-device reservations, or None when this Mac's does.

    The setting keeps the Mac's hardware UUID and the name it had when set, which a rename here keeps current: a
    record that defers to the keeper names it by that name, as `qk farm device-record` says to make it. A setting
    that names no Mac of the farm stops what reads it, with what is wrong, rather than reserve devices in a record
    the owner did not choose."""
    found = contents() if found is UNREAD else found
    keeper = (found or {}).get(DEVICE_RECORD)
    if keeper is None: return None
    macs = read(found)
    if isinstance(keeper, dict):
        mac = next((mac for mac in macs if mac.get("id") and mac["id"] == keeper.get("id")), None)
        if mac is not None: return mac
    raise ValueError(f"{path()} says the device record is kept by {keeper!r}, which is no Mac of the farm: name the "
                     "keeper with `qk farm device-record NAME`, or `qk farm device-record here` for this Mac")


def keep_device_record(name, *, holds=lambda: []):
    """Make the Mac of that name the one whose device record keeps physical-device reservations, or with a name of
    THIS_MAC this Mac, and return the Mac, or None for this Mac. holds() names the physical devices this Mac's record
    holds now: while it names any, no other Mac is made the keeper, since a live record is moved by hand and only
    while it holds no reservation (the owner's decision, 2026-11-27, vocaro/queuekeeper#211)."""
    with changing() as macs:
        if any(mac.get("restart") for mac in macs):
            raise ValueError("the device record keeper cannot change during a farm restart")
        macs.settings.pop(DEVICE_RECORD, None)
        if name.lower() in THIS_MAC: return None
        mac = find(name, macs)
        held = holds()
        if held:
            raise ValueError(f"this Mac's device record holds the physical device of {', '.join(held)}: release it "
                             f"before {mac['name']} keeps the record, which is moved only while it holds none")
        macs.settings[DEVICE_RECORD] = {"id": mac["id"], "name": mac["name"]}
    return mac


def checked_name(name, macs, but=None):
    if not NAME.fullmatch(name) or name.lower() in RESERVED:
        raise ValueError(f"{name!r} cannot name a Mac: a name is letters, digits, dots, hyphens and underscores, "
                         f"begins and ends with a letter or digit, and is none of {', '.join(sorted(RESERVED))}")
    taken = next((mac for mac in macs if mac is not but and mac["name"].lower() == name.lower()), None)
    if taken is not None:
        raise ValueError(f"the farm already has a Mac named {taken['name']}, reached at {taken['ssh']}: choose "
                         "another name with --name")
    return name


def candidate(ssh, name, found, here, macs):
    """Check an inspected Mac before setup, and again under the farm lock before adding it."""
    identity = found.get("id")
    if not identity:
        raise ValueError(f"{ssh} could not say which Mac it is: its hardware UUID cannot be read there")
    if here is not None and identity == here:
        raise ValueError(f"{ssh} reaches this Mac, which takes work already and is not added to its own farm")
    for mac in macs:
        if mac.get("id") == identity or mac["ssh"] == ssh:
            raise ValueError(f"{ssh} reaches {mac['name']}, which the farm has already, reached at {mac['ssh']}")
    return {"id": identity, "name": checked_name(name or found.get("name") or "", macs), "ssh": ssh}


def add(ssh, name=None, *, join, here=None, now=None):
    """Add the Mac that the SSH destination reaches, last in the order, and return it with what join found.

    join(ssh) asks the Mac for its hardware UUID and its own name, and has it move its earlier directory
    (offload_host.join); it raises when the Mac cannot be reached or cannot answer, and then nothing is added. The
    name is the one given, else the Mac's own. A Mac is added once: neither this Mac, whose hardware UUID is here,
    nor one the farm has under another name or destination."""
    if not DESTINATION.fullmatch(ssh):
        raise ValueError(f"{ssh!r} is not an SSH destination: name a ~/.ssh/config alias, a host name or USER@HOST")
    found = join(ssh)
    with changing() as macs:
        mac = {**candidate(ssh, name, found, here, macs),
               "state": ACTIVE, "added": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        macs.append(mac)
    return mac, found


def rename(old, new):
    with changing() as macs:
        mac = find(old, macs)
        mac["name"] = checked_name(new, macs, but=mac)
    return mac


def pause(name, reason=None, *, owner=None, now=None):
    """Stop offering the Mac work, until it is resumed, and record why, the session that did and when. What runs there
    runs on. Returns the Mac and, when it was paused already, how that pause stood (pause_record), else None: the
    first pause's record stays, since the next session to wonder has to ask whoever made it, except that the same
    owner may give a new reason."""
    reason = " ".join((reason or "").split()) or None
    before = None
    with changing() as macs:
        mac = find(name, macs)
        if mac["state"] == PAUSED:
            before = pause_record(mac)
            operation = mac.get("restart")
            if operation and before["owner"] == operation["id"] and owner != operation["id"]:
                # A separate pause requested during our maintenance must survive our eventual verification.
                mac["pausedBecause"] = reason or ""
                mac[PAUSE] = {"reason": reason, "owner": owner,
                              "at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")}
            elif reason and before["recorded"] and before["owner"] == owner:
                mac[PAUSE]["reason"] = mac["pausedBecause"] = reason
        else:
            mac["state"] = PAUSED
            mac["pausedBecause"] = reason or ""
            mac[PAUSE] = {"reason": reason, "owner": owner,
                          "at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return mac, before


def resume(name):
    with changing() as macs:
        mac = find(name, macs)
        if mac.get("restart"):
            raise ValueError("a maintenance operation is recorded; use qk farm restart NAME --verify")
        mac["state"] = ACTIVE
        mac.pop("pausedBecause", None)
        mac.pop(PAUSE, None)
    return mac


# What names the Mac a command runs on where a Mac of the farm is named, for a setting that is each Mac's own.
THIS_MAC = ("here", "this")


def mark_foreground(name, on=True, *, mark):
    """Mark the Mac as one whose screen a foreground lane may take, or with on False as one it may not, in that Mac's
    own settings, and return what the Mac then takes: mark(ssh, on) writes them there (remote.mark_foreground), with
    None for the Mac this runs on, which THIS_MAC names. The mark is the Mac's and not this file's (the owner's
    decision, 2026-11-17, vocaro/queuekeeper#211): the Mac that sends work is marked as any other is, and each Mac
    that sends work reads the same mark. A mark an earlier toolkit left in this file is taken out, and is read by
    nothing."""
    if name.lower() in THIS_MAC: return None, mark(None, on)
    mac = find(name)
    found = mark(mac["ssh"], on)
    if "foreground" in mac:
        with changing() as macs:
            find(name, macs).pop("foreground", None)
    return mac, found


def exclude(name, kind, what, reason, *, write):
    """Keep the work of the project, toolchain or lane what (kind, of offload_host.EXCLUDES) off the Mac name for reason, or
    with None let it go there again, in that Mac's own settings, through write (remote.exclude)."""
    mac = None if name.lower() in THIS_MAC else find(name)
    return mac, write(mac and mac["ssh"], kind, what, reason)


def remove(name, *, running=lambda ssh: []):
    """Take the Mac out of the farm for good: nothing is offered to it and nothing reports it from then on. What
    earlier runs recorded of it stays. running(ssh) names the runs this Mac still has there, and while it names
    any, the Mac stays."""
    with changing() as macs:
        mac = find(name, macs)
        if mac.get("restart"):
            raise ValueError("a maintenance operation is recorded for this Mac")
        keeper = macs.settings.get(DEVICE_RECORD)
        if isinstance(keeper, dict) and keeper.get("id") == mac.get("id"):
            raise ValueError(f"{mac['name']} keeps the farm's device record: name another keeper first, with "
                             "`qk farm device-record NAME` or `qk farm device-record here`")
        held = running(mac["ssh"])
        if held:
            raise ValueError(f"{mac['name']} still runs work this Mac sent it ({', '.join(held)}): remove it once "
                             f"that has ended, and pause it meanwhile with `qk farm pause {mac['name']}`")
        macs.remove(mac)
    return mac


def held_here():
    """The physical devices this Mac's device record holds, which keep the record where it is (keep_device_record).
    A record that cannot be read holds what nobody knows, and so stops the change."""
    found = offload_host.device_record()
    if found.get("error"): raise ValueError(f"this Mac's device record {found['path']} {found['error']}")
    return found["physical"]


def keeper_line():
    keeper = device_record()
    return (f"Device record: kept by {keeper['name']}; this Mac's record defers physical devices to it"
            if keeper else "Device record: kept by this Mac")


def described(found):
    """What a message says of a pause_record: its reason, the session that paused the Mac and when, and plainly
    which of them was not recorded."""
    if not found["recorded"]:
        return f"{found['reason']}; who paused it and when were not recorded" if found["reason"] \
            else "who paused it, why and when were not recorded"
    by = f"by {found['owner']}" if found["owner"] else "by no named session"
    return f"{found['reason'] or 'no reason given'}; {by}, {found['at']}"


def line(mac):
    state = mac["state"] + (f" ({described(pause_record(mac))})" if mac["state"] == PAUSED else "")
    return f"{mac['name']}  {state}  ssh {mac['ssh']}"


def pause_warnings():
    """What `qk doctor` warns of each paused Mac, which it compares with nothing and which is offered no work."""
    return [f"{mac['name']} is paused ({described(pause_record(mac))}) and is offered no work until "
            f"`qk farm resume {mac['name']}`" for mac in paused()]


def paused_line(mac, before):
    """What `qk farm pause` says it did with the Mac, whose pause stood as before, or None when it was active."""
    if before is None: return f"Paused {line(mac)}"
    if pause_record(mac) != before:
        return f"Changed the reason it is paused, which was {before['reason'] or 'not given'}: {line(mac)}"
    return (f"Already paused: {line(mac)}. That pause's record stays, and this one is not recorded: "
            f"`qk farm resume {mac['name']}` ends it for every session")


def environment_parent(name):
    """The physical Mac. The local one is implicit, never a second entry in farm.json."""
    if name.lower() in THIS_MAC:
        return {"name": "here", "id": offload_host.hardware_id(), "ssh": None, "state": ACTIVE}
    return find(name)


def reserve_environment(name, parent_id, registration, *, take):
    """Serialize the offer with this sender's pause, removal and rename. Pass the identity and
    requirements, never the survey's verdict, to the receiver's locked reservation check."""
    def offer():
        mac = environment_parent(name)
        if not parent_id or mac.get("id") != parent_id: raise ValueError(f"{name} has a different hardware UUID")
        if mac["state"] != ACTIVE: raise ValueError(f"{name} is paused")
        return take(mac, registration["provider"], registration["profile"],
                    registration["revision"], registration["contract"])

    if name.lower() in THIS_MAC: return offer()
    if not path().exists(): raise ValueError(f"the farm has no Mac named {name}")
    with path().with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        return offer()


def environment_inventory(provider=None, host=None):
    """Include paused Macs and keep a missing answer distinct from a Mac with no registrations."""
    from . import remote
    parents = [environment_parent(host)] if host else [environment_parent("here"), *read()]
    hosts, problems, contracts, failures = [], [], {}, {}

    def survey(mac):
        try: return remote.environments(mac, "list")
        except (OSError, ValueError, remote.Unavailable) as error:
            failures[mac["ssh"]] = error
            return "environment inventory unavailable, check connectivity, hardware UUID and registry version"

    others = {mac["ssh"]: mac for mac in parents if mac["ssh"]}
    readings = remote.read_macs(others, lambda ssh: survey(others[ssh]), remote.CENSUS_TIMEOUT, name=lambda ssh: ssh)
    for mac in parents:
        name = mac["name"]
        found = readings[mac["ssh"]] if mac["ssh"] else survey(mac)
        parent = {"name": name, "state": mac["state"], "parentId": mac.get("id")}
        if isinstance(found, str):
            away, _ = remote.offline(mac, failures.get(mac["ssh"]))
            if away:
                hosts.append(dict(parent, offline=away))
                continue
            problems.append(f"{name}: {found}")
            hosts.append(dict(parent, error=found))
            continue
        items = [item for item in found["registrations"] if provider is None or item["provider"] == provider]
        hosts.append(dict(parent, revision=found["revision"], registrations=items))
        for item in items:
            key = item["provider"], item["profile"]
            contract = item["contract"]
            # A pending import can still have an unknown OS or toolchain. Compare every known field.
            for field, value in contract.items():
                if value is None: continue
                other, expected = contracts.setdefault((*key, field), (name, value))
                if expected != value:
                    problems.append(f"conflicting contracts for {key[0]} profile {key[1]}: {field} is "
                                    f"{expected} on {other} and {value} on {name}")
    return {"version": offload_host.ENVIRONMENT_VERSION, "hosts": hosts, "problems": problems}


def environment_line(item):
    contract = item["contract"]
    return (f"{item['provider']} {item['profile']}  {item['state']}  {item['inUse']}/{item['capacity']} in use  "
            f"contract v{contract['version']}  {contract['os'] or 'OS unknown'}  "
            f"{contract['toolchain'] or 'toolchain unknown'}  mode {offload_host.environment_mode(contract)}  revision {item['revision']}")


def list_environments(args):
    found = environment_inventory(getattr(args, "provider", None), getattr(args, "host", None))
    if args.json: print(json.dumps(found, indent=2))
    else:
        for mac in found["hosts"]:
            print(f"{mac['name']}  {mac['state']}")
            if "offline" in mac: print(f"  offline: {mac['offline']}")
            if "error" in mac or "offline" in mac: continue
            if not mac["registrations"]: print("  no registered environments")
            for item in mac["registrations"]: print(f"  {environment_line(item)}")
        for problem in found["problems"]: print(f"qk farm: {problem}", file=sys.stderr)
    return 2 if found["problems"] else 0


def environment_arguments(operations):
    from . import providers
    command = operations.add_parser("vm", help="register and list VM profiles")
    command.set_defaults(provider="tart")
    actions = command.add_subparsers(dest="action", required=True)
    if (vm_setup := providers.vm_setup()) is not None: vm_setup.arguments(actions)
    listing = actions.add_parser("list", help="read the physical Macs without starting an environment")
    listing.add_argument("--host", help="only this farm Mac or here (default: all)")
    listing.add_argument("--json", action="store_true")
    from . import guest_network
    guest_network.arguments(actions)
    for action, help_text in (("add", "register a local source"), ("pause", "drain existing reservations"),
                              ("resume", "lift a pause"), ("verify", "validate using a disposable copy"),
                              ("remove", "unregister without deleting the source")):
        change = actions.add_parser(action, help=help_text)
        change.add_argument("profile")
        change.add_argument("--host", required=True, help="a farm Mac or here")
        if action != "add": continue
        change.add_argument("--tart-template", dest="source", required=True, help="name on the receiving Mac")
        change.add_argument("--contract-version", type=int, default=1)
        change.add_argument("--os", help="OS version identifier")
        change.add_argument("--toolchain", help="toolchain version identifier")
        change.add_argument("--runner-protocol", type=int, default=1)
        change.add_argument("--network", choices=("none",), default="none", help="a VM has no network")
        change.add_argument("--gui", action="store_true")
        change.add_argument("--mode", choices=(offload_host.STRICT_MODE, offload_host.FRESH_MODE),
                            default=offload_host.STRICT_MODE)
        change.add_argument("--capacity", type=int, default=1, help="maximum simultaneous reservations")
        change.add_argument("--ownership", choices=("imported", "managed"), default="imported")


def change_environment(args):
    from . import remote
    offload_host.environment_operator()
    if args.action == "network":
        from . import guest_network
        return guest_network.main(args)
    provider, profile = offload_host.environment_key(args.provider, args.profile)
    parent = environment_parent(args.host)
    if args.action == "setup":
        from . import providers
        return providers.vm_setup().setup(parent, args)
    if args.action == "license":
        from . import providers
        return providers.vm_setup().license(parent, args)
    options = {"provider": provider, "profile": profile}
    if args.action == "add":
        contract = {"version": args.contract_version, "os": args.os, "toolchain": args.toolchain,
                    "runnerProtocol": args.runner_protocol, "network": args.network, "gui": args.gui}
        if args.mode == offload_host.FRESH_MODE:
            contract["mode"] = args.mode
        options["definition"] = {"source": args.source, "ownership": args.ownership, "capacity": args.capacity,
                                 "contract": contract}
    found = remote.environments(parent, args.action, **options)
    item = offload_host.EnvironmentRegistry.find(found, (provider, profile))
    if args.action == "remove" and item is None:
        print(f"{parent['name']}  unregistered {provider} {profile}. The source stays on the Mac.")
    elif item and args.action != "remove":
        print(f"{parent['name']}  {environment_line(item)}")
    else: raise ValueError("the host did not confirm the change, check the environment list")
    return 0


def emergency(operation, argv):
    """Serialize operators here. Remember even an unacknowledged change until every Mac confirms resume."""
    parser = argparse.ArgumentParser(prog=f"qk {operation}", description=(
        "Refuse new queue entries and pause admissions on this Mac and every registered Mac. Running work finishes."
        if operation == "pause" else "Release the farm pause started here, keeping independent pauses and holds."))
    if operation == "pause": parser.add_argument("--why", default="operator request")
    args = parser.parse_args(argv)
    plan = path().with_name("farm-pause-plan.json")
    try:
        offload_host.environment_operator()
        with offload_host.record_lock(plan, timeout=60):
            owner = offload_host.hardware_id()
            if not owner: raise ValueError("cannot identify this Mac")
            try:
                saved = json.loads(plan.read_text(encoding="utf-8"))
            except FileNotFoundError:
                if operation == "resume":
                    print("No farm pause started here.")
                    if reason := offload_host.farm_pause_reason(): print(reason)
                    return 0
                saved = {"owner": owner, "targets": [], "reason": f"{offload_host.mac_name()} "
                         f"({offload_host.default_owner() or 'operator'}): {' '.join(args.why.split()) or 'operator request'}"}
            if not isinstance(saved, dict) or saved["owner"] != owner: raise ValueError("this pause belongs to another Mac")
            targets = saved["targets"]
            if not isinstance(targets, list) or not isinstance(saved["reason"], str):
                raise ValueError(f"invalid pause plan at {plan}")
            for item in targets:
                if not (isinstance(item, dict) and item.get("id") and NAME.fullmatch(item["name"])
                        and DESTINATION.fullmatch(item["ssh"])):
                    raise ValueError(f"invalid Mac in {plan}")
            if operation == "pause":
                # Persist the union before the first send. A lost reply can mean the marker is already there.
                for mac in read():
                    if not mac.get("id"): raise ValueError(f"{mac['name']} has no hardware identity")
                    targets[:] = [item for item in targets if item["id"] != mac["id"]]
                    targets.append({key: mac[key] for key in ("id", "name", "ssh")})
                partial = plan.with_suffix(".partial")
                partial.write_text(json.dumps(saved), encoding="utf-8")
                os.replace(partial, plan)
            return apply_pause(operation, owner, targets, saved["reason"], plan)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"qk {operation}: {error}", file=sys.stderr)
        return 1


def apply_pause(operation, owner, targets, reason, plan):
    from . import remote
    pausing = operation == "pause"
    here = {"name": "here", "id": owner}
    failed = False
    order = [here, *targets] if pausing else [*targets, here]
    for mac in order:
        if mac is here and failed: break
        request = {"farmPause": {"target": mac["id"], "owner": owner, "reason": reason if pausing else None}}
        try:
            reply = offload_host.answer(request) if mac is here else remote.ask(
                mac["ssh"], request, timeout=remote.CENSUS_TIMEOUT)
            if not (isinstance(reply, dict) and reply.get("id") == mac["id"]
                    and isinstance(reply.get("pauses"), dict) and (owner in reply["pauses"]) == pausing
                    and isinstance(reply.get("running"), list)):
                raise ValueError((reply.get("error") if isinstance(reply, dict) else None) or "unconfirmed change")
            state = "paused by " + "; ".join(reply["pauses"].values()) if reply["pauses"] else "farm pause lifted"
            print(f"{mac['name']}: {state}; running admissions: {reply['running']}", flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{mac['name']}: {error}", file=sys.stderr)
            failed = True
    if failed:
        print(f"Partial {operation}. Retry with `qk {operation}` here or run `qk resume` here to release.", file=sys.stderr)
        return 1
    if not pausing: plan.unlink()
    return 0


def local_admission(pausing):
    from . import resources
    directory = resources.slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    # Order the change against the last check before a request takes its slots.
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_EX)
        marker = offload_host.local_pause()
        if pausing:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            print("This Mac is paused. Running work can finish. Resume with `qk farm resume here`.")
        else:
            marker.unlink(missing_ok=True)
            print("Resumed this Mac.")


def main(argv):
    """`qk farm`: list the farm's Macs, add one, rename, pause, resume or remove one, or mark one for foreground
    lanes. It reads no project."""
    parser = argparse.ArgumentParser(prog="qk farm", description="the Macs beside this one that take work")
    operations = parser.add_subparsers(dest="operation")
    from . import farm_restart
    farm_restart.arguments(operations)
    listing = operations.add_parser("list", help="the farm's Macs, in the order work is offered to them")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--environments", action="store_true", help="include here and read each Mac's environment registry")
    downtime.arguments(operations, farm=True)
    environment_arguments(operations)
    adding = operations.add_parser("add", help="disable automatic system sleep on AC power and add the Mac",
                                   description="Disable automatic system sleep on AC power and add the Mac without tool checks.")
    adding.add_argument("ssh", metavar="DESTINATION", help="a ~/.ssh/config alias, a host name or USER@HOST")
    adding.add_argument("--name", help="what to call the Mac (default: the local host name it gives)")
    renaming = operations.add_parser("rename", help="call a Mac by another name; its records stay its own")
    renaming.add_argument("name")
    renaming.add_argument("new")
    pausing = operations.add_parser("pause", help="pause new heavy work here or on a named farm Mac until resumed")
    pausing.add_argument("name", help="here for this Mac without options, or a registered Mac by name")
    pausing.add_argument("--reason", help="why, for whoever finds it paused: recorded with this session and the time")
    pausing.add_argument("--wait", action="store_true", help="then wait until nothing is left running or waiting there: "
                         "0 drained, 75 not by the limit, 1 when waiting longer cannot help. It stops no work")
    pausing.add_argument("--limit", type=float, metavar="SECONDS", help="how long --wait waits (default 1800)")
    pausing.add_argument("--json", action="store_true", help="print --wait's result as JSON")
    operations.add_parser("resume", help="resume here or a named farm Mac").add_argument(
        "name", help="here for this Mac, or a registered Mac by name")
    operations.add_parser("remove", help="take a Mac out of the farm for good").add_argument("name")
    marking = operations.add_parser("foreground", help="let foreground lanes take a Mac's screen, or with --off not: "
                                    "written into that Mac's own settings")
    marking.add_argument("name", help="a Mac of the farm, or `here` for the Mac this runs on")
    marking.add_argument("--off", action="store_true")
    preparing = operations.add_parser("setup", help="check a Mac or install selected toolchains. With --add, prepare "
                                      "an SSH destination and register it when ready")
    preparing.add_argument("name", metavar="NAME_OR_DESTINATION")
    preparing.add_argument("--add", action="store_true", help="prepare an SSH destination, disable automatic system "
                           "sleep on AC power and add it after tools and trials pass (all projects by default)")
    preparing.add_argument("--name", dest="farm_name", help="with --add, the name to give the new Mac")
    preparing.add_argument("--plan", action="store_true", help="with --add, preview tool and AC sleep changes "
                           "without applying them")
    preparing.add_argument("--project", action="append", default=[], help="install this project's toolchains (repeatable)")
    preparing.add_argument("--toolchain", action="append", default=[], metavar="LABEL",
                           help="install only this toolchain, of the projects named or of all (repeatable)")
    preparing.add_argument("--allow-shared-changes", action="store_true", help="allow the steps whose plan says that "
                           "they upgrade installed packages or that their effects cannot be known")
    preparing.add_argument("--zsh-lines", action="store_true", help="only add to ~/.zshenv there the lines the plan "
                           "lists, which also change your own terminals and scripts on that Mac; NAME can be `here`")
    keeping_off = operations.add_parser("exclude", help="keep the work of a project, work that needs a declared "
                                        "toolchain, or one lane, off a Mac, or with --off let it go there again: a setting of "
                                        "that Mac's own, which wins over any check")
    keeping_off.add_argument("name", help="a Mac of the farm, or `here` for the Mac this runs on")
    named_work = keeping_off.add_mutually_exclusive_group(required=True)
    named_work.add_argument("--project", metavar="PROJECT")
    named_work.add_argument("--toolchain", metavar="LABEL")
    named_work.add_argument("--lane", metavar="PROJECT/LANE")
    keeping_off.add_argument("--reason", help="why, which placement shows")
    keeping_off.add_argument("--off", action="store_true")
    runtimes = operations.add_parser("keep-runtime", help="keep a simulator runtime on a Mac, whichever project cleans "
                                     "up there, or with --off no longer; without BUILD, list those it keeps")
    runtimes.add_argument("name", help="a Mac of the farm, or `here` for the Mac this runs on")
    runtimes.add_argument("build", nargs="?", metavar="BUILD", help="as `xcrun simctl runtime list` shows it, such as 24B5110a")
    runtimes.add_argument("--reason", help="why, which `qk disk` shows")
    runtimes.add_argument("--off", action="store_true")
    keeping = operations.add_parser("device-record", help="say which Mac's device record keeps physical-device "
                                    "reservations, or with a name make that Mac the keeper")
    keeping.add_argument("name", nargs="?", help="a Mac of the farm, or `here` for the Mac this runs on (the "
                         "default when the farm names none)")
    args = parser.parse_args(argv)
    # Reaching a Mac is remote's, which reads the farm: imported here, where a command needs it.
    from . import remote
    try:
        if getattr(args, "environments", False) or getattr(args, "action", None) == "list":
            return list_environments(args)
        if args.operation in (None, "list"):
            macs = read()
            keeper = device_record()
            stop = offload_host.farm_pause_reason()
            if stop and not getattr(args, "json", False): print(stop)
            paused_here = offload_host.individual_pause()
            if paused_here and not getattr(args, "json", False):
                print("here  paused  " + (offload_host.local_downtime() or "resume with `qk farm resume here`"))
            if getattr(args, "json", False):
                report = {"macs": macs, DEVICE_RECORD: keeper and keeper["name"]}
                if stop: report["farmPause"] = stop
                if paused_here: report["localPause"] = True
                print(json.dumps(report, indent=2))
            elif not macs:
                print("The farm has no Mac beside this one: add one with `qk farm add DESTINATION`")
            else:
                for mac in macs: print(line(mac))
                if keeper: print(keeper_line())
            return 0
        if args.operation == "device-record" and args.name is None:
            print(keeper_line())
            return 0
        if trial.active(): raise ValueError(trial.refusal(f"qk farm {args.operation}"))
        if args.operation == "downtime":
            if args.remote:
                if args.target.lower() in THIS_MAC:
                    raise ValueError("--remote requires a named farm Mac")
                host = find(args.target)["ssh"]
                try:
                    return remote.toolkit_qk(host, downtime.receiver_arguments(args))
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise ValueError(f"could not confirm downtime on {args.target}: {error}") from error
            with changing() as macs:
                resource = macs.settings if args.target.lower() in THIS_MAC else find(args.target, macs)
                downtime.edit(resource, args)
            return 0
        if args.operation == "restart": return farm_restart.main(args)
        if args.operation == "_restart-receiver": return farm_restart.receive_main(args.request)
        if args.operation == "vm": return change_environment(args)
        if args.operation == "add":
            from . import mac_setup
            here, found = mac_setup.inspect_mac(args.ssh)
            proposed = candidate(args.ssh, args.name, found, here, read())
            mac, found = mac_setup.register(args.ssh, proposed, here)
            print(f"Added {line(mac)}")
            if found.get("moved"): print(f"Moved {found['from']} there to {found['to']}, with its checkouts")
            if found.get("linked"):
                print(f"Linked {found['linked']} there to it, for build state that still names the old path")
            for problem in found.get("unrepaired", []): print(f"A checkout there was not repaired: {problem}")
            if found.get("left"): print(f"Not moved there: {found['left']}")
            print(f"Next, give it the tools the lanes need: `qk farm setup {mac['name']}`")
            print(f"If lanes may take its screen, say so in its settings: `qk farm foreground {mac['name']}`")
        elif args.operation == "rename":
            mac = rename(args.name, args.new)
            print(f"{args.name} is now {mac['name']}")
        elif args.operation in ("pause", "resume") and args.name.lower() in THIS_MAC:
            if args.operation == "pause" and (args.wait or args.json or args.limit is not None or args.reason):
                raise ValueError("use `qk farm pause here` without options and check `qk admissions now --here`")
            local_admission(args.operation == "pause")
        elif args.operation == "pause":
            from . import farm_drain
            if not args.wait and (args.limit is not None or args.json): raise ValueError("--limit and --json need --wait")
            if args.limit is not None and not 0 <= args.limit < float("inf"):
                raise ValueError("--limit is a number of seconds, 0 or more")
            here = farm_drain.check(args.name)[1] if args.wait else None
            mac, before = pause(args.name, args.reason, owner=offload_host.default_owner())
            print(paused_line(mac, before), file=sys.stderr if args.json else sys.stdout, flush=True)
            if args.wait:
                return farm_drain.wait(mac, here, farm_drain.LIMIT if args.limit is None else args.limit,
                                       as_json=args.json)
        elif args.operation == "resume":
            print(f"Resumed {line(resume(args.name))}")
        elif args.operation == "foreground":
            mac, found = mark_foreground(args.name, not args.off, mark=remote.mark_foreground)
            takes = "takes foreground work" if found["takes"].get("foreground") else "takes no foreground work"
            print(f"{mac['name'] if mac else 'This Mac'} {takes}, by its settings ({found.get('file')})")
            taken = [named(ssh) for ssh in remote.foreground_hosts()]
            if offload_host.mac_settings()["takes"]["foreground"]: taken.append("this Mac")
            print(f"Foreground lanes now go to: {', '.join(taken) or 'no Mac'}")
        elif args.operation == "setup":
            from . import mac_setup
            if args.add:
                if args.zsh_lines: raise ValueError("--zsh-lines goes alone")
                if args.plan and args.allow_shared_changes: raise ValueError("--allow-shared-changes needs an install")
                try:
                    return mac_setup.onboard(args.name, args.farm_name, args.project, args.toolchain,
                                             plan=args.plan, approved=args.allow_shared_changes)
                except (OSError, subprocess.SubprocessError, ImportError) as error:
                    print(f"qk farm setup: {args.name} not added: {error}", file=sys.stderr)
                    return 1
            if args.plan or args.farm_name is not None: raise ValueError("--plan and --name need --add")
            if args.zsh_lines:
                if args.project or args.toolchain or args.allow_shared_changes: raise ValueError("--zsh-lines goes alone")
                return mac_setup.add_zsh_lines(args.name)
            return mac_setup.main(args.name, args.project, args.toolchain, approved=args.allow_shared_changes)
        elif args.operation == "exclude":
            if bool(args.reason and args.reason.strip()) == args.off:
                raise ValueError("--off takes no --reason" if args.off else "Give --reason, which placement shows")
            if args.lane is not None and not all(args.lane.partition("/")): raise ValueError("--lane takes PROJECT/LANE")
            kind, what = next((kind, name) for kind, name in (
                ("projects", args.project), ("toolchains", args.toolchain), ("lanes", args.lane)) if name)
            mac, found = exclude(args.name, kind, what, None if args.off else args.reason.strip(), write=remote.exclude)
            print(f"{mac['name'] if mac else 'This Mac'} {'takes' if args.off else 'takes no'} work of the "
                  f"{offload_host.EXCLUDES[kind]} {what}{' again' if args.off else ''}, by its settings ({found.get('file')})")
        elif args.operation == "keep-runtime":
            reason = (args.reason or "").strip()
            if not args.build and (reason or args.off): raise ValueError("Give the runtime's BUILD")
            if args.build and bool(reason) == args.off:
                raise ValueError("--off takes no --reason" if args.off else "Give --reason, which qk disk shows")
            mac = None if args.name.lower() in THIS_MAC else find(args.name)
            found = remote.keep_runtime(mac and mac["ssh"], args.build, reason or None)
            kept = found[offload_host.KEEP_RUNTIMES]
            print(f"{mac['name'] if mac else 'This Mac'} keeps {'these' if kept else 'no'} simulator runtimes, by its "
                  f"settings ({found.get('file')})" + (":" if kept else ""))
            for build, why in sorted(kept.items()): print(f"  {build}: {why}")
        elif args.operation == "device-record":
            mac = keep_device_record(args.name, holds=held_here)
            print(keeper_line())
            record = offload_host.device_record()
            deferred, wanted = record.get("deferredTo"), mac["name"] if mac else None
            if record.get("error"):
                print(f"This Mac's device record {record['path']} {record['error']}: check that it defers physical "
                      f"devices to {wanted or 'no Mac'}")
            elif deferred != wanted:
                fix = (f"`qk devices defer {wanted}{' --replace' if deferred else ''}`" if wanted
                       else "`qk devices defer --end`")
                print(f"This Mac's record defers physical devices to {deferred or 'no Mac'}: make it match with {fix}")
        elif args.operation == "remove":
            mac = remove(args.name, running=remote.running_on)
            print(f"Removed {mac['name']}. Its checkouts stay on it, under ~/{remote.ROOT}, until they are deleted there")
        return 0
    except farm_restart.Waiting as error:
        print(f"qk farm: {error}", file=sys.stderr)
        return 75
    except remote.Unavailable as error:
        fix = getattr(error, "fix", None)
        print(f"qk farm: {getattr(error, 'problem', error)}" + (f"\nqk farm: to fix it, {fix}" if fix else ""),
              file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"qk farm: {error}", file=sys.stderr)
        return 2
