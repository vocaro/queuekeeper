"""Which projects' own plugins this account lets `qk` load: `qk plugins`.

A project's queuekeeper.json can name a plugin with a folder to load it from, and loading one runs its code here. A
command that runs the project's work, such as `qk run`, runs the project's code anyway, so it loads them and that
approves them for later. Any other command, such as `qk queue status` or `qk --help`, loads them only once they are
approved: at a terminal it asks, once, and elsewhere it leaves them out and says so. A plugin named with no folder is
one of the installed Queuekeeper's own and needs no approval.

An approval is this account's and this Mac's, kept beside the admission log, and covers one clone of the project and
each plugin by its name and its folder as queuekeeper.json writes them. It does not follow what the folder holds: a
later commit there loads as the approved one did.
"""
import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import select
import sys
import termios

from .git_state import main_checkout

# Set, to the project (Approvals.name), for the commands that a command running its work starts: the project's code runs
# already. Another project they look at needs its own approval.
RUNNING = "QUEUEKEEPER_PROJECT_WORK"
FOLDER = "project-plugins"
ANSWER = 60  # Seconds the question waits, so that a terminal nobody reads holds no command for long.
# The core's commands that run the project's work, by their first words. Queuekeeper's own plugins add theirs to
# plugins.RUNNERS and plugins.WORK.
WORK = {("run",), ("admit",), ("preflight",), ("pre-push",), ("land",), ("pr",), ("unittest",), ("remote", "run"),
        ("remote", "admit"), ("queue", "add"), ("queue", "run"), ("queue", "postflight-retry")}
HELP = {"-h", "--help", "--version"}


def asks_help(words):
    """Whether words, a command without its --project, ask only for help or the version."""
    return bool(HELP & set(words[:words.index("--")] if "--" in words else words))


def runs_work(words, added=()):
    """Whether words, a command without its --project, run the project's work, by WORK or by added, what plugins add. One
    of added given --status, such as `qk unity open --status`, only reads."""
    starts = lambda listed: any(tuple(words[:len(start)]) == start for start in listed)
    return not asks_help(words) and (starts(WORK) or starts(added) and "--status" not in words)


def dispatched():
    """Whether another Mac sent the work this command belongs to, to a checkout made here for it."""
    from . import offload_host
    return bool(os.environ.get(offload_host.DISPATCHER))


def repository(root):
    """The Git directory that the checkout at root shares with every worktree of its repository, bare or not, else root.
    Read without running Git, as git_state.main_checkout is."""
    root = Path(root)
    git = root / ".git"
    try: line = git.read_text().strip()
    except OSError: return git if git.is_dir() else root
    private = root / line.removeprefix("gitdir:").strip()
    try: return (private / (private / "commondir").read_text().strip()).resolve()
    except OSError: return private  # a submodule's own


class Approvals:
    """The approvals of the project checked out at root, one set for its main checkout and every worktree of it."""

    def __init__(self, root):
        from . import resources
        self.project = Path(main_checkout(root) or root).resolve()
        # The repository's own number and time of making name it, not its path, which can be spelled in another case,
        # change when the folder is renamed, or later hold another clone.
        try:
            found = os.stat(repository(root))
            self.name = f"{found.st_ino}-{int(getattr(found, 'st_birthtime', 0))}"
        except OSError: self.name = None
        self.path = resources.log_path().parent / FOLDER / f"{self.name}.json"
        self.load()

    def load(self):
        self.allowed, self.refused = set(), set()
        if self.name is None: return
        try: found = json.loads(self.path.read_text())
        except (OSError, ValueError): return
        if not isinstance(found, dict): return
        self.allowed, self.refused = (self.read(found.get(name)) for name in ("allowed", "refused"))

    @staticmethod
    def read(listed):
        return {tuple(entry) for entry in listed if isinstance(entry, list) and len(entry) == 2
                and all(isinstance(word, str) for word in entry)} if isinstance(listed, list) else set()

    def keep(self, entries, allow, *, unasked=False):
        """Record entries, each (module, folder as written), as allowed or refused, beside what another command has
        recorded since. unasked, for an approval nobody gave in words, leaves a refusal as it is."""
        if self.name is None: raise OSError(f"{self.project} could not be read")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with (self.path.parent / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.load()
            chosen = set(entries) - (self.refused if unasked else set())
            self.allowed = self.allowed | chosen if allow else self.allowed - chosen
            self.refused = self.refused - chosen if allow else self.refused | chosen
            staged = self.path.with_suffix(f".{os.getpid()}.tmp")
            staged.write_text(json.dumps({"schemaVersion": 1, "project": str(self.project), "allowed": sorted(self.allowed),
                                          "refused": sorted(self.refused)}, indent=2) + "\n")
            os.replace(staged, self.path)


def for_work(root):
    """The environment for a command that belongs to the work of the project at root, whatever its words say."""
    return {RUNNING: Approvals(root).name or ""}


def own(declared):
    """The plugins of declared, a checked "plugins" list, that load from a folder: (module, folder as written)."""
    return [(entry["module"], entry["path"]) for entry in declared if isinstance(entry, dict) and entry.get("path")]


def shown(project, entries):
    return [f"  {json.dumps(module)} from {json.dumps(str((project / folder).resolve()))}" for module, folder in entries]


def at_terminal():
    """Whether a person at the terminal can answer: one in the background there would be stopped for reading it."""
    try: return sys.stdin.isatty() and sys.stderr.isatty() and os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (AttributeError, OSError, ValueError): return False


def ask(approvals, entries):
    """Put the question to the person at the terminal and record a yes or a no. Any other answer, or none within ANSWER
    seconds, records nothing, and Ctrl-C ends the command. What was typed before the question answers something else."""
    with contextlib.suppress(OSError, termios.error): termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    print("\n".join([f"queuekeeper: {approvals.project} has plugins of its own, which run its code on this Mac:",
                     *shown(approvals.project, entries)]), file=sys.stderr)
    print("Load them, now and from now on? Answer yes only if you trust this project. [y/n] ", end="",
          file=sys.stderr, flush=True)
    answer = sys.stdin.readline() if select.select([sys.stdin], [], [], ANSWER)[0] else ""
    if not answer: print(file=sys.stderr)
    word = answer.strip().lower()
    if word not in ("y", "yes", "n", "no"): return
    try: approvals.keep(entries, word.startswith("y"))
    except OSError as error: print(f"queuekeeper: that answer could not be kept: {error}", file=sys.stderr)


def left_out(root, declared, *, work=False, may_ask=False):
    """The plugins of declared, the checked "plugins" of the project at root, that this command must not load, as
    (module, folder as written). work says that it runs the project's work, which approves what was not refused,
    unless other work started it; may_ask, that it may put the question to a person at the terminal."""
    entries = own(declared)
    if not entries: return []
    approvals, inside = Approvals(root), os.environ.get(RUNNING)
    if inside and inside == approvals.name or not inside and dispatched(): return []
    new = [entry for entry in entries if entry not in approvals.allowed | approvals.refused]
    if work:
        if new and not inside:
            with contextlib.suppress(OSError): approvals.keep(new, True, unasked=True)  # Else a later command asks.
        return []
    if new and may_ask and at_terminal(): ask(approvals, new)
    return [entry for entry in entries if entry not in approvals.allowed]


def without(resolved, skipped):
    """resolved, the (module, folder) pairs to load, without the skipped plugins, nor a plugin named with no folder
    that only a skipped plugin's folder would hold."""
    names = {module for module, _ in skipped}
    return [(module, folder) for module, folder in resolved if module not in names and (folder or importable(module))]


def importable(module):
    try: return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError): return False


def note(root, skipped):
    """Say on standard error that skipped were left out, and how to load them."""
    from .config import qk_said
    print(f"queuekeeper: left out this project's own plugins, {', '.join(module for module, _ in skipped)}, whose code "
          f"is not approved to run here, so commands and settings they add are missing. If you trust the project, run "
          f"`{qk_said('plugins allow', root)}` in {root}", file=sys.stderr, flush=True)


def main(argv, project=None):
    from . import config
    parser = argparse.ArgumentParser(prog="qk plugins", description="Show or choose whether qk loads the plugins this "
        "project keeps in a folder. Loading one runs its code on this Mac. Running the project's work, as with qk run or "
        "qk land, also approves those not refused.")
    parser.add_argument("action", nargs="?", choices=("allow", "refuse"),
                        help="allow or refuse every such plugin queuekeeper.json names now; without it, list them")
    args = parser.parse_args(argv)
    root = Path(project or ".").resolve()
    try: entries = own(config.plugins(json.loads((root / config.FILE).read_text()).get("plugins", [])))
    except (OSError, ValueError, AttributeError) as error:
        print(f"queuekeeper: {root / config.FILE}: {error}", file=sys.stderr)
        return 2
    if not entries:
        print("This project has no plugins of its own.")
        return 0
    approvals = Approvals(root)
    if args.action:
        try: approvals.keep(entries, args.action == "allow")
        except OSError as error:
            print(f"queuekeeper: could not keep that: {error}", file=sys.stderr)
            return 1
    for entry, line in zip(entries, shown(approvals.project, entries)):
        state = "allowed" if entry in approvals.allowed else "refused" if entry in approvals.refused else "not approved"
        print(f"{state}:{line[1:]}")
    return 0
