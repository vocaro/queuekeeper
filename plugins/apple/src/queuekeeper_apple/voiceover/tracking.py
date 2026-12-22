"""Preserve effective VoiceOver cursor tracking using a separately qualified observer.

The helper is a standalone executable with read and idempotent set on/off commands.
Its only successful output is CURSOR TRACKING on/off. Exit 65 reports contradictory
state evidence. The caller owns the normal foreground lease; a recovery owns the exact
abandoned lease it claimed.
"""
import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys

from queuekeeper import config
from queuekeeper_mac_desktop import reservations
from . import guard, state


class RestorationFailed(RuntimeError):
    """The tracking lease is retained until its recorded state can be verified."""
    restored = False


FIELD = "cursorTracking"
TOKEN = "QUEUEKEEPER_CURSOR_TRACKING_HELPER"
RECOVERY = "QUEUEKEEPER_CURSOR_TRACKING_RECOVERY"
CONTRADICTION_EXIT = 65
TAINTED = "cursor-tracking detector contradicted its state evidence; attended recovery required"


def _identity(entry):
    return list(reservations.identity(entry))


def _path(record, token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise reservations.Refused("invalid cursor-tracking helper token")
    return record.path.with_name("cursor-tracking-helpers") / token


def _digest(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise reservations.Refused("cursor-tracking helper is not a regular executable controlled by this user")
    if not info.st_mode & stat.S_IXUSR:
        raise reservations.Refused("cursor-tracking helper is not executable")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _journal(entry, record):
    item = entry.get(FIELD)
    if not isinstance(item, dict) or item.get("identity") != _identity(entry):
        raise reservations.Refused("cursor-tracking journal has no matching foreground lease")
    path = _path(record, item.get("token"))
    if _digest(path) != item.get("sha256"):
        raise reservations.Refused("cursor-tracking recovery helper changed")
    if item.get("phase") not in ("reading", "ready", "pending", "tainted", "restored"):
        raise reservations.Refused("unknown cursor-tracking journal phase")
    if item["phase"] != "reading" and item.get("original") not in ("on", "off"):
        raise reservations.Refused("unknown original cursor-tracking state")
    return item, path


def _require_reliable(item):
    if item["phase"] == "tainted":
        raise RestorationFailed(TAINTED)


def abandoned_problem(entry):
    item = entry.get(FIELD)
    if isinstance(item, dict) and item.get("phase") == "tainted":
        return TAINTED
    return None


def check(record=None):
    """A helper checks immediately before each foreground action, including recovery."""
    record = record or reservations.Record()
    owner = os.environ.get(reservations.OWNER)
    entry = record.entry(reservations.FOREGROUND) or {}
    if not owner or entry.get("ownerChatID") != owner:
        raise reservations.Refused("cursor-tracking helper has no matching foreground owner")
    item, _ = _journal(entry, record)
    _require_reliable(item)
    if os.environ.get(TOKEN) != item["token"]:
        raise reservations.Refused("cursor-tracking helper has no matching authorization")
    recoverer = reservations.recovering(entry)
    if recoverer is None:
        if RECOVERY in os.environ:
            raise reservations.Refused("cursor-tracking recovery no longer owns its claim")
        reservations.require_foreground(owner, record)
    elif os.environ.get(RECOVERY) != str(recoverer):
        raise reservations.Refused("cursor-tracking helper has no matching recovery claim")
    return entry


def _call(entry, record, arguments, validate, *, runner=subprocess.run):
    current = validate()
    item, path = _journal(current, record)
    _require_reliable(item)
    toolkit = config.TOOLKIT_ROOT.resolve()
    env = {**os.environ, reservations.OWNER: entry["ownerChatID"], TOKEN: item["token"],
           "QUEUEKEEPER_CURSOR_TRACKING_PYTHON": os.path.realpath(sys.executable),
           "QUEUEKEEPER_CURSOR_TRACKING_QK": str(toolkit / "bin/qk"), "QUEUEKEEPER_ROOT": str(toolkit)}
    env.pop(RECOVERY, None)
    if (recoverer := reservations.recovering(entry)) is not None:
        env[RECOVERY] = str(recoverer)
    result = runner([str(path), *arguments], env=env, text=True, capture_output=True,
                    timeout=240 if arguments[0] == "set" else 120)
    current = validate()
    if result.returncode == CONTRADICTION_EXIT:
        _taint(current, record)
    match = re.fullmatch(r"CURSOR TRACKING (on|off)\n?", result.stdout)
    if result.returncode or not match:
        raise state.UnknownState(f"cursor-tracking helper could not verify state (exit {result.returncode}): "
                                 f"{result.stderr.strip()}")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n", flush=True)
    return match[1]


def _set(entry, record, desired, validate, *, runner=subprocess.run):
    found = _call(entry, record, ["read"], validate, runner=runner)
    if found != desired:
        result = _call(entry, record, ["set", desired], validate, runner=runner)
        if result != desired:
            _taint(validate(), record)
            raise state.UnknownState("cursor-tracking helper reported the wrong state after set")
    if _call(entry, record, ["read"], validate, runner=runner) != desired:
        _taint(validate(), record)
        raise state.UnknownState("cursor-tracking state did not hold after set")


def _update(record, entry, item):
    return record.update(reservations.FOREGROUND, owner=entry["ownerChatID"],
                         revision=entry["revision"], **{FIELD: item})


def _taint(entry, record):
    """A contradicted detector cannot establish restoration of its own pending change."""
    item, _ = _journal(entry, record)
    if item["phase"] == "pending":
        updated = _update(record, entry, {**item, "phase": "tainted"})
        if reservations.recovering(entry) == os.getpid():
            # The recovery claim's revision advances when taint is recorded. Record
            # its failure at that new revision so no later automatic recovery retries it.
            record.recovery_failed(reservations.FOREGROUND, revision=updated["revision"], reason=TAINTED)


def _register(record, entry, helper):
    if FIELD in entry:
        item, path = _journal(entry, record)
        _require_reliable(item)
        if _digest(helper) != item["sha256"]:
            raise reservations.Refused("cannot replace a cursor-tracking helper during a foreground lease")
        return entry
    digest = _digest(helper)
    token = secrets.token_hex(32)
    path = _path(record, token)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise reservations.Refused("cursor-tracking recovery directory is not private to this user")
    contents = helper.read_bytes()
    if hashlib.sha256(contents).hexdigest() != digest:
        raise reservations.Refused("cursor-tracking helper changed while being registered")
    with path.open("xb") as stream:
        stream.write(contents)
    path.chmod(0o700)
    return _update(record, entry, {"identity": _identity(entry), "token": token,
                                   "sha256": digest, "phase": "reading"})


def _registered(helper, record, runner):
    owner = os.environ.get(reservations.OWNER)
    entry = reservations.require_foreground(owner, record)
    if not entry.get("activeRun") or state.abandoned_problem(entry) is not None:
        raise reservations.Refused("cursor-tracking changes require a Queuekeeper foreground run with its original VoiceOver state recorded")
    identity = _identity(entry)
    def validate():
        current = reservations.require_foreground(owner, record)
        if _identity(current) != identity:
            raise reservations.Refused("cursor-tracking foreground lease changed")
        return current
    entry = _register(record, entry, Path(helper))
    item, _ = _journal(entry, record)
    observed = None
    if item["phase"] == "reading":
        observed = _call(entry, record, ["read"], validate, runner=runner)
        entry = _update(record, validate(), {**item, "original": observed, "phase": "ready"})
    return entry, validate, observed


def read_tracking(helper, *, record=None, runner=subprocess.run):
    """Read the effective state without changing it, journaling the original on first use."""
    record = record or reservations.Record()
    entry, validate, observed = _registered(helper, record, runner)
    return observed if observed is not None else _call(entry, record, ["read"], validate, runner=runner)


def set_tracking(helper, desired, *, record=None, runner=subprocess.run):
    """Capture before the first mutation, and write pending intent before each change."""
    if desired not in ("on", "off"):
        raise ValueError("cursor tracking must be on or off")
    record = record or reservations.Record()
    entry, validate, _ = _registered(helper, record, runner)
    item, _ = _journal(entry, record)
    entry = _update(record, validate(), {**item, "phase": "pending", "desired": desired})
    _set(entry, record, desired, validate, runner=runner)
    return desired


def restore(entry, *, record, check, said, runner=subprocess.run, recovery=False):
    if FIELD not in entry:
        return []
    item, _ = _journal(entry, record)
    _require_reliable(item)
    if item["phase"] != "pending":
        return []
    # The controlled observer needs VoiceOver enabled. If the child turned it off,
    # the enclosing existing VoiceOver guard/recovery puts its initial enabled state
    # back after tracking has been restored.
    lease = state._Claimed(entry, record, check) if recovery else state._lease(entry["ownerChatID"], record)
    with guard.restoring_signals():
        state._set(lease, True, state._read, state._toggle, restoring=True)
        _set(entry, record, item["original"], check, runner=runner)
    said(f"VoiceOver cursor tracking restored to original {item['original']}")
    return [f"VoiceOver cursor tracking read back as original {item['original']}"]


@contextlib.contextmanager
def preserved(owner, *, record, said, **_options):
    """Outer lane guard covers children that registered a helper and then exited or died."""
    start = reservations.require_foreground(owner, record)
    identity = _identity(start)
    def held():
        current = reservations.require_foreground(owner, record)
        if _identity(current) != identity:
            raise reservations.Refused("cursor-tracking foreground lease changed")
        return current
    try:
        yield
    finally:
        current = record.entry(reservations.FOREGROUND)
        if current and _identity(current) == identity and FIELD in current:
            try:
                item, _ = _journal(current, record)
                _require_reliable(item)
                if item["phase"] == "pending":
                    restore(current, record=record, check=held, said=said)
                    _update(record, held(), {**item, "phase": "restored"})
            except BaseException as error:
                # Retain the lease; the original state and any contradiction remain for recovery.
                raise RestorationFailed(f"cursor tracking restoration was not verified: {error}") from error


def main(arguments, _project):
    parser = argparse.ArgumentParser(prog="qk cursor-tracking")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="authorize one helper action under its exact foreground lease")
    reader = commands.add_parser("read", help="observe and journal the original without changing tracking")
    reader.add_argument("--helper", required=True)
    setter = commands.add_parser("set", help="journal and verify a cursor-tracking change")
    setter.add_argument("--helper", required=True)
    setter.add_argument("desired", choices=("on", "off"))
    args = parser.parse_args(arguments)
    try:
        if args.command == "check":
            check()
        elif args.command == "read":
            print(f"CURSOR TRACKING {read_tracking(args.helper)}")
        else:
            print(f"CURSOR TRACKING {set_tracking(args.helper, args.desired)}")
    except (OSError, subprocess.SubprocessError, RuntimeError, reservations.Refused) as error:
        print(f"cursor tracking: {error}", file=sys.stderr)
        return 1
    return 0
