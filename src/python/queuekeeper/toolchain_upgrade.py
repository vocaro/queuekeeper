"""`qk remote setup --upgrade`: the declared tools whose versions differ between the Macs, what bringing each to
Homebrew's current version would change on each Mac, and, once approved, the upgrade (vocaro/queuekeeper#728).

An upgrade is an installation (toolchain_install) that also runs the steps of tools that pass their check. By itself this
changes no installed tool.
"""
import os
import shlex
import subprocess

from . import farm, remote, toolchain_install, toolchain_plan, toolchain_safety

ONLY_CURRENT = "Homebrew installs only its current version"


def called(host):
    return remote.called(host) if host else remote.HERE


def by_hand(step):
    """Why setup upgrades step's tool on no Mac, or None."""
    provider = step.get("provider")
    if provider is None: return "it declares no provider, so only its owner can upgrade it"
    if provider not in toolchain_safety.HOMEBREW:
        return (f"its provider is `{provider}`, and setup upgrades only what Homebrew installs: change the declaration, for "
                "example its `atLeast`, so that the older one fails its check, and set that Mac up")
    if step.get("needs"): return f"its owner has to run `{shlex.join(step['argv'])}` on the Mac ({', '.join(step['needs'])})"
    return None


def previews(plan, host, paths):
    """What upgrading the tools paths, {LABEL/TOOL: the path it runs from}, would change on the Mac at host, or with
    None on this one (toolchain_safety.upgrades), or {LABEL/TOOL: {"refused": [why it is not known]}}."""
    request = {"plan": {**plan, "host": called(host) if host else farm.THIS_MAC[0]}, "upgrade": paths}
    try:
        found = (remote.ask(host, request, program=toolchain_safety.__file__, timeout=120 + 60 * len(paths)) if host
                 else toolchain_safety.upgrades(request["plan"], paths, os.environ))
        if not isinstance(found, dict) or not all(isinstance(found.get(own), dict) and isinstance(found[own].get("refused"), list)
                                                  for own in paths):
            raise ValueError("it returned an incomplete answer")
        return found
    except (remote.Unavailable, OSError, ValueError, subprocess.SubprocessError) as error:
        return {own: {"refused": [f"what Homebrew would change is unknown: {error}"]} for own in paths}


def unequal(step, versions, found):
    """Why upgrading step's tool would not make it the same on the Macs, versions' keys: a list, empty if it would."""
    if why := by_hand(step): return [why]
    reasons = [f"{called(host)}: {why}" for host in versions for why in found[host]["refused"]]
    if reasons: return reasons
    reasons = [f"{called(host)}: {toolchain_safety.hiding(found[host]['hidden'])}" for host in versions if found[host]["hidden"]]
    current = {host: found[host]["current"] for host in versions}
    if len(set(current.values())) > 1:
        reasons.append("Homebrew's current version differs: " + said(current) + ". Run `brew update` on the Mac that is behind")
    reasons += [f"{called(host)} keeps Homebrew's {found[host]['installed']}: {ONLY_CURRENT}, {current[host]}" for host in versions
                if not found[host]["packages"] and found[host]["installed"] not in (None, current[host])]
    if not reasons and not any(found[host]["packages"] for host in versions):
        reasons.append(f"Homebrew has its current version, {current[next(iter(versions))]}, on each and would change nothing")
    return reasons


def said(versions):
    return ", ".join(f"{called(host)} {version}" for host, version in versions.items())


def survey(plan, readings):
    """[{own, step, versions: {host: version}, found: {host: its preview}, unequal: [why]}] for each tool of plan whose
    version differs between the Macs that readings (remote.toolchain_readings) says pass its toolchain."""
    differing = []
    for step in plan["steps"]:
        versions = {host: tools[step["tool"]]["version"] for host, tools in readings.get(step["label"], {}).items()
                    if tools[step["tool"]].get("version")}
        if len(set(versions.values())) > 1:
            differing.append({"own": f"{step['label']}/{step['tool']}", "step": step, "versions": versions, "found": {}})
    asked = [item for item in differing if not by_hand(item["step"])]
    sent = toolchain_plan.for_target(plan) if asked else plan
    for host in dict.fromkeys(host for item in asked for host in item["versions"]):
        items = [item for item in asked if host in item["versions"]]
        found = previews(sent, host, {item["own"]: readings[item["step"]["label"]][host][item["step"]["tool"]]["path"]
                                      for item in items})
        for item in items: item["found"][host] = found[item["own"]]
    for item in differing: item["unequal"] = unequal(item["step"], item["versions"], item["found"])
    return differing


def lines(item):
    yield f"{item['own']} differs: {said(item['versions'])}"
    for host, found in item["found"].items():
        if "packages" not in found: continue
        asked, parts = found["asked"] or {"reasons": [], "upgrades": [], "dependents": []}, []
        new = [package for package in found["packages"] if not package["installed"]]
        if asked["upgrades"]: parts.append(f"upgrade {toolchain_safety.changes(asked['upgrades'])}")
        if new: parts.append(f"install {', '.join(' '.join(filter(None, (each['name'], each['to']))) for each in new)}")
        if asked["dependents"]: parts.append(f"installed packages that use what is upgraded: {', '.join(asked['dependents'])}")
        if found["packages"]: parts += [reason for reason in asked["reasons"] if reason != toolchain_safety.UPGRADES]
        yield f"  {called(host)}: " + ("; ".join(parts) or "nothing to change")
    if item["unequal"]:
        yield "  cannot be made equal, so setup leaves it alone:"
        yield from (f"    {why}" for why in item["unequal"])
    else:
        yield f"  then every Mac has {next(iter(item['found'].values()))['current']}. {ONLY_CURRENT}, so no other can be chosen"


def upgrade(root, plan, items):
    """Upgrade items on one Mac after another, and return whether every Mac then runs the same version of each. A Mac
    where it fails ends it, so that no further one is changed."""
    after = {item["own"]: dict(item["versions"]) for item in items}
    hosts = list(dict.fromkeys(host for item in items for host in item["versions"] if item["found"][host]["packages"]))
    for index, host in enumerate(hosts):
        here = [item for item in items if host in item["versions"] and item["found"][host]["packages"]]
        print(f"\nUpgrading {', '.join(item['own'] for item in here)} on {called(host)}", flush=True)
        report = {}
        status = toolchain_install.install(root, host, list(dict.fromkeys(item["step"]["label"] for item in here)),
                                           plan["revision"], approved=True, kept=report, upgrade=[item["own"] for item in here])
        if status:
            if rest := hosts[index + 1:]: print(f"Nothing was changed on {', '.join(map(called, rest))}.")
            return False
        for item in here:
            after[item["own"]][host] = report["toolchains"][item["step"]["label"]][item["step"]["tool"]].get("version")
    print()
    for own, versions in after.items():
        same = len(set(versions.values())) == 1
        print(f"{own}: " + (f"{next(iter(versions.values()))} on every Mac" if same else f"still differs: {said(versions)}"))
    return all(len(set(versions.values())) == 1 for versions in after.values())


def main(root, names, revision, *, approved=False):
    plan = toolchain_plan.build(root, farm.THIS_MAC[0], names, revision)
    print(f"upgrade plan: {plan['project']} at {plan['revision']} ({plan['source']})", flush=True)
    config = {"name": plan["project"], "toolchains": plan["toolchains"]}
    problems, failures, readings = remote.toolchain_readings(plan["project"], config, revision=plan["revision"])
    for problem in [*problems, *(why for each in failures.values() for why in each)]: print(f"  not compared: {problem}")
    for label, entry in plan["toolchains"].items():
        macs = readings.get(label, {})
        print(f"  {label}: compared on {', '.join(map(called, macs)) or 'no Mac'}")
        if silent := [name for name in entry["tools"] if macs and not any(tools[name].get("version") for tools in macs.values())]:
            print(f"    not compared, as the check asks for no version: {', '.join(silent)}")
    differing = survey(plan, readings)
    for item in differing: print("\n".join(lines(item)), flush=True)
    items = [item for item in differing if not item["unequal"]]
    failed = bool(problems) or len(items) < len(differing)
    if not differing: print("No tool compared differs between the Macs.")
    elif approved and items: failed = not upgrade(root, plan, items) or failed
    elif items:
        labels = dict.fromkeys(item["step"]["label"] for item in items)
        print("Nothing was upgraded. To upgrade " + ", ".join(item["own"] for item in items) + ": " + shlex.join(
            ["qk", "remote", "setup", "--upgrade", *[word for label in labels for word in ("--toolchain", label)],
             "--rev", plan["revision"], toolchain_safety.APPROVE]))
    return 1 if failed else 0
