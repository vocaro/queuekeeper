"""A project's simulator pool: take, create and prune its members under the host's device record.

A member is a simulator named `POOL LABEL N`, such as `ExampleProject Duo 2`; its kind is its device type
and runtime. Taking one reserves a shut-down member whose record entries are released, observes it
still shut down and resets it: a copy of the kind's warmed template's data into the member's data
folder, which keeps its UDID and the simulator tool's approval, so that the member, and xcodebuild's
clones of it, boot with the template's finished first boot, VoiceOver's voice and the system's voices
settled; when the pool has no template whose warm-up passed to copy, the member is erased
instead and the log says why. When no member of the kind is free, the next one is created under the
naming scheme, taking the lowest free number, and stays in the pool: a clone of the kind's warmed
template, `POOL LABEL template (RUNTIME)`, which is made, or remade when the runtime's installed builds
change or `qk apple simulator-pool template --refresh` asks, under its own reservation (template.py). A template
whose warm-up failed any step, VoiceOver silent or the voices unsettled among them, is never cloned or copied
from: the next take or creation remakes it, up to REMAKE_LIMIT failed warm-ups in a row on the same installed
builds, then once each REMAKE_PAUSE, and members are erased or created meanwhile (vocaro/queuekeeper#203). A take
with erase erases the member as before, and one with keep_state reserves and boots it without resetting
or erasing it. Pruning deletes a member
unused and released for an hour, the lowest-numbered of its kind only on request and once the whole kind
is unused for 7 days unless simctl marked it deleted, and a template whose runtime is no longer
installed or whose kind has no member left and is as long unused, and records each deletion. Nothing
else here deletes or renames a simulator, except a template whose runtime moved or whose warm-up failed,
which is replaced.
Reaping shuts down a member, or a template, left booted past its time, such as by a killed warm-up
(offload_host.reap).
Checking a UDID refuses any device outside the pool, such as one of Xcode's default devices, which a
script that picks a device by name finds instead of a member; checking it
as held also refuses a member that the caller holds no live reservation of.

    qk apple simulator-pool list|take|release|prune|reap|template|check [--pool NAME] ...; qk apple simulator-pool -h for the rest
"""
import argparse
import contextlib
import ctypes
import ctypes.util
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from xml.parsers.expat import ExpatError

from queuekeeper_mobile import devices as device_record
from queuekeeper_mobile.holds import TAKE_HOLD, Holds
from .. import apple_platform  # noqa: F401 -- switches the Apple platform on
from queuekeeper import disk, lane_results, offload_host
from queuekeeper.config import qk_said
from queuekeeper.resources import process_start
from . import lifecycle, reap_host, speech, spotlight, template as warmed

# How long a member other than its kind's lowest-numbered must be unused, and its record entry released, before
# pruning deletes it: a grace that keeps a member for a lane between two takes. A member is no warmer than a new
# clone of its kind's template, which takes seconds, so no longer idle limit keeps one (owner's decision,
# 2026-11-07, historical issue 259, replacing the 14 days of 2026-10-26).
PRUNE_AFTER = timedelta(hours=1)
# The entry field that says a device's last deletion failed: when, how often in a row, simctl's error, and whether
# simctl refused it for want of permission, which waiting does not cure (vocaro/queuekeeper#669).
DELETION_FAILED = "deletionFailed"
# How the outcome of a prune that could not delete its device starts.
PRUNING_FAILED = "Pruning failed"
# The entry field of a reservation that ended without the device being handed out, as when its erase or deletion
# failed: the release before it that counts as the end of a use (`releasedAt`), or nothing when none does.
NOT_HANDED_OUT = "notHandedOut"
# How long takes wait to try a deletion again that failed for another reason, such as its time limit: the first
# after one failure, twice as long after each more in a row, up to the second.
DELETION_RETRY, DELETION_RETRY_LONGEST = timedelta(hours=1), timedelta(hours=24)
# simctl's error for a refused move or removal: NSFileWriteNoPermissionError, over EPERM or EACCES.
DELETION_REFUSED = re.compile(r"NSCocoaErrorDomain, code=513\b|NSPOSIXErrorDomain, code=(?:1|13)\b"
                              r"|Operation not permitted|Permission denied")
# Where a simulator's data holds the folder of each file provider's domain an app registered. macOS refuses to move
# any folder above one (EPERM), and simctl deletes a device by moving its data folder; the domain's own folder can be
# removed where it is (vocaro/queuekeeper#669, measured on macOS 27.3.1 with iOS 27.2 simulators).
PROVIDER_DOMAINS = Path("Library/CloudStorage")
# How much of simctl's error the record keeps.
DELETION_ERROR_KEPT = 600
# How long a whole kind must be unused before a requested prune (`qk apple simulator-pool prune`, `qk disk`) deletes its
# lowest-numbered member and then its template. A take never does: it is about to use the kind. A kind a project
# has left, such as one on a runtime it moved off, otherwise keeps a member and a template for good: 11 members
# and 9 templates idle for 7 to 27 days on the first Mac when its volume filled. A kind that returns pays one
# warm-up and the simulator tool's approval of a new UDID (owner's decision, 2026-11-14; the 7 days are the
# implementing session's choice).
KIND_PRUNE_AFTER = timedelta(days=7)
DEVICE_TYPE = "com.apple.CoreSimulator.SimDeviceType."
RUNTIME = "com.apple.CoreSimulator.SimRuntime."
NUMBER = re.compile(r"(?P<label>.+) (?P<number>[1-9][0-9]*)")
# A template whose warm-up failed is out of use and remade, since it gives failures the code did not cause
# (owner's decision on vocaro/queuekeeper#203, 2026-11-27). A runtime that never warms on this Mac would
# otherwise cost every take a warm-up: after REMAKE_LIMIT failed warm-ups in a row on the same installed builds
# a take or creation remakes it only once REMAKE_PAUSE has passed since the last, and says it needs remaking;
# `qk apple simulator-pool template` remakes it whenever asked.
REMAKE_LIMIT, REMAKE_PAUSE = 3, timedelta(hours=24)
# A kind's warmed template, `POOL LABEL template (RUNTIME)`, which NUMBER never matches.
TEMPLATE = re.compile(r"(?P<label>.+) template \((?P<runtime>[^()]+)\)")
PRESERVATION = "Synthetic test state; the next holder may erase this pool member"
# What a member taken without an erase holds, for a lane that needs no fresh installation.
KEPT_STATE = ("Synthetic test state kept from earlier holders, not erased: their apps, app data and settings, and "
              "its finished first boot; the next holder may erase this pool member")
# A new member cloned from its kind's warmed template.
CLONED = ("Synthetic test state: a clone of the warmed template {template}, booted once on runtime build {build} "
          "with VoiceOver started, and nothing installed; the next holder may erase this pool member")
# A member reset from its kind's warmed template, whose voices had settled.
RESET = ("Synthetic test state: a copy of the warmed template {template}, made {at} on runtime build {build} (booted, "
         "VoiceOver started once, the system's voices used twice with a reboot between), with nothing installed; the "
         "next holder may reset or erase this pool member")
# How long a reservation is expected to last; an overdue one releases nothing. A run's holds its members while
# its process runs, so this bounds only how long reap waits on one whose process has gone.
HOLD = timedelta(hours=8)
# How long a member `qk apple simulator-pool take` hands to a session is held: the take/release leases the record kept
# lasted 2 to 6 min and the longest pool lease of any kind 42 min, so a session that needs longer extends it, and a
# member a crashed session leaves is released by reap an hour after its take, not eight.
# TAKE_HOLD is queuekeeper_mobile.holds.TAKE_HOLD.
# What `release` records of a member it releases by UDID, and `release --mine` of each, unless --outcome says.
RELEASED, CLOSEOUT = "Released", "Released at the session's closeout"
TEMPLATE_FOR_TAKE = "templateForPoolTake"
# Names the pool on a reservation kept because its creation could not be shown to have made nothing, so that
# `release --mine` finds it once its holder has ended.
UNCONFIRMED = "creationUnconfirmed"
# Seconds a take or a creation waits for the kind's template while another session holds it, as for its
# own copy or clone of a few seconds, polling every TEMPLATE_POLL, before it erases or creates instead.
TEMPLATE_WAIT, TEMPLATE_POLL = 60, 2
# Where CoreSimulator's default device set keeps a device's folders, when simctl does not say.
DEVICES = Path.home() / "Library/Developer/CoreSimulator/Devices"
# clonefile(2)'s flag: symbolic links are cloned as links, never followed.
CLONE_NOFOLLOW = 0x0001
# What a take records when the caller asked for an erase in place of the reset.
ERASE_ASKED = "asked for with --erase"
# How many members a take that boots tries before it gives up: a member whose boot fails or reaches its limit is
# released with that outcome and another free member of the kind is taken, or a new one created, once (#166; #65
# saw one fresh member's boot fail under load while its sibling booted). The failed member is passed over only
# by that take; a later take may choose it again.
BOOT_ATTEMPTS = 2
# The limit of a member's `simctl boot`; its `bootstatus -b` then waits up to the boot's own limit.
BOOT_COMMAND = 120
# How much of simctl's error text a failed boot logs: more than the few lines an error of its takes.
BOOT_ERROR_SHOWN = 2000
# The simulator's setting that has the system load UIKit's and SwiftUI's own accessibility into every app
# process with no assistive technology running, so that an in-process test hosted in an app reads their
# views (AccessibilitySnapshot.readsSystemViews). Apple documents no such key: verified on the iOS 27.2
# simulator, runtime build 24B8117, and checked again by the OS-drift procedure.
APP_ACCESSIBILITY_DOMAIN, APP_ACCESSIBILITY_KEY = "com.apple.Accessibility", "ApplicationAccessibilityEnabled"
# Seconds the setting is written and read again for while it does not read as asked, and between tries. On a busy
# host it read unset once just after it was written, on two members in each of two gates, with the cause not known
# (vocaro/queuekeeper#542).
APP_ACCESSIBILITY_LIMIT, APP_ACCESSIBILITY_RETRY = 60, 2
# Seconds `qk apple simulator-pool take` waits, once its member has booted, for the watch over the member's Spotlight, which
# ends with the command; an idle Mac takes about 10.
SPOTLIGHT_WAIT = 60


def qualified(prefix, name):
    return name if name.startswith("com.apple.") else prefix + name


def simctl(*arguments, timeout=600):
    """xcrun simctl's result, with a typed deadline that retains its historical status 124."""
    try:
        return subprocess.run(["xcrun", "simctl", *arguments], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return lifecycle.SimctlTimeout(arguments, timeout)


def rejected(result):
    """Whether simctl itself refused a command: a failure status it returned, not a deadline or a signal that
    stopped it, after which CoreSimulator may still finish what it was asked."""
    return result.returncode > 0 and not isinstance(result, lifecycle.SimctlTimeout)


class CreationUnconfirmed(RuntimeError):
    """A creation that lists no device and may still make one; its reservation is kept."""


default_owner = device_record.default_owner


# How many of the processes a take was started under its reservation names (take_callers).
TAKE_CALLERS = 4


def take_callers(limit=TAKE_CALLERS):
    """The processes this one was started under, nearest first, each {"pid", "start"}, up to limit of them and none
    past launchd: the script or session that keeps a taken member, which the take itself, ended at once, cannot
    stand for when a census of leftover processes asks whose the booted member is (offload_host.HOLDER_CALLERS).
    A shell's $(...) may put a short-lived subshell between them, hence more than the parent. [] when ps cannot
    list the processes: the callers only help that census, so a reservation never fails over them."""
    try:
        listing = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if listing.returncode != 0: return []
    listed = {}
    for parts in (line.split() for line in listing.stdout.splitlines()):
        if len(parts) > 2 and parts[0].isdigit() and parts[1].isdigit():
            listed[int(parts[0])] = (int(parts[1]), " ".join(parts[2:]))
    callers, parent = [], os.getppid()
    while parent > 1 and parent in listed and len(callers) < limit:
        callers.append({"pid": parent, "start": listed[parent][1]})
        parent = listed[parent][0]
    return callers


def default_devices(directory=None):
    """The UDIDs CoreSimulator's device set names as Xcode's default device for each runtime.

    The set keeps naming a default after it is deleted, so only a device simctl lists is one."""
    directory = Path(directory) if directory else Path.home() / "Library/Developer/CoreSimulator/Devices"
    try:
        with open(directory / "device_set.plist", "rb") as handle:
            defaults = plistlib.load(handle).get("DefaultDevices", {})
    except (OSError, plistlib.InvalidFileException, ValueError, AttributeError):
        return frozenset()
    return frozenset(udid.upper() for types in defaults.values() if isinstance(types, dict)
                     for udid in types.values() if isinstance(udid, str))


def listed_defaults(listing, defaults=None):
    """Xcode's default devices a `simctl list devices -j` listing holds, as `NAME (RUNTIME, UDID)`."""
    defaults = default_devices() if defaults is None else defaults
    return sorted(f"{entry.get('name')} ({runtime.rsplit('.', 1)[-1]}, {entry['udid'].upper()})"
                  for runtime, entries in listing.get("devices", {}).items() for entry in entries
                  if str(entry.get("udid", "")).upper() in defaults)


def canonical(udid):
    """A simulator's canonical uppercase UDID; ValueError for a name, `booted` or anything else."""
    try:
        return str(uuid.UUID(udid)).upper()
    except (ValueError, TypeError, AttributeError):
        raise ValueError(f"{udid!r} is not a simulator UDID: pass a pool member's UDID, never a name or `booted`, "
                         "which can select one of Xcode's default devices instead") from None


def configured(root):
    """The pool a project's queuekeeper.json names, or None."""
    try:
        return json.loads((Path(root) / "queuekeeper.json").read_text()).get("simulatorPool")
    except (OSError, ValueError, AttributeError):
        return None


def running(project=None):
    """The pool of the project a command runs in: the queuekeeper.json in the working directory, which a lane's
    is, and the launcher's project only where the directory has none. A launcher always names its own checkout,
    and the toolkit's, which names a pool of its own, runs in other projects' roots too."""
    here = Path.cwd()
    return configured(here if (here / "queuekeeper.json").exists() else project or here)


def instant(value):
    return device_record.moment(value)


def clear_domains(data, udid):
    """Remove the file providers' domain folders from the data of a shut-down device that is about to be deleted or
    erased, since simctl can do neither to a device that has one; how many were removed. data is the path simctl lists
    for the device udid: any other is left alone, and so is a link. What cannot be removed stays for simctl to
    report."""
    removed = 0
    if not data or Path(data).name != "data" or Path(data).parent.name.upper() != udid: return removed
    holder = Path(data) / PROVIDER_DOMAINS
    if holder.resolve() != Path(data).resolve() / PROVIDER_DOMAINS: return removed
    try: domains = [path for path in holder.iterdir() if path.is_dir() and not path.is_symlink()]
    except OSError: return removed
    for domain in domains:
        # Not shutil.rmtree: it opens each folder, and a domain's .Trash holds no data here to list, so that
        # times out (ETIMEDOUT). /bin/rm removes it.
        try: subprocess.run(["/bin/rm", "-rf", "--", str(domain)], capture_output=True, timeout=300)
        except (OSError, subprocess.SubprocessError): continue
        if not os.path.lexists(domain): removed += 1
    return removed


def marked_deleted(data, udid):
    """Whether CoreSimulator marked a device deleted, as it does before a deletion that it is then refused. Such a
    device stays listed and can be erased once clear_domains ran, but the mark stays and it never boots again
    ("Unable to boot deleted device"), so only its deletion is left (vocaro/queuekeeper#669, measured with Xcode
    27.3). False when its device.plist cannot be read."""
    if not data or Path(data).parent.name.upper() != udid: return False
    try:
        with (Path(data).parent / "device.plist").open("rb") as stream: device = plistlib.load(stream)
        return device.get("isDeleted") is True
    except (OSError, ValueError, AttributeError, ExpatError):
        return False


MARKED = ("simctl marked it deleted when a deletion failed, so it cannot boot; takes pass it over until pruning "
          "deletes it")


def listed_size(entry):
    """The bytes simctl's listing gives a device's data and logs, or None when it gives none. Reading the folder
    could give none either: `du` fails on a file provider's folder that is not downloaded."""
    return (entry.get("dataPathSize") or 0) + (entry.get("logPathSize") or 0) or None


@dataclass(frozen=True)
class Member:
    name: str
    udid: str
    label: str
    number: int
    device_type: str
    runtime: str
    state: str
    last_used: datetime = None
    available: bool = True
    data: str = None
    size: int = None

    @property
    def kind(self):
        return self.device_type, self.runtime


def members(pool, listing):
    """Every member of the pool in a `simctl list devices -j` listing, by kind and then number."""
    found = []
    for runtime, entries in listing.get("devices", {}).items():
        for entry in entries:
            name = entry.get("name", "")
            match = NUMBER.fullmatch(name[len(pool) + 1:]) if name.startswith(pool + " ") else None
            if match is None: continue
            found.append(Member(name, entry["udid"].upper(), match["label"], int(match["number"]),
                                entry.get("deviceTypeIdentifier", ""), runtime, entry.get("state", ""),
                                instant(entry.get("lastUsedAt") or entry.get("lastBootedAt")),
                                entry.get("isAvailable", True), entry.get("dataPath"), listed_size(entry)))
    return sorted(found, key=lambda member: (member.kind, member.number))


@dataclass(frozen=True)
class Template:
    """A kind's warmed template: never a member, never handed to a lane, only cloned."""
    name: str
    udid: str
    label: str
    device_type: str
    runtime: str
    state: str
    available: bool = True
    data: str = None
    last_used: datetime = None
    size: int = None

    @property
    def kind(self):
        return self.device_type, self.runtime


def template_name(pool, label, runtime):
    return f"{pool} {label} template ({runtime.rsplit('.', 1)[-1]})"


def templates(pool, listing):
    """Every warmed template of the pool in a `simctl list devices -j` listing, by kind."""
    found = []
    for runtime, entries in listing.get("devices", {}).items():
        for entry in entries:
            name = entry.get("name", "")
            match = TEMPLATE.fullmatch(name[len(pool) + 1:]) if name.startswith(pool + " ") else None
            if match is None or match["runtime"] != runtime.rsplit(".", 1)[-1]: continue
            found.append(Template(name, entry["udid"].upper(), match["label"], entry.get("deviceTypeIdentifier", ""),
                                  runtime, entry.get("state", ""), entry.get("isAvailable", True), entry.get("dataPath"),
                                  instant(entry.get("lastUsedAt") or entry.get("lastBootedAt")), listed_size(entry)))
    return sorted(found, key=lambda template: (template.kind, template.name))


def template_settled(entry):
    """(True, why) when the template's record entry says its voices settled, else (False, why)."""
    voices = ((entry or {}).get("template") or {}).get("voices") or {}
    if voices.get("settled"):
        return True, voices.get("outcome") or "its voices settled"
    return False, "its voices did not settle" + (f": {voices['outcome']}" if voices.get("outcome") else "")


def warm_failure(details):
    """Why the warm-up a template's record details describe failed, or None when every step passed: VoiceOver
    spoke with its sound cues off and the system's voices settled. A record from before voiceOverWarmed was
    written says whether VoiceOver spoke in its voiceOver."""
    details = details or {}
    settled, why = template_settled({"template": details})
    if not settled: return why
    spoke = details.get("voiceOverWarmed")
    if spoke is None: spoke = str(details.get("voiceOver") or "").startswith("spoke")
    if not spoke:
        seen = details.get("voiceOverObserved")
        return f"its VoiceOver was not warmed: {details.get('voiceOver') or 'nothing was recorded of it'}" + \
            (f" ({seen})" if seen else "")
    return None


def remake_pause(entry, builds, now):
    """When a take or creation may next remake the template, if its failed warm-ups in a row on these installed
    builds reached REMAKE_LIMIT and the last is within REMAKE_PAUSE, else None (REMAKE_LIMIT)."""
    failures = (entry or {}).get("warmFailures") or {}
    if failures.get("installedBuilds") != builds or failures.get("count", 0) < REMAKE_LIMIT: return None
    last = instant(failures.get("lastAt"))
    if last is None or now - last >= REMAKE_PAUSE: return None
    return last + REMAKE_PAUSE


def out_of_use(entry):
    """What the template's record entry says of its failed warm-ups in a row, for `list`, `check` and
    `qk disk`, or None when its last warm-up passed or none failed."""
    failures = (entry or {}).get("warmFailures") or {}
    if not failures.get("count"): return None
    return (f"out of use: {failures['count']} failed warm-up{'s' if failures['count'] != 1 else ''} in a row, the last "
            f"at {failures.get('lastAt')}: {failures.get('why')}")


def template_current(template, entry, builds):
    """(True, why) when the pool may clone new members from the template or copy it into a taken one, else
    (False, why). A template whose warm-up failed any step (warm_failure) is never either."""
    details = (entry or {}).get("template") or {}
    if not template.available:
        return False, "its runtime is no longer installed"
    if (entry or {}).get("device") != template.udid or details.get("udid") != template.udid:
        return False, "it was never warmed to the end"
    if "voices" not in details:
        return False, "it was warmed before templates settled the system's voices"
    # VoiceOver's setting is in the data container: a clone of a template it was left on in boots with it
    # on, and speaks through the Mac's output once the volume comes back. A record from before
    # voiceOverOff was written says so in its voiceOver.
    off = details.get("voiceOverOff")
    if off is None: off = "could not be confirmed off" not in str(details.get("voiceOver") or "")
    if not off:
        return False, "VoiceOver could not be confirmed off, so a clone would boot with it on"
    # devicectl reads the running system, so it can confirm VoiceOver off while the file a copy takes still says
    # on: the record of the template behind historical issue 263 said off, and its members booted with it on.
    if saved_voiceover_on(data_path({"dataPath": template.data}, template.udid)):
        return False, "its saved settings have VoiceOver on, so a clone or copy would boot with it on"
    if builds is not None and details.get("installedBuilds") != builds:
        return False, (f"the runtime moved: warmed on {details.get('runtimeBuild')} among builds "
                       f"{', '.join(details.get('installedBuilds') or []) or 'none'}, now {', '.join(builds) or 'none'}")
    failed = warm_failure(details)
    if failed:
        return False, f"its warm-up failed, so it is out of use: {failed}"
    return True, (f"warmed on runtime build {details.get('runtimeBuild')} at {details.get('warmedAt')}: "
                  f"{details.get('voiceOver')}; voices: {template_settled(entry)[1]}")


def origin(entry):
    """What a member's last take left it with, from its record entry: the template it was reset from or
    cloned from and when that was made, the state it kept, or that it was erased and why."""
    if not entry:
        return "no recorded take"
    when = f"last take {entry.get('reservedAt')}: "
    for key, verb in (("resetFrom", "reset from"), ("clonedFrom", "cloned from")):
        found = entry.get(key)
        # An entry written before 2026-11-04 names the template alone.
        if isinstance(found, str):
            return when + f"{verb} {found}"
        if found:
            return when + f"{verb} {found.get('template')}, made {found.get('warmedAt')}"
    if entry.get("keptState"):
        return when + "kept its state, not erased"
    if entry.get("erasedBecause"):
        return when + f"erased: {entry['erasedBecause']}"
    if entry.get("preservation") == PRESERVATION:
        return when + "erased"
    return "no recorded take"


def data_path(entry, udid):
    """A device's data folder, as simctl lists it, else where CoreSimulator's default device set keeps it."""
    return Path(entry.get("dataPath") or DEVICES / udid / "data")


def saved_voiceover_on(data):
    """Whether a shut-down device's data folder has VoiceOver saved on, the setting it boots with. A device that
    never saved the setting has it off, and a file that cannot be read says nothing of it."""
    try:
        with open(Path(data) / ACCESSIBILITY_SETTINGS, "rb") as stream:
            saved = plistlib.load(stream)
    except (OSError, ValueError, ExpatError):
        return False
    return isinstance(saved, dict) and bool(saved.get(VOICEOVER_SETTING))


def libc():
    found = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    found.clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    found.clonefile.restype = ctypes.c_int
    return found


def copy_data(source, target):
    """Replace the folder target with a clone of the folder source: clonefile(2), which APFS makes in a
    moment whatever the size, the files sharing their blocks with the source until written, every mode,
    owner, time, flag and extended attribute kept, and symbolic links as they are. A 2.2 GB template of
    16,810 entries cloned in 0.24 s where `cp -c -R` took 2.3 s and `cp -c -R -p` 12.5 s, adding a
    provenance attribute to 9,209 files (2026-11-04). OSError when the clone fails, as across volumes;
    the old target is gone by then, so the caller erases the device."""
    source, target = Path(source), Path(target)
    if target.is_symlink() or target.is_file(): target.unlink()
    elif target.exists(): shutil.rmtree(target)
    if libc().clonefile(os.fsencode(str(source)), os.fsencode(str(target)), CLONE_NOFOLLOW) != 0:
        number = ctypes.get_errno()
        raise OSError(number, f"clonefile: {os.strerror(number)}", str(source), None, str(target))


# Another device's folder in a symbolic link's target: its data or its logs.
FOREIGN = re.compile(r"(?<=/CoreSimulator/Devices/)([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})(?=/|$)"
                     r"|(?<=/Logs/CoreSimulator/)([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})(?=/|$)")
# LaunchServices' store, which keeps each container's absolute path: the copy's names the source's folders,
# so simctl get_app_container, and the system's own lookups, answered with the template's Files storage
# until it was removed. The system rebuilds it at the next boot.
LAUNCH_SERVICES = Path("var/db/lsd")
# Where a data folder keeps the setting VoiceOver boots with.
ACCESSIBILITY_SETTINGS = Path("Library/Preferences/com.apple.Accessibility.plist")
VOICEOVER_SETTING = "VoiceOverTouchEnabled"


def foreign(target, udid):
    """The other device a link target names, else None."""
    for match in FOREIGN.finditer(target):
        named = match.group(1) or match.group(2)
        if named != udid: return named
    return None


def relocate(data, udid):
    """Make a copied data folder its own device's: every symbolic link into another device's data or logs is
    pointed at this device's, and LaunchServices' store, which keeps the copy's source's container paths, is
    removed for the boot to rebuild. Without it the member's app-group containers, Files' storage among them,
    resolved into the template's folder, so lanes staged books into the template and members shared one
    storage. The number of links changed."""
    data, changed = Path(data), 0
    for folder, names, files in os.walk(data):
        for name in names + files:
            path = Path(folder) / name
            if not path.is_symlink(): continue
            target = os.readlink(path)
            if foreign(target, udid) is None: continue
            fixed = FOREIGN.sub(udid, target)
            path.unlink()
            os.symlink(fixed, path)
            changed += 1
    store = data / LAUNCH_SERVICES
    if store.is_dir():
        for path in store.glob("*.csstore"): path.unlink()
    return changed


def stray(data, udid):
    """Where a data folder still points into another device: the first link that does, or LaunchServices'
    copied store, else None. A reset or clone that leaves one is not used."""
    data = Path(data)
    for folder, names, files in os.walk(data):
        for name in names + files:
            path = Path(folder) / name
            if path.is_symlink() and foreign(os.readlink(path), udid) is not None:
                return f"{path.relative_to(data)} links to {os.readlink(path)}"
    store = data / LAUNCH_SERVICES
    if store.is_dir() and any(store.glob("*.csstore")):
        return f"{LAUNCH_SERVICES} still holds the copied LaunchServices store"
    return None


def entries_for(member, record):
    """The record's entries for a member: its name's, and any other key naming its UDID."""
    return {key: entry for key, entry in record.get("devices", {}).items() if isinstance(entry, dict) and
            (key == member.name or str(entry.get("device") or "").upper() == member.udid)}


def prune_failed(entry):
    """Whether an entry's last reservation was a prune whose deletion failed: its release is no use of the device,
    which was unused and released long enough before it, so it delays no other try."""
    return bool(entry.get(DELETION_FAILED)) and str(entry.get("run")).startswith(PRUNING_FAILED)


def last_release(entry):
    """The release that ended the last use a released entry knows of, as {"releasedAt": stamp}, or {} when it knows
    of none. A try that never handed the device out is no use; the release before it counts on."""
    if isinstance(entry.get(NOT_HANDED_OUT), dict): return entry[NOT_HANDED_OUT]
    # What the first version of a recorded failed prune wrote.
    return {} if prune_failed(entry) else {"releasedAt": entry.get("releasedAt")}


def prunable(member, pool_members, entries, now, idle_kinds=False, kind_after=KIND_PRUNE_AFTER):
    """(True, reason) when the pruning rule lets a session delete the member, else (False, reason). The
    lowest-numbered member of its kind goes only with idle_kinds, which a requested prune passes and a take's
    never does, and only once every member of the kind is unused for kind_after: KIND_PRUNE_AFTER, or the
    shorter limit `qk disk` gives when the volume is short of space. A member marked deleted never boots again, so
    it keeps no kind: it goes like any other, and the lowest-numbered of the rest keeps the kind."""
    broken = marked_deleted(member.data, member.udid)
    kind = [other for other in pool_members if other.kind == member.kind
            and (other.udid == member.udid or not marked_deleted(other.data, other.udid))]
    after = PRUNE_AFTER if kind_after else timedelta(0)
    if not broken and member.number == min(other.number for other in kind):
        keeps = "the lowest-numbered member of its kind, which keeps the kind and its approval"
        if not idle_kinds: return False, keeps
        after = max(kind_after, after)
        used = [other for other in kind if other.udid != member.udid and
                (other.state != "Shutdown" or other.last_used is None or now - other.last_used <= after)]
        if used:
            return False, f"{keeps} while {used[0].name} is in use or was within {span(after)}"
    if member.state != "Shutdown":
        return False, f"{member.state}: a session is using it"
    if member.last_used is None:
        return False, "simctl records no last use"
    if now - member.last_used <= after:
        return False, f"last used {member.last_used:%Y-%m-%d %H:%M}, within {span(after)}" + \
            ("" if after is PRUNE_AFTER else ", and the lowest-numbered member of its kind, which keeps the kind "
             "and its approval until then")
    for key, entry in entries.items():
        if device_record.condition(entry) != "released":
            return False, f"its record entry {key} is {device_record.condition(entry)}"
        if not (last := last_release(entry)): continue
        released = instant(last.get("releasedAt"))
        if released is None or now - released <= after:
            return False, f"its record entry {key} was released {last.get('releasedAt') or 'at an unrecorded time'}"
    gone = "" if member.available else "; its runtime is no longer installed"
    last = "" if after is PRUNE_AFTER else ", the last member of a kind unused as long"
    return True, f"unused since {member.last_used:%Y-%m-%d %H:%M}, more than {span(after)}{last}{gone}"


def template_prunable(template, pool_members, entries, now, after=KIND_PRUNE_AFTER):
    """(True, reason) when a requested prune may delete the template, else (False, reason): its runtime is no
    longer installed, or its kind has no member left and neither it nor its record entry shows a use within
    after (KIND_PRUNE_AFTER, or the shorter limit `qk disk` gives). The next new member of the kind warms another."""
    if after: after = max(after, PRUNE_AFTER)
    if not template.available:
        return True, "its runtime is no longer installed"
    kept = "members are reset from it and new members cloned from it"
    if any(member.kind == template.kind for member in pool_members):
        return False, f"its kind has members: {kept}"
    if template.last_used is None:
        return False, "simctl records no last use"
    if now - template.last_used <= after:
        return False, f"last used {template.last_used:%Y-%m-%d %H:%M}, within {span(after)}"
    for key, entry in entries.items():
        if device_record.condition(entry) != "released":
            return False, f"its record entry {key} is {device_record.condition(entry)}"
        if not (last := last_release(entry)): continue
        released = instant(last.get("releasedAt"))
        if released is None or now - released <= after:
            return False, f"its record entry {key} was released {last.get('releasedAt') or 'at an unrecorded time'}"
    return True, (f"its kind has no member left and it is unused since {template.last_used:%Y-%m-%d %H:%M}, "
                  f"more than {span(after)}")


def deletion_failed(device, record):
    """What the record says of a listed member's or template's failed deletion, or None. An entry for another
    device under the same name says nothing of this one."""
    entry = record.get("devices", {}).get(device.name)
    if not isinstance(entry, dict) or str(entry.get("device") or "").upper() != device.udid: return None
    return entry.get(DELETION_FAILED) or None


def deletion_retry(failed):
    """When a take may try the failed deletion again, or None when only a requested prune does: simctl was
    refused permission, which no wait changes."""
    if failed.get("refused"): return None
    pause = min(DELETION_RETRY * 2 ** min(failed.get("count", 1) - 1, 10), DELETION_RETRY_LONGEST)
    return (instant(failed.get("at")) or datetime.min.replace(tzinfo=timezone.utc)) + pause


def retry_words(pool, udid):
    return ["apple", "simulator-pool", "--pool", pool, "prune", udid]


def deletion_said(pool, device, failed):
    """A failed deletion in words, for the pool's list, `qk doctor` and `qk disk`: when, how often, the error,
    what the device occupies, when takes try again and the command that does now."""
    again = deletion_retry(failed)
    size = f"it occupies {disk.human(device.size)}; " if device.size else ""
    return (f"deletion failed {failed.get('count', 1)} time{'s' if failed.get('count', 1) != 1 else ''}, last at "
            f"{failed.get('at')}: {' '.join(str(failed.get('error')).split())}; {size}"
            + ("takes no longer try it" if again is None else f"a take tries again after {again:%Y-%m-%d %H:%M} UTC")
            + f"; to try now, run `{qk_said(retry_words(pool, device.udid))}`")


def undeleted(pool, listing, record):
    """Each listed member or template whose deletion failed, with what the record says of it."""
    return [(device, failed) for device in [*members(pool, listing), *templates(pool, listing)]
            if (failed := deletion_failed(device, record)) is not None]


def broken(pool, listing, record):
    """Each listed member that simctl marked deleted and whose deletion has no failure on record, which undeleted
    gives: a deletion by hand or by an older Queuekeeper left it so."""
    return [member for member in members(pool, listing)
            if marked_deleted(member.data, member.udid) and deletion_failed(member, record) is None]


def broken_said(pool, member):
    """A broken member in words, for `qk doctor`."""
    size = f"it occupies {disk.human(member.size)}; " if member.size else ""
    return (f"{MARKED}; {size}a take of its kind deletes it once it is unused for {span(PRUNE_AFTER)}, as does "
            f"`{qk_said(retry_words(pool, member.udid))}`")


def span(delta):
    """A limit as words: in days when it is two whole days or more, else in hours."""
    hours = delta / timedelta(hours=1)
    if hours >= 48 and hours % 24 == 0: return f"{hours / 24:g} days"
    return f"{round(hours, 1):g} hour{'s' if hours != 1 else ''}"


@dataclass
class Lease:
    """A member this owner holds: its record key and the revision its last change left. kept says the take
    did not erase it, reset names the template the take copied into it, and cloned names the template a new
    member was cloned from."""
    key: str
    udid: str
    revision: int
    created: bool = False
    kept: bool = False
    cloned: str = None
    reset: str = None
    # The watch over its Spotlight while it boots (spotlight.Lift), and why a boot that finished gave no member to use.
    spotlight: object = field(default=None, repr=False, compare=False)
    unusable: str = field(default=None, compare=False)


class Pool(Holds):
    def __init__(self, name, *, owner, record=None, run=None, log=None, clock=None, warm=True, sleep=time.sleep,
                 alone=False, hold=HOLD, hold_log=None):
        """hold is how long each reservation is expected to last, TAKE_HOLD for `take`. warm warms a new template, by default template.warm; None keeps no templates: it creates new members
        instead of cloning them and erases taken ones instead of resetting them. sleep waits for a held template.
        alone says that this process holds what it reserves only while it runs, as a run does that releases its
        members when it ends, so that reap may release one whose holder has gone before its expected release
        (devices.ALONE); never for `qk apple simulator-pool take`, whose session holds a member once it has ended.
        hold_log is the directory of the log of take holds (offload_host.HOLD_LOG), by default the reap log's."""
        if not name:
            raise ValueError("a pool needs its name")
        self.name, self.owner, self.run = name, owner, run or simctl
        self.record = record or device_record.Record()
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.warm = warmed.warm if warm is True else warm
        self.sleep = sleep
        self.hold = hold
        self.alone = alone
        self.hold_log = hold_log
        # The templates a take has warmed, while one runs: it warms each at most once (template's bounded).
        self._warmed = None

    def listing(self):
        result = self.run("list", "devices", "-j", timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"simctl list failed with status {result.returncode}: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def members(self, listing=None):
        return members(self.name, listing or self.listing())

    def check(self, udid, listing=None, defaults=None):
        """The member this UDID names. Any other device's UDID, or anything but a UDID, is refused."""
        udid = canonical(udid)
        listing = listing or self.listing()
        member = next((member for member in self.members(listing) if member.udid == udid), None)
        if member is not None:
            return member
        entry = next((entry for entries in listing.get("devices", {}).values() for entry in entries
                      if str(entry.get("udid", "")).upper() == udid), None)
        if entry is None:
            raise RuntimeError(f"simctl lists no simulator {udid}")
        template = next((template for template in templates(self.name, listing) if template.udid == udid), None)
        failed = out_of_use(self.record.entry(template.name)) if template is not None else None
        kind = "one of Xcode's default devices" if udid in (default_devices() if defaults is None else defaults) \
            else "the pool's warmed template, which is only cloned, never tested on, and a device" \
            + (f" {failed} until the pool remakes it," if failed else "") \
            if template is not None else "a device"
        raise RuntimeError(f"{entry.get('name')} ({udid}) is {kind} outside the {self.name} simulator pool: take a "
                           "member with `qk apple simulator-pool take --device TYPE --runtime RUNTIME` and pass its UDID")

    def check_held(self, udid, listing=None, defaults=None):
        """The member this UDID names, when this owner holds a live reservation of it: its record entry,
        under the member's name or any key naming its UDID, is held or in an active run for this owner.
        Anything check refuses is refused, and so is a member that is unreserved, held by another owner,
        or only in an orphaned or uncertain reservation, which a recovery settles first."""
        member = self.check(udid, listing, defaults)
        if not self.owner:
            raise ValueError(f"name the owner whose reservation holds {member.name}: --owner, "
                             f"${device_record.OWNER} or the agent's session")
        entries = entries_for(member, self.record.load())
        conditions = {key: device_record.condition(entry) for key, entry in entries.items()}
        if any(entry.get("ownerChatID") == self.owner and str(entry.get("device") or "").upper() == member.udid
               and conditions[key] in {"held", "active"} for key, entry in entries.items()):
            return member
        live = {key: entry for key, entry in entries.items() if conditions[key] != "released"}
        ours = [key for key, entry in live.items() if entry.get("ownerChatID") == self.owner]
        if ours:
            why = f"its reservation {ours[0]} is {conditions[ours[0]]}: recover it before using the member"
        elif live:
            key, entry = next(iter(live.items()))
            why = f"{entry.get('ownerChatID') or 'another session'} holds it ({key})"
        else:
            why = "nobody holds it"
        raise device_record.Refused(f"{member.name} ({member.udid}) is a {self.name} pool member that {self.owner} "
                                    f"holds no reservation of; {why}. Take one with `qk apple simulator-pool take "
                                    "--device TYPE --runtime RUNTIME` and pass the UDID it prints")

    def state(self, udid):
        """A fresh observation of this exact device, or None when simctl no longer lists it."""
        return next((entry.get("state") for entries in self.listing().get("devices", {}).values()
                     for entry in entries if entry["udid"].upper() == udid), None)

    def entries(self, listing=None):
        """Each listed device's `simctl list devices` entry, by UDID."""
        return {entry["udid"].upper(): entry for entries in (listing or self.listing()).get("devices", {}).values()
                for entry in entries}

    def label(self, device_type):
        """A new member's label: its device type's display name, such as iPhone 17 Pro."""
        result = self.run("list", "devicetypes", "-j", timeout=120)
        try:
            names = {item["identifier"]: item["name"] for item in json.loads(result.stdout)["devicetypes"]}
        except (ValueError, KeyError, TypeError):
            names = {}
        return names.get(device_type) or device_type.rsplit(".", 1)[-1]

    def installed_builds(self, runtime):
        """The builds simctl lists installed for a runtime identifier, sorted; None when it cannot list them."""
        result = self.run("list", "runtimes", "-j", timeout=120)
        try:
            entries = json.loads(result.stdout)["runtimes"]
            return sorted({entry["buildversion"] for entry in entries if entry.get("identifier") == runtime
                           and entry.get("isAvailable", True) and entry.get("buildversion")})
        except (ValueError, KeyError, TypeError):
            return None

    def kind_label(self, device_type, runtime, found=None):
        """The pool's own label for the kind, else for the device type, else the type's display name."""
        found = self.members() if found is None else found
        return next((member.label for member in found if member.kind == (device_type, runtime)), None) \
            or next((member.label for member in found if member.device_type == device_type), None) \
            or self.label(device_type)

    def templates(self, listing=None):
        """Each warmed template with whether new members may be cloned from it, and why."""
        listing = listing or self.listing()
        record, builds = self.record.load(), {}
        return [(template, *template_current(template, record["devices"].get(template.name),
                                             builds.setdefault(template.runtime, self.installed_builds(template.runtime))))
                for template in templates(self.name, listing)]

    def template(self, device_type, runtime, label, purpose, *, boot_timeout=warmed.TAKE_BOOT,
                 voiceover_limit=warmed.TAKE_VOICEOVER_LIMIT, voices_limit=warmed.TAKE_VOICES_LIMIT,
                 bounded=True, refresh=False, wait=TEMPLATE_WAIT, use="clone", current_only=False):
        """(lease, None): a held, shut-down, current template of the kind, to clone a new member from or to
        copy into a taken one, warmed first when the kind has none current, as when its runtime's installed
        builds changed, it predates settled voices or its warm-up failed a step; else (None, why), why None
        only while the pool keeps no templates. The caller releases the lease once it has cloned or copied.

        A template whose warm-up fails is never handed back: its record's warmFailures counts the failures in
        a row on the runtime's installed builds, and the next call remakes it. bounded, as a take's calls are,
        remakes it once a take at most, and after REMAKE_LIMIT failures in a row only once REMAKE_PAUSE has
        passed (remake_pause); why then says it needs remaking. `qk apple simulator-pool template` passes bounded
        False with the full limits, and refresh replaces the template whatever its state. While another
        session holds the template, as for its own copy or clone of a few seconds, this waits up to wait
        seconds. A take warms within the shorter template.TAKE_* limits, so that a kind's first creation or
        reset does not eat a lane's time. use, clone or copy, names what the caller does with the template,
        for the reasons. current_only copies an existing current, shut-down template or declines without warming."""
        if self.warm is None: return None, None
        used = {"clone": "cloned", "copy": "copied"}[use]
        device_type, runtime = qualified(DEVICE_TYPE, device_type), qualified(RUNTIME, runtime)
        builds = self.installed_builds(runtime)
        if not builds:
            return None, f"no installed build of {runtime} could be read, so no template is warmed or {used}"
        key = template_name(self.name, label, runtime)
        found = [template for template in templates(self.name, self.listing()) if template.name == key]
        if len(found) > 1:
            return None, f"{len(found)} simulators are named {key}; none is {used} or replaced"
        existing = found[0] if found else None

        def unheld():
            current = self.record.entry(key)
            if current is not None and device_record.condition(current) != "released":
                raise device_record.Held(f"{key} is {device_record.condition(current)} by {current.get('ownerChatID')}")
            return current
        try:
            current = device_record.await_template(unheld, wait=wait, poll=TEMPLATE_POLL, sleep=self.sleep)
        except device_record.Held as held:
            if held.waited: self.log(f"WAITED {held.waited} s for {key}, still held")
            return None, str(held)
        current_now, why = template_current(existing, current, builds) if existing is not None else (False, None)
        if refresh and existing is not None:
            current_now, why = False, "qk apple simulator-pool template --refresh asked for a new one"
        if current_only:
            if not current_now or existing.kind != (device_type, runtime):
                return None, f"{key}: {why or 'no current template of this kind'}"
            if existing.state != "Shutdown":
                return None, f"{key} is {existing.state}, not Shutdown"
        if not current_now and bounded and not refresh:
            if self._warmed is not None and key in self._warmed:
                return None, (f"{key}: {why or 'its warm-up failed'}; it was warmed once in this take already, and the "
                              "next take remakes it")
            until = remake_pause(current, builds, self.clock())
            if until is not None:
                return None, (f"{key} needs remaking, {out_of_use(current)}; no take remakes it before "
                              f"{until.isoformat(timespec='minutes')}: {self.refresh_hint(device_type, runtime)}")
        usable = existing is not None and existing.kind == (device_type, runtime) and current_now
        details = {"template": current["template"]} if usable else {}
        if self._warmed is not None and not self.alone:
            details[TEMPLATE_FOR_TAKE] = self.name
        # The count of failed warm-ups in a row stays with the name across reservations.
        if (current or {}).get("warmFailures"): details["warmFailures"] = current["warmFailures"]
        try:
            revision = self._reserve(key, (f"{'Copy' if use == 'copy' else 'Clone'} the template for {purpose}" if usable
                                           else f"Warm the template for {purpose}"),
                                     existing.udid if existing else None,
                                     revision=(current or {}).get("revision", 0), **details)
        except device_record.Refused as error:
            return None, f"{key}: {error}"
        lease = Lease(key, existing.udid if existing else None, revision)

        def find(lease):
            # A fresh observation under the reservation: never clone, delete or boot a device booted since.
            if existing is not None and self.state(existing.udid) != "Shutdown":
                raise device_record.Unprepared(f"{key} is no longer shut down; its reservation is kept for recovery")
            return (lease, None) if usable else None

        def create(lease):
            nonlocal why
            if existing is not None:
                if existing.kind != (device_type, runtime): why = f"it is a {existing.device_type}, not a {device_type}"
                deleted = self.run("delete", existing.udid, timeout=300)
                if deleted.returncode != 0 or self.state(existing.udid) is not None:
                    self.release(lease, outcome=f"Not replaced: simctl delete exited {deleted.returncode}",
                                 shutdown=False)
                    raise device_record.Unprepared(f"{key} ({existing.udid}) could not be replaced: simctl delete "
                                                   f"exited {deleted.returncode}")
                self.log(f"REPLACED the template {key} ({existing.udid}): {why}")
                lease.revision = self.record.update(key, owner=self.owner, revision=lease.revision, device=None,
                                                    replaced={"udid": existing.udid, "why": why,
                                                              "at": self.clock().isoformat()})["revision"]
                lease.udid = None
            created = self.run("create", key, device_type, runtime, timeout=300)
            udid = created.stdout.strip().upper() if created.returncode == 0 else None
            if udid is None:
                stored = [entry["udid"].upper() for entries in self.listing().get("devices", {}).values()
                          for entry in entries if entry.get("name") == key]
                if len(stored) != 1:
                    if not stored and rejected(created):
                        self.record.release(key, owner=self.owner, revision=lease.revision,
                                            outcome="Not warmed: the template was not created",
                                            restoration="Nothing was created")
                    else:
                        lease.revision = self.record.update(key, owner=self.owner, revision=lease.revision,
                                                            **{UNCONFIRMED: self.name})["revision"]
                    raise device_record.Unprepared(f"simctl create {key} failed with status {created.returncode}: "
                                                   f"{created.stderr.strip()}")
                udid = stored[0]
            lease.udid = udid
            entry = self.record.update(key, owner=self.owner, revision=lease.revision, device=udid,
                                       createdAt=self.clock().isoformat())
            lease.revision = entry["revision"]
            if created.returncode == 0 and entry.get(device_record.HOLDER):
                device = self.entries().get(udid) or {}
                marker = reap_host.template_marker(device)
                if marker is not None:
                    with marker.open("x") as stream:
                        json.dump({"version": 1, "pool": self.name, "udid": udid, "name": key, "runtime": runtime,
                                   "holder": entry[device_record.HOLDER]}, stream)

        def failed(lease, reason):
            """Record a failed warm-up of the held template and say what follows: the next take remakes it, or
            after REMAKE_LIMIT failures in a row it needs remaking."""
            before = (self.record.entry(key) or {}).get("warmFailures") or {}
            count = before.get("count", 0) + 1 if before.get("installedBuilds") == builds else 1
            failures = {"count": count, "installedBuilds": builds, "lastAt": self.clock().isoformat(),
                        "udid": lease.udid, "why": reason}
            lease.revision = self.record.update(key, owner=self.owner, revision=lease.revision,
                                                warmFailures=failures)["revision"]
            if count < REMAKE_LIMIT:
                then = f"the next take or creation remakes it ({count} of {REMAKE_LIMIT} failed warm-ups in a row)"
            else:
                until = remake_pause({"warmFailures": failures}, builds, self.clock())
                then = (f"it needs remaking: {count} warm-ups failed in a row, so no take remakes it before "
                        f"{until.isoformat(timespec='minutes')}; {self.refresh_hint(device_type, runtime)}")
            self.log(f"OUT OF USE the template {key} ({lease.udid}): {reason}; {then}")
            return then

        def warm(lease):
            if self._warmed is not None: self._warmed.add(key)
            self.log(f"WARMING the template {key} ({lease.udid}): boot, VoiceOver until it speaks, then the system's "
                     "voices twice with a reboot between")
            try:
                return self.warm(lease.udid, runtime, simctl=self.run, boot_timeout=boot_timeout,
                                 voiceover_limit=voiceover_limit, voices_limit=voices_limit)
            except warmed.WarmFailed as error:
                then = failed(lease, f"it was not warmed: {error}")
                self.release(lease, outcome=f"Not warmed: {error}")
                raise device_record.Unprepared(f"{key} ({lease.udid}) was not warmed: {error}; {then}") from None

        def ready(lease, warmth):
            udid = lease.udid
            lease.revision = self.record.update(key, owner=self.owner, revision=lease.revision, template={
                "udid": udid, "deviceType": device_type, "runtime": runtime, "installedBuilds": builds,
                "warmedAt": self.clock().isoformat(), **warmth})["revision"]
            self.run("shutdown", udid, timeout=300)
            if self.state(udid) != "Shutdown":
                self.release(lease, outcome="Warmed, but its shutdown could not be confirmed", shutdown=False)
                raise device_record.Unprepared(f"{key} ({udid}) was warmed, but its shutdown could not be confirmed")
            # Read once it is shut down, when the system has written what the copy will take.
            data = (self.entries().get(udid) or {}).get("dataPath")
            clonable, reason = template_current(Template(key, udid, label, device_type, runtime, "Shutdown", data=data),
                                                self.record.entry(key), builds)
            if not clonable:
                # Never cloned or copied: the next creation or take replaces it, within its bound.
                then = failed(lease, reason)
                self.release(lease, outcome=f"Warmed, not {used}: {reason}", shutdown=False)
                raise device_record.Unprepared(f"{key} ({udid}) is not {used}: {reason}; {then}")
            voices = warmth.get("voices") or {}
            lease.revision = self.record.update(key, owner=self.owner, revision=lease.revision,
                                                warmFailures=None)["revision"]
            self.log(f"WARMED the template {key} ({udid}) on runtime build {warmth['runtimeBuild']}: "
                     f"{warmth.get('voiceOver')}; voices: {voices.get('outcome')}")
            return lease, None

        def abandon(lease, error):
            if lease.udid is not None:
                self.release(lease, outcome=f"Stopped while preparing the template for {purpose}")
            else:
                # Stopped before a UDID was recorded, as during simctl create or after a stale template's
                # delete: release the name unless a device of that name now exists, which keeps it for
                # recovery, as create() does for a member.
                held = self.record.entry(key) or {}
                try:
                    if held.get("revision") == lease.revision and not held.get("device") and not self._named(key):
                        self.record.release(key, owner=self.owner, revision=lease.revision,
                                            outcome=f"Not warmed: {str(error) or type(error).__name__}",
                                            restoration="Nothing was created")
                    else:
                        if held.get("revision") == lease.revision:
                            self.record.update(key, owner=self.owner, revision=lease.revision,
                                               **{UNCONFIRMED: self.name})
                        self.log(f"{key}: stopped with a device of its name stored but not recorded; its reservation "
                                 "is kept for recovery")
                except (OSError, ValueError, RuntimeError, TimeoutError) as cleanup:
                    if not isinstance(error, Stopped): raise
                    self.log(f"{key}: reservation kept for recovery: {cleanup}")

        try:
            return device_record.prepare_template(lease, find=find, create=create, warm=warm, ready=ready,
                                                  abandon=abandon)
        except device_record.Unprepared as error:
            return None, str(error)

    @staticmethod
    def refresh_hint(device_type, runtime):
        return (f"refresh it with `qk apple simulator-pool template --device {device_type.rsplit('.', 1)[-1]} --runtime "
                f"{runtime.rsplit('.', 1)[-1]} --refresh`")

    def reset(self, lease, source, *, purpose):
        """Copy the template source holds into the member lease holds, in place of an erase: (True, None) once
        the member carries the template's data, else (False, why), the member left for the caller to erase.

        The copy keeps the member's identity: its device.plist, and with it its UDID, name and the simulator
        tool's approval, stay, and only its data folder changes, to a clone of the template's (copy_data,
        clonefile(2), a moment for 2 GB). `simctl clone` would make a device with a new UDID, which the device
        record keys on and the simulator tool asks the owner to approve again. `simctl erase` runs first, so
        that the member starts from its own pristine state and a copy that fails leaves it erased, or the
        caller's erase after a failed copy does."""
        found = self.entries()
        member, template = found.get(lease.udid), found.get(source.udid)
        details = (self.record.entry(source.key) or {}).get("template") or {}
        if member is None or template is None:
            return False, f"simctl no longer lists {lease.key if member is None else source.key}"
        if member.get("state") != "Shutdown" or template.get("state") != "Shutdown":
            return False, f"{lease.key if member.get('state') != 'Shutdown' else source.key} is no longer shut down"
        target = data_path(member, lease.udid)
        # APFS clones share blocks. As in qk disk, observe the volume across the operation
        # rather than counting files. Other work on that volume can move the reading either way.
        before = disk.free_space(target)
        started = time.monotonic()
        erased = self._erase(lease)
        if erased.returncode != 0:
            return False, f"simctl erase {lease.key} exited {erased.returncode}: {erased.stderr.strip()}"
        try:
            copy_data(data_path(template, source.udid), target)
        except OSError as error:
            return False, f"the copy of {source.key}'s data into {lease.key} failed: {error}"
        try:
            relocate(target, lease.udid)
        except OSError as error:
            return False, f"the copy of {source.key}'s data into {lease.key} could not be made its own: {error}"
        left = stray(target, lease.udid)
        if left is not None:
            return False, f"the copy of {source.key}'s data into {lease.key} still points into another device: {left}"
        seconds = round(time.monotonic() - started, 1)
        after = disk.free_space(target)
        freed = None if before is None or after is None else after - before
        change = "unknown" if freed is None else f"{'-' if freed < 0 else '+'}{disk.human(abs(freed))}"
        voices = details.get("voices") or {}
        lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision, resetFrom={
            "template": source.key, "udid": source.udid, "runtimeBuild": details.get("runtimeBuild"),
            "warmedAt": details.get("warmedAt"), "at": self.clock().isoformat(), "seconds": seconds,
            "freeBefore": before, "freeAfter": after, "freed": freed,
            "voices": {use: (voices.get(use) or {}).get("seconds") for use in ("firstUse", "secondUse")}},
            preservation=RESET.format(template=source.key, at=details.get("warmedAt"),
                                      build=details.get("runtimeBuild")))["revision"]
        self._forget_failure(lease)
        lease.reset = source.key
        self.log(f"RESET {lease.key} ({lease.udid}) from {source.key}, made {details.get('warmedAt')} on runtime build "
                 f"{details.get('runtimeBuild')}, in {seconds} s, change in volume free space {change}")
        return True, None

    def extend(self, udid, hold=TAKE_HOLD):
        """Move the expected release of this owner's live reservation of a member to hold from now; the new
        expected release. Anything check_held refuses is refused."""
        member = self.check_held(udid)
        lease = self.held(member.udid)
        return self.extend_hold(lease.key, lease.revision, hold)

    def _reserve(self, key, purpose, device=None, revision=None, taken=False, **details):
        """Reserve a key at the revision read, by default its current one; the new revision. The
        entry names this process as its holder, by its PID and start, so that a census of leftover
        processes counts the booted member as a live run's while this process is one of that run's.
        The holder only helps that census, so a start that `ps` cannot give (a project's tests may run
        the pool with no `ps` on PATH) leaves it out rather than failing the reservation. taken marks a
        member's reservation by a take or creation that a session, not a run, holds (offload_host.TAKEN)."""
        if not self.owner:
            raise ValueError(f"name the owner whose reservation takes {key}")
        current = self.record.entry(key)
        if revision is None:
            revision = current.get("revision", 0) if current else 0
        # A failed deletion stays on record while the entry names the same device (_forget_failure clears it).
        if current and device is not None and str(current.get("device") or "").upper() == device.upper() and \
                current.get(DELETION_FAILED):
            details[DELETION_FAILED] = current[DELETION_FAILED]
        try:
            start = process_start(os.getpid())
        except OSError:
            start = None
        if start is not None:
            details[device_record.HOLDER] = {"pid": os.getpid(), "start": start}
            if self.alone: details[device_record.ALONE] = True
        if taken and not self.alone:
            details[offload_host.TAKEN] = self.name
            if start is not None and (callers := take_callers()): details[device_record.HOLDER_CALLERS] = callers
        entry = self.record.reserve(key, owner=self.owner, revision=revision, device=device, purpose=purpose,
                                    release_by=self.release_by(), details=details)
        return entry["revision"]

    def take(self, device_type, runtime, **options):
        """_take's member, warming each template at most once (template's bounded)."""
        outer = self._warmed
        if outer is None: self._warmed = set()
        try:
            return self._take(device_type, runtime, **options)
        finally:
            self._warmed = outer

    def _take(self, device_type, runtime, *, purpose, label=None, preservation=None, prune=True, keep_state=False,
              erase=False, exclude=()):
        """A free member of the kind, reserved and reset from the kind's warmed template, or erased when no
        template whose warm-up passed can be copied, or a new one; the caller boots it.

        erase erases the member as before this reset existed, for a lane that wants pristine data, and the
        record says it was asked for. keep_state reserves the member without resetting or erasing it, for a
        lane that needs no fresh installation: it keeps what earlier holders left, their apps and data among
        it, and boots without the first boot's data migration. Its preservation note says so. A member whose UDID
        is in exclude is passed over, as take_booted passes over one whose boot it saw fail."""
        device_type, runtime = qualified(DEVICE_TYPE, device_type), qualified(RUNTIME, runtime)
        if prune: self.prune(device_type, runtime)
        listing = self.listing()
        record = self.record.load()
        candidates = (member for member in self.members(listing)
                      if member.kind == (device_type, runtime) and member.state == "Shutdown" and member.available
                      # A device whose deletion was refused stays marked deleted and cannot boot, even once erased
                      # (vocaro/queuekeeper#669). It is not reserved either, so that its hour before pruning runs on.
                      and not (deletion_failed(member, record) or {}).get("refused")
                      and not marked_deleted(member.data, member.udid)
                      and member.udid not in exclude and all(device_record.condition(entry) == "released"
                                                            for entry in entries_for(member, record).values()))
        details = {"preservation": preservation or (KEPT_STATE if keep_state else PRESERVATION)}
        if keep_state: details["keptState"] = True
        reserved = {}

        def lease_of(member, revision):
            reserved[member.udid] = member
            return Lease(member.name, member.udid, revision, kept=keep_state)

        def reset(lease):
            """(erased, why) once the member is reset, erased or kept as asked, None when it was booted since the
            listing, its reservation kept for recovery, or why it cannot be used, as a string."""
            erased, why = None, None
            # The listing predates the reservation. Never reset, erase or boot a device booted since then.
            if self.state(lease.udid) != "Shutdown":
                self.log(f"{lease.key} is no longer shut down; its reservation is kept for recovery")
                return None
            # Nor hand out one that another session's prune failed to delete since then.
            if marked_deleted(reserved[lease.udid].data, lease.udid): return MARKED
            if erase:
                erased, why = self._erase(lease), ERASE_ASKED
            elif not keep_state:
                source, why = self.template(device_type, runtime, reserved[lease.udid].label, purpose, use="copy")
                done = False
                if source is not None:
                    try:
                        done, why = self.reset(lease, source, purpose=purpose)
                    finally:
                        # The copy reads the shut-down template and changes nothing in it.
                        self.release(source, outcome=f"{'Copied' if done else 'Not copied'} into {lease.key} "
                                                     f"for {purpose}", shutdown=False)
                if not done:
                    erased = self._erase(lease)
            return erased, why

        for lease, result in device_record.reset_candidates(
            candidates, lambda member: self._reserve(member.name, purpose, member.udid, taken=True, **details),
            lease_of, reset,
            # A stop before the lease is handed back releases it once the member is shut down.
            abandon=lambda lease: self.release(lease, outcome=f"Stopped before {purpose}", shutdown=False),
        ):
            if result is None: continue
            if isinstance(result, str):
                self._pass_over(lease, f"Not taken for {purpose}: {result}")
                continue
            member, (erased, why) = reserved[lease.udid], result
            if erased is not None and erased.returncode != 0:
                self._pass_over(lease, f"Erase failed before {purpose}: {erased.stderr.strip()}")
                continue
            if not keep_state: self._forget_failure(lease)
            if keep_state:
                self.log(f"TOOK {member.name} ({member.udid}), not erased: it keeps its state")
            elif lease.reset is not None:
                self.log(f"TOOK {member.name} ({member.udid}), reset from {lease.reset}")
            else:
                if why:
                    lease.revision = self.record.update(member.name, owner=self.owner, revision=lease.revision,
                                                        erasedBecause=why)["revision"]
                self.log(f"TOOK {member.name} ({member.udid}), erased" + (f": {why}" if why else ""))
            return lease
        return self.create(device_type, runtime, purpose=purpose, label=label, preservation=preservation or PRESERVATION,
                           erase=erase)

    def create(self, device_type, runtime, *, purpose, label=None, preservation=PRESERVATION, erase=False):
        """The next member of the kind, reserved under the lowest free number; its first boot is the caller's.
        erase makes it with `simctl create`, never as a clone of the kind's template, as a take with erase asks
        of a member it reuses (#316)."""
        device_type, runtime = qualified(DEVICE_TYPE, device_type), qualified(RUNTIME, runtime)
        label = label or self.kind_label(device_type, runtime)
        names = {entry.get("name") for entries in self.listing().get("devices", {}).values() for entry in entries}

        def available(key):
            current = self.record.entry(key)
            return key not in names and (current is None or device_record.condition(current) == "released")

        def abandon(key, revision, error):
            # A stop or failure after the reservation and before a UDID was recorded: release the
            # name unless a device of that name now exists or may yet, which keeps it for recovery.
            # A UDID still on this revision is an earlier holder's, which the record carries over.
            current = self.record.entry(key) or {}
            if current.get("revision") != revision: return
            try:
                if not (isinstance(error, CreationUnconfirmed) or current.get("device") or self._named(key)):
                    self.record.release(key, owner=self.owner, revision=revision,
                                        outcome=f"Not created: {str(error) or type(error).__name__}",
                                        restoration="Nothing was created")
                else:
                    self.record.update(key, owner=self.owner, revision=revision, **{UNCONFIRMED: self.name})
                    self.log(f"{key}: reservation kept; once this process has ended, "
                             "`qk apple simulator-pool release --mine` releases it if it can confirm what remains")
            except (OSError, ValueError, RuntimeError, TimeoutError) as cleanup:
                if not isinstance(error, Stopped): raise
                self.log(f"{key}: reservation kept for recovery: {cleanup}")

        return device_record.create_numbered(
            f"{self.name} {label} ", available,
            lambda key: self._reserve(key, purpose, taken=True, preservation=preservation, created=True),
            lambda key, revision: self._create(key, revision, device_type, runtime, purpose=purpose, label=label,
                                               preservation=preservation, erase=erase),
            abandon=abandon,
        )

    def _create(self, key, revision, device_type, runtime, *, purpose, label, preservation, erase=False):
        # Another session may have created the name between the listing and the reservation.
        if any(entry.get("name") == key for entries in self.listing().get("devices", {}).values() for entry in entries):
            self.record.release(key, owner=self.owner, revision=revision, outcome="Not created: the name appeared",
                                restoration="Nothing was created")
            return self.create(device_type, runtime, purpose=purpose, label=label, preservation=preservation,
                               erase=erase)
        if erase:
            # A pristine device, as an erase leaves a member it reuses: no look at the template.
            source, why = None, None
            self.log(f"{key} is created, not cloned: {ERASE_ASKED}")
        else:
            source, why = self.template(device_type, runtime, label, purpose)
        if source is None and why:
            self.log(f"{why}, so the new member is created instead")
        if source is not None:
            details = (self.record.entry(source.key) or {}).get("template") or {}
            try:
                created = self.run("clone", source.udid, key, timeout=600)
            finally:
                # Cloning reads the shut-down template and changes nothing in it.
                self.release(source, outcome=f"Cloned {key} for {purpose}", shutdown=False)
            how = "simctl clone"
        unsettled = source is not None and created.returncode != 0 and not rejected(created)
        if source is None or created.returncode != 0 and not self._named(key):
            if source is not None:
                self.log(f"simctl clone {source.key} {key} failed with status {created.returncode}: "
                         f"{created.stderr.strip()}; the member is created instead")
                source = None
            created = self.run("create", key, device_type, runtime, timeout=300)
            how = "simctl create"
        udid = created.stdout.strip().upper() if created.returncode == 0 else None
        if udid is None:
            # An interrupted create or clone can store the device without printing its UDID.
            found = self._named(key)
            if len(found) > 1:
                raise RuntimeError(f"{len(found)} simulators are named {key}; its reservation is kept for recovery")
            if not found:
                why = f"{how} {key} failed with status {created.returncode}: {created.stderr.strip()}"
                if unsettled or not rejected(created):
                    raise CreationUnconfirmed(why)
                # Released here: `abandon` cannot tell a UDID carried over from an earlier holder's use of the
                # name from one this creation recorded.
                self.record.release(key, owner=self.owner, revision=revision, outcome=f"Not created: {why}",
                                    restoration="Nothing was created")
                raise RuntimeError(why)
            udid = found[0]
        changes = {"device": udid, "createdAt": self.clock().isoformat()}
        if erase: changes["erasedBecause"] = ERASE_ASKED
        if source is not None:
            # simctl clone copies the template's links and LaunchServices store as they are (#216).
            target = data_path(self.entries().get(udid) or {}, udid)
            try:
                relocate(target, udid)
                left = stray(target, udid)
            except OSError as error:
                left = str(error)
            if left is not None:
                erased = self.run("erase", udid)
                self.log(f"the clone {key} still pointed into another device ({left}), so it was erased")
                if erased.returncode != 0:
                    raise RuntimeError(f"simctl erase {key} exited {erased.returncode}: {erased.stderr.strip()}")
                source = None
        if source is not None:
            changes.update(clonedFrom={"template": source.key, "udid": source.udid,
                                       "runtimeBuild": details.get("runtimeBuild"), "warmedAt": details.get("warmedAt")},
                           preservation=CLONED.format(template=source.key, build=details.get("runtimeBuild")))
        revision = self.record.update(key, owner=self.owner, revision=revision, **changes)["revision"]
        if source is not None:
            self.log(f"CREATED {key} ({udid}), cloned from {source.key}, warmed on runtime build "
                     f"{details.get('runtimeBuild')}")
        else:
            self.log(f"CREATED {key} ({udid}); its first boot finishes before it is shut down")
        return Lease(key, udid, revision, created=True, cloned=source.key if source is not None else None)

    def _named(self, key):
        return [entry["udid"].upper() for entries in self.listing().get("devices", {}).values()
                for entry in entries if entry.get("name") == key]

    def reclaim_before_release(self, lease):
        """Reset the caller's reserved member from an already-warmed template, or give the reason it was skipped."""
        member = self.check(lease.udid)
        entry = self.record.entry(lease.key)
        if not entry or entry.get("revision") != lease.revision or entry.get("ownerChatID") != self.owner or \
                device_record.condition(entry) != "held" or device_record.running(entry):
            raise device_record.Refused(f"{lease.key} does not have an idle reservation to reclaim")
        source, why = self.template(*member.kind, member.label, "reclaim member disk space",
                                    use="copy", wait=0, current_only=True)
        if source is None:
            return why or "this pool does not keep templates"
        reclaimed = False
        run = {"command": ["qk", "apple", "simulator-pool", "release", lease.udid, "--reclaim"],
               "startedAt": self.clock().isoformat(), "processes": []}
        try:
            # Only this release's reset owns the reservation while it changes the member's data.
            active = self.record.update(lease.key, owner=self.owner, revision=lease.revision, activeRun=True,
                                        hostProcessIdentifier=os.getpid(), run=run)
            lease.revision = active["revision"]
            uncertain = None
            try:
                self.run("shutdown", lease.udid, timeout=300)
                if self.state(lease.udid) != "Shutdown":
                    return "the member's shutdown could not be confirmed"
                uncertain = "the simulator data reset did not finish"
                reclaimed, why = self.reset(lease, source, purpose="reclaim member disk space")
                if not reclaimed:
                    uncertain = why
                    raise device_record.Refused(f"{lease.key}: {why}; reservation kept for recovery")
                uncertain = None
                return None
            finally:
                changes = {"activeRun": False} if uncertain is None else {
                    "uncertain": True, "run": {**run, "endedAt": self.clock().isoformat(), "outcome": uncertain}}
                lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision,
                                                    **changes)["revision"]
        finally:
            self.release(source, outcome=f"{'Copied' if reclaimed else 'Not copied'} into {lease.key} during "
                                          "disk reclamation", shutdown=False)

    def release(self, lease, *, outcome, shutdown=True, report_timing=False):
        """Shut the member down and release the unchanged reservation once a fresh observation
        confirms it; otherwise the reservation is kept for recovery and this returns False."""
        started, shutdown_seconds = time.monotonic(), None
        if lease.spotlight is not None: lease.spotlight.stop()

        def stop(_current):
            nonlocal shutdown_seconds
            if shutdown:
                shutdown_started = time.monotonic()
                try: self.run("shutdown", lease.udid, timeout=300)
                finally: shutdown_seconds = time.monotonic() - shutdown_started
            state = self.state(lease.udid)
            return None if state == "Shutdown" else f"its state is {state}, not Shutdown"

        released = device_record.release_confirmed(
            self.record, lease.key, owner=self.owner, outcome=outcome,
            restoration="Confirmed the exact simulator is Shutdown",
            unchanged=lambda current: current.get("revision") == lease.revision
            and str(current.get("device")).upper() == lease.udid, stop=stop,
            kept=lambda error: self.log(f"{lease.key} ({lease.udid}): reservation kept for recovery: {error}"))
        if report_timing:
            elapsed = time.monotonic() - started
            command = "shutdown command skipped" if shutdown_seconds is None else f"shutdown command {shutdown_seconds:.1f}s"
            self.log(f"TIMING {lease.key} release {elapsed:.1f}s ({command}, "
                     f"other release work {elapsed - (shutdown_seconds or 0):.1f}s)")
        return released

    def held(self, udid):
        """This owner's lease on a member, from the record, for a release by another process."""
        for key, entry in self.record.load()["devices"].items():
            if str(entry.get("device")).upper() == udid.upper() and entry.get("ownerChatID") == self.owner \
                    and device_record.condition(entry) != "released":
                return Lease(key, udid.upper(), entry["revision"], bool(entry.get("created")))
        raise device_record.Refused(f"{self.owner} holds no reservation of {udid}")

    def _release_unlisted(self, key, entry, udid, outcome):
        """Release an ended take's unlisted reservation once a fresh inventory establishes what remains."""
        def stopped(_current):
            listing = self.listing()
            if not isinstance(listing.get("devices"), dict):
                return "simctl returned no device inventory"
            simulators = self.entries(listing)
            if udid in simulators:
                return f"simctl now lists {udid}; check its reservation before releasing it"
            named = [device for device in simulators.values() if device.get("name") == key]
            if len(named) > 1 or (named and named[0].get("state") != "Shutdown"):
                return f"simctl could not confirm that {key} is absent or shut down"
            if udid and not offload_host.DEVICE.fullmatch(udid):
                return "the reservation did not record a simulator UDID"
            if udid:
                return reap_host.absent_hold(key, udid, simulators, (self.name,), {})
            return None

        return device_record.release_confirmed(
            self.record, key, owner=self.owner, outcome=outcome,
            restoration="Confirmed the recorded simulator is absent and any simulator of that name is Shutdown",
            unchanged=lambda current: current["revision"] == entry["revision"], stop=stopped,
            kept=lambda error: self.log(f"{key}: reservation kept for recovery: {error}"))

    def release_mine(self, outcome=CLOSEOUT):
        """Shut down and release every member this owner holds from a take: (released, kept), each a list
        of (key, udid, why). Also recover an ended take's unfinished template or member creation, and an ended
        take's or run's creation that could not be confirmed either way (UNCONFIRMED). A take's holder
        is the `take` command, which has ended once the session has the
        UDID; a reservation whose holder still runs is a run's own, in progress, and stays with it. One that
        is orphaned or uncertain stays for its recovery, and one whose shutdown is not confirmed is kept, as
        release keeps it. Each release is logged (offload_host.HOLD_LOG)."""
        listing = self.listing()
        udids = {member.udid for member in self.members(listing)}
        template_keys = {(template.name, template.udid) for template in templates(self.name, listing)}
        released, kept = [], []
        for key, entry in sorted(self.record.load().get("devices", {}).items()):
            if not isinstance(entry, dict) or entry.get("ownerChatID") != self.owner: continue
            udid = str(entry.get("device") or "").upper()
            template_take = entry.get(TEMPLATE_FOR_TAKE) == self.name
            # An ended take's or unconfirmed creation's reservation of a simulator this pool does not list.
            unlisted = udid not in udids and self.name in (entry.get(offload_host.TAKEN), entry.get(UNCONFIRMED))
            if udid not in udids and not (template_take or unlisted): continue
            shown = udid or "no UDID"
            state = device_record.condition(entry)
            if state == "released": continue
            if state != "held":
                kept.append((key, shown, f"its reservation is {state}: recover it"))
                continue
            holder = entry.get(device_record.HOLDER)
            if isinstance(holder, dict) and isinstance(holder.get("pid"), int) and holder.get("start") is not None:
                try:
                    running = offload_host.same_start(holder["start"], process_start(holder["pid"])) is not False
                except OSError as error:
                    kept.append((key, shown, f"whether its holder process {holder['pid']} runs is unknown: {error}"))
                    continue
                if running:
                    kept.append((key, shown, f"its holder process {holder['pid']} still runs"))
                    continue
            elif template_take or unlisted:
                kept.append((key, shown, "its take recorded no holder process to check"))
                continue
            if udid in udids or (key, udid) in template_keys:
                done = self.release(Lease(key, udid, entry["revision"]), outcome=outcome)
                why = "shut down and released"
            else:
                done = self._release_unlisted(key, entry, udid, outcome)
                why = "confirmed absent or shut down and released"
            if done:
                released.append((key, shown, why))
                if not template_take:
                    self.log_hold("release", key, entry, after=None, ended=outcome, form="mine")
            else:
                kept.append((key, shown, "its shutdown or release was not confirmed; kept for recovery"))
        return released, kept

    def eligible(self, device_type=None, runtime=None, listing=None, kind_after=KIND_PRUNE_AFTER):
        """Each member with whether pruning may delete it, and why. Naming a kind is a take's check, which
        keeps the kind's lowest-numbered member that can boot however long the kind is unused."""
        found, record, now = self.members(listing), self.record.load(), self.clock()
        return [(member, *prunable(member, found, entries_for(member, record), now, idle_kinds=device_type is None,
                                   kind_after=kind_after))
                for member in found if device_type is None or member.kind == (device_type, runtime)]

    def _clear_domains(self, name, udid, data):
        """clear_domains, said."""
        if cleared := clear_domains(data, udid):
            self.log(f"{name} ({udid}): removed {cleared} file provider domain folder(s), with which simctl can "
                     "neither erase nor delete it")

    def _erase(self, lease):
        """simctl erase of a member lease holds, its file providers' domains removed first when it is still seen
        shut down."""
        found = self.entries().get(lease.udid) or {}
        if found.get("state") == "Shutdown": self._clear_domains(lease.key, lease.udid, found.get("dataPath"))
        return self.run("erase", lease.udid)

    def _not_handed_out(self, lease):
        """The NOT_HANDED_OUT field of a reservation that ends without handing its device out."""
        previous = (self.record.entry(lease.key) or {}).get("previousLease")
        return {NOT_HANDED_OUT: last_release(previous) if isinstance(previous, dict) else {}}

    def _pass_over(self, lease, outcome):
        """Release a member that a take reserved and could not use. The try counts as no use of it, so that takes
        that keep failing on a member do not keep it from being pruned."""
        lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision,
                                            **self._not_handed_out(lease))["revision"]
        self.release(lease, outcome=outcome, shutdown=False)

    def _delete_device(self, lease, device):
        """Delete a device lease holds with simctl: None once simctl no longer lists it, else (what to say, the
        outcome to release its reservation with) (device_record.prune_reserved), the failure recorded on its
        entry, so that takes pass it over (deletion_retry) and `list`, `qk doctor` and `qk disk` show it."""
        # The caller holds the reservation and saw the device shut down under it.
        self._clear_domains(device.name, device.udid, device.data)
        deleted = self.run("delete", device.udid, timeout=300)
        # A deletion that reached its time limit may still have finished.
        if self.state(device.udid) is None: return None
        error = deleted.stderr.strip() or (f"it exited {deleted.returncode}" if deleted.returncode else
                                           "it exited 0 and simctl still lists the device")
        earlier = (self.record.entry(lease.key) or {}).get(DELETION_FAILED) or {}
        failed = {"at": self.clock().astimezone(timezone.utc).isoformat(timespec="seconds"),
                  "count": earlier.get("count", 0) + 1, "error": error[:DELETION_ERROR_KEPT],
                  "refused": rejected(deleted) and DELETION_REFUSED.search(error) is not None}
        lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision,
                                            **{DELETION_FAILED: failed}, **self._not_handed_out(lease))["revision"]
        return (f"{device.name} ({device.udid}): simctl delete failed: {deletion_said(self.name, device, failed)}",
                f"{PRUNING_FAILED}: simctl delete exited {deleted.returncode}")

    def _forget_failure(self, lease):
        """Clear a failed deletion from the entry of a device now deleted, or of a member just reset or erased: what
        stopped the deletion may be gone with the old data, so pruning may try once more."""
        if (self.record.entry(lease.key) or {}).get(DELETION_FAILED):
            lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision,
                                                **{DELETION_FAILED: None})["revision"]

    def prune(self, device_type=None, runtime=None, udids=None, kind_after=KIND_PRUNE_AFTER):
        """Delete eligible members, the highest-numbered first, and return their names. With no kind named,
        the templates the rule lets go follow, among them that of a kind whose last member this deleted.
        kind_after replaces KIND_PRUNE_AFTER, as `qk disk` does when the volume is short of space. A take, which
        names a kind, passes over a member whose deletion failed until deletion_retry; a requested prune tries it."""
        pruned, emptied, idle_kinds = [], set(), device_type is None
        candidates = [member for member, allowed, _ in self.eligible(device_type, runtime, kind_after=kind_after)
                      if allowed and (udids is None or member.udid in udids)]
        if not idle_kinds:
            record, now = self.record.load(), self.clock()
            waiting = [member for member in candidates if (failed := deletion_failed(member, record)) is not None
                       and ((again := deletion_retry(failed)) is None or now < again)]
            if waiting:
                candidates = [member for member in candidates if member not in waiting]
                self.log(f"Not pruned, since their deletion failed before: {', '.join(m.name for m in waiting)}; "
                         f"`{qk_said(['apple', 'simulator-pool', '--pool', self.name, 'list'])}` says why")
        for member in sorted(candidates, key=lambda member: -member.number):
            entries = entries_for(member, self.record.load())
            found = self.members()
            if member not in found or not prunable(member, found, entries, self.clock(), idle_kinds, kind_after)[0]:
                continue

            def changed(_lease, member=member):
                # Check again under the reservation that simctl shows it shut down and unchanged.
                others = {key: entry for key, entry in entries_for(member, self.record.load()).items()
                          if key != member.name}
                found[:] = self.members()
                return member not in found or not prunable(member, found, others, self.clock(), idle_kinds,
                                                           kind_after)[0]

            def finish(lease, member=member):
                self._forget_failure(lease)
                revision = self.record.update(member.name, owner=self.owner, revision=lease.revision, pruned={
                    "udid": member.udid, "at": self.clock().isoformat(), "deviceType": member.device_type,
                    "runtime": member.runtime, "lastUsedAt": member.last_used.isoformat()})["revision"]
                self.record.release(member.name, owner=self.owner, revision=revision,
                                    outcome=f"Pruned: deleted {member.udid}, unused since {member.last_used:%Y-%m-%d}",
                                    restoration="simctl no longer lists the device")
                self.log(f"PRUNED {member.name} ({member.udid}), unused since {member.last_used:%Y-%m-%d}")

            # Reserve at the revision that was eligible, so a use since then refuses the reservation.
            if not device_record.prune_reserved(
                    member.name,
                    lambda member=member, entries=entries: Lease(member.name, member.udid, self._reserve(
                        member.name, "Prune an unused pool member", member.udid,
                        revision=entries.get(member.name, {}).get("revision", 0))),
                    changed=changed, delete=lambda lease, member=member: self._delete_device(lease, member),
                    release=lambda lease, outcome: self.release(lease, outcome=outcome, shutdown=False),
                    finish=finish, said=self.log):
                continue
            pruned.append(member.name)
            if not any(other.kind == member.kind for other in found if other.udid != member.udid):
                emptied.add(member.kind)
        if device_type is None:
            pruned += self.prune_templates(udids, emptied, kind_after)
        return pruned

    def prune_templates(self, udids=None, kinds=(), kind_after=KIND_PRUNE_AFTER):
        """Delete the shut-down, unheld templates the rule lets go (template_prunable), and return their names:
        those named, and those of the kinds given, when UDIDs are named. Otherwise only its replacement
        deletes a template."""
        pruned = []
        found, record, now = self.members(), self.record.load(), self.clock()
        for template in templates(self.name, self.listing()):
            if udids is not None and template.udid not in udids and template.kind not in kinds: continue
            allowed, why = template_prunable(template, found, entries_for(template, record), now, kind_after)
            if not allowed: continue
            if template.state != "Shutdown":
                self.log(f"{template.name}: not pruned: it is {template.state}")
                continue
            entry = self.record.entry(template.name)

            def finish(lease, template=template, why=why):
                self._forget_failure(lease)
                revision = self.record.update(template.name, owner=self.owner, revision=lease.revision, pruned={
                    "udid": template.udid, "at": self.clock().isoformat(), "deviceType": template.device_type,
                    "runtime": template.runtime, "why": why})["revision"]
                self.record.release(template.name, owner=self.owner, revision=revision,
                                    outcome=f"Pruned: deleted the template {template.udid}; {why}",
                                    restoration="simctl no longer lists the device")
                self.log(f"PRUNED the template {template.name} ({template.udid}): {why}")

            if device_record.prune_reserved(
                    template.name,
                    lambda template=template, entry=entry: Lease(template.name, template.udid, self._reserve(
                        template.name, "Prune a template whose runtime is gone", template.udid,
                        revision=(entry or {}).get("revision", 0))),
                    changed=lambda lease, template=template: self.state(template.udid) != "Shutdown",
                    delete=lambda lease, template=template: self._delete_device(lease, template),
                    release=lambda lease, outcome: self.release(lease, outcome=outcome, shutdown=False),
                    finish=finish, said=self.log):
                pruned.append(template.name)
        return pruned


class BootTimedOut(TimeoutError):
    """A member's boot reached its limit, which leaves the work unmeasured; the member was released."""


class ReleaseUnconfirmed(RuntimeError):
    """A member's shutdown could not be confirmed, so its reservation is kept for recovery."""


def take_booted(pool, device_type, runtime, *, purpose, boot_timeout, stopped, failed, attempts=BOOT_ATTEMPTS,
                label=None, keep_state=False, erase=False, app_accessibility=False):
    """Take a member (Pool.take) and boot it (boot), trying up to attempts members: (lease, None) when one booted,
    else (lease, status) of the last one tried. Each member whose boot fails or reaches its limit is released
    with failed(status) as its outcome and passed over by the next attempt, which takes another free member of
    the kind or creates one. A stop while booting releases the member with stopped as its outcome."""
    if attempts < 1:
        raise ValueError(f"a take tries at least one member, not {attempts}")
    tried = set()
    for attempt in range(1, attempts + 1):
        lease = pool.take(device_type, runtime, purpose=purpose, label=label, keep_state=keep_state, erase=erase,
                          exclude=tried)
        try:
            status = boot(pool, lease, boot_timeout, app_accessibility=app_accessibility)
        except BaseException:
            pool.release(lease, outcome=stopped)
            raise
        if status is None:
            return lease, None
        pool.release(lease, outcome=f"It booted, but {lease.unusable}" if lease.unusable else failed(status))
        tried.add(lease.udid)
        if attempt < attempts:
            pool.log(f"{lease.key} " + (f"booted, but {lease.unusable}" if lease.unusable else
                                        f"did not finish booting (status {status})") + ", so another member is taken "
                     f"(attempt {attempt + 1} of {attempts})")
    return lease, status


@contextlib.contextmanager
def member(name, device_type, runtime, *, purpose, owner=None, boot_timeout=600, log=None, keep_state=False,
           erase=False, app_accessibility=False, attempts=BOOT_ATTEMPTS):
    """A booted member of the pool for the block, then shut down and released however it ends; keep_state
    takes it without resetting or erasing it, erase erases it in place of the reset (Pool.take), and
    app_accessibility switches UIKit's and SwiftUI's own accessibility on in its app processes (boot).
    A member whose boot fails or reaches its limit is released with that outcome and another is taken or
    created, up to attempts members in all (take_booted).

    It raises BootTimedOut when the last member's boot reaches its limit, RuntimeError when it fails, and
    ReleaseUnconfirmed after a block that ended normally when the release cannot confirm shutdown."""
    pool = Pool(name, owner=owner or default_owner() or f"{name}-{uuid.uuid4()}", log=log, alone=True)
    def ended(status):
        return "the boot reached its limit" if status == lane_results.UNMEASURED else \
            f"the boot failed with status {status}"
    lease, booted = take_booted(pool, device_type, runtime, purpose=purpose, boot_timeout=boot_timeout,
                                stopped=f"{purpose}: stopped", failed=lambda status: f"{purpose}: {ended(status)}",
                                attempts=attempts, keep_state=keep_state, erase=erase,
                                app_accessibility=app_accessibility)
    if booted == lane_results.UNMEASURED:
        raise BootTimedOut(f"{lease.key} booted, but {lease.unusable}" if lease.unusable else
                           f"{lease.key} did not finish booting within {boot_timeout}s")
    if booted is not None:
        raise RuntimeError(f"{lease.key} failed to boot (status {booted})")
    status = "stopped"
    try:
        yield lifecycle.Simulator(lease.udid)
        status = "finished"
    finally:
        released = pool.release(lease, outcome=f"{purpose}: {status}")
    if not released:
        raise ReleaseUnconfirmed(f"{lease.key} could not be confirmed shut down; its reservation is kept for recovery")


def set_app_accessibility(run, udid, enabled, *, kept, say=None, clock=time.monotonic, sleep=time.sleep):
    """Give a booted member's app processes UIKit's and SwiftUI's own accessibility, or not; None when the
    setting reads as asked, else why not. run is simctl's stand-in, as Pool.run.

    Asked for, the setting is written on every boot and read back as 1: a reset copies the template's data,
    which never holds it, and an erase clears it, so neither carries it from one take to the next. Not asked
    for, nothing is written, since the reset and the erase leave it unset, except on a member that kept its
    state, where an earlier holder's setting is deleted, so that a lane reads system views only when it asks.

    A setting that does not read as asked is written and read again for APP_ACCESSIBILITY_LIMIT seconds. say is
    given each such try, with both commands' exit status, seconds and error."""
    domain, key = APP_ACCESSIBILITY_DOMAIN, APP_ACCESSIBILITY_KEY
    if enabled: change = ("write", domain, key, "-bool", "true")
    # A key that is already absent fails the delete, which the reading below then confirms.
    elif kept: change = ("delete", domain, key)
    else: return None
    def defaults(verb, *arguments):
        began = clock()
        result = run("spawn", udid, "defaults", verb, *arguments, timeout=30)
        return result, (f"`defaults {verb}` exited {result.returncode} after {clock() - began:.1f} s: "
                        f"{' '.join((result.stderr or '').split()) or 'no error text'}")
    started, tries = clock(), 0
    while True:
        tries += 1
        _, changed = defaults(*change)
        read, reading = defaults("read", domain, key)
        value = read.stdout.strip() if read.returncode == 0 else None
        if value == ("1" if enabled else None): return None
        why = f"{domain} {key} reads {value!r} after it was {'written true' if enabled else 'deleted'}"
        if say is not None: say(f"try {tries}: {why}; {changed}; {reading}")
        seconds = clock() - started
        if seconds + APP_ACCESSIBILITY_RETRY >= APP_ACCESSIBILITY_LIMIT:
            return f"{why}, {tries} tries in {seconds:.1f} s; the last: {changed}; {reading}"
        sleep(APP_ACCESSIBILITY_RETRY)


def boot_failure(command, result, *, seconds, limit, state):
    """Which simctl command ended a boot and how, its seconds against its limit, the member's state just after
    it, and its error text, on one line. A result made by the wrapper's own deadline (lifecycle.SimctlTimeout)
    is said to have reached its limit, apart from a command that itself exited with the same status. Of a text
    over BOOT_ERROR_SHOWN characters the start and the end are kept, as simctl states the error first and any
    underlying error last."""
    text = " ".join((result.stderr or "").split())
    if len(text) > BOOT_ERROR_SHOWN:
        half = BOOT_ERROR_SHOWN // 2
        text = f"{text[:half]} [cut: {len(text) - 2 * half} characters] {text[-half:]}"
    ended = f"reached its limit (status {result.returncode})" if isinstance(result, lifecycle.SimctlTimeout) \
        else f"exited {result.returncode}"
    return (f"BOOT FAILED: `simctl {command}` {ended} after {seconds:.1f} s of its {limit} s limit, "
            f"leaving the member {state}: {text or 'no error text'}")


def observed_state(run, udid):
    """A device's state as `simctl list devices` gives it now, run being simctl's stand-in (as Pool.run), for a
    failed boot's report, which must never stop the device's release: `unlisted` when simctl lists no such
    device, `unread (why)` when the listing fails."""
    try:
        listed = run("list", "devices", "-j", timeout=120)
        if listed.returncode != 0:
            return f"unread (simctl list exited {listed.returncode}: {' '.join((listed.stderr or '').split())})"
        state = next((entry.get("state") for entries in json.loads(listed.stdout).get("devices", {}).values()
                      for entry in entries if str(entry.get("udid", "")).upper() == udid.upper()), None)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as error:
        return f"unread ({str(error).strip() or type(error).__name__})"
    return "unlisted" if state is None else state


def reset_boot_details(pool, lease, listed):
    """Read the runtime identities left beside the data when a copied member's boot is rejected."""
    try:
        reset = (pool.record.entry(lease.key) or {}).get("resetFrom") or {}
    except (OSError, ValueError):
        reset = {}

    def runtime(udid):
        if udid not in listed: return "unlisted"
        path = data_path(listed[udid], udid).parent / "device.plist"
        try:
            with path.open("rb") as stream:
                device = plistlib.load(stream)
            return f"{device.get('runtime') or 'unknown'} (policy {device.get('runtimePolicy') or 'unknown'})"
        except (OSError, ValueError, AttributeError, ExpatError):
            return "unread"

    return (f"{lease.key}: simctl rejected boot after copying {lease.reset}. "
            f"Member runtime {runtime(lease.udid)}. Template runtime {runtime(reset.get('udid'))}, "
            f"warmed on build {reset.get('runtimeBuild') or 'unknown'}.")


def remade_boot(pool, lease):
    """Recover a copied member whose boot CoreSimulator rejected with EINVAL (#417): erase it, so that it holds
    its own pristine data, and boot it once more. The result of that boot, or of the erase when that fails. A
    member that boots is no longer a copy: its lease says so and the record says why."""
    erased = pool.run("erase", lease.udid)
    if erased.returncode != 0:
        pool.log(f"{lease.key}: simctl erase exited {erased.returncode} while remaking the member after its "
                 f"rejected boot: {' '.join((erased.stderr or '').split())}")
        return erased
    began = time.monotonic()
    again = pool.run("boot", lease.udid, timeout=BOOT_COMMAND)
    if again.returncode != 0:
        pool.log(f"{lease.key}: " + boot_failure("boot", again, seconds=time.monotonic() - began, limit=BOOT_COMMAND,
                                                 state=observed_state(pool.run, lease.udid)))
        return again
    try:
        lease.revision = pool.record.update(
            lease.key, owner=pool.owner, revision=lease.revision, resetFrom=None, preservation=PRESERVATION,
            erasedBecause=f"its boot after the copy from {lease.reset} was rejected with EINVAL")["revision"]
    except (OSError, ValueError, KeyError) as error:
        pool.log(f"{lease.key}: the record could not say the member was erased: {error}")
    pool.log(f"{lease.key}: ERASED after its boot was rejected, and it then booted; it no longer carries {lease.reset}")
    lease.reset = None
    return again


def boot(pool, lease, timeout, *, app_accessibility=False):
    """Boot a member to bootstatus -b; None when it booted, else a status (UNMEASURED for a timeout). A
    command that fails is logged with its error text, its seconds against its limit and the member's state
    just after it, before the caller releases the member (boot_failure).

    The member boots with VoiceOver's sound cues already off, written into its data while it is shut
    down: an erase clears the setting, the mute leaves the cues audible through the Mac, and a spawned
    write in the booted member timed out on every take of a loaded host. A setting that cannot be written
    is logged, not a failed boot: a lane without VoiceOver plays no cues. With app_accessibility its app
    processes get UIKit's and SwiftUI's own accessibility (set_app_accessibility); a setting that does not read as
    asked ends the boot UNMEASURED, since the lane asked for it and nothing was tested, and is logged.

    The member's Spotlight is watched from here until it runs, past the end of the boot (spotlight.Lift); the
    watch logs what it did and ends with the lease."""
    listed = {}
    try:
        listed = pool.entries()
        speech.silence_cues_at_rest(data_path(listed.get(lease.udid) or {}, lease.udid))
    except (OSError, ValueError) as error:
        pool.log(f"CUES {lease.key}: VoiceOver's sound cues could not be switched off, so VoiceOver would play "
                 f"them through the Mac: {error}")
    lease.spotlight = spotlight.Lift(lease.udid, lambda words: pool.log(f"SPOTLIGHT {lease.key}: {words}")).start()
    began = time.monotonic()
    started = pool.run("boot", lease.udid, timeout=BOOT_COMMAND)
    if started.returncode != 0:
        pool.log(f"{lease.key}: " + boot_failure("boot", started, seconds=time.monotonic() - began,
                                                 limit=BOOT_COMMAND, state=observed_state(pool.run, lease.udid)))
        if lease.reset and started.returncode == errno.EINVAL and re.search(
                r"\bdomain=NSPOSIXErrorDomain,\s*code=22\b", started.stderr or ""):
            pool.log(reset_boot_details(pool, lease, listed))
            started = remade_boot(pool, lease)
            if started.returncode != 0:
                return started.returncode
        else:
            return started.returncode
    began = time.monotonic()
    finished = pool.run("bootstatus", lease.udid, "-b", timeout=timeout)
    if finished.returncode != 0:
        pool.log(f"{lease.key}: " + boot_failure("bootstatus -b", finished, seconds=time.monotonic() - began,
                                                 limit=timeout, state=observed_state(pool.run, lease.udid)))
        return lane_results.UNMEASURED if finished.returncode == 124 else finished.returncode
    lease.spotlight.booted()
    why = set_app_accessibility(pool.run, lease.udid, app_accessibility, kept=lease.kept,
                                say=lambda words: pool.log(f"APP ACCESSIBILITY {lease.key}: {words}"))
    if why is not None:
        pool.log(f"APP ACCESSIBILITY {lease.key}: " + ("could not be switched on, so a hosted test reads no system "
                 "views: " if app_accessibility else "an earlier holder's setting could not be removed: ") + why)
        if app_accessibility:
            lease.unusable = f"its app accessibility could not be switched on: {why}"
            return lane_results.UNMEASURED
    return None


class Stopped(BaseException):
    """SIGTERM or SIGHUP during a take, raised so that its cleanup releases what it holds."""
    def __init__(self, number):
        super().__init__(number)
        self.number = number


def stopped(number, _frame):
    raise Stopped(number)


def reap_reports(pool, project, *, dry_run, here, stop_leftovers=True):
    """offload_host.reap's report from this Mac and, unless here, from another Mac, each with where it
    ran. pool alone when it is named, otherwise every pool the project and the checkouts each Mac can
    see name. Without stop_leftovers, as for `qk doctor`, another Mac only lists the leftover processes
    it would stop (offload_host.stop_leftovers)."""
    # remote and disk import this module.
    from queuekeeper import offload_host, remote
    from .. import disk
    if pool: pools = [pool]
    else:
        pools = sorted({*disk.pools(Path.home() / "Development"), *disk.logged_pools(),
                        *filter(None, [configured(project or Path.cwd())])})
    request = {"pools": pools, "dry_run": dry_run, "scan": not pool}
    reports = [(remote.HERE, offload_host.reap(remote.ROOT, **request))]
    from queuekeeper import farm
    for host in () if here else farm.destinations():
        reports.append((host, remote.reap_there(host, request, stop_leftovers)))
    return reports


def reap_command(pool, project, *, dry_run, here):
    """`qk apple simulator-pool reap`: reap_reports, said. It exits 1 when anything failed."""
    from queuekeeper import remote
    reports = reap_reports(pool, project, dry_run=dry_run, here=here)
    for where, report in reports:
        lines = remote.reap_lines(where, report)
        print("\n".join(lines) if lines else f"on {where}, no stale pool simulator")
    processes = lambda report: report.get("processes") if isinstance(report.get("processes"), dict) else {}
    return 1 if any(report.get("problem") or report.get("failed") or processes(report).get("problem")
                    or processes(report).get("failed") for _, report in reports) else 0


def main(argv, project=None):
    # --pool and --owner read the same before or after the action, as in `template --owner NAME`: each
    # parser has them, and an action's own leave the value given before it unless they are given again.
    def scoping(parser, default):
        parser.add_argument("--pool", default=default, help="the pool's name, the start of every member's "
                            "(default: the project's simulatorPool in queuekeeper.json)")
        parser.add_argument("--owner", default=default, help=f"the session reservations name (default: "
                            f"${device_record.OWNER}, else the agent's session)")
        return parser
    parser = scoping(argparse.ArgumentParser(prog="qk apple simulator-pool", description=__doc__.split("\n\n")[0]), None)
    commands = parser.add_subparsers(dest="action", required=True)
    def action(name, **options): return scoping(commands.add_parser(name, **options), argparse.SUPPRESS)
    action("list", help="every member, its state and whether pruning may delete it")
    take = action("take", help="reserve, reset from the kind's template (or erase: --erase, or when "
                               "no warmed template can be copied; neither with --keep-state) and boot a free "
                               "member of a kind, or create the next; prints its UDID")
    take.add_argument("--device", required=True, metavar="TYPE", help="a device type, such as iPhone-17-Pro")
    take.add_argument("--runtime", required=True, help="a runtime, such as iOS-27-1")
    take.add_argument("--label", help="a new member's label (default: the device type's name)")
    take.add_argument("--purpose", default="Simulator tests")
    fresh = take.add_mutually_exclusive_group()
    fresh.add_argument("--keep-state", action="store_true", help="reserve and boot the member without resetting or "
                       "erasing it, for a lane that needs no fresh installation: it keeps earlier holders' apps, "
                       "data and settings, and skips the first boot's migration")
    fresh.add_argument("--erase", action="store_true", help="erase the member in place of the reset from its kind's "
                       "template, for a lane that wants pristine data")
    take.add_argument("--app-accessibility", action="store_true", help="switch UIKit's and SwiftUI's own "
                      "accessibility on in the member's app processes, for tests hosted in an app that read system "
                      "views; a setting that does not read on leaves "
                      "the take unmeasured")
    take.add_argument("--boot-timeout", type=int, default=600, help="seconds the boot may take (default 600); "
                      f"past it the member is released and the command exits {lane_results.UNMEASURED}")
    take.add_argument("--boot-attempts", type=int, default=BOOT_ATTEMPTS, metavar="N",
                      help=f"members tried in all when a boot fails or reaches its limit (default {BOOT_ATTEMPTS}): "
                           "each is released with its outcome and another free member is taken, or one created")
    take.add_argument("--hold", type=int, default=int(TAKE_HOLD.total_seconds() // 60), metavar="MINUTES",
                      help=f"minutes the member is held before reap may release it once its session has gone "
                           f"(default {int(TAKE_HOLD.total_seconds() // 60)}); `extend` moves it later")
    extend = action("extend", help="hold a member you took for longer: its expected release moves to --hold "
                                   "minutes from now")
    extend.add_argument("udid")
    extend.add_argument("--hold", type=int, default=int(TAKE_HOLD.total_seconds() // 60), metavar="MINUTES",
                        help=f"minutes from now (default {int(TAKE_HOLD.total_seconds() // 60)})")
    release = action("release", help="shut a member you hold down and release it; --mine, every member you "
                                     "hold from a take, as closeout does")
    release.add_argument("udid", nargs="?")
    release.add_argument("--mine", action="store_true", help="the owner's members and unfinished reservations from "
                         "takes that have ended; exit 1 if any is kept")
    release.add_argument("--reclaim", action="store_true", help="discard the named member's apps and data "
                         "by resetting it from an already-warmed template before release, keeping its UDID")
    release.add_argument("--outcome", help=f"what the record says of the release (default: {RELEASED!r}; with "
                         f"--mine, {CLOSEOUT!r})")
    prune = action("prune", help=f"delete members unused and released for {span(PRUNE_AFTER)}, the lowest of a "
                                f"kind once the whole kind is unused for {span(KIND_PRUNE_AFTER)}, and templates "
                                "whose runtime is no longer installed or whose kind has no member left")
    prune.add_argument("udids", nargs="*", metavar="UDID", help="only these members or templates")
    prune.add_argument("--kind-idle-hours", type=float, metavar="HOURS",
                       help=f"how long a whole kind must be unused before its last member and template go, instead "
                            f"of {span(KIND_PRUNE_AFTER)}; `qk disk` shortens it when the volume is short of space "
                            f"(zero waives idle waits at critical space)")
    reap = action("reap", help="shut down members and warmed templates left booted for 2 hours that "
                               "nothing accounts for, on this Mac and the farm's other Macs")
    reap.add_argument("--dry-run", action="store_true", help="say what it would stop and keep, and stop nothing")
    reap.add_argument("--here", action="store_true", help="only this Mac")
    template = action("template", help="warm the kind's template now, with the full limits for VoiceOver's "
                                   "start and each use of the system's voices, or remake it when its runtime moved, its "
                                   "VoiceOver stayed cold or its voices did not settle, so that a lane's members are "
                                   "reset from it and new ones cloned from it")
    template.add_argument("--device", required=True, metavar="TYPE", help="a device type, such as iPhone-17-Pro")
    template.add_argument("--runtime", required=True, help="a runtime, such as iOS-27-1")
    template.add_argument("--label", help="the kind's label (default: the pool's own, else the device type's name)")
    template.add_argument("--refresh", action="store_true", help="remake the template whatever its state")
    check = action("check", help="print a pool member's canonical UDID; exit 1 for any other device, "
                                "such as one of Xcode's default devices, a name or `booted`")
    check.add_argument("--held", action="store_true", help="also exit 1 unless the owner holds a live "
                       "reservation of the member, as `take` leaves it")
    check.add_argument("udid")
    args = parser.parse_args(argv)
    if args.action == "release" and (args.udid is None) == (not args.mine):
        parser.error("name one member's UDID or --mine: one of them, not both")
    if args.action == "release" and args.mine and args.reclaim:
        parser.error("--reclaim requires one member's UDID")
    if args.action == "reap":
        try:
            return reap_command(args.pool, project, dry_run=args.dry_run, here=args.here)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"queuekeeper simulator-pool: {error}; nothing further was stopped", file=sys.stderr)
            return 1
    name = args.pool or running(project)
    owner = args.owner or default_owner()
    if not name:
        parser.error("name the pool with --pool, or in queuekeeper.json's simulatorPool")
    if not owner and (args.action not in {"list", "check"} or getattr(args, "held", False)):
        parser.error(f"name the owner with --owner or ${device_record.OWNER}")
    try:
        # Only take hands its member to a session that holds it after this command has ended.
        if getattr(args, "hold", 1) <= 0: parser.error("--hold is a positive number of minutes")
        pool = Pool(name, owner=owner, alone=args.action != "take",
                    hold=timedelta(minutes=args.hold) if args.action == "take" else HOLD)
        if args.action == "list":
            listing = pool.listing()
            loaded = pool.record.load()
            record = loaded.get("devices", {})
            stuck = {device.udid: f"; {deletion_said(name, device, failed)}"
                     for device, failed in undeleted(name, listing, loaded)}
            for member, allowed, reason in pool.eligible(listing=listing):
                if marked_deleted(member.data, member.udid): reason += f"; {MARKED}"
                print(f"{member.name}  {member.udid}  {member.runtime.rsplit('.', 1)[-1]}  {member.state}  "
                      f"{'prunable' if allowed else 'kept'}: {reason}; {origin(record.get(member.name))}"
                      + stuck.get(member.udid, ""))
            for found, current, reason in pool.templates(listing):
                kind = "template" if current else "stale template" + (", prunable" if not found.available else "")
                failed = out_of_use(record.get(found.name))
                print(f"{found.name}  {found.udid}  {found.runtime.rsplit('.', 1)[-1]}  {found.state}  {kind}: {reason}"
                      + (f"; {failed}" if failed else "") + stuck.get(found.udid, ""))
        elif args.action == "template":
            for number in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, stopped)
            device_type, runtime = qualified(DEVICE_TYPE, args.device), qualified(RUNTIME, args.runtime)
            lease, why = pool.template(device_type, runtime, args.label or pool.kind_label(device_type, runtime),
                                       "qk apple simulator-pool template", boot_timeout=600,
                                       voiceover_limit=warmed.VOICEOVER_LIMIT, voices_limit=warmed.VOICES_LIMIT,
                                       bounded=False, refresh=args.refresh, use="copy")
            if lease is None:
                print(f"queuekeeper simulator-pool: no current template of {args.device} on {args.runtime}"
                      + (f": {why}" if why else "") + "; members are erased and new ones created instead",
                      file=sys.stderr)
                return 1
            details = (pool.record.entry(lease.key) or {}).get("template") or {}
            released = pool.release(lease, outcome="Warmed or confirmed current", shutdown=False)
            voices = details.get("voices") or {}
            print(f"{lease.key}: warmed on runtime build {details.get('runtimeBuild')} at {details.get('warmedAt')}: "
                  f"{details.get('voiceOver')}; voices: {voices.get('outcome')}")
            return 0 if released else 1
        elif args.action == "take":
            # A stop runs the cleanup below rather than leaving a held, booted member.
            for number in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, stopped)
            lease, status = take_booted(
                pool, args.device, args.runtime, purpose=args.purpose, boot_timeout=args.boot_timeout,
                stopped=f"Stopped while booting before {args.purpose}",
                failed=lambda status: f"The boot ended with status {status} before {args.purpose}",
                attempts=args.boot_attempts, label=args.label, keep_state=args.keep_state, erase=args.erase,
                app_accessibility=args.app_accessibility)
            if status is not None:
                print(f"queuekeeper simulator-pool: {lease.key} " + (
                    f"booted, but {lease.unusable}" if lease.unusable else
                    f"did not finish booting (status {status})"), file=sys.stderr)
                return status if status != 124 else lane_results.UNMEASURED
            # The watch over its Spotlight is a thread of this command, and ends with it.
            try: watched = lease.spotlight.wait(SPOTLIGHT_WAIT)
            except BaseException:
                pool.release(lease, outcome=f"Stopped while its Spotlight started, before {args.purpose}")
                raise
            if not watched:
                pool.log(f"SPOTLIGHT {lease.key}: not seen to finish launching {SPOTLIGHT_WAIT} s after the boot; the "
                         "member is handed over, and nothing watches it any more")
            entry = pool.record.entry(lease.key) or {}
            pool.log_hold("take", lease.key, entry, after=entry.get("expectedReleaseBy"), expectedReleaseBefore=None)
            print(lease.udid)
        elif args.action == "extend":
            print(pool.extend(args.udid, timedelta(minutes=args.hold)))
        elif args.action == "check":
            print((pool.check_held if args.held else pool.check)(args.udid).udid)
        elif args.action == "release" and args.mine:
            released, kept = pool.release_mine(CLOSEOUT if args.outcome is None else args.outcome)
            for key, udid, why in released: print(f"RELEASED {key} ({udid}): {why}")
            for key, udid, why in kept: print(f"KEPT {key} ({udid}): {why}")
            if not released and not kept: print(f"{owner} holds no {name} pool member")
            return 1 if kept else 0
        elif args.action == "release":
            lease = pool.held(args.udid)
            entry, outcome = pool.record.entry(lease.key) or {}, RELEASED if args.outcome is None else args.outcome
            if args.reclaim:
                for number in (signal.SIGTERM, signal.SIGHUP):
                    signal.signal(number, stopped)
            why = pool.reclaim_before_release(lease) if args.reclaim else None
            if not pool.release(lease, outcome=outcome, shutdown=not args.reclaim or why is not None): return 1
            pool.log_hold("release", lease.key, entry, after=None, ended=outcome, form="udid")
            if why is not None:
                pool.log(f"{lease.key}: released without reclaiming disk space: {why}")
                return 1
        elif args.action == "prune":
            wanted = {str(uuid.UUID(udid)).upper() for udid in args.udids} or None
            listed = lambda: {entry["udid"].upper() for entries in pool.listing().get("devices", {}).values()
                              for entry in entries}
            unknown = (wanted or set()) - listed()
            hours = getattr(args, "kind_idle_hours", None)
            pruned = pool.prune(udids=wanted, kind_after=KIND_PRUNE_AFTER if hours is None else timedelta(hours=hours))
            print("\n".join(pruned) if pruned else "Nothing was pruned")
            # A kind's template follows its last member, so the names pruned may outnumber the UDIDs named.
            return 1 if wanted and (unknown or wanted & listed()) else 0
        return 0
    except Stopped as stop:
        print(f"queuekeeper simulator-pool: stopped by signal {stop.number}", file=sys.stderr)
        return 128 + stop.number
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        print(f"queuekeeper simulator-pool: {error}", file=sys.stderr)
        return 1
