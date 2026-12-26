"""Preserve effective cursor tracking and the independent Utility configuration.

The helper is a standalone executable with read and idempotent set on/off commands.
Its only successful output names its own state: CURSOR TRACKING [CONFIGURED] on/off.
Exit 65 reports contradictory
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
from queuekeeper_mac_desktop import opened_apps, reservations
from . import guard, state


class RestorationFailed(RuntimeError):
    """The tracking lease is retained until its recorded state can be verified."""
    restored = False


FIELD = "cursorTracking"
CONFIGURED = "cursorTrackingConfigured"
UTILITY_BUNDLE = "com.apple.VoiceOverUtility"
UTILITY_PATH = "/System/Applications/Utilities/VoiceOver Utility.app"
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


def _journal(entry, record, field=FIELD):
    item = entry.get(field)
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
    # Even when the effective detector was contradicted, first recover a pending
    # configured preference through its separate, independently qualified helper.
    configured = entry.get(CONFIGURED)
    if isinstance(configured, dict):
        if configured.get("phase") == "tainted":
            return TAINTED
        if configured.get("phase") == "pending":
            return None
    effective = entry.get(FIELD)
    if isinstance(effective, dict) and effective.get("phase") == "tainted":
        return TAINTED
    return None


def check(record=None, *, field=FIELD, utility_pid=None):
    """A helper checks immediately before each foreground action, including recovery."""
    record = record or reservations.Record()
    owner = os.environ.get(reservations.OWNER)
    entry = record.entry(reservations.FOREGROUND) or {}
    if not owner or entry.get("ownerChatID") != owner:
        raise reservations.Refused("cursor-tracking helper has no matching foreground owner")
    item, _ = _journal(entry, record, field)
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
    if field == CONFIGURED:
        _check_utility(entry, utility_pid)
    elif utility_pid is not None:
        raise reservations.Refused("only the configured helper can check the Utility process")
    return entry


def _check_utility(entry, pid):
    """The unattended foreground run can own a Utility absent at its start."""
    started = entry.get("runApps")
    baseline = started.get("before") if isinstance(started, dict) else None
    if (not reservations.takes_foreground() or not isinstance(baseline, list)
            or any(app.get("bundle") == UTILITY_BUNDLE for app in baseline)):
        raise reservations.Refused("the run cannot prove VoiceOver Utility was absent at foreground acquisition")
    if pid is None:
        return
    current = opened_apps.read()
    utilities = [] if current is None else [app for app in current if app.get("bundle") == UTILITY_BUNDLE]
    if len(utilities) != 1 or utilities[0].get("pid") != pid or utilities[0].get("path") != UTILITY_PATH:
        raise reservations.Refused("the exact owned VoiceOver Utility process cannot be verified")


def _prefix(field):
    return "CURSOR TRACKING CONFIGURED" if field == CONFIGURED else "CURSOR TRACKING"


def _call(entry, record, arguments, validate, *, runner=subprocess.run, field=FIELD):
    current = validate()
    item, path = _journal(current, record, field)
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
        _taint(current, record, field)
    match = re.fullmatch(_prefix(field) + r" (on|off)\n?", result.stdout)
    if result.returncode or not match:
        raise state.UnknownState(f"cursor-tracking helper could not verify state (exit {result.returncode}): "
                                 f"{result.stderr.strip()}")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n", flush=True)
    return match[1]


def _set(entry, record, desired, validate, *, runner=subprocess.run, field=FIELD):
    found = _call(entry, record, ["read"], validate, runner=runner, field=field)
    if found != desired:
        result = _call(entry, record, ["set", desired], validate, runner=runner, field=field)
        if result != desired:
            _taint(validate(), record, field)
            raise state.UnknownState("cursor-tracking helper reported the wrong state after set")
    if _call(entry, record, ["read"], validate, runner=runner, field=field) != desired:
        _taint(validate(), record, field)
        raise state.UnknownState("cursor-tracking state did not hold after set")


def _update(record, entry, item, field=FIELD):
    return record.update(reservations.FOREGROUND, owner=entry["ownerChatID"],
                         revision=entry["revision"], **{field: item})


def _taint(entry, record, field=FIELD):
    """A contradicted detector cannot establish restoration of its own pending change."""
    item, _ = _journal(entry, record, field)
    if item["phase"] == "pending":
        updated = _update(record, entry, {**item, "phase": "tainted"}, field)
        if reservations.recovering(entry) == os.getpid():
            # The recovery claim's revision advances when taint is recorded. Record
            # its failure at that new revision so no later automatic recovery retries it.
            record.recovery_failed(reservations.FOREGROUND, revision=updated["revision"], reason=TAINTED)


def _register(record, entry, helper, field=FIELD):
    if field in entry:
        item, path = _journal(entry, record, field)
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
                                   "sha256": digest, "phase": "reading"}, field)


def _registered(helper, record, runner, field=FIELD):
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
    entry = _register(record, entry, Path(helper), field)
    item, _ = _journal(entry, record, field)
    observed = None
    if item["phase"] == "reading":
        observed = _call(entry, record, ["read"], validate, runner=runner, field=field)
        entry = _update(record, validate(), {**item, "original": observed, "phase": "ready"}, field)
    return entry, validate, observed


def read_tracking(helper, *, record=None, runner=subprocess.run, field=FIELD):
    """Read the effective state without changing it, journaling the original on first use."""
    record = record or reservations.Record()
    entry, validate, observed = _registered(helper, record, runner, field)
    return observed if observed is not None else _call(entry, record, ["read"], validate, runner=runner, field=field)


def set_tracking(helper, desired, *, record=None, runner=subprocess.run, field=FIELD):
    """Capture before the first mutation, and write pending intent before each change."""
    if desired not in ("on", "off"):
        raise ValueError("cursor tracking must be on or off")
    record = record or reservations.Record()
    if field == CONFIGURED:
        owner = os.environ.get(reservations.OWNER)
        entry = reservations.require_foreground(owner, record)
        if (state.abandoned_problem(entry) is not None or entry["voiceOverOriginal"]["enabled"] is not False
                or state.read(owner, record=record) is not False):
            raise reservations.Refused("configured tracking changes require original and current VoiceOver off")
    entry, validate, _ = _registered(helper, record, runner, field)
    item, _ = _journal(entry, record, field)
    entry = _update(record, validate(), {**item, "phase": "pending", "desired": desired}, field)
    _set(entry, record, desired, validate, runner=runner, field=field)
    return desired


def restore(entry, *, record, check, said, runner=subprocess.run, recovery=False, field=FIELD):
    if field not in entry:
        return []
    item, _ = _journal(entry, record, field)
    _require_reliable(item)
    if item["phase"] != "pending":
        return []
    # The effective observer needs VoiceOver enabled; configured mutations began
    # with VoiceOver off and must restore with it off as well. The enclosing
    # existing VoiceOver guard restores enablement after tracking is restored.
    if field == CONFIGURED and entry.get("voiceOverOriginal", {}).get("enabled") is not False:
        raise RestorationFailed("configured tracking journal has no verified original VoiceOver off")
    lease = state._Claimed(entry, record, check) if recovery else state._lease(entry["ownerChatID"], record)
    with guard.restoring_signals():
        state._set(lease, field == FIELD, state._read, state._toggle, restoring=True)
        _set(entry, record, item["original"], check, runner=runner, field=field)
    name = "VoiceOver cursor tracking" if field == FIELD else "VoiceOver Utility configured cursor tracking"
    said(f"{name} restored to original {item['original']}")
    return [f"{name} read back as original {item['original']}"]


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
        if current and _identity(current) == identity:
            for field in (CONFIGURED, FIELD):
                if field not in current:
                    continue
                try:
                    item, _ = _journal(current, record, field)
                    _require_reliable(item)
                    if item["phase"] == "pending":
                        restore(current, record=record, check=held, said=said, field=field)
                        current = _update(record, held(), {**item, "phase": "restored"}, field)
                except BaseException as error:
                    # Retain the lease; the original state and any contradiction remain for recovery.
                    raise RestorationFailed(f"cursor tracking restoration was not verified: {error}") from error


def main(arguments, _project):
    parser = argparse.ArgumentParser(prog="qk apple cursor-tracking")
    commands = parser.add_subparsers(dest="command", required=True)
    for mode in ("", "configured-"):
        checker = commands.add_parser(mode + "check", help="authorize one helper action under its exact foreground lease")
        if mode:
            checker.add_argument("--utility-pid", type=int, help="verify the run owns this Utility process")
        reader = commands.add_parser(mode + "read", help="observe and journal the original without changing tracking")
        reader.add_argument("--helper", required=True)
        setter = commands.add_parser(mode + "set", help="journal and verify a cursor-tracking change")
        setter.add_argument("--helper", required=True)
        setter.add_argument("desired", choices=("on", "off"))
    args = parser.parse_args(arguments)
    field = CONFIGURED if args.command.startswith("configured-") else FIELD
    operation = args.command.removeprefix("configured-")
    try:
        if operation == "check":
            check(field=field, utility_pid=getattr(args, "utility_pid", None))
        elif operation == "read":
            print(f"{_prefix(field)} {read_tracking(args.helper, field=field)}")
        else:
            print(f"{_prefix(field)} {set_tracking(args.helper, args.desired, field=field)}")
    except (OSError, subprocess.SubprocessError, RuntimeError, reservations.Refused) as error:
        print(f"cursor tracking: {error}", file=sys.stderr)
        return 1
    return 0
