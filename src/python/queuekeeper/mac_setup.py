"""`qk farm setup NAME`: what a farm Mac needs for every project this Mac knows, and the install for those named.

It runs `qk remote setup` for one project after another, so a repeat goes on where it stopped: a tool that passes its
check is skipped. By itself it only plans. An install then tries each lane that the Mac could not take before, once on
landed main, and an exclusion in the Mac's settings keeps the lane off it until it has passed. It ends with what the
Mac can take now, from fresh checks, since a Mac that passes a toolchain's check needs no setting that says so
(vocaro/queuekeeper#706).
"""
from concurrent.futures import ThreadPoolExecutor
import json
import shlex
import subprocess
import sys

from . import checkout, config, farm, git_state, offload_host, plugins, remote, toolchain_install, toolchain_plan
from . import toolchain_safety, toolchains, worktree_ownership
from .placement import lane_needs, settings_reading

BY_HAND = ("Xcode and its Metal Toolchain, simulator runtimes, a GitHub token and keychains "
           "(\"Setting up a Mac\" in the user guide)")


# Why a Mac's settings exclude a lane that setup has not seen pass there. Setup lifts only an exclusion that says this.
UNTRIED = "it has not passed there yet: `qk farm setup` tries it"


def known():
    """(the landed configuration of each project with a main checkout here, freshly fetched, by name; what is wrong with
    the others). Each is {"root", "revision", "toolchains", "lanes", "plugins", "siblings"}, with the project's labels given."""
    found, problems, roots = {}, [], toolchain_plan.checkouts()
    fetch = lambda root: git_state.git(root, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    with ThreadPoolExecutor(8) as pool: fetches = list(pool.map(fetch, roots))
    for root, fetched in zip(roots, fetches):
        commit = git_state.git(root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        source = git_state.git(root, "show", f"{commit}:queuekeeper.json") if commit else None
        if source is None:
            if fetched is None and (root / config.FILE).is_file():
                problems.append(f"{root.name}: cannot fetch its landed configuration")
            continue
        if fetched is None: problems.append(f"{root.name}: its main could not be fetched, so this is what it had landed before")
        try:
            declared = json.loads(source)
            tools, lanes = declared.get("toolchains", {}), declared.get("lanes", {})
            toolchains.validate(tools)
            config.project_labels_given(declared.get("labels", []), lanes)
            config.toolchains_apart(tools, lanes)
            if declared["name"] in found:
                problems.append(f"{root.name}: more than one checkout declares {declared['name']}")
                continue
            found[declared["name"]] = {"root": root, "revision": commit, "toolchains": tools, "lanes": lanes,
                                       "plugins": config.plugins(declared.get("plugins", [])),
                                       "siblings": list(config.with_further_siblings(root, config.siblings_in(declared)))}
        except (ValueError, KeyError, AttributeError, TypeError) as error:
            problems.append(f"{root.name}: its landed queuekeeper.json cannot be read: {error}")
    return found, problems


def chosen(projects, names, labels):
    """{project: the toolchains to install for it}: all of each project named, and those named by label in the projects
    named, or in every project when none is."""
    for name in names:
        if name not in projects: raise ValueError(f"No project {name} is known here; known: {', '.join(sorted(projects))}")
    found = {}
    for name in names or projects:
        wanted = [label for label in projects[name]["toolchains"] if not labels or label in labels]
        if wanted: found[name] = wanted
    absent = [label for label in labels if not any(label in wanted for wanted in found.values())]
    if absent: raise ValueError(f"No landed declaration of {', '.join(absent)} in {', '.join(names) or 'any known project'}")
    return found


def siblings_of(projects, names):
    """The folders beside the projects of names that they load from, each once, as remote.sibling_sources gives them."""
    found = {}
    for name in names:
        wanted = [folder for folder in projects[name].get("siblings", ()) if folder not in found]
        for source in remote.sibling_sources(projects[name]["root"], wanted) if wanted else ():
            found[source[0]] = source
    return list(found.values())


def lanes_of(project):
    """The lanes of project that placement may give another Mac, by name."""
    return {lane: settings for lane, settings in project["lanes"].items()
            if isinstance(settings, dict) and not config.unadmitted(settings) and not settings.get("here")
            and "isolation" not in settings}


def declines(reading, mac, project, lane):
    """Why the settings of the Mac read as reading keep lane off it, whatever its tools, or None."""
    settings = project["lanes"][lane]
    return remote.unfit(reading, mac, **{**lane_needs(project["lanes"], lane), "whole_host": bool(settings.get("wholeHost")),
                                         "exclusive": settings.get("resource") == "exclusive"})


def check(host, name, project, labels):
    """Why the Mac fails a fresh check of project's toolchains labels, or None."""
    return remote.toolchain_refusal(host, {"name": name, "toolchains": project["toolchains"]}, labels,
                                    revision=project["revision"])


def untried(host, name, project, wants, reading):
    """The lanes to try once wants are installed: each that needs one of them and that the Mac could take but for its
    tools, or that an earlier setup left untried. A group goes there once its lanes may, so it needs no trial."""
    excluded, refused, found = reading.get("excludes", {}).get("lanes", {}), {}, []
    for lane, settings in lanes_of(project).items():
        needs = config.needed_toolchains(project["lanes"], lane)
        if "parallel" in settings or settings.get("devices") or not set(needs) & set(wants): continue
        if offload_host.excluded(reading, name, needs) or declines(reading, remote.called(host), project, lane): continue
        said = excluded.get(f"{name}/{lane}")
        if said is None:
            if needs not in refused: refused[needs] = check(host, name, project, list(needs))
            if refused[needs] is None: continue
        elif said != UNTRIED: continue
        found.append(lane)
    return found


def tried(host, name, project, lanes):
    """Run each of lanes once on the Mac, from a worktree of what project has landed, and let the Mac take those that
    pass. Returns {each other lane: why}."""
    mac, left = remote.called(host), {}
    if why := check(host, name, project, list(dict.fromkeys(
            label for lane in lanes for label in config.needed_toolchains(project["lanes"], lane)))):
        return dict.fromkeys(lanes, f"not tried: {why}")
    with worktree_ownership.scratch(project["root"], project["revision"], "setup", "qk farm setup tries lanes from it",
                                    project["root"].name) as worktree:
        for lane in lanes:
            print(f"\nTrying {name}'s {lane} on {mac}, on landed main {project['revision'][:12]}", flush=True)
            status = subprocess.run([sys.executable, str(config.TOOLKIT_ROOT / "bin/qk"), "--project", str(worktree),
                                     "remote", "run", "--host", mac, lane]).returncode
            if status: left[lane] = f"its trial ended with exit {status}"
            else: remote.exclude(host, "lanes", f"{name}/{lane}", None)
    return left


def takes(host, projects, reading):
    """Print which work of each project the Mac read as reading takes now, by fresh checks."""
    mac = remote.called(host)
    if why := settings_reading(reading):
        print(f"\nWhat {mac} can take is unknown: {why}")
        return
    print(f"\nWork {mac} can take now:")
    for name, project in sorted(projects.items()):
        lanes = lanes_of(project)
        failures, refused = {}, {}
        for label in project["toolchains"]:
            failures[label] = offload_host.excluded(reading, name, [label]) or check(host, name, project, [label])
        for lane, settings in lanes.items():
            reason = offload_host.excluded(reading, name, lanes=[lane, *settings.get("parallel", [])]) \
                or declines(reading, mac, project, lane) or next(
                (failures[label] for label in config.needed_toolchains(project["lanes"], lane) if failures[label]), None)
            if reason: refused.setdefault(str(reason), []).append(lane)
        if not lanes: continue
        left = len(lanes) - sum(map(len, refused.values()))
        print(f"  {name}: {'every lane' if not refused else 'no lane' if not left else f'{left} of {len(lanes)} lanes'}")
        for reason, held in refused.items(): print(f"    not {', '.join(held)}: {reason}")


ZSH_EFFECT = ("They also change your own terminals and zsh scripts there: a pattern that matches no file is passed on as it "
              "is, instead of stopping the command, and `time` prints its times on three lines, as in bash.")


def show_zsh_lines(host):
    """Print the ~/.zshenv lines the Mac lacks: advice, so nothing here fails the setup."""
    mac = remote.called(host)
    print("\nzsh settings that keep agents' commands from hanging:")
    try: lacks = remote.zsh_lines(host)
    except (ValueError, remote.Unavailable) as error: return print(f"  not known: {error}")
    if lacks is None: return print("  not known: the account's shell is not zsh, or zsh did not answer")
    if not lacks: return print("  in place")
    print(f"  missing from ~/.zshenv on {mac}:")
    for line in lacks: print(f"    {line}")
    print(f"  {ZSH_EFFECT}\n  To add them: `{shlex.join(['qk', 'farm', 'setup', mac, '--zsh-lines'])}`")


def add_zsh_lines(name):
    host = None if name.lower() in remote.farm.THIS_MAC else remote.farm.find(name)["ssh"]
    mac = remote.called(host) if host else "this Mac"
    added = remote.zsh_lines(host, add=True)
    if not added: print(f"zsh on {mac} has these settings already; nothing was changed")
    else:
        print(f"Added to ~/.zshenv on {mac}:")
        for line in added: print(f"  {line}")
        print(f"{ZSH_EFFECT} To undo it, delete the lines.")
    return 0


def platform_tools(projects):
    """Only load platform packages shipped with this toolkit. A project's own plugin must never run here."""
    components = checkout.components()
    wanted = set()
    for project in projects.values():
        for entry in project.get("plugins", []):
            if isinstance(entry, dict) and "path" in entry: continue
            name = entry.get("module") if isinstance(entry, dict) else entry
            if name in components: wanted.add(name)
    if wanted:
        # The launcher activates the workspace. Check dependencies too, before importing any module.
        pending, seen = list(wanted), set()
        while pending:
            name = pending.pop()
            if name in seen: continue
            seen.add(name)
            component = components[name]
            if checkout.import_paths(name) != [(checkout.ROOT / component["source"]).resolve()]:
                raise ValueError(f"{name} must come from this Queuekeeper checkout for farm setup")
            pending.extend(component.get("requires", ()))
        plugins.load(sorted(wanted))


def inspect_mac(host):
    if not farm.DESTINATION.fullmatch(host) or host.lower() in farm.RESERVED:
        raise ValueError(f"{host!r} is not an SSH destination for a new Mac")
    offload_host.environment_operator()
    here = offload_host.hardware_id()
    if not here: raise ValueError("cannot identify this Mac, so setup cannot add another")
    return here, remote.join(host, inspect=True)


def ac_power(host, identity, *, plan):
    request = {"farmPower": {"expected": identity, "apply": not plan}}
    result = remote.ask(host, request, timeout=remote.CENSUS_TIMEOUT)
    if not isinstance(result, dict): raise ValueError(f"{host}: no AC sleep reading")
    if result.get("error"): raise ValueError(f"{host}: {result['error']}")
    previous, current = result.get("previous"), result.get("sleep")
    if (result.get("id") != identity or type(previous) is not int or previous < 0
            or type(current) is not int or current != (previous if plan else 0)):
        raise ValueError(f"{host}: could not verify this Mac's AC sleep timer")
    if previous:
        action = "would disable" if plan else "disabled"
        print(f"{host}: {action} automatic system sleep on AC power (previous timer: {previous} min)")
    else:
        print(f"{host}: automatic system sleep on AC power is already disabled")


def register(host, candidate, here):
    """Both add commands check AC sleep before adopting the receiver's checkouts or offering it work."""
    ac_power(host, candidate["id"], plan=False)
    return farm.add(host, candidate["name"], join=lambda ssh: remote.join(ssh, expected=candidate["id"]), here=here)


def onboard(host, name, projects_named, labels, *, plan, approved):
    """Keep the candidate out of placement until it passes. A retry never resumes an existing Mac."""
    here, found = inspect_mac(host)
    macs = farm.read()
    for mac in macs:
        if mac.get("id") and here != mac["id"] == found.get("id") and mac["ssh"] == host and (
                name is None or name == mac["name"]):
            ac_power(host, mac["id"], plan=plan)
            print(f"Already registered: {farm.line(mac)}. Farm entry unchanged.")
            return 0
        if mac["name"].lower() == host.lower():
            raise ValueError(f"{host} already names a farm Mac, choose another SSH alias")
    candidate = farm.candidate(host, name, found, here, macs)
    projects, problems = known()
    if problems or not projects:
        for problem in problems: print(f"  problem: {problem}")
        if not projects: print("No landed project found. Check QUEUEKEEPER_CHECKOUTS_DIR.")
        print(f"{host} not added: cannot establish which tools are needed.")
        return 1
    wanted = chosen(projects, projects_named, labels)
    platform_tools(projects)
    print(f"Checking {host} before adding it as {candidate['name']}", flush=True)
    status = prepare(host, projects, wanted, [], install=not plan, approved=approved, adding=True,
                     siblings=siblings_of(projects, projects_named or (wanted if labels else projects)))
    if plan:
        ac_power(host, candidate["id"], plan=True)
        print("Plan only. Repeat without --plan to install missing tools, test, configure AC sleep and add the Mac.")
        print(f"Owner steps as needed: {BY_HAND}.")
        return status
    if status:
        print(f"{host} not added. Resolve the reported problems and repeat the same setup command.")
        return status
    trial = next(iter(projects_named or wanted or projects))
    project = projects[trial]
    print(f"Testing admission on {host} with {trial} at {project['revision'][:12]}", flush=True)
    with worktree_ownership.scratch(project["root"], project["revision"], "setup", "qk farm setup tests admission",
                                    project["root"].name) as tree:
        smoke = subprocess.run([sys.executable, str(config.TOOLKIT_ROOT / "bin/qk"), "--project", str(tree),
                                "remote", "admit", "--host", host, "--timeout", "300", "--time-limit", "60",
                                "--", "python3", "--version"])
    if smoke.returncode:
        print(f"{host} not added: the admission trial exited {smoke.returncode}. Repeat setup after fixing it.")
        return 1

    mac, _ = register(host, candidate, here)
    print(f"Added {farm.line(mac)}")
    return 0


def main(name, projects_named=(), labels=(), *, approved=False):
    host = remote.farm.find(name)["ssh"]
    install = bool(projects_named or labels)
    if approved and not install:
        raise ValueError(f"{toolchain_safety.APPROVE} goes with an install: name what to install with --project or --toolchain")
    projects, problems = known()
    wanted = chosen(projects, projects_named, labels)
    return prepare(host, projects, wanted, problems, install=install, approved=approved,
                   siblings=siblings_of(projects, projects_named or (wanted if labels else projects)))


def prepare(host, projects, wanted, problems, *, install, approved, adding=False, siblings=()):
    mac = remote.called(host)
    if adding:
        print(f"{mac}: {'installing' if install else 'plan for'} common tools"
              + (f" and toolchains for {', '.join(wanted)}" if wanted else ""))
    else:
        print(f"{mac}: {'installing for' if install else 'plan for'} {', '.join(wanted) or 'no project, as none declares a toolchain'}")
    for problem in problems: print(f"  problem: {problem}")
    print("\nTools every project's gates use:", flush=True)
    if adding:
        common = remote.setup(host, [], not install, missing_only=True, approved=approved)
        if common and install:
            print("Setup installs missing Homebrew tools. The owner handles platform requirements such as Xcode.")
            print("No project installation or trial started.")
            return 1
    else:
        common = remote.setup(host, [], True)
        if common: print(f"  To install them: `{shlex.join(['qk', 'remote', 'setup', '--host', mac])}`")
        show_zsh_lines(host)
    unplaced = 0
    if siblings:
        # Before any trial: no lane of a project starts on a Mac that lacks a folder the project loads from.
        print("\nFolders beside the projects that they load from:", flush=True)
        unplaced = remote.setup_siblings(host, siblings, install)
        if unplaced and install:
            print("Setup stopped before any project's tools or trials. Resolve what is MISSING and run the same command again.")
            return 1
    failed, stopped, waiting = [], None, {}
    if install:
        before = remote.capacity_there(host)
        if why := settings_reading(before): raise ValueError(f"{mac}'s settings cannot be read, so no toolchains were installed: {why}")
    for project, wants in wanted.items():
        print(flush=True)
        root, revision = projects[project]["root"], projects[project]["revision"]
        report, lanes = {}, []
        try:
            if install:
                # Before the tools pass, so that no lane goes there untried. An install that stops leaves this in place.
                lanes = untried(host, project, projects[project], wants, before)
                for lane in lanes: remote.exclude(host, "lanes", f"{project}/{lane}", UNTRIED)
            status = (toolchain_install.install(root, host, wants, revision, approved=approved, kept=report,
                                                bootstrap=adding) if install
                      else remote.plan_declared_toolchains(root, host, wants, revision))
        except (OSError, ValueError, remote.Unavailable) as error:
            print(f"{project}: {error}", file=sys.stderr)
            status = 1
        if lanes:
            try:
                left = dict.fromkeys(lanes, "not tried, as its tools were not installed") if status else \
                    tried(host, project, projects[project], lanes)
            except (OSError, ValueError, remote.Unavailable, subprocess.SubprocessError) as error:
                left = dict.fromkeys(lanes, f"not tried: {error}")
            waiting.update({f"{project}/{lane}": why for lane, why in left.items()})
            status = status or bool(left)
        if status: failed.append(project)
        if report.get("broken"):
            stopped = project
            break  # The Mac's shared tools are damaged: nothing more is changed until they are repaired.
    if adding and not install: return int(bool(failed or common or unplaced))
    try: reading = remote.capacity_there(host)
    except remote.Unavailable as error: reading = str(error)
    if not adding:
        takes(host, projects, reading)
    elif not failed:
        if why := settings_reading(reading):
            print(f"Cannot verify {mac}'s settings: {why}")
            return 1
        for name, wants in wanted.items():
            if why := check(host, name, projects[name], wants):
                print(f"Final check of {name} failed: {why}")
                return 1
        if remote.setup(host, [], True, missing_only=True): return 1
    if waiting:
        print(f"\nKept off {mac} until they pass there:")
        for lane, why in waiting.items(): print(f"  {lane}: {why}")
        if not adding:
            print("Repair the Mac and run the same command again, which tries them again, or give your own reason to keep one "
                  f"off: `qk farm exclude {mac} --lane {next(iter(waiting))} --reason WHY`")
    if failed:
        print(f"\nNeeds you: {', '.join(failed)}, for the reasons above."
              + (f" Setup stopped at {stopped}, since an install broke a tool of another project." if stopped else ""))
    if adding: return int(bool(failed))
    print(f"\nNot checked here, and done by hand on {mac}: {BY_HAND}.")
    if install: print("To go on, run the same command again: it skips what passes its check.")
    elif wanted:
        print("Nothing was installed. To install, name projects or toolchains: "
              f"`{shlex.join(['qk', 'farm', 'setup', mac, '--project', next(iter(wanted))])}`")
    return 1 if failed or problems or unplaced or install and common else 0
