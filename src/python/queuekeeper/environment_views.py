"""Public, read-only environment facts for the farm. The journal and placement survey belong to the parent Mac."""
from datetime import datetime
import time

from . import offload_host, providers, remote


FRESH = 60.0
# Seconds after a run is sent to its Mac during which no reading of that Mac need show it yet.
SENDING = 60.0


def waiter_fields(waiter):
    """Validate the optional request fields that a receiver records beside its admission waiter."""
    environment = waiter.get("environment")
    try: provider, profile = offload_host.environment_key(environment["provider"], environment["profile"])
    except (KeyError, TypeError, ValueError): return {}
    return {"environment": {"provider": provider, "profile": profile},
            "environmentJob": offload_host.environment_job(waiter.get("origin"), waiter.get("lane"))}


def received(host, now, previous=None):
    """Validate the receiver's public survey and retain known guests if contact or protocol is lost."""
    inventory = host.get("environmentInventory")
    if inventory is None and previous is None: return None
    failed = {"state": "unknown", "reason": "No compatible environment inventory was received", "next": "qk farm vm list --json"}
    if isinstance(inventory, dict) and not inventory.get("error"):
        try: return observed(host, inventory, now)
        except (TypeError, ValueError, KeyError, AttributeError): pass
    if previous and previous.get("parentId") and (host.get("role") == "here" or host.get("id") == previous["parentId"]):
        return age(previous, now, lost=True, paused=host.get("paused"))
    return failed


def age(inventory, now, *, lost=False, paused=False):
    """Age a kept reading without making a new observation or claiming a release."""
    at = inventory.get("observedAt")
    if inventory.get("state") == "unknown": return inventory
    stale = lost or type(at) not in (int, float) or not -5 <= now - at <= FRESH or inventory.get("state") == "stale"
    if stale:
        return {**inventory, "state": "stale", "reason": "Last known inventory; current guest usage is unknown", "next": "qk farm vm list --json",
                "profiles": [{**item, "state": "stale", "reason": "Observe the parent Mac again", "next": "qk farm vm list --json"}
                             for item in inventory.get("profiles", [])]}
    if paused:
        return {**inventory, "profiles": [{**item, "state": "paused", "reason": "The parent Mac is paused"}
                                          for item in inventory.get("profiles", [])]}
    return inventory


def keychain(record):
    """The System keychain policy of a contract or attempt, as a requirement names it."""
    policy = record.get("systemKeychain")
    return {"systemKeychain": policy} if policy == offload_host.SYSTEM_KEYCHAIN_POLICY else {}


def observed(host, inventory, now):
    from . import isolation
    parent = inventory["parentId"]
    if (not isinstance(parent, str) or not offload_host.environment_label(parent)
            or host.get("id") and host["id"] != parent or inventory["version"] != offload_host.ENVIRONMENT_VERSION
            or type(inventory["revision"]) is not int or type(inventory["observedAt"]) not in (float, int)):
        raise ValueError("invalid environment inventory")
    at = inventory["observedAt"]
    placement = inventory.get("placement") or {}
    if not isinstance(placement, dict): raise ValueError("invalid environment budget")
    if placement.get("error"): placement = {**placement, "error": "environment resource budget unavailable"}
    profiles = []
    keys = set()
    for item in inventory["registrations"]:
        probe = item.get("probe")
        item = offload_host.environment_registration(item, inventory["revision"], item["inUse"], item["uncertain"])
        provider, profile = item["provider"], item["profile"]
        if (provider, profile) in keys: raise ValueError("duplicate environment profile")
        keys.add((provider, profile))
        if probe in ("verified", "failed", "stale"): item["probe"] = probe
        # What a lane made for this very profile asks for, so that only the Mac or its record can refuse it.
        own = isolation.requirement("isolation", {"kind": "clean-vm", "profile": profile,
                                                  "mode": offload_host.environment_mode(item["contract"]), **keychain(item["contract"])})
        _, refusal = remote.environment_candidate({"environments": inventory, "environmentPlacement": placement},
                                                  "Mac", own._asdict(), parent_id=parent)
        state = item["state"]
        if state == "ready" and refusal: state = "incompatible" if isinstance(refusal, remote.Unfit) else "blocked"
        if host.get("paused"): state, refusal = "paused", "The parent Mac is paused"
        profiles.append({**item, "state": state, "registrationState": item["state"],
                         "reason": str(refusal).removeprefix(f"Mac's {own}: ") if refusal else None,
                         "parentId": parent, "next": "qk doctor --check-only" if item["uncertain"] else "qk farm vm list --json" if refusal else None})
    attempts, ids = [], set()
    raw_attempts = inventory.get("attempts")
    if not isinstance(raw_attempts, list): raise ValueError("missing attempt journal")
    for item in raw_attempts:
        identifier = item["id"]
        if not offload_host.attempt_id(identifier) or identifier in ids or item["state"] not in offload_host.ATTEMPT_STATES:
            raise ValueError("invalid environment attempt")
        ids.add(identifier)
        offload_host.environment_key(item["provider"], item["profile"])
        began = datetime.fromisoformat(item["beganAt"]).timestamp()
        changed = datetime.fromisoformat(item["changedAt"]).timestamp()
        if type(item["profileRevision"]) is not int or not isinstance(item["slots"], list) or any(
                type(slot) is not int or slot < 0 for slot in item["slots"]): raise ValueError("invalid attempt charge")
        job = {key: value for key, value in (item.get("job") or {}).items()
               if key in ("repository", "round", "lane") and offload_host.environment_label(value)}
        attempts.append({**{key: item[key] for key in ("id", "profile", "profileRevision", "state", "slots")},
                            **{key: item[key] for key in ("admission", "request", "dispatch") if offload_host.attempt_id(item.get(key))},
                            **({"mode": offload_host.FRESH_MODE} if item.get("mode") == offload_host.FRESH_MODE else {}),
                            **keychain(item),
                            "parentId": parent, "job": job, "beganAt": began, "changedAt": changed,
                            "elapsedSeconds": max(0, (changed if item["state"] == "released" else at) - began)})
    # The dispatches in the parent's admission queue, which no attempt records yet, and whether the parent is checking
    # the original for one of them now (resources.Admission).
    requests = [{"dispatch": waiter["environmentDispatch"], "checking": waiter.get("checking") is True}
                for waiter in host.get("waiters") or [] if offload_host.attempt_id(waiter.get("environmentDispatch"))]
    count, used = placement.get("vmCount"), placement.get("vmInUse")
    capacity = {"limit": count, "used": used} if all(type(n) is int and n >= 0 for n in (count, used)) else None
    return age({"parentId": parent, "observedAt": at, "state": "observed", "profiles": profiles,
                "attempts": attempts, "requests": requests, "capacity": capacity}, now)


def requirement(value):
    from . import isolation
    try: return isolation.addition(value) if isinstance(value, str) else isolation.requirement("gate", value)
    except (ValueError, TypeError): return None


def diagnostic(request, selector):
    if not offload_host.environment_label(selector): return "qk doctor --check-only"
    from . import environment_doctor
    provider = providers.BY_KIND[request.kind]
    return environment_doctor.command(selector, provider, request.profile, "check-only")


def selector(host):
    if host.get("role") == "here": return "here"
    name = host.get("mac") or host.get("name")
    return name if offload_host.environment_label(name) else None


def gate(hosts, found, repository, round_, peers=()):
    """Never substitute an older lease of the same job for an explicitly identified dispatch. Until its Mac records an
    attempt, a dispatch is sent, then waiting or checking there, as that Mac's admission queue says; one that a fresh
    reading does not show within SENDING seconds of being sent is unknown."""
    request = requirement(found.get("environment"))
    identifier, dispatch = found.get("environmentAttempt"), found.get("environmentDispatch")
    exact = identifier or dispatch
    # An environment that names no known kind is looked for among the VM waiters.
    provider = providers.BY_KIND[request.kind if request else "clean-vm"]
    matches, waiting, profiles = [], [], []
    same = [one for one in peers if one.get("role") != found.get("role") and
            (one.get("repository"), one.get("round"), one.get("lane")) == (repository, round_, found.get("lane"))]
    other_active = any(not one.get("waiting") for one in same)
    for host in hosts:
        inventory = host.get("environmentView") or {}
        fresh = inventory.get("state") == "observed"
        if request and fresh:
            profiles.extend((host, profile) for profile in inventory.get("profiles", [])
                            if profile["profile"] == request.profile and request.matches(profile.get("contract")))
        for attempt in inventory.get("attempts", []):
            if attempt["state"] == "released": continue
            if identifier and identifier != attempt["id"] or dispatch and dispatch != attempt.get("dispatch"): continue
            if found.get("environmentParent") and found["environmentParent"] != attempt["parentId"]: continue
            if request and (request.profile != attempt["profile"] or request.mode != attempt.get("mode", offload_host.STRICT_MODE) or
                            request.system_keychain != attempt.get("systemKeychain")): continue
            if not exact:
                job = attempt.get("job") or {}
                if not repository or not round_ or not found.get("lane") or job != {
                        "repository": repository, "round": round_, "lane": found["lane"]}: continue
                if found.get("waiting") and other_active: continue
            matches.append((host, attempt, fresh))
        for waiter in host.get("waiters") or []:
            environment = waiter.get("environment") or {}
            if environment.get("provider") != provider: continue
            job = waiter.get("environmentJob") or offload_host.environment_job(waiter.get("origin"), waiter.get("lane"))
            if repository and round_ and found.get("lane") and job == {"repository": repository, "round": round_, "lane": found["lane"]}:
                waiting.append((environment["profile"], inventory.get("capacity") if fresh else None))
    if len(matches) == 1 and (exact or not other_active):
        host, attempt, fresh = matches[0]
        request = request or requirement({"kind": "clean-vm", "profile": attempt["profile"],
                                          "mode": attempt.get("mode", offload_host.STRICT_MODE), **keychain(attempt)})
        state = attempt["state"]
        return {**request._asdict(), "host": host.get("role"), "attempt": attempt["id"], "state": state,
                "physicalHost": selector(host) or attempt["parentId"], "fresh": fresh,
                **{key: attempt[key] for key in ("parentId", "profileRevision", "elapsedSeconds") if key in attempt},
                **({"next": diagnostic(request, selector(host))} if not fresh or state == "quarantined" else {})}
    parent = found.get("environmentParent")
    if parent and request and dispatch and not matches and not identifier:
        # The run was sent to a known Mac, whose journal has no attempt of it before its admission is done.
        named = {**request._asdict(), "dispatch": dispatch, "parentId": parent, "physicalHost": found.get("environmentHost") or parent}
        queued = next((one for host in hosts for one in (host.get("environmentView") or {}).get("requests") or []
                       if host["environmentView"].get("state") == "observed" and host["environmentView"]["parentId"] == parent
                       and one["dispatch"] == dispatch), None)
        if queued: return {**named, "state": "checking"} if queued["checking"] else \
            {**named, "state": "waiting", "reason": "Awaiting admission"}
        since = found.get("environmentSince")
        if type(since) in (int, float) and 0 <= time.time() - since < SENDING: return {**named, "state": "sent"}
    if matches or identifier or parent:
        result = {**(request._asdict() if request else {}), "state": "unknown", "reason": "Placement unknown",
                  "next": "qk doctor --check-only"}
        if dispatch: result["dispatch"] = dispatch
        if parent:
            result.update(parentId=parent, physicalHost=found.get("environmentHost") or parent,
                          reason="Awaiting attempt observation")
        return result
    if not exact and len(waiting) == 1:
        profile, capacity = waiting[0]
        if not request or request.profile == profile:
            reason = "Awaiting admission"
            if capacity and capacity["used"] >= capacity["limit"]:
                reason = "The physical Mac's VM limit is full"
            return {**(request._asdict() if request else {"kind": "clean-vm", "profile": profile}),
                    "state": "waiting", "reason": reason}
    if not request: return None
    result = {**request._asdict(), "state": "waiting"}
    if dispatch: result["dispatch"] = dispatch
    if profiles and all(item["state"] == "full" for _, item in profiles):
        result["reason"] = "All slots in use"
    elif profiles and all(item.get("probe") == "failed" for _, item in profiles):
        result.update(reason="Probe failed", next=diagnostic(request, selector(profiles[0][0])))
    elif profiles and all(item["state"] != "ready" for _, item in profiles):
        item = profiles[0][1]
        result.update(reason=item.get("reason") or item["state"], next=diagnostic(request, selector(profiles[0][0])))
    elif not profiles and hosts and all((host.get("environmentView") or {}).get("state") == "observed" for host in hosts):
        result.update(reason="No matching profile", next="qk doctor --check-only")
    elif not profiles and not waiting and not found.get("waiting"):
        result.update(state="unknown", reason="Placement unknown", next="qk doctor --check-only")
    elif not result.get("reason"):
        result["reason"] = "Awaiting admission"
    return result


def receipt(record, lane, status):
    """The public part of one queue attempt. A zero from the workload alone proves nothing."""
    from . import isolation_receipts
    request = requirement(record.get("requested"))
    if not request: return None
    result = {**request._asdict(), "lane": lane, "state": "unconfirmed", "outcome": "no-verdict"}
    for key in ("attempt", "dispatch"):
        if offload_host.attempt_id(record.get(key)): result[key] = record[key]
    for key in ("physicalHost", "parentId"):
        if offload_host.environment_label(record.get(key)): result[key] = record[key]
    if request.mode == offload_host.FRESH_MODE and offload_host.provisioning_id(record.get("provisioningId")):
        result.update(provisioningId=record["provisioningId"], unknownGuestFacts=list(offload_host.UNKNOWN_FRESH_FACTS))
    if isinstance(record.get("vmPolicy"), dict):
        from . import isolation
        try: result["vmPolicy"] = isolation.vm_policy({"vmPolicy": {k: v for k, v in record["vmPolicy"].items() if v is not None}})
        except ValueError: pass
    revision = record.get("profileRevision")
    if type(revision) is int and revision > 0: result["profileRevision"] = revision
    if record.get("state") == "released" and record.get("cleanup") == "confirmed":
        result["state"] = "released"
        head = (record.get("workload") or {}).get("project")
        if head and isolation_receipts.verified(record, lane, request, head) and status == record.get("exitStatus"):
            result["outcome"] = record["outcome"]
    elif status == 75: result["state"] = "busy"
    elif record.get("exitStatus") == 78: result["state"] = "unavailable"
    elif record.get("state") == "blocked":
        result["state"] = "blocked"
        if offload_host.attempt_id(record.get("blockedBy")): result["dispatch"] = record["blockedBy"]
        if offload_host.environment_label(record.get("blockedPhysicalHost")): result["physicalHost"] = record["blockedPhysicalHost"]
    elif record.get("state") == "not-started": result["state"] = "not-started"
    if result["outcome"] == "no-verdict" and result["state"] not in ("busy", "not-started"):
        result["next"] = diagnostic(request, record.get("blockedHostSelector") or record.get("hostSelector"))
    if record.get("stage") in ("collection", "setup", "delivery", "execution", "cleanup", "receipt", "test-count", "receiver", "project-vm-limit"):
        result["stage"] = record["stage"]
    durations = record.get("phaseSeconds") or {}
    phases = {}
    for phase, keys in (("setup", ("reserved", "preparing", "ready")), ("tests", ("running",)),
                        ("collection", ("collecting",)), ("disposal", ("disposing",))):
        values = [durations[key] for key in keys if key in durations and type(durations[key]) in (int, float)
                  and 0 <= durations[key] < float("inf")]
        if values: phases[phase] = sum(values)
    if phases: result["phaseSeconds"] = phases
    return result


def history(entry):
    """Keep retry order, adding a final gate receipt only when its dispatch wasn't already recorded."""
    import os
    rows, seen = [], set()
    def add(record, lane, status):
        if not isinstance(record, dict) or not lane: return
        if offload_host.attempt_id(record.get("dispatch")) and record["dispatch"] in seen: return
        if row := receipt(record, lane, status):
            if offload_host.attempt_id(record.get("dispatch")): seen.add(record["dispatch"])
            if isinstance(record.get("log"), str): row["log"] = os.path.basename(record["log"])
            rows.append(row)
    for record in entry.get("environmentAttempts") or []:
        if isinstance(record, dict): add(record, record.get("lane"), record.get("status"))
    for lane, execution in (entry.get("gateExecution") or {}).items():
        if isinstance(execution, dict): add(execution.get("isolation"), lane, 0)
    return rows
