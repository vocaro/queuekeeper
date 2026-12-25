"""`qk farm pause NAME --wait`: wait until a paused farm Mac has nothing left running or waiting there.

Whether it has drained is `qk farm restart`'s judgment (farm_restart.drain_reading), never a second one. This module
repeats the question, says what the answer waits for, and stops asking once waiting cannot help. It changes nothing
on either Mac: no work is stopped, withdrawn or shortened, and a pause that somebody ends is not made again."""
import json
import sys
import time

from . import farm, farm_restart, offload_host, remote, resources

# Seconds between two looks, and between two reports of a wait in which nothing changed.
POLL, HEARTBEAT = 10, 300
# How long the wait goes on without --limit, as long as a restart's own.
LIMIT = 1800
DRAINED, ENDED, BUSY = 0, 1, 75


def holder_left(holder, ssh):
    """One holder the Mac still counts, as the wait reports it; stuck says why it will not end by itself. A paused
    Mac is asked for nothing, so no later request there frees an entry whose process has ended."""
    process = holder.get("process")
    stuck = ("its process has ended" if process == "ended" else "its process cannot be checked" if process == "unknown"
             else "it is uncertain, and stays counted after its process ends" if holder.get("stranded") else None)
    return {"label": holder.get("label"), "pid": holder.get("pid"), "seconds": holder.get("heldSeconds"),
            "from": resources.whence(holder.get("origin")),
            **({"stuck": stuck, "fix": f"qk admissions recover {holder.get('pid')} --host {ssh}"} if stuck else {})}


def look(mac, here):
    """{"status", "message", "running", "waiting"}: drained, busy, or unknown when the Mac could not be asked.
    running and waiting name the work there, None when they could not be read."""
    keeper = farm_restart.checked_keeper(mac)
    # A restart this Mac recorded is named, so that the receiver does not take the question for another's operation.
    recorded = {"id": mac["restart"]["id"]} if mac.get("restart") else {}
    try: found = farm_restart.drain_reading(mac, farm_restart.request(mac, here, keeper, "plan", **recorded), keeper)
    except farm_restart.Unconfirmed as error: found = {"status": "unknown", "message": error.said}
    if found["status"] == "drained":
        return {"status": "drained", "message": "nothing is left running or waiting there", "running": [], "waiting": []}
    left = {"status": "unknown" if found["status"] == "unknown" else "busy", "message": found["message"],
            "running": None, "waiting": None}
    try: reading = remote.admissions_there(mac["ssh"])
    except remote.Unavailable as error:
        return {**left, "status": "unknown", "message": getattr(error, "problem", str(error))}
    if reading.get("holders") is not None and reading.get("checkpoints") is not None:
        left["running"] = [holder_left(holder, mac["ssh"]) for holder in reading["holders"]] + [
            {"label": f"checkpoint of {resources.checkpoint_description(one)}", "pid": None, "seconds": None, "from": None}
            for one in reading["checkpoints"]]
    if reading.get("waiters") is not None:
        left["waiting"] = [{"label": one.get("label"), "pid": one.get("pid"), "seconds": one.get("waitedSeconds"),
                            "from": resources.whence(one.get("origin"))} for one in reading["waiters"]]
    # An answer that names what is left says that the Mac was read, whatever else the receiver refused.
    if left["running"] or left["waiting"]:
        left["status"] = "busy"
        if left["message"] == farm_restart.ADMISSIONS_LEFT:
            left["message"] = f"{len(left['running'] or [])} running and {len(left['waiting'] or [])} waiting there"
    return left


def stuck(found, mac):
    """What is left when none of it will end by itself, by PID; None while anything else is, or may be, left."""
    left = found["running"]
    if not left or found["waiting"] != [] or not all(one.get("stuck") for one in left) or remote.running_on(mac["ssh"]):
        return None
    return {one["pid"] for one in left}


def left_lines(found):
    """What a look found, in words: why the Mac has not drained, then each piece of work with how long it has run."""
    lines = [found["message"]]
    for one, verb in [*((one, "running") for one in found["running"] or []),
                      *((one, "waiting") for one in found["waiting"] or [])]:
        time_ = f"for {resources.duration(one['seconds'])}" if one["seconds"] is not None else "for an unknown time"
        lines.append(f"  {verb} {time_}: {one['label']}" + (f", PID {one['pid']}" if one["pid"] else "")
                     + (f" (from {one['from']})" if one["from"] else ""))
        if one.get("stuck"): lines.append(f"    {one['stuck']}, so it will not drain by itself: `{one['fix']}`")
    return lines


def check(name):
    """The farm's Mac and this one's hardware UUID, or ValueError when the wait could not be judged: asked before the
    Mac is paused, so that a refusal changes nothing."""
    offload_host.environment_operator()
    mac, here = farm.find(name), farm_restart.identity()
    if not isinstance(mac.get("id"), str) or not mac["id"] or mac["id"] == here:
        raise ValueError("waiting for a Mac to drain needs a registered remote physical Mac")
    farm_restart.checked_keeper(mac)
    return mac, here


def wait(mac, here, limit=LIMIT, *, as_json=False):
    """Wait up to limit seconds for the paused Mac to drain, and return the exit status: DRAINED; BUSY when it was
    not seen to by the limit, being busy or out of reach; ENDED when waiting longer cannot help, because the pause
    was ended or what is left will not end by itself."""
    began = time.monotonic()
    shown, said_at, seen = None, began, None
    say = lambda lines: [print(line, file=sys.stderr, flush=True) for line in lines]

    def end(status, found, message):
        waited = time.monotonic() - began
        if as_json:
            print(json.dumps({"mac": mac["name"], "status": status, "waitedSeconds": round(waited, 1), "message": message,
                              "running": found["running"], "waiting": found["waiting"]}, indent=2))
        else: print(message)
        return {"drained": DRAINED, "busy": BUSY, "unknown": BUSY}.get(status, ENDED)

    while True:
        found = look(mac, here)
        current = next((one for one in farm.read() if one.get("id") == mac["id"]), None)
        if current is None or current["state"] != farm.PAUSED:
            return end(*(("resumed", found, f"{mac['name']} was resumed during the wait, so it takes work again. It was "
                          "not paused again") if current else
                         ("removed", found, f"{mac['name']} was taken out of the farm during the wait")))
        mac = current
        if found["status"] == "drained":
            return end("drained", found, f"{mac['name']} has drained: nothing is left running or waiting there. It is "
                       f"offered no work until `qk farm resume {mac['name']}`")
        now = time.monotonic()
        held = stuck(found, mac)
        if held and held == seen:
            return end("stuck", found, f"{mac['name']} will not drain by itself: what is left there has no process that "
                       "will end it. Recover each entry as shown, then wait again")
        seen = held
        key = [found["message"], *((one["label"], one["pid"], one.get("stuck")) for one in (found["running"] or []) + (found["waiting"] or []))]
        if key != shown or now - said_at >= HEARTBEAT:
            say([f"Waiting for {mac['name']} to drain ({resources.duration(now - began)}): " + left_lines(found)[0],
                 *left_lines(found)[1:]])
            shown, said_at = key, now
        if now - began >= limit:
            why = ("did not confirm by the limit that it has drained" if found["status"] == "unknown"
                   else "is still busy at the limit")
            return end(found["status"], found, f"{mac['name']} {why}: {found['message']}. Nothing there was stopped and "
                       "it stays paused; run the same command again to go on waiting")
        time.sleep(max(0, min(POLL, limit - (now - began))))
