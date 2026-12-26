"""Persistent public admission names. Lock nonces remain internal; older dashboard links still resolve.

Allocate names under one file lock so concurrent dashboard requests and servers cannot reuse a public name.
A request keeps its first name when its observations or metadata change, and when it starts running.
"""
import fcntl
import json
import os
import secrets

from queuekeeper_sections import registry


def path():
    return registry.path().with_name("dashboard-admission-ids.json")


def slug(found):
    """A holder's or waiter's short name, as the macs view gives it (views.macs: slug)."""
    return found.get("slug") or "work"


def names_for(reading):
    requests = []
    active = set()
    for host in (reading or {}).get("hosts", []):
        for found in [*(host.get("holders") or []), *(host.get("waiters") or [])]:
            identities = list(dict.fromkeys(value for value in (found.get("request"), found.get("identity"))
                                            if isinstance(value, str) and value))
            if identities:
                requests.append((identities, found))
                active.update(identities)
    if not requests: return {}
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try: stored = json.loads(target.read_text())
        except FileNotFoundError: stored = {}
        if not isinstance(stored, dict): raise ValueError("the dashboard admission names are not an object")
        names = {key: value for key, value in stored.items() if isinstance(key, str) and isinstance(value, str)}
        used, changed = set(names.values()), False
        for identities, found in requests:
            existing = next((names[identity] for identity in identities if identity in names), None)
            if existing:
                for identity in identities:
                    if identity not in names:
                        names[identity], changed = existing, True
                continue
            description = slug(found)
            candidate = None
            for digits in (4, 6, 8):
                for _ in range(100):
                    proposed = f"qk{secrets.randbelow(10 ** digits):0{digits}d}-{description}"
                    if proposed not in used:
                        candidate = proposed
                        break
                if candidate: break
            if candidate is None: raise RuntimeError("could not allocate an admission name")
            for identity in identities: names[identity] = candidate
            used.add(candidate)
            changed = True
        if changed:
            staged = target.with_suffix(f".{os.getpid()}.tmp")
            staged.write_text(json.dumps(names, indent=2) + "\n")
            os.replace(staged, target)
        return {identity: names[identity] for identity in active}
