"""Which copy of Queuekeeper the installed `qk` runs: a checkout of one landed commit that nothing ever moves.

Every `qk` loaded the shared checkout, which its queue's worker moves to origin/main only while no process runs from
it. With many sessions one always did: on 2026-12-03 it stayed behind for over six hours (vocaro/queuekeeper#179). The
command tools/install-checkout.py writes therefore runs from a copy instead, kept where a run's pinned folders are
(offload_host.pinned_checkout). A new command takes origin/main's, as the checkout last fetched it, and one that runs
keeps the copy it started with, as do the commands it starts.

`current`, a link beside the copies, names the one the installed command starts in. Its bin/qk looks whether
origin/main has moved, and if so makes that commit's copy, once and only if it imports, and hands over to it.
QUEUEKEEPER_ROOT then names the copy for what the command starts, as a project's hooks require, and QUEUEKEEPER_COPY
names it too, which says that it was chosen by this and not by a person (chosen): a worker, which keeps to the toolkit
a person names, follows origin/main all the same.

Only a main checkout on main has copies. One at a release tag runs that release, and a linked worktree runs itself.
This module's import costs every command, so what makes a copy is imported only then."""
import contextlib
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT, COPY, INSTALLED = "QUEUEKEEPER_ROOT", "QUEUEKEEPER_COPY", "QUEUEKEEPER_INSTALLED"
MAIN = "refs/remotes/origin/main"
LINK = "current"
TOUCH = 24 * 60 * 60  # a copy's last use is recorded this often, by which an unused one is pruned
IMPORT_LIMIT = 120  # seconds
KEEP_DAYS = 2  # how long a copy that is no longer the newest stays after its last use


def chosen(variables=None):
    """The copy variables name as chosen by this module, or None, as where a person named QUEUEKEEPER_ROOT."""
    variables = os.environ if variables is None else variables
    copy = variables.get(COPY)
    return copy if copy and copy == variables.get(ROOT) else None


def explicit(variables=None):
    """The Queuekeeper QUEUEKEEPER_ROOT names by a person's or a run's choice, or None."""
    variables = os.environ if variables is None else variables
    return None if chosen(variables) else variables.get(ROOT) or None


def without(variables):
    """variables without a copy this module chose, for a process that chooses its own Queuekeeper."""
    drop = {ROOT, COPY} if chosen(variables) else {COPY}
    return {key: value for key, value in variables.items() if key not in drop}


def usable(copy):
    copy = Path(copy)
    return (copy / "bin/qk").is_file() and (copy / "src/python/queuekeeper/cli.py").is_file()


def folder(checkout):
    """Where checkout's copies are: offload_host.pins_root(), then its name."""
    from . import offload_host
    return offload_host.pins_root() / Path(checkout).name


def link(checkout):
    return folder(checkout) / LINK


def linked(checkout):
    """The whole copy `current` names, or None."""
    copy = link(checkout).resolve()
    return copy if usable(copy) and copy.parent.with_name(f"{copy.parent.name}.ready").is_file() else None


def is_copy(root):
    """Whether root is such a copy, by where it is."""
    root = Path(root)
    return root.parent.with_name(f"{root.parent.name}.ready").is_file() and len(root.parent.name) == 40


def landed(checkout):
    """The commit checkout's origin/main names, read without Git where a file says it, or None."""
    git = Path(checkout) / ".git"
    try: return (git / MAIN).read_text().strip() or None
    except OSError: pass
    try:
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(f" {MAIN}"): return line.split()[0]
    except OSError: pass
    return None


def follows(checkout):
    """Whether checkout is a main checkout on main, the one kind that has copies."""
    try: return (Path(checkout) / ".git/HEAD").read_text().strip() == "ref: refs/heads/main"
    except OSError: return False


def newest(checkout, say=None):
    """The copy a new command of checkout runs from, made when origin/main has none yet; the one before it while
    another process makes it or when it does not import; or None, when the checkout runs itself."""
    checkout = Path(checkout)
    if not follows(checkout) or not (commit := landed(checkout)): return None
    copy, before = folder(checkout) / commit / checkout.name, linked(checkout)
    if before == copy.resolve():
        used(copy)
        return copy.resolve()
    if copy.parent.with_name(f"{commit}.failed").exists(): return before
    try: return make(checkout, commit, copy, say) or before
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        if say: say(f"no copy of Queuekeeper at {commit[:12]}: {error}; running from {before or checkout}")
        return before


def used(copy):
    ready = copy.parent.with_name(f"{copy.parent.name}.ready")
    with contextlib.suppress(OSError):
        if time.time() - ready.stat().st_mtime > TOUCH: os.utime(ready)


def make(checkout, commit, copy, say=None):
    """Make commit's copy and link it, or None while another process does or when it does not import."""
    from . import offload_host
    folder(checkout).mkdir(parents=True, exist_ok=True)
    with (folder(checkout) / "choosing").open("a") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return None
        made = Path(offload_host.pinned_checkout(checkout, checkout.name, commit, fetch=False)).resolve()
        why = imports(made)
        if why:
            copy.parent.with_name(f"{commit}.failed").write_text(why + "\n")
            raise RuntimeError(f"it does not import: {why}")
        swap = folder(checkout) / f".{LINK}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError): swap.unlink()
        swap.symlink_to(made, target_is_directory=True)
        os.replace(swap, link(checkout))
    prune_later(made, checkout)
    return made


def imports(copy):
    """None when copy imports what a command and a worker run, else why not. One that takes too long, as on a busy Mac,
    says nothing of the commit and is raised."""
    script = "import sys; sys.path.insert(0, sys.argv[1]); import queuekeeper.cli, queuekeeper.merge_queue"
    environment = {key: value for key, value in without(os.environ).items() if key not in (ROOT, "PYTHONPATH")}
    tried = subprocess.run([sys.executable, "-c", script, str(Path(copy) / "src/python")], cwd=copy, text=True,
                           capture_output=True, stdin=subprocess.DEVNULL, env=environment, timeout=IMPORT_LIMIT)
    said = [line.strip() for line in tried.stderr.splitlines() if line.strip()]
    return None if tried.returncode == 0 else said[-1] if said else f"exit {tried.returncode}"


def prune_later(copy, checkout):
    """Remove copies no longer used, in a process of its own: what uses one is read by a census that takes seconds."""
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                          "from queuekeeper import copies; copies.prune(sys.argv[2])",
                          str(Path(copy) / "src/python"), str(checkout)], cwd="/", env=without(os.environ),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def prune(checkout, days=KEEP_DAYS, processes=None):
    """Remove checkout's copies, but the newest, that no command has used for days and no process uses; those removed.
    One whose use cannot be read stays."""
    from . import disk, offload_host
    processes = disk.census() if processes is None else processes
    keep, removed = linked(checkout), []
    for copy, ready, clone in offload_host.stale_pins(days=days):
        if copy.parent.parent != folder(checkout) or copy.resolve() == keep: continue
        if disk.runners(processes, copy): continue
        if offload_host.remove_pin(copy, ready, clone, days=days): removed.append(copy)
    return removed


def start(home, say):
    """What the installed command runs from, told by its bin/qk, which is in home: a copy to hand over to or to go on
    in, named in the environment for what it starts; or None for home with none named. A command that another started
    from a copy keeps to that copy."""
    from . import git_state
    inherited = chosen()
    copy = inherited if inherited and usable(inherited) else newest(git_state.main_checkout(home) or home, say)
    if copy is None:
        clear()
        return None
    os.environ[ROOT] = os.environ[COPY] = str(copy)
    return Path(copy)


def clear():
    kept = without(os.environ)
    for name in (ROOT, COPY):
        if name not in kept: os.environ.pop(name, None)
