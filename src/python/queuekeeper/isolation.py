"""Lane requirements that must be decided from data, before any project code runs.

Keep resolving a request separate from deciding whether a run can start.
"""
import json
from pathlib import Path
from dataclasses import dataclass

from . import budgets, git_state, offload_host, providers

KINDS = tuple(providers.BY_KIND)
PROFILE = offload_host.ENVIRONMENT_PROFILE
FILE = "isolation.json"
SPLIT = "Split mixed work into separate admitted commands in queue.lanes."


@dataclass(frozen=True)
class Requirement:
    kind: str
    profile: str
    mode: str = offload_host.STRICT_MODE
    system_keychain: str | None = None
    network: tuple = ()  # HOST:PORT, each reached only by a run that the VM's operator approved (guest_network)

    def _asdict(self):
        return {"kind": self.kind, "profile": self.profile, **(
            {"mode": self.mode} if self.mode != offload_host.STRICT_MODE else {}), **(
            {"systemKeychain": self.system_keychain} if self.system_keychain else {}), **(
            {"network": list(self.network)} if self.network else {})}

    def __str__(self):
        suffix = ":" + self.mode if self.mode != offload_host.STRICT_MODE else ""
        return (f"{self.kind}:{self.profile}{suffix}" + (":" + self.system_keychain if self.system_keychain else "")
                + (" network " + ",".join(self.network) if self.network else ""))

    def matches(self, contract):
        # Historical strict receipts may predate the recorded contract.
        if contract is None:
            return self.mode == offload_host.STRICT_MODE and self.system_keychain is None
        return (isinstance(contract, dict) and offload_host.environment_mode(contract) == self.mode and
                contract.get("systemKeychain") == self.system_keychain)


class Invalid(ValueError):
    """A malformed, incompatible or conflicting request."""
    status = 2


class Unavailable(ValueError):
    """A valid requirement for which Queuekeeper has no executor."""
    status = 78


def working_tree(root):
    """The data a checkout would run. Let the regular configuration reader diagnose a missing file."""
    from . import config
    try: project = json.loads((Path(root) / config.FILE).read_text())
    except FileNotFoundError: return {}
    if not isinstance(project, dict) or not isinstance(project.get("queue", {}), dict):
        raise Invalid("queuekeeper.json and its queue must be objects")
    return project


def declared(project):
    lanes = project.get("lanes", {})
    return isinstance(lanes, dict) and any(isinstance(lane, dict) and "isolation" in lane for lane in lanes.values())


def endpoints(where, value):
    """The hosts a VM's lane names, as HOST:PORT or *.DOMAIN:PORT, in one order. An address or any host is refused."""
    from . import sandbox
    if (not isinstance(value, (list, tuple)) or not value or any(
            not isinstance(entry, str) or len(sandbox.hosts([entry])) != 1 or sandbox.is_address(entry.rpartition(":")[0])
            or int(entry.rpartition(":")[2]) > 65535 for entry in value)):
        raise Invalid(f"{where} must list hosts by name, each as HOST:PORT or *.DOMAIN:PORT")
    return tuple(sorted({entry.lower() for entry in value}))


def requirement(where, value):
    if (not isinstance(value, dict)
            or not {"kind", "profile"} <= set(value) <= {"kind", "profile", "mode", "systemKeychain", "network"}
            or value["kind"] not in KINDS):
        raise Invalid(f"{where} needs kind (clean-vm), profile and an optional verification mode")
    mode = value.get("mode", offload_host.STRICT_MODE)
    if mode not in (offload_host.STRICT_MODE, offload_host.FRESH_MODE):
        raise Invalid(f"{where}.mode needs strict or fresh-provisioning")
    profile = value["profile"]
    if not isinstance(profile, str) or len(profile) > 63 or not PROFILE.fullmatch(profile):
        raise Invalid(f"{where}.profile needs a name of up to 63 lowercase letters and digits with single "
                      "hyphens between parts, beginning with a letter")
    system_keychain = value.get("systemKeychain")
    if "systemKeychain" in value and (system_keychain != offload_host.SYSTEM_KEYCHAIN_POLICY or mode != offload_host.FRESH_MODE):
        raise Invalid(f"{where}.systemKeychain requires explicit fresh-provisioning CLI approval")
    network = endpoints(f"{where}.network", value["network"]) if "network" in value else ()
    return Requirement(value["kind"], profile, mode, system_keychain, network)


def addition(word):
    word, named, network = word.partition(" network ")  # as str(Requirement) gives it
    parts = word.split(":")
    if len(parts) not in (2, 3, 4):
        raise Invalid("--isolation needs KIND:PROFILE[:MODE[:SYSTEM-KEYCHAIN]]")
    return requirement("--isolation KIND:PROFILE[:MODE[:SYSTEM-KEYCHAIN]]", {"kind": parts[0], "profile": parts[1], **(
        {"mode": parts[2]} if len(parts) >= 3 else {}), **(
        {"systemKeychain": parts[3]} if len(parts) == 4 else {}), **(
        {"network": network.split(",")} if named else {})})


def resolve(name, *requests):
    """A requirement can be added or repeated. No source can replace another's requirement."""
    effective = None
    for request in requests:
        if request is None: continue
        if effective and request != effective:
            raise Invalid(f"{name}: conflicting isolation requirements {effective} and {request}")
        effective = request
    return effective


def operator(root):
    """Operator policy by main checkout, independent of a candidate's project name and working tree."""
    path = offload_host.admission_directory() / FILE
    try: policy = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError: return {}
    except (OSError, ValueError) as error: raise Invalid(f"Cannot read {path}: {error}") from error
    if not isinstance(policy, dict) or any(not Path(key).is_absolute() or not isinstance(lanes, dict)
                                           for key, lanes in policy.items()):
        raise Invalid(f"{path} must map absolute main checkout paths to objects of lane requirements")
    project = str((git_state.main_checkout(root) or Path(root)).resolve())
    return {name: requirement(f"{path} {project} {name}", value) for name, value in policy.get(project, {}).items()}


def compatible(project, name, request, *, screen=False):
    """Apply the same restrictions to declared, inherited and one-run requirements."""
    from . import config, sandbox
    lanes = project.get("lanes", {})
    lane = lanes.get(name)
    if not isinstance(lane, dict):
        if name == config.DOCS: raise Invalid(f"Implicit docs is a quick check and cannot use isolation. {SPLIT}")
        raise Invalid(f"No configured lane for {name}.isolation")
    where = f"{name}.isolation"
    if "parallel" in lane or any(isinstance(group, dict) and isinstance(group.get("parallel"), list)
                                 and name in group["parallel"] for group in lanes.values()):
        raise Invalid(f"{where} cannot run on a group or a group member. {SPLIT}")
    if config.resource_of(name, lane) == "self" or name == config.PROVISION:
        raise Invalid(f"{where} needs an admitted top-level command. {SPLIT}")
    command = lane.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(word, str) and word for word in command):
        raise Invalid(f"{where} needs a command as an argv list")
    config.compile_first(name, lane)
    sandbox.settings(name, lane)
    if "devices" in lane or "deviceRunMinutes" in lane or any(
            budgets.passes_devices(words) for words in (command, lane.get("compileFirst", []))):
        raise Invalid(f"{where} cannot use physical devices. {SPLIT}")
    # A desktop VM can be freshly provisioned; which registration serves such a lane is judged when it is placed.
    if request.system_keychain and (screen or any(lane.get(key) for key in
                                                  ("foreground", "display", "unlockedScreen", "apps", "holdReason"))):
        raise Invalid(f"{where} cannot use systemKeychain for GUI work. {SPLIT}")
    if request.network and (screen or any(lane.get(key) for key in
                                          ("foreground", "display", "unlockedScreen", "apps", "holdReason"))):
        raise Invalid(f"{where} cannot use network for GUI work. {SPLIT}")
    # The worker also runs a short light docs command and the toolkit docs check unadmitted, even
    # when queue.quick doesn't list them. Judge that route without the isolation key itself.
    ordinary = {key: value for key, value in lane.items() if key != "isolation"}
    queue = project.get("queue", {})
    if not isinstance(queue, dict) or any(not isinstance(queue.get(key, []), list) for key in ("preflight", "quick")):
        raise Invalid("queue.preflight and queue.quick must be lists of lane names")
    if (name in config.preflight(project) or name in config.quick(project) or
            name == config.DOCS and (command in (config.IMPLICIT_DOCS, ["qk", "docs", "check"])
                                     or config.quick_check(ordinary) is None)):
        raise Invalid(f"{where} cannot run as a quick check or preflight lane. {SPLIT}")


def vm_policy(project):
    value = project.get("vmPolicy", {})
    if (not isinstance(value, dict) or not set(value) <= {"placement", "maxConcurrent"}
            or value.get("placement", "either") not in ("either", "local", "remote")
            or ("maxConcurrent" in value and (type(value["maxConcurrent"]) is not int or value["maxConcurrent"] < 1))):
        raise Invalid("vmPolicy needs placement (local, remote or either) and an optional positive maxConcurrent")
    return {"placement": value.get("placement", "either"), "maxConcurrent": value.get("maxConcurrent")}


def effective_vm_policy(project, protected=None):
    current = vm_policy(project)
    base = vm_policy(protected or {})
    modes = {current["placement"], base["placement"]} - {"either"}
    if len(modes) > 1:
        raise Invalid("conflicting project and protected-base VM placement")
    caps = [value for value in (current["maxConcurrent"], base["maxConcurrent"]) if value is not None]
    return {"placement": next(iter(modes), "either"), "maxConcurrent": min(caps) if caps else None}


def declarations(project):
    """Check the declarations even on lanes the current command won't run, without loading any hooks."""
    vm_policy(project)
    lanes = project.get("lanes", {})
    if not isinstance(lanes, dict): raise Invalid("lanes must be an object")
    found = {}
    for name, lane in lanes.items():
        if isinstance(lane, dict) and "isolation" in lane:
            found[name] = requirement(f"{name}.isolation", lane["isolation"])
            if vm_policy(project)["placement"] == "remote" and lane.get("here"):
                raise Invalid(f"{name}: local-only lane conflicts with remote VM placement")
            compatible(project, name, found[name])
    return found


def requirements(project, selected, policy, *, protected=None, additions=(), screen=False):
    """Check the entire selection before starting even its first command. The base supplies requirements
    even when a batch runs a different lane definition. A group runs its members without another qk run."""
    effective_vm_policy(project, protected)
    if not (policy or additions or declared(project) or declared(protected or {})): return {}
    own = declarations(project)
    base = declarations(protected) if protected else {}
    lanes = project.get("lanes", {})
    if selected and "provision" in lanes and "provision" in policy:
        raise Invalid(f"provision is implicit checkout setup and cannot use isolation. {SPLIT}")
    required = {}
    for name in selected:
        request = resolve(name, base.get(name), own.get(name), policy.get(name), *additions)
        if request:
            if effective_vm_policy(project, protected)["placement"] == "remote" and lanes.get(name, {}).get("here"):
                raise Invalid(f"{name}: local-only lane conflicts with remote VM placement")
            compatible(project, name, request, screen=screen)
            if protected and name in protected.get("lanes", {}):
                compatible(protected, name, request)
            required[name] = request
        lane = lanes.get(name, {})
        if isinstance(lane, dict) and isinstance(lane.get("parallel"), list):
            for member in lane.get("parallel", []):
                if member in policy or member in base:
                    raise Invalid(f"{name} runs {member}, which requires isolation. {SPLIT}")
    return required


def check(project, selected, policy, *, protected=None, additions=(), screen=False, placement=None):
    required = requirements(project, selected, policy, protected=protected, additions=additions, screen=screen)
    if required:
        lanes = project["lanes"]
        from . import remote
        name, request = next(iter(required.items()))
        # For now placement is a diagnosis only. Even a ready offer must stop before any project code.
        effective = {**lanes, name: {**lanes[name], "isolation": request._asdict()}}
        try:
            found = remote.isolated_placement(effective, name, screen=screen, vm_placement=effective_vm_policy(project, protected)["placement"], **(placement or {})).words()
        except (OSError, ValueError, remote.Unavailable) as error:
            found = str(error)
        raise Unavailable(f"{name} requires isolation {request}. {found}. "
                          "No isolation executor is available. Nothing ran")
