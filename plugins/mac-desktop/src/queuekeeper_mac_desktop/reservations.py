"""One record of reservations on a Mac, changed only under its lock: who holds what, and until when.

An entry reserves one thing for one session at a time. This module's own entry is mac-foreground, a Mac's screen,
keyboard, pointer, focus and speech. A plugin adds entries of its own kinds to the same record by building on
Record, as the mobile plugin does for physical devices and simulator pools (queuekeeper_mobile.devices).

`qk devices` is the record's command line, and this module's main is its part for every entry: path, status, show,
reserve, take, update, release, check and recover. A project that lists only a plugin built on this one, such as
Unity, has it for its foreground; the mobile plugin adds its devices' actions to it (add_actions, act).

The record lives in the account's Application Support directory, found independently of HOME
and TMPDIR so that every session finds the same one. A change takes an exclusive lock, reads the
record fresh, refuses unless the entry is still at the revision the caller read, and replaces the
file whole. The lock covers one change, never a reservation, and the kernel drops it with its
process. Like a heavy-work guard, an entry is never released by a deadline or a vanished process:
an active run whose recorded process is gone is an orphan, kept for attended recovery here. A plugin may end such a
run by itself where it can prove the run gone, keeping the reservation held, as the mobile plugin does for a physical
device's (queuekeeper_mobile.upkeep).

The mac-foreground entry names no device and records no approval (owner's decision, 2026-11-06,
historical issue 207): the record schedules it, one holder at a time, and its expected release
is its window. On this Mac, the owner's workstation, a session agrees the window with the owner
first and reserves it for that window; foreground actions are refused once the expected release
has passed. Another Mac is not a workstation: queuekeeper reserves its entry for each run without
asking (foreground.slot), and a run there may outlast its expected release. Foreground drivers
call require_foreground before acting; release waits for the processes the session recorded as
its own, and says whether the previous frontmost app was restored.

A record that names another Mac under DEFERRED is another Mac's: every run sent there makes it so
(offload_host.defer_devices), and what it defers to that Mac's record is the plugin's to say. It says nothing
of the Mac's foreground: whether queuekeeper takes that for a run is the Mac's own setting (takes_foreground).
"""
import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import pwd
import shlex
import subprocess
import sys
import time

from queuekeeper import offload_host, processes
from queuekeeper.config import TOOLKIT_ROOT
from queuekeeper.resources import process_start

SCHEMA = 1
OVERRIDE = "QUEUEKEEPER_DEVICE_RECORD"
ABOUT = ("Device reservations on this Mac. Change entries only through "
         "`qk devices`.")
# The Mac whose record holds physical devices, in a record that defers them to it: another Mac's.
DEFERRED = "physicalDevicesRecordedOn"
# Written only by the record's own operations, which say who changed ownership and why.
MANAGED = {"revision", "ownerChatID", "lastOwnerChatID", "previousLease", "recovery", "importedFrom",
           "importedVersions", "uncertainReason", "hostProcessStart", "approval", "ownedProcesses", "frontmost",
           "launchedApps", "appsQuit", "openedWindows", "notifications", "runRecoveries", "runRecoveryFailed",
           "automaticRecovery", offload_host.PHYSICAL_DEVICE}
# Sessions waiting in line for an entry, by its key, kept beside the entries.
QUEUES = "queues"
# Seconds between looks at an entry while `take` waits for it.
POLL = 10
# The owner's screen, keyboard, pointer, focus and speech, held like a device.
FOREGROUND = "mac-foreground"
# What a session does before it uses the owner's screen; take_command is how.
AGREED = "agree a window with the owner, then reserve it until the window ends"
# The session a foreground driver acts for, as its reservation names it.
OWNER = offload_host.OWNER
# How a foreground release left the frontmost app: restored, or no longer the session's to restore.
FRONTMOST = ("restored", "not-ours")
# Seconds a bounded run keeps before its reservation ends for its own end once its bound expires:
# supervision's wait for descendants that outlive the command, then its SIGTERM, settling and
# SIGKILL waits (processes.py).
TERMINATION = processes.LINGER + processes.KILL_AFTER + processes.SETTLE_WAIT + processes.KILL_WAIT
# Seconds it keeps after that, unless the caller names its own, for the session's restoration queries.
RESTORATION = 60
# Seconds below which a bounded run is refused as too short to start.
MINIMUM = 30


class Refused(RuntimeError):
    """The record refused a change; nothing was written."""


class Stale(Refused):
    """The entry changed after the caller read it."""


def default_path():
    """The account's record. A HOME or TMPDIR private to one session must not start another."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if sys.platform == "darwin":
        return home / "Library/Application Support/queuekeeper/device-handoff.json"
    return home / ".local/state/queuekeeper/device-handoff.json"


def record_path():
    """QUEUEKEEPER_DEVICE_RECORD names an isolated record for tests; sessions use the default."""
    return Path(os.environ[OVERRIDE]) if os.environ.get(OVERRIDE) else default_path()


def restart_emptied(path):
    path = Path(os.path.abspath(path))
    for candidate in (path, path.resolve()):
        for root in (Path("/tmp"), Path("/private/tmp")):
            if candidate == root or root in candidate.parents:
                return True
    return False


# The session a reservation names unless the caller names one.
default_owner = offload_host.default_owner


def take_command(owner=None):
    """The command that reserves mac-foreground for a window the owner agreed to."""
    return (f"qk devices take {FOREGROUND} --owner {shlex.quote(owner) if owner else 'SESSION'} --purpose 'WHAT FOR' "
            "--release-by END_OF_WINDOW")


def approval_refusal(key):
    return ValueError(f"a reservation of {key} records no approval: the record only schedules it, and the owner's "
                      "agreement is between the session and the owner (owner's decision, 2026-11-06). Reserve it "
                      f"without --approved-*, until the end of the window agreed for {key}. Nothing was changed")


def now():
    return datetime.now(timezone.utc).isoformat()


def moment(value):
    """A time-zone-aware time from ISO 8601 text, or None."""
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo else None


def condition(entry):
    """released, held, active, orphan or uncertain. Reading a condition never changes an entry."""
    return offload_host.reservation_condition(entry, lambda pid, start: "active" if runs(pid, start) else "orphan")


def identity(entry):
    """What tells one holding of an entry from the next, which an owner's name alone does not: when it was
    reserved and the process recorded as its run."""
    return (entry.get("reservedAt"), entry.get("hostProcessIdentifier"), entry.get("hostProcessStart"))


def approval_ended(entry):
    """Whether the approval an older entry recorded has ended; an entry without one has none to end. No
    reservation records one since 2026-11-06."""
    if not entry.get("approval"):
        return False
    until = entry["approval"].get("until")
    if until == "released":
        return False
    deadline = moment(until)
    return deadline is None or deadline <= datetime.now(timezone.utc)


def window_ended(entry):
    """Whether an entry's expected release, the window it was reserved for, has passed or is unreadable."""
    deadline = moment(entry.get("expectedReleaseBy"))
    return deadline is None or deadline <= datetime.now(timezone.utc)


def require_window(key, entry):
    """Refuse work on key under an older reservation whose recorded approval has ended.

    An ended window releases nothing: the session stops, restores and releases."""
    if approval_ended(entry):
        until = (entry.get("approval") or {}).get("until")
        raise Refused(f"the owner's approval of {key} ended at {until}; stop, restore the owner's settings and "
                      "release")
    return entry


def foreground_window(owner, record=None):
    """The window owner holds this Mac's foreground for, as WindowWait reads one, or None: the expected release of
    the mac-foreground entry owner holds, which is the end of the window agreed with the owner, and what a run keeps
    before it for its own end and the restoration after it. None on a Mac that takes foreground work by itself,
    where queuekeeper holds the entry for each run and the run may outlast its expected release (takes_foreground),
    and for an entry without an expected release (vocaro/queuekeeper#362)."""
    if not owner or takes_foreground(): return None
    entry = (record or Record()).load()["devices"].get(FOREGROUND)
    if entry is None or condition(entry) not in ("held", "active") or entry.get("ownerChatID") != owner: return None
    deadline = moment(entry.get("expectedReleaseBy"))
    if deadline is None: return None
    return {"devices": [FOREGROUND], "until": deadline.isoformat(), "cleanupSeconds": TERMINATION + RESTORATION,
            "budgetSeconds": None, "unrecorded": "Nothing ran",
            # No bounded run enforces it, so a run without an estimate does not start after the last start either.
            "bounded": False}


class WindowWait:
    """How long work in a window the session holds, on devices or this Mac's foreground, may wait for admission
    (historical issue 292, vocaro/queuekeeper#362): until the last start that leaves room for cleanup and the
    larger of the measured time and budget. A diagnostic without an estimate leaves room for the shortest bounded
    run. unrecorded says what a run that never started left unrecorded, as its window says."""

    def __init__(self, window, measured=None, *, budget=None):
        self.window, self.measured, self.limited = window, measured, False
        self.budget = budget
        self.estimate = max(measured or 0, budget or 0) if measured is not None or budget is not None else None
        needs = max(MINIMUM, self.estimate or 0) + window["cleanupSeconds"]
        self.latest = moment(window["until"]) - timedelta(seconds=needs)
        self.unrecorded = window.get("unrecorded", "No device result was recorded")

    def left(self):
        """Seconds until the last start, below zero once it has passed."""
        return (self.latest - datetime.now(timezone.utc)).total_seconds()

    def seconds(self, timeout):
        """timeout, or the shorter time left to wait."""
        left = max(self.left(), 0)
        if left < timeout: self.limited = True
        return min(timeout, left)

    def __str__(self):
        if self.budget is not None and self.estimate == self.budget:
            run = f"its full-pass budget of {self.budget:.0f}s"
        elif self.measured is not None:
            run = f"its measured {self.measured:.0f}s"
        else:
            run = f"no measured run of it, so the shortest bounded run, {MINIMUM}s"
        return (f"the window on {' and '.join(self.window['devices'])} ends {self.window['until']}, and the last start "
                f"that can finish within it is {self.latest.isoformat()}: {run}, and "
                f"{self.window['cleanupSeconds']:g}s kept for cleanup")


def window_wait(name, window, measured=None, *, budget=None):
    """name's WindowWait in window, after saying its last safe start while there is time before it, or None
    without a window."""
    if window is None: return None
    waiting = WindowWait(window, measured, budget=budget)
    if waiting.left() > 0:
        print(f"queuekeeper: {name} waits for admission at most until {waiting.latest.isoformat()}: {waiting}",
              file=sys.stderr, flush=True)
    return waiting


def runs(pid, start):
    """Whether the process a record names by pid and start may still run as itself. A start read in another time zone
    than it was recorded in counts (offload_host.same_start): a holder kept does no harm."""
    return offload_host.same_start(start, process_start(pid)) is not False


def running(entry):
    """The processes an entry records as its own that still run with their recorded start."""
    return [item for item in entry.get("ownedProcesses", [])
            if isinstance(item, dict) and item.get("start") and runs(item.get("pid"), item["start"])]


def carriers(owner):
    """The PIDs of this account's processes, other than this one, whose environment names owner as the session they
    act for (OWNER), as foreground.slot sets it for a run's every command; None when the environments cannot be
    read. `ps -E` shows an account's own processes' environments after their command lines."""
    plain = offload_host.listing(["ps", "-axww", "-o", "pid=,command="])
    shown = offload_host.listing(["ps", "-E", "-axww", "-o", "pid=,command="])
    if plain is None or shown is None: return None

    def lines(text):
        found = {}
        for line in text.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit(): found[int(pid)] = command
        return found
    commands, environments, marker, found = lines(plain), lines(shown), f"{OWNER}={owner}", []
    # A listing that failed is empty, not a proof that nothing carries the lease: each must show this process.
    if os.getpid() not in commands or os.getpid() not in environments: return None
    for pid, text in environments.items():
        if pid == os.getpid(): continue
        # Only what follows the command line is its environment: a command's own words may name the owner.
        environment = text[len(commands[pid]):] if pid in commands and text.startswith(commands[pid]) else text
        at = environment.find(f" {marker}")
        while at >= 0:
            end = at + 1 + len(marker)
            if end == len(environment) or environment[end] == " ":
                found.append(pid)
                break
            at = environment.find(f" {marker}", end)
    return found


def abandoned(entry):
    """Why the work of the run that holds entry, another Mac's mac-foreground, is not proven to have stopped, or None
    when it is: what an automatic recovery needs before it puts back what the run changed (foreground.recover).

    The run was queuekeeper's own (foreground.slot, whose owner names its process on this Mac), on a Mac whose
    settings say it takes foreground work; its process has ended, or its PID names another process; no process it
    recorded as its own runs; no process of the account still carries its lease in QUEUEKEEPER_DEVICE_OWNER; nothing
    but a restoration a plugin can verify left it uncertain; and no earlier automatic recovery of it failed. A
    session's own reservation, on a workstation within the owner's window, is never recovered by itself."""
    if not takes_foreground():
        return "this Mac is a workstation, whose foreground only the session that reserved it or the owner recovers"
    pid, start, owner = entry.get("hostProcessIdentifier"), entry.get("hostProcessStart"), entry.get("ownerChatID")
    if not entry.get("activeRun") or type(pid) is not int or pid <= 0 or not isinstance(start, str):
        return "it records no run whose process can be checked"
    if owner != f"queuekeeper {pid} on {offload_host.mac_name()}":
        return f"it is held by {owner}, not by a queuekeeper run on this Mac"
    if entry.get("uncertainReason") or entry.get("state") == "restoration-unverified":
        return f"its uncertainty is not only a restoration: {entry.get('uncertainReason') or entry.get('state')}"
    claim = entry.get("automaticRecovery")
    if isinstance(claim, dict) and tuple(claim.get("identity") or ()) == identity(entry):
        if claim.get("failed"):
            return f"its automatic recovery failed: {claim['failed']}"
        if recovering(entry) is not None:
            return f"process {claim.get('pid')} is recovering it"
        return f"its automatic recovery by process {claim.get('pid')} ended without a result"
    if runs(pid, start):
        return f"its run's process {pid} still runs"
    alive = running(entry)
    if alive:
        return f"its own processes {', '.join(str(item['pid']) for item in alive)} still run"
    found = carriers(owner)
    if found is None:
        return "the processes' environments could not be read, so whether any still works for it is not known"
    if found:
        return f"process{'es' if len(found) > 1 else ''} {', '.join(map(str, sorted(found)))} still carry its lease"
    return None


def recovering(entry):
    """The PID of a live process recovering entry by itself (Record.claim_recovery), or None."""
    claim = entry.get("automaticRecovery") if isinstance(entry, dict) else None
    if not isinstance(claim, dict) or claim.get("failed") or tuple(claim.get("identity") or ()) != identity(entry):
        return None
    pid, start = claim.get("pid"), claim.get("start")
    return pid if type(pid) is int and pid > 0 and isinstance(start, str) and runs(pid, start) else None


def waiting(record, key):
    """The sessions in line for key whose waiting process still runs, first first."""
    candidates = [item for item in record.get(QUEUES, {}).get(key, [])
                  if isinstance(item, dict) and item.get("start") and type(item.get("pid")) is int and item["pid"] > 0]
    if key == FOREGROUND and candidates:
        # An unread process is not proof that its request has ended. The remote
        # foreground report uses the same census and PID/start identity.
        listed = offload_host.census([item["pid"] for item in candidates])
        return [item for item in candidates if offload_host.process_state(item, listed) != "ended"]
    return [item for item in candidates if runs(item["pid"], item["start"])]


def require_owner(key, entry, owner):
    """Refuse unless entry, key's, is held by owner: held, active, orphaned or uncertain."""
    if entry is None:
        raise Refused(f"{key} has no entry; nothing was changed")
    if entry.get("ownerChatID") != owner or entry.get("state") == "released":
        raise Refused(f"{key} is not held by {owner} (owner {entry.get('ownerChatID')}, state "
                      f"{entry.get('state')}); nothing was changed")


class Record:
    def __init__(self, path=None, timeout=30):
        self.path = Path(os.path.abspath(path or record_path()))
        if restart_emptied(self.path):
            raise ValueError(f"{self.path} is emptied by a restart; the device record is {default_path()}")
        self.lock = self.path.with_name(self.path.name + ".lock")
        self.timeout = timeout

    def load(self):
        """The record as last replaced. Reading needs no lock: every change replaces the file whole."""
        try:
            value = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"vocaroDeviceHandoff": SCHEMA, "about": ABOUT, "revision": 0, "devices": {}, "imports": []}
        except ValueError as error:
            raise Refused(f"{self.path} cannot be read ({error}); nothing was changed") from error
        if not isinstance(value, dict) or value.get("vocaroDeviceHandoff") != SCHEMA or not isinstance(value.get("devices"), dict):
            raise Refused(f"{self.path} is not a version {SCHEMA} device record; nothing was changed")
        return value

    def entry(self, key):
        return self.load()["devices"].get(key)

    # Persistence. The lock and the replacement are the host program's (offload_host.record_lock and
    # replace_record), which the standalone reaper takes too, so that there is one of each.

    @contextlib.contextmanager
    def locked(self):
        """Hold the record's lock, for a check and what no other session's change may overtake; read with load().
        It is not reentrant: inside it, call no operation that changes the record."""
        busy = lambda lock, seconds: TimeoutError(f"{lock} stayed locked for {seconds}s; nothing was changed")
        with offload_host.record_lock(self.path, self.timeout, busy):
            yield

    @contextlib.contextmanager
    def transaction(self):
        """The whole record, read fresh under its lock, for bookkeeping that spans entries or is kept beside them:
        yields (record, write). Nothing is written unless write() is called, within the block; it replaces the file
        with record. An entry that changes must advance its own revision, and none may be removed, so that a session
        holding the former revision is refused."""
        with self.locked():
            record = self.load()
            read, inside = json.dumps(record["devices"]), [True]

            def write():
                if not inside:
                    raise RuntimeError("the record's lock was let go; nothing was changed")
                for key, entry in json.loads(read).items():
                    found = record["devices"].get(key)
                    if found != entry and (found is None or found.get("revision", 0) <= entry.get("revision", 0)):
                        raise Refused(f"{key} changed without advancing its revision; nothing was changed")
                offload_host.replace_record(record, self.path)
            try:
                yield record, write
            finally:
                inside.clear()

    def modify(self, key, revision, change):
        """Change one entry, refused with Stale unless it is still at revision, the one the caller read, 0 for no
        entry. change(entry, record), given the entry or None, returns the entry to write, or raises to write
        nothing; it checks ownership itself (require_owner). What it changes beside the entries of record is written
        too. The revision is this operation's: any change returns is replaced. Returns the entry written."""
        with self.locked():
            record = self.load()
            current = record["devices"].get(key)
            found = current.get("revision", 0) if current is not None else 0
            if found != revision:
                raise Stale(f"{key} is at revision {found}, not {revision}; read it again. Nothing was changed")
            entry = self.classify(current, change(current, record))
            entry.pop("revision", None)
            record["devices"][key] = {"revision": found + 1, **entry}
            offload_host.replace_record(record, self.path)
            return record["devices"][key]

    def reserve(self, key, *, owner, revision, purpose, release_by, device=None, title=None, details=None,
                approval=None):
        """Claim a released or new entry. The previous lease is kept, one generation deep.

        No reservation records an approval: approval names the --approved-* options only to refuse them."""
        details = dict(details or {})
        if not owner or not purpose:
            raise ValueError("a reservation names its owner and purpose")
        if MANAGED & details.keys():
            raise ValueError(f"the record writes {', '.join(sorted(MANAGED & details.keys()))} itself")
        deadline = moment(release_by)
        if deadline is None or deadline <= datetime.now(timezone.utc):
            raise ValueError("the expected release must be a future ISO 8601 time with a time zone")
        if device is not None: self.check_device(device)
        if key == FOREGROUND and device is not None:
            raise ValueError(f"{FOREGROUND} names no device: it is the owner's screen, keyboard, pointer, focus and speech. "
                             f"Reserve it without --device: `{take_command(owner)}`. Nothing was changed")
        if approval is not None:
            raise approval_refusal(key)
        json.dumps(details)

        def change(current, record):
            if offload_host.maintenance_pending():
                raise Refused("this Mac has a pending farm restart")
            if current is not None and condition(current) != "released":
                raise Refused(f"{key} is {condition(current)} by {current.get('ownerChatID')}; obtain its "
                              "release or attended recovery first. Nothing was changed")
            identifier = device or (current or {}).get("device")
            self.check_placement(key, identifier, record)
            # The entry being reserved: the released one, unless the reservation names another device.
            claimed = current if current and identifier == current.get("device") else {"device": identifier}
            if why := self.cannot_operate(key, self.classify(current, dict(claimed))):
                raise Refused(f"{why}. Nothing was changed")
            line = waiting(record, key)
            if line and line[0]["owner"] != owner:
                raise Refused(f"{len(line)} waiting for {key}, first {line[0]['owner']} for {line[0].get('purpose')}; "
                              f"wait your turn with `devices take {key}`. Nothing was changed")
            if line:
                record[QUEUES][key] = line[1:]
            for other, entry in record["devices"].items():
                same = isinstance(entry.get("device"), str) and identifier and entry["device"].upper() == identifier.upper()
                if other != key and same and condition(entry) != "released":
                    raise Refused(f"the same device is {condition(entry)} as {other}; nothing was changed")
            entry = {**details, "device": identifier, "ownerChatID": owner, "ownerChatTitle": title,
                     "state": "reserved", "activeRun": False, "purpose": purpose, "reservedAt": now(),
                     "expectedReleaseBy": release_by}
            if current is not None:
                entry["previousLease"] = {name: value for name, value in current.items() if name != "previousLease"}
            return {name: value for name, value in entry.items() if value is not None}
        return self.modify(key, revision, change)

    def _line(self, key, change):
        """Change key's queue under the lock, writing the record only when it changed."""
        with self.locked():
            record = self.load()
            before = record.get(QUEUES, {}).get(key, [])
            after = change(waiting(record, key))
            if after != before:
                queues = record.setdefault(QUEUES, {})
                if after: queues[key] = after
                else: queues.pop(key, None)
                offload_host.replace_record(record, self.path)
            return after

    def join(self, key, *, owner, purpose, pid=None):
        """Put owner at the end of key's line, waiting as pid, by default this process; its place."""
        pid = os.getpid() if pid is None else pid
        start = process_start(pid)
        if start is None:
            raise Refused(f"process {pid} is not running; nothing was changed")

        def change(line):
            if any(item["owner"] == owner for item in line):
                raise Refused(f"{owner} already waits for {key}; nothing was changed")
            return [*line, {"owner": owner, "purpose": purpose, "pid": pid, "start": start, "joinedAt": now()}]
        return len(self._line(key, change))

    def leave(self, key, *, owner):
        """Take owner out of key's line, if it is there."""
        self._line(key, lambda line: [item for item in line if item["owner"] != owner])

    def takeable(self, value, key):
        """key's entry in the record value, empty when it was never reserved, or a refusal when take cannot reserve
        it. This record's own is mac-foreground; a plugin with entries of its own kinds adds those."""
        if key != FOREGROUND:
            raise Refused(f"`devices take` reserves only {FOREGROUND} here: no plugin of this project takes {key}. "
                          "Nothing was changed")
        return value["devices"].get(key) or {}

    def put_right(self, key, value, said):
        """Put right what a plugin can prove due for key's entry in value while take waits; nothing here."""

    def unproven(self, key, entry):
        """Why key's orphaned entry is left for attended recovery, when a plugin can say; None here."""

    def take(self, key, *, owner, purpose, release_by, timeout, title=None, details=None, poll=POLL, said=None):
        """Reserve key in turn, first come first served, waiting up to timeout seconds in its line.

        A take names no device: mac-foreground has none, and a physical device's entry already records it, from its
        first reservation. An orphaned or uncertain entry needs attended recovery; waiting leaves the line on any end."""
        self.takeable(self.load(), key)
        said = said or (lambda text: print(text, file=sys.stderr, flush=True))
        place = self.join(key, owner=owner, purpose=purpose)
        said(f"devices: {owner} waits for {key}, place {place} in line")
        deadline, announced = time.monotonic() + timeout, None
        try:
            while True:
                value = self.load()
                entry = self.takeable(value, key)
                state = condition(entry) if entry else "released"
                line = waiting(value, key)
                if state == "released" and line and line[0]["owner"] == owner:
                    try:
                        return self.reserve(key, owner=owner, revision=entry.get("revision", 0), purpose=purpose,
                                            release_by=release_by, title=title, details=details)
                    except Stale:
                        continue
                # What is due by itself is put right while waiting.
                self.put_right(key, value, said)
                if (self.entry(key) or {}).get("revision") != entry.get("revision"): continue
                if state in ("orphan", "uncertain"):
                    why = self.unproven(key, entry) if state == "orphan" else entry.get("uncertainReason")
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

    def update(self, key, *, owner, revision, own=(), launched=(), **changes):
        """Change the caller's own held entry. An active run names the process whose end ends it.

        own adds running processes, by PID, that the entry's release then waits for; launched adds the
        bundle identifiers of apps the session launched on its device, which its release says it quit."""
        if MANAGED & changes.keys():
            raise ValueError(f"the record writes {', '.join(sorted(MANAGED & changes.keys()))} itself")
        if changes.get("state") == "released":
            raise ValueError("release with release(), which records the outcome and restoration")
        if "uncertain" in changes and not changes["uncertain"]:
            raise ValueError("uncertainty ends only by release or recovery, which record the verification")
        if changes.get("activeRun") and "hostProcessIdentifier" not in changes:
            raise ValueError("an active run records hostProcessIdentifier, the process whose end ends it")
        if changes.get("hostProcessIdentifier") is not None:
            changes["hostProcessStart"] = process_start(changes["hostProcessIdentifier"])
            if changes["hostProcessStart"] is None:
                raise Refused("the run's process is not running; record its terminal result instead")
        owned = []
        for pid in own:
            start = process_start(pid) if type(pid) is int and pid > 0 else None
            if start is None:
                raise Refused(f"process {pid} is not running; nothing was changed")
            owned.append({"pid": pid, "start": start})
        json.dumps(changes)

        def change(current, record):
            require_owner(key, current, owner)
            self.check_placement(key, changes.get("device"), record)
            entry = {**current, **changes}
            if owned:
                entry["ownedProcesses"] = [*current.get("ownedProcesses", []), *owned]
            if launched:
                entry["launchedApps"] = list(dict.fromkeys([*current.get("launchedApps", []), *launched]))
                # An app the session says it launched is the session's to account for, even one queuekeeper opened too.
                said = entry.get("notifications") or {}
                if set(launched) & set(said.get("opened", [])):
                    entry["notifications"] = {**said, "opened": [app for app in said["opened"] if app not in launched]}
            return entry
        return self.modify(key, revision, change)

    def record_window(self, *, owner, revision, pid, start, token):
        """Record a creator-supplied window token on precisely the foreground lease the creator used."""
        if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start.strip():
            raise ValueError("a window record needs the application's positive PID and process start")
        if not isinstance(token, str) or not token.strip() or not token.isprintable():
            raise ValueError("a window record needs a nonempty, printable window token from the creator")
        window = {"pid": pid, "start": start, "token": token}

        def change(current, _record):
            _require_foreground(owner, current)
            if not runs(pid, start):
                raise Refused(f"the application at PID {pid} no longer has the recorded process start")
            windows = current.get("openedWindows", [])
            if window not in windows:
                windows = [*windows, window]
            return {**current, "openedWindows": windows}
        return self.modify(FOREGROUND, revision, change)

    def release(self, key, *, owner, revision, outcome, restoration, frontmost=None, apps_quit=None):
        """Release the caller's own entry with its terminal outcome and restoration checks.

        It waits for the processes the entry records as its own. Releasing mac-foreground also says
        whether the previous frontmost app was restored or the foreground was no longer the session's.
        An entry that records apps the session launched says how they were quit (apps_quit).
        Explicit unresolved uncertainty requires attended recover(), even when no live PID is known."""
        if not outcome or not restoration:
            raise ValueError("a release records the terminal outcome and the restoration checks")
        if key == FOREGROUND and frontmost not in FRONTMOST:
            raise ValueError(f"releasing {FOREGROUND} records frontmost: restored, or not-ours when the session "
                             "no longer owned the foreground")
        if frontmost is not None and frontmost not in FRONTMOST:
            raise ValueError(f"frontmost is one of {', '.join(FRONTMOST)}")

        def change(current, _record):
            require_owner(key, current, owner)
            if current.get("activeRun"):
                raise Refused(f"{key} has an active run; record its confirmed terminal result first. "
                              "Nothing was changed")
            if current.get("uncertain"):
                raise Refused(f"{key} has unresolved uncertainty: "
                              f"{current.get('uncertainReason') or 'termination is not verified'}. "
                              "Use attended recovery after verifying the work stopped. Nothing was changed")
            alive = running(current)
            if alive:
                raise Refused(f"{key}'s own processes {', '.join(str(item['pid']) for item in alive)} are still "
                              "running; quit them first. Nothing was changed")
            opened = (current.get("notifications") or {}).get("opened", [])
            theirs = [app for app in current.get("launchedApps", []) if app not in opened]
            if theirs and not apps_quit:
                raise Refused(f"{key} records launched apps {', '.join(theirs)}: quit them on the "
                              "device and say how (--apps-quit). Nothing was changed")
            if (current.get("notifications") or {}).get("restore") == "pending":
                raise Refused(self.cannot_restore(key, current) or (
                    f"{key}'s run silenced the owner's notifications, which are not yet put back: "
                    f"`devices release` runs the restoring shortcut first, as `devices notifications "
                    f"restore {key}` does. Nothing was changed"))
            entry = {name: value for name, value in current.items() if name not in ("uncertain", "uncertainReason")}
            entry.update({"state": "released", "activeRun": False, "ownerChatID": None,
                          "lastOwnerChatID": owner, "releasedAt": now(), "run": outcome,
                          "restoration": restoration})
            if frontmost is not None:
                entry["frontmost"] = frontmost
            if apps_quit:
                entry["appsQuit"] = apps_quit
            return entry
        return self.modify(key, revision, change)

    def recover(self, key, *, by, revision, verified, unchecked=None, users=None, notifications=None):
        """Attended recovery of an entry whose owner cannot release it, once its work has stopped.

        A physical device whose run went to another Mac waits for a check there too (check_elsewhere), which
        unchecked and users are for. notifications, what was done to put the owner's notifications back, joins
        the entry's notifications."""
        if not by or not verified:
            raise ValueError("recovery records who verified the device and what they verified")
        checked = self.check_elsewhere(key, revision, unchecked, users)

        def change(current, _record):
            state = condition(current) if current is not None else "absent"
            if state in ("absent", "released"):
                raise Refused(f"{key} is {state}; there is nothing to recover")
            if state == "active":
                raise Refused(f"{key}'s run process {current.get('hostProcessIdentifier')} is still running; "
                              "recovery waits for it. Nothing was changed")
            alive = running(current)
            if alive:
                raise Refused(f"{key}'s own processes {', '.join(str(item['pid']) for item in alive)} are still "
                              "running; recovery waits for them. Nothing was changed")
            if (current.get("notifications") or {}).get("restore") == "pending" and \
                    (why := self.cannot_restore(key, current)):
                raise Refused(why)
            entry = {name: value for name, value in current.items() if name not in ("uncertain", "uncertainReason")}
            entry.update({"state": "released", "activeRun": False, "ownerChatID": None,
                          "lastOwnerChatID": current.get("ownerChatID"), "releasedAt": now(),
                          "recovery": {"by": by, "at": now(), "verified": verified, "condition": state,
                                       "state": current.get("state"),
                                       "uncertainReason": current.get("uncertainReason"),
                                       **({"offload": checked} if checked else {})}})
            if notifications:
                entry["notifications"] = {**current.get("notifications", {}), **notifications}
            return entry
        return self.modify(key, revision, change)

    def claim_recovery(self, key, *, revision, by):
        """Mark key's entry, at revision, as being recovered by this process, so that no other recovers it at the same
        time and every step of the recovery can check that the entry is still the one it claimed. The caller has
        found, by abandoned, that the run's work stopped at revision, which the record checks; abandoned's listings
        are not repeated under the record's lock, which every other change waits for."""
        def change(current, _record):
            if current is None or condition(current) not in ("orphan", "uncertain"):
                raise Refused(f"{key} is {condition(current) if current else 'absent'}, not left by a run; "
                              "nothing was changed")
            return {**current, "automaticRecovery": {"by": by, "pid": os.getpid(), "start": process_start(os.getpid()),
                                                     "at": now(), "identity": list(identity(current))}}
        return self.modify(key, revision, change)

    def recovery_failed(self, key, *, revision, reason):
        """Record on key's entry, at revision, that this process's automatic recovery of it could not put back and
        verify what the run left, so that nothing tries it by itself again: attended recovery follows."""
        def change(current, _record):
            claim = (current or {}).get("automaticRecovery") or {}
            if claim.get("pid") != os.getpid():
                raise Refused(f"{key} is not being recovered by this process; nothing was changed")
            return {**current, "automaticRecovery": {**claim, "failed": reason, "failedAt": now()}}
        return self.modify(key, revision, change)

    # What a subclass says of the entries of its own kinds.

    def check_device(self, device):
        """Refuse a device identifier this record does not take. This record, which knows no devices, takes any."""

    def check_placement(self, key, identifier, record):
        """Refuse, under the lock, an entry for identifier that belongs in another Mac's record. This record refuses
        none."""

    def check_elsewhere(self, key, revision, unchecked, users):
        """For a recovery of a physical device whose run went to another Mac: that host's check, made before the lock
        for the entry's recovery to record, or a refusal while something there may still use the device. None for any
        other entry, and for one that recovery refuses anyway, which it then does under the lock.

        Whether the entry holds a physical device is the record's own word (holds_physical), so a project that leaves
        out the device's platform plugin checks too (vocaro/queuekeeper#658)."""
        current = self.entry(key)
        run = (current or {}).get("run")
        host = run.get("host") if isinstance(run, dict) else None
        if not host or not self.holds_physical(current) or current.get("revision") != revision or \
                condition(current) in ("released", "active") or running(current):
            return None
        if unchecked:
            return {"host": host, "unchecked": unchecked}
        if users is None:
            from queuekeeper.remote import device_users as users
        since = moment(run.get("startedAt"))
        try:
            still = users(host, current["device"], since.timestamp() if since else None)
        except RuntimeError as error:
            raise Refused(f"{key}'s run went to {host}, which could not be checked: {error}. Recovery waits for it, "
                          "or records why it cannot be checked (--offload-unchecked). Nothing was changed") from None
        if still:
            raise Refused(f"{key}'s run went to {host}, where these may still use its device; recovery waits for "
                          "them. Nothing was changed:\n  " + "\n  ".join(still))
        return {"host": host, "checkedAt": now()}

    def holds_physical(self, entry):
        """Whether entry records a physical device, whether or not anything here can operate it."""
        return offload_host.physical_device_entry(entry)

    def cannot_operate(self, key, entry):
        """Why nothing in this project can operate the physical device entry records, which refuses its reservation,
        or None when something can, or it records none (vocaro/queuekeeper#664). This record operates no devices, so
        it refuses every physical one, as it refuses to put back what a run silenced on one (cannot_restore): a
        reservation would only keep the device from a project that can use it."""
        if not self.holds_physical(entry): return None
        return (f"{key} records the physical device {entry['device']}, and this project has no plugin that can operate "
                "it: add the device's platform plugin to \"plugins\" in its queuekeeper.json, or run this from a "
                "project that has it")

    def cannot_restore(self, key, entry):
        """Why nothing in this project can put back the owner's notifications that key's run silenced, or None when
        something can. This record, which operates no devices, cannot."""
        return (f"{key}'s run silenced the owner's notifications, which are not yet put back, and this project has no "
                "plugin that can put them back: add the device's platform plugin to \"plugins\" in its "
                "queuekeeper.json, or run this from a project that has it. Nothing was changed")

    def classify(self, current, entry):
        """entry as every change writes it, after current, the entry it replaces or None."""
        return entry


def takes_foreground():
    """Whether this Mac's foreground is queuekeeper's to take for a run, without a window agreed beforehand: its own
    settings say it takes foreground work (takes.foreground in its mac-settings.json, offload_host.mac_settings),
    on whichever Mac that is, the one a command starts on included (the owner's decision, 2026-11-17,
    vocaro/queuekeeper#211). Settings that do not say, or cannot be read, are no: the screen is someone's until its
    owner says otherwise. Until then a Mac was taken to be one when its device record deferred physical devices to
    another Mac's, which every run sent to it made it, so that the Mac that sent work never was."""
    try: return offload_host.mac_settings()["takes"]["foreground"] is True
    except ValueError: return False


def require_foreground(owner, record=None):
    """Refuse foreground work unless owner holds mac-foreground, and on a Mac that takes no foreground work by
    itself within its window.

    Drivers call it before acting, on any Mac. On a workstation the window is the reservation's expected
    release, which the session agreed with the owner. On a Mac whose settings say it takes foreground work
    (takes_foreground), queuekeeper holds the entry for the run and names it in QUEUEKEEPER_DEVICE_OWNER
    (foreground.slot), and the run may outlast its expected release."""
    entry = (record or Record()).load()["devices"].get(FOREGROUND) if owner else None
    return _require_foreground(owner, entry)


def _require_foreground(owner, entry):
    if not owner:
        raise Refused(f"name the session whose {FOREGROUND} reservation covers this work (--owner or {OWNER})")
    state = condition(entry) if entry is not None else "released"
    if state == "released":
        raise Refused(f"nobody holds {FOREGROUND}; " + ("queuekeeper reserves it for each run" if takes_foreground() else
                      f"before foreground work, {AGREED}: `{take_command(owner)}`"))
    if entry.get("ownerChatID") != owner:
        raise Refused(f"{FOREGROUND} is held by {entry.get('ownerChatID')} for {entry.get('purpose')}, expected "
                      f"release {entry.get('expectedReleaseBy')}; wait for its release")
    if state in ("orphan", "uncertain"):
        raise Refused(f"{FOREGROUND} is {state}; it needs attended recovery before foreground work")
    if not takes_foreground() and window_ended(entry):
        raise Refused(f"the window agreed for {FOREGROUND} ended at {entry.get('expectedReleaseBy')}; stop, restore "
                      "the owner's settings and release")
    return require_window(FOREGROUND, entry)


# The record's command line, `qk devices`: the actions every entry takes. A plugin that adds entries of its own
# kinds adds its own actions beside these (add_actions) and handles these through act.


def fields(pairs):
    """{FIELD: VALUE} from --set FIELD=VALUE pairs, each value read as JSON when it is JSON."""
    result = {}
    for pair in pairs or []:
        name, separator, text = pair.partition("=")
        if not separator or not name:
            raise ValueError(f"--set takes FIELD=VALUE, not {pair}")
        try:
            result[name] = json.loads(text)
        except ValueError:
            result[name] = text
    return result


def given_approval(args):
    """The owner's window the --approved-* options name, or None."""
    given = {"by": args.approved_by, "at": args.approved_at, "until": args.approved_until,
             "words": args.approval_words}
    return {name: value for name, value in given.items() if value is not None} or None


def report(key, entry, **extra):
    """Print the entry as JSON; extra names more fields beside it, such as a device's declared use."""
    print(json.dumps({"key": key, "revision": (entry or {}).get("revision", 0),
                      "condition": condition(entry) if entry else None, "entry": entry, **extra}, indent=2))


def describe(key, entry, line=(), window=True, held=(), notes=(), hints=()):
    """One line of status for entry: its condition and holder, then held, what a plugin says of a held entry
    of its own kind; notes, what it says of any; the sessions in line; and hints, what to run to take it."""
    state = condition(entry)
    parts = [f"{key}: {state}"]
    if state == "released":
        parts.append(f"last owner {entry.get('lastOwnerChatID') or entry.get('ownerChatID') or 'unrecorded'}, "
                     f"released {entry.get('releasedAt') or 'at an unrecorded time'}")
        if key == FOREGROUND and window: parts.append(f"{AGREED}: `{take_command()}`")
    else:
        parts.append(f"owner {entry.get('ownerChatID')}, state {entry.get('state')}, "
                     f"expected release {entry.get('expectedReleaseBy')}")
        deadline = moment(entry.get("expectedReleaseBy"))
        if deadline is not None and deadline < datetime.now(timezone.utc):
            parts.append("overdue, which releases nothing")
        if entry.get("approval"):
            approval = entry["approval"]
            parts.append(f"approved by {approval.get('by')} at {approval.get('at')} until {approval.get('until')}")
        if key == FOREGROUND and window and window_ended(entry):
            parts.append("its window has ended; foreground actions are refused")
        elif key == FOREGROUND and approval_ended(entry):
            parts.append("approval ended; foreground actions are refused")
        parts.extend(held)
        alive = running(entry)
        if alive:
            parts.append(f"own processes running: {', '.join(str(item['pid']) for item in alive)}")
        if state == "orphan":
            parts.append(f"run process {entry.get('hostProcessIdentifier')} is gone or unrecorded; kept for attended recovery")
        if state == "uncertain":
            parts.append((entry.get("uncertainReason") or "termination or restoration is unverified")
                         + ("; the next foreground run recovers it by itself once its work has stopped, or says why "
                            "it needs attended recovery" if key == FOREGROUND and takes_foreground()
                            else "; kept for attended recovery"))
        failed = (entry.get("automaticRecovery") or {}).get("failed")
        if failed: parts.append(f"its automatic recovery failed: {failed}")
        if entry.get("launchedApps"):
            parts.append(f"launched apps: {', '.join(entry['launchedApps'])}")
    parts.extend(notes)
    if line:
        parts.append("waiting: " + ", ".join(f"{item['owner']} ({item.get('purpose')})" for item in line))
    parts.extend(hints)
    parts.append(f"revision {entry.get('revision', 0)}")
    return "; ".join(parts)


def recoverable_lines(entries):
    """What to say of each held entry whose process is gone and whose release has passed. When the
    processes cannot be listed, nothing can be said of any entry, and it says that."""
    listed = offload_host.listing(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,args="])
    if listed is None: return ["The processes could not be listed, so no held entry that nothing keeps can be named"]
    return [f"Recoverable: {offload_host.recoverable_line(item, toolkit=TOOLKIT_ROOT)}"
            for item in offload_host.recoverable(entries, offload_host.process_table(listed))]


def held_by(entry, owner):
    """Whether owner holds entry: it names owner and is not released, whether held, orphaned or uncertain."""
    return isinstance(entry, dict) and entry.get("ownerChatID") == owner and condition(entry) != "released"


def status_owner(args):
    """The owner `devices status` filters by: --owner's, or with --mine the default owner (default_owner, as
    `apple simulator-pool release --mine` resolves it); None for every entry (vocaro/queuekeeper#372)."""
    if getattr(args, "owner", None) is not None: return args.owner
    if not getattr(args, "mine", False): return None
    owner = default_owner()
    if not owner:
        raise ValueError(f"--mine names the default owner, ${OWNER} or the agent session, and neither is set: "
                         "name it with --owner")
    return owner


def status(record, describe=describe, owner=None):
    """Print the record's revision, the foreground's condition, held or free, then every other entry's, each as
    describe says it, and the held entries nothing keeps. Given owner, only the entries owner holds (held_by),
    and a line saying so when it holds none. Returns the record as read, every entry in it."""
    value = record.load()
    source = f" (from {OVERRIDE})" if os.environ.get(OVERRIDE) else ""
    print(f"Device record {record.path}{source}: revision {value.get('revision', 0)}, updated {value.get('updatedAt', 'never')}")
    if value.get(DEFERRED):
        print(f"Physical devices are reserved in {value[DEFERRED]}'s device record; this one refuses them")
    entries = value["devices"] if owner is None else \
        {key: entry for key, entry in value["devices"].items() if held_by(entry, owner)}
    # The owner's screen first, held or free, so a session about to take it sees who has it.
    foreground = entries.get(FOREGROUND)
    taken = takes_foreground()
    if foreground is not None:
        print(describe(FOREGROUND, foreground, waiting(value, FOREGROUND), window=not taken))
    elif owner is None:
        print(f"{FOREGROUND}: free; " + ("queuekeeper reserves it for each run" if taken else
                                         f"{AGREED}: `{take_command()}`"))
    if foreground is None and owner is None:
        line = waiting(value, FOREGROUND)
        if line: print("  waiting: " + ", ".join(f"{item['owner']} ({item.get('purpose')})" for item in line))
    for key, entry in entries.items():
        if key != FOREGROUND: print(describe(key, entry, waiting(value, key)))
    if owner is not None and not entries: print(f"{owner} holds no reservation in this record")
    for line in recoverable_lines(entries): print(line)
    return value


def recover_there(args):
    """`qk devices recover --host HOST`: the same recovery, with the same checks, in the record of the Mac with that
    SSH name, run by its own toolkit checkout in its login shell (remote.toolkit_qk); what it printed and its status
    come back unchanged. A connection that fails or times out leaves the outcome unknown, and nothing is recovered
    here in its place: `devices show` there says what became of the entry (vocaro/queuekeeper#167)."""
    from queuekeeper import remote
    arguments = ["devices", "recover"]
    for option, value in (("--by", args.by), ("--revision", args.revision), ("--verified", args.verified),
                          ("--offload-unchecked", args.offload_unchecked)):
        if value is None: continue
        # A quoted value beginning with a dash still looks like an option to the receiving parser.
        if isinstance(value, str) and value.startswith("-"): arguments.append(f"{option}={value}")
        else: arguments.extend((option, value))
    if args.key.startswith("-"): arguments += ["--", args.key]
    else: arguments.insert(2, args.key)
    try:
        return remote.toolkit_qk(args.host, arguments, project=True, timeout=remote.SURVEY_TIMEOUT)
    except subprocess.SubprocessError as error:
        raise RuntimeError(f"{args.host} did not answer, so whether {args.key} was recovered there is not known: {error}")


def add_actions(commands, *, status_help="every entry's condition and the held entries nothing keeps",
                take_help=f"wait in line for {FOREGROUND}, first come first served, and reserve it; prints the entry"):
    """Add the actions every entry takes to commands, a parser's subparsers."""
    commands.add_parser("path", help="print the record's location")
    status_parser = commands.add_parser("status", help=status_help)
    holder = status_parser.add_mutually_exclusive_group()
    holder.add_argument("--owner", metavar="NAME", help="only the reservations NAME holds")
    holder.add_argument("--mine", action="store_true", help=f"only the reservations the default owner holds: "
                        f"${OWNER}, else the agent session")
    show = commands.add_parser("show", help="one entry with the revision a change must name")
    show.add_argument("key")
    reserve = commands.add_parser("reserve", help="claim a released or new entry")
    reserve.add_argument("key")
    reserve.add_argument("--owner", required=True)
    reserve.add_argument("--revision", type=int, required=True)
    reserve.add_argument("--purpose", required=True)
    reserve.add_argument("--release-by", required=True)
    reserve.add_argument("--device")
    reserve.add_argument("--title")
    reserve.add_argument("--set", action="append", metavar="FIELD=JSON")
    # Refused since 2026-11-06: a reservation records no approval. Kept so the refusal can say why.
    for option in ("--approved-by", "--approved-at", "--approved-until", "--approval-words"):
        reserve.add_argument(option, help=argparse.SUPPRESS)
    take = commands.add_parser("take", help=take_help)
    take.add_argument("key")
    take.add_argument("--owner", default=default_owner(), help=f"the session (default: {OWNER}, else the agent session)")
    take.add_argument("--purpose", required=True)
    take.add_argument("--release-by", required=True, help="when the reservation ends, ISO 8601 with a time zone: for "
                      f"{FOREGROUND}, the end of the window the owner agreed to")
    take.add_argument("--title")
    take.add_argument("--set", action="append", metavar="FIELD=JSON")
    take.add_argument("--wait", type=float, metavar="SECONDS", default=3600,
                      help="give up after waiting this long (default 3600)")
    update = commands.add_parser("update", help="change your own held entry")
    update.add_argument("key")
    update.add_argument("--owner", required=True)
    update.add_argument("--revision", type=int, required=True)
    update.add_argument("--set", action="append", metavar="FIELD=JSON")
    update.add_argument("--own", action="append", type=int, metavar="PID", default=[],
                        help="a process this session launched, which release waits for")
    update.add_argument("--launched", action="append", metavar="BUNDLE", default=[],
                        help="an app this session launched on the device, which release says it quit")
    window = commands.add_parser("record-window", help="record a window the foreground run created")
    window.add_argument("--owner", required=True)
    window.add_argument("--revision", type=int, required=True)
    window.add_argument("--pid", type=int, required=True, help="the application's process ID")
    window.add_argument("--start", required=True, help="the application's process start as ps -o lstart= prints it")
    window.add_argument("--token", required=True, help="the app-specific window token obtained by its creator")
    finder = commands.add_parser("finder-window", help="create a Finder window watched and closed by this foreground run")
    finder.add_argument("path", help="the folder to show")
    release = commands.add_parser("release", help="release your own entry")
    release.add_argument("key")
    release.add_argument("--owner", required=True)
    release.add_argument("--revision", type=int, required=True)
    release.add_argument("--outcome", required=True)
    release.add_argument("--restoration", required=True)
    release.add_argument("--frontmost", choices=FRONTMOST, help=f"required for {FOREGROUND}: whether the previous "
                         "frontmost app was restored, or the session no longer owned the foreground")
    release.add_argument("--apps-quit", help="required when the entry records launched apps: how they were quit")
    check = commands.add_parser("check", help=f"refuse unless OWNER holds {FOREGROUND}, on this Mac within its window")
    check.add_argument("--owner", default=os.environ.get(OWNER), help=f"the session; default ${OWNER}")
    recover = commands.add_parser("recover", help="attended release of an entry its owner cannot release")
    recover.add_argument("key")
    recover.add_argument("--by", required=True)
    recover.add_argument("--revision", type=int, required=True)
    recover.add_argument("--verified", required=True)
    recover.add_argument("--host", metavar="HOST", help="recover the entry in this SSH host's record, using its "
                         "login shell and configured Queuekeeper checkout; without it, in this Mac's")
    recover.add_argument("--offload-unchecked", metavar="REASON", help="the owner's reason to recover without "
                         "checking another Mac the entry's run went to, such as that it is gone")
    # Its name until historical issue 58, which act refuses, naming the new one.
    recover.add_argument("--build-host-unchecked", metavar="REASON", help=argparse.SUPPRESS)


def act(args, record, *, restore=None, said=None):
    """Carry out one of add_actions' actions on record; its exit status. restore(key, entry, said), when given,
    puts back what an entry's run changed on its device before its recovery and says what to record of it."""
    if args.action == "path":
        print(record.path)
    elif args.action == "status":
        status(record, owner=status_owner(args))
    elif args.action == "show":
        report(args.key, record.entry(args.key))
    elif args.action == "reserve":
        report(args.key, record.reserve(args.key, owner=args.owner, revision=args.revision, purpose=args.purpose,
                                        release_by=args.release_by, device=args.device, title=args.title,
                                        details=fields(args.set), approval=given_approval(args)))
    elif args.action == "take":
        if not args.owner:
            raise ValueError(f"name the session: --owner, or {OWNER}")
        if args.key == FOREGROUND:
            # Always ask-first, as a device declared so is: a reminder, since the record checks no approval.
            print(f"devices: {FOREGROUND}: always ask-first. Take it only for a window the owner agreed to, and set "
                  "--release-by to the end of the time agreed", file=sys.stderr, flush=True)
        report(args.key, record.take(args.key, owner=args.owner, purpose=args.purpose, release_by=args.release_by,
                                     timeout=args.wait, title=args.title, details=fields(args.set)), use="ask")
    elif args.action == "update":
        if not args.set and not args.own and not args.launched:
            raise ValueError("update takes --set FIELD=JSON, --own PID or --launched BUNDLE")
        report(args.key, record.update(args.key, owner=args.owner, revision=args.revision, own=args.own,
                                       launched=args.launched, **fields(args.set)))
    elif args.action == "record-window":
        report(FOREGROUND, record.record_window(owner=args.owner, revision=args.revision, pid=args.pid,
                                                start=args.start, token=args.token))
    elif args.action == "finder-window":
        from . import finder_windows
        print(json.dumps(finder_windows.create(args.path)))
    elif args.action == "release":
        report(args.key, record.release(args.key, owner=args.owner, revision=args.revision, outcome=args.outcome,
                                        restoration=args.restoration, frontmost=args.frontmost,
                                        apps_quit=args.apps_quit))
    elif args.action == "check":
        entry = require_foreground(args.owner, record)
        print(f"{FOREGROUND}: held by {args.owner} for {entry.get('purpose')}, expected release "
              f"{entry.get('expectedReleaseBy')}")
    elif args.action == "recover":
        if args.build_host_unchecked is not None:
            raise ValueError("--build-host-unchecked was --offload-unchecked's former name, "
                             "and is no longer read: use --offload-unchecked")
        if args.host: return recover_there(args)
        entry = record.entry(args.key) or {}
        # Only once recovery would go ahead: never while its run's process still runs.
        restored = restore(args.key, entry, said) if restore and entry.get("revision") == args.revision and \
            condition(entry) in ("orphan", "uncertain", "held") and not running(entry) else None
        report(args.key, record.recover(args.key, by=args.by, revision=args.revision, verified=args.verified,
                                        unchecked=args.offload_unchecked, notifications=restored))
    return 0


def main(argv=None):
    """`qk devices` where no plugin adds devices to the record: its foreground and any entry already in it."""
    parser = argparse.ArgumentParser(prog="qk devices", description="Read or change this Mac's device record, "
                                     f"which reserves its foreground, {FOREGROUND}.")
    add_actions(parser.add_subparsers(dest="action", required=True))
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        return act(args, Record())
    except (OSError, ValueError, RuntimeError) as error:
        print(f"devices: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
