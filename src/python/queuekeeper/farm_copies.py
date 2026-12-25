"""What `qk disk` lists of the copies this Mac holds of projects other Macs sent here: for each folder name, its
repository, queuekeeper-farm/repositories/NAME.git, and its checkouts, queuekeeper-farm/checkouts/NAME/SLOT/.

A listing only (vocaro/queuekeeper#677). Nothing proves such a copy unwanted: its checkouts hold results, and a
snapshot of a working tree may be a commit held nowhere else. So every item is kept, with no command, and `--delete`
never reaches one. It fetches nothing, writes nothing and takes no lock, not even for a moment, since a dispatch that
finds a slot locked passes over its warm checkout."""
import fcntl
import os
from pathlib import Path
import struct
import subprocess
import time

from . import disk, offload_host, remote

CATEGORY = "farm-copies"
# How many days unused put a name first in the listing. It orders the list and judges nothing.
OLD_DAYS = 30
# The seconds a plain `qk disk` measures these copies for, all names together: one checkout can be hundreds of GB in
# a great many files. `--only farm-copies` measures them all.
MEASURE_SECONDS = 30
GIT_SECONDS = 20


def locked(path):
    """Whether a process holds the slot lock at path, asked without taking it, or None when that cannot be read."""
    # struct flock: l_start, l_len, l_pid, l_type, l_whence. F_GETLK also reports a lock taken by flock.
    ask = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try: answer = fcntl.fcntl(descriptor, fcntl.F_GETLK, ask)
        finally: os.close(descriptor)
    except FileNotFoundError: return False
    except OSError: return None
    return struct.unpack("qqihh", answer)[3] != fcntl.F_UNLCK


def modified(path):
    try: return path.lstat().st_mtime
    except OSError: return 0.0


def last_used(repository, locks):
    """When a dispatch last used a name, or None. Claiming a checkout writes its holder into the slot's lock file
    (offload_host.claim), and each push makes and deletes a ref in the repository, which alone tells of a toolkit,
    whose checkouts lie in the slots of the projects it ran. A checkout's own files do not tell: a dispatch need change
    none, and a build or a person may change them."""
    refs = repository / "refs"
    times = [*map(modified, locks), *map(modified, (refs, refs / "queuekeeper", refs / "queuekeeper/hosts",
                                                    refs / "queuekeeper/checkouts", repository / "packed-refs"))]
    return max(times) or None


def beside(repository, checkouts, name):
    """The slots, (project, slot), of other projects that hold a checkout of this repository, as its toolkit."""
    found = set()
    for file in repository.glob("worktrees/*/gitdir"):
        try: parts = Path(file.read_text().strip()).relative_to(checkouts).parts
        except (OSError, ValueError): continue
        if len(parts) > 1 and parts[0] != name and (checkouts / parts[0] / parts[1]).is_dir(): found.add(parts[:2])
    return sorted(found)


def git(host, repository, *arguments):
    try:
        done = host.run(["git", "--git-dir", str(repository), *arguments], capture_output=True, text=True,
                        timeout=GIT_SECONDS, env=disk.git_environment())
    except (OSError, subprocess.SubprocessError): return None
    return done.stdout.strip() if done.returncode == 0 else None


def commits_said(host, repository):
    """What this Mac can say offline of whether the commits held here are elsewhere too."""
    try: packed = "refs/remotes/origin/" in (repository / "packed-refs").read_text()
    except OSError: packed = False
    if not packed and not (repository / "refs/remotes/origin").is_dir():
        return "whether origin has its commits is not known: none of origin's branches were fetched here"
    count = git(host, repository, "rev-list", "--count", "--all", "--not", "--remotes=origin")
    if count is None or not count.isdigit(): return "whether origin has its commits could not be read"
    if count == "0": return "every commit its refs and checkouts name is on origin's branches as last fetched here"
    return f"{count} commit{'s' * (count != '1')} not on origin's branches as last fetched here"


def slots_said(words, slots):
    return f"{words} in slot{'s' * (len(slots) != 1)} {', '.join(slots)}"


def measured(host, paths, deadline):
    """(bytes, whether every path was measured) from du, at low priority, one path at a time until deadline."""
    total = 0
    for path in paths:
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0: return total, False
        try:
            done = host.run(["nice", "-n", "19", "du", "-skx", str(path)], capture_output=True, text=True, timeout=left)
        except (OSError, subprocess.SubprocessError): return total, False
        kilobytes = done.stdout.partition("\t")[0]
        if not kilobytes.isdigit(): return total, False
        total += int(kilobytes) * 1024
    return total, True


def folders(path):
    try: return sorted(child for child in path.iterdir() if child.is_dir() and not child.is_symlink())
    except OSError: return []


def items(host, progress=disk.quiet, seconds=None):
    """One kept item for each name, the longest unused measured first, for seconds in all when given."""
    root = host.home / offload_host.FARM_ROOT
    checkouts, found = root / "checkouts", []
    names = {path.name for path in folders(checkouts)} | \
            {path.name.removesuffix(".git") for path in folders(root / "repositories") if path.name.endswith(".git")}
    if not names: return []
    progress(f"Inventorying {CATEGORY}.", force=True)
    for name in names:
        repository, base = root / "repositories" / f"{name}.git", checkouts / name
        used = last_used(repository, base.glob("*.lock"))
        found.append((used or 0.0, name, repository, base))
    deadline = None if seconds is None else time.monotonic() + seconds
    listed = []
    for place, (used, name, repository, base) in enumerate(sorted(found), 1):
        progress(f"Inventorying {CATEGORY}: {place} of {len(found)}, now {name}.")
        slots, others = folders(base), beside(repository, checkouts, name)
        held = {(name, slot.name): locked(base / f"{slot.name}.lock") for slot in slots}
        held |= {other: locked(checkouts / other[0] / f"{other[1]}.lock") for other in others}
        busy = [slot for (owner, slot), state in held.items() if owner == name and state]
        said = ["last used by a dispatch " + (f"{disk.age(host.now - used)} ago" if used else "at a time not known")]
        if busy: said.append(slots_said("a run holds its checkout", busy))
        if elsewhere := sorted({owner for (owner, _), state in held.items() if owner != name and state}):
            said.append(f"a run holds a slot of {', '.join(elsewhere)} that has a checkout of it")
        if None in held.values(): said.append("whether every slot is free could not be read")
        elif not any(held.values()): said.append("no run holds a checkout of it")
        size, whole = measured(host, [repository] if repository.is_dir() else [], deadline)
        parts = [path for slot in slots for path in folders(slot)]
        there, all_there = measured(host, parts, deadline)
        exact = lambda amount, known: disk.human(amount) if known else \
            f"at least {disk.human(amount)}" if amount else "size not measured in time"
        said.append(f"repository {exact(size, whole)}" if repository.is_dir() else "no repository")
        said.append(f"{len(slots)} checkout slot{'s' * (len(slots) != 1)}" +
                    (f" {exact(there, all_there)}" if slots else ""))
        if others: said.append(f"also checked out beside {', '.join(sorted({owner for owner, _ in others}))}")
        kept = [slot.name for slot in slots if any((slot / name / ".build/queuekeeper").glob("*"))]
        said.append(slots_said("results kept", kept) if kept else "no results found")
        if repository.is_dir():
            said.append(commits_said(host, repository))
            origin = git(host, repository, "config", "--get", "remote.origin.url")
            said.append(f"origin {remote.without_account(origin)}" if origin else "no origin")
        listed.append(disk.Item(CATEGORY, str(base if slots else repository if repository.is_dir() else base),
                                disk.KEPT, "; ".join(said), size + there, None, host.now - used if used else None,
                                measured=whole and all_there))
    return listed


def old(item):
    return item.idle is None or item.idle > OLD_DAYS * 86400


def total_said(listed):
    """The names and their size in one line, and those not used for OLD_DAYS."""
    def size(some): return ("" if all(item.measured for item in some) else "at least ") + \
        disk.human(sum(item.size for item in some))
    early = [item for item in listed if old(item)]
    return (f"{len(listed)} name{'s' * (len(listed) != 1)}, {size(listed)}; {len(early)} not used for {OLD_DAYS} days, "
            f"{size(early)}, listed first" + ("" if all(item.measured for item in listed) else
                                              f"; `qk disk --only {CATEGORY}` measures every one"))
