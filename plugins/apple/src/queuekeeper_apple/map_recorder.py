"""The Apple plugin's recorder for the function map (queuekeeper.function_map, vocaro/queuekeeper#491): which functions
each unit of a `qk apple xctest` lane's tests enters, from LLVM's own profile of the unit's run. A unit is an XCTest class, a
Swift Testing suite, or a Swift Testing function outside any suite (by itself, as `Module.function()`).

`qk apple xctest --record-map DIR` builds the package's tests with profiling and runs each unit in a process of its own: an
XCTest class in `xcrun xctest`, a Swift Testing suite in a `swift test --filter` for its tests. Each writes its raw
profile (xctest_shards.profiled; a `swift test` names its with %p, as it starts other processes, and all are merged).
Here, once that run has passed, each unit's profile is merged (`llvm-profdata`) and read against the test bundle's
binary (`llvm-cov export`), which gives the functions with a nonzero count and the lines each spans. A unit is one
process, so no observer inside the tests is needed, and no change to the project.

Selection leaves out units by name (`--skip-class`, which takes a class, a suite or a function's name as
`Module.Name`), never names the ones to run: a unit the map has never seen, such as a new one, runs. A change to a file the build reads whole (runs_whole) runs the whole lane.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess

from queuekeeper import config, plugins

FOLDER = "function-map"          # in the run's results/: what `qk apple xctest --record-map` leaves
JOBS = 4                         # classes' profiles read at a time
TOOL_SECONDS = 600
# What profiles name that is not the project's own code.
IGNORED = r"/\.build/|/Applications/Xcode|/Library/Developer/|/usr/lib/swift"
# Files the build reads whole, by name, by suffix and by the folder (or folder suffix) they are in.
WHOLE_NAMES = {"Package.swift", "Package.resolved", "project.yml", "project.pbxproj"}
WHOLE_SUFFIXES = (".xcconfig", ".plist", ".entitlements", ".storyboard", ".xib", ".strings", ".stringsdict",
                  ".xcstrings", ".xcprivacy", ".intentdefinition", ".metal", ".xcmappingmodel", ".swiftpm",
                  ".xctestplan", ".xcscheme", ".xcsettings")
WHOLE_FOLDERS = (".xcodeproj", ".xcworkspace", ".xcassets", ".xcdatamodeld", ".xcdatamodel", ".lproj", ".bundle",
                 ".xcframework", ".swiftpm")
WHOLE_FOLDER_NAMES = {"Resources"}


def runs_whole(path):
    """Whether a change to path (relative to the checkout) can change the build or what a test reads, which no function
    range places: a package manifest, a project or workspace, build settings, resources, asset catalogs, storyboards."""
    parts = path.split("/")
    name = parts[-1]
    if name in WHOLE_NAMES or (name.startswith("Package@swift-") and name.endswith(".swift")): return True
    if name.endswith(WHOLE_SUFFIXES): return True
    return any(part.endswith(WHOLE_FOLDERS) or part in WHOLE_FOLDER_NAMES for part in parts[:-1])


def entered(exported, root):
    """The functions with a nonzero count in one `llvm-cov export` document: {(path relative to root, name, first line,
    last line)}. A function's lines are those of the regions of its own file that hold code; a function with none, or in
    a file outside root or in the build folder, is left out."""
    found = set()
    base = os.path.realpath(root)
    for datum in exported.get("data", ()):
        for function in datum.get("functions", ()):
            if not function.get("count") or not function.get("filenames"): continue
            own = [region for region in function.get("regions", ()) if len(region) >= 8 and region[5] == 0 and region[7] == 0]
            if not own: continue
            path = os.path.realpath(function["filenames"][0])
            if not path.startswith(base + os.sep) or "/.build/" in path: continue
            first, last = min(region[0] for region in own), max(region[2] for region in own)
            if first < 1 or last < first: continue
            found.add((path[len(base) + 1:], function["name"], first, last))
    return found


def tool(*arguments):
    done = subprocess.run(["xcrun", *arguments], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=TOOL_SECONDS)
    if done.returncode: raise ValueError(f"xcrun {' '.join(arguments[:2])} exited {done.returncode}: {done.stderr.strip()[-300:]}")
    return done.stdout


def toplevel(package):
    done = subprocess.run(["git", "-C", package, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else package


class AppleRecorder(plugins.Recorder):
    """The recorder of a lane that runs `qk apple xctest`."""
    def records(self, lane):
        command = lane.get("command") if isinstance(lane, dict) else None
        return config.queuekeeper_at(command, "apple", "xctest") is not None \
            and not any(word.partition("=")[0] == "--record-map" for word in command)

    def arguments(self, lane, results):
        return ["--record-map", str(Path(results) / FOLDER)]

    def read(self, lane, results):
        folder = Path(results) / FOLDER
        try: manifest = json.loads((folder / "manifest.json").read_text())
        except OSError: return None
        except ValueError as error: raise ValueError(f"the recording's manifest cannot be read: {error}") from None
        classes = manifest.get("classes") if isinstance(manifest, dict) else None
        if not isinstance(classes, dict) or not classes: return None
        roots = {}

        def one(item):
            name, entry = item
            # A profile named with %p is one of each process the unit's run started: all are merged.
            profiles = sorted(folder.glob(entry["profile"].replace("%p", "*"))) if "%p" in entry["profile"] \
                else [folder / entry["profile"]]
            profiles = [profile for profile in profiles if profile.is_file() and profile.stat().st_size > 0]
            # A unit whose process left no profile did not run anything the compiler instrumented, or could not write
            # one: it cannot be told apart from a unit that enters everything, so it always runs.
            if not profiles: return name, {"functions": [], "opaque": True}
            data = folder / f"{hashlib.sha1(name.encode()).hexdigest()}.profdata"
            tool("llvm-profdata", "merge", "-sparse", *map(str, profiles), "-o", str(data))
            try: exported = json.loads(tool("llvm-cov", "export", f"-instr-profile={data}",
                                            f"-ignore-filename-regex={IGNORED}", entry["binary"]))
            except json.JSONDecodeError as error: raise ValueError(f"{name}: llvm-cov wrote no JSON: {error}") from None
            finally: data.unlink(missing_ok=True)
            package = entry["package"]
            if package not in roots: roots[package] = toplevel(package)
            return name, {"functions": sorted(entered(exported, roots[package])), "opaque": False}

        with ThreadPoolExecutor(max_workers=JOBS) as pool:
            return dict(pool.map(one, classes.items()))

    def runs_whole(self, path):
        return runs_whole(path)

    def selection(self, lane, run, skip):
        return [word for name in skip for word in ("--skip-class", name)]


class SimulatorRecorder(plugins.Recorder):
    """Record an ordinary simulator matrix on its first device, using Xcode coverage."""
    def records(self, lane):
        command = lane.get("command") if isinstance(lane, dict) else None
        return config.queuekeeper_at(command, "apple", "simulator-tests") is not None and not any(
            word.partition("=")[0] in {"--record-map", "--skip-class", "--device-test-arg", "--shards", "--repeat",
                                        "--build-only", "--voiceover"}
            or word.startswith(("-only-testing", "-skip-testing")) for word in command)

    def arguments(self, lane, results):
        return ["--record-map", str(Path(results) / FOLDER)]

    def read(self, lane, results):
        from .simulators.recording import MANIFEST
        try:
            return json.loads((Path(results) / FOLDER / MANIFEST).read_text())
        except OSError:
            return None

    def runs_whole(self, path):
        return runs_whole(path)

    def selection(self, lane, run, skip):
        return [word for name in skip for word in ("--skip-class", name)]


def register():
    if not any(isinstance(each, AppleRecorder) for each in plugins.TEST_RECORDERS):
        plugins.TEST_RECORDERS.append(AppleRecorder())
    if not any(isinstance(each, SimulatorRecorder) for each in plugins.TEST_RECORDERS):
        plugins.TEST_RECORDERS.append(SimulatorRecorder())
