"""Synthetic public environment survey fixtures used by core and dashboard tests."""
import time

USES = ()


def vm_host(role="worker", parent="Worker-UUID", *, at=None, states=("running", "quarantined")):
    """A receiver's public VM survey with two reservations and a third request waiting for the same profile."""
    at = time.time() if at is None else at
    active = sum(state != "released" for state in states)
    contract = {"version": 1, "os": "macOS-27", "toolchain": "Xcode-27", "runnerProtocol": 1, "network": "none", "gui": True}
    profile = {"provider": "tart", "profile": "reader-ui", "revision": 3, "contract": contract, "ownership": "managed",
               "capacity": 2, "inUse": active, "uncertain": states.count("quarantined"), "paused": False, "verifiedAt": "2026-12-01T10:00:00Z"}
    attempts = [{"id": str(index + 1) * 32, "provider": "tart", "profile": "reader-ui", "profileRevision": 3,
                 "state": state, "slots": [index], "beganAt": "2026-12-01T10:00:00Z", "changedAt": "2026-12-01T10:01:00Z",
                 "admission": str(index + 3) * 32, "job": {"repository": "reader", "round": "r1", "lane": f"ui-{index}"},
                 "source": "/Users/private/vm", "address": "secret"} for index, state in enumerate(states)]
    placement = {"version": 1, "profiles": {"tart:reader-ui": {"slots": 1, "memoryGiB": 4, "diskGiB": 20}},
                 "vmCount": 2, "vmInUse": active, "memoryGiB": 16, "memoryInUseGiB": active * 4, "memoryPressure": 1,
                 "diskMarginGiB": 20, "diskReservedGiB": active * 20, "diskTotalGiB": 1000, "diskFreeGiB": 700}
    return {"name": "Mac", "role": role, "id": parent, "state": "observed", "limits": {"slotsMax": 4},
            "slots": [{"slot": 0, "holder": str(3) * 32 if states[0] != "released" else None},
                      {"slot": 1, "holder": None, "environmentReserved": states[1] != "released"},
                      {"slot": 2, "holder": "native"}, {"slot": 3, "holder": None}],
            "waiters": [{"identity": "third", "reason": "the physical Mac's VM limit is full", "lane": "ui-2",
                         "origin": {"repository": "reader", "queue": "round r1"},
                         "environment": {"provider": "tart", "profile": "reader-ui"}}],
            "environmentInventory": {"version": 1, "parentId": parent, "revision": 3, "observedAt": at,
                                     "registrations": [profile], "attempts": attempts, "placement": placement}}


def receipt(*, lane="gate", attempt="b", dispatch="a", status=0, **changes):
    """A queue receipt including private fields that must not reach a pane."""
    return {"version": 1, "dispatch": dispatch * 32, "attempt": attempt * 32, "parentId": "Worker-UUID",
            "provider": "tart", "profile": "reader-ui", "profileRevision": 2, "requested": "clean-vm:reader-ui",
            "actual": "clean-vm:reader-ui", "physicalHost": "worker", "hostSelector": "worker", "state": "released",
            "cleanup": "confirmed", "lane": lane, "log": f"/private/20261219-080000-12345678-{lane}.log",
            "outcome": "failed" if status else "passed", "status": status, "exitStatus": status,
            "phaseSeconds": {"preparing": 11, "ready": 1, "running": 70, "collecting": 4, "disposing": 9},
            "workload": {"lane": lane, "project": "a" * 40, "toolkit": "c" * 40},
            "history": [{"detail": "/Users/private/token"}], "login": "secret", **changes}
