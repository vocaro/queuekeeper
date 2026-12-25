"""A Queuekeeper that a package manager installed, as Homebrew does (packaging/homebrew/queuekeeper.rb): a folder of one
release's files with no Git history, which an upgrade replaces and deletes (vocaro/queuekeeper#679).

Nothing runs from that folder. A queue's worker and a dispatch to another Mac both need the toolkit as a commit, the
folder may lie inside another repository, as Homebrew's prefix is one whose commit Git then answers with, and an
upgrade would delete the files a worker or a lane is running. So each release is kept as a commit in one repository of
the account's own, the store, whose HEAD is detached at the newest one's tag. The installed command runs from a copy
of that commit, which nothing moves (copies), and the rest of Queuekeeper finds a checkout at a release tag there, as
an install from a Git checkout has (git_state.release).

The commit is made from the files alone, with a fixed author and date, so two Macs with the same release name the same
commit. MARKER, which the package manager writes beside the files, tells such a folder: {"path": where the newest
version is always found, "update": the command that updates it}."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib

from . import git_state

MARKER = "queuekeeper-install.json"
RECORD = "queuekeeper-installed.json"  # in the store's .git: what its HEAD was made from
ORIGIN = "https://github.com/vocaro/queuekeeper.git"
IDENTITY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
            for what, value in (("NAME", "Queuekeeper"), ("EMAIL", "noreply@localhost"), ("DATE", "1767225600 +0000"))}
GIT_LIMIT = 120  # seconds


def marker(root):
    """What the package manager wrote beside the files in root, or None for any other Queuekeeper."""
    return read(Path(root) / MARKER)


def record(checkout):
    """What the store at checkout holds at its HEAD: {"path", "update", "version", "commit", "stamp"}, or None when
    checkout is no store."""
    return read(Path(checkout) / ".git" / RECORD)


def read(path):
    try: found = json.loads(path.read_text())
    except OSError: return None
    except ValueError: return {}
    return found if isinstance(found, dict) else {}


def is_store(checkout):
    return record(checkout) is not None


def source_of(toolkit):
    """The record of the store that toolkit, the Queuekeeper a process loaded, is a copy from, or None."""
    kit = git_state.main_checkout(toolkit)
    return record(kit) if kit else None


def stamp(root):
    """What tells one installed folder from the one before it at the same path, without reading its files."""
    found = (root / "pyproject.toml").stat()
    return [str(root), found.st_ino, found.st_ctime_ns]


def version(root):
    found = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if git_state.release_numbers(found) is None: raise RuntimeError(f"{root} holds no release's version: {found!r}")
    return found


def newest(root):
    """The installed folder to run, by its real path: the one its marker's path names now, else root itself."""
    named = (marker(root) or {}).get("path")
    return Path(named).resolve() if isinstance(named, str) and marker(named) is not None else Path(root).resolve()


def update(root, say):
    """Bring the store to the release the package manager has installed, by the folder at root, and return it."""
    from . import offload_host
    kit, root = offload_host.installed_store(), newest(root)
    if (record(kit) or {}).get("stamp") == stamp(root): return kit
    kit.parent.mkdir(parents=True, exist_ok=True)
    with (kit.parent / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = record(kit)
        if (before or {}).get("stamp") != stamp(root): keep(kit, root)
        if before is None: say(limit())
    return kit


def refresh(kit, say):
    """update for a process that runs from the store at kit, such as a queue's worker. With nothing installed at the
    recorded path, as while an upgrade replaces it or once it is uninstalled, the store stays as it is."""
    named = (record(kit) or {}).get("path")
    try:
        if isinstance(named, str) and marker(named) is not None: update(named, say)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        say(f"staying on the installed release {git_state.release(kit)}, since {named} could not be read: {error}")


def keep(kit, root):
    """Commit the files in root to the store at kit, tag the commit as its release and detach HEAD there. The record is
    written last, so one that stops halfway is done again."""
    was, named, told = stamp(root), version(root), marker(root) or {}
    if not (kit / ".git/HEAD").is_file(): git(["init", "--quiet", "--object-format=sha1", str(kit)])
    with tempfile.TemporaryDirectory(prefix="queuekeeper-installed-") as folder:
        variables = {"GIT_DIR": str(kit / ".git"), "GIT_WORK_TREE": str(root), "GIT_INDEX_FILE": f"{folder}/index",
                     **IDENTITY}
        def run(*words): return git(["-C", str(root), *words], variables)
        run("add", "--all", "--force", "--", ".", f":(exclude){MARKER}", ":(exclude,glob)**/__pycache__/**")
        tree = run("write-tree")
        # An upgrade can delete root as it is read, which would leave a commit of part of the release.
        if stamp(root) != was: raise RuntimeError(f"{root} changed while it was read")
        commit = run("commit-tree", tree, "-m", f"Queuekeeper {named}, as a package manager installed it")
        run("config", "remote.origin.url", ORIGIN)
        run("tag", "--force", f"v{named}", commit)
        run("update-ref", "--no-deref", "HEAD", commit)
    path = kit / ".git" / RECORD
    staged = path.with_name(f".{RECORD}.{os.getpid()}.tmp")
    staged.write_text(json.dumps({**told, "version": named, "commit": commit, "stamp": was}, indent=2) + "\n")
    os.replace(staged, path)


def git(words, variables=None):
    """Git's output. No configuration of the account's or the Mac's is read, which could change a file's bytes and so
    the commit."""
    environment = {**git_state.environment(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                   **(variables or {})}
    done = subprocess.run(["git", *words], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=environment,
                          timeout=GIT_LIMIT)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(words)} failed: {done.stderr.strip() or f'exit {done.returncode}'}")
    return done.stdout.strip()


def limit():
    """Give this Mac its CPU limit, as tools/install-checkout.py does, the first time a release is installed, and say
    what was done."""
    from . import resources
    path = resources.limits_path()
    try: wrote, found = resources.setup_limits(path)
    except (OSError, ValueError) as error: return f"this Mac's CPU limit is not set: {error}"
    return (f"this Mac's CPU limit is {'now' if wrote else 'left at'} {found:g}%: Queuekeeper runs one build or test at a "
            f"time once the CPU is that busy. To change it, set busyLimit in {path}")


def newer_release(toolkit):
    """git_state.newer_release for toolkit, a copy of an installed release: a note when origin has a newer one."""
    found = source_of(toolkit)
    if not found: return None
    kit, installed = git_state.main_checkout(toolkit), found["version"]
    newest = max(git_state.remote_releases(kit) or [], key=git_state.release_numbers, default=None)
    if newest is None or git_state.release_numbers(newest) <= git_state.release_numbers(installed): return None
    return (f"Queuekeeper {installed} is installed at {found.get('path')}, and {newest} is out: update every project on "
            f"this Mac with `{found.get('update')}`")
