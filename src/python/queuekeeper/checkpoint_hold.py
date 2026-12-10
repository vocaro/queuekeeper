"""A checkpoint hold: one project's checkpoint at a time across the farm (vocaro/queuekeeper#507).

`eng checkpoint` takes a project's hold before it starts and releases it when it ends, so that no second checkpoint
of the project starts on any Mac of the farm meanwhile (vocaro/vocaro-engineering#639; on 2026-11-15 a duplicate
held slots while four queue gates waited, one for 58 minutes). The owner chose a Queuekeeper-held reservation as the
lock, since it keeps working when a Mac is down (2026-12-10).

Every Mac keeps a copy of the farm's holds beside its admission log (offload_host.checkpoint_hold), each change
under that copy's lock. A take writes the hold to every Mac of the farm, this one among them, one at a time in one
order that every Mac shares, by hardware UUID: two takes at once meet first at the same Mac, whose lock lets one of
them through, and the other is answered held there before it has written anywhere. A take that finds another
attempt's live hold on any Mac takes back what it wrote and is refused, so a take holds every Mac it reached or none.

A hold names its attempt, which only a release naming that attempt removes, so a stale or late release frees no
other attempt's hold, and its holder: the process that took it, by its PID and start, on its Mac. A hold whose
holder has ended is proved stale by its own Mac and recovered by the next take; one whose Mac cannot be asked stays
held until that Mac answers or the owner recovers it, as a device reservation on an unreachable Mac does. A Mac that
cannot be reached is passed over by a take, as `qk run` passes it over, and named in the result: it runs nothing
that could take the hold meanwhile, and once it answers again, a take there meets the hold on this Mac.
"""

import argparse
import json
import os
import sys
import time
import uuid

from . import offload_host

SCHEMA = 1
# The exit statuses: taken or released; usage; held by another attempt, or a release that could not reach every
# Mac; a Mac that refused the login or whose copy cannot be changed, which is its owner's to fix.
TAKEN, USAGE, HELD, MISCONFIGURED = 0, 2, 75, 78


class Misconfigured(RuntimeError):
    """A Mac answered nothing that a hold can use: its login is refused, its toolkit cannot run, or its copy of the
    holds cannot be read or changed. Nothing is decided without it."""

    def __init__(self, mac, problem, fix):
        super().__init__(f"{mac['name']}: {problem}; to fix it, {fix}")
        self.mac, self.problem, self.fix = mac, problem, fix


class Unreachable(RuntimeError):
    """A Mac could not be reached: nothing was asked of it."""


def here():
    """This Mac, as a hold's Macs name it."""
    return {"name": offload_host.mac_name(), "id": offload_host.hardware_id(), "here": True}


def farm_macs():
    """Every Mac of the farm, this one first, then the farm's others, paused ones among them: a paused Mac takes no
    work Queuekeeper sends but may run a checkpoint of its own."""
    from . import farm
    return [here(), *({"name": mac["name"], "id": mac.get("id"), "ssh": mac["ssh"]} for mac in farm.read())]


def ordered(macs):
    """macs in the order every Mac of the farm takes a hold in: by hardware UUID, a Mac without one last by name."""
    return sorted(macs, key=lambda mac: (mac.get("id") is None, (mac.get("id") or "").upper(), mac["name"].lower()))


def ask(mac, request):
    """offload_host.checkpoint_hold's answer to request on mac: this Mac's own, or another's over ssh."""
    if mac.get("here"): answered = offload_host.checkpoint_hold(request)
    else:
        from . import remote
        try: answered = remote.ask(mac["ssh"], {"checkpointHold": request}, timeout=remote.CENSUS_TIMEOUT, unsent=True)
        except remote.Misconfigured as error: raise Misconfigured(mac, error.problem, error.fix) from None
        except remote.Unavailable as error: raise Unreachable(f"{mac['name']} could not be reached: {error}") from None
    if not isinstance(answered, dict):
        raise Misconfigured(mac, f"it answered {answered!r} to a checkpoint hold", "update its Queuekeeper")
    if answered.get("error"):
        raise Misconfigured(mac, answered["error"], f"correct its copy of the checkpoint holds, "
                            f"{offload_host.CHECKPOINT_HOLDS} beside its admission log")
    return answered


class Holds:
    """The farm's checkpoint holds, reached through ask(mac, request) on macs (farm_macs by default)."""

    def __init__(self, macs=None, ask=ask):
        self.macs, self.ask = ordered(farm_macs() if macs is None else macs), ask

    def here(self):
        """This Mac among the holds' Macs."""
        return next(mac for mac in self.macs if mac.get("here"))

    def holder_mac(self, hold):
        """The Mac of the farm a hold names as its holder's, by hardware UUID, else by name; None for none."""
        return next((mac for mac in self.macs if hold.get("macId") and mac.get("id") == hold["macId"]), None) or \
            next((mac for mac in self.macs if not hold.get("macId") and mac["name"].lower() == hold["mac"].lower()), None)

    def holder(self, project, hold):
        """Whether hold's holder still runs, asked of its own Mac: {"process": "running", "gone" or "unknown", "why",
        "checkpoints"}, the checkpoints that Mac records of project, None when it cannot say."""
        mac = self.holder_mac(hold)
        if mac is None:
            return {"process": "unknown", "checkpoints": None,
                    "why": f"it names {hold['mac']}, which is no Mac of this farm, so whether its holder runs cannot be asked"}
        try: answered = self.ask(mac, {"op": "alive", "project": project, "pid": hold["pid"], "start": hold["start"]})
        except (Unreachable, Misconfigured) as error:
            return {"process": "unknown", "checkpoints": None, "why": f"whether its holder runs cannot be asked: {error}"}
        state = answered.get("process")
        return {"process": state if state in ("running", "gone") else "unknown", "why": answered.get("why"),
                "checkpoints": answered.get("checkpoints")}

    def take(self, project, hold):
        """Take project's hold for hold's attempt on every Mac that answers: a result whose "result" is "taken", or
        "held" naming the other attempt's live holder, having written nowhere. A Mac whose copy cannot be changed
        raises Misconfigured, after taking back what was written."""
        written, unchecked, recovered = [], [], []
        try:
            for mac in self.macs:
                for _ in range(3):
                    try: answered = self.ask(mac, {"op": "take", "project": project, "hold": hold})
                    except Unreachable as error:
                        unchecked.append({"mac": mac["name"], "why": str(error)})
                        break
                    if answered.get("taken") is True:
                        written.append(mac)
                        break
                    other = answered.get("held")
                    found = self.holder(project, other)
                    if found["process"] != "gone":
                        self.release_on(written, project, hold["attempt"])
                        return {"result": "held", "project": project, "attempt": hold["attempt"], "foundOn": mac["name"],
                                "holder": {**other, **found}, "checked": [each["name"] for each in written] + [mac["name"]],
                                "unchecked": unchecked, "recovered": recovered}
                    # A stale hold is removed by its own attempt only, so that no hold taken meanwhile is freed.
                    self.release_on(self.macs, project, other["attempt"], skip=written)
                    recovered.append({"attempt": other["attempt"], "mac": other["mac"], "why": found["why"]})
                else:
                    raise Misconfigured(mac, f"the hold of {project} there kept changing", "take it again")
        except Misconfigured:
            self.release_on(written, project, hold["attempt"])
            raise
        return {"result": "taken", "project": project, "attempt": hold["attempt"], "hold": hold,
                "checked": [mac["name"] for mac in written], "unchecked": unchecked, "recovered": recovered}

    def release_on(self, macs, project, attempt, skip=()):
        """Release attempt's hold of project on each of macs that answers, but those in skip: what each said."""
        said = []
        for mac in macs:
            if any(mac is other for other in skip): continue
            try: answered = self.ask(mac, {"op": "release", "project": project, "attempt": attempt})
            except (Unreachable, Misconfigured) as error:
                said.append({"mac": mac["name"], "released": None, "why": str(error)})
                continue
            said.append({"mac": mac["name"], "released": answered.get("released") is True,
                         **({"heldBy": answered["held"]["attempt"]} if answered.get("held") else {})})
        return said

    def release(self, project, attempt):
        """Release attempt's hold of project on every Mac. Another attempt's hold is never freed."""
        said = self.release_on(self.macs, project, attempt)
        return {"result": "released", "project": project, "attempt": attempt, "macs": said,
                "unchecked": [each for each in said if each["released"] is None]}

    def status(self, project=None):
        """Every Mac's holds, of project or of every project: [{"mac", "holds"}], holds None with why for a Mac that
        did not answer."""
        found = []
        for mac in self.macs:
            try: holds = self.ask(mac, {"op": "list"})["holds"]
            except (Unreachable, Misconfigured) as error:
                found.append({"mac": mac["name"], "holds": None, "why": str(error)})
                continue
            found.append({"mac": mac["name"], "holds": {name: hold for name, hold in holds.items()
                                                        if project is None or name == project}})
        return found

    def recover(self, project, attempt, unchecked=None):
        """Remove attempt's hold of project from every Mac once its holder is proved gone, or, with unchecked, the
        owner's reason, when it cannot be asked. A holder that runs keeps it."""
        copies = [hold for host in self.status(project) for hold in (host["holds"] or {}).values()
                  if hold["attempt"] == attempt]
        if not copies: return {"result": "absent", "project": project, "attempt": attempt}
        found = self.holder(project, copies[0])
        if found["process"] == "running" or (found["process"] == "unknown" and not unchecked):
            return {"result": "held", "project": project, "attempt": attempt, "holder": {**copies[0], **found}}
        return {**self.release(project, attempt), "result": "recovered", "holder": {**copies[0], **found},
                **({"uncheckedBecause": unchecked} if found["process"] == "unknown" else {})}


def new_hold(attempt, pid, commit, mac=None):
    """The hold that attempt takes for process pid on this Mac, at commit."""
    mac = mac or here()
    start = offload_host.kernel_start(pid)
    return {"attempt": attempt, "mac": mac["name"], "macId": mac.get("id"), "pid": pid, "start": start, "commit": commit,
            "takenAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def where(holder):
    """The running checkpoint a refusal names: its Mac, commit and lane, as far as they are known."""
    checkpoints = holder.get("checkpoints")
    lane = ("its lane is unknown" if not checkpoints else
            "before its first lane" if checkpoints[0].get("lane") is None else
            f"in lane {checkpoints[0]['lane']} ({checkpoints[0]['index']} of {checkpoints[0]['count']})")
    commit = holder.get("commit") or (checkpoints[0]["commit"] if checkpoints else None)
    return (f"on {holder['mac']} at commit {commit[:12] if commit else 'unknown'}, {lane}, attempt {holder['attempt']} "
            f"by process {holder['pid']}, since {holder['takenAt']}")


def lines(result):
    """result in words."""
    project, attempt = result.get("project"), result.get("attempt")
    said = []
    if result["result"] == "taken":
        said.append(f"took the checkpoint hold of {project} as attempt {attempt} on {', '.join(result['checked'])}")
    elif result["result"] == "held":
        holder = result["holder"]
        said.append(f"a checkpoint of {project} holds it {where(holder)}")
        if holder["process"] == "unknown":
            said.append(f"  {holder['why']}")
            said.append(f"  once it is known to have ended: qk checkpoint-hold recover {project} --attempt "
                        f"{holder['attempt']} --unchecked REASON")
    elif result["result"] in ("released", "recovered"):
        done = [each["mac"] for each in result["macs"] if each["released"]]
        said.append(f"{result['result']} attempt {attempt}'s checkpoint hold of {project}"
                    + (f" on {', '.join(done)}" if done else ": no Mac held it"))
        for each in result["macs"]:
            if each.get("heldBy"): said.append(f"  {each['mac']} holds it for attempt {each['heldBy']}, left as it is")
    elif result["result"] == "absent":
        said.append(f"no Mac holds {project} for attempt {attempt}")
    for each in result.get("recovered") or []:
        said.append(f"  recovered attempt {each['attempt']}'s stale hold from {each['mac']}: {each['why']}")
    for each in result.get("unchecked") or []:
        said.append(f"  not checked: {each.get('why')}")
    return said


def status_lines(hosts):
    said = []
    for host in hosts:
        if host["holds"] is None: said.append(f"{host['mac']}: unknown ({host['why']})")
        elif not host["holds"]: said.append(f"{host['mac']}: none")
        else:
            said.append(f"{host['mac']}:")
            said.extend(f"  {project}: attempt {hold['attempt']} on {hold['mac']}, process {hold['pid']}, commit "
                        f"{(hold['commit'] or 'unknown')[:12]}, since {hold['takenAt']}" for project, hold in host["holds"].items())
    return said


def main(argv, holds=None, out=print):
    """qk checkpoint-hold: take, release, list and recover the farm's checkpoint holds."""
    parser = argparse.ArgumentParser(prog="qk checkpoint-hold", description="One checkpoint of a project at a time "
        "across the farm: take the hold before a checkpoint starts, release it when it ends. Exit 0 taken or "
        "released, 75 held by another attempt or not released everywhere, 78 a Mac is misconfigured, 2 usage.")
    steps = parser.add_subparsers(dest="step", required=True)
    word = lambda text: text if offload_host.HOLD_WORD.fullmatch(text) else parser.error(
        f"{text!r} is no project or attempt: letters, digits, dots, hyphens and underscores, at most 100")
    taking = steps.add_parser("take", help="take PROJECT's hold for this attempt, or say who holds it")
    taking.add_argument("project", type=word)
    taking.add_argument("--commit", help="the commit the checkpoint runs, named in a refusal")
    taking.add_argument("--attempt", type=word, help="the attempt's id, made when not given; its release names it")
    taking.add_argument("--pid", type=int, help="the holder's process, by default the one that runs this command")
    releasing = steps.add_parser("release", help="release PROJECT's hold, only where this attempt holds it")
    releasing.add_argument("project", type=word)
    releasing.add_argument("--attempt", type=word, required=True)
    listing = steps.add_parser("status", help="every Mac's copy of the holds")
    listing.add_argument("project", type=word, nargs="?")
    recovering = steps.add_parser("recover", help="remove a hold whose holder has ended")
    recovering.add_argument("project", type=word)
    recovering.add_argument("--attempt", type=word, required=True)
    recovering.add_argument("--unchecked", metavar="REASON", help="the owner's reason to remove a hold whose holder's "
                            "Mac cannot be asked, once it is known to have ended")
    for each in (taking, releasing, listing, recovering):
        each.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    try:
        holds = holds or Holds()
        if args.step == "status":
            hosts = holds.status(args.project)
            if args.json: out(json.dumps({"schemaVersion": SCHEMA, "hosts": hosts}, indent=2))
            else:
                for line in status_lines(hosts): out(line)
            return TAKEN if all(host["holds"] is not None for host in hosts) else HELD
        if args.step == "take":
            pid = args.pid or os.getppid()
            try: hold = new_hold(args.attempt or uuid.uuid4().hex, pid, args.commit, mac=holds.here())
            except (LookupError, OSError) as error:
                parser.error(f"the holder, process {pid}, cannot be named by its start: {error}")
            result = holds.take(args.project, hold)
        elif args.step == "release": result = holds.release(args.project, args.attempt)
        else: result = holds.recover(args.project, args.attempt, args.unchecked)
    except Misconfigured as error:
        result = {"result": "misconfigured", "mac": error.mac["name"], "problem": error.problem, "fix": error.fix}
        if args.json: out(json.dumps({"schemaVersion": SCHEMA, **result}, indent=2))
        else: print(f"qk checkpoint-hold: {error}", file=sys.stderr)
        return MISCONFIGURED
    except ValueError as error:  # the farm file cannot be read
        print(f"qk checkpoint-hold: {error}", file=sys.stderr)
        return USAGE
    if args.json: out(json.dumps({"schemaVersion": SCHEMA, **result}, indent=2))
    else:
        for line in lines(result): out(line)
    return HELD if result["result"] == "held" or result.get("unchecked") and args.step != "take" else TAKEN
