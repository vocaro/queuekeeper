"""The Apple plugin's runtime inventory and image operations, run on this Mac and sent over SSH to another Mac
for `qk remote setup --runtimes` and `qk doctor` (simulators.runtimes) and `qk disk` (disk.runtimes_there).

Like core queuekeeper/offload_host.py, it imports nothing but the standard library, because it runs before the
toolkit or this plugin is checked out there, and Python 3.9, a Mac's system Python, runs it. Core remote.ask sends
it whole, with a request as its one argument (remote.ask's program): `{"toolchain": DEVELOPER_DIR}` reads that
Xcode's version and available runtimes. `{"inventory": DEVELOPER_DIR}` reads this Mac's default Xcode, with
the selected Xcode's runtimes, for `qk doctor` (inventory). `{"images": DEVELOPER_DIR, ...}` lists the Mac's runtime images
with its free space (stored), and `{"deleteRuntime": ...}` deletes one that
no simulator but Xcode's defaults uses (delete_runtime). It prints its answer as one line of JSON.

Since the sending Mac sends this file with each request, the other Mac's own toolkit and plugin revisions do not
matter to it. A core from before this file existed answered these requests itself, in offload_host.py."""
from datetime import datetime
import glob
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import subprocess
import sys

# The platform a runtime image names when simctl gives no runtime bundle to name it by.
PLATFORMS = {"com.apple.platform.iphonesimulator": "iOS", "com.apple.platform.appletvsimulator": "tvOS",
             "com.apple.platform.watchsimulator": "watchOS", "com.apple.platform.xrsimulator": "visionOS"}
# The device record, relative to the home, as devices.py finds it, which QUEUEKEEPER_DEVICE_RECORD overrides for
# a test's (core offload_host.DEVICE_RECORD).
DEVICE_RECORD = "Library/Application Support/queuekeeper/device-handoff.json"
# Device records older toolkits left, which devices.LEGACY names and disk still reads.
LEGACY_RECORDS = "/private/tmp/*device-handoff*.json"


def output(command, environment=None, *, timeout=60):
    try:
        result = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def selected_toolchain(developer_dir):
    """The selected Xcode's version and the available runtimes it lists, for the runtime plan."""
    if not developer_dir or not Path(developer_dir).is_dir():
        return {"xcode": None, "runtimes": None}
    environment = {**os.environ, "DEVELOPER_DIR": developer_dir}
    version = output(["xcrun", "xcodebuild", "-version"], environment)
    runtimes = None
    if version:
        listed = output(["xcrun", "simctl", "list", "runtimes", "-j"], environment)
        try:
            runtimes = sorted(f"{runtime['name']} ({runtime['buildversion']})"
                              for runtime in json.loads(listed)["runtimes"] if runtime.get("isAvailable"))
        except (TypeError, ValueError, KeyError, AttributeError):
            pass
    return {"xcode": version, "runtimes": runtimes}


def xcode_version(developer_dir):
    """`xcodebuild -version` of the Xcode at developer_dir, or None."""
    return output(["xcrun", "xcodebuild", "-version"], {**os.environ, "DEVELOPER_DIR": developer_dir})


def inventory(developer_dir, selected_xcode):
    """The selected Xcode, the default Xcode and the available runtimes of the selected Xcode, which `qk doctor`
    compares between Macs."""
    default = output(["xcode-select", "-p"])
    runtimes = None
    if selected_xcode:
        listed = output(["xcrun", "simctl", "list", "runtimes", "-j"], {**os.environ, "DEVELOPER_DIR": developer_dir})
        try:
            runtimes = sorted(f"{runtime['name']} ({runtime['buildversion']})"
                              for runtime in json.loads(listed)["runtimes"] if runtime.get("isAvailable"))
        except (TypeError, ValueError, KeyError, AttributeError):
            pass
    return {"xcode": selected_xcode, "defaultDeveloperDir": default,
            "defaultXcode": xcode_version(default) if default else None, "runtimes": runtimes}


def record_path():
    return Path(os.environ.get("QUEUEKEEPER_DEVICE_RECORD") or Path(pwd.getpwuid(os.getuid()).pw_dir) / DEVICE_RECORD)


def xcode_defaults():
    """The UDIDs CoreSimulator's device set names as Xcode's default device for each runtime, as
    simulators.pool.default_devices reads them; this module imports nothing from the toolkit."""
    try:
        with open(Path.home() / "Library/Developer/CoreSimulator/Devices/device_set.plist", "rb") as handle:
            defaults = plistlib.load(handle).get("DefaultDevices", {})
    except (OSError, plistlib.InvalidFileException, ValueError, AttributeError):
        return frozenset()
    return frozenset(udid.upper() for types in defaults.values() if isinstance(types, dict)
                     for udid in types.values() if isinstance(udid, str))


def runtime_users(developer_dir):
    """The names of the simulators on each runtime identifier, but Xcode's defaults, which Xcode makes
    again: what deleting a runtime would take from someone. None when simctl lists no devices."""
    listed = output(["xcrun", "simctl", "list", "devices", "-j"], {**os.environ, "DEVELOPER_DIR": developer_dir})
    try:
        found = json.loads(listed)["devices"]
        defaults = xcode_defaults()
        return {runtime: sorted(device["name"] for device in devices if str(device["udid"]).upper() not in defaults)
                for runtime, devices in found.items()}
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def running_simulators(developer_dir):
    """Each simulator that is not shut down, as NAME, STATE, Xcode's defaults among them; None when simctl
    lists no devices. Deleting a runtime, even one no device uses, can crash the launch host CoreSimulator
    serves every simulator from, which ends the tests in all of them (vocaro/queuekeeper#154)."""
    listed = output(["xcrun", "simctl", "list", "devices", "-j"], {**os.environ, "DEVELOPER_DIR": developer_dir})
    try:
        return sorted(f"{device['name']}, {device.get('state')}" for devices in json.loads(listed)["devices"].values()
                      for device in devices if device.get("state") != "Shutdown")
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def used_at(stamp):
    """The time an ISO 8601 stamp such as simctl's lastUsedAt names, or None. Python 3.9's fromisoformat
    reads neither a Z nor a fraction of other than 3 or 6 digits, so both are rewritten first."""
    matched = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", str(stamp or ""))
    if not matched: return None
    whole, fraction, zone = matched.groups()
    zone = "+00:00" if zone in (None, "Z") else zone if ":" in zone else f"{zone[:3]}:{zone[3:]}"
    try: return datetime.fromisoformat(f"{whole}.{(fraction or '0')[:6].ljust(6, '0')}{zone}").timestamp()
    except ValueError: return None


def chosen_builds(records, matches):
    """For each runtime identifier with several images in records (`simctl runtime list -j`), the build
    CoreSimulator resolves its devices to: the build `simctl runtime match list -j` (matches) chooses
    for an installed SDK, else the build whose image CoreSimulator last used. An identifier whose choice
    neither shows is left out. disk.chosen_builds applies the same rule on this Mac; this module imports
    nothing from the toolkit, since it runs on another Mac's own Python."""
    groups = {}
    for record in records:
        if isinstance(record, dict): groups.setdefault(record.get("runtimeIdentifier", ""), []).append(record)
    sdks = {match["chosenRuntimeBuild"] for match in (matches or {}).values()
            if isinstance(match, dict) and match.get("chosenRuntimeBuild")}
    chosen = {}
    for identifier, group in groups.items():
        builds = {record.get("build") for record in group}
        if len(group) < 2 or None in builds or len(builds) < len(group): continue
        matched = [record["build"] for record in group if record["build"] in sdks]
        if len(matched) == 1:
            chosen[identifier] = matched[0]
            continue
        if matched: continue
        stamps = sorted(((used_at(record.get("lastUsedAt")), record["build"]) for record in group
                         if used_at(record.get("lastUsedAt")) is not None), reverse=True)
        if stamps and (len(stamps) == 1 or stamps[0][0] != stamps[1][0]): chosen[identifier] = stamps[0][1]
    return chosen


def recorded_builds():
    """Every build word this Mac's device records hold but under installedBuilds, the census of builds
    installed when a template was warmed, as disk.recorded_builds reads them; None when a record exists
    but cannot be read. A record that is not JSON is taken whole, word by word."""
    paths = list(dict.fromkeys([record_path(), Path(pwd.getpwuid(os.getuid()).pw_dir) / DEVICE_RECORD]))
    paths += sorted(Path(path) for path in glob.glob(LEGACY_RECORDS))
    # A trial reads its own record alone (trial.py, which this file cannot import).
    if os.environ.get("QUEUEKEEPER_TRIAL", "").strip(): paths = [record_path()]
    found = set()
    for path in paths:
        if not path.exists(): continue
        try: text = path.read_text(errors="replace")
        except OSError: return None
        try: stack = [json.loads(text)]
        except ValueError:
            found.update(re.findall(r"[A-Za-z0-9]+", text))
            continue
        while stack:
            value = stack.pop()
            if isinstance(value, dict): stack += [item for key, item in value.items() if key != "installedBuilds"]
            elif isinstance(value, list): stack += value
            elif isinstance(value, str): found.update(re.findall(r"[A-Za-z0-9]+", value))
    return found


def images(developer_dir, pinned=()):
    """The runtime disk images `simctl runtime list` reports, each with the runtime it holds named as
    toolchain names it, NAME (BUILD), and in users the simulators on its runtime
    identifier but Xcode's defaults (runtime_users), or None when those cannot be listed. None when
    simctl lists no images.

    A superseded build, one whose identifier CoreSimulator resolves to another build (chosen_builds), runs
    none of those simulators, so it has no users and supersededBy names that build.
    A pinned one keeps its identifier's users: a build in pinned, which the caller names because this
    module cannot read the toolkit (disk.pinned_builds), or one this Mac's device records name; and every
    superseded build keeps them while a record cannot be read."""
    environment = {**os.environ, "DEVELOPER_DIR": developer_dir}
    listed = output(["xcrun", "simctl", "runtime", "list", "-j"], environment)
    try:
        records = list(json.loads(listed).values())
    except (TypeError, ValueError, AttributeError):
        return None
    users = runtime_users(developer_dir)
    try: matches = json.loads(output(["xcrun", "simctl", "runtime", "match", "list", "-j"], environment))
    except (TypeError, ValueError): matches = None
    chosen = chosen_builds(records, matches if isinstance(matches, dict) else None)
    recorded = recorded_builds() if chosen else set()
    found = []
    for record in records:
        if not isinstance(record, dict) or not record.get("build"): continue
        bundle = Path(record.get("runtimeBundlePath") or "")
        name = bundle.stem if bundle.suffix == ".simruntime" else \
            f"{PLATFORMS.get(record.get('platformIdentifier'), record.get('platformIdentifier'))} {record.get('version')}"
        identifier, build = record.get("runtimeIdentifier"), record["build"]
        superseded = chosen.get(identifier) if chosen.get(identifier, build) != build else None
        kept = superseded and (build in pinned or recorded is None or build in recorded)
        found.append({"runtime": f"{name} ({build})", "name": name, "build": build,
                      "identifier": record.get("identifier"), "state": record.get("state"),
                      "sizeBytes": record.get("sizeBytes"), "architectures": record.get("supportedArchitectures") or [],
                      "supersededBy": superseded,
                      "users": None if users is None or not identifier else [] if superseded and not kept
                      else users.get(identifier, [])})
    return sorted(found, key=lambda image: image["runtime"])


def delete_runtime(developer_dir, build, pinned=()):
    """Delete the runtime image of build once simctl lists it, no simulator but Xcode's defaults uses it
    and no simulator on any runtime is running (running_simulators), all read again now: none uses a
    superseded build that nothing pins (images). Return None once it is deleted, else why it was not."""
    found = [image for image in images(developer_dir, pinned) or [] if image["build"] == build]
    if len(found) != 1: return f"simctl lists {len(found)} images of {build}"
    image = found[0]
    if image["users"] is None: return "simctl did not list the simulators that might use it"
    if image["users"]: return f"{', '.join(image['users'])} use{'s' if len(image['users']) == 1 else ''} it"
    running = running_simulators(developer_dir)
    if running is None: return "simctl did not list the simulators that might be running"
    if running:
        more = f" and {len(running) - 3} more" if len(running) > 3 else ""
        return (f"{len(running)} simulator{' is' if len(running) == 1 else 's are'} running "
                f"({'; '.join(running[:3])}{more}), and deleting any runtime can crash the launch host every "
                "simulator shares; run it again once none is running")
    try:
        done = subprocess.run(["xcrun", "simctl", "runtime", "delete", image["identifier"]], capture_output=True,
                              text=True, env={**os.environ, "DEVELOPER_DIR": developer_dir}, timeout=300)
    except (OSError, subprocess.SubprocessError) as error:
        return f"simctl runtime delete failed: {error}"
    if done.returncode: return f"simctl runtime delete exited {done.returncode}: {done.stderr.strip()}"
    return None


def stored(developer_dir, pinned=()):
    """This Mac's runtime images and the free bytes of the volume its home and CoreSimulator's images share."""
    return {"images": images(developer_dir, pinned), "free": shutil.disk_usage(Path.home()).free}


def answer(request):
    """The answer to one of the requests this file's docstring names."""
    if "toolchain" in request:
        return selected_toolchain(request["toolchain"])
    if "inventory" in request:
        developer = request["inventory"]
        return inventory(developer, developer and xcode_version(developer))
    if "deleteRuntime" in request:
        deleted = request["deleteRuntime"]
        return {"problem": delete_runtime(deleted["developer"], deleted["build"], deleted.get("pinned") or ())}
    return stored(request["images"], request.get("pinned") or ())


if __name__ == "__main__":
    print(json.dumps(answer(json.loads(sys.argv[1]))))
