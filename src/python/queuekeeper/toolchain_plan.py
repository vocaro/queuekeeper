"""Source-pinned installation plans, and how a plan reads. Building one never contacts the target."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

from . import farm, git_state, toolchain_safety, toolchains


def committed(root, names, revision=None, *, all_labels=False):
    if revision is None and git_state.git(root, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main") is None:
        raise ValueError("Could not fetch the latest landed main for the toolchain declaration; name a committed --rev explicitly")
    commit = git_state.git(root, "rev-parse", "--verify", "--end-of-options", f"{revision or 'origin/main'}^{{commit}}")
    if commit is None:
        raise ValueError("Could not resolve the declared-toolchain revision; fetch main or name a committed --rev")
    source = git_state.git(root, "show", f"{commit}:queuekeeper.json")
    if source is None:
        raise ValueError(f"No queuekeeper.json at {commit}")
    declaration = json.loads(source)
    tools = declaration.get("toolchains", {})
    toolchains.validate(tools)
    if not tools or names and any(name not in tools for name in names):
        raise ValueError(f"No matching declared toolchains at {commit}")
    if names and not all_labels:
        tools = {name: tools[name] for name in dict.fromkeys(names)}
    return declaration["name"], commit, tools


def checkouts():
    """The main checkouts of the projects this Mac knows, in the folder that holds its checkouts."""
    folder = Path(os.environ.get("QUEUEKEEPER_CHECKOUTS_DIR") or Path.home() / "Development")
    try:
        return sorted(path for path in folder.iterdir() if (path / ".git").is_dir())
    except OSError:
        return []


def known():
    """What each project this Mac knows has landed, as last fetched, for the Mac being set up to protect
    (toolchain_safety.discover). A project that cannot be read here is left to that Mac's own checkouts."""
    found = []
    for root in checkouts():
        commit = git_state.git(root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        source = git_state.git(root, "show", f"{commit}:queuekeeper.json") if commit else None
        try:
            declaration = json.loads(source) if source else {}
            tools = declaration.get("toolchains", {})
            toolchains.validate(tools)
            if source:
                found.append({"project": declaration["name"], "revision": commit, "toolchains": tools})
        except (ValueError, KeyError, AttributeError):
            continue
    return found


def for_target(plan):
    """plan as the target Mac reads it: with what the projects known here have landed, and Queuekeeper's own tools."""
    from . import remote
    return {**plan, "known": known(), "common": remote.formulae()}


def script_digest(root, blob):
    try:
        contents = subprocess.run(["git", "-C", str(root), "cat-file", "blob", blob],
                                  capture_output=True, stdin=subprocess.DEVNULL, env=git_state.environment(),
                                  timeout=git_state.GIT_TIMEOUT, check=True).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"Could not read tracked setup script blob {blob}") from error
    return hashlib.sha256(contents).hexdigest()


def build(root, host, names, revision=None):
    project, commit, all_toolchains = committed(root, names, revision, all_labels=True)
    declarations = ({name: all_toolchains[name] for name in dict.fromkeys(names)}
                    if names else all_toolchains)
    source = "origin/main"
    if revision is not None:
        main = git_state.git(root, "rev-parse", "--verify", "origin/main^{commit}")
        source = "explicit revision (origin/main)" if main == commit else "explicit revision (non-main)"
    steps = []
    for label, entry in declarations.items():
        for name in toolchains.dependencies(entry["tools"]):
            settings = entry["tools"][name]
            step = {"label": label, "tool": name, **settings}
            provider = settings.get("provider")
            if provider in ("brew", "brew-cask"):
                step["argv"] = ["brew", "install", *(["--cask"] if provider == "brew-cask" else []), settings["package"]]
            elif provider == "command":
                step["argv"] = settings["install"]
                commands = [step["argv"], *([settings["fetch"]] if "fetch" in settings else [])]
                if (any(os.path.basename(command[0]) in ("sudo", "su") for command in commands)
                        and "administrator" not in step.get("needs", [])):
                    step["needs"] = [*step.get("needs", []), "administrator"]
            elif provider == "script":
                script = settings["script"]
                listing = git_state.git(root, "ls-tree", commit, "--", f":(literal){script}")
                if not listing or not listing.startswith("100755 blob "):
                    raise ValueError(f"{label}.{name}: script must be a tracked executable file at {commit}: {script}")
                step["argv"] = ["./" + script]
                step["scriptBlob"] = listing.split()[2]
                step["scriptSHA256"] = script_digest(root, step["scriptBlob"])
            steps.append(step)
    return {"schemaVersion": 1, "project": project, "host": host, "revision": commit,
            "source": source, "toolchains": declarations, "allToolchains": all_toolchains, "steps": steps}


def lines(plan):
    here = plan["host"] == farm.THIS_MAC[0]
    yield f"setup plan: {plan['project']} at {plan['revision']} ({plan['source']}), host {plan['host']}"
    for label, entry in plan["toolchains"].items():
        paths = plan.get("safety", {}).get("effectivePaths", {}).get(label,
                     [*entry.get("paths", []), "<target login PATH>"])
        yield f"{label}: executable search path: {':'.join(paths)}"
        for step in plan["steps"]:
            if step["label"] != label:
                continue
            provider = step.get("provider", "verification only")
            yield f"  {step['tool']}: {provider}"
            last = plan.get("safety", {}).get("lastChecks", {}).get(label)
            if last and step["tool"] in last["tools"]:
                kept = "; setup installs nothing while it passes" if last["tools"][step["tool"]] == "ok" and "provider" in step else ""
                yield f"    last check: {last['tools'][step['tool']]} ({last['checkedAt']}){kept}"
            for field in ("package", "url", "version", "sha256", "directory", "script", "scriptSHA256"):
                if field in step:
                    yield f"    {field}: {step[field]}"
            if "fetch" in step:
                yield f"    fetch first: {shlex.join(step['fetch'])}"
            if "argv" in step:
                yield f"    run: {shlex.join(step['argv'])}"
            if step.get("after"):
                yield f"    after: {', '.join(step['after'])}"
            if step.get("needs"):
                yield f"    owner actions: {', '.join(step['needs'])}"
            yield f"    verify: {json.dumps(step['verify'])}"
    if "knownProjects" in plan:
        yield f"  projects whose landed toolchains this Mac sent: {', '.join(plan['knownProjects']) or 'none'}"
    if "safety" in plan:
        for requirement in plan["safety"]["requirements"]:
            tools = ", ".join(f"{name}: {detail}" for name, detail in requirement["tools"].items())
            yield f"  checked before and after each install: {requirement['project']}/{requirement['label']} ({tools}) at {requirement['revision']}"
        for asked in plan["safety"].get("approvals", []):
            why = "may change what other tools use" if here else f"needs {toolchain_safety.APPROVE}"
            yield f"  {why}: {asked['tool']}: {toolchain_safety.explain(asked)}"
        for conflict in plan["safety"]["conflicts"]:
            yield f"  conflict: {conflict}"
    command = ["qk", "remote", "setup", *(["--check"] if here else [])]
    for label in plan["toolchains"]:
        command.extend(["--toolchain", label])
    command.extend(["--host", plan["host"], "--rev", plan["revision"]])
    if here:
        yield ("Setup installs nothing on the Mac it runs on. Run the steps you need yourself, then check: "
               + shlex.join(command))
        return
    if plan.get("safety", {}).get("approvals"):
        command.append(toolchain_safety.APPROVE)
    yield f"Reviewed revision: {shlex.join(command)}"
