"""What installing a declared toolchain may change on a Mac that other projects use, and what broke afterwards.

An install that upgrades nothing goes ahead. One that upgrades installed packages, or whose effects cannot be known
beforehand, needs the operator's approval. One that contradicts what another project's landed declaration needs is a
conflict, and is refused.

Also runs as a standalone remote program during planning. It then runs no declared check or installer, and asks
Homebrew what it would do, for which Homebrew may fetch package descriptions.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


HOMEBREW = ("brew", "brew-cask")
# The option of `qk remote setup` that approves what approval() asks about.
APPROVE = "--allow-shared-changes"
# approval()'s reason for a step whose changes Homebrew names.
UPGRADES = "it upgrades installed packages"
# What Queuekeeper itself runs on, checked like a project's toolchain.
COMMON = {"project": "Queuekeeper", "label": "common tools", "declaration": {"tools": {"python3": {
    "verify": {"command": ["python3", "-c", "import sys; sys.exit(sys.version_info < (3, 14))"]}}}}}


def digest_of(declaration):
    return hashlib.sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()


def landed(repository):
    """(project, commit, toolchains) of a checkout's origin/main as last fetched, or None if it has none of either."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    def git(*args):
        return subprocess.run(["git", "-C", str(repository), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
    commit = git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}")
    if commit.returncode: return None
    revision = commit.stdout.strip()
    listed = git("ls-tree", "--name-only", revision, "--", "queuekeeper.json")
    if listed.returncode: raise ValueError(f"cannot read {revision}")
    if not listed.stdout.strip(): return None
    source = git("show", f"{revision}:queuekeeper.json")
    if source.returncode: raise ValueError(f"cannot read queuekeeper.json at {revision}")
    config = json.loads(source.stdout)
    declared = config.get("toolchains", {})
    if not isinstance(declared, dict) or not all(isinstance(entry, dict) and isinstance(entry.get("tools"), dict)
                                                 for entry in declared.values()):
        raise ValueError(f"invalid toolchains at {revision}")
    return config["name"], revision, declared


def record_folder(env, home):
    return Path(env.get("HEAVY_SLOT_DIR", str(home / "Library/Application Support/queuekeeper"))) / "toolchains"


def discover(plan, env, *, home=None):
    """What the projects of this Mac need, each project once: the toolchains being set up, as reviewed, and every
    other one as it has landed.

    plan["known"] holds what the sending Mac's projects have landed. A farm Mac may hold only the commits sent to it,
    which do not say what has landed. Checkouts here add the projects that the sending Mac does not know.
    """
    home = Path.home() if home is None else Path(home)
    folder = Path(env.get("QUEUEKEEPER_CHECKOUTS_DIR", str(home / "Development")))
    projects, uncertainties = {entry["project"]: entry for entry in plan.get("known", [])}, []
    projects.setdefault(plan["project"], {"project": plan["project"], "revision": plan["revision"],
                                          "toolchains": plan.get("allToolchains", plan["toolchains"])})

    def read(repository):
        try: return landed(repository), None
        except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError) as error: return None, error

    try:
        if not folder.is_absolute() or not folder.is_dir(): raise ValueError("checkout directory is unavailable")
        repositories = sorted(path for path in folder.iterdir() if (path / ".git").exists())
        with ThreadPoolExecutor(4) as pool:
            for repository, (found, problem) in zip(repositories, pool.map(read, repositories)):
                if problem is not None: uncertainties.append(f"{repository}: {problem}")
                elif found is not None:
                    project, revision, declared = found
                    projects.setdefault(project, {"project": project, "revision": revision, "toolchains": declared})
    except (OSError, ValueError) as error:
        uncertainties.append(f"{folder}: {error}")
    requirements = [{"project": plan["project"], "revision": plan["revision"], "label": label, "declaration": entry,
                     "selected": True} for label, entry in plan["toolchains"].items()]
    requirements += [{"project": entry["project"], "revision": entry["revision"], "label": label,
                      "declaration": declaration, "selected": False}
                     for entry in projects.values() for label, declaration in entry["toolchains"].items()
                     if entry["project"] != plan["project"] or label not in plan["toolchains"]]
    return {"requirements": requirements, "uncertainties": uncertainties, "common": plan.get("common", [])}


def requirement_summary(settings):
    verify = settings.get("verify", {})
    if "atLeast" in verify:
        return f"version {verify['atLeast']} or newer"
    if "version" in verify:
        return f"version {verify['version']}"
    if "path" in verify:
        return "required path"
    if "python" in verify:
        return "Python imports"
    return "command must start and exit zero"


def overlaps(left, right):
    left, right = (Path(os.path.expanduser(path)).resolve() for path in (left, right))
    return left == right or left in right.parents or right in left.parents


def one_version_meets(first, second):
    """Whether some version of a tool can meet both verify's rules."""
    numbers = lambda version: [int(part) for part in version.split(".")]
    exact = [numbers(each["version"]) for each in (first, second) if "version" in each]
    least = [numbers(each["atLeast"]) for each in (first, second) if "atLeast" in each]
    if len(exact) == 2: return all(left == right for left, right in zip(*exact))
    return not exact or not least or exact[0] >= least[0][:len(exact[0])]


def conflicts(snapshot, step):
    """Why no approval lets this step run: another toolchain needs something else in the same place."""
    found = []
    # Where a tool is looked for: its command, and the toolchain's own directories ahead of the login PATH.
    place = lambda verify, item: ((verify.get("command") or [None])[0], item["declaration"].get("paths", []))
    own = next((item for item in snapshot["requirements"] if item["selected"] and item["label"] == step["label"]), None)
    for item in snapshot["requirements"]:
        for name, other in item["declaration"]["tools"].items():
            if item["selected"] and (item["label"], name) == (step["label"], step["tool"]): continue
            owner = f"{item['project']}/{item['label']}/{name}"
            if (step.get("provider") == other.get("provider") == "download" and overlaps(step["directory"], other["directory"])
                    and (step["sha256"].lower(), step["directory"]) != (other["sha256"].lower(), other["directory"])):
                found.append(f"{owner} installs another download in {other['directory']}; use a directory of its own")
            mine, theirs = step.get("verify", {}), other["verify"]
            if (own and mine.get("command") and place(mine, own) == place(theirs, item) and not one_version_meets(mine, theirs)):
                found.append(f"{owner} needs {requirement_summary(other)} of {theirs['command'][0]} in the same place, and this "
                             f"one {requirement_summary(step)}; keep them apart with a download and `paths`")
    return found


def homebrew(env):
    """Homebrew's environment for setup: it updates nothing by itself, and keeps the versions an upgrade replaces, for
    whatever still uses them."""
    return {**env, "NONINTERACTIVE": "1", "HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_INSTALL_CLEANUP": "1"}


def brew(args, env, timeout=120):
    # Homebrew turns its developer mode on for good when `brew linkage` runs without this.
    env = {**homebrew(env), "HOMEBREW_NO_COLOR": "1", "HOMEBREW_NO_ENV_HINTS": "1",
           **({"HOMEBREW_DEVELOPER": "1"} if args[0] == "linkage" else {})}
    return subprocess.run(["brew", *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=timeout)


CHANGE = re.compile(r"(\S+)\s+(\S+)\s+->\s+(\S+)")
# A new package with its version and perhaps its size: "rust 1.100.1 (90MB)".
NEW = re.compile(r"(\S+)\s+(\d\S*)(?:\s+\(.*\))?\s*\Z")


def packages_in(output):
    """The packages that a `brew install --dry-run` would install or change, as {name, from, to, installed, cask}:
    installed says that it replaces an installed one, and cask that Homebrew called it a cask. ValueError for output
    this does not know, which must never read as "nothing changes"."""
    found, verb, cask, understood = {}, None, False, "already installed" in output
    for line in output.splitlines():
        if line.startswith("==> "):
            heading = re.match(r"==> (?:Would )?(\w+) \d+ (formula|dependenc|dependent|cask)", line)
            verb = heading[1].lower() if heading and ("Would " in line or "Reinstalling" in line) else None
            cask = bool(heading) and heading[2] == "cask"
            if verb in ("install", "upgrade", "reinstall", "reinstalling"): understood = True
            elif line.startswith("==> Would "): raise ValueError(f"unknown change: {line[4:]}")
        elif verb in ("upgrade", "reinstall", "reinstalling") and line.strip():
            change, kind = CHANGE.match(line), {"installed": True, "cask": cask}
            if change: found[change[1]] = {"name": change[1], "from": change[2], "to": change[3], **kind}
            elif "->" in line: raise ValueError(f"unknown change: {line}")
            else:  # Names alone, as for casks and rebuilt dependents.
                for name in re.split(r"[\s,]+", line.strip()): found[name] = {"name": name, "from": None, "to": None, **kind}
        elif verb == "install" and line.strip():
            new, kind = NEW.match(line), {"from": None, "installed": False, "cask": cask}
            if new: found.setdefault(new[1], {"name": new[1], "to": new[2], **kind})
            else:  # Names alone, as for casks and what they depend on.
                for name in re.split(r"[\s,]+", line.strip()): found.setdefault(name, {"name": name, "to": None, **kind})
    if not understood: raise ValueError(output.strip().splitlines()[-1] if output.strip() else "no answer")
    return list(found.values())


def upgrades_in(output):
    """The installed packages that a `brew install --dry-run` would change, as {name, from, to}."""
    return [{key: package[key] for key in ("name", "from", "to")} for package in packages_in(output) if package["installed"]]


def dry_run(step, env, run):
    done = run(step["argv"][1:2] + ["--dry-run"] + step["argv"][2:], env)
    if done.returncode: raise ValueError((done.stderr or done.stdout).strip() or f"it exited {done.returncode}")
    return done.stdout + "\n" + done.stderr


def downloads(step, env, *, run=brew):
    """What installing this Homebrew step would download, as the arguments that name it to `brew fetch` and
    `brew --cache`: a list for each kind of package. ValueError where Homebrew does not say."""
    try: packages = packages_in(dry_run(step, env, run))
    except (OSError, subprocess.SubprocessError) as error: raise ValueError(str(error)) from error
    casks = [package["name"] for package in packages if package["cask"]]
    others = [package["name"] for package in packages if not package["cask"]]
    # A cask may depend on a cask or a formula, and Homebrew does not say which.
    kind = ["--formula"] if step["provider"] == "brew" else []
    return [[*option, *names] for option, names in ((["--cask"], casks), (kind, others)) if names]


def cached(selections, env, *, run=brew):
    """Where Homebrew keeps the downloads that selections (downloads) name. A path names the version it is for."""
    found = []
    for names in selections:
        try: done = run(["--cache", *names], env)
        except (OSError, subprocess.SubprocessError) as error: raise ValueError(str(error)) from error
        paths = [line for line in done.stdout.splitlines() if line.startswith("/")]
        if done.returncode or len(paths) != sum(not name.startswith("--") for name in names):
            raise ValueError(f"Homebrew did not say where it keeps {', '.join(names)}: {done.stderr.strip()}")
        found += paths
    return found


def unfetched(step, env, files, *, run=brew):
    """What installing this Homebrew step now would still download, though files were fetched for it."""
    return [os.path.basename(path) for path in cached(downloads(step, env, run=run), env, run=run)
            if path not in files or not os.path.exists(path)]


def preview(step, env, *, run=brew):
    """The packages that installing this Homebrew step would upgrade, and the installed ones that depend on those."""
    try:
        upgrades = upgrades_in(dry_run(step, env, run))
        names, dependents = [package["name"] for package in upgrades if step["provider"] == "brew"], set()
        # One at a time, since Homebrew answers for several only what uses them all.
        with ThreadPoolExecutor(4) as pool:
            for name, uses in zip(names, pool.map(lambda name: run(["uses", "--installed", "--recursive", "--formula", name], env), names)):
                if uses.returncode: raise ValueError(f"cannot list what uses {name}")
                dependents.update(uses.stdout.split())
        return upgrades, sorted(dependents - {package["name"] for package in upgrades})
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(f"Homebrew did not say what it would change: {error}") from error


def approval(snapshot, step, env, *, run=brew):
    """What the operator has to approve before this step runs, or None: {tool, reasons, upgrades, dependents}."""
    reasons, upgrades, dependents = [], [], []
    if step["provider"] in ("command", "script"):
        reasons.append("what it changes cannot be known beforehand")
    if step["provider"] in HOMEBREW:
        try: upgrades, dependents = preview(step, env, run=run)
        except ValueError as error: reasons.append(str(error))
        if upgrades: reasons.append(UPGRADES)
    # A download adds a directory and replaces nothing.
    if step["provider"] != "download":
        reasons += [f"what a project needs cannot be read, so nothing checks it: {problem}"
                    for problem in snapshot["uncertainties"]]
    return {"tool": f"{step['label']}/{step['tool']}", "reasons": reasons, "upgrades": upgrades,
            "dependents": dependents} if reasons else None


def own_python(plan, asked):
    """Why a step on the Mac that the command itself runs on is refused whatever is approved, or None: it would replace
    the Homebrew Python that runs setup there, under setup and every Queuekeeper worker."""
    parts = Path(sys.executable).resolve().parts
    if plan.get("host") != "here" or not asked or "Cellar" not in parts[:-1]: return None
    formula = parts[parts.index("Cellar") + 1]
    if not any(package["name"].rpartition("/")[2] == formula for package in asked["upgrades"]): return None
    return (f"it would replace Homebrew's {formula}, which runs this setup. Run setup for this Mac from another Mac, or run "
            f"`brew upgrade {formula}` yourself while no Queuekeeper command runs here, then repeat setup")


# Has Homebrew fetch afresh what it knows of its packages, though it updates nothing else by itself: an upgrade must
# find the same current version on each Mac.
FRESH = {"HOMEBREW_FORCE_API_AUTO_UPDATE": "1"}


def search_path(entry, env):
    return list(dict.fromkeys([os.path.expanduser(path) for path in entry.get("paths", [])]
                              + env.get("PATH", os.defpath).split(os.pathsep)))


def hidden(step, ran, env, *, run=brew):
    """The copy of a Homebrew step's command that runs, from ran, in place of the one in Homebrew's package, as
    {"ran", "copy"}, or None. env has the toolchain's PATH. Before Homebrew has the package, its copy is where Homebrew
    would link it."""
    command = step["verify"].get("command")
    if not command or not ran: return None
    done = run(["--prefix"], env)
    if done.returncode or not done.stdout.startswith("/"): raise ValueError("Homebrew did not say where it installs")
    prefix, name = Path(done.stdout.strip()), Path(command[0]).name
    keg = prefix / "opt" / step["package"].rpartition("/")[2]
    if keg.exists():
        copy = next((path for folder in ("bin", "sbin", "libexec/bin") if (path := keg / folder / name).exists()), None)
        if copy is None or Path(ran).resolve() == copy.resolve() or keg.resolve() in Path(ran).resolve().parents: return None
        return {"ran": ran, "copy": str(copy)}
    copy, folders = prefix / "bin" / name, env["PATH"].split(os.pathsep)
    where = [folders.index(str(path.parent)) if str(path.parent) in folders else len(folders) for path in (Path(ran), copy)]
    return {"ran": ran, "copy": str(copy)} if where[0] < where[1] else None


def hiding(found):
    """hidden()'s answer in words."""
    return (f"{found['ran']} runs in place of Homebrew's {found['copy']}. Remove or rename it, or list "
            f"{os.path.dirname(found['copy'])} in the toolchain's `paths`")


def versions_of(step, env, *, run=brew):
    """(Homebrew's current version of a step's package, the installed one or None), without Homebrew's own revision."""
    cask = step["provider"] == "brew-cask"
    try:
        found = json.loads(run(["info", "--json=v2", "--cask" if cask else "--formula", step["package"]], env).stdout)
        [package] = found["casks" if cask else "formulae"]
        current = package["version"] if cask else package["versions"]["stable"]
        installed = package["installed"] if cask else package["linked_keg"] or next(
            (each["version"] for each in reversed(package["installed"])), None)
        return current, installed and re.sub(r"_\d+\Z", "", installed)
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Homebrew did not say which version of {step['package']} is current") from error


def upgrades(plan, paths, env, *, run=brew):
    """What bringing the Homebrew tools paths, {LABEL/TOOL: the path it runs from}, to Homebrew's current version would
    change on this Mac: {LABEL/TOOL: {"refused": [why it must not, or cannot be known], "current", "installed",
    "packages": packages_in()'s, "asked": approval()'s, "hidden": hidden()'s}}. It installs nothing."""
    snapshot, env, answers = discover(plan, env), {**env, **FRESH}, {}
    for step in plan["steps"]:
        own = f"{step['label']}/{step['tool']}"
        if own not in paths: continue
        configured = {**env, "PATH": os.pathsep.join(search_path(plan["toolchains"][step["label"]], env))}
        refused = conflicts(snapshot, step)
        try:
            # First, since only an install has Homebrew fetch what is current.
            packages = packages_in(dry_run(step, configured, run))
            current, installed = versions_of(step, configured, run=run)
            asked = approval(snapshot, step, configured, run=run)
            if own_change := own_python(plan, asked): refused.append(own_change)
            answers[own] = {"refused": refused, "current": current, "installed": installed, "packages": packages,
                            "asked": asked, "hidden": hidden(step, paths[own], configured, run=run)}
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            answers[own] = {"refused": [*refused, f"what Homebrew would change is unknown: {error}"]}
    return answers


def changes(packages):
    return ", ".join(f"{each['name']} {each['from']} -> {each['to']}" if each["from"] else each["name"] for each in packages)


def explain(asked):
    """An approval's reasons in one line."""
    said = "; ".join(asked["reasons"])
    if asked["upgrades"]: said += f": {changes(asked['upgrades'])}"
    if asked["dependents"]: said += f". Installed packages that use them: {', '.join(asked['dependents'])}"
    return said


def last_readings(plan, env, *, home=None):
    """The last check kept here of each planned toolchain, only when it checked this very declaration."""
    folder = record_folder(env, Path.home() if home is None else Path(home))
    readings = {}
    for path in sorted(folder.glob("*.json")):
        try:
            record = json.loads(path.read_text())
            label = record["label"]
            if (record["project"] == plan["project"] and label in plan["toolchains"]
                    and record.get("declarationSHA256") == digest_of(plan["toolchains"][label])):
                readings[label] = {"checkedAt": time.strftime("%Y-%m-%d %H:%M", time.localtime(record["checkedAt"])),
                                   "tools": {name: check["verdict"] for name, check in record["tools"].items()}}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return readings


def installed(env, run=brew):
    """Every installed formula's versions, or {} where Homebrew cannot say."""
    try: done = run(["list", "--formula", "--versions"], env)
    except (OSError, subprocess.SubprocessError): return {}
    return {line.split()[0]: line.split()[1:] for line in done.stdout.splitlines() if line.strip()}


def missing_libraries(output):
    """What a `brew linkage --test` of one package says it cannot find. Its exit status says less: it also fails for a
    dependency that a formula merely leaves undeclared, as node's does, and then a break would look like no change."""
    found, taken = [], False
    for line in output.splitlines():
        if line.strip() and not line.startswith(" "): taken = line.startswith(("Missing libraries", "Broken dependencies"))
        elif taken and line.strip(): found.append(line.strip())
    return found


def linked(packages, env, run=brew):
    """The libraries that each installed package is linked with and cannot find."""
    if not packages: return {}
    found = {}
    try:
        if len(packages) > 1:
            parts = re.split(r"^==> Checking (\S+) linkage$", run(["linkage", "--test", *packages], env, timeout=600).stdout,
                             flags=re.MULTILINE)
            found = {name: missing_libraries(part) for name, part in zip(parts[1::2], parts[2::2])}
        # Any that Homebrew did not head by its name is asked about alone, so that none passes for want of a heading.
        for name in packages:
            if name not in found: found[name] = missing_libraries(run(["linkage", "--test", name], env, timeout=600).stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def state(snapshot, env, verify_each, packages=(), *, run=brew):
    """What works on this Mac now, checked afresh: {(project, label, tool): reading} for each toolchain by its own
    paths, with the installed Homebrew packages and the libraries that those named, and the common ones, cannot find."""
    tools = {(item["project"], item["label"], name): reading
             for item in [*snapshot["requirements"], COMMON]
             for name, reading in verify_each({item["label"]: item["declaration"]}, env)[item["label"]].items()}
    versions = installed(env, run)
    names = sorted({name for name in [*packages, *snapshot["common"]] if name in versions})
    return {"tools": tools, "versions": versions, "linked": linked(names, env, run), "asked": list(packages)}


def broken(before, after):
    """What passed before and no longer does, each named with its version before and after where that is known."""
    found = []
    for key, reading in after["tools"].items():
        was = before["tools"].get(key, {})
        if was.get("verdict") == "ok" and reading["verdict"] != "ok":
            found.append({"name": "/".join(key), "verdict": reading["verdict"], "path": reading.get("path", was.get("path")),
                          "from": was.get("version"), "to": reading.get("version")})
    for name, missing in after["linked"].items():
        lost = [library for library in missing if library not in before["linked"].get(name, missing)]
        if lost:
            versions = [" ".join(each["versions"].get(name, [])) or None for each in (before, after)]
            found.append({"name": f"Homebrew's {name}", "verdict": f"cannot find {', '.join(lost)}", "path": None,
                          "from": versions[0], "to": versions[1]})
    return found


def changed(before, after):
    """The Homebrew packages that were installed before and have other versions now."""
    return [{"name": name, "from": " ".join(old), "to": " ".join(new)} for name, old in before["versions"].items()
            if after["versions"] and (new := after["versions"].get(name, ["none"])) != old]


def report(plan, env, *, run=brew):
    snapshot, readings = discover(plan, env), last_readings(plan, env)
    paths = {label: search_path(entry, env) for label, entry in plan["toolchains"].items()}
    requirements = [{"project": item["project"], "revision": item["revision"], "label": item["label"],
                     "tools": {name: requirement_summary(settings) for name, settings in item["declaration"]["tools"].items()}}
                    for item in snapshot["requirements"]]
    refused, approvals = [], []
    for step in plan["steps"]:
        if not step.get("provider"): continue
        own = f"{step['label']}/{step['tool']}"
        refused += [f"{own}: {reason}" for reason in conflicts(snapshot, step)]
        verdict = readings.get(step["label"], {}).get("tools", {}).get(step["tool"])
        # Setup skips a tool that passes, and leaves one with owner actions to the owner.
        if verdict == "ok" or step.get("needs"): continue
        if verdict and step["provider"] == "download" and os.path.lexists(os.path.expanduser(step["directory"])):
            refused.append(f"{own}: {step['directory']} exists, though the tool does not pass; setup replaces no "
                           "directory, so inspect it, then move it away")
        asked = approval(snapshot, step, env, run=run)
        if own_change := own_python(plan, asked): refused.append(f"{own}: {own_change}")
        elif asked: approvals.append(asked)
    return {"requirements": requirements, "uncertainties": snapshot["uncertainties"], "conflicts": refused,
            "approvals": approvals, "lastChecks": readings, "effectivePaths": paths}


def linked_python(env):
    """Whether the active python3 belongs to an installed, supported Homebrew keg.

    After the python alias moves, the formula that supplies bin/python3 may still be the previous one.
    Check that exact keg before treating the implicit prerequisite as satisfied.
    """
    python = shutil.which("python3", path=env.get("PATH"))
    if not python: return False
    try:
        prefix, cellar = brew(["--prefix"], env), brew(["--cellar"], env)
        if prefix.returncode or cellar.returncode or not prefix.stdout.strip() or not cellar.stdout.strip(): return False
        path = Path(python)
        if not path.is_relative_to(prefix.stdout.strip()): return False
        name, version, *_ = path.resolve().relative_to(Path(cellar.stdout.strip()).resolve()).parts
        if not re.fullmatch(r"python@3\.\d+", name): return False
        info = brew(["info", "--json=v2", name], env)
        if info.returncode: return False
        formula = json.loads(info.stdout)["formulae"][0]
        if formula["name"] != name or not any(keg["version"] == version for keg in formula["installed"]): return False
        return subprocess.run([python, "-c", "import sys; sys.exit(sys.version_info < (3, 14))"],
                              env=env, timeout=15, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
    except (OSError, ValueError, TypeError, IndexError, KeyError, subprocess.SubprocessError):
        return False


def common_tools(formulae, approved, *, explicit_python=False):
    """Run under the setup lock, using the system Python until Homebrew's is in place."""
    env = {**homebrew(os.environ), "HOMEBREW_NO_INSTALL_UPGRADE": "1"}
    missing = []
    for name in formulae:
        info = brew(["info", "--json=v2", name], env)
        try:
            if info.returncode: raise ValueError(info.stderr.strip())
            present = json.loads(info.stdout)["formulae"][0]["installed"]
            if not isinstance(present, list): raise ValueError("missing Homebrew inventory")
        except (ValueError, TypeError, IndexError, KeyError) as error:
            sys.exit(f"setup: cannot check {name}, nothing installed: {error}")
        if name == "python" and not present and not explicit_python and linked_python(env):
            print("setup: python present through the active Homebrew python3", flush=True)
            continue
        print(f"setup: {name} {'present' if present else 'absent'}", flush=True)
        if not present: missing.append(name)
    if not missing: return 0
    command = ["brew", "install", *missing]
    try:
        changes = upgrades_in(dry_run({"argv": command}, env, brew))
        if changes and not approved:
            packages = ", ".join(change["name"] for change in changes)
            sys.exit(f"setup: installing {' '.join(missing)} would change {packages}. Review before using {APPROVE}.")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        sys.exit(f"setup: Homebrew could not preview the install: {error}")
    print(f"setup: {' '.join(command)}", flush=True)
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    if "linkedPython" in request: sys.exit(not linked_python(os.environ))
    if "common" in request:
        sys.exit(common_tools(request["common"], request["approved"], explicit_python=request["explicitPython"]))
    print(json.dumps(upgrades(request["plan"], request["upgrade"], os.environ) if "upgrade" in request
                     else report(request["plan"], os.environ)))
