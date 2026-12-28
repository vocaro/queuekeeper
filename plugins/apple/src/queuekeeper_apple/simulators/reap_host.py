"""Reaping the simulators a simulator pool left booted, and releasing the reservations of the ones that are gone: the
Apple plugin's half of `qk apple simulator-pool reap` and of the reap that runs before work is sent to another Mac.

The core's host program (queuekeeper/offload_host.py) runs no Xcode tool. It asks each reaper in `offload_host.REAPERS`,
and this file is the Apple plugin's. It runs in two places from one text: imported by the plugin here, where it finds
the host program's functions in `queuekeeper.offload_host`, and added to the host program sent to another Mac
(plugins.HOST_EXTENSIONS, remote.host_program), which runs it as part of itself, where it finds them in `__main__`
and registers its `reap_simulators` on its own. So it imports nothing but the standard library, and Python 3.9, a Mac's system
Python, runs it. An older core, which reaps simulators itself, never loads it."""
from datetime import datetime, timezone
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

if __name__ == "__main__":
    # Sent to another Mac, where the host program's names are this program's own.
    host = sys.modules["__main__"]
else:
    from queuekeeper import offload_host as host

# The simulators' devices, relative to the home, where CoreSimulator keeps each in a folder named by its UDID.
SIMULATOR_FOLDERS = "Library/Developer/CoreSimulator/Devices"
# A simulator's own launchd_sim, as ps prints it.
LAUNCHD_SIM = re.compile(r"(?:\S*/)?launchd_sim\s")
# What follows a pool's name in a member's: LABEL N, as simulators/pool.py names one; and in its kind's
# warmed template's, LABEL template (RUNTIME), with pool.py's own pattern, which this file cannot import
# because it runs on another Mac alone.
MEMBER = re.compile(r".+ [1-9][0-9]*")
TEMPLATE = re.compile(r"(?P<label>.+) template \((?P<runtime>[^()]+)\)")
SIMULATORS = ("xcrun", "simctl", "list", "devices", "-j")


def start_shutdown(udid):
    """`xcrun simctl shutdown UDID` started: the only change reap makes to a simulator."""
    return subprocess.Popen(["xcrun", "simctl", "shutdown", udid], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def known_pools(root):
    """The simulator pools that the projects' checkouts under root name in queuekeeper.json."""
    found = set()
    for path in (Path.home() / root / "checkouts").glob("*/*/*/queuekeeper.json"):
        try: name = json.loads(path.read_text()).get("simulatorPool")
        except (OSError, ValueError, AttributeError): continue
        if isinstance(name, str) and name: found.add(name)
    return found


def pool_of(name, pools, runtime=""):
    """The pool a simulator belongs to and as what: (POOL, "member") for a name `POOL LABEL N`, and
    (POOL, "template") for its kind's warmed template, `POOL LABEL template (RUNTIME)` on that runtime, as
    simulators/pool.py lists one; else (None, None). Reaping may shut down a template too, by the owner's
    decision of 2026-11-04."""
    for pool in sorted(pools):
        if not name.startswith(pool + " "): continue
        rest = name[len(pool) + 1:]
        if MEMBER.fullmatch(rest): return pool, "member"
        match = TEMPLATE.fullmatch(rest)
        if match and match["runtime"] == runtime.rsplit(".", 1)[-1]: return pool, "template"
    return None, None


def template_marker(device):
    """The per-device provenance file, outside the data directory a clone or copy inherits."""
    udid, data = device.get("udid"), device.get("dataPath")
    if not isinstance(udid, str) or not host.DEVICE.fullmatch(udid) or not isinstance(data, str): return None
    path = Path(data)
    if not path.is_absolute() or path.name != "data" or path.parent.name.upper() != udid.upper(): return None
    return path.parent / ".queuekeeper-pool-template.json"


def template_provenance(device):
    """An exact name, runtime and UUID match to a pool template recorded before its first boot."""
    marker = template_marker(device)
    if marker is None or marker.is_symlink() or not marker.is_file(): return None
    try: origin = json.loads(marker.read_text())
    except (OSError, ValueError): return None
    if not isinstance(origin, dict) or type(origin.get("version")) is not int or origin["version"] != 1: return None
    pool, holder = origin.get("pool"), origin.get("holder")
    name, runtime, udid = (device.get(key) for key in ("name", "runtime", "udid"))
    if any(origin.get(key) != value for key, value in (("name", name), ("runtime", runtime), ("udid", udid.upper()))):
        return None
    if not isinstance(pool, str) or not pool or not isinstance(name, str) or not isinstance(runtime, str) or \
            pool_of(name, [pool], runtime) != (pool, "template"):
        return None
    if not isinstance(holder, dict) or type(holder.get("pid")) is not int or holder["pid"] <= 0 or \
            not isinstance(holder.get("start"), str) or host.started(holder["start"]) is None:
        return None
    return origin


def device_folder(udid):
    """The folder CoreSimulator keeps a simulator in on this Mac, as Path, whether or not it exists."""
    return Path.home() / SIMULATOR_FOLDERS / udid


def absent_hold(key, udid, simulators, pools, item):
    """Why release_hold must leave an entry whose simulator simctl here does not list, or None when the
    simulator is shown not to exist on this Mac: simctl listed other devices, so that its listing was a real
    one; CoreSimulator keeps no folder for the UDID; the entry is a pool member's or warmed template's by
    name; and its expected release has passed. recoverable has already shown its recorded processes gone by
    PID and start. A simulator deleted while held, as `xcrun simctl delete` or a reinstall does, can then be
    held by nothing, and a hand recovery was the only way out (vocaro/queuekeeper#195)."""
    unlisted = f"simctl here does not list {udid}"
    if not simulators: return f"{unlisted}, and lists no device at all, so its absence shows nothing"
    try:
        os.lstat(device_folder(udid))
        return f"{unlisted}, but its folder {device_folder(udid)} remains"
    except FileNotFoundError:
        pass
    except OSError as error:
        return f"{unlisted}, and whether its folder {device_folder(udid)} remains could not be read ({error})"
    # A template's name carries its runtime, the one simctl would have listed it on.
    template = TEMPLATE.fullmatch(key)
    if pool_of(key, pools, template["runtime"] if template else "")[0] is None:
        return (f"{unlisted}, and its name is neither a member's nor a warmed template's of the pools "
                + ", ".join(sorted(pools)))
    if item.get("early"): return f"{unlisted}, and its release is not due until {item['due']}"
    return None


def release_hold(item, entries, table, simulators, pools, stopping=(), *, discover_templates=False):
    """Why release_dead must leave one entry recoverable found, or None when this Mac proves it dead: a pool
    simulator's reservation, of the device simctl here lists under that name and shows Shutdown, or that
    absent_hold shows no longer exists on this Mac, whose run went to no other Mac, and which no other entry
    of the device still holds, with this reap's own process in the listing that shows the others gone. recoverable has already shown that every process the entry
    records is gone, by PID and start, and that its expected release has passed. A dry run passes in stopping
    the devices it would shut down first, which it judges as if they were Shutdown."""
    key, entry = item["key"], entries[item["key"]]
    udid = str(entry.get("device") or "").upper()
    if not host.DEVICE.fullmatch(udid) or host.physical_device_entry(entry):
        return "it records no simulator, and reap releases only a simulator pool's reservations"
    run = entry.get("run")
    if isinstance(run, dict) and run.get("host"):
        return f"its run went to {run['host']}, whose processes this Mac cannot check"
    device = simulators.get(udid)
    if device is None:
        why = absent_hold(key, udid, simulators, pools, item)
        if why: return why
    elif device.get("name") != key: return f"simctl lists {udid} as {device.get('name')!r}, not {key!r}"
    for other, held in entries.items():
        if other != key and str(held.get("device") or "").upper() == udid and \
                (held.get("state") != "released" or held.get("activeRun") or held.get("uncertain")):
            return f"its device is also held as {other}"
    if os.getpid() not in table:
        return "the process listing does not show this reap's own process, so it cannot show another is gone"
    if device is None: return None
    if pool_of(key, pools, device.get("runtime") or "")[0] is None:
        origin = template_provenance(device) if discover_templates else None
        if not origin or host.identities([origin["holder"]]) != host.identities([entry.get(host.HOLDER)]):
            return "it is neither a member nor a warmed template of the pools " + ", ".join(sorted(pools))
    if device.get("state") != "Shutdown" and udid not in stopping:
        return f"simctl shows it {device.get('state') or 'in no state'}, not Shutdown"
    if item.get("early") and entry.get(host.ALONE) is not True:
        return (f"its release is not due until {item['due']}, and it does not record that only its holder held it, "
                "as `qk apple simulator-pool take`'s does not: that command's session holds the member by its word, and a "
                "session between commands leaves no process that names it")
    return None


def accounted(item, environments, admissions, simulator=None):
    """What accounts for the owner of an entry release_hold would release early, or None when nothing does:
    a live admission, as the guard or the admission log records it, whose process or a descendant names the
    owner in its command line or environment; any other process of the account that does; or one that names
    the device's UDID. environments is the table of a PS_ENVIRONMENTS listing, and admissions the PIDs of live
    admissions. An owner that cannot be searched for, or a listing that shows no environment, accounts for
    it, so that only a search that could have found the owner releases the entry. simulator, the PID of the
    device's own launchd_sim while it still runs, is left out of the search for its UDID with its descendants,
    whose paths all name it."""
    owner, udid = item.get("owner"), str(item.get("device") or "").upper()
    if not isinstance(owner, str) or len(owner.strip()) < 8:
        return f"its owner {owner!r} is too short to search processes for"
    own = environments.get(os.getpid())
    if own is None or "PATH=" not in own["args"]:
        return "ps did not show this reap's own environment, so it cannot show that no process names the owner"
    uid = os.getuid()
    for pid in sorted(admissions):
        for other, process in environments.items():
            if pid in host.lineage(environments, other) and owner in process["args"]:
                return f"live admission PID {pid} accounts for its owner: PID {other} names {owner}"
    for other, process in sorted(environments.items()):
        # This reap's own processes too: a session that reaps may be the owner.
        if process["uid"] != uid: continue
        if owner in process["args"]: return f"PID {other} names its owner {owner}"
        if udid and udid in process["args"].upper() and simulator not in host.lineage(environments, other):
            return f"PID {other} names its device {udid}"
    return None


def live_admissions(table):
    """The PIDs of the admissions that the guard or the admission log records as live in table, as the census
    counts them (live_runs). Either that cannot be read raises."""
    host.require_admissions()
    return host.live_runs(table, host.guard_owners(), host.unended())


def release_dead(found, entries, table, pools, listed, dry_run, stopping=None, *, discover_templates=False):
    """Release each entry of found that release_hold proves dead, as `devices recover --by reap` would, and
    log it; the rest come back with why each stays (owner's decision, 2026-11-04, historical issue 156).
    entries is the record as read before table's ps listing, so that a process gone from that listing was
    gone after the entry recorded it; under the record's lock, an entry whose revision has moved since is
    left. stopping maps each device this reap shut down, or in a dry run would, to its launchd_sim's PID.
    Return (released, left)."""
    stopping = stopping or {}
    try:
        groups = json.loads(listed(list(SIMULATORS)) or "")["devices"]
        simulators = {device["udid"].upper(): {**device, "runtime": runtime}
                      for runtime, group in groups.items() for device in group}
    except (TypeError, ValueError, KeyError, AttributeError) as error:
        why = f"simctl did not list its devices ({error!r}), so no device can be shown Shutdown"
        return [], [{**item, "hold": why} for item in found]
    released, left, ready = [], [], []
    for item in found:
        hold = release_hold(item, entries, table, simulators, pools, stopping if dry_run else (),
                            discover_templates=discover_templates)
        if hold: left.append({**item, "hold": hold})
        else: ready.append(item)
    if any(item.get("early") for item in ready):
        # Before its expected release, an entry goes only when nothing accounts for its owner, by a census that
        # can see each process's environment.
        try:
            environments = host.process_table(listed(list(host.PS_ENVIRONMENTS)))
            if not environments: raise host.ReapProblem("ps listed no processes with their environments")
            admissions, problem = live_admissions(environments), None
        except Exception as error:
            problem = str(error) if isinstance(error, host.ReapProblem) else f"{type(error).__name__}: {error}"
        waiting, ready = [item for item in ready if item.get("early")], [item for item in ready if not item.get("early")]
        for item in waiting:
            why = (f"its release is not due until {item['due']}, and its owner could not be checked: {problem}"
                   if problem else accounted(item, environments, admissions,
                                             stopping.get(str(item.get("device") or "").upper())))
            if why and not problem: why = f"its release is not due until {item['due']}, and {why}"
            if why: left.append({**item, "hold": why})
            else: ready.append({**item, "checked": "no live admission or other process of the account names its "
                                                   f"owner {item['owner']} or its device, in ps with environments"})
    for item in ready:
        entry = entries[item["key"]]
        owned = entry.get("ownedProcesses") or []
        recorded = [entry.get(host.HOLDER), *([{"pid": entry.get("hostProcessIdentifier"),
                                            "start": entry.get("hostProcessStart")}] if entry.get("activeRun") else []),
                    *(owned if isinstance(owned, list) else [owned])]
        pids = ", ".join(f"PID {pid}" + (f" (started {start})" if start else "") for pid, start in host.identities(recorded))
        due = (f"its expected release, {item['due']}, had not passed, but it recorded that only its holder held "
               f"it, and {item['checked']}" if item.get("early") else f"its expected release, {item['due']}, had passed")
        udid = str(entry["device"]).upper()
        absent = udid not in simulators
        shown = (f"simctl listed {len(simulators)} other devices but not {udid}, and CoreSimulator kept no folder "
                 f"{device_folder(udid)}, so the simulator no longer exists on this Mac" if absent
                 else f"simctl would show {udid} Shutdown once this reap stopped it"
                 if dry_run and udid in stopping else f"simctl showed {udid} Shutdown")
        qualified = "early: nothing accounts for its owner" if item.get("early") else "its release passed"
        found = (f"reap on this Mac found {pids} no longer running, by PID and start in ps" if pids else
                 "it recorded no process, which holds nothing once its release passed")
        item.update(verified=f"{found}; {due}; and {shown}",
                    qualified=f"{qualified}, and its simulator no longer exists" if absent else qualified,
                    condition="orphan" if entry.get("activeRun") else "held")
    if dry_run:
        return [{**item, "dryRun": True} for item in ready], left
    if not ready: return [], left
    with host.record_lock():
        record = host.device_record_whole()
        current, moment = record["devices"], datetime.now(timezone.utc).isoformat()
        for item in ready:
            entry = current.get(item["key"])
            if not isinstance(entry, dict) or entry.get("revision", 0) != item["revision"]:
                left.append({**item, "hold": "its entry changed after reap read it"})
                continue
            changed = {name: value for name, value in entry.items()
                       if name not in ("revision", "uncertain", "uncertainReason")}
            changed.update({"state": "released", "activeRun": False, "ownerChatID": None,
                            "lastOwnerChatID": entry.get("ownerChatID"), "releasedAt": moment,
                            "recovery": {"by": "reap", "at": moment, "verified": item["verified"],
                                         "condition": item["condition"], "state": entry.get("state"),
                                         "qualified": item["qualified"],
                                         "uncertainReason": entry.get("uncertainReason")}})
            current[item["key"]] = {"revision": item["revision"] + 1, **changed}
            released.append(item)
        if not released: return [], left
        # Logged first, as a stop is: a log that cannot be written releases nothing.
        for item in released: host.log_release("releasing", item)
        host.replace_record(record)
    for item in released: host.log_release("released", item)
    at = datetime.fromisoformat(moment)
    for item in released:
        entry = entries[item["key"]]
        if entry.get(host.TAKEN) and entry.get(host.ALONE) is not True:
            host.log_hold(host.hold_line("reap", item["key"], entry, at, after=None,
                               ended=f"Released by reap: {item['qualified']}"))
    return released, left


def stale_hold(key, entry, table, udid, launchd, seen):
    """reservation_hold for a booted simulator observe looks at, but a run's reservation (ALONE) not yet due
    holds it only while something accounts for its owner, by the census release_dead reads (accounted), with
    the simulator's own processes left out: one whose recorded processes are all gone and whose owner nothing
    accounts for is stale before its expected release, so that reap shuts it down and then releases its entry
    in the same run (the owner's decision, 2026-11-05, historical issue 156). A take's reservation, which
    records no ALONE, and any other keep today's rule: held until its release is due."""
    hold, note = host.reservation_hold(key, entry, table)
    if hold is None or entry.get(host.ALONE) is not True: return hold, note
    later, gone = host.reservation_hold(key, entry, table, due_holds=False)
    if later is not None or gone is None: return hold, note
    try:
        environments = host.process_table(seen(list(host.PS_ENVIRONMENTS)))
        if not environments: raise host.ReapProblem("ps listed no processes with their environments")
        admissions = live_admissions(environments)
    except Exception as error:
        why = str(error) if isinstance(error, host.ReapProblem) else f"{type(error).__name__}: {error}"
        return f"{hold}, and its owner could not be checked: {why}", None
    why = accounted({"owner": entry.get("ownerChatID"), "device": udid}, environments, admissions, launchd)
    if why: return f"{hold}, and {why}", None
    return None, (f"reservation {key} is a run's whose recorded processes are gone, and nothing accounts for its "
                  f"owner, so reap shuts it down before its expected release, {entry.get('expectedReleaseBy')}, "
                  "and then releases its entry")


def observe(root, pools, listed, *, discover_templates=False):
    """One look at the simulators the census lists as left over: for each launchd_sim by UDID, its
    PID, start, age, name and reason, and hold, why it must keep running, or None. Nothing here
    lists simctl's devices unless the census finds a simulator. Anything unread raises."""
    answers = {}

    def seen(command):
        # One listing of each kind per look, so that every condition reads the same moment.
        key = tuple(command)
        if key not in answers: answers[key] = listed(command)
        return answers[key]

    census = host.leftovers(root, seen, lambda pid: None)
    if "error" in census: raise host.ReapProblem(census["error"])
    if census["unchecked"]: raise host.ReapProblem("the census could not read " + "; ".join(census["unchecked"]))
    host.require_admissions()
    rows = [row for row in census["leftovers"] if row.get("simulator") and LAUNCHD_SIM.match(row["command"])]
    if not rows: return {}
    table = host.process_table(seen(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="]))
    try:
        groups = json.loads(seen(list(SIMULATORS)))["devices"]
        simulators = {device["udid"].upper(): {**device, "runtime": runtime}
                      for runtime, group in groups.items() for device in group}
    except (TypeError, ValueError, KeyError, AttributeError) as error:
        raise host.ReapProblem(f"simctl did not list its devices ({error!r})") from None
    entries = host.device_entries()
    own, uid, found = set(host.lineage(table, os.getpid())), os.getuid(), {}
    for row in rows:
        udid, pid = row["simulator"], row["pid"]
        device, seconds = simulators.get(udid) or {}, row.get("seconds")
        name = device.get("name") or "unnamed"
        reason, hold = None, None
        keys = [key for key, entry in entries.items() if key == name or str(entry.get("device") or "").upper() == udid]
        holds = [stale_hold(key, entries[key], table, udid, pid, seen) for key in keys]
        # A run's reservation whose recorded processes are gone and whose owner nothing accounts for (stale_hold) is
        # a stopped run's leftover however briefly it has run: on 2026-12-10 a gate stopped for disk space left 6
        # members booted, its holder killed while it released them, and the next gate booted 6 more beside them,
        # while REAP_AFTER kept all 12 for 2 hours and swap grew by tens of GiB.
        dead = next((item[1] for item in holds if item[1]), None)
        naming = [other for other, process in table.items() if process["uid"] == uid and other not in own
                  and pid not in host.lineage(table, other) and udid in process["args"].upper()]
        pool, what = pool_of(name, pools, device.get("runtime") or "")
        origin = template_provenance(device) if what == "template" or (discover_templates and pool is None) else None
        creator = origin["holder"] if origin else None
        if origin and pool is None:
            pool, what = origin["pool"], "template"
        if sum(other["simulator"] == udid for other in rows) > 1: hold = "more than one launchd_sim runs for it"
        elif device.get("state") != "Booted": hold = f"simctl shows it {device.get('state') or 'unlisted'}, not Booted"
        elif pool is None: hold = "it is neither a member of a simulator pool nor a pool's warmed template"
        elif creator and host.same_start(creator["start"], table.get(creator["pid"], {}).get("start")) is not False:
            hold = f"its template creator PID {creator['pid']} still runs"
        elif naming: hold = f"PID {naming[0]} names its UDID"
        elif any(item[0] for item in holds): hold = next(item[0] for item in holds if item[0])
        elif seconds is None: hold = "its launchd_sim's start cannot be read"
        elif seconds < host.REAP_AFTER and dead is None:
            hold = f"it has run {seconds / 3600:.1f} h, under {host.REAP_AFTER / 3600:g} h"
        if hold is None:
            note = dead
            reason = (f"{'warmed template' if what == 'template' else 'member'} of pool {pool}, left over: no live "
                      f"run, admission or process accounts for it, no live reservation holds it, and it has run "
                      f"{seconds / 3600:.1f} h") + (f"; {note}" if note else "")
        found[udid] = {"udid": udid, "name": name, "pid": pid, "start": row["start"], "seconds": seconds,
                       "hold": hold, "reason": reason}
    return found


def stop_simulator(item, reader, budget, begin, report, *, discover_templates=False):
    """Check item once more under the device record's lock, and if it is still the same stale simulator,
    log it and start its one shutdown; then report how that ended. Nothing retries it."""
    with host.record_lock():
        again = observe(report["root"], report["pools"], reader(min(budget(), host.REAP_CHECK_SECONDS)),
                        discover_templates=discover_templates).get(item["udid"])
        if again is None or again["hold"] or (again["pid"], again["start"]) != (item["pid"], item["start"]):
            why = "the census no longer lists it" if again is None else again["hold"] or "another launchd_sim runs for it"
            report["skipped"].append({**item, "hold": f"it changed before the second check passed: {why}"})
            return
        item = again
        host.log_reap("stopping", item)
        process = begin(item["udid"])
    try:
        # At least long enough to say something of a stop that started late in the budget.
        said = process.communicate(timeout=max(budget(), 10))[1]
    except subprocess.TimeoutExpired:
        # This ends only xcrun, which this file started, and asks nothing of the simulator.
        process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired): process.communicate(timeout=1)
        report["failed"].append({**item, "error": "simctl shutdown did not finish in time, so its state is unknown"})
        host.log_reap("failed", item, error=report["failed"][-1]["error"])
        return
    if process.returncode:
        error = f"simctl shutdown exited {process.returncode}: {(said or '').strip()}"
        report["failed"].append({**item, "error": error})
        host.log_reap("failed", item, error=error)
        return
    report["stopped"].append(item)
    host.log_reap("stopped", item)


def reap_simulators(root, pools, dry_run=False, scan=True, listed=None, begin=None, clock=time.monotonic):
    """stop_stale, then release_dead: each held entry of the record that it proves dead it releases, in
    released (in a dry run, says it would), and the others that nothing keeps it names in recoverable, each
    with why it stays. A problem in stop_stale releases nothing. It never raises."""
    report = stop_stale(root, pools, dry_run, scan, listed, begin, clock)
    report["recoverable"], report["released"] = [], []
    try:
        # Read before the processes are listed: an entry that records a process the listing then lacks
        # recorded it before it was gone.
        entries = host.device_entries()
        # As if no process ran: what could be named at all, without which nothing need be listed.
        if host.recoverable(entries, {}) or host.recoverable(entries, {}, early=True):
            look = listed or (lambda command: host.listing(command, host.REAP_CHECK_SECONDS))
            processes = look(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="])
            if not processes: raise host.ReapProblem("the processes could not be listed, so no held entry can be named")
            table = host.process_table(processes)
            found = host.recoverable(entries, table) + host.recoverable(entries, table, early=True)
            if found and report["problem"]:
                why = "this reap met a problem, so it releases nothing"
                report["recoverable"] = [{**item, "hold": why} for item in found]
            elif found and not report["pools"] and not scan:
                report["recoverable"] = [{**item, "hold": "no simulator pool was named or found"} for item in found]
            elif found:
                report["recoverable"] = found
                stopping = {item["udid"]: item["pid"] for item in report["stopped"] + report["eligible"]}
                report["released"], report["recoverable"] = release_dead(found, entries, table, report["pools"],
                                                                         look, dry_run, stopping, discover_templates=scan)
    except Exception as error:
        report["problem"] = report["problem"] or (str(error) if isinstance(error, host.ReapProblem)
                                                  else f"{type(error).__name__}: {error}")
    return report


def stop_stale(root, pools, dry_run=False, scan=True, listed=None, begin=None, clock=time.monotonic):
    """Shut down the simulators that are stale: `qk apple simulator-pool reap`, and before work is sent to another
    Mac. One goes only when it is a member of a pool or the pool's warmed template, among pools or,
    with scan, those the checkouts name; the census lists it left over; nothing naming its UDID runs outside its own processes;
    the device record holds no live reservation of it; and its launchd_sim has run REAP_AFTER, unless it is a dead
    run's (stale_hold), which goes at once; all
    checked again immediately before the stop, under the record's lock. It reads and logs, and never
    erases, deletes or kills. It never raises: whatever it cannot read or do, it says in problem and
    stops nothing further. It takes about REAP_SECONDS at most; listed and begin are for tests.
    It answers with stopped, failed, skipped (stale at first, then changed or out of time), eligible
    (for a dry run) and kept, each with why."""
    report = {"root": root, "pools": sorted(set(pools)), "dryRun": dry_run, "stopped": [], "failed": [], "skipped": [],
              "eligible": [], "kept": [], "problem": None}
    try:
        deadline = clock() + host.REAP_SECONDS
        budget = lambda: max(1, deadline - clock())

        def reader(seconds):
            # What one look may spend across its commands.
            if listed: return listed
            end = clock() + seconds
            return lambda command: host.listing(command, max(1, end - clock()))

        if scan: report["pools"] = sorted({*pools, *known_pools(root)})
        if not report["pools"] and not scan: return report
        found = observe(root, report["pools"], reader(min(budget(), 60)), discover_templates=scan)
        report["kept"] = [item for item in found.values() if item["hold"]]
        stale = [item for item in found.values() if not item["hold"]]
        if dry_run:
            report["eligible"] = stale
            return report
        for item in stale:
            if deadline - clock() < host.REAP_STOP_SECONDS:
                report["skipped"].append({**item, "hold": f"this reap's {host.REAP_SECONDS}s were used up"})
                continue
            stop_simulator(item, reader, budget, begin or start_shutdown, report, discover_templates=scan)
    except Exception as error:
        report["problem"] = f"{type(error).__name__}: {error}" if not isinstance(error, host.ReapProblem) else str(error)
    return report


if __name__ == "__main__":
    host.REAPERS.append(reap_simulators)
