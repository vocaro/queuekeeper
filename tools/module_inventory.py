"""The inventory of module names that projects may import or run, tests/architecture/module_names.json
(vocaro/queuekeeper#103, vocaro/queuekeeper#606): how a checkout's files become names, and what the inventory lacks.
tests/architecture/test_module_names.py holds the listed names; tools/release.py lists the rest at each release."""
import json
from pathlib import PurePosixPath

NAMES = "tests/architecture/module_names.json"
WORKSPACE = "queuekeeper-workspace.json"
GUIDE = "doc/developer_guide.md#moving-a-module"


def sources(workspace):
    """Each package, the core's and the plugins', with the folder that holds it; workspace is WORKSPACE, parsed."""
    return {"queuekeeper": "src/python", **{name: item["source"] for name, item in workspace.items()}}


def modules(paths, workspace):
    """The import name of each module of the core and the plugins among a checkout's paths, a package by its own."""
    paths, found = list(paths), set()
    for owner, source in sources(workspace).items():
        for path in paths:
            if not (path.startswith(f"{source}/{owner}/") and path.endswith(".py")): continue
            parts = PurePosixPath(path[len(source) + 1:]).with_suffix("").parts
            if "__pycache__" in parts: continue
            found.add(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return found


def differences(present, listed, forwarded):
    """Each listed name the tree no longer has, as a line that says what to do. A module not yet listed is no
    failure: entries gated together often each add one, and a check that every module is listed would fail each
    batch that holds two of them, blaming entries that broke nothing."""
    found = [f"{name} is gone with no forwarder: leave one at its old name and list it under forwarded ({GUIDE})"
             for name in sorted((set(listed) | set(forwarded)) - present)]
    found.extend(f"{name} is listed both as a module and as forwarded" for name in sorted(set(listed) & set(forwarded)))
    return found


def unlisted(present, names):
    """The modules the parsed inventory does not hold yet."""
    return sorted(present - set(names["modules"]) - set(names["forwarded"]))


def listing(names, added):
    """The inventory's text with the added names listed as modules. Every name it already held stays."""
    return json.dumps({**names, "modules": sorted(set(names["modules"]) | set(added))}, indent=2) + "\n"
