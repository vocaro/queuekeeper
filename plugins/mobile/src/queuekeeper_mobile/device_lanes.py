"""What `qk doctor` warns of a project's lanes that use a physical device: a gate that takes one (not one whose
--device options only name simulator types for `qk simulator-tests` or `qk simulator-pool`, vocaro/queuekeeper#113),
and a device pass's lane that would go to another Mac."""
from pathlib import Path

from queuekeeper import budgets

# The qk commands whose --device names a simulator device type, which the simulator pool supplies, and not a
# physical device: `qk simulator-tests --device iPhone-17-Pro` and `qk simulator-pool take|template --device TYPE`
# (vocaro/queuekeeper#113).
SIMULATOR_TYPES = ("simulator-tests", "simulator-pool")


def takes_device(command):
    """Whether a command reserves a physical device: a device pass (`qk device-pass`), `devices take` or `reserve`,
    or a --device option of any command but those whose --device names a simulator type (SIMULATOR_TYPES). Such an
    option belongs to the qk command before it up to a --, after which the words are another command's or arguments
    passed through, so a --device there counts."""
    if "device-pass" in command: return True
    if any(word == "devices" and command[index + 1:index + 2] in (["take"], ["reserve"])
           for index, word in enumerate(command)):
        return True
    in_qk = simulator = False
    for word in command:
        if word == "--" or Path(word).name == "qk":
            in_qk, simulator = Path(word).name == "qk", False
        elif in_qk and word in SIMULATOR_TYPES:
            simulator = True
        elif (word == "--device" or word.startswith("--device=")) and not simulator:
            return True
    return False


def passes_devices(command):
    """Whether a command is a device pass, `qk device-pass`, which takes the paired devices itself."""
    return "device-pass" in command


def misplaced_passes(config):
    """The lanes that run a device pass and would go to another Mac, whose device record defers physical
    devices to this Mac, so the pass refuses there: an admitted lane, or group, without "here"."""
    lanes = config.get("lanes", {})
    found = []
    for name, lane in lanes.items():
        if "command" not in lane or not (passes_devices(lane["command"]) or lane.get("devices")): continue
        if lane.get("resource") != "self" and not lane.get("here"): found.append(name)
    return found


def warnings(root, config):
    """The two warnings, as plugins.DOCTOR takes them: they read the configuration alone."""
    found = [f"{name} runs a device pass with no \"here\", so qk run sends it to another Mac, whose device "
             "record defers physical devices to this Mac: give it \"here\": \"a physical device, reserved in "
             "this Mac's device record\"" for name in misplaced_passes(config)]
    if any(takes_device(command) for command in budgets.lane_commands(config, budgets.GATE)):
        found.append("gate takes a physical device, which makes it a release check: move that check to a lane "
                     "of its own named in release.lanes")
    return found
