"""What Git says of a checkout: how far it is behind origin/main, whether it is off main, and its worktrees."""
import os
from pathlib import Path
import re
import shutil
import subprocess

UPSTREAM = "refs/remotes/origin/main"
GIT_TIMEOUT = 10
# A release's tag, as tools/release.py makes it: vX.Y.Z.
RELEASE_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


# What each git that PATH finds answers to `git rev-parse --local-env-vars`: a list built into Git, so asked once in a
# process rather than before each Git command, which started a process of its own every time (vocaro/queuekeeper#257).
LOCAL_VARIABLES = {}


def local_variables(timeout=None):
    """The variables that aim Git at a repository, GIT_DIR and the like, as `git rev-parse --local-env-vars` names
    them. A failed answer is not kept; git that cannot start raises as subprocess.run does."""
    found = shutil.which("git")
    if found in LOCAL_VARIABLES: return LOCAL_VARIABLES[found]
    done = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=timeout)
    names = frozenset(done.stdout.split())
    if found and done.returncode == 0 and names: LOCAL_VARIABLES[found] = names
    return names


def environment():
    """The environment without a hook's GIT_DIR and the like, which would aim Git at another checkout."""
    try:
        names = local_variables(GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        names = frozenset()
    return {key: value for key, value in os.environ.items() if key not in names}


def git(directory, *arguments):
    """Git's standard output, stripped, or None when it failed. A byte that is no UTF-8, as a file's name may hold,
    becomes an escape."""
    try:
        done = subprocess.run(["git", "-C", str(directory), *arguments], capture_output=True, text=True,
                              errors="backslashreplace", stdin=subprocess.DEVNULL, env=environment(), timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def behind(toolkit):
    """How many commits origin/main has that this copy's HEAD lacks, or None without origin/main."""
    count = git(toolkit, "rev-list", "--count", f"HEAD..{UPSTREAM}")
    return int(count) if count and count.isdigit() else None


def last_landed(toolkit):
    return git(toolkit, "log", "-1", "--format=%s", UPSTREAM) or "unknown"


def off_main(toolkit):
    """What to say when toolkit, the Queuekeeper this process loaded, is a main checkout whose HEAD is not on main:
    on another branch, or detached at a commit that neither main nor origin/main holds; otherwise None.

    Every project's launcher loads Queuekeeper from the shared checkout, so while it is on
    a work branch any qk run by hand in any project runs that branch's code. On 2026-11-15 a session left it on its
    work branch for 45 minutes, and nothing said so (vocaro/queuekeeper#184). A linked worktree, which a session's
    own checkout and each queue worker's copy are, is never the shared checkout and says nothing. HEAD is read from
    its file, so a checkout on main, every run's case, costs no Git process."""
    try:
        head = (Path(toolkit) / ".git/HEAD").read_text().strip()
    except OSError:  # no repository, or a linked worktree, whose .git is a file
        return None
    if head == "ref: refs/heads/main": return None
    if head.startswith("ref: refs/heads/"):
        commit = git(toolkit, "rev-parse", "--short=12", "HEAD") or "no commit yet"
        where = f"on branch {head.removeprefix('ref: refs/heads/')} at {commit}"
    else:
        if any(git(toolkit, "merge-base", "--is-ancestor", head, ref) is not None
               for ref in ("refs/heads/main", UPSTREAM)): return None
        where = f"detached at {head[:12]}, a commit main lacks"
    return (f"Queuekeeper loads from {toolkit}, {where}, not main, so this runs code main may not hold. Every "
            "project's launcher loads Queuekeeper from the shared checkout: put it back on main and work on "
            "Queuekeeper in a linked worktree (vocaro/queuekeeper#184)")



def release(checkout):
    """The release tag, such as v1.1.0, that checkout, a main checkout of Queuekeeper, is detached at, or None.

    The install steps check out the newest release's tag (vocaro/queuekeeper#351). A checkout on a branch, main
    among them, follows that branch, and one detached at a commit no release tag names is no release. When several
    release tags name the commit, the highest is its release. HEAD is read from its file, so a checkout on a branch
    costs no Git process."""
    try:
        head = (Path(checkout) / ".git/HEAD").read_text().strip()
    except OSError:  # no repository, or a linked worktree, whose .git is a file
        return None
    if head.startswith("ref:"): return None
    tags = [tag for tag in (git(checkout, "tag", "--points-at", "HEAD") or "").split() if RELEASE_TAG.fullmatch(tag)]
    return max(tags, key=release_numbers, default=None)


def release_numbers(tag):
    """A release tag such as v1.10.0, or a version such as 1.10.0, as numbers that compare in release order, or None."""
    found = RELEASE_TAG.fullmatch(tag if tag.startswith("v") else f"v{tag}") if isinstance(tag, str) else None
    return tuple(map(int, found.groups())) if found else None


# How long `git ls-remote` may take to list the remote's tags for qk doctor before it is given up on, quietly.
REMOTE_TAGS_TIMEOUT = 10


def remote_releases(checkout, timeout=REMOTE_TAGS_TIMEOUT):
    """The release tags origin has, from a bounded `git ls-remote --tags --refs origin`, or None when origin cannot be
    asked: no remote, no network, a credential prompt or the time limit. It never raises and never prompts."""
    quiet = {**environment(), "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=5"}
    try:
        done = subprocess.run(["git", "-C", str(checkout), "ls-remote", "--tags", "--refs", "origin"],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, env=quiet, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0: return None
    tags = (line.split("\t", 1)[-1].removeprefix("refs/tags/") for line in done.stdout.splitlines())
    return [tag for tag in tags if RELEASE_TAG.fullmatch(tag)]


def newer_release(checkout, timeout=REMOTE_TAGS_TIMEOUT):
    """For qk doctor, a note when checkout, a main checkout of Queuekeeper detached at a release tag (release), is
    behind the newest release tag origin has, with the commands that update it; otherwise None. A checkout that
    follows a branch is not asked, and origin that cannot be reached says nothing (vocaro/queuekeeper#351)."""
    installed = release(checkout)
    if installed is None: return None
    newest = max(remote_releases(checkout, timeout) or [], key=release_numbers, default=None)
    if newest is None or release_numbers(newest) <= release_numbers(installed): return None
    return (f"Queuekeeper at {checkout} is release {installed}, and {newest} is out: update every project on this Mac "
            f"with `git -C {checkout} fetch --tags` and then `git -C {checkout} checkout {newest}`")


def shared_changes(toolkit):
    """Warn when the loaded main checkout has working changes. Linked worktrees are for edits."""
    if not (Path(toolkit) / ".git/HEAD").is_file(): return None
    if git(toolkit, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"):
        return (f"Queuekeeper loads from {toolkit}, whose main checkout has uncommitted changes. Projects using "
                "this checkout can run those changes. Inspect them with git status in that checkout, preserve them "
                "in a linked worktree, and keep the main checkout clean (vocaro/queuekeeper#179)")
    return None


def worktrees(checkout):
    """Each worktree of checkout's repository, from `git worktree list --porcelain`, as a dict of its
    fields (worktree, HEAD, branch, detached, locked, prunable); the main checkout comes first."""
    return parse_worktrees(git(checkout, "worktree", "list", "--porcelain") or "")


def parse_worktrees(listed):
    """Each worktree in the output of `git worktree list --porcelain`, as worktrees gives it."""
    entries = []
    for block in listed.split("\n\n"):
        fields = dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines() if line.strip())
        if "worktree" in fields: entries.append(fields)
    return entries


def main_checkout(root):
    """The main checkout of the repository that root is a linked worktree of, or None.

    A linked worktree's .git is a file naming its directory inside the repository's .git, whose
    commondir file leads back to that .git: the parent of `git rev-parse --git-common-dir`.
    It is read without running Git, which script tests may replace with fake commands on PATH.
    """
    try:
        line = (Path(root) / ".git").read_text().strip()
    except OSError:  # the main checkout's .git is a directory
        return None
    if not line.startswith("gitdir:"):
        return None
    private = Path(root) / line.removeprefix("gitdir:").strip()
    try:
        common = private / (private / "commondir").read_text().strip()
    except OSError:  # a submodule's .git file names a repository of its own
        return None
    # A worktree of a bare repository, such as a dispatched checkout on another Mac, has no main checkout.
    common = common.resolve()
    return common.parent if common.name == ".git" else None


def under_way(root):
    """Whether a cherry-pick, a revert or a merge may be under way in the checkout at root: whether its own Git directory
    holds what those keep there, read without running Git. True when that directory cannot be told."""
    private = Path(root) / ".git"
    try:
        if not private.is_dir():
            line = private.read_text().strip()
            if not line.startswith("gitdir:"): return True
            private = Path(root) / line.removeprefix("gitdir:").strip()
        kept = set(os.listdir(private))
        # Refs kept as a reftable hold CHERRY_PICK_HEAD and REVERT_HEAD in it, not as files.
        return "HEAD" not in kept or "reftable" in kept or \
            not kept.isdisjoint(("CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_HEAD", "MERGE_AUTOSTASH", "sequencer"))
    except (OSError, UnicodeError):
        return True


def project_name(root, config):
    """The project's name, as lane labels and timing history know it: queuekeeper.json's, else the directory name of
    its main checkout, since a linked worktree's directory is named for its session; else root's own, as given."""
    return config.get("name") or (main_checkout(root) or Path(root)).name
