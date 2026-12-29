"""Read-only isolation diagnosis and explicit host-owned probe and recovery commands."""
import argparse
from copy import deepcopy
import json
import re
import shlex
import subprocess
import sys
import time

from . import config as configuration, environment_attempts, farm, isolation, offload_host as host, processes, providers, remote, resources

PROBE_TIMEOUT = 60
TART_SCOPED_PROBE_TIMEOUT = 300
ADMISSION_TIMEOUT = 60
RECOVER_TIMEOUT = 300  # As long as a run gives its own teardown.


def command(mac, provider, profile, action):
    return shlex.join(["qk", "doctor", "--isolation", "--host", mac, "--provider", provider,
                       "--profile", profile, f"--{action}"])


def next_for(mac, provider, profile, registration, details):
    if (registration.get("repairPending") or details.get("untrackedLeases") or
            any(attempt["ownerState"] != "active" for attempt in details.get("attempts", []))):
        return command(mac, provider, profile, "repair")
    if registration["state"] == "pending":
        return shlex.join(["qk", "farm", "vm", "setup", profile, "--host", mac, "--plan"])
    if registration["paused"]:
        return shlex.join(["qk", "farm", "vm", "resume", profile, "--host", mac])
    return command(mac, provider, profile, "probe")


def inspect_lanes(config, policy=None, *, root=None):
    """The same physical placement as execution, with diagnostic (non-recording) capacity readings."""
    lanes = dict(config.get("lanes", {}))
    for name, request in (policy or {}).items():
        if name not in lanes: continue
        own = isolation.requirement(name, lanes[name]["isolation"]) if "isolation" in lanes[name] else None
        lanes[name] = {**lanes[name], "isolation": isolation.resolve(name, own, request)._asdict()}
    required = set(configuration.gate_lanes(config))
    pending = list(required)
    while pending:
        for name in lanes.get(pending.pop(), {}).get("parallel", []):
            if name not in required:
                required.add(name)
                pending.append(name)
    found = []
    vm = isolation.vm_policy(config)
    project_usage = None
    if root is not None and vm["maxConcurrent"] is not None:
        from . import isolation_receipts
        try: project_usage = isolation_receipts.project_usage(root)
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError): pass
    for name, lane in sorted(lanes.items()):
        if "isolation" not in lane: continue
        request = isolation.requirement(name, lane["isolation"])
        provider = providers.BY_KIND[request.kind]
        placement = remote.isolated_placement(lanes, name, diagnostic=True, vm_placement=vm["placement"])
        error = placement.status == remote.MISCONFIGURED and name in required
        row = {"lane": name, "provider": provider, "profile": request.profile, "mode": request.mode, "required": name in required,
               **({"systemKeychain": request.system_keychain} if request.system_keychain else {}),
               "state": "eligible" if placement.ready else "waiting" if placement.waiting else "unavailable",
               "severity": "error" if error else "warning" if name in required and not placement.ready and
               any(mac["state"] == "unknown" for mac in placement.observations) else "info",
               "reason": placement.words(), "hosts": placement.observations,
               "execution": "placement does not establish availability of an isolation executor"}
        if provider == "tart":
            row["vmPolicy"] = vm
            if vm["maxConcurrent"] is not None and root is not None:
                row["projectVmPending"] = project_usage
                if project_usage is None or project_usage >= vm["maxConcurrent"]:
                    if row["state"] == "eligible":
                        row.update(state="waiting", severity="info",
                                   reason="Project VM dispatch capacity is unknown" if project_usage is None else
                                   f"Project VM limit {vm['maxConcurrent']} has {project_usage} pending dispatches; "
                                   "confirm cleanup on their original parents")
        for mac in row["hosts"]:
            details = mac.get("details") or {}
            registration = mac.get("registration")
            probe = details.get("probe")
            if registration:
                mac["profileRevision"] = registration["revision"]
                mac["baselineIdentity"] = details.get("baselineIdentity")
                mac["observationTime"] = probe["at"] if probe else registration["verifiedAt"]
                mac["toolVersion"] = probe.get("toolVersion") if probe else None
                mac["verification"] = probe["state"] if probe else "unknown"
                attempts = details.get("attempts", [])
                unresolved = any(a["ownerState"] != "active" for a in attempts) or details.get("untrackedLeases", 0)
                mac["severity"] = "warning" if unresolved or mac["state"] == "unavailable" or (
                    probe and probe["state"] == "failed") else "info"
                mac["nextCommand"] = next_for(mac["host"], provider, request.profile, registration, details)
            else:
                mac["severity"] = "info"
                mac["nextCommand"] = shlex.join(["qk", "farm", "vm", "list", "--host", mac["host"]])
            if mac["severity"] == "warning" and row["severity"] == "info" and name in required:
                row["severity"] = "warning"
        found.append(row)
    return found


def attempt_findings(rows):
    """Queue doctor and project doctor use the same profile, parent and recovery command."""
    found = []
    seen = set()
    for row in rows:
        if not row["required"]: continue
        for mac in row["hosts"]:
            for attempt in (mac.get("details") or {}).get("attempts", []):
                if attempt["ownerState"] == "active" or attempt["id"] in seen: continue
                seen.add(attempt["id"])
                found.append({"signal": "environment attempt", "diagnosis": f"{row['lane']}: {mac['host']} "
                              f"attempt {attempt['id']} ({row['profile']}) is {attempt['state']}; "
                              f"supervisor is {attempt['ownerState']}", "remedy": mac["nextCommand"],
                              "attempt": attempt["id"], "lane": row["lane"], "mac": mac["host"]})
        if row["severity"] == "error":
            found.append({"signal": "environment placement", "diagnosis": f"{row['lane']}: {row['reason']}",
                          "remedy": "; ".join(mac["nextCommand"] for mac in row["hosts"]) or "qk doctor --check-only",
                          "lane": row["lane"]})
    return found


class ProbeRefusal(ValueError):
    """Stable, public reason codes from trusted providers. Exception text may contain secrets."""
    def __init__(self, code):
        self.code = code if code in host.ENVIRONMENT_PROBE_REASONS and code != "verified" else "probe-failed"
        super().__init__(host.ENVIRONMENT_PROBE_REASONS[self.code])


def probe_facts(record, measured, *, picker=False):
    """A provider measures these facts inside the disposable resource using synthetic data."""
    if not isinstance(measured, dict) or measured.get("contract") != record["contract"] or \
            measured.get("identity") != record["identity"] or measured.get("runnerIdentity") != record["marker"] or \
            not host.environment_label(measured.get("toolVersion")):
        raise ProbeRefusal("capability-mismatch")
    facts = ("standardUser", "noHostShares", "networkEnforced")
    if host.environment_mode(record["contract"]) == host.FRESH_MODE:
        if (measured.get("mode") != host.FRESH_MODE or measured.get("provisioningId") != record.get("provisioningId")
                or measured.get("unknownGuestFacts") != list(host.UNKNOWN_FRESH_FACTS)):
            raise ProbeRefusal("capability-mismatch")
    else:
        facts += ("privacyVerified",)
    for fact in facts + (
            ("desktopVerified", "pickerVerified" if picker else "captureVerified") if record["contract"]["gui"] else ()):
        if measured.get(fact) is not True: raise ProbeRefusal("capability-mismatch")
    return measured["toolVersion"]


def record_probe(registry, item, code, tool=None):
    host.BaselineJournal(registry).record_probe(item, code, tool)


def probe(registry, item, *, timeout=PROBE_TIMEOUT, admission_timeout=ADMISSION_TIMEOUT):
    """Take ordinary physical admission and journal a disposable attempt. A probe never gives a lane verdict."""
    host.environment_operator()
    if registry.adapter is None or not callable(getattr(registry.adapter, "probe", None)):
        raise ValueError("environment probe provider unavailable; complete explicit provider setup first")
    if item["paused"] or not item["verifiedAt"]:
        raise ValueError("registration is paused or pending; complete explicit verification before probing")
    print("The probe creates and retires one disposable VM clone.", file=sys.stderr, flush=True)
    claim = resources.EnvironmentClaim(registry, item, parent_id=registry.parent, guest_gui=item["contract"]["gui"])
    code, tool = "probe-failed", None
    try:
        with resources.Admission("isolation doctor probe", environment=claim, timeout=admission_timeout):
            attempt = claim.attempt
            try:
                attempt.prepare(timeout)
                # A separately qualified pre-consent fixture must never probe screen recording.
                picker = item.get("baseline", {}).get("desktopProtocol") == "desktop-v1-picker"
                tool = probe_facts(attempt.record, attempt.call("probe", timeout), picker=picker)
                code = "verified"
            except ProbeRefusal as refused: code = refused.code
            except Exception: code = "probe-failed"  # provider exceptions may hold private data
            finally:
                try:
                    if attempt.record["owner"] is None:
                        attempt.record = environment_attempts.recover(registry, attempt.record["id"], timeout=timeout)
                    else: attempt.dispose(timeout, abandoned=True)
                    claim.confirm_end()
                except (ValueError, OSError, processes.Unconfirmed):
                    code = "teardown-unconfirmed"
                    raise
    except (ValueError, OSError, processes.Unconfirmed):
        if claim.attempt is None: raise ValueError("probe could not reserve the environment; check admission and baseline") from None
        code = "teardown-unconfirmed"
    if claim.attempt is None: raise ValueError("probe did not receive admission")
    record_probe(registry, item, code, tool)
    return code == "verified", host.ENVIRONMENT_PROBE_REASONS[code], claim.attempt.record["id"]


def repair_baseline(registry, item, *, timeout):
    """Stage an authorized replacement under a durable registration fence, then activate by comparison.

    The host provider owns recipe authorization, and stages idempotently by nonce. It must validate
    a disposable copy within the deadline, fence any previous staging operation, and never alter the
    original baseline. Returning from staging without that proof leaves the registration fenced.
    """
    host.environment_operator()
    adapter = registry.adapter
    if item["ownership"] != "managed":
        return False, "imported baseline needs operator attention; it cannot be rebuilt by doctor", []
    if not callable(getattr(adapter, "replacement_recipe", None)) or not callable(getattr(adapter, "stage_replacement", None)):
        return False, "baseline needs an authorized pinned replacement recipe and provider setup", []
    try: recipe = adapter.replacement_recipe(deepcopy(item))
    except Exception: return False, "the provider could not confirm an authorized pinned recipe", []
    if not isinstance(recipe, str) or not re.fullmatch("[0-9a-f]{64}", recipe):
        return False, "no authorized pinned replacement recipe on this Mac", []
    key = (item["provider"], item["profile"])
    budget = host.environment_limits()
    cost = budget["profiles"].get(":".join(key)) if budget else None
    if cost is None: return False, "no physical resource budget for a replacement", []
    owner = host.environment_supervisor()
    journal = host.BaselineJournal(registry)
    refused = None
    with resources.Admission("isolation doctor baseline repair", width=cost["slots"], timeout=ADMISSION_TIMEOUT):
        try: fence = journal.reserve_replacement(key, item["revision"], recipe=recipe, cost=cost, owner=owner)
        # No provider work has started. Raised inside the admission, a refusal would keep its slots (#649).
        except Exception as error: refused = error
        else:
            try:
                started = time.monotonic()
                replacement = adapter.stage_replacement(deepcopy(item), recipe=recipe, nonce=fence["nonce"], timeout=timeout)
                if time.monotonic() - started > timeout or not isinstance(replacement, dict) or \
                        replacement.get("verified") is not True or replacement.get("contract") != item["contract"] or \
                        not host.environment_label(replacement.get("source")) or replacement["source"] == item["source"] or \
                        not isinstance(replacement.get("id"), str) or not replacement["id"] or replacement["id"] == item["baselineId"]:
                    raise ValueError("replacement verification is incomplete")
                journal.activate_replacement(key, item["revision"], fence, source=replacement["source"],
                                             identity=replacement["id"])
            except Exception:
                # Preserve the intent and nonce on failure. A later repair may reattach only after the
                # provider fences the original staging operation. Do not delete any baseline here.
                journal.release_replacement(key, fence)
                return False, "replacement remains quarantined; retry the same authorized repair or seek operator intervention", []
    if refused is not None: raise refused
    return True, "verified replacement activated; previous baseline retained", []


def recover_dead(registry, identifier, *, timeout=RECOVER_TIMEOUT):
    """Retire one attempt whose supervisor is proved gone, as a waiting isolated run does by itself. It touches no
    baseline, and refuses an attempt that has no supervisor on record, since its own run may still be retiring it."""
    attempt = registry.attempt(identifier)
    if attempt is None: raise ValueError("no such environment attempt")
    if attempt["state"] == "released": return attempt
    if attempt["owner"] is None: raise ValueError("the attempt was given up without confirmed disposal; repair it explicitly")
    if registry.adapter is None:
        from .isolated_execution import provider_for
        registry.adapter = provider_for(attempt["provider"])
    return environment_attempts.recover(registry, identifier, timeout=timeout)


def recover_waiting(hosts, tried, *, tell):
    """Free the Macs that an isolated run waits for, by ssh name with None for this Mac, from VM attempts whose
    supervisor was killed: nothing else ends them, and each holds its Mac's VM limit and slots. `tried` keeps the
    attempts already handled, each once for a wait. Returns whether any was retired. A Mac that cannot be read is left
    to the next survey, and a failed recovery is told with the command for its owner."""
    freed = False
    for parent in [mac for mac in (*farm.read(), farm.environment_parent("here")) if mac["ssh"] in hosts]:
        try:
            reading = (remote.capacity_there(parent["ssh"], diagnostic=True) if parent["ssh"]
                       else host.environment_diagnostics())
        except (OSError, ValueError, remote.Unavailable, subprocess.SubprocessError): continue
        for item in reading.get("environmentDoctor") or []:
            for attempt in item["attempts"]:
                identifier = attempt["id"]
                if attempt["ownerState"] != "abandoned" or attempt["ownerPid"] is None or identifier in tried: continue
                tried.add(identifier)
                try:
                    if parent["ssh"]:
                        ok = remote.toolkit_qk(parent["ssh"], [
                            "doctor", "--isolation", "--host", "here", "--provider", item["provider"], "--profile",
                            item["profile"], "--parent-id", parent["id"], "--report-host", parent["name"],
                            "--repair", "--attempt", identifier], timeout=RECOVER_TIMEOUT * 2) == 0
                    else:
                        ok = recover_dead(host.EnvironmentRegistry(parent["id"]), identifier)["state"] == "released"
                except (OSError, ValueError, processes.Unconfirmed, remote.Unavailable, subprocess.SubprocessError):
                    ok = False
                freed = freed or ok
                tell(f"retired VM attempt {identifier} on {parent['name']}, whose run was killed" if ok else
                     f"could not retire VM attempt {identifier} on {parent['name']}, whose run was killed; run "
                     f"`{command(parent['name'], item['provider'], item['profile'], 'repair')}`")
    return freed


def repair(registry, item, *, timeout=PROBE_TIMEOUT):
    """Recover only the selected registration's abandoned journaled attempts using their exact snapshots."""
    host.environment_operator()
    data = registry.read()
    current = registry.find(data, (item["provider"], item["profile"]))
    if not current or current["revision"] != item["revision"]: raise ValueError("registration changed; check it again")
    attempts = [a for a in data.get("attempts", {}).values() if a["state"] != "released" and
                (a["provider"], a["profile"]) == (item["provider"], item["profile"])]
    if len(attempts) != len(current["leases"]):
        raise ValueError("registration has untracked reservations; operator must confirm their ownership")
    for attempt in attempts:
        if attempt["owner"] is not None and host.supervisor_alive(attempt["owner"]) is not False:
            raise ValueError(f"attempt {attempt['id']} supervisor is still live or cannot be confirmed gone")
    recovered = []
    for attempt in attempts:
        if registry.adapter is None and attempt["state"] != "reserved":
            raise ValueError(f"attempt {attempt['id']} needs its provider to confirm disposal; complete explicit setup")
        try: environment_attempts.recover(registry, attempt["id"], timeout=timeout)
        except processes.Unconfirmed:
            raise ValueError(f"attempt {attempt['id']} remains quarantined; operator must confirm exact ownership and disposal") from None
        recovered.append(attempt["id"])
    if registry.adapter is None:
        return bool(recovered), ("unused abandoned reservations released; complete explicit provider setup" if recovered else
                                "environment provider unavailable; complete explicit setup"), recovered
    current = registry.find(registry.read(), (item["provider"], item["profile"]))
    if not current or current["revision"] != item["revision"]:
        raise ValueError("registration generation changed during recovery; check it again")
    if current.get("doctorReplacement"):
        return repair_baseline(registry, current, timeout=timeout)
    try: registry.inspect(current)
    except (OSError, ValueError):
        ok, reason, _ = repair_baseline(registry, current, timeout=timeout)
        return ok, reason, recovered
    return True, ("abandoned attempts retired; baseline identity confirmed" if recovered else
                  "no abandoned attempts; registered baseline identity confirmed"), recovered


def select(registry, profile, provider):
    found = [item for item in registry.read()["registrations"] if item["profile"] == profile and
             (provider is None or item["provider"] == provider)]
    if len(found) != 1: raise ValueError("select one registered profile; use --provider if the profile name is shared")
    return found[0]


def target(mac, profile, provider, action, *, registry=None, attempt=None):
    if action == "probe" and mac["state"] != farm.ACTIVE:
        raise ValueError("the parent Mac is paused; resume it explicitly before probing")
    if action != "check": host.environment_operator()
    registry = registry or host.EnvironmentRegistry(mac["id"])
    item = select(registry, profile, provider)
    if action != "check" and registry.adapter is None and item.get("baseline"):
        from .isolated_execution import provider_for
        registry.adapter = provider_for(item["provider"])
    result = {"host": mac["name"], "provider": item["provider"], "profile": profile, "profileRevision": item["revision"], "mode": host.environment_mode(item["contract"])}
    if item["contract"].get("systemKeychain"):
        result["systemKeychain"] = item["contract"]["systemKeychain"]
    if action == "probe":
        # A scoped Tart probe hashes the stopped image twice and compiles
        # its approved classification source in the guest. Use the normal
        # workload preparation window for that admitted operation.
        timeout = TART_SCOPED_PROBE_TIMEOUT if item["contract"].get("systemKeychain") else PROBE_TIMEOUT
        ok, reason, identifier = probe(registry, item, timeout=timeout)
        ids = [identifier]
    elif action == "repair" and attempt:
        found = registry.attempt(attempt)
        if not found or (found["provider"], found["profile"]) != (item["provider"], profile):
            raise ValueError("this profile has no such environment attempt")
        recover_dead(registry, attempt)
        ok, reason, ids = True, "abandoned attempt retired; baseline not checked", [attempt]
    elif action == "repair": ok, reason, ids = repair(registry, item)
    else: ok, reason, ids = True, "registration and journal read without changing them", []
    data = registry.read()
    current = registry.find(data, (item["provider"], profile))
    if current is None: raise ValueError("registration was removed during diagnosis; check the farm inventory")
    details = next(d for d in host.environment_doctor_inventory(data) if d["provider"] == item["provider"] and d["profile"] == profile)
    placement = host.environment_capacity().get("environmentPlacement", {})
    registration = host.environment_registration(current, data["revision"], len(current["leases"]),
                                                 sum(state == "uncertain" for state in current["leases"].values()))
    state = "complete" if ok else "refused"
    if action == "check":
        state = registration["state"]
        if refusal := host.environment_cost_refusal(placement, item["provider"], profile):
            state, reason = ("unavailable" if refusal[0] else "busy"), refusal[1]
        elif state == "pending": reason = "registration is pending explicit provider verification"
        elif details["probe"]: reason = details["probe"]["reason"]
    next_command = next_for(mac["name"], item["provider"], profile, registration, details)
    return {**result, **details, "state": state, "reason": reason, "registration": registration,
            "diskMarginGiB": placement.get("diskMarginGiB"), "observationTime": time.time(), "attemptIds": ids,
            "nextCommand": next_command}, int(not ok)


def main(argv):
    """Host operator path. Never load project code or let a project choose a provider adapter."""
    parser = argparse.ArgumentParser(prog="qk doctor --isolation")
    parser.add_argument("--isolation", action="store_true", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--provider", choices=("tart",))
    parser.add_argument("--parent-id", help=argparse.SUPPRESS)
    parser.add_argument("--report-host", help=argparse.SUPPRESS)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check-only", action="store_true")
    actions.add_argument("--probe", action="store_true")
    actions.add_argument("--repair", action="store_true")
    parser.add_argument("--attempt", metavar="ID", help="with --repair, retire only this attempt, whose supervisor "
                        "must be gone, and leave the baseline unchecked")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.attempt and not args.repair: parser.error("--attempt needs --repair")
    action = "probe" if args.probe else "repair" if args.repair else "check"
    status = 1
    try:
        if action != "check": host.environment_operator()
        mac = farm.environment_parent(args.host)
        if not mac.get("id") or args.parent_id and (mac["ssh"] or mac["id"] != args.parent_id):
            raise ValueError("cannot confirm the requested physical parent Mac")
        if args.report_host and (not args.parent_id or mac["ssh"]): raise ValueError("invalid remote doctor identity")
        if mac["ssh"]:
            if action == "probe" and mac["state"] != farm.ACTIVE: raise ValueError("the parent Mac is paused")
            if action == "probe": print("The remote probe uses a disposable VM.", file=sys.stderr, flush=True)
            return remote.toolkit_qk(mac["ssh"], ["doctor", "--isolation", "--host", "here", "--profile", args.profile,
                    "--parent-id", mac["id"], "--report-host", mac["name"], *(["--provider", args.provider] if args.provider else []),
                    f"--{'check-only' if action == 'check' else action}", *(["--attempt", args.attempt] if args.attempt else []), *(["--json"] if args.json else [])], timeout=1200 if action == "probe" else 600)
        found, status = target(dict(mac, name=args.report_host or mac["name"]), args.profile, args.provider, action,
                               attempt=args.attempt)
    except subprocess.TimeoutExpired:
        found = {"host": args.host, "profile": args.profile, "provider": args.provider, "state": "unknown",
                 "reason": "the remote operation did not answer; inspect the registration and attempt journal before retrying",
                 "nextCommand": shlex.join(["qk", "doctor", "--isolation", "--host", args.host, "--profile", args.profile, "--check-only"])}
    except (ValueError, OSError, TimeoutError, processes.Unconfirmed, remote.Unavailable) as error:
        found = {"host": args.report_host or args.host, "provider": args.provider, "profile": args.profile, "state": "refused", "reason": str(error),
                 "nextCommand": shlex.join(["qk", "farm", "list", "--environments"])}
    if args.json: print(json.dumps(found, indent=2))
    else:
        print(f"{found['host']} {found.get('provider') or 'environment'}:{found['profile']}: {found['state']} — {found['reason']}")
        if found.get("mode"): print(f"  verification mode: {found['mode']}")
        if found.get("systemKeychain"):
            print(f"  System keychain policy: {found['systemKeychain']}")
        if found.get("mode") == host.FRESH_MODE:
            print("  guest-wide observations unknown: " + ", ".join(host.UNKNOWN_FRESH_FACTS))
        if found.get("registration"):
            print(f"  registration: {found['registration']['state']} (revision {found['revision']})")
            print(f"  baseline identity: {found['baselineIdentity'] or 'unknown'}; disk margin: "
                  f"{found['diskMarginGiB'] if found['diskMarginGiB'] is not None else 'unknown'} GiB")
            print(f"  observed at: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(found['observationTime']))}")
        if found.get("probe"):
            observation = found["probe"]
            print(f"  probe: {observation['state']} — {observation['reason']}; tool {observation['toolVersion'] or 'unknown'}; "
                  f"at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(observation['at']))}")
        elif found.get("registration"): print("  probe: unknown; no observation for this generation")
        for attempt in found.get("attempts", []):
            print(f"  attempt {attempt['id']}: {attempt['state']}, owner {attempt['ownerState']} "
                  f"(PID {attempt['ownerPid'] or 'unknown'})")
        print(f"  next: {found['nextCommand']}")
    return status
