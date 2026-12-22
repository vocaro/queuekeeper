"""Read committed host requirements and conservatively bound declared installer effects.

Also runs as a standalone remote program during planning, without executing checks.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def git(repository, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repository), *args], env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)


def committed_declarations(repository):
    """Read the known landed ref and all worktree heads, including detached farm checkouts."""
    refs = git(repository, "worktree", "list", "--porcelain")
    if refs.returncode:
        raise ValueError("cannot enumerate worktrees")
    commits = {line[5:] for line in refs.stdout.splitlines() if line.startswith("HEAD ")}
    landed = git(repository, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    if not landed.returncode:
        commits.add(landed.stdout.strip())
    # A bare receiver may hold pushed commits waiting for a checkout.
    sent = git(repository, "for-each-ref", "--count=101", "--format=%(objectname)", "refs/queuekeeper/hosts/")
    if sent.returncode:
        raise ValueError("cannot enumerate receiver refs")
    commits.update(sent.stdout.splitlines())
    if len(commits) > 100:
        raise ValueError("more than 100 distinct checkout or pending receiver revisions; reconcile active worktrees and receiver refs")
    if not commits:
        return
    for revision in sorted(commits):
        tree = git(repository, "ls-tree", revision, "--", "queuekeeper.json")
        if tree.returncode:
            raise ValueError(f"cannot read tree at {revision}")
        if not tree.stdout:
            continue
        source = git(repository, "show", f"{revision}:queuekeeper.json")
        if source.returncode:
            raise ValueError(f"cannot read queuekeeper.json at {revision}")
        config = json.loads(source.stdout)
        declarations = config.get("toolchains", {})
        if declarations:
            yield config["name"], revision, declarations, (landed.returncode == 0 and revision == landed.stdout.strip())


def discover(plan, env, *, home=None, records=None):
    """Use committed configurations and detect requirements with unavailable sources.

    A retained verdict provides only a clue that a requirement exists, never compatibility evidence.
    """
    home = Path.home() if home is None else Path(home)
    checkout_root = Path(env.get("QUEUEKEEPER_CHECKOUTS_DIR", str(home / "Development")))
    records = Path(records) if records is not None else Path(
        env.get("HEAVY_SLOT_DIR", str(home / "Library/Application Support/queuekeeper"))) / "toolchains"
    requirements = []
    uncertainties = []

    def add(project, revision, declarations, *, trusted=False, landed=False):
        if not isinstance(declarations, dict):
            raise ValueError("invalid toolchains declaration")
        for label, declaration in declarations.items():
            if not isinstance(declaration, dict) or not isinstance(declaration.get("tools"), dict):
                raise ValueError(f"invalid declaration for {project}/{label}")
            item = {"project": project, "revision": revision, "label": label, "declaration": declaration,
                    "trusted": trusted, "landed": landed}
            if item not in requirements:
                requirements.append(item)

    all_declarations = plan.get("allToolchains", plan["toolchains"])
    for label, declaration in all_declarations.items():
        add(plan["project"], plan["revision"], {label: declaration}, trusted=label in plan["toolchains"])
    try:
        if not checkout_root.is_absolute() or not checkout_root.is_dir():
            raise ValueError("checkout directory is unavailable")
        repositories = {directory for directory in checkout_root.iterdir() if (directory / ".git").exists()}
        for farm in (home / "Development/queuekeeper-farm", home / "Development/build-host"):
            bare = farm / "repositories"
            if bare.is_dir():
                repositories.update(bare.glob("*.git"))
        for repository in sorted(repositories):
            try:
                for project, revision, declarations, landed in committed_declarations(repository):
                    add(project, revision, declarations, landed=landed)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                uncertainties.append(f"{repository}: {error}")
    except (OSError, ValueError) as error:
        uncertainties.append(f"{checkout_root}: {error}")
    try:
        if records.exists():
            known = {}
            for item in requirements:
                key = item["project"], item["label"]
                digest = hashlib.sha256(json.dumps(item["declaration"], sort_keys=True).encode()).hexdigest()
                known.setdefault(key, {}).setdefault(digest, []).append(item)
            for path in sorted(records.glob("*.json")):
                try:
                    reading = json.loads(path.read_text())
                    key = reading["project"], reading["label"]
                    if key not in known or (reading.get("declarationSHA256") and
                            reading["declarationSHA256"] not in known[key]):
                        uncertainties.append(f"{key[0]}/{key[1]}: retained check has no available committed declaration")
                    else:
                        for item in known[key].get(reading.get("declarationSHA256"), []):
                            if item["landed"]:
                                item["trusted"] = True
                except (OSError, ValueError, KeyError, TypeError) as error:
                    uncertainties.append(f"{path}: cannot identify retained requirement ({error})")
    except OSError as error:
        uncertainties.append(f"{records}: cannot read retained requirements ({error})")
    return {"requirements": requirements, "uncertainties": uncertainties}


def resolved(path):
    return Path(os.path.expanduser(path)).resolve()


def overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def selected(plan, requirement, step):
    label = requirement["label"]
    return (requirement["project"] == plan["project"] and label == step["label"] and label in plan["toolchains"]
            and requirement["declaration"] == plan["toolchains"][label])


def requirement_summary(settings):
    verify = settings.get("verify", {})
    if "atLeast" in verify:
        return f"version {verify['atLeast']} or newer"
    if "path" in verify:
        return "required path"
    if "python" in verify:
        return "Python imports (interpreter search paths may be shared)"
    return "command must start and exit zero"


def describe(requirement):
    names = ", ".join(f"{name}: {requirement_summary(settings)}"
                      for name, settings in requirement["declaration"]["tools"].items())
    return f"{requirement['project']}/{requirement['label']} at {requirement['revision']} ({names})"


def disjoint_download(step, requirement, env):
    """An additive, confined archive extraction cannot replace an existing binary or library."""
    try:
        destination = resolved(step["directory"])
        # A symlink at the destination must never be treated as an unused directory.
        if os.path.lexists(os.path.expanduser(step["directory"])):
            return False
        declaration = requirement["declaration"]
        paths = [*declaration.get("paths", []), *env.get("PATH", os.defpath).split(os.pathsep)]
        for tool in declaration["tools"].values():
            verify = tool["verify"]
            if "python" in verify:
                # Even a bare interpreter can obtain module search roots from site hooks,
                # PYTHONPATH and .pth files. A plan cannot establish those without running it.
                return False
            executable = verify.get("path") or (verify.get("command") or [None])[0]
            if executable is None:
                # Unknown verification kinds may use arbitrary shared directories.
                return False
            if executable.startswith(("/", "~/")):
                paths.append(executable)
        return not any(not path or overlaps(destination, resolved(path)) for path in paths)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return False


def conflicts(plan, snapshot, step=None, *, env=None):
    """Report possible mutations whose impact cannot be bounded before running them."""
    env = os.environ if env is None else env
    findings = []
    for candidate in [step] if step is not None else plan["steps"]:
        provider = candidate.get("provider")
        if not provider:
            continue
        own = f"{candidate['label']}/{candidate['tool']}"
        for problem in snapshot["uncertainties"]:
            findings.append(f"{own}: cannot establish compatibility: {problem}; make the committed configuration available and replan")
        for requirement in snapshot["requirements"]:
            if selected(plan, requirement, candidate):
                continue
            if provider == "download" and disjoint_download(candidate, requirement, env):
                continue
            findings.append(f"{own}: {provider} may affect {describe(requirement)}, including shared dependencies; "
                            "use an independently installed version with disjoint executable paths or a dedicated Mac")
    return list(dict.fromkeys(findings))


def recheck(snapshot, base_env, verify_each):
    """Run fresh verification of all discovered requirements in their own effective paths."""
    results = []
    for item in snapshot["requirements"]:
        if not item.get("trusted"):
            continue
        label = item["label"]
        readings = verify_each({label: item["declaration"]}, base_env)
        results.append({**item, "tools": readings[label]})
    return results


def report(plan, env):
    snapshot = discover(plan, env)
    paths = {label: list(dict.fromkeys(
        [os.path.expanduser(path) for path in entry.get("paths", [])] + env.get("PATH", os.defpath).split(os.pathsep)))
        for label, entry in plan["toolchains"].items()}
    requirements = [{"project": item["project"], "revision": item["revision"], "label": item["label"],
                     "tools": {name: requirement_summary(settings)
                               for name, settings in item["declaration"]["tools"].items()}}
                    for item in snapshot["requirements"]]
    return {"requirements": requirements, "uncertainties": snapshot["uncertainties"],
            "conflicts": conflicts(plan, snapshot, env=env), "effectivePaths": paths}


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    print(json.dumps(report(request["plan"], os.environ)))
