"""The visibility features and their switch: `qk features`.

A feature shows the queue to its owner in some way other than the command line and log files: a notification, a
web page. Each is a distribution of its own under plugins/, not a module of the core. available() finds it by its
`queuekeeper.visibility` entry point, or, in a checkout, by the `visibility` name its component has in
queuekeeper-workspace.json. A feature:

  - has a `register()`, which `qk` calls only while the feature is on (load), and which adds the feature's commands
    and hooks to the core's registries (plugins.COMMANDS, AFTER_EVENT, HOST_COMMAND);
  - reads the core through queuekeeper.views;
  - never imports another feature, and the core imports none of them
    (tests/architecture/test_queuekeeper_imports.py).

The developer guide's "Writing a feature" walks through one, Watch.

Every feature is off until its owner turns it on. One that was split from another names it in FOLLOWS, and is on or off
as that one is until the owner chooses for it, so that a split turns nothing off. What is on is the owner's and this Mac's, not a project's, so
it is kept beside the admission log, in visibility.json, and not in queuekeeper.json. QUEUEKEEPER_VISIBILITY=off
turns every feature off for the commands that see it, whatever the file says.
"""
import argparse
import ast
import importlib.util
import json
import os
from importlib.metadata import entry_points
import sys

from .. import plugins, resources

FILE, SWITCH, OFF = "visibility.json", "QUEUEKEEPER_VISIBILITY", "off"


def available():
    """Each feature here as name -> its module's name, without importing any."""
    found = {entry.name: entry.value for entry in entry_points(group="queuekeeper.visibility")}
    # Checkout launchers expose source roots without installing distribution metadata.
    from ..checkout import components
    for module, item in components().items():
        if item.get("visibility") and importlib.util.find_spec(module) is not None:
            found.setdefault(item["visibility"], module)
    return found


def parsed(name):
    """A feature's package as parsed from its source, not by importing it: an empty module when it cannot be read."""
    try:
        with open(importlib.util.find_spec(available()[name]).origin) as source: return ast.parse(source.read())
    except Exception:  # noqa: BLE001
        return ast.Module(body=[], type_ignores=[])


def described(name):
    """The first line of a feature's docstring."""
    return (ast.get_docstring(parsed(name)) or "").split("\n")[0]


def followed(name):
    """The feature that name was split from, whose choice holds for it until it has its own (FOLLOWS), or None."""
    return next((node.value.value for node in parsed(name).body if isinstance(node, ast.Assign)
                 and any(isinstance(one, ast.Name) and one.id == "FOLLOWS" for one in node.targets)
                 and isinstance(node.value, ast.Constant)), None)


def turned_on(name, choices):
    """Whether the owner's choices turn name on: its own, else that of the feature it follows."""
    return choices[name] if name in choices else choices.get(followed(name), False)


def settings_path():
    return resources.log_path().parent / FILE


def chosen():
    """What the owner turned on or off, as name -> bool. A file that cannot be read turns nothing on."""
    features = settings().get("features")
    return {name: on for name, on in features.items() if isinstance(on, bool)} if isinstance(features, dict) else {}


def switched_off():
    return os.environ.get(SWITCH, "").lower() == OFF


def enabled():
    """The names of the features that are on, in order: none while QUEUEKEEPER_VISIBILITY is off."""
    if switched_off(): return []
    choices = chosen()
    return [name for name in sorted(available()) if turned_on(name, choices)]


def settings():
    """The owner's settings file as an object: {} for one that is missing or cannot be read. `features` is the
    switch's; a feature keeps its own settings under its own name."""
    try: found = json.loads(settings_path().read_text())
    except (OSError, ValueError): return {}
    return found if isinstance(found, dict) else {}


def section(found, name):
    """The object found holds under name, made there when it holds none or something else."""
    if not isinstance(found.get(name), dict): found[name] = {}
    return found[name]


def update(change):
    """Apply change to the owner's settings and write them, keeping whatever else the file holds."""
    found = settings()
    change(found)
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(f".{os.getpid()}.tmp")
    staged.write_text(json.dumps(found, indent=2) + "\n")
    os.replace(staged, path)


def switch(name, on):
    """Turn the feature name on or off in the owner's settings."""
    if name not in available():
        raise ValueError(f"no visibility feature is named {name}: " + (", ".join(sorted(available())) or "none is installed"))
    update(lambda found: section(found, "features").__setitem__(name, on))


def load(say=lambda words: print(words, file=sys.stderr)):
    """Register each feature that is on. One that cannot be imported or registered is said and left out: a broken
    feature costs its owner that feature, and never the command."""
    for name in enabled():
        try: plugins.load([available()[name]])
        except Exception as error:  # noqa: BLE001
            say(f"queuekeeper: the visibility feature {name} did not load, and is left out: {error}; "
                f"`qk features disable {name}` turns it off")


def status(as_json=False, out=print):
    names, choices, off = available(), chosen(), switched_off()
    if as_json:
        out(json.dumps({"settings": str(settings_path()), "switchedOff": off,
                        "features": {name: {"enabled": turned_on(name, choices), "description": described(name)}
                                     for name in sorted(names)}}, indent=2))
        return 0
    if off: out(f"{SWITCH}={OFF}: every feature is off for this command, whatever is chosen below")
    if not names: out("no visibility feature is installed")
    for name in sorted(names):
        out(f"{'on ' if turned_on(name, choices) else 'off'}  {name}" + (f"  {described(name)}" if described(name) else ""))
    out(f"settings: {settings_path()}")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="qk features", description="turn the features that show the "
                                     "queue to its owner on and off, for this account on this Mac")
    operations = parser.add_subparsers(dest="operation", required=True)
    operations.add_parser("status", help="list each feature and whether it is on").add_argument("--json", action="store_true")
    operations.add_parser("enable", help="turn a feature on").add_argument("feature")
    operations.add_parser("disable", help="turn a feature off").add_argument("feature")
    args = parser.parse_args(argv)
    if args.operation == "status": return status(args.json)
    try: switch(args.feature, args.operation == "enable")
    except ValueError as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2
    print(f"{args.feature} is {'on' if args.operation == 'enable' else 'off'}")
    return 0
