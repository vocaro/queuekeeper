"""Public, read-only environment facts for the farm. The journal and placement survey belong to the parent Mac."""
from datetime import datetime

from . import offload_host, remote


FRESH = 60.0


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


def observed(host, inventory, now):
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
        item = offload_host.environment_registration(item, inventory["revision"], item["inUse"], item["uncertain"])
        provider, profile = item["provider"], item["profile"]
        if (provider, profile) in keys: raise ValueError("duplicate environment profile")
        keys.add((provider, profile))
        if provider != "tart": continue
        _, refusal = remote.environment_candidate({"environments": inventory, "environmentPlacement": placement},
                                                  "Mac", {"kind": "clean-vm", "profile": profile},
                                                  parent_id=parent)
        state = item["state"]
        if state == "ready" and refusal: state = "incompatible" if isinstance(refusal, remote.Unfit) else "blocked"
        if host.get("paused"): state, refusal = "paused", "The parent Mac is paused"
        profiles.append({**item, "state": state, "registrationState": item["state"],
                         "reason": str(refusal).removeprefix(f"Mac's clean-vm:{profile}: ") if refusal else None,
                         "parentId": parent, "next": "qk doctor --check-only" if item["uncertain"] else "qk farm vm list --json" if refusal else None})
    attempts, ids = [], set()
    raw_attempts = inventory.get("attempts")
    if not isinstance(raw_attempts, list): raise ValueError("missing attempt journal")
    for item in raw_attempts:
        if item.get("provider") != "tart": continue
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
                         **{key: item[key] for key in ("admission", "request") if offload_host.attempt_id(item.get(key))},
                         "parentId": parent, "job": job, "beganAt": began, "changedAt": changed,
                         "elapsedSeconds": max(0, (changed if item["state"] == "released" else at) - began)})
    count, used = placement.get("vmCount"), placement.get("vmInUse")
    capacity = {"limit": count, "used": used} if all(type(n) is int and n >= 0 for n in (count, used)) else None
    return age({"parentId": parent, "observedAt": at, "state": "observed", "profiles": profiles,
                "attempts": attempts, "capacity": capacity}, now)


def gate(hosts, found, repository, round_, peers=()):
    """Match a guest to a gate by its durable identity or unique recorded job, never by slot or display name."""
    matches, waiting = [], []
    same = [one for one in peers if one.get("role") != found.get("role") and
            (one.get("repository"), one.get("round"), one.get("lane")) == (repository, round_, found.get("lane"))]
    other_active = any(not one.get("waiting") for one in same)
    for host in hosts:
        inventory = host.get("environmentView") or {}
        for attempt in inventory.get("attempts", []):
            if attempt["state"] == "released": continue
            job = attempt.get("job") or {}
            by_job = (repository and round_ and found.get("lane") and
                      (repository, round_, found["lane"]) == (job.get("repository"), job.get("round"), job.get("lane")))
            identifier = found.get("environmentAttempt")
            if identifier == attempt["id"] or not identifier and by_job and not (found.get("waiting") and other_active):
                matches.append({"host": host.get("role"), "attempt": attempt["id"], "profile": attempt["profile"],
                                "state": attempt["state"], "fresh": inventory.get("state") == "observed"})
        for waiter in host.get("waiters") or []:
            environment = waiter.get("environment") or {}
            if environment.get("provider") != "tart": continue
            job = waiter.get("environmentJob") or offload_host.environment_job(waiter.get("origin"), waiter.get("lane"))
            if repository and round_ and found.get("lane") and job == {"repository": repository, "round": round_, "lane": found["lane"]}:
                waiting.append({"profile": environment["profile"], "state": "waiting", "reason": waiter.get("reason")})
    if len(matches) == 1 and (found.get("environmentAttempt") or not other_active): return matches[0]
    if len(waiting) == 1 and not matches: return waiting[0]
    requirement = found.get("environment") or {}
    if not matches and found.get("waiting") and isinstance(requirement, dict) and requirement.get("kind") == "clean-vm":
        try: _, profile = offload_host.environment_key("tart", requirement.get("profile"))
        except ValueError: return None
        return {"profile": profile, "state": "waiting", "reason": found["waiting"]}
    if matches or found.get("environmentAttempt"):
        return {"state": "unknown", "reason": "VM placement cannot be identified"}
    return None
