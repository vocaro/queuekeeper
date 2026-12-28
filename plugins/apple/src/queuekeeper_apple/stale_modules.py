"""A build that fails on a module cache older than a dependency's header builds once more without it.

A build folder reused across a dependency change can keep an explicit module built from the old header:
the build fails with "has been modified since the module file", then with errors for whatever the new
header added (historical issue 85, #267). qk run puts SHIMS first on every lane's PATH, so that a
lane's own `xcodebuild` or `swift`, however its script calls it by name and wherever it sends the
output, runs through main: a failed run whose output has that message removes the module-cache folder
the message names, inside the checkout the lane runs in, and runs once more. It never runs a third time.
A failed run that could not spawn a tool from a Metal Toolchain mount macOS has since replaced is handled
the same way, by stale_toolchain (vocaro/queuekeeper#281). One that says the Metal Toolchain is missing is not run
again: missing_toolchain records it as the Mac's fault (vocaro/queuekeeper#682).

While a build tool runs, its wrapper has loaded all it runs then, so the Queuekeeper checkout it was started from may
move under it. Run from a main checkout, such as the shared one other projects' lanes reach it through, it registers
for that time as a process the checkout's follow of origin/main passes over (pinned, queuekeeper.restartable), so
that those builds no longer keep the shared checkout behind (vocaro/queuekeeper#159).

Standard library only: it starts with every build a lane runs.
"""

import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

from . import missing_toolchain, stale_packages, stale_toolchain
from .shims import ROOT_VARIABLE, SHIMS, environment  # noqa: F401 -- environment is read here too

STALE_MODULE = "has been modified since the module file"
# The module file clang names; its folder is a cache, rebuilt from sources when missing.
MODULE_FILE = re.compile(r"has been modified since the module file '([^']+)' was built")
CACHES = ("SwiftExplicitPrecompiledModules", "ModuleCache.noindex", "ModuleCache")
TOOLS = ("xcodebuild", "swift")
RESULTS_VARIABLE = "QUEUEKEEPER_RESULTS_DIR"
RECORD = "stale-modules.log"
# What a wrapped run says when it rebuilds, which qk apple simulator-tests reads as handled already.
NOTICE = "queuekeeper: STALE MODULES"
MARKER = b"queuekeeper_apple import stale_modules"
# The words of the output lines a failed run is judged by: a stale module's, a failed spawn's and a missing toolchain's.
WATCHED = (STALE_MODULE.encode(), stale_toolchain.SPAWN.encode(), missing_toolchain.WORDS.encode())
# Where a checkout records the processes its follow of origin/main passes over, under its Git directory, in the form
# queuekeeper.restartable reads (FOLDER, passed): {"pid", "started" as `ps -o lstart=` says, "what"}.
PINS = "queuekeeper-restartable"
PINNED = "a lane's {tool} through the Apple plugin's wrapper, which loads nothing more while it runs"


def shim(path):
    try:
        with open(path, "rb") as file: return MARKER in file.read(2048)
    except OSError:
        return False


def real(tool, path=None):
    """The first tool on PATH that is not one of these wrappers, a copy in another toolkit's SHIMS too."""
    for entry in (os.environ.get("PATH", os.defpath) if path is None else path).split(os.pathsep):
        candidate = Path(entry or ".") / tool
        if candidate.is_file() and os.access(candidate, os.X_OK) and not shim(candidate): return str(candidate)
    return None


def folders(text, root, cwd="."):
    """The module-cache folders the stale-module errors in text name, each inside root and not root itself."""
    root = Path(root).resolve()
    found = []
    for named in dict.fromkeys(MODULE_FILE.findall(text)):
        module = (Path(cwd) / named).resolve()
        cache = next((parent for parent in module.parents if parent.name in CACHES), None)
        if cache is None or cache == root or root not in cache.parents: continue
        if cache not in found: found.append(cache)
    return found


def pins():
    """Where the checkout holding this wrapper records pinned processes (PINS), or None unless it is a main checkout:
    a linked worktree's wrapper, or an installed copy's, never holds the shared checkout back."""
    root = Path(__file__).resolve().parents[4]
    variables = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--show-toplevel",
                               "--git-dir", "--git-common-dir"], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL, env={**variables, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    found = done.stdout.splitlines()
    if done.returncode or len(found) != 3: return None
    top, own, common = found
    if Path(top).resolve() != root or Path(own).resolve() != Path(common).resolve(): return None
    return Path(common) / PINS


def started(pid):
    """When the process pid started, as queuekeeper.restartable.started reads it, or None."""
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


@contextlib.contextmanager
def pinned(tool, folder):
    """Record this process in folder, from pins(), while the block runs tool, and remove the record after."""
    pid, path = os.getpid(), None
    began = started(pid) if folder is not None else None
    if began:
        try:
            folder.mkdir(exist_ok=True)
            # Written whole under another name first: the follow removes a record it cannot read.
            draft, path = folder / f".{pid}.draft", folder / f"{pid}.json"
            draft.write_text(json.dumps({"pid": pid, "started": began, "what": PINNED.format(tool=tool)}) + "\n")
            os.replace(draft, path)
        except OSError:
            path = None
    try:
        yield
    finally:
        if path is not None:
            with contextlib.suppress(OSError): path.unlink()


def attempt(command):
    """Run command with its output passed through as it comes, and return its status, 128 + N for signal N, and
    the lines of its output that have one of WATCHED. Once a test has started, a line that says the Metal Toolchain is
    missing is a test's, and is left out (missing_toolchain)."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # The tool shares this process group, so a stop sent to the group reaches it once, by itself. SIGTERM and
    # SIGHUP sent to this process alone are passed on, a second one being harmless; SIGINT is not, since a build
    # tool may take a second interrupt as a hurried cancel, and this waits for the tool to end in either case.
    forwarded = {number: signal.signal(number, lambda received, _frame: process.send_signal(received))
                 for number in (signal.SIGTERM, signal.SIGHUP)}
    forwarded[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)
    errors, lock, tested = [], threading.Lock(), threading.Event()

    def copy(stream, descriptor):
        tail, open_ = b"", True
        for chunk in iter(lambda: os.read(stream.fileno(), 65536), b""):
            if open_:
                try:
                    view = memoryview(chunk)
                    while view: view = view[os.write(descriptor, view):]
                except BrokenPipeError:
                    open_ = False
            lines = (tail + chunk).split(b"\n")
            tail = lines.pop()
            if not tested.is_set() and any(map(missing_toolchain.STARTED.match, lines)): tested.set()
            matched = [line.decode(errors="replace") for line in lines if watched(line)]
            if matched:
                with lock: errors.extend(matched)
        if watched(tail):
            with lock: errors.append(tail.decode(errors="replace"))

    readers = [threading.Thread(target=copy, args=(process.stdout, 1)),
               threading.Thread(target=copy, args=(process.stderr, 2))]
    for reader in readers: reader.start()
    try:
        status = process.wait()
        for reader in readers: reader.join()
    finally:
        for number, handler in forwarded.items(): signal.signal(number, handler)
    if tested.is_set(): errors = [line for line in errors if missing_toolchain.WORDS not in line]
    return (128 - status if status < 0 else status), "\n".join(errors)


def watched(line):
    return any(words in line for words in WATCHED)


def say(line):
    try:
        os.write(2, (line + "\n").encode())
    except OSError:
        pass


def record(tool, removed, status, name=RECORD):
    results = os.environ.get(RESULTS_VARIABLE)
    if not results: return
    try:
        Path(results).mkdir(parents=True, exist_ok=True)
        with (Path(results) / name).open("a") as file:
            file.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {tool}: removed "
                       f"{', '.join(map(str, removed))}; the rebuild ended with status {status}\n")
    except OSError:
        pass


def main(tool, arguments):
    found = real(tool)
    if found is None:
        say(f"queuekeeper: no {tool} on PATH besides queuekeeper's wrapper in {SHIMS}")
        return 127
    command = [found, *arguments]
    root = os.environ.get(ROOT_VARIABLE)
    if preserved := stale_packages.refresh_moved_build(tool, arguments, root):
        say(f"{stale_packages.REFRESH}: preserved {preserved}; rebuilding at the configured path (#201)")
    kept = pins()
    with pinned(tool, kept): status, errors = attempt(command)
    if status == 0: return status
    if root and 0 < status < 128 and (warning := stale_packages.warning(tool, arguments, root)): say(warning)
    if not errors: return status
    gone = stale_toolchain.mounts(errors)
    if gone: return toolchain(tool, command, gone, root, status)
    if missing(tool, status, errors): return status
    if STALE_MODULE not in errors or not root: return status
    removed = folders(errors, root, os.getcwd())
    if not removed:
        say(f"{NOTICE}: {tool} failed with \"{STALE_MODULE}\", and the module file it names is in no module cache "
            f"inside {root}, so nothing was removed and it is not run again")
        return status
    for folder in removed: shutil.rmtree(folder, ignore_errors=True)
    say(f"{NOTICE}: {tool} failed with \"{STALE_MODULE}\"; removed {', '.join(map(str, removed))}; running it once "
        "more")
    with pinned(tool, kept): status, again = attempt(command)
    say(f"{NOTICE}: the rerun of {tool} ended with status {status}" +
        (", the same error again, so it is not run a third time" if status != 0 and STALE_MODULE in again else ""))
    record(tool, removed, status)
    missing(tool, status, again)
    return status


def missing(tool, status, errors):
    """Whether tool's build, which ended with status and errors, failed because its Mac reports the Metal Toolchain
    missing, after recording that as the Mac's fault (missing_toolchain.record_fault)."""
    said = missing_toolchain.error(errors) if status else None
    if said is None: return False
    words = missing_toolchain.fault(tool, said)
    say(f"{missing_toolchain.NOTICE}: {words}")
    missing_toolchain.record_fault(words)
    return True


def toolchain(tool, command, gone, root, status):
    """The status of tool's build, command, which failed with status for want of a tool in the Metal Toolchain mounts
    gone: once more after removing the build plans inside root that name them, or as it is when none does. A build
    that ends failed so is recorded as the Mac's fault (stale_toolchain.record_fault)."""
    removed = stale_toolchain.plans(root, gone) if root else []
    if not removed:
        words = stale_toolchain.fault(tool, gone, root)
        say(f"{stale_toolchain.NOTICE}: {words}")
        stale_toolchain.record_fault(words)
        return status
    for plan in removed: shutil.rmtree(plan, ignore_errors=True)
    say(f"{stale_toolchain.NOTICE}: {tool} could not start a tool from the Metal Toolchain mount {', '.join(gone)}, "
        f"which is gone from this Mac; removed the build plans that name it, {', '.join(map(str, removed))}; running "
        f"it once more ({stale_toolchain.ISSUE})")
    with pinned(tool, pins()): status, again = attempt(command)
    still = status != 0 and stale_toolchain.mounts(again)
    say(f"{stale_toolchain.NOTICE}: the rerun of {tool} ended with status {status}" +
        (", the same error again, so it is not run a third time" if still else ""))
    record(tool, removed, status, stale_toolchain.RECORD)
    if still:
        words = stale_toolchain.fault(tool, still, root, removed)
        say(f"{stale_toolchain.NOTICE}: {words}")
        stale_toolchain.record_fault(words)
    else:
        missing(tool, status, again)
    return status
