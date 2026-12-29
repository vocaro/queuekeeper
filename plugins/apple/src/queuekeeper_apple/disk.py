"""The Apple plugin's disk items for `qk disk`: simulators and their runtimes, Xcode's DerivedData and device
support, the SwiftPM cache, kept app builds (decision E of historical issue 403) and the system Python's
bytecode for Queuekeeper's projects (vocaro/queuekeeper#292, #388). The core lists and removes them with its own
(queuekeeper.disk); `register` adds them."""
from dataclasses import dataclass, field
import datetime
import glob
import json
import math
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import zipfile
from xml.parsers.expat import ExpatError

from queuekeeper import disk, farm, plugins
from queuekeeper.config import TOOLKIT_ROOT
from queuekeeper.disk import (
    CANDIDATE,
    Item,
    KEPT,
    OWNER,
    age,
    cache_item,
    described,
    git,
    last_activity,
)
from queuekeeper_mobile import devices as device_record
from . import app_builds as kept_apps, app_stores, apple_platform  # noqa: F401 -- switches the Apple platform on
from . import derived_data as derived_checks
from .simulators import pool as simulator_pool, runtime_host

CATEGORIES = {"simulator": "Simulators", "runtime": "Simulator runtimes", "derived-data": "Xcode DerivedData",
              "device-support": "Xcode device support (symbols copied from connected devices)",
              "swiftpm-artifacts": "SwiftPM binary downloads",
              "swiftpm-cache": "SwiftPM shared cache",
              "app-builds": "Kept app builds and their build caches (qk apple app)",
              "python-bytecode": "The system Python's bytecode for Queuekeeper's projects (~/Library/Caches)"}
# A runtime no device uses is removed once it has gone unused this long, as a pool member is pruned: a
# lane may make its devices on it next.
RUNTIME_IDLE_DAYS = 14
# The shortest idle limits the loosened rules give, when the volume is short of space (disk.loosen): a runtime no
# device uses, and a pool's whole kind. A runtime is a large download to restore, so it keeps a day; a pool's
# simulators can always be remade, so a kind goes after an hour like other items. A kind used today is in a
# lane's rotation only when the volume is not short of space.
RUNTIME_IDLE_FLOOR = 86400.0
KIND_IDLE_FLOOR = disk.IDLE_FLOOR
# The Item.rank of a pool member whose template stays: it shares the template's blocks, so removing it frees little.
LONE_MEMBER_RANK = 1
UUID = re.compile(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", re.IGNORECASE)
# Xcode names a workspace's DerivedData folder NAME-<28 letters>; other folders are shared caches.
WORKSPACE_FOLDER = re.compile(r".+-[a-z]{28}")
# What an xcodebuild leaves in a folder it writes no info.plist for, when it resolves packages or tests
# without building: logs, resolved package checkouts and test results, and no build products to lose.
UNBUILT = frozenset({"Logs", "SourcePackages", "TestResults"})
# A Build folder that holds nothing but ProfileData holds a test run's coverage data, not build products:
# xcodebuild test-without-building without -derivedDataPath leaves one per run.
COVERAGE_ONLY = frozenset({"ProfileData"})
# Nor does one that holds, besides coverage data, only Intermediates.noindex: the build system's planning cache
# (XCBuildData) and compiler output, which the next build writes again, with no Products to run. Xcode leaves
# one when a build of a workspace it records no info.plist for stops before its products (owner, 2026-11-26).
NO_PRODUCTS = frozenset({"ProfileData", "Intermediates.noindex"})
# qk apple app's store of kept builds under the account's home (app_builds.store_root).
APP_STORE = derived_checks.APP_STORE
# Where Xcode copies a connected device's symbols, one folder for each OS build: "iOS DeviceSupport", and the same
# for watchOS, tvOS and visionOS. Xcode names a folder "MODEL VERSION (BUILD)", as "iPhone17,1 27.2 (24B119)", or
# without the model before Xcode 14, and some with the architecture after it, as "16.0 (20A362) arm64e".
DEVICE_SUPPORT = "Library/Developer/Xcode"
SYMBOLS = re.compile(r"(?:(?P<model>\S+) )?(?P<version>[0-9]+(?:\.[0-9]+)*) \((?P<build>[0-9]+[A-Z][0-9]+[a-z]?)\)"
                     r"(?: (?P<arch>\S+))?")
# Where the system Python keeps the bytecode it compiles (its sys.pycache_prefix), in folders that repeat each
# source file's absolute path. `qk disk` lists only the folders of Queuekeeper's projects and its own checkout: other
# caches under ~/Library/Caches, such as Homebrew's or VS Code's, are not Queuekeeper's to clean (vocaro/queuekeeper#388).
PYTHON_BYTECODE = "Library/Caches/com.apple.python"


def _json(run, *arguments):
    try:
        result = run(["xcrun", "simctl", *arguments], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        return None


def pools(development, run=subprocess.run):
    """The simulator pools the projects' main checkouts name in queuekeeper.json, in the working
    tree or at origin/main, since a main checkout can lag the project's main."""
    if not Path(development).is_dir(): return frozenset()
    found = set()
    for path in Path(development).iterdir():
        if not (path / ".git").is_dir(): continue
        found.add(simulator_pool.configured(path))
        try:
            text = git(run, path, "show", "origin/main:queuekeeper.json", timeout=30).stdout
            found.add(json.loads(text).get("simulatorPool"))
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            pass
    return frozenset(filter(None, found))


def logged_pools(directory=None):
    """The simulator pools that `qk apple simulator-pool take` logged a hold of, in the hold log and its predecessor:
    a project with no checkout under ~/Development still leaves members, which the pruning rules judge as any
    other pool's (FileHandoffLib's stayed after its checkout went)."""
    from queuekeeper import offload_host
    folder = Path(directory) if directory else offload_host.admission_directory()
    found = set()
    for name in (offload_host.HOLD_LOG, offload_host.PREVIOUS_HOLD_LOG):
        try: text = (folder / name).read_text(errors="replace")
        except OSError: continue
        for line in text.splitlines():
            try: pool = json.loads(line).get("pool")
            except (ValueError, AttributeError): continue
            if isinstance(pool, str) and pool.strip(): found.add(pool)
    return frozenset(found)


def default_devices(directory):
    """The devices CoreSimulator made for each runtime, which any session may use."""
    return simulator_pool.default_devices(directory)


def device_records():
    """Every device reservation record's text, or None when a record exists but cannot be read.

    The devices module owns the paths. The account's record is read even under an override, so an
    isolated record never hides a real reservation, and legacy records still count."""
    paths = list(dict.fromkeys([device_record.record_path(), device_record.default_path()]))
    paths += sorted(map(Path, glob.glob(device_record.LEGACY)))
    records = {}
    for path in paths:
        if not path.exists(): continue
        try: records[str(path)] = path.read_text(errors="replace")
        except OSError: records[str(path)] = None
    return records


def disposable_name(name):
    """A disposable device carries a UUID in its unique name; a pool or default device never does."""
    return bool(UUID.search(name))


def idle_since(stamp, now):
    """Seconds since an ISO 8601 stamp such as simctl's lastUsedAt, or None when there is none to read."""
    if not stamp: return None
    try: return now - datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError): return None


def last_used(device, directory, now):
    idle = idle_since(device.get("lastUsedAt") or device.get("lastBootedAt"), now)
    if idle is not None: return idle
    return now - last_activity(directory) if directory and os.path.isdir(directory) else None


def prune_command(pool, udid, kind_after=simulator_pool.KIND_PRUNE_AFTER):
    """Pruning reserves the member, checks it again and records the deletion, with the kind's idle limit when
    the volume's pressure shortened it."""
    # Rounded down, so the prune's own check is never stricter than the inventory's.
    hours = math.floor(kind_after / datetime.timedelta(hours=1) * 100) / 100
    limit = [] if kind_after == simulator_pool.KIND_PRUNE_AFTER else ["--kind-idle-hours", f"{hours:.2f}"]
    return ["python3", str(TOOLKIT_ROOT / "bin/qk"), "apple", "simulator-pool", "--pool", pool, "--owner", "qk disk",
            "prune", *limit, udid]


def kind_limit(host):
    """How long a pool's whole kind must be unused before its last member and template go: KIND_PRUNE_AFTER, or
    shorter when the volume is short of space, in whole minutes, so the prune command says it exactly."""
    standard = simulator_pool.KIND_PRUNE_AFTER.total_seconds()
    seconds = disk.window(host, standard, KIND_IDLE_FLOOR)
    if seconds == standard: return simulator_pool.KIND_PRUNE_AFTER
    return datetime.timedelta(minutes=int(seconds // 60))


def pool_members(host):
    """Each pool member's UDID: its pool, the member and the pool's members."""
    found = {}
    for pool in host.pools:
        every = simulator_pool.members(pool, host.simulators)
        found.update({member.udid: (pool, member, every) for member in every})
    return found


def pool_templates(host):
    """Each pool's warmed templates by UDID: the pool and the template."""
    return {template.udid: (pool, template) for pool in host.pools
            for template in simulator_pool.templates(pool, host.simulators)}


def record_entries(host):
    """Every readable record's entries, as one record for the pruning rule."""
    entries = {}
    for text in host.records.values():
        try: value = json.loads(text) if text else {}
        except ValueError: continue
        if isinstance(value, dict) and isinstance(value.get("devices"), dict): entries.update(value["devices"])
    return {"devices": entries}


def naming_record(records, udid, name):
    """The first readable device record that names a simulator, by its UDID or by its name as a JSON string, or None."""
    return next((path for path, text in records.items() if text and (udid in text.upper() or
                 (name and json.dumps(name).upper() in text.upper()))), None)


def unpooled(host):
    """[(runtime, device)] of the simulators simctl lists that no known pool, device record or Xcode default accounts
    for: made by hand, by a script or by an agent, which nothing here can tell apart. None when that cannot be judged,
    as when simctl or a device record could not be read."""
    if host.simulators is None or None in host.records.values(): return None
    known = {*pool_members(host), *pool_templates(host), *host.default_devices}
    return [(runtime, device) for runtime, devices in host.simulators.get("devices", {}).items() for device in devices
            if device["udid"].upper() not in known
            and naming_record(host.records, device["udid"].upper(), device.get("name", "")) is None]


def refused_deletion(pool, device, entries):
    """What the record says of a member or template that simctl may not delete, or None: each cleanup would try
    it again and fail, so its owner decides (vocaro/queuekeeper#669)."""
    failed = simulator_pool.deletion_failed(device, entries)
    if failed is None or simulator_pool.deletion_retry(failed) is not None: return None
    return f"that simctl could not delete: {simulator_pool.deletion_said(pool, device, failed)}"


def simulators(host, usage, sizes):
    if host.simulators is None:
        return [Item("simulator", "simctl", KEPT, "`xcrun simctl list -j` failed, so no simulator can be shown unowned")]
    unreadable = [path for path, text in host.records.items() if text is None]
    pooled, entries, templated = pool_members(host), record_entries(host), pool_templates(host)
    now = datetime.datetime.fromtimestamp(host.now, datetime.timezone.utc)
    kind_after = kind_limit(host)
    items, listed = [], set()
    by_udid, waiting = {}, []  # each device's item, and the templates kept only because their kind has members
    for runtime, devices in host.simulators.get("devices", {}).items():
        for device in devices:
            udid, name = device["udid"].upper(), device.get("name", "")
            listed.add(udid)
            data = device.get("dataPath")
            directory = os.path.dirname(data) if data else (str(host.device_directory / udid) if host.device_directory else "")
            size = sizes.of(directory) if directory and os.path.isdir(directory) else \
                int(device.get("dataPathSize") or 0) + int(device.get("logPathSize") or 0)
            idle = last_used(device, directory, host.now)
            label = f"{udid} {name} ({runtime.rsplit('.', 1)[-1]})"
            def item(status, reason, command=None):
                # Only a folder that exists now: --delete skips an item whose folder is gone (disk.delete).
                made = Item("simulator", label, status, reason, size, command, idle,
                            directory if directory and os.path.isdir(directory) else None)
                by_udid[udid] = made
                return made
            command = ["xcrun", "simctl", "delete", udid]
            record = naming_record(host.records, udid, name)
            use = usage.of(directory) if directory else None
            process = usage.naming(udid)
            if device.get("state") != "Shutdown": items.append(item(KEPT, f"{device.get('state')}: a session is using it"))
            elif unreadable: items.append(item(KEPT, "a device record could not be read: " + ", ".join(unreadable)))
            elif use: items.append(item(KEPT, "in use: " + described(use)))
            elif process: items.append(item(KEPT, f"named in the arguments of PID {process.pid}"))
            # The pruning rule reads the record's entries for a member itself.
            elif udid in pooled:
                pool, member, every = pooled[udid]
                allowed, why = simulator_pool.prunable(member, every, simulator_pool.entries_for(member, entries), now,
                                                       idle_kinds=True, kind_after=kind_after)
                refused = refused_deletion(pool, member, entries) if allowed else None
                items.append(item(OWNER, f"a member of the {pool} pool, unused, {refused}",
                                  prune_command(pool, udid, kind_after)) if refused else
                             item(CANDIDATE, f"a member of the {pool} pool eligible for pruning: {why}",
                                  prune_command(pool, udid, kind_after)) if allowed else
                             item(KEPT, f"a member of the {pool} pool, kept: {why}"))
            elif udid in templated:
                pool, template = templated[udid]
                # Pruning the last member of a kind unused for 7 days deletes the kind's template with it.
                kind = [member for member in simulator_pool.members(pool, host.simulators) if member.kind == template.kind]
                allowed, why = simulator_pool.template_prunable(
                    template, kind, simulator_pool.entries_for(template, entries), now, kind_after)
                gone = "unavailable, its runtime gone" if not device.get("isAvailable", True) else why
                # A template whose warm-up failed stays until a take remakes it, and says so (vocaro/queuekeeper#203).
                failed = simulator_pool.out_of_use(entries["devices"].get(template.name))
                failed = f"; {failed}, until a take remakes it" if failed else ""
                refused = refused_deletion(pool, template, entries) if allowed else None
                items.append(item(OWNER, f"the {pool} pool's warmed template of its kind, unused, {refused}",
                                  prune_command(pool, udid, kind_after)) if refused else
                             item(CANDIDATE, f"the {pool} pool's warmed template of its kind, {gone}{failed}; the next "
                                             "new member of the kind warms another", prune_command(pool, udid, kind_after))
                             if allowed else
                             item(KEPT, f"the {pool} pool's warmed template of its kind, kept: {why}{failed}"))
                if not allowed and kind and getattr(host, "cutoff", None) is not None:
                    waiting.append((items[-1], pool, template, kind))
            elif record: items.append(item(KEPT, f"named in the device record {record}"))
            elif disposable_name(name):
                if idle is not None and idle >= disk.window(host, host.min_idle):
                    gone = "" if device.get("isAvailable", True) else "; unavailable, its runtime is gone"
                    items.append(item(CANDIDATE, f"a disposable device (unique name) left shut down and unreferenced; "
                                                 f"last used {age(idle)} ago{gone}", command))
                else: items.append(item(KEPT, "a disposable device with no recorded use" if idle is None
                                        else f"a disposable device last used {age(idle)} ago"))
            elif not device.get("isAvailable", True):
                items.append(item(CANDIDATE, f"unavailable ({device.get('availabilityError', 'runtime missing')}), "
                                             "so nothing can run on it", command))
            elif udid in host.default_devices:
                items.append(item(CANDIDATE, "Xcode's default device for its runtime, which Xcode makes again; a "
                                             "script that picks a device by name fills it instead of a pool member",
                                  command))
            else:
                items.append(item(KEPT, "a named device in no project's pool, perhaps made by hand; "
                                        "only its owner removes it"))
    if host.device_directory and host.device_directory.is_dir():
        for directory in host.device_directory.iterdir():
            if directory.is_dir() and UUID.fullmatch(directory.name) and directory.name.upper() not in listed:
                use = usage.of(directory)
                items.append(Item("simulator", str(directory), KEPT if use else CANDIDATE,
                                  "in use: " + described(use) if use else "a device directory CoreSimulator no longer lists",
                                  sizes.of(directory), None if use else ["rm", "-rf", "--", str(directory)],
                                  host.now - last_activity(directory)))
    # Under pressure a template goes with its kind when every member of the kind is a candidate: pruning the last
    # member prunes the template, which must then be unused as long. Templates are listed after the members, so
    # --delete reaches them last and skips one already gone with its kind.
    for kept, pool, template, kind in waiting:
        if not all(by_udid.get(member.udid) and by_udid[member.udid].status == CANDIDATE for member in kind): continue
        allowed, why = simulator_pool.template_prunable(template, [], simulator_pool.entries_for(template, entries),
                                                        now, kind_after)
        if not allowed: continue
        kept.status, kept.command = CANDIDATE, prune_command(pool, template.udid, kind_after)
        kept.reason = (f"the {pool} pool's warmed template of its kind, every member of which is a candidate, so it "
                       f"goes with the last: {why.replace('its kind has no member left and it is', 'it is')}; the "
                       "next new member of the kind warms another")
    # A pool member is an APFS clone of its template, so removing it frees little while the template stays: a kind
    # whose template goes too (every member a candidate) is removed whole, and early; a lone member goes after the
    # items that free real space (vocaro/queuekeeper#386).
    whole = {(pool, template.kind) for udid, (pool, template) in templated.items()
             if udid in by_udid and by_udid[udid].status == CANDIDATE}
    for udid, (pool, template) in templated.items():
        if udid in by_udid: by_udid[udid].group = f"{pool}/{template.kind}"
    for udid, (pool, member, every) in pooled.items():
        if udid not in by_udid: continue
        by_udid[udid].group = f"{pool}/{member.kind}"
        if (pool, member.kind) not in whole: by_udid[udid].rank = LONE_MEMBER_RANK
    last = {id(by_udid[udid]) for udid in templated if udid in by_udid}
    items.sort(key=lambda found: id(found) in last)
    return items


def runtimes_there(second):
    """Another Mac's runtime images, read as `qk remote setup --runtimes` reads them, each with its build and
    the simulators on its runtime identifier there (users); {"error": why} when they cannot be read, and None
    without another Mac."""
    if not second: return None
    from queuekeeper import remote  # remote imports this module
    from .simulators import runtimes as simulator_runtimes  # which imports remote
    try:
        developer = remote.developer_directory()
        if developer is None: return {"error": "this Mac has no Xcode selected"}
        found = simulator_runtimes.runtime_images(second, second, developer)
    except Exception as error:  # an unreachable or misconfigured Mac, whatever it raises
        return {"error": str(error).splitlines()[0][:200] if str(error) else type(error).__name__}
    if isinstance(found, dict) and found.get("problem"): return {"error": found["problem"]}
    if not isinstance(found, dict) or not isinstance(found.get("images"), list):
        return {"error": "simctl did not list its runtime images"}
    return {"images": found["images"]}


def across(host, item, build):
    """A runtime candidate as another Mac's copy of it leaves it. The Macs keep the same runtimes
    (historical issue 123): `qk remote setup --runtimes` deletes a runtime only one Mac lists from that Mac
    when no simulator on its identifier uses it there, and downloads it on the Mac that lacks it otherwise. So a
    build removed here while another Mac's copy counts as used would only be downloaded again."""
    macs = host.offload_hosts or tuple(filter(None, [host.offload_host]))
    if not macs or item.status != CANDIDATE: return item
    def kept(why): return Item(item.category, item.path, KEPT, f"{item.reason}; but {why}", item.size, None, item.idle)
    # Each of the farm's Macs in turn: one whose copy counts as used, or cannot be judged, keeps the build here.
    for mac in macs:
        there = (host.remote_runtimes_by or {}).get(mac) or (host.remote_runtimes if mac == host.offload_host else None) \
            or {"error": "not read"}
        second = farm.named(mac)
        if "error" in there:
            return kept(f"{second}'s runtimes could not be read ({there['error']}), so whether `qk remote setup "
                        "--runtimes` would download it again is unknown")
        copies = [image for image in there["images"] if isinstance(image, dict) and image.get("build") == build]
        if not copies:
            item.reason += f"; {second} holds no copy, so removing it here also leaves the Macs alike"
        elif any(image.get("users") is None for image in copies):
            return kept(f"{second} holds a copy whose simulators could not be listed, so whether `qk remote setup "
                        "--runtimes` would download it again is unknown")
        elif any(image["users"] for image in copies):
            users = max(len(image["users"]) for image in copies)
            return kept(f"{second} holds a copy, which the {users} simulators on its identifier there count as used, so "
                        f"`qk remote setup --runtimes` would download it here again; it can go once {second}'s copy can")
        elif keeping := next((image["kept"] for image in copies if image.get("kept")), None):
            return kept(f"{second} keeps its copy ({keeping}), so `qk remote setup --runtimes` would download it here "
                        "again")
        else:
            item.reason += (f"; {second} holds a copy no simulator uses there, which `qk remote setup --runtimes` then "
                            "deletes, leaving the Macs alike")
    return item


# What else names runtime builds to keep: each returns {build: where}. The toolkit's VoiceOver framework adds the
# builds it has qualified for guarded activation.
PINNED = []


def pinned_builds():
    """The runtime builds that this Mac's own settings keep, whichever project runs this (runtime_host.kept_runtimes),
    or that something outside the plugin names (PINNED), each with why. Raises ValueError when the settings cannot be
    read, and then no runtime may be deleted."""
    found = {}
    for pinned in PINNED: found.update(pinned())
    found.update({build: f"this Mac's settings keep it: {why}" for build, why in runtime_host.kept_runtimes().items()})
    return found


def recorded_builds(text):
    """Every string a device record holds but under installedBuilds, the census of builds installed when a
    template was warmed: a build the census names runs nothing, and leaving it only makes the pool warm that
    template again (simulators.pool.template_current). A record that is not JSON is taken whole, word by word."""
    try: value = json.loads(text)
    except ValueError: return set(re.findall(r"[A-Za-z0-9]+", text))
    found, stack = set(), [value]
    while stack:
        value = stack.pop()
        if isinstance(value, dict): stack += [item for key, item in value.items() if key != "installedBuilds"]
        elif isinstance(value, list): stack += value
        elif isinstance(value, str): found.update(re.findall(r"[A-Za-z0-9]+", value))
    return found


def chosen_builds(host):
    """For each runtime identifier with several installed builds, the build CoreSimulator resolves its devices
    to and how that is known: the build `simctl runtime match list` chooses for an installed SDK, else the build
    whose image CoreSimulator last used. An identifier whose choice neither shows is left out."""
    groups = {}
    for image in host.runtimes.values():
        groups.setdefault(image.get("runtimeIdentifier", ""), []).append(image)
    sdks = {}
    for sdk, match in (host.matches or {}).items():
        if isinstance(match, dict) and match.get("chosenRuntimeBuild"): sdks.setdefault(match["chosenRuntimeBuild"], sdk)
    chosen = {}
    for identifier, images in groups.items():
        builds = {image.get("build") for image in images}
        if len(images) < 2 or None in builds or len(builds) < len(images): continue
        matched = [image for image in images if image["build"] in sdks]
        if len(matched) == 1:
            build = matched[0]["build"]
            chosen[identifier] = (build, f"`simctl runtime match list` chooses for the {sdks[build]} SDK")
            continue
        if matched: continue
        stamps = sorted(((idle_since(image.get("lastUsedAt"), host.now), image["build"]) for image in images
                         if idle_since(image.get("lastUsedAt"), host.now) is not None))
        if stamps and (len(stamps) == 1 or stamps[0][0] != stamps[1][0]):
            chosen[identifier] = (stamps[0][1], "CoreSimulator used last, no installed SDK choosing a build")
    return chosen


def simulators_running(host):
    """Why no runtime can be deleted now, or None: a simulator that is not shut down, or one a reservation in a
    device record still holds, whose run boots it next. CoreSimulator serves every simulator from one launch
    host, and deleting a runtime, even one no device uses, can crash it and end the tests in all of them: on
    2026-11-13 two deletions of unused iOS 27.2 builds crashed SimLaunchHost under another project's gate on
    iOS 27.0, and each of its four shards lost a test (vocaro/queuekeeper#154)."""
    devices = [device for listed in host.simulators.get("devices", {}).values() for device in listed]
    live = sorted(f"{device.get('name', '?')}, {device.get('state')}" for device in devices
                  if device.get("state") != "Shutdown")
    if live:
        more = f" and {len(live) - 3} more" if len(live) > 3 else ""
        return (f"{len(live)} simulator{' is' if len(live) == 1 else 's are'} running "
                f"({'; '.join(live[:3])}{more})")
    names = {device.get("name") for device in devices}
    udids = {str(device.get("udid", "")).upper() for device in devices}
    for key, entry in sorted(record_entries(host)["devices"].items()):
        if not isinstance(entry, dict) or not (key in names or str(entry.get("device") or "").upper() in udids):
            continue
        state = device_record.condition(entry)
        if state != "released": return f"a device record's reservation of the simulator {key} is {state}"
    return None


def runtimes(host):
    """Each runtime image, none of them a candidate while simulators run (simulators_running), nor while a plugin that
    may pin one is left out (plugins.LEFT_OUT) or this Mac's settings cannot say which it keeps (host.pins_problem)."""
    if plugins.LEFT_OUT:
        why = (f"; but {', '.join(plugins.LEFT_OUT)}, which may pin it, is not approved to load, so every runtime stays: "
               "run `qk plugins allow` in the project if you trust it")
        return [Item(item.category, item.path, KEPT, item.reason + why, item.size, None, item.idle)
                if item.status == CANDIDATE else item for item in listed_runtimes(host)]
    if host.pins_problem:
        why = f"; but which runtimes this Mac keeps is unknown, so every runtime stays: {host.pins_problem}"
        return [Item(item.category, item.path, KEPT, item.reason + why, item.size, None, item.idle)
                if item.status == CANDIDATE else item for item in listed_runtimes(host)]
    busy = None if host.runtimes is None or host.simulators is None else simulators_running(host)
    def waits(item):
        if not busy or item.status != CANDIDATE: return item
        return Item(item.category, item.path, KEPT, f"{item.reason}; but {busy}, and deleting any runtime can "
                    "crash the launch host every simulator shares, so it waits until none is running or reserved",
                    item.size, None, item.idle)
    return [waits(item) for item in listed_runtimes(host)]


def listed_runtimes(host):
    if host.runtimes is None or host.simulators is None: return []
    used = {}
    for runtime, devices in host.simulators.get("devices", {}).items():
        used[runtime] = used.get(runtime, 0) + len(devices)
    chosen = chosen_builds(host)
    unreadable = [path for path, text in host.records.items() if text is None]
    limit = disk.window(host, RUNTIME_IDLE_DAYS * 86400, RUNTIME_IDLE_FLOOR)
    within = f"{RUNTIME_IDLE_DAYS} days" if limit == RUNTIME_IDLE_DAYS * 86400 else age(limit)
    items = []
    for key, image in host.runtimes.items():
        identifier = image.get("runtimeIdentifier", "")
        label = f"{image.get('identifier', key)} {identifier.rsplit('.', 1)[-1]} ({image.get('build', '?')})"
        size, stamp, build = int(image.get("sizeBytes") or 0), image.get("lastUsedAt"), image.get("build")
        command = ["xcrun", "simctl", "runtime", "delete", image.get("identifier", key)]
        idle = idle_since(stamp, host.now)
        if identifier in chosen and chosen[identifier][0] != build:
            # A superseded build: CoreSimulator resolves the identifier's devices to another build, so none runs
            # on this one, unless the toolkit or a reservation names it.
            other, how = chosen[identifier]
            superseded = f"superseded by {other}, the build of {identifier.rsplit('.', 1)[-1]} {how}"
            record = next((path for path, text in host.records.items() if text and build in recorded_builds(text)), None)
            if build in host.pinned: items.append(Item("runtime", label, KEPT, f"{superseded}, but {host.pinned[build]}", size))
            elif unreadable:
                items.append(Item("runtime", label, KEPT, f"{superseded}, but a device record could not be read: "
                                  + ", ".join(unreadable), size))
            elif record: items.append(Item("runtime", label, KEPT, f"{superseded}, but the device record {record} names it", size))
            elif image.get("deletable") is False:
                items.append(Item("runtime", label, KEPT, f"{superseded}, but not deletable: it came with Xcode", size))
            elif idle is not None and idle < limit:
                items.append(Item("runtime", label, KEPT, f"{superseded}, but used {age(idle)} ago, within "
                                  f"{within}", size, idle=idle))
            else:
                items.append(across(host, Item("runtime", label, CANDIDATE, f"{superseded}, so no device runs on it; "
                                  f"no pin or reservation names it; last used {stamp or 'never'}, over "
                                  f"{within} ago or never", size, command, idle), build))
        elif used.get(identifier):
            items.append(Item("runtime", label, KEPT, f"{used[identifier]} devices use it" +
                              (f": the build of its identifier {chosen[identifier][1]}" if identifier in chosen else "") +
                              (f"; {host.pinned[build]}" if build in host.pinned else ""), size))
        elif build in host.pinned: items.append(Item("runtime", label, KEPT, f"no device uses it, but {host.pinned[build]}", size))
        elif image.get("deletable") is False:
            items.append(Item("runtime", label, KEPT, "not deletable: it came with Xcode", size))
        elif idle is not None and idle < limit:
            items.append(Item("runtime", label, KEPT, f"no device uses it, but it was used {age(idle)} ago, within "
                              f"{within}; a lane may create its devices on it next", size, idle=idle))
        else:
            items.append(across(host, Item("runtime", label, CANDIDATE, f"no device uses it; last used "
                                           f"{stamp or 'never'}, over {within} ago or never; xcodebuild "
                                           "downloads it again", size, command, idle), build))
    return items


def derived_cache(host, usage, sizes, child, reason, workspace=None):
    info = child.lstat()
    item = cache_item(host, usage, sizes, "derived-data", child, reason)
    if item.status == CANDIDATE:
        if usage.naming(child.name[-28:]):
            return Item("derived-data", str(child), KEPT, "a process names the DerivedData folder", item.size)
        risk = derived_checks.dependency_risk(host.run, child)
        if not risk and host.scoped: risk = derived_checks.busy(host.run, child)
        if risk: return Item("derived-data", str(child), KEPT, risk, item.size)
        item.identity = f"{info.st_dev}:{info.st_ino}:{workspace or ''}"
    return item


def derived_data(host, usage, sizes):
    root = host.home / "Library/Developer/Xcode/DerivedData"
    if derived_checks.state(root) != "present" or not root.is_dir(): return []
    items = []
    for child in sorted(root.iterdir()):
        if host.target and host.target != str(child): continue
        if not child.is_dir(follow_symlinks=False): continue
        if not WORKSPACE_FOLDER.fullmatch(child.name):
            items.append(Item("derived-data", str(child), KEPT, "shared by every Xcode build", sizes.of(child)))
            continue
        info = child / "info.plist"
        if (child / ".git").exists(follow_symlinks=False) or info.is_symlink():
            items.append(Item("derived-data", str(child), KEPT, "working tree or linked metadata", sizes.of(child)))
            continue
        workspace = None
        if info.is_file(follow_symlinks=False):
            try:
                with info.open("rb") as handle:
                    record = plistlib.load(handle)
                if isinstance(record, dict): workspace = record.get("WorkspacePath")
            except (OSError, plistlib.InvalidFileException, ValueError, ExpatError):
                pass
        if workspace:
            state = derived_checks.workspace_state(host, workspace)
            if state is None: continue  # another workspace's build
        if not workspace:
            names = sorted(entry.name for entry in child.iterdir())
            held = ", ".join(names[:5]) or "nothing"
            built = sorted(entry.name for entry in (child / "Build").iterdir()) if "Build" in names \
                and (child / "Build").is_dir(follow_symlinks=False) else None
            if set(names) - {"Build"} <= UNBUILT and ("Build" not in names or (built and set(built) <= NO_PRODUCTS)):
                # No project to trace it to, but nothing in it a build could need again: a candidate once
                # idle and unused, as a folder whose workspace is gone.
                what = "no build products" if "Build" not in names else \
                    "Build holding only coverage data" if built == sorted(COVERAGE_ONLY) else \
                    "Build holding only " + " and ".join(built) + ", no products"
                items.append(derived_cache(host, usage, sizes, child,
                                           f"records no workspace; holds only {held}, {what}"))
                continue
            use = usage.of(child)
            busy = derived_checks.busy(host.run, child) if host.scoped else "in use: " + described(use) if use else None
            items.append(Item("derived-data", str(child), KEPT if busy else OWNER,
                              busy or f"records no workspace; holds {held}",
                              sizes.of(child), None if busy else ["rm", "-rf", "--", str(child)],
                              host.now - last_activity(child)))
        elif state == "missing":
            items.append(derived_cache(host, usage, sizes, child, f"its workspace {workspace} is gone", workspace))
        else:
            why = "exists" if state == "present" else "could not be checked without following links"
            items.append(Item("derived-data", str(child), KEPT, f"its workspace {workspace} {why}", sizes.of(child)))
    return items


def symbols_build(name):
    """(device, version, build, beta) a device support folder's name gives, or None for any other name: device is
    the model and architecture the name has, either None in a name without it, version a tuple to compare and beta
    whether the build is a beta's, whose build number ends in a letter, as 24B5110a."""
    match = SYMBOLS.fullmatch(name)
    if not match: return None
    build = match["build"]
    return ((match["model"], match["arch"]), tuple(int(part) for part in match["version"].split(".")), build,
            build[-1].islower())


def build_order(build):
    """A build's place among one release's builds, as 24A335 before 24B119."""
    match = re.fullmatch(r"([0-9]+)([A-Z])([0-9]+)([a-z]?)", build)
    return (int(match[1]), match[2], int(match[3]), match[4]) if match else (0, "", 0, build)


def device_support(host, usage, sizes):
    """The symbols Xcode copies from a connected device for each OS build it runs, several GiB a folder, which
    Xcode copies again when a device on that build next connects. A folder is a candidate once idle when it is
    for a beta build, or a folder of the same platform has a later release build for the same model (the folders
    whose older names give no model counting as one model); any other folder is the owner's decision, since only
    the owner knows which devices still run that build (vocaro/queuekeeper#292)."""
    root = host.home / DEVICE_SUPPORT
    if not root.is_dir(): return []
    items = []
    for platform in sorted(root.glob("*DeviceSupport")):
        if not platform.is_dir() or platform.is_symlink(): continue
        folders = [(child, symbols_build(child.name)) for child in sorted(platform.iterdir())
                   if child.is_dir() and not child.is_symlink()]
        releases = {}
        for _, found in folders:
            if found and not found[3]: releases.setdefault(found[0], []).append(found)
        for child, found in folders:
            if not found:
                use = usage.of(child)
                items.append(Item("device-support", str(child), KEPT, "in use: " + described(use) if use else
                                  "a name Xcode does not give its device support folders", sizes.of(child)))
                continue
            model, version, build, beta = found
            device = f"the {model[0]}" if model[0] else "devices"
            later = max((other for other in releases.get(model, ()) if (other[1], build_order(other[2])) >
                         (version, build_order(build))), default=None, key=lambda other: (other[1], build_order(other[2])))
            again = f"Xcode copies it again if {device} connects on {build}"
            if beta:
                items.append(cache_item(host, usage, sizes, "device-support", child,
                                        f"symbols of {device} on the beta build {build}; {again}"))
            elif later:
                items.append(cache_item(host, usage, sizes, "device-support", child,
                                        f"symbols of {device} on {build}, superseded by the release build {later[2]} "
                                        f"({'.'.join(map(str, later[1]))}); {again}"))
            else:
                use = usage.of(child)
                items.append(Item("device-support", str(child), KEPT if use else OWNER,
                                  "in use: " + described(use) if use else
                                  f"symbols of {device} on the newest release build {build} it has; only the owner "
                                  f"knows whether a device still runs it; {again}", sizes.of(child),
                                  None if use else ["rm", "-rf", "--", str(child)], host.now - last_activity(child)))
    return items


def queuekeeper_checkouts(host):
    """The checkouts whose Python is Queuekeeper's: each main checkout in the development folder that has a
    queuekeeper.json, and Queuekeeper's own."""
    found = [main for main in disk.main_checkouts(host) if (main / "queuekeeper.json").is_file()]
    return [*found, *([] if TOOLKIT_ROOT in found else [TOOLKIT_ROOT])]


def python_bytecode(host, usage, sizes):
    """The system Python's bytecode for each of Queuekeeper's checkouts (queuekeeper_checkouts), which it compiles
    again as it imports: a candidate once idle and unused. The rest of its cache is not Queuekeeper's, so it is not
    listed (vocaro/queuekeeper#388)."""
    root = host.home / PYTHON_BYTECODE
    if not root.is_dir() or root.is_symlink(): return []
    items, seen = [], set()
    for checkout in queuekeeper_checkouts(host):
        for path in dict.fromkeys([Path(os.path.abspath(checkout)), checkout.resolve()]):
            folder = root / path.relative_to(path.anchor)
            # A link on the way would have `rm -rf` reach outside the cache.
            linked = any(part.is_symlink() for part in [folder, *folder.parents] if root in part.parents)
            if folder in seen or linked or not folder.is_dir(): continue
            seen.add(folder)
            items.append(cache_item(host, usage, sizes, "python-bytecode", folder,
                                    f"the system Python's bytecode for {checkout.name}, which it compiles again"))
    return items


def app_builds(host, usage, sizes):
    """qk apple app's store (app_builds.py): each project's kept builds, which stay, being what `qk apple app run` opens, and
    its DerivedData for each platform, which only makes the next keep incremental and goes once idle. A store under a
    name no project has any more is a candidate as a whole once that is proven (app_stores)."""
    root = host.home / APP_STORE
    if not root.is_dir(): return []
    items = []
    for project in sorted(child for child in root.iterdir() if child.is_dir() and not child.is_symlink()):
        where = app_stores.named(host, root)[0].get(app_stores.folder_of(project.name))
        why = None if where else ("a keep is building in it now" if kept_apps.Store(project.name, root).busy()
                                  else app_stores.store_holds(host, usage, project))
        if not where and not why:
            idle = app_stores.idle_of(host, project)
            items.append(Item("app-builds", str(project), CANDIDATE, f"no project names {project.name}, so nothing opens or "
                              f"replaces its app builds; no process; idle {age(idle)}; its source worktree goes through Git",
                              sizes.of(project), app_stores.remove_command(host, project), idle))
            continue
        kept = project / "kept" if (project / "kept").is_dir() else project
        if where and kept != project:
            items.append(Item("app-builds", str(kept), KEPT, "the last good builds `qk apple app run` opens, "
                              f"the newest two of each platform; {where} gives this name", sizes.of(kept)))
        elif not where:
            items.append(Item("app-builds", str(kept), KEPT, f"no project found names {project.name}, but {why}",
                              sizes.of(kept)))
        derived = project / "derived"
        if derived.is_dir() and kept_apps.Store(project.name, root).busy():
            # The census reads a build's arguments word by word, and this path has a space in it: the lock says.
            items += [Item("app-builds", str(child), KEPT, "a keep is building with it now", sizes.of(child))
                      for child in sorted(derived.iterdir()) if child.is_dir() and not child.is_symlink()]
        elif derived.is_dir():
            items += [cache_item(host, usage, sizes, "app-builds", child, "qk apple app's build cache, which the next keep "
                                 "builds again in full") for child in sorted(derived.iterdir())
                      if child.is_dir() and not child.is_symlink()]
        # Each checkout's probe builds (`qk apple app build`): never kept, so a cache once no build of it runs.
        probes = project / kept_apps.PROBES
        for probe in sorted(probes.iterdir()) if probes.is_dir() else []:
            if not probe.is_dir() or probe.is_symlink(): continue
            if kept_apps.Store(probe.name, probes).busy():
                items.append(Item("app-builds", str(probe), KEPT, "a probe build is building with it now",
                                  sizes.of(probe)))
            else:
                items.append(cache_item(host, usage, sizes, "app-builds", probe, "a checkout's probe builds from "
                                        "`qk apple app build`, which are never kept"))
    return items


def binary_archive(path):
    """Check the ZIP directory without extracting anything or following a link."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            with zipfile.ZipFile(source) as archive:
                return bool(archive.infolist())
    except (zipfile.BadZipFile, UnicodeError, NotImplementedError):
        return False


def swiftpm_artifacts(host, usage, sizes):
    """SwiftPM encodes the HTTPS URL in the name of each cached binary archive."""
    root = host.home / "Library/Caches/org.swift.swiftpm/artifacts"
    if disk.path_state(root) != "present" or not root.is_dir(): return []
    for folder in (root.parent, root):
        info = folder.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022: return []
    items = []
    for path in sorted(root.iterdir()):
        if host.target and str(path) != host.target: continue
        if not re.fullmatch(r"https___[A-Za-z0-9]+_[A-Za-z0-9_]+_zip", path.name): continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode): continue
            idle = host.now - info.st_mtime
            reason = None
            if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
                reason = "not a private, single-link download"
            elif idle < host.window(host.min_idle):
                reason = f"changed {age(idle)} ago"
            elif not binary_archive(path):
                reason = "not a complete binary archive"
            elif usage.of(path) or usage.naming(path.name):
                reason = "in use"
            elif host.scoped:
                reason = disk.scoped_use(host.run, path, path.name, directory=False)
                if not reason and info.st_ctime_ns != path.lstat().st_ctime_ns:
                    reason = "download changed during inspection"
        except OSError:
            items.append(Item("swiftpm-artifacts", str(path), KEPT, "could not verify download"))
            continue
        if reason:
            items.append(Item("swiftpm-artifacts", str(path), KEPT, reason, sizes.of(path), idle=idle))
        else:
            items.append(Item("swiftpm-artifacts", str(path), CANDIDATE,
                              f"SwiftPM can fetch this binary archive again; unused for {age(idle)}",
                              sizes.of(path), ["rm", "--", str(path)], idle,
                              identity=f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:{info.st_size}"))
    return items


def swiftpm_cache(host, usage, sizes):
    root = host.home / "Library/Caches/org.swift.swiftpm"
    items = []
    for kind, what in (("repositories", "a cached clone"), ("artifacts", "a cached binary artifact")):
        directory = root / kind
        if disk.path_state(directory) == "present" and directory.is_dir():
            items += [cache_item(host, usage, sizes, "swiftpm-cache", child, what + " SwiftPM fetches again when needed")
                      for child in sorted(directory.iterdir()) if child.is_dir(follow_symlinks=False)]
    return items


@dataclass
class Host(disk.Host):
    """The core's Host, with what the plugin's items read from the machine."""
    simulators: dict = None
    runtimes: dict = None
    default_devices: frozenset = frozenset()
    device_directory: Path = None
    records: dict = field(default_factory=dict)
    pools: frozenset = frozenset()
    matches: dict = None  # `simctl runtime match list -j`: the runtime build chosen for each SDK
    pinned: dict = field(default_factory=dict)  # runtime builds a plugin or this Mac's settings keep, each with why
    pins_problem: str = None  # why those cannot be known (pinned_builds)
    # Another Mac's runtime images as `qk remote setup --runtimes` reads them (simulators.runtimes), or
    # {"error": why} when they cannot be read; None without another Mac.
    remote_runtimes: dict = None
    # The same for each of the farm's Macs that take work now, by its SSH destination.
    remote_runtimes_by: dict = None

    @classmethod
    def current(cls, min_idle, development=None, run=subprocess.run):
        host = super().current(min_idle, development, run)
        devices = host.home / "Library/Developer/CoreSimulator/Devices"
        host.simulators, host.runtimes = _json(run, "list", "-j"), _json(run, "runtime", "list", "-j")
        host.default_devices, host.device_directory, host.records = default_devices(devices), devices, device_records()
        host.pools = pools(host.development, run) | logged_pools()
        host.matches = _json(run, "runtime", "match", "list", "-j")
        try: host.pinned = pinned_builds()
        except ValueError as problem: host.pins_problem = str(problem)
        host.remote_runtimes_by = {mac: runtimes_there(mac) for mac in host.offload_hosts}
        host.remote_runtimes = host.remote_runtimes_by.get(host.offload_host) if host.offload_hosts \
            else runtimes_there(host.offload_host)
        return host


def items(host, usage, sizes, wanted):
    """The plugin's items of the categories in wanted."""
    found = []
    if "simulator" in wanted: found += simulators(host, usage, sizes)
    if "runtime" in wanted: found += runtimes(host)
    if "derived-data" in wanted: found += derived_data(host, usage, sizes)
    if "device-support" in wanted: found += device_support(host, usage, sizes)
    if "swiftpm-artifacts" in wanted: found += swiftpm_artifacts(host, usage, sizes)
    if "swiftpm-cache" in wanted: found += swiftpm_cache(host, usage, sizes)
    if "app-builds" in wanted: found += app_builds(host, usage, sizes)
    if "python-bytecode" in wanted: found += python_bytecode(host, usage, sizes)
    return found


def prime(host):
    """The folders that hold many small items, each worth one du pass."""
    return [(host.home / "Library/Developer/Xcode/DerivedData", 1), (host.device_directory, 1),
            (host.home / "Library/Caches/org.swift.swiftpm", 2),
            *((folder, 1) for folder in sorted((host.home / DEVICE_SUPPORT).glob("*DeviceSupport")))]


def pins():
    """What an older core's remote reads of pinned_builds, looked up when it asks."""
    return pinned_builds()


def register():
    """Add these items to `qk disk`."""
    from queuekeeper import remote  # remote imports the core's disk
    disk.extend(CATEGORIES, items, prime, Host, scoped=("derived-data", "swiftpm-artifacts"))
    # An older core lists and deletes the runtime images itself (simulators.runtimes.older_core), and asks for the pins.
    kept = getattr(remote, "PINNED_BUILDS", None)
    if kept is not None and pins not in kept: kept.append(pins)
