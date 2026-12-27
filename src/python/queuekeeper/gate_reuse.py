"""Evidence a queue may use in place of running an opted-in gate lane again."""

import contextlib
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import time

from . import isolation, count_history, lane_record, lane_report, offload_host, plugins, remote, resources, shims
from .config import load, source_identity


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


HOST_REQUIREMENTS = ("timing", "labels", "toolchains", "foreground", "unlockedScreen", "devices")


def needs_live_host(definition):
    return "isolation" in definition or any(definition.get(key) for key in HOST_REQUIREMENTS) or plugins.reads_screen(definition)


def inputs(root, config, lane, environment):
    """Read a lane's declared execution inputs. Store the digest, never the probe's output."""
    probe = config.get("queue", {}).get("reuseGate", {}).get(lane)
    definition = config.get("lanes", {}).get(lane, {})
    if not probe or not definition or lane in isolation.operator(root) or needs_live_host(definition):
        return None
    # A whole group is eligible only if each member can use the same input declaration.
    members = {name: config["lanes"][name] for name in definition.get("parallel", ())}
    if any(needs_live_host(member) for member in members.values()):
        return None
    try:
        measured = subprocess.run(probe, cwd=root, env=shims.environment(environment, root),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=10, check=True).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not measured.strip():
        return None
    host = [offload_host.mac_name(), platform.machine(), platform.mac_ver()[0], platform.version()]
    return {"version": 1, "digest": digest([probe, definition, members, host, hashlib.sha256(measured).hexdigest()])}


def candidates(root, config, tip, excluded=()):
    """Identify existing local passes without asking the submitter for lane names."""
    found = {}
    for lane in config.get("queue", {}).get("reuseGate", {}):
        if lane in excluded or lane in isolation.operator(root) or needs_live_host(config.get("lanes", {}).get(lane, {})): continue
        with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            receipt = remote.passed(root, lane, tip)
            if receipt and receipt.get("ranOn") == remote.HERE and count_history.lane_receipt(receipt).get("gateInputs") and not count_history.lane_receipt(receipt).get("isolation"):
                found[lane] = {"commit": tip, "receipt": digest(receipt)}
    return found


def valid_counts(root, lane, definition, receipt, head, group=None):
    tests = receipt.get("tests", {})
    if not isinstance(tests, dict):
        return False
    count = count_history.count(tests.get("executed"))
    minimum = definition.get("minimumTests")
    if definition.get("exactTests"):
        return count == minimum
    if (minimum or count is not None) and (count or 0) < (minimum or 1):
        return False
    return count_history.dropped(root, remote.store(root), lane,
                                 {**receipt, "project": {"revision": head}}, remote.HERE, group=group) is None


def reusable(root, config, lane, entries, head, toolkit, environment):
    """Return the source of a verified pass, or None so the worker runs the lane."""
    sources = [entry.get("gateCandidates", {}).get(lane) for entry in entries]
    if not any(sources):
        return None
    tree = count_history.git(root, "rev-parse", "--verify", f"{head}^{{tree}}")
    if not tree:
        return None
    with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return verified(root, config, lane, filter(None, sources), head, tree, toolkit, environment)
    return None


def verified(root, config, lane, sources, head, tree, toolkit, environment):
    """The first of sources whose kept receipt proves a pass of lane that stands for a run at head, or None. Its
    test counts are kept at head too, naming the source, as a baseline for later runs. That copy is no pass to reuse."""
    if lane in isolation.operator(root) or needs_live_host(config.get("lanes", {}).get(lane, {})): return None
    actual = load(root)
    if lane not in actual.get("lanes", {}):
        return None
    # The command runs from the candidate, but only main can authorize the input probe.
    actual["queue"] = {"reuseGate": config["queue"]["reuseGate"]}
    toolkit_identity = source_identity(toolkit)
    if not toolkit_identity["revision"] or toolkit_identity["workingChangesSHA256"] != remote.CLEAN:
        return None
    definition = actual["lanes"][lane]
    for source in sources:
        if not isinstance(source, dict) or not isinstance(commit := source.get("commit"), str):
            continue
        if count_history.git(root, "rev-parse", "--verify", f"{commit}^{{tree}}") != tree:
            continue
        kept = remote.passed(root, lane, commit)
        if not kept or kept.get("ranOn") != remote.HERE or digest(kept) != source.get("receipt"):
            continue
        receipt = count_history.lane_receipt(kept)
        if (receipt.get("project") != {"revision": commit, "workingChangesSHA256": remote.CLEAN}
                or receipt.get("toolkit") != toolkit_identity
                or receipt.get("mac") != offload_host.mac_name()
                or receipt.get("siblings") or receipt.get("policy") or receipt.get("isolation") or not receipt.get("gateInputs")):
            continue
        if not valid_counts(root, lane, definition, receipt, head):
            continue
        if "parallel" in definition and not group_counts(root, lane, actual, definition["parallel"], receipt, head):
            continue
        if receipt["gateInputs"] == inputs(root, actual, lane, environment):
            # Keep the verified counts at the candidate commit too, without replacing an actual run.
            if commit != head:
                remote.keep(remote.store(root) / head / "reused", lane,
                            {**kept, "commit": head, "head": head, "reusedFrom": source})
            return source
    return None


def group_counts(root, lane, config, names, receipt, head):
    members = receipt.get("lanes")
    if receipt.get("notSelected") or not isinstance(members, dict):
        return False
    for name in names:
        member = members.get(name)
        if not isinstance(member, dict) or member.get("status") != 0 or member.get("outcome") != "passed":
            return False
        if not valid_counts(root, name, config["lanes"][name],
                            {**receipt, "tests": count_history.member_tests(member)}, head, group=lane):
            return False
    return True


# How long after a round ran a lane the next round may use that pass. It bounds what no receipt records, such as a
# service the lane reads, and is far under the two weeks Git keeps the tested commit once no branch holds it.
ROUND_LIMIT = 24 * 60 * 60


def conditions(environment):
    """A digest of what a round's lanes run on and in, beyond their own declared inputs: this Mac, its macOS, the
    toolchain a plugin selects with the version it reads there, and every variable of the lanes' environment but the
    round's own name. None when any of it cannot be read, which matches nothing."""
    try:
        build = offload_host.output(["sw_vers", "-buildVersion"])
        location = plugins.selected_location()
        matches = plugins.dispatch_matches(location)
        if not build or any(value is None for match in matches for value in (match.get("expected") or {}).values()):
            return None
        return digest([offload_host.mac_name(), platform.machine(), platform.mac_ver()[0], build, platform.version(),
                       location, matches,
                       {name: value for name, value in environment.items() if name != resources.QUEUE_ROUND}])
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        return None


def commits(root, base, head):
    """A digest of the commits a round tests on base, each one's tree, author and message. A later round picks the same
    entries onto the same base as commits of other IDs, which differ only by when they were made. None when unreadable."""
    try: said = count_history.git(root, "log", "--reverse", "--format=%T%x00%an%x00%ae%x00%aI%x00%B%x00", f"{base}..{head}")
    except ValueError: return None  # a message that is no UTF-8
    return digest(said) if said else None


def account(root, name, base, head, entries, environment):
    """What identifies a round, for the next round to compare with its own: its base and commits, its entries and what
    its lanes run on. None when any of it is unknown, so that nothing is kept and nothing reused."""
    made, on = commits(root, base, head), conditions(environment)
    if not base or not made or not on: return None
    return {"version": 1, "round": name, "base": base, "commits": made, "conditions": on,
            "entries": [[entry["id"], entry["tip"]] for entry in entries]}


# What of a round's account must be the next round's too, and how the worker's log names one that differs.
SAME = {"version": "the record of them is another version's", "base": "main has moved", "entries": "the batch differs",
        "commits": "the commits tested differ", "conditions": "the Mac, its toolchain or the lanes' environment differs"}


def carried(earlier, now):
    """(the passes of the round just before that this one may use, by lane, why there are none or None): earlier is that
    round's account and passes, as kept only when it ended with a lane unmeasured and none failed, and now this one's
    account. Each lane is still verified before it is used (from_round)."""
    if not isinstance(earlier, dict) or not isinstance(earlier.get("lanes"), dict) or not earlier["lanes"]: return {}, None
    if now is None: return {}, "what this round tests or runs on could not be read"
    for key, why in SAME.items():
        if key not in earlier or earlier[key] != now[key]: return {}, why
    return {lane: source for lane, source in earlier["lanes"].items() if isinstance(source, dict)}, None


def lane_pass(root, lane, commit, directory, name, log):
    """The source by which a later round may use the pass that lane, just run whole on this Mac by the round called name,
    left in directory and in the store; or None. The two must be one receipt with proof of the lane's inputs, and no run
    nested in the lane may have needed a retry to pass."""
    with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        own, kept = lane_report.lane_receipt(directory), remote.passed(root, lane, commit)
        if not kept or kept.get("ranOn") != remote.HERE or not own.get("gateInputs") \
                or count_history.lane_receipt(kept) != own:
            return None
        _, superseded, problems, _, _ = lane_record.scan(Path(directory) / "results")
        if superseded or problems: return None
        return {"commit": commit, "receipt": digest(kept), "round": name, "log": str(log), "at": time.time()}
    return None


def from_round(root, config, lane, source, head, toolkit, environment, probing, on):
    """source, the pass of lane that an earlier round ran (lane_pass), once everything a local pass must prove holds
    for it at head, it is recent enough, its log is still there and this Mac with the lanes' environment is still as on,
    the round's conditions, says; else None, so the worker runs the lane. probing is the environment that qk run gives
    the lane's input command."""
    with contextlib.suppress(OSError, RuntimeError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
        if not 0 <= time.time() - source["at"] <= ROUND_LIMIT or not Path(source["log"]).is_file(): return None
        if not on or conditions(environment) != on: return None
        tree = count_history.git(root, "rev-parse", "--verify", f"{head}^{{tree}}")
        return verified(root, config, lane, [source], head, tree, toolkit, probing) if tree else None
    return None


def words(source):
    """What the queue says of a lane it did not run: whose pass it used."""
    commit = source["commit"][:12]
    return f"reused the pass of round {source['round']} at {commit}" if source.get("round") else \
        f"reused the passing local run at {commit}"
