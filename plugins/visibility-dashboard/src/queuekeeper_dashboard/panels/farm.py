"""The Farm tab: each Mac's admission slots, who holds them and who waits, for every project, and what admission
judges the Mac by: its CPU's busy share, its load, its memory pressure and whether its screen is locked.

Reading another Mac takes a second or more over SSH for each question, so the readings are made in a thread of
their own and kept: a request is answered at once with the last ones, and ones older than FRESH seconds start
others. Readings are made only while the tab is asked."""
import math
import threading
import time

from queuekeeper import views
from .. import admission_ids, now as words

TITLE, ORDER = "Farm", 20
FRESH = 10.0
STATE = {"reading": None, "detail": {}, "at": 0.0, "busy": False, "error": None}
LOCK = threading.Lock()


def read_macs():
    """The macs view (queuekeeper.views.macs), which `qk view macs --json` prints: each Mac's admission reading and
    condition, with how the core judges it."""
    return views.macs()


def read_devices():
    """The devices view (queuekeeper.views.devices), which `qk view devices --json` prints."""
    return views.devices()


def project_of(found):
    """The project a holder's or waiter's work is for, by its origin, or None when it names none."""
    origin = found.get("origin") if isinstance(found.get("origin"), dict) else {}
    return origin.get("repository") if isinstance(origin.get("repository"), str) and origin.get("repository") else None


def refresh():
    with LOCK: last = STATE["detail"]
    # The fleet view reads the Macs and the devices, lets the last conditions stand when they cannot be read again,
    # and keeps them for every process, so that `qk dashboard now` has them while this server reads them.
    found = views.fleet(last, read_macs, read_devices)
    macs, devices = found["macs"], found["devices"]
    reading, error, detail = (macs if macs["read"] else None), macs["error"], macs["conditions"]
    with LOCK:
        STATE["devices"] = devices
        if reading is not None: STATE["reading"] = reading
        if detail is not None: STATE["detail"] = detail
        now = time.time()
        STATE.update(at=now, busy=False, error=error)


def current():
    """(the last reading or None, when it was made, why the last try failed or None), starting a new reading in
    the background when the last is old."""
    with LOCK:
        if not STATE["busy"] and time.time() - STATE["at"] > FRESH:
            STATE["busy"] = True
            threading.Thread(target=refresh, daemon=True).start()
        found = STATE["reading"]
        if found:
            found = {**found, "hosts": views.age_environment_hosts(found.get("hosts", []), lost=bool(STATE["error"]))}
        return found, STATE["at"], STATE["error"]


def host(found, names=None):
    names = names or {}
    slots = found.get("slots") or []
    limits = found.get("limits") or {}
    projects = {holder.get("identity"): project_of(holder) for holder in found.get("holders") or []}
    return {"name": found.get("name"), "role": found.get("role"), "state": found.get("state"),
            **({"paused": True} if found.get("paused") else {}),
            "reasons": found.get("reasons") or [], "load": found.get("condition"),
            # The core's judgments of it (views.macs).
            "standing": found.get("standing"), "holdingBack": found.get("holdingBack") or [], "overLimit": found.get("overLimit"),
            # Each slot in order: whether it is held, the project of the work holding it, and whether it is guaranteed.
            **({"environmentView": found["environmentView"]} if "environmentView" in found else {}),
            "cells": [{"held": bool(slot.get("holder") or slot.get("environmentReserved")), "project": projects.get(slot.get("holder")),
                       "guaranteed": bool(slot.get("guaranteed")), **({"environmentReserved": True} if slot.get("environmentReserved") and not slot.get("holder") else {})} for slot in slots],
            "slots": {"used": sum(1 for slot in slots if slot.get("holder") or slot.get("environmentReserved")), "guaranteed": limits.get("slots"),
                      "most": limits.get("slotsMax") or len(slots)},
            "holders": [{"id": names.get(holder.get("identity"), holder.get("identity")), "label": holder.get("label"), "heldSeconds": holder.get("heldSeconds"), "project": project_of(holder),
                         "slots": len(holder.get("slots") or []), "wholeHost": bool(holder.get("wholeHost")),
                         "exclusive": bool(holder.get("exclusive"))} for holder in found.get("holders") or []],
            "waiters": [{"id": names.get(waiter.get("request") or waiter.get("identity"), waiter.get("request") or waiter.get("identity")), "label": waiter.get("label"), "waitedSeconds": waiter.get("waitedSeconds"), "project": project_of(waiter),
                         "reason": waiter.get("reason"), "brief": waiter.get("brief"),
                         **({key: waiter[key] for key in ("environment", "environmentJob") if key in waiter}
                            if waiter.get("environment") else {})} for waiter in found.get("waiters") or []]}


def admission(reading, role, identifier, names=None):
    """Find a request only in the observed farm state. A waiting request keeps its link when it is admitted:
    its request ID becomes the holder's identity, even when its queue place used another identity.
    """
    names = names or {}
    fields = ("identity", "request", "label", "pid", "start", "origin", "process", "kind", "model", "slots",
              "wholeHost", "exclusive", "admittedAt", "heldSeconds", "waitedSeconds", "position", "queued",
              "refusal", "reason", "sampledSeconds", "stale", "away", "lastAskedSeconds", "holdsBack",
              "stranded", "cpuPercent", "progress", "admissionKind", "brief", "environment", "lane")
    for host_ in (reading or {}).get("hosts", []):
        inventory = host_.get("environmentView") or {}
        if role not in (host_.get("role"), host_.get("id"), inventory.get("parentId")) or not role: continue
        attempts = inventory.get("attempts", [])
        guest = next((one for one in attempts if identifier == one["id"]), None)
        if guest:
            return {"id": identifier, "host": host_.get("name"), "role": role, "state": "guest", "guest": guest,
                    "inventoryState": inventory.get("state"),
                    "parentObserved": bool(guest.get("admission")) and any(one.get("identity") == guest["admission"]
                                                                                 for one in host_.get("holders") or [])}
        for collection, state in (("holders", "running"), ("waiters", "waiting")):
            for found in host_.get(collection) or []:
                identity = found.get("request") or found.get("identity")
                if identifier not in (found.get("identity"), found.get("request"), names.get(identity), names.get(found.get("identity"))): continue
                guest = next((one for one in attempts if identity in (one.get("admission"), one.get("request"))), None)
                return {**{field: found[field] for field in fields if field in found},
                        **({"guest": guest, "inventoryState": inventory.get("state"), "role": role} if guest else {}),
                        "id": names.get(identity, identifier), "host": host_.get("name"), "state": state}
        guest = next((one for one in attempts if identifier in (one.get("admission"), one.get("request"))), None)
        if guest:
            return {"id": identifier, "host": host_.get("name"), "role": role, "state": "guest", "guest": guest,
                    "inventoryState": inventory.get("state"), "parentObserved": False}
    return {"id": identifier, "state": "missing"}


def data(repository, query, flow=None):
    """The Farm tab's answer (facts) with what the page draws in its words (present)."""
    answer = facts(repository, query, flow)
    if repository and (detail := answer.get("admission")): guest_gate(detail, {repository.name: repository})
    return present(answer, getattr(repository, "name", None))


def guest_gate(detail, repositories):
    """An active gate can supply its exact link and log; the durable attempt supplies the job identity."""
    from . import each, load
    guest = detail.get("guest")
    if not guest or guest["state"] == "released": return
    job = guest.get("job") or {}
    if not job.get("repository") and not guest.get("dispatch"): return
    # A remote receiver may know only the dispatch. The queue view has already matched
    # dispatch, parent and attempt, even when no job label traveled with the workload.
    matches = []
    queue = load("queue")
    candidates = repositories if guest.get("dispatch") else {
        name: repo for name, repo in repositories.items() if name == job["repository"]}
    for name, state, _ in each(candidates, queue.view):
        current = (state or {}).get("round") or {}
        for role, gate in (current.get("gates") or {}).items():
            match = gate.get("isolation") or {}
            if match.get("attempt") == guest["id"] and match.get("parentId") == guest.get("parentId"):
                matches.append((queue.gate(role, gate), {"repository": name, "round": current["round"], "lane": gate.get("lane")}))
    if len(matches) == 1:
        detail["gate"], detail["job"] = matches[0]


def facts(repository, query, flow=None):
    """The Farm tab's readings: each Mac's slots and who holds and waits for them, the devices, and the flow map
    (queue.flow_map) of repository, or flow when given, unless the request asks for one admission's details."""
    from . import load
    reading, at, error = current()
    if query.get("admission"): flow = None
    elif flow is None and repository is not None:
        queue = load("queue")
        flow = queue.flow_map(queue.data(repository, {}), repository.name)
    names = admission_ids.names_for(reading)
    with LOCK: devices = STATE.get("devices")
    return {"deviceRecord": devices, "flow": flow, "readAt": at if reading else None, "error": error,
            **({"admission": admission(reading, query.get("host"), query["admission"], names)} if query.get("admission") else {}),
            "hosts": [host(found, names) for found in (reading or {}).get("hosts", [])] if reading else None}


def everywhere(repositories, query):
    """The farm is every project's already: admission is a Mac's, not a repository's. Its flow map is every
    repository's."""
    from . import load
    queue = load("queue")
    answer = facts(None, query, None if query.get("admission") else queue.flow_map(queue.everywhere(repositories, {})))
    if detail := answer.get("admission"): guest_gate(detail, repositories)
    return present(answer, None)


def summary(repository):
    reading, _, error = current()
    if not reading: return {"title": "Farm", "text": error or "Reading the Macs…", "level": "warning" if error else "plain"}
    hosts = [host(found) for found in reading.get("hosts", [])]
    read_ = [found for found in hosts if found["state"] == "observed"]
    unread, held = reading.get("unread") or [], reading.get("heldBack") or {}
    waiting = sum(len(found["waiters"]) for found in read_)
    text = (f"{len(read_)} {'Mac' if len(read_) == 1 else 'Macs'} read, {sum(found['slots']['used'] for found in read_)} of "
            f"{sum(found['slots']['most'] for found in read_)} slots in use" + (f", {waiting} waiting" if waiting else ""))
    # What holds each Mac back (views.macs), as its card says it too.
    for name, why in held.items():
        text += f"; {name} " + " and ".join(HELD.get(one, one) for one in why)
    if unread: text += f"; {', '.join(map(str, unread))} could not be read"
    return {"title": "Farm", "text": text, "level": "warning" if unread or held else "plain"}


# What the page draws, in its words. The judgments are the core's: how a Mac stands and what holds it back
# (views.macs), how a device stands (views.devices) and why a request waits
# (views.macs).

# What holds a Mac back (host_health.holding_back), said after its name.
HELD = {"cpu": "is over its CPU limit", "memory": "is under memory pressure", "shortage": "is short of memory",
        "screen": "has its screen locked"}
KINDS = {"ordinary": "Shared", "wholeHost": "Whole host", "exclusive": "Exclusive"}
CONNECTIONS = {"connected": "Connected", "disconnected": "Disconnected", "connecting": "Connecting",
               "unavailable": "Unavailable", "notDetected": "Not detected", "unknown": "Connection unknown",
               "undeclaredWay": "Not by a declared way"}
# A declared device no Mac reaches, by its absence's state (reach.absence) and, once unreachable, what its declaration
# makes that.
ABSENT = {"settling": "Just lost", "unknown": "Not known", ("unreachable", "offline"): "Offline, allowed",
          ("unreachable", "error"): "Unreachable"}
TRANSPORTS = {"localNetwork": "Network", "network": "Network", "wired": "USB", "usb": "USB"}
RESERVATIONS = {"released": "Unreserved", "held": "Reserved", "reserved": "Reserved", "active": "Reserved · running",
                "orphan": "Needs recovery", "uncertain": "Needs recovery"}
RECOVERY = {"orphan": "Its run ended while holding it: `qk devices recover` puts it right",
            "uncertain": "What its last run changed is not yet proven put back: `qk devices recover`"}
# The badge each standing draws, and the standings drawn faded, not reached.
BADGES = {"good": "✓", "bad": "✕", "warning": "!", "reserved": ""}
FADED = ("bad", "offline")
ICONS = ("laptop", "desktop", "iphone", "ipad")
MOST_CELLS = 12  # the most slots the flow map draws a cell for


def whole(value):
    """value rounded to a whole number, a half up, as the page has always shown it."""
    return math.floor(value + 0.5)


def icon(kind, standing, label):
    """A Mac's or device's icon: its kind, the badge its standing draws (none for one without), whether it is drawn
    faded, and its label."""
    return {"kind": kind if kind in ICONS else "other", "badge": standing if standing in BADGES else None,
            "glyph": BADGES.get(standing, ""), "faded": standing in FADED, "label": label}


def work(found, host_, repository, running):
    """A holder or waiter as a row: its label, how long it has held or waited, and for one waiting, why, first in
    brief and the whole behind a toggle when there is more."""
    seconds = found.get("heldSeconds" if running else "waitedSeconds")
    shown = {**found, "title": found.get("label") or "Unnamed work", "elapsed": words.span(seconds) if words.number(seconds) else "–",
             "projectTitle": found.get("project") or "No project recorded",
             "link": words.to_admission(repository, host_.get("role"), found["id"]) if found.get("id") else None}
    reason, brief = found.get("reason"), found.get("brief")
    if environment := found.get("environment"):
        shown["title"] += " · VM " + environment["profile"] if environment.get("provider") == "tart" else ""
    if not running and reason and brief:
        shown["brief"] = f"Waiting: {brief[:1].upper()}{brief[1:]}"
        if brief != reason: shown["why"] = reason
    return shown


def shortage_words(found, where):
    """A Mac short of memory (host_health.shortage) as the page lays it out."""
    swap, largest = found.get("swap"), found.get("largest") or []
    most = max([1, *(one["residentBytes"] for one in largest)])
    free = [{"command": f"sudo killall {one['name']}", "before": "Run ",
             "after": f" on {where} to free {words.size(one['residentBytes'])}; launchd starts it again, so nothing is lost."}
            if one.get("restarted") else {"text": f"Quit {one['name']} to free {words.size(one['residentBytes'])}, or restart {where}."}
            for one in found.get("free") or []]
    return {"heading": "Short of memory", "note": "Runs slow, and a lane's tests may time out unreached", "free": free,
            "swap": {"text": f"{words.size(swap['usedBytes'])} of {words.size(swap['totalBytes'])} · {whole(100 * swap['share'])}%",
                     "pressure": f"pressure {swap['pressure']}", "label": f"{whole(100 * swap['share'])}% of swap used",
                     "tenths": min(10, whole(10 * swap["share"]))} if swap else None,
            "largest": [{"name": one["name"], "size": words.size(one["residentBytes"]), "outsized": one.get("outsized"),
                         "uptime": f"up {words.span(one['seconds'])}" if words.number(one.get("seconds")) else "",
                         "tenths": max(1, whole(10 * one["residentBytes"] / most)),
                         "title": f"PID {one['pid']}" + (", more than a quarter of this Mac's memory" if one.get("outsized") else "")}
                        for one in largest],
            "footnote": "Queuekeeper stops nothing itself, since that takes the owner's password."}


def condition_words(found, where, holding=(), over=False):
    """What admission judges a Mac by (host_health.condition), as the page shows it: its CPU's busy share as a gauge
    with its limit, the signals that hold work back as flags, and its memory shortage or health warning. holding and
    over are the core's judgments of it (views.macs: holdingBack, overLimit)."""
    if not found: return None
    if found.get("error"): return {"error": f"Its load could not be read: {found['error']}"}
    busy, limit = found.get("cpuBusy"), found.get("busyLimit")
    flags = []
    if "cpu" in holding and words.number(found.get("load")): flags.append({"text": f"load {found['load']:.1f}"})
    if found.get("memory") and found["memory"] != "normal" and not found.get("shortage"):
        flags.append({"text": f"memory {found['memory']}"})
    if found.get("screen") != "unlocked":
        locked = found.get("screen") == "locked"
        flags.append({"text": "screen locked" if locked else "screen not read",
                      **({"title": "Lanes that need an unlocked screen wait"} if locked else {})})
    shown = {"flags": flags,
             "gauge": {"share": busy, "limit": limit, "over": bool(over),
                       "caption": "CPU busy" + (f" · limit {whole(limit)}%" if words.number(limit) else "")}
             if words.number(busy) else None, "unread": "CPU busy share not read"}
    if found.get("shortage"): shown["shortage"] = {**shortage_words(found["shortage"], where), "title": found.get("health")}
    elif found.get("health"): shown["health"] = found["health"]
    return shown


PHASES = {"reserved": "Reserved", "preparing": "Preparing guest", "ready": "Guest ready", "running": "Running",
          "collecting": "Collecting evidence", "disposing": "Verifying disposal", "released": "Released",
          "quarantined": "Cleanup quarantined"}
PROFILE_STATES = {"ready": "Ready", "pending": "Pending verification", "full": "Full", "uncertain": "Cleanup uncertain",
                  "paused": "Paused", "draining": "Paused · draining", "incompatible": "Incompatible",
                  "blocked": "Temporarily blocked", "stale": "Stale"}


def guest_words(guest, host_, inventory):
    job = guest.get("job") or {}
    stale = inventory.get("state") != "observed"
    status = PHASES[guest["state"]]
    return {**guest, "title": "Guest " + guest["id"][:8], "status": ("Last seen: " if stale else "") + status,
            "jobSaid": " / ".join(value for value in (job.get("repository"), job.get("lane")) if value) or "Job unknown",
            "elapsed": words.span(guest["elapsedSeconds"]), "warning": stale or guest["state"] == "quarantined",
            "link": words.to_admission(None, guest.get("parentId") or host_.get("role"), guest["id"])}


def environments_words(found):
    inventory = found.get("environmentView")
    if not inventory: return None
    if inventory.get("state") == "observed" and not inventory.get("profiles"): return None
    capacity = inventory.get("capacity")
    slots = (f"{capacity['used']} of {capacity['limit']} VM slots used" if capacity else "VM capacity unknown")
    if inventory.get("state") != "observed": slots = "Last reading · " + slots if capacity else slots
    profiles = []
    for profile in sorted(inventory.get("profiles", []), key=lambda item: item["profile"]):
        guests = [guest_words(one, found, inventory) for one in inventory.get("attempts", [])
                  if one["profile"] == profile["profile"] and one["state"] != "released"]
        contract = profile["contract"]
        profiles.append({"name": profile["profile"], "status": PROFILE_STATES[profile["state"]],
                         "sub": " · ".join(value for value in (contract.get("os"), contract.get("toolchain"),
                                                 f"contract v{contract['version']}", f"revision {profile['revision']}") if value),
                         "capacity": f"{profile['inUse']} of {profile['capacity']} reserved",
                         "verified": ["Verified ", profile["verifiedAt"]] if profile.get("verifiedAt") else None,
                         "warning": profile["state"] != "ready", "reason": profile.get("reason"), "next": profile.get("next"),
                         "empty": "No active guests" if profile["inUse"] == 0 else "Guest details unavailable",
                         "guests": guests})
    return {"slots": slots, "reason": inventory.get("reason"), "next": inventory.get("next"), "profiles": profiles,
            "fold": len(profiles) > 3, "foldTitle": words.plural(len(profiles), "VM profile")}


def host_words(found, repository):
    """A Mac as its card draws it."""
    load = found.get("load") or {}
    hardware = load.get("hardware") or {}
    standing = found.get("standing")
    read_ = found.get("state") == "observed"
    where = "this Mac" if found.get("role") == "here" else found.get("name")
    slots = found.get("slots") or {}
    named = {"laptop": "laptop", "desktop": "desktop"}.get(hardware.get("kind"), "Mac")
    return {**found, "read": read_, "standing": standing, "icon": icon(hardware.get("kind"), standing, f"{named}, {standing}"),
            "model": hardware.get("model"), "stateSaid": "Paused" if found.get("paused") else None if read_ else found.get("state"),
            "slotsSaid": f"{slots.get('used')} of {slots.get('most')} slots" if read_ else None,
            "guaranteedSaid": f"{slots['guaranteed']} always open, underlined" if read_ and slots.get("guaranteed") else None,
            "cells": [{**cell, "title": ("Environment reservation remains charged" if cell.get("environmentReserved") else
                       f"{cell.get('project') or 'Work with no project'} holds this slot" if cell.get("held") else "Free")
                       + (", always open" if cell.get("guaranteed") else "")} for cell in found.get("cells") or []],
            "condition": condition_words(found.get("load"), where, found.get("holdingBack") or (), found.get("overLimit")),
            "holders": [work(one, found, repository, True) for one in found.get("holders") or []],
            "waiters": [work(one, found, repository, False) for one in found.get("waiters") or []],
            "environments": environments_words(found),
            "empty": "Nothing is running or waiting." if read_ else None}


def device_words(device):
    """A recorded device as its row draws it: how the farm's Macs reach it, as `qk devices status` judges it (the
    devices provider's observations), and its reservation."""
    connection = device.get("connection") or "unknown"
    # The view's judgment (views.devices); a reading kept before the view gave one has none, so it is not known.
    standing = device.get("standing")
    absence = device.get("absence") or {}
    gone = absence.get("state") not in (None, "reached")
    said = (ABSENT.get(absence["state"]) or ABSENT.get((absence["state"], absence.get("absent")), "Unreachable")) if gone \
        else CONNECTIONS.get(connection, "Connection unknown")
    over = TRANSPORTS.get(device.get("transport")) if connection == "connected" and not gone else None
    elsewhere = f"on {device['mac']}" if over and device.get("mac") and not device.get("here") else None
    return {**device, "standing": standing,
            "icon": icon(device.get("kind"), standing, f"{device.get('model') or device.get('kind') or 'device'}, {said.lower()}"),
            "sub": " · ".join(part for part in (device.get("model"), device.get("purpose"),
                                                f"Owner: {device['owner']}" if device.get("owner") else None,
                                                f"Expected release: {device['releaseBy']}" if device.get("releaseBy") else None,
                                                words.plural(device["waiting"], "recorded waiter") if device.get("waiting") else None) if part),
            "connectionSaid": " · ".join(filter(None, (said, over, elsewhere))), "connectionTone": connection,
            "connectionTitle": absence.get("said") or "How the farm's Macs reach it, as `qk devices status` reads them",
            "reservationSaid": RESERVATIONS.get(device.get("state"), device.get("state")),
            "reservationTitle": RECOVERY.get(device.get("state"), "Reservation status")}


def devices_words(record):
    """The devices card."""
    if not record: return {"reading": "Reading device reservations…"}
    shown = {"devices": [device_words(one) for one in record.get("devices") or []],
             "checked": ["Checked ", words.at(record["checkedAt"], "ago")] if record.get("checkedAt") else None}
    if record.get("error"): shown["error"] = record["error"]
    if record.get("connectionError"): shown["connectionError"] = f"No Mac's devices could be read: {record['connectionError']}"
    if record.get("deferredTo"):
        shown["deferred"] = (f"Physical-device reservations are managed on {record['deferredTo']}. "
                             "Open its dashboard to see those reservations.")
    if not shown["devices"] and not record.get("error") and not record.get("deferredTo"):
        shown["empty"] = "No physical devices recorded yet. Devices appear after a reservation with qk devices take or qk devices reserve."
    return shown


def admission_words(found):
    """One admission's own page: its facts, and why it waits."""
    origin = found.get("origin") if isinstance(found.get("origin"), dict) else {}
    waiting = found.get("state") == "waiting"
    elapsed = found.get("waitedSeconds" if waiting else "heldSeconds")
    shown = {**found, "heading": "Admission details"}
    if found.get("state") == "missing":
        return {**shown, "missing": "This request is no longer in the latest farm reading. It may have finished, withdrawn, "
                                    "or moved to another Mac."}
    guest = found.get("guest")
    if found.get("state") == "guest":
        job = found.get("job") or guest.get("job") or {}
        shown_guest = guest_words(guest, found, {"state": found.get("inventoryState")})
        gate = found.get("gate") or {}
        rows = [("Host", found.get("host"), None), ("Profile", guest["profile"], None),
                ("Revision", guest["profileRevision"], None), ("Status", shown_guest["status"], None),
                ("Elapsed", shown_guest["elapsed"], None), ("Repository", job.get("repository"), words.to_panel("queue", job.get("repository"))),
                ("Round", job.get("round"), None), ("Lane", job.get("lane"), None),
                ("Admission", guest.get("admission"), words.to_admission(None, found.get("role"), guest.get("admission")) if found.get("parentObserved") else None),
                ("Gate", gate.get("name"), words.to_gate(job.get("repository"), gate.get("role"), job.get("round"))),
                ("Output", gate.get("log"), words.to_log(job.get("repository"), gate.get("log"))),
                ("Next check on the parent Mac", "qk doctor --check-only" if guest["state"] == "quarantined" else
                 "qk farm vm list --json" if shown_guest["warning"] else None, None)]
        return {**shown, "heading": "VM guest details", "title": shown_guest["title"], "facts": words.facts(rows)}
    rows = [("Host", found.get("host")), ("Status", "Waiting" if waiting else "Running"),
            ("Elapsed", words.span(elapsed) if words.number(elapsed) else None),
            ("Admission", KINDS.get(found.get("admissionKind"))), ("Process", found.get("process")),
            ("Process ID", found.get("pid")), ("Priority position", found.get("position")),
            ("Slots", ", ".join(map(str, found["slots"])) if isinstance(found.get("slots"), list) else None),
            ("CPU", f"{found['cpuPercent']:.1f}%" if words.number(found.get("cpuPercent")) else None),
            ("Requested by", origin.get("requester")), ("Queue round", origin.get("queue")),
            ("Repository", origin.get("repository")), ("Branch", origin.get("branch")), ("Worktree", origin.get("worktree")),
            ("Session", origin.get("session")), ("Origin Mac", origin.get("mac"))]
    shown.update(title=found.get("label") or "Unnamed work", facts=words.facts([(label, text, None) for label, text in rows]))
    if guest:
        shown["facts"] += words.facts([("VM guest", guest["profile"] + " · " + guest["id"][:8],
                                       words.to_admission((guest.get("job") or {}).get("repository"), found.get("role"), guest["id"]))])
    elif environment := found.get("environment"):
        shown["facts"] += words.facts([("VM profile", environment["profile"], None)])
    if waiting:
        sampled = found.get("sampledSeconds")
        shown["waitingWhy"] = {"heading": "Why it is waiting", "text": found.get("reason") or "No wait reason was recorded.",
                               "stale": ("This observation is stale" + (f": recorded {words.span(sampled)} ago." if words.number(sampled) else "."))
                               if found.get("stale") else None,
                               "away": "The request is away; its queue place is retained." if found.get("away") else None}
    if found.get("stranded"): shown["stranded"] = "This admission is stranded and remains counted until recovered."
    return shown


def flow_words(model, repository, hosts=()):
    """The flow map (queue.flow_map) in the order and words the page draws it: who has entries in the queues, the
    queues, the rounds' gates, the Macs they run on and main. Each column follows the one to its right, so that the
    lines between them run level rather than crossing: the gates in the order of the Macs they run on (one waiting
    for a Mac last), and the queues in the order of their gates. With more than one queue, those with nothing in
    them and no gate share one node. Each edge says whether dots travel it, while a worker moves its queue."""
    key = lambda gate: (gate.get("repository"), gate.get("role"))
    macs, moving, back = model.get("macs") or [], model.get("moving"), model.get("back")
    by_host = {host.get("role"): host for host in hosts}
    placements = {}
    for gate in model.get("gates") or []:
        if placement := views.gate_environment(hosts, gate, gate.get("repository"), gate.get("round"), model["gates"]):
            if placement.get("kind") != "clean-user": placements[key(gate)] = placement
    single = len(model.get("queues") or []) == 1
    def mac_of(gate):
        return next((at for at, mac in enumerate(macs) if any(key(one) == key(gate) for one in mac.get("gates") or [])), len(macs))
    gates = sorted(model.get("gates") or [], key=mac_of)
    round_of = lambda one: next((at for at, gate in enumerate(gates) if gate.get("repository") == one["name"]), len(gates))
    busy = lambda one: single or one.get("waiting") or one.get("testing") or one.get("held") or any(
        gate.get("repository") == one["name"] for gate in gates)
    quiet = [one for one in model.get("queues") or [] if not busy(one)]
    queues = sorted([one for one in model.get("queues") or [] if busy(one)], key=round_of)
    shown_queues = []
    for one in queues:
        stopped = not one.get("worker") and one.get("waiting")
        said = "held" if one.get("held") else f"{one['waiting']} waiting, no worker" if stopped else \
            " · ".join(part for part in (f"{one.get('waiting', 0)} waiting", f"{one['testing']} testing" if one.get("testing") else None) if part)
        shown_queues.append({**one, "said": said, "alarm": bool(one.get("held") or stopped),
                             "kind": "held" if one.get("held") else "running" if one.get("testing") else "",
                             "link": words.to_panel("queue", one["name"]), "tip": f"Only {one['name']}",
                             "inRound": f"{one['testing']} in the round" if one.get("testing") else None})
    if quiet:
        shown_queues.append({"name": words.plural(len(quiet), "idle queue"), "quiet": [one["name"] for one in quiet],
                             "waiting": 0, "testing": 0, "said": "nothing waiting", "kind": "idle"})
    by_name = {one["name"]: one for one in shown_queues}
    agents = list(model.get("agents") or [])
    if back and not any(one.get("name") == back.get("agent") for one in agents):
        agents.append({"name": back.get("agent"), "waiting": 0, "testing": 0, "back": True, "queues": []})
    shown_agents = []
    for one in agents:
        if one.get("back"):
            said = ["conflicted " if back.get("state") == "conflict" else "came back ", words.at(back.get("settled"), "ago")]
            shown_agents.append({**one, "said": said, "color": "back", "link": words.to_entry(back.get("repository"), back.get("id")),
                                 "tip": back.get("subject") or back.get("id"), "edges": []})
            continue
        said = " · ".join(part for part in (f"{one['testing']} testing" if one.get("testing") else None,
                                            f"{one['waiting']} waiting" if one.get("waiting") else None) if part)
        shown_agents.append({**one, "said": said, "color": "plain" if one.get("more") or one.get("name") == "Person" else "agent",
                             "edges": [{"queue": name, "live": bool(moving and by_name[name].get("worker") and not by_name[name].get("held"))}
                                       for name in one.get("queues") or [] if name in by_name]})
    shown_gates = []
    for one in gates:
        role_name = one.get("name") or words.role_name(one.get("role"))
        doing = "waiting for a Mac" if one.get("waiting") else one.get("phase") or "running"
        placement = placements.get(key(one)) or {}
        waiting = one.get("waiting")
        if placement.get("state") == "waiting":
            doing, waiting = "Waiting for VM " + placement["profile"], placement.get("reason") or "Waiting for VM"
        elif placement.get("state") == "unknown":
            doing, waiting = "VM placement unknown", placement["reason"]
        elif placement.get("attempt"):
            doing = ("" if placement["fresh"] else "Last seen: ") + PHASES[placement["state"]]
            waiting = None
        sub = doing if placement.get("state") in ("waiting", "unknown") else " · ".join(
            part for part in (None if single or one.get("role") == "batch" else role_name, one.get("lane"), doing) if part)
        shown_gates.append({**one, "key": "\n".join(map(str, key(one))), "title": role_name if single else one.get("repository"),
                            "sub": sub,
                            "tip": ("" if single else f"{one.get('repository')}: ") + (waiting or doing if placement else waiting or role_name),
                            "link": words.to_gate(one.get("repository"), one.get("role"), one.get("round")),
                            "waiting": waiting, "live": bool(moving and not waiting and (not placement or
                                       placement.get("fresh") and placement.get("state") in ("preparing", "ready", "running", "collecting", "disposing"))),
                            "onQueue": one.get("repository") in by_name})
    live_gate = {shown["key"]: shown["live"] for shown in shown_gates}
    shown_macs = []
    for one in macs:
        read_ = one.get("state") == "observed"
        edges = ["\n".join(map(str, key(gate))) for gate in one.get("gates") or [] if key(gate) not in placements]
        host_ = by_host.get(one.get("role"), {})
        environments = environments_words(host_)
        children = []
        if environments:
            omitted = 0
            for profile in environments["profiles"]:
                if not profile["guests"] and len(children) >= 3:
                    omitted += 1
                    continue
                children.append({"title": "VM " + profile["name"], "sub": profile["status"], "kind": "profile",
                                 "tip": profile["reason"] or profile["name"], "edges": []})
                for guest in profile["guests"]:
                    guest_edges = ["\n".join(map(str, gate)) for gate, placement in placements.items()
                                   if placement.get("attempt") == guest["id"] and placement.get("host") == one.get("role")]
                    children.append({"title": guest["title"], "sub": guest["status"], "kind": "guest", "link": guest["link"],
                                     "tip": guest["jobSaid"] + " · " + guest["status"],
                                     "edges": [{"gate": edge, "live": live_gate[edge]} for edge in guest_edges]})
            if omitted:
                children.append({"title": words.plural(omitted, "more VM profile"), "sub": "See Mac card", "kind": "profile", "edges": []})
            if not children and environments["reason"]:
                children.append({"title": "VM inventory", "sub": environments["reason"], "kind": "profile", "edges": []})
        shown_macs.append({**one, "read": read_, "short": str(one.get("name")).split(" (")[0] + (" · paused" if host_.get("paused") else ""),
                           "cells": min(MOST_CELLS, one.get("most") or 0) if read_ else 0,
                           "usedSaid": f"{one.get('used')} of {one.get('most')}" if read_ else None,
                           "stateSaid": None if read_ else one.get("state"), "running": bool(one.get("gates")),
                           "edges": [{"gate": edge, "live": live_gate[edge]} for edge in edges if edge in live_gate],
                           "children": children})
    return {"single": single, "queues": shown_queues, "agents": shown_agents, "gates": shown_gates, "macs": shown_macs,
            "back": back, "landed": model.get("landed"), "moving": moving,
            "heads": {"agents": "AGENTS", "queue": "QUEUE" if single else "QUEUES", "round": "ROUND" if single else "ROUNDS",
                      "farm": "FARM", "main": "MAIN"},
            "noAgents": "Nobody has an entry waiting", "noRound": "No round",
            "noRoundSub": "starts when one arrives" if any(one.get("worker") for one in queues) else "no worker",
            "noMacs": "The farm is not read yet", "farm": words.to_panel("farm", repository),
            "main": words.to_panel("activity", repository),
            "label": "Agents' entries flow through the queue" + ("" if single else "s") + " and the gates on the farm's Macs to main",
            "heading": "Who queued each entry" if repository else "Who queued each entry, across every repository"}


def present(answer, repository=None):
    """answer (facts) with what the page draws in its words: each Mac's card, the devices, the flow map, one
    admission's own page when it was asked for, and when the Macs were read."""
    shown = {**answer, "devices": devices_words(answer.get("deviceRecord")),
             "flow": flow_words(answer["flow"], repository, answer.get("hosts") or []) if answer.get("flow") else None,
             "macs": [host_words(found, repository) for found in answer["hosts"]] if answer.get("hosts") is not None else None,
             "macsMissing": None if answer.get("hosts") is not None else answer.get("error") or "Reading the Macs…",
             "read": ["Every project's work on each Mac. Read ", words.at(answer["readAt"], "ago"), "."
                      + (f" The last reading failed: {answer['error']}" if answer.get("error") else "")] if answer.get("readAt") else None}
    if answer.get("admission"): shown["admission"] = admission_words(answer["admission"])
    return shown
