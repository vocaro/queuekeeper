"""`qk remote foreground`: what another Mac lacks for foreground work started over SSH, and which run holds its
foreground."""
from pathlib import Path

from queuekeeper import config, offload_host, remote
from . import capture_approvals, foreground, readiness


def add_arguments(parser):
    parser.add_argument("--host", help="the farm's Mac to reach, by its name in `qk farm list`, or an SSH destination "
                        "(default: the first Mac of the farm that takes work now)")
    parser.add_argument("--capture-runner", metavar="PATH", help="also require a direct screen-capture approval record, "
                        "lapsed or not, for this exact absolute stable runner .app path on the other Mac")


def execute(root, args, settings):
    return report(remote.chosen(args.host), args.capture_runner)


def report(host, capture_runner=None):
    """Print what another Mac lacks for foreground work started over SSH, each with the owner's fix, and who
    holds its foreground. A lease needing attended recovery is refused as it is by admission.
    A caller can also require an approval record, lapsed or not, for its exact stable capture runner."""
    found = remote.ask(host, {"foreground": True})
    entry = found.get("entry")
    held = bool(entry) and entry.get("state") not in (None, "released")
    screen = remote.ask(host, {"foreground": {"held": held}}, program=Path(readiness.__file__))
    condition = found.get("condition")
    if condition is None:  # older replies identify a holder without checking its PID there
        condition = offload_host.reservation_condition(entry, lambda _pid, _start: "held")
    if entry and entry.get("error"):
        holder, condition = entry["error"], "unknown"
    elif condition == "released":
        holder = "no run holds it"
    elif condition in ("orphan", "uncertain"):
        holder = (f"mac-foreground is {condition}, held by {entry.get('ownerChatID')} for {entry.get('purpose')}; "
                  "the next foreground run there recovers it by itself once the run's work has stopped and what it "
                  "recorded is put back, or says why it needs attended recovery")
    elif condition == "unknown":
        holder = "the recorded run's process could not be verified"
    else:
        holder = (f"{entry.get('ownerChatID')} holds it for {entry.get('purpose')}, "
                  f"expected release {entry.get('expectedReleaseBy')}")
        late = foreground.overrun(entry.get("expectedReleaseBy"))
        if late is not None: holder += f"; it has run {foreground.duration(late)} past its expected release"
    print(f"{found.get('mac')}'s foreground: {holder}")
    if "waiters" in found:
        if found["waiters"] is None:
            print("- foreground waiting order unknown")
        for place, item in enumerate(found["waiters"] or (), 1):
            print(f"- foreground place {place}: {item.get('owner')} for {item.get('purpose')}, "
                  f"joined {item.get('joinedAt')}"
                  + ("; process unverified" if item.get("process") == "unknown" else ""))
    if condition in ("orphan", "uncertain"):
        if entry.get("uncertainReason"):
            print(f"- {entry['uncertainReason']}")
        command = offload_host.recover_command("mac-foreground", entry.get("revision", 0), host=host, toolkit=config.TOOLKIT_ROOT)
        failed = (entry.get("automaticRecovery") or {}).get("failed")
        if failed: print(f"- its automatic recovery failed: {failed}")
        print(f"- only if it cannot, after checking what the run left, recover that Mac's lease with `{command}`")
    for line in screen["alertLines"]: print(line)
    for line in capture_approvals.report(screen["captureApprovals"]): print(line)
    for problem, fix in screen["problems"]:
        print(f"- {problem}: {fix}")
    if screen["problems"]:
        print(f"These are the owner's settings to change, on {remote.called(host)}; "
              "foreground work there stops until they are.")
        return remote.MISCONFIGURED
    if condition in ("orphan", "uncertain", "unknown"):
        return 2
    if capture_runner is not None:
        problem = capture_approvals.runner_problem(screen["captureApprovals"], capture_runner)
        if problem is not None:
            print(f"- {problem}")
            return remote.MISCONFIGURED
    if screen["blocked"]:
        print(f"SSH setup is ready. {screen['blocked']}. "
              f"Have the owner review it on {remote.called(host)} before trying again.")
        return 0
    print("Ready for foreground work started over SSH." if condition == "released" else
          "Configured for foreground work started over SSH. New runs wait for the holder to release it.")
    return 0
