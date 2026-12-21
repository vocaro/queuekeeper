"""Checks on Xcode's default DerivedData before qk disk can discard it."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from queuekeeper import disk
from . import app_builds

APP_STORE = "Library/Application Support/queuekeeper/apps"


def state(path):
    """Walk without resolving links. Only a missing component proves absence."""
    if not path.is_absolute() or ".." in path.parts: return "unknown"
    current = Path(path.anchor)
    try:
        for name in path.parts[1:]:
            current /= name
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode): return "unknown"
    except FileNotFoundError: return "missing"
    except OSError: return "unknown"
    return "present"


def workspace_state(host, workspace):
    """None outside the inventory. Match names before probing anything the plist names."""
    if not isinstance(workspace, str) or not workspace.startswith("/") or "\0" in workspace: return None
    path = Path(disk.canonical(workspace))
    if ".." in Path(workspace).parts or path.is_relative_to(host.home / "Documents"): return None
    if disk.project_workspace(host, path): return state(path)

    support = host.home / "Library/Application Support"
    codex = host.home / ".codex/worktrees"
    if path.is_relative_to(codex):
        parts = path.relative_to(codex).parts
        if len(parts) < 3: return None
        name = parts[1]
    else:
        for root in (host.home / APP_STORE, support / app_builds.OLD_STORE):
            if path.is_relative_to(root):
                parts = path.relative_to(root).parts
                if len(parts) < 3 or parts[1] != "source": return None
                name = parts[0]
                break
        else: return None
    if path.suffix not in (".xcodeproj", ".xcworkspace") and path.name != "Package.swift": return None
    project = host.development / name
    if (state(project) != "present" or not (project / ".git").is_dir(follow_symlinks=False)
            or not (project / "queuekeeper.json").is_file(follow_symlinks=False)): return None
    return state(path)


def busy(run, path):
    """Only request matching PIDs. Our open directory is a positive control for lsof."""
    try:
        # Every Xcode folder ends with a unique 28-letter suffix. Match it even in arguments
        # containing spaces, with another spelling of the home folder or a relative path.
        args = run(["pgrep", "-aif", path.name[-28:]], capture_output=True, text=True, timeout=120)
        if args.returncode == 0: return "a process names the DerivedData folder"
        if args.returncode != 1 or args.stderr: return "could not check process arguments"
        descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = run(["lsof", "-nP", "-t", "+w", "+D", str(path)],
                         capture_output=True, text=True, timeout=600)
        finally:
            os.close(descriptor)
        pids = set(opened.stdout.split())
        # macOS lsof returns 1 when any name in +D is unmatched, even when our open
        # directory matched. Require that match and a scan with no warnings.
        if opened.returncode not in (0, 1) or opened.stderr or str(os.getpid()) not in pids:
            return "could not verify open files"
        if len(pids) > 1: return "a process has an open file or working directory inside"
    except (OSError, subprocess.SubprocessError):
        return "could not verify process use"
    return None


def clean_checkout(run, checkout, revision):
    """Check a SwiftPM clone without refreshing its index or trusting hooks, filters or external object stores."""
    metadata = checkout / ".git"
    if not re.fullmatch("[0-9a-f]{40}", revision) or (metadata / "HEAD").read_text().strip() != revision:
        return False
    if any((metadata / name).exists() for name in ("commondir", "worktrees", "config.worktree", "index.lock")):
        return False
    alternates = metadata / "objects/info/alternates"
    if alternates.exists():
        objects = Path(alternates.read_text().strip())
        if (objects.parent.parent != checkout.parent.parent / "repositories" or objects.name != "objects"
                or state(objects) != "present" or (objects / "info/alternates").exists()): return False

    env = dict(disk.git_environment(), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    def read(*args):
        result = run(["git", *args], capture_output=True, text=True, timeout=120, env=env, check=True)
        if result.returncode or result.stderr: raise ValueError("Git could not verify the checkout")
        return result.stdout

    keys = read("config", "--no-includes", "--file", str(metadata / "config"), "--name-only", "--list")
    if any(not key.startswith(("remote.", "branch.")) and key not in {
            "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
            "core.ignorecase", "core.precomposeunicode", "core.symlinks", "core.fsmonitor", "core.longpaths"}
           for key in keys.splitlines()): return False
    options = ["-C", str(checkout), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    # An index flag can hide local edits from status. Reject submodules too, whose state
    # cannot be proven from the enclosing checkout's index.
    files = read(*options, "ls-files", "-v", "--stage", "-z")
    if any(not entry.startswith(("H 100644 ", "H 100755 ", "H 120000 ")) for entry in files.split("\0") if entry):
        return False
    if read(*options, "status", "--porcelain", "--untracked-files=all", "--ignored", "--ignore-submodules=all"):
        return False
    if read(*options, "for-each-ref", "refs/stash"): return False
    return not read(*options, "rev-list", "-1", "--branches", "--not", "--remotes")


def dependency_risk(run, path):
    """Only unmodified SwiftPM checkouts at the recorded revisions may go with the cache."""
    packages = path / "SourcePackages"
    checkouts = packages / "checkouts"
    def failed(error):
        raise error
    try:
        clones = []
        for folder, directories, files in path.walk(on_error=failed):
            if any(name.casefold() == ".git" and name != ".git" for name in files + directories):
                return "ambiguous repository metadata"
            if ".git" in files or (".git" in directories and folder.parent != checkouts):
                return "contains another working tree"
            if folder == checkouts and files: return "unexpected files among dependency checkouts"
            if folder.parent == checkouts:
                if ".git" not in directories: return "unrecognized dependency checkout"
                clones.append(folder)
            # Git metadata and SwiftPM's checkout roots must not redirect these checks.
            relative = folder.relative_to(path).parts
            if ".git" in relative or relative[:2] == ("SourcePackages", "repositories") or folder in (path, packages):
                if any(not (folder / name).is_file(follow_symlinks=False) for name in files):
                    return "linked or irregular cache metadata"
        if clones:
            records = json.loads((packages / "workspace-state.json").read_text())["object"]["dependencies"]
            revisions = {entry["subpath"]: entry["state"]["checkoutState"]["revision"] for entry in records
                         if entry["state"]["name"] == "sourceControlCheckout"}
            for checkout in clones:
                if not clean_checkout(run, checkout, revisions[checkout.name]):
                    return f"dependency checkout {checkout.name} changed or could not be verified"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return "could not verify dependency checkouts"
    return None
