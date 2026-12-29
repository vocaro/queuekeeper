"""The stores of kept app builds (app_builds.Store) that no project names any more, for `qk disk`: a store is found by
the `name` in its project's queuekeeper.json, so one left under an old name is never used or replaced again
(vocaro/queuekeeper#715).

"No project names it" rests on every name this Mac's projects give (named): in each folder of the development folder
that is a Git checkout, in each worktree of its repository, wherever that is, and at each local and remote branch, so
that a session's older worktree or a branch that is not checked out still counts. A name counts for good or not at
all: when any of these cannot be read, no store is unnamed. A store must also show whose it is, by its source worktree,
registered with the lock only qk apple app gives it, in a repository of that list. A store whose repository is elsewhere,
as one made from a scratch folder or for another Mac's dispatch, says that projects live where this does not look, and
stays. STORE_IDLE covers what is left, a clone outside the development folder: one in use builds here as it lands.

Another Mac's checkouts do not count: each Mac has stores of its own, and a build runs with --here.
"""
import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unicodedata

from queuekeeper import disk, worktree_links, worktree_ownership
from queuekeeper.checkout import python_path
from . import app_builds

CONFIG = "queuekeeper.json"
# How long an unnamed store must have stood unchanged, also when space is short.
STORE_IDLE = 7 * 86400
# The lock reasons a store's source has had: the one ensure_source gives, and the one from before the command was qk.
SOURCE_REASONS = {app_builds.SOURCE_REASON, "queuekeeper app's source checkout for kept app builds (app_builds.py)"}
# What a store holds, beside the links app.links makes and the Finder's file. Anything else is not the store's own.
OWN_FOLDERS = {"source", "derived", "kept", "logs", app_builds.PROBES}
OWN_FILES = {"kept.json", "lock", ".DS_Store"}


class Unread(Exception):
    """What could not be read, so that a name in it would be missed."""


def folder_of(name):
    """The folder of the store root that a project called name uses, as the volume compares names: without case."""
    return unicodedata.normalize("NFC", name).casefold().split("/")[0]


def name_in(text, where):
    """The name a queuekeeper.json's text gives."""
    try: name = json.loads(text).get("name")
    except (ValueError, AttributeError): name = None
    if not isinstance(name, str) or not name: raise Unread(f"the {CONFIG} of {where} gives no name that can be read")
    return name


def repositories(development):
    """{the real path of each repository's common Git directory: the checkout it was found by}, of the development
    folder's checkouts."""
    found = {}
    try: children = sorted(development.iterdir())
    except OSError as error: raise Unread(f"{development} cannot be read ({error.strerror})")
    for child in children:
        if child.is_symlink() and not child.exists(): raise Unread(f"{child} leads to a folder that is not there")
        if worktree_links.missing(child / ".git"): continue
        if (child / ".git").is_dir(): common = child / ".git"
        else:
            gitdir = disk.gitdir_of(child)
            if gitdir is None or not gitdir.is_dir(): raise Unread(f"the repository of {child} cannot be read")
            common = disk.common_of(gitdir) if (gitdir / "commondir").exists() else gitdir
        found.setdefault(os.path.realpath(common), child)
    return found


def committed(run, common, revisions):
    """{revision: the queuekeeper.json it holds, or None} of the repository's commits."""
    asked = [f"{revision}{part}" for revision in revisions for part in ("^{commit}", f":{CONFIG}")]
    done = run(["git", "-C", common, "cat-file", "--batch"], input="\n".join([*asked, ""]).encode(), capture_output=True,
               timeout=300, env=disk.git_environment())
    answers, left = [], done.stdout
    for _ in asked if done.returncode == 0 else []:
        header, _, left = left.partition(b"\n")
        size = header.rsplit(b" ", 1)[-1]
        answers.append(left[:int(size)] if size.isdigit() else None)
        if size.isdigit(): left = left[int(size) + 1:]
    if len(answers) != len(asked) or None in answers[::2]: raise Unread(f"the commits of {common} cannot be read")
    return dict(zip(revisions, answers[1::2]))


def names_of(run, common, checkout, stores):
    """(name, where) for each name the repository gives: in its checkout, at its branches and in its worktrees. The
    stores' own source worktrees, below stores, use no store."""
    listed = disk.git(run, common, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes")
    if listed.returncode: raise Unread(f"the branches of {checkout} cannot be read")
    revisions = {}  # each commit whose file counts, to the places it is at
    for line in listed.stdout.splitlines():
        commit, _, ref = line.partition(" ")
        revisions.setdefault(commit, f"{ref.split('/', 2)[2]} of {checkout}")
    registered = worktree_ownership.registrations(common)
    admins = Path(common) / "worktrees"
    if not worktree_links.missing(admins) and len(registered) != sum(admin.is_dir() for admin in admins.iterdir()):
        raise Unread(f"a worktree of {checkout} cannot be read")
    main = Path(common).parent if Path(common).name == ".git" else checkout
    places = {main: (Path(common) / "HEAD").read_text().strip()}
    for each in registered:
        path = Path(each["path"])
        if disk.within(path, stores): continue
        if volume := worktree_links.unmounted(path): raise Unread(f"{path} is on {volume}, which is not mounted")
        places[path] = each["head"]
    for path, head in places.items():
        try: yield name_in((path / CONFIG).read_text(), path), str(path)
        except (FileNotFoundError, NotADirectoryError):
            # Its folder is gone, or lacks the file: the commit it is at says. A branch is read above.
            if re.fullmatch(r"[0-9a-f]{40,64}", head): revisions.setdefault(head, f"the commit {path} is at")
            elif not head.startswith("ref: refs/heads/") or head.endswith("/.invalid"):  # as with refs in a reftable
                raise Unread(f"{path} has no {CONFIG}, and the commit it is at cannot be read")
        except (OSError, UnicodeError): raise Unread(f"{path / CONFIG} cannot be read")
    if not revisions: return
    for revision, text in committed(run, common, list(revisions)).items():
        if text is not None: yield name_in(text, revisions[revision]), revisions[revision]


def named(host, stores):
    """({the store folder a project's name uses: where that name is}, the repositories looked through, why a name may
    be missing or None), read once for each inventory."""
    known = host.__dict__.setdefault("app_store_names", {})
    if "found" in known: return known["found"]
    names, repos, unread = {}, {}, None
    try: repos = repositories(host.development)
    except Unread as error: unread = str(error)
    for common, checkout in repos.items():
        try:
            for name, where in names_of(host.run, common, checkout, stores): names.setdefault(folder_of(name), where)
        except Unread as error: unread = unread or str(error)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            unread = unread or f"the names {checkout} gives cannot be read ({error})"
    known["found"] = names, repos, unread
    return known["found"]


def idle_of(host, path):
    """How long nothing in the store at path has changed, in seconds."""
    places = [path, *(path / name for name in OWN_FOLDERS), *(path / "derived").glob("*"), *(path / "kept").glob("*")]
    return host.now - max(disk.last_activity(place) for place in places if place.is_dir())


def source_holds(run, common, source):
    """Why the store's source worktree must stay, or None when it is proven the store's own and holds nothing that is
    not in its repository."""
    registration, gitdir = worktree_ownership.registration(common, source), disk.gitdir_of(source)
    if (not registration or registration["reason"] not in SOURCE_REASONS
            or registration["admin"].resolve() != gitdir.resolve()):
        return "its source is not registered with the lock qk apple app gives it"
    if not re.fullmatch(r"[0-9a-f]{40,64}", registration["head"]): return "its source is on a branch"
    if any((gitdir / name).exists() for name in (*worktree_ownership.IN_PROGRESS, "index.lock")):
        return "a Git operation is in progress in its source"
    if (gitdir / "modules").exists(): return "its source has submodules, whose commits are not checked"
    if any(path.is_file() for path in (gitdir / "refs").rglob("*")): return "its source has refs of its own"
    status = disk.git(run, source, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
    if status.returncode or status.stdout: return "its source has changes, or its status cannot be read"
    # The commits it has been at, which only its reflog names once it is gone; those Git no longer has hold nothing.
    try: log = (gitdir / "logs/HEAD").read_text(errors="replace")
    except FileNotFoundError: log = ""
    commits = dict.fromkeys([registration["head"], *re.findall(r"^[0-9a-f]+ ([0-9a-f]{40,64}) ", log, re.M)])
    # Asked in the repository, where --all takes no other worktree's HEAD.
    alone = disk.git(run, common, "rev-list", "--ignore-missing", "--max-count=1", *commits, "--not", "--glob=refs/*")
    if alone.returncode: return "its source's commits cannot be read"
    if alone.stdout.strip(): return f"its source has been at {alone.stdout[:12]}, which no branch or other ref holds"
    return None


def store_holds(host, usage, path):
    """Why the store at path, which no project names, must stay, or None when nothing would miss it."""
    names, repos, unread = named(host, path.parent)
    if where := names.get(folder_of(path.name)): return f"{where} gives this name"
    if unread: return f"{unread}, so a project may name it"
    source = path / "source"
    gitdir = disk.gitdir_of(source)
    if gitdir is None: return "it has no source worktree that would show whose it is"
    common = os.path.realpath(disk.common_of(gitdir))
    if worktree_links.missing(gitdir): return f"its source's repository, {common}, is not there or no longer lists it"
    if common not in repos: return f"its source belongs to {common}, which is not in {host.development}"
    for entry in sorted(path.iterdir()):
        if entry.name in OWN_FILES or entry.is_symlink(): continue
        if entry.name not in OWN_FOLDERS: return f"it holds {entry.name}, which qk apple app did not make"
    if (path / app_builds.PROBES).is_dir() and any((path / app_builds.PROBES).iterdir()):
        return "it holds probe builds, which show that a checkout used it"
    if use := usage.of(path): return "in use: " + disk.described(use)
    if process := usage.naming(str(path)): return f"in use: PID {process.pid} names it"
    if (idle := idle_of(host, path)) < (0 if host.critical else STORE_IDLE): return f"it changed {disk.age(idle)} ago"
    return source_holds(host.run, common, source)


def remove_command(host, path):
    return ["env", "PYTHONPATH=" + python_path("queuekeeper_apple.app_stores"), sys.executable, "-m",
            "queuekeeper_apple.app_stores", "--development", str(host.development),
            *(["--critical"] if host.critical else []), str(path)]


def remove(host, usage, path):
    """Remove the store at path, proving again under its lock that no project names it and that nothing would miss it.
    The source goes last, through Git, since it is what shows whose the store is if this stops part way."""
    if not path.is_dir() or path.is_symlink(): raise app_builds.Failed(f"{path} is no store")
    store = app_builds.Store(path.name, path.parent)
    with store.locked(0):
        if why := store_holds(host, usage, path): raise app_builds.Failed(f"kept {path}: {why}")
        common = disk.common_of(disk.gitdir_of(store.source))
        for entry in path.iterdir():
            if entry.name in ("source", "lock"): continue
            if entry.is_symlink() or not entry.is_dir(): entry.unlink()
            else: shutil.rmtree(entry)
        app_builds.git(common, "worktree", "unlock", str(store.source))
        try: app_builds.git(common, "worktree", "remove", str(store.source))  # which refuses one with changes
        except BaseException:
            with contextlib.suppress(app_builds.Failed):
                app_builds.git(common, "worktree", "lock", "--reason", app_builds.SOURCE_REASON, str(store.source))
            raise
        (path / "lock").unlink()
        path.rmdir()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m queuekeeper_apple.app_stores", description="Remove a store of kept "
                                     "app builds that no project names, as `qk disk --delete` does.")
    parser.add_argument("--development", type=Path, required=True)
    parser.add_argument("--critical", action="store_true")
    parser.add_argument("store", type=Path)
    args = parser.parse_args(argv)
    try:
        host = disk.Host(home=disk.account_home(), development=args.development, now=time.time(), min_idle=0,
                         processes=disk.census(), critical=args.critical)
        remove(host, disk.Usage(host.processes), args.store)
    except (app_builds.Failed, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"queuekeeper disk: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
