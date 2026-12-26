"""One device handoff record for the shared host, changed only under its lock. The record itself, and its
mac-foreground entry, are the Mac desktop plugin's (queuekeeper_mac_desktop.reservations); this module adds what the
record holds of mobile devices, an iPhone's and an Android phone's alike, and has its command line. What differs
between the platforms, how a device is named, silenced and watched, each platform plugin says (platforms.py).

Physical devices and reserved-pool simulators are used only under a reservation recorded here.
Sessions used to keep ad hoc JSON files in /private/tmp. Two live copies let two sessions reserve
one device in different files, unlocked read-modify-write could lose entries, and the restart
after the 2026-10-14 panic emptied /private/tmp while device work could still be running.

The record lives in the account's Application Support directory, found independently of HOME
and TMPDIR so that every session finds the same one. A change takes an exclusive lock, reads the
record fresh, refuses unless the entry is still at the revision the caller read, and replaces the
file whole. The lock covers one change, never a reservation, and the kernel drops it with its
process. Like a heavy-work guard, an entry is never released by a deadline or a vanished process:
an active run whose recorded process is gone is an orphan. Queuekeeper recovers a physical device's orphaned run by
itself once its end is proven, ending the run and putting back what its record says it changed while the reservation
stays with its holder, and keeps attended recovery for what it cannot prove (upkeep.py; owner's decision,
2026-11-19, vocaro/queuekeeper#230). A simulator pool's reservation is released when `qk apple simulator-pool reap` proves it dead, every process
it records gone and its simulator shut down, which reap releases as a recovery by reap: once its
expected release has passed, or before then when only its holder held it (ALONE) and nothing accounts
for its owner, no live admission or other process naming the owner or the device (offload_host.release_dead;
historical issue 156). `qk android emulator-pool reap` can release an expired pool member's reservation when its
recorded processes are gone and its emulator is confirmed stopped.

The mac-foreground entry reserves a Mac's screen, keyboard, pointer, focus and speech. It names no
device and, like a physical device's, records no approval (owner's decision, 2026-11-06,
historical issue 207): the record schedules it, one holder at a time, and its expected release
is its window. On this Mac, the owner's workstation, a session agrees the window with the owner
first and reserves it for that window; foreground actions are refused once the expected release
has passed. Another Mac is not a workstation: queuekeeper reserves its entry for each run without
asking (foreground.slot), and a run there may outlast its expected release. Foreground drivers
call require_foreground before acting; release waits for the processes the session recorded as
its own, and says whether the previous frontmost app was restored.

Each Mac's simulators and emulators are its own, but a paired phone or tablet is reachable from the Macs, so a
physical device is reserved in one record only: the Mac that sends runs to another Mac. Another
Mac's record defers physical devices to that Mac and refuses to reserve one. A run there
uses one under a reservation held in the sending Mac's record, which `qk remote --device` carries.

A physical device's reservation records no approval (owner's decision, 2026-11-06): the record schedules
the devices, first come first served, one holder at a time, and a session that reserves one has the
owner's agreement already, which is a matter between the session and the owner. The reservation's
expected release is its window, and a bounded run stops before it.

A bounded run (`devices run KEY -- COMMAND`, BoundedRun) runs one command on physical devices the
session holds, refusing a command that names any other device, and
stops it before the reservation ends, keeping time for its termination and the session's
restoration. It records the run in the entry and never releases the device. A run that exits 0 but whose
output counts no test that ran, such as an xcodebuild selection that matched none, is unmeasured unless
`--no-tests` says it was meant to select none (vocaro/queuekeeper#100). `qk remote --device`
bounds a run on another Mac the same way, and there a bounded run takes its reservation from the lease.

`devices take KEY` takes a recorded physical device in turn: it joins the device's queue, waits while another
session holds it or waits ahead, and reserves it. The queue lives
beside the entries, so joining it never changes a holder's revision, and a waiter whose process is
gone drops out. While anyone waits, only the first in line may reserve the entry. A session records each app it
launches on its device (`update --launched BUNDLE`), and releasing an entry that records any says how
they were quit.

A physical device's run keeps the owner's notifications out: reserving or taking one
silences them, as its platform can (Platform.silence: on an iPhone the owner's shortcut, once he has recorded making
it there with `devices notifications setup`; on an Android phone Do Not Disturb over adb), and releasing or recovering
the entry puts them back. The entry's `notifications` records each step, and a run without them silenced says so.
A held device left silenced more than a grace period past its expected release has them put back by Queuekeeper,
which tells the owner and keeps the reservation held (upkeep.py; owner's decision, 2026-11-19,
vocaro/queuekeeper#174).
`devices run` watches the device's log while its command runs (Platform.watch), and a run a notification reached is
unmeasured and run once more; so does `qk remote --device`, from the sending Mac (#192).
"""
import argparse
import codecs
from datetime import datetime, timedelta, timezone
import glob
import hashlib
from itertools import count
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time

from . import platforms, reach
from queuekeeper import offload_host, processes
from queuekeeper_mac_desktop import reservations
from queuekeeper_mac_desktop.reservations import (
    ABOUT,
    DEFERRED,
    FOREGROUND,
    FRONTMOST,
    MANAGED,
    # What a bounded run keeps for its end and the restoration after it, and its shortest run.
    MINIMUM,
    RESTORATION,
    TERMINATION,
    OVERRIDE,
    OWNER,
    POLL,
    QUEUES,
    SCHEMA,
    Refused,
    Stale,
    WindowWait,
    approval_ended,
    approval_refusal,
    condition,
    default_owner,
    default_path,
    moment,
    now,
    record_path,
    require_foreground,
    require_owner,
    require_window,
    restart_emptied,
    running,
    waiting,
    window_ended,
)  # noqa: F401
from queuekeeper.lane_results import UNMEASURED, counted
from queuekeeper.resources import process_start

# Earlier ad hoc records. Status names one whose current bytes were never imported.
LEGACY = "/private/tmp/*device-handoff*.json"
# Seconds Git has to say whether forty hex digits name one of its objects, such as a commit.
OBJECT_TIMEOUT = 10
# The reservations a run on another Mac may use, held in the sending Mac's record, as JSON:
# {"record": MAC, "devices": {KEY: UDID}, "until": the reservations' end}. offload_host.py sets it for the run.
LEASE = "QUEUEKEEPER_DEVICE_LEASE"
# A lease's timing report, passed only to the top-level work on another Mac.
WINDOW = "QUEUEKEEPER_DEVICE_WINDOW"
# A bounded run's exit status when its bound expired and the command then ended, as timeout(1)'s.
TIMED_OUT = 124
# The owner's word that he made the notification setup a platform needs on a paired device, by its entry's key, kept
# beside the entries with the device it names (Platform.setup).
SETUP = "notificationSetup"
# What the entry's notifications record says of a run's silencing that let it start protected: queuekeeper silenced
# them, or the owner turned Do Not Disturb on himself.
SILENCED = ("requested", "owner")
# The process that reserved a simulator pool member and holds it, {"pid", "start"}: while it runs
# as one of a live run's processes, another Mac's census of leftover processes counts the
# member's simulator as that run's (offload_host.leftovers).
HOLDER = "holderProcess"
# The processes a take was started under, nearest first (offload_host.HOLDER_CALLERS).
HOLDER_CALLERS = "holderCallers"
# Set beside HOLDER when that process alone holds the reservation, as a run's pool records it and
# `qk apple simulator-pool take` never does: reap may release such an entry before its expected release once
# its processes are gone and nothing accounts for its owner (offload_host.ALONE; historical issue 156).
ALONE = offload_host.ALONE
TIMES = ("leaseRevision", "releasedAt", "reservedAt", "leasedAt", "updatedAt")
EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def physical(udid):
    """Whether udid is a physical device's identifier, by any platform switched on, rather than a simulator's or an
    emulator's."""
    return platforms.physical(udid)


def canonical(udid):
    """The form of a device's identifier the record keeps and compares: an Apple UDID uppercased, an adb serial as
    adb prints it."""
    return platforms.canonical(udid)


def paired():
    """The conventional paired keys each platform advertises (Platform.paired)."""
    return platforms.paired()


def unrecognized(key, entry, declared=False):
    """What to say of key's device when the platform that owns it is not switched on (platforms.unrecognized), or
    None. declared is that the owner declared something of it, which only a physical device takes."""
    entry = entry or {}
    found = platforms.unrecognized(entry.get("device"),
                                   held_physical=declared or offload_host.physical_device_entry(entry))
    if found is None: return None
    return {**found, "text": f"{key} records the physical device {entry['device']}, but {found['why']}"}


def holds_physical(entry):
    """Whether entry records a physical device, whether or not its platform is switched on: by a platform on, by the
    record's own mark, or, for an older entry without one, by a declared adapter's word. Ask it of anything that must
    not mistake a device for none; what only the device's platform can do asks physical."""
    return physical(entry.get("device")) or offload_host.physical_device_entry(entry) or \
        platforms.unrecognized(entry.get("device")) is not None


def inoperable(key, entry):
    """Why no platform switched on here can operate key's physical device, and what to do about it, or None when one
    can, or the entry records no physical device (vocaro/queuekeeper#658)."""
    if platforms.known(entry.get("device")) or not holds_physical(entry): return None
    found = platforms.unrecognized(entry.get("device"), held_physical=True)
    if found is None: return None
    way = ", or run this from a project that has it" if found["plugin"] else \
        ". Run this from a project whose plugins include its platform's"
    return f"{key} records the physical device {entry['device']}, but {found['why']}{way}"


def stays_pending(key, entry):
    """Why the owner's notifications that key's run silenced stay pending here, and the refusal's words for it, or
    None when a platform switched on can put them back."""
    why = inoperable(key, entry)
    return why and (f"{why}. Its run silenced the owner's notifications, which are not yet put back, and they stay "
                    "pending until then. Nothing was changed")


def declared_in(value, key):
    return any(key in (value.get(name) or {}) for name in (reach.DECLARATIONS, reach.USE_KEY))


def deferred_refusal(mac, key):
    return Refused(f"physical devices are reserved in {mac}'s device record, not this one: reserve {key} there and "
                   f"send the run here with `qk remote run|admit --device {key}`. Nothing was changed")


def report_window(window, queued=None):
    """Report the fixed device window before dispatch or after the work's admission."""
    deadline = moment(window["until"])
    left = max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
    cleanup, budget = window["cleanupSeconds"], window.get("budgetSeconds")
    phase = "before dispatch" if queued is None else f"after {queued:.2f}s waiting for admission"
    message = (f"devices: {' and '.join(window['devices'])} {phase}: {left:.0f}s left in the reservation "
               f"(ends {deadline.isoformat()}, {cleanup:g}s reserved for cleanup)")
    if budget is not None and budget + cleanup > left:
        message += f". Warning: the {budget:g}s run budget plus cleanup no longer fits"
    print(message, file=sys.stderr, flush=True)


def held_window(keys, owner, record=None):
    """The window of the devices keys names that owner holds here, as report_window reads one, or None when it
    holds none of them: the earliest expected release, which is the end of the time the owner agreed, and what a
    bounded run keeps before it (BoundedRun). The record schedules, so this reads no approval (owner's decision,
    2026-11-06)."""
    if not keys or not owner: return None
    value = (record or Record()).load()
    if value.get(DEFERRED): return None
    found = {key: moment(value["devices"][key].get("expectedReleaseBy")) for key in keys
             if key in value["devices"] and condition(value["devices"][key]) == "held"
             and value["devices"][key].get("ownerChatID") == owner}
    ends = {key: deadline for key, deadline in found.items() if deadline is not None}
    if not ends: return None
    return {"devices": list(ends), "until": min(ends.values()).isoformat(),
            "cleanupSeconds": TERMINATION + RESTORATION, "budgetSeconds": None}


def _latest(entry):
    times = [moment(entry.get(name)) for name in TIMES]
    return max([value for value in times if value is not None] or [EPOCH])


def _content(entry):
    return {key: value for key, value in entry.items()
            if key not in ("revision", "importedFrom", "importedVersions", "uncertain", "uncertainReason",
                           offload_host.PHYSICAL_DEVICE)}


def _merge(current, incoming):
    """One entry from the record's version and an imported one, discarding neither; None if known.

    A held version stays current over a released one, so a live reservation is preserved; among
    equals the later activity wins. Two held versions leave the entry uncertain for recovery.
    """
    if current is None:
        return {"revision": 1, **incoming}
    earlier = current.get("importedVersions", [])
    if any(_content(incoming) == _content(version) for version in [current, *earlier]):
        return None
    present = {key: value for key, value in current.items() if key != "importedVersions"}
    held = [version for version in (present, incoming) if condition(version) != "released"]
    winner = max(held or [present, incoming], key=_latest)
    loser = incoming if winner is present else present
    merged = {"revision": current.get("revision", 0) + 1,
              **{key: value for key, value in winner.items() if key != "revision"}}
    merged["importedVersions"] = [*earlier, loser]
    if len(held) > 1 or current.get("uncertain"):
        merged["uncertain"] = True
        merged["uncertainReason"] = current.get("uncertainReason") or (
            "imported records hold this device for different runs; resolve ownership before use")
    return merged


def reserve_candidates(candidates, reserve):
    """Yield each candidate and its revision once reserved, in the pool's candidate order."""
    for candidate in candidates:
        try:
            revision = reserve(candidate)
        except Refused:
            continue  # It may have been reserved since the pool checked its availability.
        yield candidate, revision


def reserve_numbered(prefix, available, reserve):
    """Return the lowest available pool key and its reserved revision."""
    keys = (f"{prefix}{number}" for number in count(1))
    return next(reserve_candidates((key for key in keys if available(key)), reserve))


def reset_candidates(candidates, reserve, lease, reset, *, abandon):
    """Yield each candidate's lease and its reset's result once reserved and reset, in the pool's candidate order.

    lease(candidate, revision) makes the lease of a reserved candidate, and reset(lease) brings that member back to
    its kind's template under the reservation, or decides not to, by the platform's own steps; the caller reads its
    result and stops at the lease it keeps. A failure or stop inside reset, an interrupt among them, calls
    abandon(lease), which releases the member or keeps it for recovery, and is raised again: a pool never hands
    back a member it left half reset."""
    for candidate, revision in reserve_candidates(candidates, reserve):
        taken = lease(candidate, revision)
        try:
            result = reset(taken)
        except BaseException:
            abandon(taken)
            raise
        yield taken, result


def create_numbered(prefix, available, reserve, create, *, abandon):
    """Return what create(key, revision) makes of the lowest available pool key once reserved: a new member, cloned
    from its kind's template or made by the platform's own steps.

    A failure or stop inside create calls abandon(key, revision, error), which releases the name or keeps it for
    recovery, and is raised again."""
    key, revision = reserve_numbered(prefix, available, reserve)
    try:
        return create(key, revision)
    except BaseException as error:
        abandon(key, revision, error)
        raise


class Held(Refused):
    """Another owner holds a pool's template, as while another process warms it or copies from it. waited is how
    long await_template waited for it."""
    waited = 0


class Unprepared(Exception):
    """A step of a template's preparation stopped it short, why, and has already released the template's
    reservation or kept it for recovery."""


def await_template(attempt, *, wait, poll, sleep, clock=None):
    """attempt()'s result once no other owner holds the pool's template.

    attempt reads the template's state and finds it ready, or reserves it, by the platform's own steps, and raises
    Held while another owner holds it. It is tried again every poll seconds up to wait seconds, measured by clock
    when it is given, else by the polls slept; past wait the last Held is raised, its waited the seconds waited."""
    started, waited = (clock() if clock is not None else None), 0
    while True:
        try:
            return attempt()
        except Held as held:
            if clock is not None: waited = clock() - started
            if waited >= wait:
                held.waited = waited
                raise
        sleep(poll)
        if clock is None: waited += poll


def prepare_template(lease, *, create, warm, ready, abandon, find=None):
    """Prepare the pool's template that lease holds under its reservation, by the platform's own steps; the
    caller's result.

    find(lease) returns that result, as it is, when the template held is ready already, else None. Then
    create(lease) makes the template, replacing one that is not ready when the platform does; warm(lease) takes
    it through its first boot, settles it and shuts it down, and returns what is known of its warming; and
    ready(lease, warmth) records that the template is ready and returns the caller's result. A step that raises
    Unprepared has already released the reservation or kept it, and Unprepared is raised again as it is; any
    other failure or stop calls abandon(lease, error), which releases it or keeps it for recovery, and is raised
    again: a pool never leaves a template it half made under no reservation."""
    try:
        if find is not None and (found := find(lease)) is not None:
            return found
        create(lease)
        return ready(lease, warm(lease))
    except Unprepared:
        raise
    except BaseException as error:
        abandon(lease, error)
        raise


def release_confirmed(record, key, *, owner, outcome, restoration, unchanged, stop, kept):
    """Release owner's reservation of a pool member once its platform confirms the member stopped; whether it did.

    unchanged(entry) says whether the entry is still the lease's, beyond its owner. stop(entry) stops the member
    and returns None once a fresh observation confirms it stopped, or why it could not confirm that. A changed
    reservation or an unconfirmed stop keeps the reservation for recovery, never released over a running member:
    kept(error) hears why, and this returns False."""
    try:
        current = record.entry(key)
        if current is None or current.get("ownerChatID") != owner or not unchanged(current):
            raise Refused("the reservation changed")
        if (why := stop(current)) is not None:
            raise Refused(why)
        record.release(key, owner=owner, revision=current["revision"], outcome=outcome, restoration=restoration)
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        kept(error)
        return False
    return True


def prune_reserved(name, reserve, *, changed, delete, release, finish, said):
    """Delete one pool member or template under a reservation of its own; whether it was deleted.

    reserve() takes the reservation at the revision the pruning decision read, so a use since then refuses it:
    a Refused is said as "not pruned" and nothing else happens. changed(lease) then says whether the member is
    no longer as that decision found it, read again under the reservation, which releases it with "Not pruned: it
    changed before deletion". delete(lease) returns None once the platform shows the member gone, or (what to say,
    the outcome to release with) when it could not delete it. finish(lease) records the deletion and releases the
    reservation. release(lease, outcome) releases without a stop, the member being shut down already."""
    try:
        lease = reserve()
    except Refused as error:
        said(f"{name}: not pruned: {error}")
        return False
    if changed(lease):
        release(lease, "Not pruned: it changed before deletion")
        return False
    if (failure := delete(lease)) is not None:
        said(failure[0])
        release(lease, failure[1])
        return False
    finish(lease)
    return True


class Record(reservations.Record):
    """The record with what the mobile plugins keep in it: physical devices, which one Mac's record holds for
    both, the line a session waits in for a paired one, and the owner's notifications on it."""

    def check_device(self, device):
        found = platforms.unrecognized(device)
        if found:
            raise ValueError(f"{device} is a physical device's identifier, but {found['why']}")
        if not platforms.known(device) or canonical(device) != device:
            raise ValueError(f"name the device by its canonical {platforms.identifier_names()}, as the platform's own "
                             "tools print it, never a name, 'booted' or a default")

    def check_placement(self, key, identifier, record):
        deferred = record.get(DEFERRED)
        if deferred:
            current = record["devices"].get(key) or {}
            if physical(identifier) or (identifier == current.get("device") and
                                        offload_host.physical_device_entry(current)):
                raise deferred_refusal(deferred, key)

    def classify(self, current, entry):
        """Classify the device as part of the same write that changes its entry."""
        identifier = entry.get("device")
        previous = current or {}
        marker = offload_host.PHYSICAL_DEVICE
        if physical(identifier) or (identifier == previous.get("device") and previous.get(marker) is True):
            entry[marker] = True
        else:
            entry.pop(marker, None)
        return entry

    @staticmethod
    def _take_entry(value, key):
        entry = value["devices"].get(key) or {}
        if not entry.get("device"):
            raise Refused(f"{key} records no physical device yet; its first reservation, `devices reserve "
                          f"{shlex.quote(key)} --device ID`, records the device. Nothing was changed")
        if not physical(entry["device"]):
            found = unrecognized(key, entry, declared_in(value, key))
            if found: raise Refused(f"{found['text']}. Nothing was changed")
            raise Refused(f"{key} does not name a physical device; take simulators and emulators from their pools. "
                          "Nothing was changed")
        return entry

    def take(self, key, *, owner, purpose, release_by, timeout, title=None, details=None, poll=POLL, said=None):
        """Reserve key in turn, first come first served, waiting up to timeout seconds in its line.

        The entry already records the device, from its first reservation, so the take names no other. An
        orphaned or uncertain entry needs attended recovery; waiting leaves the line on any end."""
        self._take_entry(self.load(), key)
        said = said or (lambda text: print(text, file=sys.stderr, flush=True))
        place = self.join(key, owner=owner, purpose=purpose)
        said(f"devices: {owner} waits for {key}, place {place} in line")
        deadline, announced = time.monotonic() + timeout, None
        try:
            while True:
                value = self.load()
                entry = self._take_entry(value, key)
                state = condition(entry)
                line = waiting(value, key)
                if state == "released" and line and line[0]["owner"] == owner:
                    try:
                        return self.reserve(key, owner=owner, revision=entry["revision"], purpose=purpose,
                                            release_by=release_by, title=title, details=details)
                    except Stale:
                        continue
                # What is due by itself is put right while waiting: a run proven gone, and the owner's notifications
                # left silenced past the holder's window (upkeep).
                from . import upkeep
                if any(due == key for due, _kind in upkeep.due(value)):
                    upkeep.upkeep(self, keys=[key], said=said)
                    if (self.entry(key) or {}).get("revision") != entry.get("revision"): continue
                if state in ("orphan", "uncertain"):
                    why = upkeep.unproven(key, entry) if state == "orphan" else entry.get("uncertainReason")
                    raise Refused(f"{key} is {state}, held by {entry.get('ownerChatID')} for {entry.get('purpose')}"
                                  f"{f' ({why})' if why else ''}; it needs attended recovery (`devices recover`) first")
                ahead = entry.get("ownerChatID") if state != "released" else line[0]["owner"] if line else None
                if ahead != announced:
                    said(f"devices: waiting for {key}, " + (
                        f"held by {ahead} for {entry.get('purpose')}, expected release {entry.get('expectedReleaseBy')}"
                        if state != "released" else f"next in line {ahead}"))
                    announced = ahead
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{key} stayed held or claimed by {ahead} for {timeout:g}s; nothing was reserved")
                time.sleep(poll)
        finally:
            self.leave(key, owner=owner)

    def notifications(self, key, *, owner, revision, value, launched=()):
        """Record in the caller's own entry what was done to the owner's notifications on its device: value's
        fields join the entry's notifications. launched adds apps queuekeeper opened there, as update's does, and notes them
        as queuekeeper's, which a release does not ask the session about."""
        json.dumps(value)

        def change(current, _record):
            require_owner(key, current, owner)
            entry = {**current, "notifications": {**current.get("notifications", {}), **value}}
            if launched:
                entry["launchedApps"] = list(dict.fromkeys([*current.get("launchedApps", []), *launched]))
                opened = list(dict.fromkeys([*entry["notifications"].get("opened", []), *launched]))
                entry["notifications"] = {**entry["notifications"], "opened": opened}
            return entry
        return self.modify(key, revision, change)

    def notification_setup(self, key, *, by, at, words=None, silence_shortcut=None, restore_shortcut=None):
        """Record the owner's word that he made the notification setup its platform needs on key's device, such as
        an iPhone's shortcuts, which the entry names; the setup recorded. A later device under the key needs his word
        again. A platform that needs none refuses (Platform.setup)."""
        if not by or moment(at) is None or moment(at) > datetime.now(timezone.utc):
            raise ValueError("the setup records who made it and when: a past ISO 8601 time with a time zone")
        with self.transaction() as (record, write):
            entry = record["devices"].get(key) or {}
            if record.get(DEFERRED):
                raise deferred_refusal(record[DEFERRED], key)
            if why := inoperable(key, entry):
                raise Refused(f"{why}. Nothing was changed")
            if not physical(entry.get("device")):
                raise Refused(f"{key} records no physical device, so there is none to have the setup. "
                              "Nothing was changed")
            names = platforms.of(entry["device"]).setup(key, entry)
            if (silence_shortcut is None) != (restore_shortcut is None):
                raise ValueError("provide both shortcut names")
            if silence_shortcut is not None:
                if not all(isinstance(x, str) and x.strip() for x in (silence_shortcut, restore_shortcut)):
                    raise ValueError("shortcut names must not be empty")
                if not {"silence", "restore"} <= names.keys():
                    raise ValueError("this device does not use notification shortcuts")
                names = {**names, "silence": silence_shortcut, "restore": restore_shortcut}
            setup = {"device": canonical(entry["device"]), "by": by, "at": at,
                     **names, **({"words": words} if words else {})}
            record.setdefault(SETUP, {})[key] = setup
            write()
            return setup

    def declare(self, key, *, by, reach_ways=None, cable_on=None, absent=None, clear=False, macs=None, use=None):
        """Record the owner's declaration of key's physical device: the ways a Mac may reach it, in his order, the
        Mac its cable is expected on, and what it means when no Mac reaches it (reach.py); or with clear, remove
        it. It is kept beside the entries, under key, so it changes no entry: a held, orphaned or uncertain entry's
        reservation, its revision included, stays as it was. macs are the names a cable may name. use, standing or
        ask, is the owner's word on whether a session may take it unasked: shown and never enforced, it is given alone
        or with the ways, kept apart from the declaration (reach.USE_KEY) and removed with it by clear. Returns the
        declaration, or None once cleared or when only a use was given."""
        if not by:
            raise ValueError("a declaration records who made it: the owner")
        if use is not None and use not in reach.USES:
            raise ValueError(f"a use is {' or '.join(reach.USES)}, not {use!r}")
        ways = bool(reach_ways) or cable_on is not None or absent is not None
        declaration = reach.declared(reach_ways or [], cable_on, absent, by=by, at=now()) if ways and not clear else None
        wrong = [] if declaration is None else reach.problems(declaration, macs)
        if wrong:
            raise ValueError("; ".join(wrong) + ". Nothing was changed")
        with self.transaction() as (record, write):
            if record.get(DEFERRED):
                raise Refused(f"physical devices are declared in {record[DEFERRED]}'s device record, which holds them, "
                              "not this one. Nothing was changed")
            declarations = record.get(reach.DECLARATIONS) or {}
            uses = record.get(reach.USE_KEY) or {}
            if clear:
                if key not in declarations and key not in uses:
                    raise Refused(f"{key} is not declared. Nothing was changed")
                declarations.pop(key, None)
                uses.pop(key, None)
            else:
                if not physical((record["devices"].get(key) or {}).get("device")):
                    found = unrecognized(key, record["devices"].get(key), declared_in(record, key))
                    if found: raise Refused(f"{found['text']}. Nothing was changed")
                    raise Refused(f"{key} records no physical device, so there is none to declare; its first "
                                  f"reservation, `devices reserve {key} --device ID`, records it. Nothing was changed")
                if declaration is not None: declarations[key] = declaration
                if use is not None: uses[key] = reach.declared_use(use, by=by, at=now())
            record[reach.DECLARATIONS] = declarations
            if uses: record[reach.USE_KEY] = uses
            else: record.pop(reach.USE_KEY, None)
            write()
            return declaration

    def holds_physical(self, entry):
        return holds_physical(entry)

    def cannot_operate(self, key, entry):
        return inoperable(key, entry)

    def cannot_restore(self, key, entry):
        return stays_pending(key, entry)

    def defer(self, mac, *, replace=False):
        """Defer physical devices to mac's record, after which this record refuses to reserve one.

        Another Mac's record defers them to the Mac that sends it runs; None ends a deferral.
        Changing which Mac holds them is the owner's decision, so another Mac needs replace. It
        returns whether the record changed."""
        with self.transaction() as (record, write):
            current = record.get(DEFERRED)
            if current == mac:
                return False
            if current is not None and mac is not None and not replace:
                raise Refused(f"this record defers physical devices to {current}, not {mac}; which Mac's record holds "
                              "them is the owner's decision (`devices defer MAC --replace`). Nothing was changed")
            held = [key for key, entry in record["devices"].items()
                    if holds_physical(entry) and condition(entry) != "released"]
            if mac is not None and held:
                raise Refused(f"{', '.join(held)} holds a physical device in this record; release or recover it "
                              f"before deferring physical devices to {mac}. Nothing was changed")
            if mac is None:
                record.pop(DEFERRED)
            else:
                record[DEFERRED] = mac
            write()
            return True

    def import_legacy(self, paths, *, by):
        """Merge earlier ad hoc records once each, preserving every entry; the files stay untouched."""
        if not by:
            raise ValueError("name the importing session")
        sources = []
        for path in map(Path, paths):
            data = path.read_bytes()
            try:
                value = json.loads(data)
            except ValueError as error:
                raise Refused(f"{path} cannot be read ({error}); nothing was imported") from error
            entries = value.get("devices") if isinstance(value, dict) else None
            if not isinstance(entries, dict) or not all(isinstance(entry, dict) for entry in entries.values()):
                raise Refused(f"{path} has no devices object of entries; nothing was imported")
            sources.append((path, data, value, path.stat().st_mtime))
        report = []
        with self.transaction() as (record, write):
            imports = record.setdefault("imports", [])
            for path, data, value, modified in sources:
                digest = hashlib.sha256(data).hexdigest()
                if any(item.get("sha256") == digest for item in imports):
                    report.append(f"{path}: already imported")
                    continue
                counts = {"added": 0, "merged": 0, "already present": 0}
                for key, legacy in value["devices"].items():
                    incoming = dict(legacy)
                    if "revision" in incoming:
                        incoming["legacyRevision"] = incoming.pop("revision")
                    incoming["importedFrom"] = {"path": str(path), "sha256": digest}
                    current = record["devices"].get(key)
                    merged = _merge(current, incoming)
                    if merged is None:
                        counts["already present"] += 1
                        continue
                    counts["added" if current is None else "merged"] += 1
                    if holds_physical(merged):
                        merged[offload_host.PHYSICAL_DEVICE] = True
                    record["devices"][key] = merged
                imports.append({"path": str(path), "sha256": digest, "bytes": len(data),
                                "modifiedAt": datetime.fromtimestamp(modified, timezone.utc).isoformat(),
                                "importedAt": now(), "importedBy": by, "devices": list(value["devices"]),
                                "fields": {name: field for name, field in value.items() if name != "devices"}})
                report.append(f"{path}: " + ", ".join(f"{count} {name}" for name, count in counts.items()))
            # One device held under two keys, from different records, is unclear ownership.
            holders = {}
            for key, entry in record["devices"].items():
                if isinstance(entry.get("device"), str) and condition(entry) != "released":
                    holders.setdefault(canonical(entry["device"]), []).append(key)
            for keys in holders.values():
                for key in keys if len(keys) > 1 else []:
                    entry = record["devices"][key]
                    if not entry.get("uncertain"):
                        entry.update(revision=entry.get("revision", 0) + 1, uncertain=True,
                                     uncertainReason=f"the same device is also held as {', '.join(k for k in keys if k != key)}")
            if len(report) > sum(line.endswith("already imported") for line in report):
                write()
        return report


def git_object(word, root=None):
    """Whether the Git of root's checkout, by default the current directory's, knows word as an object.
    A device's UDID never is one; Git that cannot answer in time knows nothing."""
    from queuekeeper.remote import environment
    try:
        return subprocess.run(["git", "cat-file", "-e", word], cwd=root, capture_output=True, env=environment(),
                              timeout=OBJECT_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def without_pins(text):
    """text with "_" for the commit in each path of a pinned checkout on this Mac, PINS/NAME/COMMIT/NAME
    (offload_host.pin_path), such as the copy of Queuekeeper this command runs from (vocaro/queuekeeper#449). The
    commit is another repository's than the project's, so the project's Git does not know it. Only a checkout that is
    there, at that commit, is left out, and only in its path: the same digits anywhere else are judged as ever."""
    pins = offload_host.pins_root()
    for base in {str(pins), str(pins.resolve())}:
        text = re.sub(rf"(?<![\w./-])({re.escape(base)}/([^/\s]+)/)([0-9a-f]{{40}})(?=/\2(?![\w.-]))",
                      lambda found: f"{found[1]}_" if offload_host.pin_head(
                          offload_host.pin_path(found[2], found[3])) == found[3] else found[0], text)
    return text


def named(words, known=(), root=None, *, commits=()):
    """The device identifiers words name, in their canonical forms: each that a platform finds by its pattern alone
    (Platform.named, such as every hardware UDID), and each of known that appears, whatever its case.

    A platform's pattern judges the text itself: forty hex digits, say, are an older iPhone's UDID, a commit's whole
    SHA-1 or a code-signing identity's, so the Apple platform leaves out one that Git knows (git_object). Explicitly
    verified foreign commits exempt only a whole argument, never an identifier in a device option or shell string:
    such an argument is replaced by a placeholder before any platform reads the text, and so is the commit in a
    pinned checkout's path (without_pins). Known devices remain devices
    even when their identifiers also name Git objects."""
    words = [str(word) for word in words]
    text = " ".join(words).upper()
    commits = {commit.upper() for commit in commits}
    # Retain a placeholder rather than deleting a word: deleting a signing identity's value
    # could make its option appear to take the next argument instead. An option's value remains
    # subject to the ordinary check; the declaration is for bare positional commit arguments.
    scanned = without_pins(" ".join("_" if word.upper() in commits and not (
        index and words[index - 1].startswith("-") and words[index - 1] != "--") else word
        for index, word in enumerate(words))).upper()
    found = {identifier for platform in platforms.PLATFORMS for identifier in platform.named(scanned, root)}
    found.update(canonical(udid) for udid in known if isinstance(udid, str) and udid and udid.upper() in text)
    return found


class BoundedRun:
    """One command on physical devices the session holds, stopped before their reservations end and
    never releasing them.

    Here the reservations come from this Mac's record: the session holds each with no run active,
    at revision when one is given. Each entry records the run: active,
    with this process as the run's and the command as the entry's own process, then its outcome.
    On another Mac, whose record defers physical devices, they come from the lease the dispatch
    carries (LEASE), and the dispatch records the run in the sending Mac's record. Every device
    identifier the command names, a hardware UDID or any device the record knows, is one it holds;
    an object of root's Git, by default the current directory's, is none (named).
    The bound is the reservations' remaining time, less what the run keeps for its termination
    and the session's restoration, and at most limit."""

    def __init__(self, keys, owner, words, *, record=None, revision=None, limit=None, restoration=None, root=None,
                 commits=()):
        keys = list(dict.fromkeys(keys))
        if not keys:
            raise ValueError("a bounded run names the device entries it uses")
        if revision is not None and len(keys) != 1:
            raise ValueError("a revision is one entry's")
        if limit is not None and limit < MINIMUM:
            raise ValueError(f"a bounded run's limit is at least {MINIMUM}s")
        self.record, self.owner, self.limit = record or Record(), owner, limit
        self.keep = TERMINATION + (RESTORATION if restoration is None else restoration)
        # The run as its entries record it, when its bound ends, and whether the bound ended it.
        self.run, self.until, self.timed_out = None, None, False
        value = self.record.load()
        entries = value["devices"]
        if value.get(DEFERRED):
            # The dispatch records the run in the sending Mac's record, so nothing here is changed.
            self.revisions = None
            self.devices, self.deadline = self._leased(keys, value[DEFERRED])
        else:
            if not owner:
                raise ValueError(f"name the session that holds {', '.join(keys)}: --owner, or {OWNER}")
            # A run before this one whose process is proven gone ends here, rather than refusing this one as an
            # orphan for attended recovery (vocaro/queuekeeper#230).
            # The revision the session read names the entry as it was before that recovery.
            if any(condition(entries[key]) == "orphan" for key in keys if key in entries):
                from . import upkeep
                before = entries[keys[0]].get("revision", 0) if keys[0] in entries else None
                upkeep.upkeep(self.record, keys=keys, said=lambda text: print(text, file=sys.stderr, flush=True))
                value = self.record.load()
                entries = value["devices"]
                if revision is not None and revision == before and keys[0] in entries:
                    revision = entries[keys[0]].get("revision", 0)
            self.revisions = {}
            self.devices, self.deadline = self._held(keys, entries, revision)
        held = set(self.devices.values())
        for udid in sorted(named(words, [entry.get("device") for entry in entries.values()], root, commits=commits) - held):
            holders = [key for key, entry in entries.items() if canonical(str(entry.get("device") or "")) == udid]
            whose = f", {' and '.join(holders)}'s device," if holders else ""
            raise Refused(f"the command names {udid}{whose} but the run holds only "
                          f"{', '.join(f'{key} ({device})' for key, device in self.devices.items())}: every device "
                          "it names is one it holds. Nothing ran")
        self.seconds()

    def _held(self, keys, entries, revision):
        devices, ends = {}, []
        for key in keys:
            entry = entries.get(key)
            state = condition(entry) if entry is not None else "absent"
            if state != "held" or entry.get("ownerChatID") != self.owner:
                holder = f" by {entry.get('ownerChatID')}" if state not in ("absent", "released") else ""
                raise Refused(f"{key}: the device record shows it {state}{holder}, not held by {self.owner} with no "
                              "run active; reserve it first. Nothing ran")
            if revision is not None and entry.get("revision", 0) != revision:
                raise Stale(f"{key} is at revision {entry.get('revision', 0)}, not {revision}: it changed after the "
                            "session verified it. Read it again. Nothing ran")
            if not physical(entry.get("device")):
                found = unrecognized(key, entry)
                if found: raise Refused(f"{found['text']}. Nothing ran")
                raise Refused(f"{key} holds {entry.get('device') or 'no device'}, not a physical device; simulators "
                              "and emulators come from a project's pool. Nothing ran")
            try: require_window(key, entry)
            except Refused as error: raise Refused(f"{error}. Nothing ran") from None
            until = (entry.get("approval") or {}).get("until")
            release = moment(entry.get("expectedReleaseBy"))
            if release is None:
                raise Refused(f"{key} records no expected release to bound the run by. Nothing ran")
            ends += [release] + ([] if until in (None, "released") else [moment(until)])
            devices[key] = canonical(entry["device"])
            self.revisions[key] = entry.get("revision", 0)
        return devices, min(ends)

    def _leased(self, keys, mac):
        """The reservations held in mac's record that this run on another Mac carries."""
        if not os.environ.get(LEASE):
            raise deferred_refusal(mac, keys[0])
        try:
            lease = json.loads(os.environ[LEASE])
            carried = {key: canonical(udid) for key, udid in lease["devices"].items()}
            deadline = moment(lease["until"])
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise Refused(f"{LEASE} is not a lease of devices and their end ({error!r}). Nothing ran") from error
        if lease.get("record") != mac:
            raise Refused(f"the run's lease is from {lease.get('record')}'s record, not {mac}'s, which this record "
                          "defers physical devices to. Nothing ran")
        missing = [key for key in keys if key not in carried]
        if missing:
            raise Refused(f"the run's lease carries {', '.join(carried) or 'no device'}, not {', '.join(missing)}: "
                          f"send the run from {mac} with `qk remote run|admit --device {missing[0]}`. Nothing ran")
        if deadline is None:
            raise Refused("the run's lease names no end for its reservations. Nothing ran")
        return {key: carried[key] for key in keys}, deadline

    def seconds(self):
        """The seconds the command may run from now, refused when too few."""
        left = (self.deadline - datetime.now(timezone.utc)).total_seconds() - self.keep
        if self.limit is not None: left = min(left, self.limit)
        if left < MINIMUM:
            raise Refused(f"{' and '.join(self.devices)}'s reservation ends at {self.deadline.isoformat()}, leaving "
                          f"{max(left, 0):.0f}s for a run after the {self.keep:.0f}s kept for its termination and "
                          f"restoration; a run needs {MINIMUM}s. Nothing ran")
        return left

    def _update(self, key, **changes):
        self.revisions[key] = self.record.update(key, owner=self.owner, revision=self.revisions[key],
                                                 **changes)["revision"]

    def _record(self, key, **changes):
        """Record changes to the run in key's entry, once the entry marks it active. The session that holds the
        entry may change it meanwhile, extending its window, say, so a stale revision is read again while the
        entry is still held by the owner with this run active, begun by this process (vocaro/queuekeeper#230)."""
        while True:
            try:
                return self._update(key, **changes)
            except Stale:
                entry = self.record.entry(key) or {}
                if not (entry.get("ownerChatID") == self.owner and entry.get("state") != "released"
                        and entry.get("activeRun") and entry.get("hostProcessIdentifier") == os.getpid()
                        and (entry.get("run") or {}).get("startedAt") == self.run["startedAt"]):
                    raise
                self.revisions[key] = entry.get("revision", 0)

    def begin(self, run):
        """Start the bound and mark each entry's run active, with this process as the run's; the bound's seconds."""
        bound = int(self.seconds())
        self.until = datetime.now(timezone.utc) + timedelta(seconds=bound)
        self.run = {**run, "boundSeconds": bound, "stopsAt": self.until.isoformat(), "processes": []}
        marked = []
        try:
            for key in self.revisions or ():
                self._update(key, activeRun=True, hostProcessIdentifier=os.getpid(), run=self.run)
                marked.append(key)
        except BaseException:
            for key in marked: self._update(key, activeRun=False, run={**self.run, "outcome": "not run"})
            raise
        return bound

    def own(self, pid):
        """Record pid, which the run started, as each entry's own process: release and recovery wait for it. The
        run names it among its processes too, which an automatic recovery stops once this process is gone
        (upkeep.recover_run)."""
        self.run = {**self.run, "processes": [*self.run.get("processes", []), pid]}
        for key in self.revisions or ():
            self._record(key, own=[pid], run=self.run)

    def expired(self):
        """Whether the bound begin started has passed, by the wall clock, which counts a sleep."""
        return self.until is not None and datetime.now(timezone.utc) >= self.until

    def finish(self, outcome, *, uncertain=False):
        """Record the run's outcome in each entry: inactive, or still active and uncertain when its end is
        unconfirmed, for attended recovery. The devices stay reserved."""
        self.run = {**self.run, "endedAt": now(), "outcome": outcome}
        for key in self.revisions or ():
            try:
                self._record(key, run=self.run, **({"uncertain": True} if uncertain else {"activeRun": False}))
            except (Refused, OSError, TimeoutError) as error:
                print(f"devices: {key}'s entry did not record the run's end, so it shows the run orphaned until its "
                      f"owner releases or recovers it: {error}", file=sys.stderr, flush=True)

    def execute(self, command, *, cwd=None, stdout=None, run=None, watch=None, env=None):
        """Run command under the bound, recorded in each entry, and return its exit status.

        A timeout, a stop, or a command that did not start is recorded and raised once the command
        and its observed descendants have ended. A run whose end is unconfirmed stays active. A watch
        of the device's log (Platform.watch) is stopped as the command ends, and what it
        saw is recorded with the run's end as its notificationWatch."""
        command = list(command)
        try:
            timeout = self.begin({**(run or {}), "command": command, "startedAt": now()})
        except BaseException:
            if watch is not None: watch.stop()
            raise
        try:
            try:
                status = processes.supervise(command, cwd=cwd, stdout=stdout, timeout=timeout, env=env,
                                             on_start=self.own)
            finally:
                if watch is not None: self.run = {**self.run, "notificationWatch": watch.stop()}
        except processes.TimedOut as error:
            self.timed_out = True
            self.finish(str(error))
            raise
        except (processes.Interrupted, processes.NotStarted) as error:
            self.finish(str(error))
            raise
        except BaseException as error:
            self.finish(f"{error}; its end is unconfirmed, so the run stays active for attended recovery",
                        uncertain=True)
            raise
        self.finish(f"exit {status}")
        return status


class Unmeasured(Exception):
    """A run that a notification reached twice: neither its run nor its rerun is a measurement."""


def keyed(key):
    """The keys a watched run names: one key, or a sequence of them."""
    return [key] if isinstance(key, str) else list(dict.fromkeys(key))


class Transcript:
    """A command's standard output, shown on this process's standard output as it comes and kept, so that the run can read the
    tests it reports (lane_results.counted). Popen writes to it by its descriptor."""

    def __enter__(self):
        self.read, self.write = os.pipe()
        self.chunks = []
        self.thread = threading.Thread(target=self._copy, daemon=True)
        self.thread.start()
        return self

    def fileno(self):
        return self.write

    def _copy(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        with os.fdopen(self.read, "rb") as source:
            for chunk in iter(lambda: source.read1(65536), b""):
                text = decoder.decode(chunk)
                self.chunks.append(text)
                sys.stdout.write(text)
                sys.stdout.flush()
        text = decoder.decode(b"", final=True)
        if text:
            self.chunks.append(text)
            sys.stdout.write(text)

    def __exit__(self, *_):
        # The command and its observed descendants have ended, so closing this copy ends the output.
        os.close(self.write)
        self.thread.join(timeout=10)

    @property
    def text(self):
        return "".join(self.chunks)


def watched(run, key, command, extra, cwd=None, env=None, kept=None):
    """Run command under run while watching key's device log, or each of several keys' devices' logs, for a
    notification that reached it; its exit status and what the watch saw, which the entry's run records
    (Platform.watch, platforms.Together). With kept, a list, the command's output is shown through a
    Transcript and its text appended to kept."""
    keys = keyed(key)
    watches = {each: platforms.of(run.devices[each]).watch(run.devices[each]) for each in keys}
    watch = watches[keys[0]] if len(keys) == 1 else platforms.Together(watches)
    if kept is None:
        code = run.execute(command, run=extra, watch=watch, cwd=cwd, env=env)
    else:
        transcript = Transcript()
        try:
            with transcript:
                code = run.execute(command, run=extra, watch=watch, cwd=cwd, env=env, stdout=transcript)
        finally:
            kept.append(transcript.text)
    return code, run.run["notificationWatch"]


def no_tests(text):
    """Why a run whose output is text measured nothing though it may exit 0: it reports a test count, and every
    test it counts skipped or none ran (lane_results.counted). None when it ran a test or
    reports no count, as a command that runs no tests does."""
    found = counted(text)
    if found is None or found[0] > found[1]:
        return None
    ran, skipped = found
    return f"it reported {ran} tests executed, {skipped} of them skipped" if skipped else \
        f"it reported {ran} tests executed"


def watched_run(run, key, command, extra, said, cwd=None, env=None, kept=None):
    """Run command under run, and once more when a notification was presented on key's device during it (#144);
    key may be several keys, whose devices are all watched (remote.Lease).

    Such a run is unmeasured: its transcript may hold the notification and the screen reader's focus may have moved. Its
    rerun's status is the run's; a rerun that one reaches too, or no time left for one, raises Unmeasured. A run
    whose device log could not be read is said to be unwatched and keeps its status."""
    keys = keyed(key)
    code, seen = watched(run, keys, command, extra, cwd, env, kept)
    # What the session is told names every device watched, in the words of the first one's platform.
    who = " and ".join(keys)
    platform = platforms.of(run.devices[keys[0]])
    if not seen["presented"]:
        if not seen["watched"]:
            said(f"devices: {who}'s log could not be read during the run ({seen['detail']}), so a notification that "
                 "reached it would not be seen; read the transcript for one")
        return code
    said(f"devices: unmeasured: {platform.presented(seen)}. The run's transcript may hold it and the screen "
         f"reader's focus may have moved, so its status {code} measures nothing; running it once more")
    try:
        run.seconds()
    except Refused as error:
        said(f"devices: unmeasured, not run again: {error}")
        raise Unmeasured() from None
    first = {name: value for name, value in run.run.items() if name not in ("boundSeconds", "stopsAt")}
    code, seen = watched(run, keys, command, {**extra, "rerunOf": {**first, "measured": False}}, cwd, env, kept)
    if seen["presented"]:
        said(f"devices: unmeasured again: {platform.presented(seen)}. Not run a third time: ask the "
             f"owner to check Do Not Disturb on {who} ({platform.guide})")
        raise Unmeasured()
    said(f"devices: the rerun saw no notification; its status {code} is the run's")
    return code


def notification_silence(notifications):
    """The recorded silencing still in force, or why a run cannot rely on it."""
    silence = notifications.get("silence") or "nothing was done"
    if silence == "requested" and notifications.get("restore") != "pending":
        return {"done": "put back", "failed": "restore failed"}.get(notifications.get("restore"), "no restore is pending")
    return silence


def silence_notifications(record, key, *, owner, revision, said):
    """Silence the owner's notifications on the physical device key's entry holds, for the caller's run, as its
    platform can (Platform.silence), or else say what to ask him.

    The entry records each step, the restore as pending before the device is changed, so that a run that dies
    after it still has its release or recovery put them back. Each request records the restore as pending again, a
    request after a completed restore too, so that the release or recovery puts back what it silenced (#144). It
    returns the entry; an entry still silenced and not yet restored, silenced by the owner himself, or holding no
    physical device, is left."""
    value = record.load()
    entry = value["devices"].get(key)
    require_owner(key, entry, owner)
    notifications = entry.get("notifications") or {}
    if notification_silence(notifications) not in SILENCED and not value.get(DEFERRED) and \
            (why := inoperable(key, entry)):
        said(f"devices: {key}'s notifications are not silenced: {why}")
        return entry
    if not physical(entry.get("device")) or notification_silence(notifications) in SILENCED or value.get(DEFERRED):
        return entry
    return platforms.of(entry["device"]).silence(record, key, entry, value, owner=owner, revision=revision, said=said)


def restore_notifications(record, key, *, owner, revision, said):
    """Put back the owner's notifications on key's device when the caller's run silenced them; the entry. A restore
    that fails is recorded and said, for the owner, and the release goes on."""
    entry = record.entry(key)
    require_owner(key, entry, owner)
    if (entry.get("notifications") or {}).get("restore") != "pending":
        return entry
    outcome = restore_for_recovery(key, entry, said)
    return record.notifications(key, owner=owner, revision=revision, value=outcome)


def restore_for_recovery(key, entry, said):
    """Put back the owner's notifications on entry's device when its run left a restore pending (Platform.restore);
    what to record in its notifications, or None when nothing was pending. With no platform switched on for the
    device, it refuses, so that the restore stays pending rather than recorded as failed (vocaro/queuekeeper#658)."""
    if (entry.get("notifications") or {}).get("restore") != "pending":
        return None
    if why := stays_pending(key, entry):
        raise Refused(why)
    outcome = platforms.of(entry.get("device")).restore(key, entry, said)
    return {**outcome, "restoredAt": now()} if outcome is not None else None


def _notification_state(key, entry):
    """What status says of the owner's notifications on entry's physical device, or None."""
    value = entry.get("notifications") or {}
    platform = platforms.of(entry.get("device"))
    if condition(entry) == "released":
        return (f"notifications: not put back after the last run ({value.get('restoreDetail')}); Do Not Disturb may "
                "still be on, tell the owner") if value.get("restore") in ("failed", "pending") else None
    silence = notification_silence(value)
    lacking = inoperable(key, entry) is not None
    if lacking and value.get("restore") == "pending":
        return "notifications: not yet put back, and this project cannot put them back"
    failed = (f"; the last automatic restore failed ({value['lastRestoreFailure']})"
              if value.get("restore") == "pending" and value.get("lastRestoreFailure") else "")
    if silence == "requested": return f"notifications: {platform.silenced_words(value)}{failed}"
    if silence == "owner": return f"notifications: Do Not Disturb turned on by {value.get('by')} at {value.get('at')}"
    detail = (value.get("detail") or silence) if silence == value.get("silence") else silence
    if lacking: return f"notifications: not silenced ({detail}); {platform.ask(key)}"
    return (f"notifications: not silenced ({detail}); "
            f"`devices notifications silence {shlex.quote(key)}`, or {platform.ask(key)}")


def _describe(key, entry, line=(), window=True):
    """reservations.describe, with what this record says of a physical device: an approval an earlier reservation
    recorded that has ended, the owner's notifications, and how to take it in turn."""
    device = holds_physical(entry)
    lacking = inoperable(key, entry)
    held = ["the approval an earlier reservation recorded has ended; work on the device is refused"] \
        if device and key != FOREGROUND and approval_ended(entry) else []
    notified = _notification_state(key, entry) if device else None
    if lacking and condition(entry) != "released":
        held.append(f"this project cannot operate it: {lacking}")
    if device and condition(entry) == "orphan":
        from .upkeep import unproven
        held.append(f"not recovered by itself: {unproven(key, entry) or 'its recovery is due'}")
    recovered = (entry.get("runRecoveries") or [None])[-1] if device and condition(entry) != "released" else None
    if isinstance(recovered, dict):
        held.append(f"Queuekeeper recovered its last run at {recovered.get('at')}, since {recovered.get('proof')}")
    return reservations.describe(key, entry, line, window, held=held, notes=[notified] if notified else [],
                                 hints=[f"take it in turn with `devices take {shlex.quote(key)}`"]
                                 if device and not lacking else [])


def overdue_silences(entries, at=None):
    """What to say of each held physical device past its expected release whose silencing of the owner's
    notifications is not yet put back (vocaro/queuekeeper#174): Do Not Disturb may still be on his device after the
    time he agreed. Saying so changes nothing; Queuekeeper puts them back by itself once the grace past the expected
    release has passed (upkeep.restore_overdue), keeping the reservation held."""
    from .upkeep import grace
    at = at or datetime.now(timezone.utc)
    found = []
    for key, entry in entries.items():
        if not holds_physical(entry) or condition(entry) == "released": continue
        notifications = entry.get("notifications") or {}
        if notifications.get("restore") != "pending": continue
        deadline = moment(entry.get("expectedReleaseBy"))
        if deadline is None or deadline >= at: continue
        owner = entry.get("ownerChatID")
        restore = (f"`qk devices notifications restore {key} --owner {owner} --revision {entry.get('revision', 0)}`")
        if why := inoperable(key, entry):
            found.append(f"{key} is held by {owner} past its expected release, {entry.get('expectedReleaseBy')}, with "
                         "the owner's notifications not yet put back: Do Not Disturb may still be on his device after "
                         f"the time he agreed. This project cannot put them back: {why}, with {restore}. Tell the owner")
            continue
        if notifications.get("lastRestoreFailure"):
            then = (f"Queuekeeper could not put them back by itself ({notifications['lastRestoreFailure']}) and tries "
                    "again every ten minutes; tell the owner")
        else:
            then = (f"Queuekeeper puts them back by itself at {(deadline + timedelta(seconds=grace())).isoformat()}, "
                    "keeping the reservation held, and tells the owner")
        found.append(f"{key} is held by {owner} past its expected release, {entry.get('expectedReleaseBy')}, with "
                     "the owner's notifications not yet put back: Do Not Disturb may still be on his device after the "
                     f"time he agreed. Its holder restores them with {restore} or releases it; otherwise {then}")
    return found


def status(record, macs=None, owner=None, as_json=False):
    """Print every entry's condition (reservations.status), then each device's declaration and what each Mac reads of
    it now: this Mac's and macs', (name, SSH destination) pairs, by default the farm's. Given owner, the entries and
    overdue silencings are only those owner holds (reservations.held_by)."""
    macs = reach.farm_macs() if macs is None else macs
    # What is due by itself first, so that the entries below show what it did (upkeep).
    from . import upkeep
    for line in upkeep.upkeep(record): print(f"Put right: {line.removeprefix('devices: ')}", file=sys.stderr if as_json else sys.stdout)
    if as_json:
        value = record.load()
        found = reach.readings(macs=macs)
        names = [reach.mac_here(), *(name for name, _host in macs)]
        answer = reach.judged(value, record.path, found, names)
        print(json.dumps({"record": str(record.path), "revision": value.get("revision", 0),
                          "deferredTo": value.get(DEFERRED), **answer}, indent=2))
        return
    value = reservations.status(record, _describe, owner=owner)
    held = value["devices"] if owner is None else \
        {key: entry for key, entry in value["devices"].items() if reservations.held_by(entry, owner)}
    for line in overdue_silences(held): print(f"Overdue silencing: {line}")
    # Which Macs reach each device, and how, as each lists it now, beside what the owner declared (reach.py).
    found = reach.readings(macs=macs)
    names = [reach.mac_here(), *(name for name, _host in macs)]
    for line in reach.lines(reach.judged(value, record.path, found, names), value.get(DEFERRED)): print(line)
    imported = {item.get("sha256") for item in value.get("imports", [])}
    for legacy in sorted(glob.glob(LEGACY)):
        try:
            digest = hashlib.sha256(Path(legacy).read_bytes()).hexdigest()
        except OSError:
            continue
        if digest not in imported:
            print(f"Legacy record {legacy} has entries not imported: import it, then stop writing it")


def main(argv=None, project=None):
    # Run alone, as another Mac runs it before a dispatch, no plugin registered a platform.
    if not platforms.PLATFORMS: platforms.discover()
    argv = sys.argv[1:] if argv is None else list(argv)
    # The pass holds and runs devices by this module, so it is loaded only when it is asked for.
    if argv[:1] == ["pass"]:
        from . import device_pass
        return device_pass.main(argv[1:], project)
    parser = argparse.ArgumentParser(prog="qk devices",
                                     description="Read or change the shared device handoff record, or run a "
                                     "bounded command on a physical device it reserves.")
    commands = parser.add_subparsers(dest="action", required=True)
    reservations.add_actions(commands, status_help="every entry's condition, each device's declaration and which "
                             "Macs reach it now, and legacy records not yet imported")
    commands.choices["status"].add_argument("--json", action="store_true", help="print each device's key, declared use, "
                                            "declaration and readings as JSON, in place of the text")
    declare = commands.add_parser("declare", help="the owner's declaration of a physical device: the ways a Mac may "
                                  "reach it, in order, and what it means when no Mac does; it changes no entry")
    declare.add_argument("key")
    declare.add_argument("--by", required=True, help="who declares it: the owner")
    declare.add_argument("--reach", metavar="WAYS", help=f"the ways, in order, comma-separated: "
                         f"{', '.join(reach.WAYS)}, or both")
    declare.add_argument("--cable-on", metavar="MAC", help="the Mac its cable is expected on, by its name in the farm "
                         "or this Mac's")
    declare.add_argument("--absent", choices=reach.ABSENT, help="reached by no Mac is an error, or the device is "
                         "offline, which is no error")
    declare.add_argument("--use", choices=reach.USES, help="whether a session may take it unasked: standing, "
                         "whenever it is free, or ask, the owner first; shown, never enforced; may be given alone")
    declare.add_argument("--clear", action="store_true", help="remove the declaration and the use")
    take = commands.add_parser("take", help="wait in line for a recorded physical device, first come first served, "
                               "and reserve it; prints the entry")
    take.add_argument("key", help="the physical device's key in the device record")
    take.add_argument("--owner", default=default_owner(), help=f"the session (default: {OWNER}, else the agent session)")
    take.add_argument("--purpose", required=True)
    take.add_argument("--release-by", required=True)
    take.add_argument("--title")
    take.add_argument("--set", action="append", metavar="FIELD=JSON")
    take.add_argument("--wait", type=float, metavar="SECONDS", default=3600,
                      help="give up after waiting this long (default 3600)")
    importer = commands.add_parser("import", help="merge earlier ad hoc records, preserving every entry")
    importer.add_argument("paths", nargs="+")
    importer.add_argument("--by", required=True)
    defer = commands.add_parser("defer", help="reserve physical devices only in MAC's record, as another Mac's "
                                "record does; prints what it changed")
    target = defer.add_mutually_exclusive_group(required=True)
    target.add_argument("mac", nargs="?", help="the Mac whose record holds physical devices")
    target.add_argument("--end", action="store_true", help="hold physical devices in this record again")
    defer.add_argument("--replace", action="store_true", help="defer to MAC when the record defers to another Mac")
    notices = commands.add_parser("notifications", help="the owner's notifications on a paired device during a run: "
                                  "record his one-time setup, silence them, put them back, or record that he "
                                  f"silenced them ({'; '.join(platform.guide for platform in platforms.PLATFORMS)})")
    notice = notices.add_subparsers(dest="notifications", required=True)
    setup = notice.add_parser("setup", help="record the owner's word that he made the one-time setup KEY's platform "
                              "needs on its device, such as an iPhone's silencing and restoring shortcuts")
    setup.add_argument("key")
    setup.add_argument("--by", required=True, help="who made them: the owner")
    setup.add_argument("--at", required=True, help="when, ISO 8601 with a time zone")
    setup.add_argument("--words", help="the owner's words, quoted")
    setup.add_argument("--silence-shortcut", help="name of the device's silencing shortcut")
    setup.add_argument("--restore-shortcut", help="name of the device's restoring shortcut")
    for name, text in (("silence", "silence the notifications on your held device, as its platform can"),
                       ("restore", "put them back, when your run silenced the device"),
                       ("by-owner", "record that the owner turned Do Not Disturb on himself for your run")):
        action = notice.add_parser(name, help=text)
        action.add_argument("key")
        action.add_argument("--owner", default=default_owner(), help=f"the session (default: {OWNER}, else the "
                            "agent session)")
        action.add_argument("--revision", type=int, required=True)
        if name == "by-owner":
            action.add_argument("--by", required=True, help="who turned it on: the owner")
            action.add_argument("--at", required=True, help="when he said it was on, ISO 8601 with a time zone")
    commands.add_parser("pass", help="run COMMAND once on each physical device named, in turn, as a release's device "
                        "pass does; qk devices pass -h explains its options")
    bounded = commands.add_parser("run", usage="%(prog)s [-h] [--owner SESSION] [--revision N] [--limit SECONDS] "
                                  "[--restoration SECONDS] [--no-tests] key -- COMMAND ...",
                                  help="run COMMAND on KEY's physical device, held by the session, and stop it before "
                                  "the reservation ends; it records the run in the entry and never releases the device")
    bounded.add_argument("key")
    bounded.add_argument("--owner", default=default_owner(), help=f"the session holding KEY (default: {OWNER}, "
                         "else the agent session)")
    bounded.add_argument("--revision", type=int, help="refuse unless the entry is still at the revision the session "
                         "verified")
    bounded.add_argument("--limit", type=float, metavar="SECONDS", help="stop COMMAND after at most this long")
    bounded.add_argument("--restoration", type=float, metavar="SECONDS", default=RESTORATION,
                         help=f"time kept before the reservation ends for the session's restoration, after "
                         f"{TERMINATION}s for the run's termination (default {RESTORATION})")
    bounded.add_argument("--no-tests", action="store_true", help="let COMMAND exit 0 though it reports a test count "
                         "and ran no test; without it, such a run is unmeasured (exit 3)")
    # What follows run's -- is the command, whatever its options.
    command = None
    if argv[:1] == ["run"] and "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv)
    said = lambda text: print(text, file=sys.stderr, flush=True)
    try:
        record = Record()
        if args.action == "status":
            status(record, owner=reservations.status_owner(args), as_json=args.json)
        elif args.action == "declare":
            if args.clear and (args.reach or args.cable_on or args.absent or args.use):
                raise ValueError("--clear removes the declaration, and takes no --reach, --cable-on, --absent or "
                                 "--use")
            ways = bool(args.reach or args.cable_on or args.absent)
            if not args.clear and ways and not (args.reach and args.absent):
                raise ValueError("a declaration of ways names --reach and --absent")
            if not args.clear and not ways and not args.use:
                raise ValueError("declare --use standing|ask, or the ways: --reach and --absent")
            macs = [reach.mac_here(), *(name for name, _host in reach.farm_macs())]
            declaration = record.declare(args.key, by=args.by, clear=args.clear, cable_on=args.cable_on,
                                         absent=args.absent, macs=macs, use=args.use,
                                         reach_ways=[way.strip() for way in args.reach.split(",")] if args.reach else None)
            print(json.dumps({"key": args.key, "declaration": declaration,
                              "use": reach.use_of(record.load(), args.key)}, indent=2))
        elif args.action == "reserve":
            entry = record.reserve(args.key, owner=args.owner, revision=args.revision,
                purpose=args.purpose, release_by=args.release_by, device=args.device, title=args.title,
                details=reservations.fields(args.set), approval=reservations.given_approval(args))
            reservations.report(args.key, silence_notifications(record, args.key, owner=args.owner,
                                                                revision=entry["revision"], said=said))
        elif args.action == "take":
            if not args.owner:
                raise ValueError(f"name the session: --owner, or {OWNER}")
            use = reach.use_of(record.load(), args.key)
            said(f"devices: {reach.use_notice(args.key, use)}")
            entry = record.take(args.key, owner=args.owner, purpose=args.purpose,
                                release_by=args.release_by, timeout=args.wait, title=args.title,
                                details=reservations.fields(args.set))
            reservations.report(args.key, silence_notifications(record, args.key, owner=args.owner,
                                                                revision=entry["revision"], said=said), use=use)
        elif args.action == "release":
            # A run whose process is proven gone ends first, so that its holder releases it rather than an attended
            # recovery (vocaro/queuekeeper#230); the revision read before names the entry that recovery ended.
            entry = record.entry(args.key) or {}
            if entry.get("ownerChatID") == args.owner and entry.get("revision") == args.revision and \
                    condition(entry) == "orphan":
                from . import upkeep
                upkeep.upkeep(record, keys=[args.key], said=said)
                after = record.entry(args.key) or {}
                if condition(after) == "held" and after.get("ownerChatID") == args.owner:
                    entry, args.revision = after, after.get("revision")
            # The owner's notifications first, when the entry is still the caller's at the revision named.
            if entry.get("ownerChatID") == args.owner and entry.get("revision") == args.revision and \
                    not entry.get("activeRun"):
                args.revision = restore_notifications(record, args.key, owner=args.owner, revision=args.revision,
                                                      said=said)["revision"]
            return reservations.act(args, record)
        elif args.action == "recover":
            return reservations.act(args, record, restore=restore_for_recovery, said=said)
        elif args.action == "import":
            print("\n".join(record.import_legacy(args.paths, by=args.by)))
        elif args.action == "defer":
            if record.defer(None if args.end else args.mac, replace=args.replace):
                print(f"{record.path}: physical devices are reserved here again" if args.end else
                      f"{record.path}: physical devices are reserved in {args.mac}'s device record from now on")
        elif args.action == "notifications":
            if args.notifications == "setup":
                setup = record.notification_setup(args.key, by=args.by, at=args.at, words=args.words,
                                                  silence_shortcut=args.silence_shortcut,
                                                  restore_shortcut=args.restore_shortcut)
                print(json.dumps({"key": args.key, "setup": setup}, indent=2))
                return 0
            if not args.owner:
                raise ValueError(f"name the session: --owner, or {OWNER}")
            if args.notifications in ("silence", "restore"):
                entry = record.entry(args.key)
                require_owner(args.key, entry, args.owner)
                if entry.get("revision") != args.revision:
                    raise Stale(f"{args.key} is at revision {entry.get('revision')}, not {args.revision}; read it "
                                "again. Nothing was changed")
                if args.notifications == "silence" and (why := inoperable(args.key, entry)):
                    raise Refused(f"{why}. Nothing was changed")
                # Asked again, silence tries again unless it is done: a failed silencing is not a done one.
                act = silence_notifications if args.notifications == "silence" else restore_notifications
                entry = act(record, args.key, owner=args.owner, revision=args.revision, said=said)
            else:
                if moment(args.at) is None:
                    raise ValueError("--at is when the owner said Do Not Disturb was on, ISO 8601 with a time zone")
                entry = record.notifications(args.key, owner=args.owner, revision=args.revision,
                                             value={"silence": "owner", "by": args.by, "at": args.at,
                                                    "detail": "the owner turned Do Not Disturb on himself, and "
                                                              "turns it off"})
            reservations.report(args.key, entry)
        elif args.action == "run":
            if not command:
                raise ValueError("name the command after --: devices run KEY -- COMMAND")
            run = BoundedRun([args.key], args.owner, command, record=record, revision=args.revision,
                             limit=args.limit, restoration=args.restoration)
            said(f"devices: {reach.use_notice(args.key, reach.use_of(record.load(), args.key))}")
            # A run that starts without its notifications silenced says so, and its entry records it.
            notified = None
            if run.revisions is not None:
                notified = notification_silence(record.entry(args.key).get("notifications") or {})
                if notified not in SILENCED:
                    said(f"devices: warning: {args.key}'s notifications are not silenced ({notified}). A notification "
                         "can appear in a transcript or recording and move the screen reader's focus. Discard a run "
                         f"that picks one up. Use `devices notifications silence {shlex.quote(args.key)}` before "
                         f"recording, or {platforms.of(run.devices[args.key]).ask(args.key)}.")
            kept = []
            with processes.forwarding_signals():
                try:
                    code = watched_run(run, args.key, command, {"notifications": notified} if notified else {},
                                       said, kept=kept)
                except processes.TimedOut as error:
                    print(f"devices: {error}; {args.key} stays reserved", file=sys.stderr)
                    return TIMED_OUT
                except Unmeasured:
                    print(f"devices: the run is unmeasured; {args.key} stays reserved", file=sys.stderr)
                    return UNMEASURED
            print(f"devices: {command[0]} exited with status {code}; {args.key} stays reserved", file=sys.stderr)
            # A test run whose selection matched no test passes nothing (vocaro/queuekeeper#100).
            empty = no_tests(kept[-1]) if code == 0 and kept and not args.no_tests else None
            if empty:
                print(f"devices: unmeasured: {empty}, so its selection matched no test and its status 0 measures "
                      f"nothing; check the selection, such as -only-testing:, or pass --no-tests to a run meant to "
                      f"select none", file=sys.stderr)
                return UNMEASURED
            # A build tool that could not put the tests on the device may still end in success.
            unran = platforms.of(run.devices[args.key]).unran(kept[-1]) if code == 0 and kept else None
            if unran:
                print(f"devices: unmeasured: {unran}, so its status 0 measures nothing on {args.key}", file=sys.stderr)
                return UNMEASURED
            # A command a signal ended has a negative status; a shell reports it as 128 plus the signal.
            return 128 - code if code < 0 else code
        else:
            return reservations.act(args, record)
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"devices: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
