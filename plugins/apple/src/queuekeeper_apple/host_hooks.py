"""What the Apple plugin gives the core's host program, which runs no Xcode or simulator tool of its own: the Xcode
this Mac selects, and the reaping of simulators.

The core asks `plugins.SELECTED_LOCATION` where this Mac selects its toolchain, sends what `plugins.DISPATCH_MATCH`
answers to another Mac in the dispatch plan, and keeps a command that selects another Xcode of its own on this Mac
(`plugins.LOCAL_ENVIRONMENT`). Another Mac's host program runs the commands the match names. The reaper of simulators
(simulators/reap_host.py) is registered with the host program here (`offload_host.REAPERS`) and added to the program
sent to another Mac (`plugins.HOST_EXTENSIONS`). An older core does all of this itself, so each is registered only
when the core has the hook."""
import json
import os
from pathlib import Path

from .simulators import reap_host, runtime_host

# The variable that selects an Xcode, which every dispatch sends on and a command that sets it keeps on this Mac.
VARIABLE = "DEVELOPER_DIR"


def selected_location():
    """The folder of the Xcode this Mac selects, DEVELOPER_DIR or `xcode-select -p`, or None."""
    selected = os.environ.get(VARIABLE) or runtime_host.output(["xcode-select", "-p"])
    return selected if selected and Path(selected).is_dir() else None


def xcode_at(developer):
    """`xcodebuild -version` of the Xcode at developer, or None."""
    return runtime_host.xcode_version(developer) if developer and Path(developer).is_dir() else None


def dispatch_match(developer):
    """What another Mac must match for work sent from here: the work's DEVELOPER_DIR, and the Xcode at that folder
    there, which it reads as this Mac did. A Mac that reads another Xcode, or none, refuses the work as
    misconfigured. None without an Xcode selected here."""
    if not developer: return None
    environment = {VARIABLE: developer}
    return {"environment": environment,
            "reads": {"xcode": {"command": ["xcrun", "xcodebuild", "-version"], "environment": environment,
                                "requires": developer}},
            "expected": {"xcode": xcode_at(developer)},
            "refusal": f"the Xcode at {developer} is {{found}}, not the dispatcher's {{expected}}",
            "fix": "install this Mac's Xcode at that path on another Mac, or select with DEVELOPER_DIR an Xcode "
                   "the Macs have at the same path"}


def local_environment(environment):
    """Why a command that selects an Xcode stays on this Mac, or None: another Mac's Xcode may differ."""
    if environment.get(VARIABLE):
        return (f"its environment selects {VARIABLE}={environment[VARIABLE]}, which another Mac's Xcode "
                "may not match")
    return None


def booted_simulators():
    """How many simulators `simctl` lists as booted on this Mac, or None when it cannot be read: the count that a lane
    run keeps with its swap figures (plugins.BOOTED_SIMULATORS, vocaro/queuekeeper#514). It only reads."""
    listed = runtime_host.output(["xcrun", "simctl", "list", "devices", "booted", "-j"], timeout=20)
    try: devices = json.loads(listed)["devices"] if listed else None
    except (ValueError, KeyError, TypeError): return None
    if not isinstance(devices, dict): return None
    return sum(1 for group in devices.values() if isinstance(group, list)
               for device in group if isinstance(device, dict) and device.get("state") == "Booted")


def reap_extension():
    """The reaper's code, which another Mac's host program runs as part of itself (plugins.HOST_EXTENSIONS)."""
    return "simulator reap", Path(reap_host.__file__).read_text()


def register(plugins):
    """Register what the core's hooks ask, each only when this core has it: an older core selects the Xcode and
    reaps simulators itself."""
    for name, function in (("SELECTED_LOCATION", selected_location), ("DISPATCH_MATCH", dispatch_match),
                           ("LOCAL_ENVIRONMENT", local_environment), ("HOST_EXTENSIONS", reap_extension),
                           ("BOOTED_SIMULATORS", booted_simulators)):
        hook = getattr(plugins, name, None)
        if hook is not None and function not in hook: hook.append(function)
    reapers = getattr(reap_host.host, "REAPERS", None)
    if reapers is not None and reap_host.reap_simulators not in reapers: reapers.append(reap_host.reap_simulators)
