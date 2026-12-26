"""The two links between a linked worktree and its repository, and what a renamed or moved folder does to them
(vocaro/queuekeeper#675).

A worktree's .git file names its administrative folder, REPOSITORY/.git/worktrees/NAME, and that folder's gitdir file
names the worktree. Renaming the project's folder breaks the first link of every worktree, and the second of those
inside the renamed folder. Git then says only "not a git repository", and Apple's Git names "(null)" for the folder
it looked for. `git worktree repair` run from the new place mends both links, but it needs the present path of each
worktree that moved too, and nothing brings back a registration that was pruned first.

`doctor` reports the broken links of a project and changes nothing. `relink` mends the link of one checkout that
Queuekeeper made itself, a queue's worker's or `qk apple app`'s source, when it is proven to be that checkout. Everything
is read from the files, since Git cannot run in a worktree whose link is broken.
"""
import contextlib
import os
from pathlib import Path
import shlex

from . import git_state

VOLUMES = Path("/Volumes")


def missing(path):
    """Whether nothing is at path. One that cannot be looked at, as for want of permission, is not missing."""
    try: os.lstat(path)
    except (FileNotFoundError, NotADirectoryError): return True
    except OSError: return False
    return False


def unmounted(path):
    """The folder of the volume path is on, when that volume is not mounted, else None."""
    try: below = Path(path).relative_to(VOLUMES).parts
    except ValueError: return None
    if not below: return None
    volume = VOLUMES / below[0]
    return volume if missing(volume) else None


def target(path):
    """The administrative folder that the .git file of the worktree at path names, absolute, or None when path has no
    such file. A relative one, as Git writes with worktree.useRelativePaths, is relative to the worktree."""
    try: said = (Path(path) / ".git").read_text().strip()
    except (OSError, UnicodeError): return None
    if not said.startswith("gitdir:"): return None
    named = Path(os.path.normpath(os.path.join(os.path.realpath(path), said.removeprefix("gitdir:").strip())))
    return named if named.parent.name == "worktrees" else None


def stale(path):
    """The administrative folder that the .git file of the worktree at path names and that does not exist, or None."""
    named = target(path)
    return named if named is not None and missing(named) else None


def one_rename(before, after, other_before, other_after):
    """Whether renaming one folder takes both before to after and other_before to other_after."""
    old, new = list(Path(before).parts), list(Path(after).parts)
    while old and new and old[-1] == new[-1]: old.pop(); new.pop()
    if not old or not new: return False
    old, new = Path(*old), Path(*new)
    try: return new / Path(other_before).relative_to(old) == Path(other_after)
    except ValueError: return False


def main_of(common):
    """The folder of the project whose common Git directory is common: a bare repository is its own."""
    return Path(common).parent if Path(common).name == ".git" else Path(common)


def moved_to(common, registration):
    """Where the worktree of registration (worktree_ownership.registrations) is now, when its registered folder has
    gone because a folder that held both it and its repository was renamed, else None. The folder found there proves
    itself: its .git file names this registration, or names it as it was before that same rename."""
    old, admin = Path(registration["path"]), Path(os.path.realpath(registration["admin"]))
    if not missing(old): return None
    main = Path(os.path.realpath(main_of(common)))
    for folder in (main, *main.parents):
        for first in range(1, len(old.parts)):
            found = folder.joinpath(*old.parts[first:])
            named = target(found)
            if named is None or named.name != admin.name: continue
            if named == admin or (missing(named) and one_rename(old, found, named, admin)): return found
    return None


def replaced(path, words):
    staged = path.with_name(f"{path.name}.queuekeeper-{os.getpid()}")
    try:
        staged.write_text(words)
        os.replace(staged, path)
    finally:
        with contextlib.suppress(FileNotFoundError): staged.unlink()


def relink(common, path, reason):
    """Mend the link of the checkout at path to the repository whose common Git directory is common, and return the
    folder it named before, or None with nothing changed. It is mended only when all of these hold:

    - path is a folder of its own, no symlink, whose .git file names a folder that does not exist, on a volume that
      is mounted;
    - the repository's registration of that name is locked with exactly reason, which only Queuekeeper writes, for
      the checkout it keeps there;
    - that registration names path, or one rename took both the path it names to path and the folder the .git file
      names to the registration.

    It writes the two files that `git worktree repair PATH` writes, and those alone: that command also rewrites the
    link of every other worktree the repository lists, a session's among them, and would take over those of the
    project a copy was made from. Git must then find the checkout, or both files are put back."""
    from . import worktree_ownership  # which imports this module
    path, common = Path(path), Path(os.path.realpath(common))
    named = stale(path) if not path.is_symlink() else None
    if named is None or unmounted(named): return None
    canonical = os.path.realpath(path)
    for each in worktree_ownership.registrations(common):
        admin = Path(os.path.realpath(each["admin"]))
        if admin.name == named.name: break
    else: return None
    if each["reason"] != reason or admin.parent != common / "worktrees": return None
    if os.path.realpath(each["path"]) != canonical and not (
            missing(each["path"]) and not unmounted(each["path"])
            and one_rename(each["path"], canonical, named, admin)): return None
    links = {admin / "gitdir": f"{canonical}/.git\n", path / ".git": f"gitdir: {admin}\n"}
    before = {link: link.read_text() for link in links}
    try:
        for link, words in links.items(): replaced(link, words)
        found = git_state.git(path, "rev-parse", "--absolute-git-dir")
        if found and os.path.realpath(found) == str(admin): return named
    except BaseException:
        for link, words in before.items(): replaced(link, words)
        raise
    for link, words in before.items(): replaced(link, words)
    return None


def repair(main, *paths):
    return shlex.join(["git", "-C", str(main), "worktree", "repair", *map(str, paths)])


def home_of(path, named):
    """The project's folder where it is now, for the worktree at path, whose .git file names the missing named: a
    folder that holds path and has its registration. None when it is not found so."""
    path = Path(os.path.realpath(path))
    for folder in path.parents:
        admin = folder / ".git/worktrees" / named.name
        try: registered = os.path.dirname(os.path.normpath(os.path.join(admin, (admin / "gitdir").read_text().strip())))
        except (OSError, UnicodeError): continue
        if registered == str(path) or one_rename(registered, path, named, admin): return folder
    return None


def explain(path, main=None):
    """Why Git finds no repository for the checkout at path, when its link is broken, and what mends it; else None.
    main is the project's folder where it is now, when the caller knows it."""
    named = stale(path)
    if named is None: return None
    path, common = Path(os.path.realpath(path)), named.parent.parent
    said = f"the .git file of {path} names {named}, which does not exist"
    volume = unmounted(named)
    if volume: return f"{said} while {volume} is not mounted: mount it"
    if not missing(common):
        return (f"{said}, though its repository does: the repository no longer lists this worktree, as after `git "
                "worktree prune`, and `git worktree repair` cannot list it again. Keep the files you need from it and "
                "make a new worktree")
    main = main or home_of(path, named)
    if main: return f"{said}, as after the project's folder was renamed or moved. Mend it with `{repair(main, path)}`"
    return (f"{said}, as after the project's folder was renamed or moved. Mend it with `{repair('PROJECT', path)}`, "
            "PROJECT being the project's folder where it is now")


def hint(directory, said):
    """What to add to Git's failure in directory, whose error output is said: explain's words when Git found no
    repository there, else nothing."""
    if "not a git repository" not in (said or ""): return ""
    # Git may have run in a folder below the worktree's own.
    folder = Path(os.path.abspath(directory))
    held = next((each for each in (folder, *folder.parents) if not missing(each / ".git")), None)
    why = explain(held) if held else None
    return f"; {why}" if why else ""


def look(common, within=None):
    """The worktrees that the repository whose common Git directory is common lists, those below within when given, as
    (broken, away, gone): broken as pairs of the worktree's present path and the missing folder its .git file names;
    away, those on a volume that is not mounted, as pairs of path and volume; gone, those whose folder is not there.
    A folder that now belongs to another repository, and one whose .git file is no link, are left out."""
    from . import worktree_ownership  # which imports this module
    broken, away, gone = [], [], []
    for each in worktree_ownership.registrations(common):
        path = Path(each["path"])
        found = moved_to(common, each) if missing(path) else path
        if within is not None and Path(within) not in (found or path).parents: continue
        if found is None:
            volume = unmounted(path)
            if volume: away.append((path, volume))
            else: gone.append(path)
        elif named := stale(found):
            volume = unmounted(named)
            if volume: away.append((found, volume))
            else: broken.append((found, named))
        elif found != path: broken.append((found, None))
    return broken, away, gone


def listed(paths, limit=5):
    paths = [str(path) for path in paths]
    return ", ".join(paths[:limit]) + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def doctor(root, toolkit):
    """(warnings, notes) for qk doctor of the project's worktrees whose link is broken, with the exact command that
    mends them: those its repository lists, and the queue's copy of Queuekeeper, which is a worktree of toolkit. A
    worktree on a volume that is not mounted, or whose folder is gone, is only noted. Nothing is changed."""
    from . import merge_queue  # which imports this module
    if why := explain(root): return [why], []
    common = git_state.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None: return [], []
    main = main_of(common)
    places = [(Path(common), None)]
    kit = git_state.git(toolkit, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if kit and os.path.realpath(kit) != os.path.realpath(common):
        places.append((Path(kit), Path(os.path.realpath(main.parent)) / merge_queue.QUEUES / main.name))
    warnings, notes = [], []
    for repository, within in places:
        broken, away, gone = look(repository, within)
        holder = main_of(repository)
        if broken:
            each = "; ".join(f"{path} names {named}" if named else f"{path} is registered at another path"
                             for path, named in broken)
            warnings.append(f"{len(broken)} worktree(s) of {holder} have a broken link to it, as after a folder was "
                            f"renamed or moved, so Git finds no repository in them or loses track of them: {each}. "
                            f"Mend them with `{repair(holder, *(path for path, _ in broken))}`, and run no `git "
                            "worktree prune` before it (vocaro/queuekeeper#675)")
        if away:
            notes.append(f"{len(away)} worktree(s) of {holder} could not be checked, since a volume is not mounted: "
                         + listed(f"{path} ({volume})" for path, volume in away))
        if gone:
            notes.append(f"{len(gone)} worktree(s) that {holder} lists have no folder: {listed(gone)}. One that was "
                         f"moved is mended with `{repair(holder, 'NEW-PATH')}`; one that was deleted needs nothing")
    return warnings, notes
