"""Function maps from individually profiled Xcode simulator test runs."""
import json
from pathlib import Path
import subprocess

from .. import map_recorder

MANIFEST = "simulator-classes.json"


def executable(product):
    path = Path(product)
    if path.is_dir():
        return path / path.stem
    return path


def functions(bundle, scratch, root):
    """Read Xcode's coverage products while the run still owns its derived data.

    Missing profiles or an unreadable coverage target make the unit opaque. The coverage report
    identifies the binaries that Xcode profiled, including application and framework targets.
    """
    report = json.loads(map_recorder.tool("xccov", "view", "--report", "--json", str(bundle)))
    targets = report["targets"]
    profiles = sorted(scratch.rglob("*.profdata")) or sorted(scratch.rglob("*.profraw"))
    if not profiles or not targets:
        raise ValueError("Xcode kept no profile or coverage targets")
    merged = scratch / "qk-merged.profdata"
    map_recorder.tool("llvm-profdata", "merge", "-sparse", *map(str, profiles), "-o", str(merged))
    found = set()
    checkout = Path(root).resolve()
    for target in targets:
        if not target["coveredLines"]:
            continue
        binary = executable(target["buildProductPath"])
        # Xcode can put an application's instrumented code in its debug dylib.
        debug = binary.with_name(binary.name + ".debug.dylib")
        if debug.is_file():
            binary = debug
        exported = json.loads(map_recorder.tool("llvm-cov", "export", f"-instr-profile={merged}",
                                               f"-ignore-filename-regex={map_recorder.IGNORED}", str(binary)))
        entered = map_recorder.entered(exported, root)
        # A successfully decoded profile can still be missing a binary's coverage. Compare the
        # files Xcode says ran with the files LLVM could attribute before trusting this unit.
        covered = set()
        for file in target["files"]:
            path = Path(file["path"]).resolve()
            if file["coveredLines"] and path.is_relative_to(checkout):
                relative = path.relative_to(checkout)
                if ".build" not in relative.parts:
                    covered.add(str(relative))
        if not covered.issubset({path for path, *_ in entered}):
            raise ValueError(f"LLVM coverage is missing files of {binary.name} reported by Xcode")
        found.update(entered)
    if not found:
        raise ValueError("Xcode coverage named no entered functions in the checkout")
    return {"functions": sorted(found), "opaque": False}


def read(bundle, scratch, root, say):
    try:
        return functions(bundle, scratch, root)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        say(f"RECORD: {bundle.name}'s coverage could not be read: {error}")
        return {"functions": [], "opaque": True}
