"""Give this Mac and another Mac of the farm the same simulator runtimes of the Xcode at this Mac's developer
directory, for `qk remote setup --runtimes` (command_options.Runtimes). `qk doctor` (doctor.fix_hosts) only deletes
what nothing uses, and names what is missing.

The plan and its order are the Apple platform's: which runtime each Mac lacks, whether it is deleted where nothing
uses it or downloaded from Apple by its build, and how much free space a download must leave. No runtime is copied
between the Macs (the owner's decision, 2026-12-28, vocaro/queuekeeper#661): Apple's own tool installs each one. This
plugin runs the download (download_runtime) and uses its own standalone host program (runtime_host.py) for Xcode
runtime inventory and image operations, which core queuekeeper.remote sends over SSH (ask). It also holds the lock
that keeps a second change from starting (runtime_lock) and the builds to keep (runtime_pins).

An older core, from before that program (older_core), answers the inventory itself and lists and deletes the images,
and this module then asks it to."""
import fcntl
import os
from pathlib import Path
import re
import shlex
import subprocess

from queuekeeper import detached, offload_host, plugins, processes, remote
from queuekeeper.config import qk_said
from . import runtime_host

# How messages name this Mac beside another Mac.
HERE = remote.HERE
# The folder of the lock that a change takes (runtime_lock), relative to this Mac's home.
LOCK_FOLDER = "Library/Application Support/queuekeeper/runtimes"
# Free bytes a runtime's download must leave on the volume that receives it: room for a second copy of the image
# while it is installed, and for the 8-14 GB building worktrees of the sessions that share the volume.
RUNTIME_MARGIN = 40 << 30
# The bytes a download is taken to need when no image says: more than the largest runtime image on
# any Mac, iOS 26.5's 8.5 GB (October 2026).
RUNTIME_ESTIMATE = 10 << 30
# Seconds one download may take on another Mac: 10 GB at 1 MB/s takes about three hours.
DOWNLOAD_LIMIT = 4 * 60 * 60
# The platforms whose runtimes `xcodebuild -downloadPlatform` downloads (Xcode 27.2's help).
DOWNLOADABLE = {"iOS", "watchOS", "tvOS", "visionOS"}
# A runtime as selected_toolchain names it: NAME (BUILD).
RUNTIME = re.compile(r"^(.*) \(([^()]+)\)$")


# The host program another Mac runs for toolchains, runtime_images and delete_runtime.
PROGRAM = Path(runtime_host.__file__)


def runtime_pins():
    """The runtime builds that a plugin pins or this Mac's settings keep, each with why (disk.pinned_builds), which a
    host program cannot read on another Mac, since it imports nothing but itself there. That Mac adds those its own
    settings keep. Raises ValueError when this Mac's settings cannot be read."""
    from .. import disk  # which imports this module
    return disk.pinned_builds()


def runtime_lock():
    """An flock that keeps a second change of the runtimes from starting on this Mac while one runs, or None."""
    directory = Path.home() / LOCK_FOLDER
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def older_core():
    """Whether the core predates this plugin's host program, and answers for the images itself
    (remote.runtime_images; offload_host.delete_runtime)."""
    return hasattr(remote, "runtime_images")


def toolchains(host, developer):
    """The Xcode at developer and its available runtimes on each Mac in the plan."""
    if older_core(): return remote.toolchains(host, developer)
    return {HERE: runtime_host.selected_toolchain(developer),
            host: remote.ask(host, {"toolchain": developer}, program=PROGRAM)}


def runtime_images(host, side, developer):
    """A Mac's runtime images and its free space (runtime_host.stored) on side. Each side
    is given the builds the toolkit pins (runtime_pins), which keep their users there though superseded."""
    if older_core(): return remote.runtime_images(host, side, developer)
    if side == HERE: return runtime_host.stored(developer, runtime_pins())
    return remote.ask(host, {"images": developer, "pinned": runtime_pins()}, program=PROGRAM)


def delete_runtime(host, side, developer, build):
    """Delete build's runtime image on side as runtime_host.delete_runtime does, given the builds the toolkit pins.
    Return None once it is deleted, else why not."""
    pins = runtime_pins()
    if side == HERE:
        return (offload_host if older_core() else runtime_host).delete_runtime(developer, build, pins)
    return remote.ask(host, {"deleteRuntime": {"developer": developer, "build": build, "pinned": pins}},
                      **({} if older_core() else {"program": PROGRAM})).get("problem")


def gib(size):
    return f"{size / (1 << 30):.1f} GiB"


def runtime_differences(here, there, host):
    """What only this Mac's and only host's list of runtimes names, as `qk doctor` says it."""
    only = lambda side, other: [runtime for runtime in side if runtime not in other]
    return [f"only {name} has {', '.join(runtimes)}" for name, runtimes in
            [(HERE, only(here, there)), (host, only(there, here))] if runtimes]


def runtime_plan(found, stores, host):
    """A step for each runtime that only one Mac lists: the runtime, its build, the Mac that has it
    (source), the one that lacks it (target), and how the two come to match: a delete from the source
    when no simulator but Xcode's defaults uses it there and nothing keeps it, so a runtime nobody uses costs no Mac
    its space (none uses a build its identifier no longer resolves to, runtime_host.images), else a
    download from Apple there by its build, else None, with why."""
    plan = []
    for source, target in ((HERE, host), (host, HERE)):
        for runtime in sorted(set(found[source]["runtimes"]) - set(found[target]["runtimes"])):
            matched = RUNTIME.match(runtime)
            name, build = matched.groups() if matched else (runtime, None)
            step = {"runtime": runtime, "build": build, "source": source, "target": target}
            held = [image for image in stores[target]["images"] if image["build"] == build]
            images = [image for image in stores[source]["images"] if image["build"] == build]
            platform = (name.split() or [""])[0]
            step["kept"] = next((image["kept"] for image in images if image.get("kept")), None)
            if build is None:
                step.update(how=None, why="its name gives no build")
            elif len(images) == 1 and images[0].get("users") == [] and not step["kept"]:
                step.update(how="delete", size=images[0]["sizeBytes"], supersededBy=images[0].get("supersededBy"))
            elif held:
                step.update(how=None, why=f"{target} holds its image ({held[0]['state']}), which the Xcode there does "
                            "not list as available; see `xcrun simctl runtime list` there")
            elif platform in DOWNLOADABLE:
                image = images[0] if images else {}
                known = isinstance(image.get("sizeBytes"), int)
                step.update(how="download", platform=platform,
                            size=image["sizeBytes"] if known else RUNTIME_ESTIMATE,
                            architectures=image.get("architectures") or [])
                step["command"] = download_command(step)
            else:
                step.update(how=None, why=f"xcodebuild downloads no {platform} runtime")
            plan.append(step)
    return plan


def download_command(step):
    """xcodebuild's download of step's runtime by its build, for the architectures of its image."""
    architectures = set(step["architectures"])
    variant = ["-architectureVariant", "arm64"] if architectures == {"arm64"} else \
        ["-architectureVariant", "universal"] if {"arm64", "x86_64"} <= architectures else []
    return ["xcodebuild", "-downloadPlatform", step["platform"], "-buildVersion", step["build"], *variant]


def download_runtime(host, step, developer):
    """Run the plan's xcodebuild download on the target and report its progress and exit status. On another Mac it
    runs apart from the connection, so that this Mac's sleep cannot cut it off (detached.run)."""
    arguments = ["xcrun", *step["command"]]
    show = lambda line: print(f"runtimes: {step['target']}: {line.rstrip()}", flush=True)
    if step["target"] != HERE:
        try:
            return detached.run(host, ["/usr/bin/env", f"DEVELOPER_DIR={developer}", *arguments], limit=DOWNLOAD_LIMIT,
                                lock="runtimes", show=show)[0]
        except remote.Lost as error:
            raise remote.Misconfigured(f"the download of {step['runtime']} was lost: {error}",
                                       "run `qk remote setup --runtimes` again") from None
    with subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", env={**os.environ, "DEVELOPER_DIR": developer}) as running:
        for line in running.stdout:
            show(line)
            if processes.requested() is not None: running.terminate()
    if processes.requested() is not None:
        raise processes.Interrupted(processes.requested(), f"while downloading {step['runtime']}")
    return running.returncode


def match_runtimes(host, check, missing=None):
    """Bring this Mac and host to the union of the simulator runtimes that the Xcode at this Mac's
    developer directory lists, as `qk doctor` compares them, and return 0 once both list the same.

    A runtime only one Mac lists that no simulator but Xcode's defaults uses there is deleted from
    that Mac (the owner's decision, 2026-11-03), unless a plugin's pin or either Mac's own settings keep it
    (vocaro/queuekeeper#729). While either Mac's settings cannot be read, nothing changes. Any other is downloaded with xcodebuild, by its build, on
    the Mac that lacks it; one Apple no longer offers stays on one Mac, and is named. A
    download that would leave less than RUNTIME_MARGIN free where it lands is refused before it
    starts. Then each Mac's runtimes are listed again, and what still differs is named. With
    check, say what it would do and change nothing. With missing, a list, download nothing: add to it a
    line for each runtime a Mac lacks, with its size and the command that brings it, as `qk doctor` does."""
    if plugins.LEFT_OUT and not check:
        print(f"runtimes: {', '.join(plugins.LEFT_OUT)}, which may pin a runtime, is not approved to load, so nothing "
              "changes: run `qk plugins allow` in the project if you trust it, then this again", flush=True)
        return 1
    try: runtime_pins()
    except ValueError as problem:
        print(f"runtimes: nothing changes, since which runtimes this Mac keeps is unknown: {problem}", flush=True)
        return 1
    developer = remote.developer_directory()
    if developer is None:
        print("runtimes: this Mac has no Xcode selected, so there are no runtimes to compare", flush=True)
        return 1
    lock = None
    if not check:
        lock = runtime_lock()
        if lock is None:
            print("runtimes: another `qk remote setup --runtimes` is running on this Mac; run it again once that "
                  "one ends", flush=True)
            return 1
    try:
        with processes.forwarding_signals():
            return bring_runtimes(host, developer, check, missing)
    except remote.Unavailable as problem:
        print(f"runtimes: {problem}", flush=True)
        return 1
    finally:
        if lock is not None: os.close(lock)


def bring_runtimes(host, developer, check, missing=None):
    """match_runtimes' work, once this Mac holds the lock that a change takes."""
    found = toolchains(host, developer)
    version = lambda text: ", ".join((text or "no Xcode").splitlines())
    if not found[HERE]["xcode"]:
        print(f"runtimes: the Xcode at {developer} does not run on this Mac", flush=True)
        return 1
    if found[HERE]["xcode"] != found[host].get("xcode"):
        there = version(found[host]["xcode"]) if found[host].get("xcode") else "missing"
        print(f"runtimes: the Xcode at {developer} is {version(found[HERE]['xcode'])} on this Mac and {there} on "
              f"{host}; install this Mac's Xcode at that path there first", flush=True)
        return 1
    xcode = f"{version(found[HERE]['xcode'])} at {developer}"
    stores = {side: runtime_images(host, side, developer) for side in (HERE, host)}
    for side in (HERE, host):
        if stores[side].get("problem"):
            print(f"runtimes: nothing changes, since which runtimes {side} keeps is unknown: {stores[side]['problem']}",
                  flush=True)
            return 1
        if found[side].get("runtimes") is None or stores[side]["images"] is None:
            print(f"runtimes: simctl did not list the runtimes on {side}", flush=True)
            return 1
    plan = runtime_plan(found, stores, host)
    if not plan:
        runtimes = found[HERE]["runtimes"]
        print(f"runtimes: this Mac and {host} list the same {len(runtimes)} runtimes of {xcode}: "
              f"{', '.join(runtimes) or 'none'}", flush=True)
        return 0
    planned = {HERE: 0, host: 0}
    for step in plan:
        runtime, source, target = step["runtime"], step["source"], step["target"]
        if processes.requested() is not None:
            raise processes.Interrupted(processes.requested(), f"before {runtime} came to {target}")
        if step["kept"]: print(f"runtimes: {runtime}: kept on {source}: {step['kept']}", flush=True)
        if step["how"] is None:
            print(f"runtimes: {runtime}: cannot come to {target}: {step['why']}", flush=True)
            continue
        if step["how"] == "delete":
            heading = f"runtimes: {runtime}, {gib(step['size']) if isinstance(step['size'], int) else 'unknown size'}:"
            unused = "no simulator but Xcode's defaults uses it" + (
                f": its identifier's simulators run {step['supersededBy']}" if step.get("supersededBy") else "")
            if check:
                print(f"{heading} would be deleted from {source}, where {unused}", flush=True)
                continue
            print(f"{heading} deleting from {source}, where {unused}", flush=True)
            failure = delete_runtime(host, source, developer, step["build"])
            print(f"runtimes: {runtime}: deleted from {source}" if failure is None else
                  f"runtimes: {runtime}: not deleted from {source}: {failure}", flush=True)
            continue
        size = step["size"]
        if missing is not None:
            missing.append(f"{runtime}, {gib(size)}, is missing on {target}; to bring it there, run "
                           f"`{qk_said('remote setup --runtimes')}`")
            print(f"runtimes: {missing[-1]}", flush=True)
            continue
        if check:
            free = stores[target]["free"] - planned[target]
            planned[target] += size
        else:
            # Measured again before each download, which those before it have used space for.
            fresh = runtime_images(host, target, developer)
            if any(image["build"] == step["build"] for image in fresh["images"] or []):
                print(f"runtimes: {runtime}: {target} holds it now", flush=True)
                continue
            free = fresh["free"]
        heading = f"runtimes: {runtime}, {gib(size)}:"
        if free - size < RUNTIME_MARGIN:
            print(f"{heading} {'would be refused' if check else 'refused'} on {target}: {gib(free)} is free there, "
                  f"and {gib(size)} more would leave less than the {gib(RUNTIME_MARGIN)} it must keep free; free space "
                  "there, then run it again", flush=True)
            continue
        command = shlex.join(download_command(step))
        if check:
            print(f"{heading} would be downloaded on {target}, which has {gib(free)} free, with `{command}`", flush=True)
            continue
        print(f"{heading} downloading on {target} with `{command}`", flush=True)
        status = download_runtime(host, step, developer)
        print(f"runtimes: {runtime}: downloaded on {target}" if status == 0 else
              f"runtimes: {runtime}: xcodebuild exited {status} on {target}. If Apple no longer offers this build, "
              f"move what uses it on {source} to a runtime both Macs have; `qk doctor` then deletes it there", flush=True)
    if check:
        print(f"runtimes: {len(plan)} runtime(s) differ; `qk remote setup --runtimes` evens them out",
              flush=True)
        return 1
    # What the Macs list now decides the outcome, not what each step reported.
    found = toolchains(host, developer)
    for side in (HERE, host):
        if found[side].get("runtimes") is None:
            print(f"runtimes: simctl did not list the runtimes again on {side}", flush=True)
            return 1
    here, there = found[HERE]["runtimes"], found[host]["runtimes"]
    if here == there:
        print(f"runtimes: this Mac and {host} list the same {len(here)} runtimes of {xcode}: {', '.join(here)}",
              flush=True)
        return 0
    print(f"runtimes: the runtimes of {xcode} still differ: {'; '.join(runtime_differences(here, there, host))}",
          flush=True)
    return 1
