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

from . import config, git_state, offload_host, remote, toolchain_install, toolchain_plan, toolchain_safety, toolchains, worktree_ownership
from .placement import lane_needs, settings_reading

BY_HAND = ("Xcode and its Metal Toolchain, simulator runtimes, a GitHub token, keychains, plugin folders and power "
           "settings (\"Adding a Mac\" in the user guide)")


# Why a Mac's settings exclude a lane that setup has not seen pass there. Setup lifts only an exclusion that says this.
UNTRIED = "it has not passed there yet: `qk farm setup` tries it"


def known():
    """(the landed configuration of each project with a main checkout here, freshly fetched, by name; what is wrong with
    the others). Each is {"root", "revision", "toolchains", "lanes"}, its lanes with the project's labels given."""
    found, problems, roots = {}, [], toolchain_plan.checkouts()
    fetch = lambda root: git_state.git(root, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    with ThreadPoolExecutor(8) as pool: fetches = list(pool.map(fetch, roots))
    for root, fetched in zip(roots, fetches):
        commit = git_state.git(root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        source = git_state.git(root, "show", f"{commit}:queuekeeper.json") if commit else None
        if not source: continue  # no Queuekeeper project
        if fetched is None: problems.append(f"{root.name}: its main could not be fetched, so this is what it had landed before")
        try:
            declared = json.loads(source)
            tools, lanes = declared.get("toolchains", {}), declared.get("lanes", {})
            toolchains.validate(tools)
            config.project_labels_given(declared.get("labels", []), lanes)
            config.toolchains_apart(tools, lanes)
            found[declared["name"]] = {"root": root, "revision": commit, "toolchains": tools, "lanes": lanes}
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


def main(name, projects_named=(), labels=(), *, approved=False):
    host = remote.farm.find(name)["ssh"]
    mac = remote.called(host)
    install = bool(projects_named or labels)
    if approved and not install:
        raise ValueError(f"{toolchain_safety.APPROVE} goes with an install: name what to install with --project or --toolchain")
    projects, problems = known()
    wanted = chosen(projects, projects_named, labels)
    print(f"{mac}: {'installing for' if install else 'plan for'} {', '.join(wanted) or 'no project, as none declares a toolchain'}")
    for problem in problems: print(f"  problem: {problem}")
    print("\nTools every project's gates use:", flush=True)
    common = remote.setup(host, [], [], True)
    if common: print(f"  To install them: `{shlex.join(['qk', 'remote', 'setup', '--host', mac])}`")
    show_zsh_lines(host)
    failed, stopped, waiting = [], None, {}
    if install:
        before = remote.capacity_there(host)
        if why := settings_reading(before): raise ValueError(f"{mac}'s settings cannot be read, so nothing was installed: {why}")
    for project, wants in wanted.items():
        print(flush=True)
        root, revision = projects[project]["root"], projects[project]["revision"]
        report, lanes = {}, []
        try:
            if install:
                # Before the tools pass, so that no lane goes there untried. An install that stops leaves this in place.
                lanes = untried(host, project, projects[project], wants, before)
                for lane in lanes: remote.exclude(host, "lanes", f"{project}/{lane}", UNTRIED)
            status = (toolchain_install.install(root, host, wants, revision, approved=approved, kept=report) if install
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
    try: reading = remote.capacity_there(host)
    except remote.Unavailable as error: reading = str(error)
    takes(host, projects, reading)
    if waiting:
        print(f"\nKept off {mac} until they pass there:")
        for lane, why in waiting.items(): print(f"  {lane}: {why}")
        print("Repair the Mac and run the same command again, which tries them again, or give your own reason to keep one "
              f"off: `qk farm exclude {mac} --lane {next(iter(waiting))} --reason WHY`")
    if failed:
        print(f"\nNeeds you: {', '.join(failed)}, for the reasons above."
              + (f" Setup stopped at {stopped}, since an install broke a tool of another project." if stopped else ""))
    print(f"\nNot checked here, and done by hand on {mac}: {BY_HAND}.")
    if install: print("To go on, run the same command again: it skips what passes its check.")
    elif wanted:
        print("Nothing was installed. To install, name projects or toolchains: "
              f"`{shlex.join(['qk', 'farm', 'setup', mac, '--project', next(iter(wanted))])}`")
    return 1 if failed or problems or install and common else 0
