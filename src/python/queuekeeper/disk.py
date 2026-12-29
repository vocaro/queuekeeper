"""Inventory of the disk space Queuekeeper's own files take on a host, and removal only of what nobody owns.

`qk disk` measures what Queuekeeper leaves: each repository's lane results kept by commit, the merge queue's
checkouts, and what a plugin
adds (the Apple plugin: simulators and runtimes, Xcode's DerivedData, the SwiftPM cache and kept app builds).
What sessions and other workflows leave (worktrees, scratch folders, failure records, evidence archives) is
outside this inventory. It classifies each item:

- candidate: the rules prove that no session's live work is in it. `--delete` removes it, checking
  it again first, without asking and on a terminal or not: any session runs it when the volume
  runs short (the owner's decision, 2026-11-05, widening that of 2026-11-03, which had asked him
  for every category but simulators and runtimes). `--yes WHO` only names, in the ledger, who
  asked for the run.
- owner: nothing shows a session using it, but only the owner can say whether it is still
  wanted. The command that would remove it is printed; `--delete` never runs it.
- kept: it is in use, owned, of unclear ownership, or holds work or evidence.

`--dry-run` lists what `--delete` would remove. Without --delete nothing is changed.
Progress goes to stderr (Progress), so stdout's report and --json are unchanged, and stdout is line-buffered,
so a run whose output goes to a file or a pipe shows each line as it happens (vocaro/queuekeeper#212).
"""
import argparse
import contextlib
import fcntl
from dataclasses import asdict, dataclass, field
import datetime
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time

from .config import TOOLKIT_ROOT, qk_said, queuekeeper_command

CANDIDATE, OWNER, KEPT = "candidate", "owner", "kept"
STATUS_ORDER = {CANDIDATE: 0, OWNER: 1, KEPT: 2}
# The categories, in the order a report lists them and --delete removes them. A plugin adds its own (extend).
CATEGORIES = {"kept-results": "Lane results kept by commit beside the receipts (pruned by their rule)",
              "pinned-checkouts": "Checkouts runs are pinned to, of the folders projects' plugins load from",
              "pull-request-checkouts": "Checkouts qk pr check keeps per open pull request (removed by qk pr check)",
              "queue-workers": "The merge queue's checkouts, beside the main checkouts in queuekeeper-workers/",
              "farm-copies": "Copies of projects other Macs sent here, by folder name (listed only)"}
# --delete removes every candidate category without asking (the owner's decision, 2026-11-05, widening that
# of 2026-11-03 from simulators and runtimes to every candidate): a candidate is what the rules prove nobody
# owns, so it needs no second judgment; what only the owner can judge is an owner item, never removed.
# The categories whose every item a report lists by its path, however small.
ALWAYS_LISTED = {"pull-request-checkouts", "queue-workers"}
SEPARATORS = re.compile(r"[\s=,;\"']+")
DATA_VOLUME = "/System/Volumes/Data"
# The lock reason the merge queue gives a checkout of its old layout that it could not move while a process
# used it, once it has made the checkout afresh in its place (merge_queue.Worker.place).
RETIRED = "retired by the merge queue"
# Standard wait for a landed, unused primary queue checkout. A spare one, and one that a
# renamed project left, waits only for the ordinary idle window (worker_checkout).
WORKER_IDLE = 7 * 86400
# What git ls-remote prints when the repository a remote names no longer exists, as against a dropped connection
# or a refused key, which prove nothing (remote_gone).
GONE_REMOTE = re.compile(r"repository not found|repository '[^']*' not found|could not be found|does not exist", re.I)


@dataclass
class Item:
    category: str
    path: str
    status: str
    reason: str
    size: int = 0
    command: list = None
    idle: float = None
    location: str = None  # the directory on disk, when the path is a device's name
    # The working tree a folder a tool generates lies in, such as a Unity project's Library: --delete removes it
    # there only while git ignores it and tracks nothing in it (generated_in_worktree).
    worktree: str = None
    # How early under pressure --delete reaches the item (deletion_order): 0 for what frees the space du counts, higher
    # for what frees less, such as a clone of a template that stays. A plugin sets these, as it knows what its items share.
    rank: int = 0
    # Items that must go together, such as a pool's kind (its members, then its template); they take the longest idle
    # of the group in the order.
    group: str = None
    identity: str = None  # what must still match at removal, even if the path is a candidate again
    measured: bool = True  # False when size leaves out what was not measured in time (farm_copies)


@dataclass(frozen=True)
class Process:
    pid: int
    command: str = ""
    cwd: str = ""
    paths: tuple = ()
    args: str = ""
    parent: int = 0  # its parent's PID, 0 when the census did not say


# The free space, in GiB, below which work that fills the disk does not start (START_FREE) and a command running in
# an admission is stopped as unmeasured (RUN_FREE): each its environment variable and its default. On 2026-11-14 an
# ExampleLibrary gate ran out of space part way through and then hung for about 90 minutes, holding the queue and the whole
# host, with nothing checking free space before it started (vocaro/queuekeeper#162). Builds and result bundles take
# tens of GiB, so a whole-host, exclusive or building lane waits for START_FREE before admission; RUN_FREE is what a
# command needs to go on writing at all. START_FREE was 30 GiB for every project, sized for Xcode builds and result
# bundles, and kept a Unity lane that writes little waiting over an hour with 11 to 26 GiB free (vocaro/queuekeeper#288):
# its default became 10 GiB, five times RUN_FREE, which RUN_FREE still guards mid-run. On 2026-12-10 a whole-host gate
# stopped unmeasured with 852 MiB free after starting with the 10 GiB floor met, so the default is now 20 GiB
# (vocaro/queuekeeper#514); a project or lane that
# writes more says so with "disk": {"startFreeGB": N} in queuekeeper.json (config.start_free), which the variable
# overrides when it is set.
START_FREE = ("QUEUEKEEPER_START_FREE_GB", 20.0)
RUN_FREE = ("QUEUEKEEPER_RUN_FREE_GB", 2.0)
GIB = 1024 ** 3
# The free space, in GiB, below which `qk disk` loosens the idle limits of its rules (LOW_FREE), and the free space
# the loosened rules then aim for (GOAL_FREE): each its environment variable and its default. The standard limits
# keep a week of a pool's kinds and two weeks of an unused runtime, sized for a disk with room; on 2026-11-26 the
# first Mac had 46 GiB free and 157 GiB of simulators, nearly all kept by those limits, so `qk disk` offered 5 GiB
# (owner's decision, 2026-11-26: when space is at a premium, say under 50 GiB, delete more). Under LOW_FREE the
# limits shorten to their floors (loosen), and --delete removes the likeliest to free space first and stops when
# measured free space reaches GOAL_FREE (vocaro/queuekeeper#386); aiming above
# the trigger keeps one loosened run from leaving the volume just under it again. No rule that keeps an item for
# a use, a process, a reservation or an owner's decision loosens. Only critical space waives idle floors.
LOW_FREE = ("QUEUEKEEPER_DISK_LOW_GB", 50.0)
GOAL_FREE = ("QUEUEKEEPER_DISK_GOAL_GB", 100.0)
CRITICAL_FREE = 20 * GIB
IDLE_FLOOR = 3600.0
# How long the reclaim a lane that fills the disk runs before it starts (reclaim) may take, in seconds: an inventory
# with a cold du of every simulator and DerivedData folder took about 10 minutes on the first Mac in November 2026.
RECLAIM_TIMEOUT = 1800


def volume_usage(path=DATA_VOLUME):
    """(total, used, free) bytes of the volume that holds path, or None when it cannot be read."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.total, usage.used, usage.free


def reclaim(root, who, run=subprocess.run, timeout=RECLAIM_TIMEOUT):
    """Run `qk disk --delete` on this Mac, for the project at root so that its plugins' categories count, naming who in
    the ledger: None once it ran to the end, else why not, from the last line it printed. The lane that fills the disk
    runs it before it starts when the data volume is under LOW_FREE (cli.space_reclaimed). It frees stale files only;
    it does nothing about swap growth from booted simulators (vocaro/queuekeeper#514)."""
    command = queuekeeper_command(root, ["disk", "--delete", "--yes", who])
    try:
        done = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                   timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return f"it could not run: {error}"
    if done.returncode == 0: return None
    said = [line.strip() for line in f"{done.stdout or ''}\n{done.stderr or ''}".splitlines() if line.strip()]
    return f"it exited {done.returncode}" + (f": {said[-1]}" if said else "")


def free_floor(setting, configured=None):
    """A free-space floor in force, (GiB, its variable, where it comes from): its environment variable when set, else
    configured, a (GiB, where) the project's settings give (config.start_free), else its default. A variable that is
    no number at or above 0 raises ValueError naming it."""
    variable, default = setting
    raw = os.environ.get(variable)
    if raw is None and configured is not None: return float(configured[0]), variable, configured[1]
    if raw is None: return default, variable, "the default"
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not value >= 0:
        raise ValueError(f"{variable}={raw} is not a number of GiB at or above 0")
    return value, variable, "set in the environment"


def floor_words(floor, variable, whence):
    """A floor free_floor gives, in words that say where it comes from: its variable's, or a setting's."""
    if whence in ("the default", "set in the environment"): return f"{variable}={floor:g} GiB ({whence})"
    return f"{floor:g} GiB ({whence}; {variable} overrides it)"


def short_of_space(setting, paths=(DATA_VOLUME,), configured=None, root=None):
    """Why the volumes that hold paths have less free space than setting's floor (free_floor, with configured), in
    words that name the volume, what it has free, the floor and where it comes from, or None when each has enough. A
    volume whose usage cannot be read is never short: a missing reading stops no work. The commands it names run
    Queuekeeper as the project at root runs it (config.qk_words)."""
    floor, variable, whence = free_floor(setting, configured)
    seen = set()
    for path in paths:
        try:
            device = os.stat(path).st_dev
        except OSError:
            continue
        if device in seen: continue
        seen.add(device)
        found = volume_usage(path)
        if found is None or found[2] >= floor * GIB: continue
        return (f"the volume of {path} has {human(found[2])} free, below {floor_words(floor, variable, whence)}; "
                f"`{qk_said('disk --delete', root)}` removes what nobody owns, and `{qk_said('disk', root)}` lists "
                "what takes the space")
    return None


def account_home():
    """The account's home from the password database, so a private HOME joins the same view."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def canonical(path):
    """Compare /tmp and /var paths with the /private paths lsof reports."""
    path = os.path.normpath(str(path))
    for alias in ("/tmp", "/var", "/etc"):
        if path == alias or path.startswith(alias + "/"): return "/private" + path
    return path


def within(path, root):
    path, root = canonical(path), canonical(root).rstrip("/")
    return path == root or path.startswith(root + "/")


def human(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB": return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def age(seconds):
    if seconds is None: return "unknown"
    if seconds < 2 * 3600: return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400: return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.1f} days"


def path_state(path):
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


def scoped_use(run, path, pattern, *, directory=True):
    """Only request matching PIDs. Our open descriptor is a positive control for lsof."""
    try:
        args = run(["pgrep", "-aif", pattern], capture_output=True, text=True, timeout=120)
        if args.returncode == 0: return "a process names this item"
        if args.returncode != 1 or args.stderr: return "could not check process arguments"
        descriptor = os.open(path, os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_RDONLY | os.O_NONBLOCK))
        try:
            opened = run(["lsof", "-nP", "-t", "+w", *(["+D"] if directory else []), str(path)],
                         capture_output=True, text=True, timeout=600)
        finally:
            os.close(descriptor)
        pids = set(opened.stdout.split())
        # macOS lsof returns 1 when any name in +D is unmatched, even when our open
        # descriptor matched. Require that match and a scan with no warnings.
        if opened.returncode not in (0, 1) or opened.stderr or str(os.getpid()) not in pids:
            return "could not verify open files"
        if len(pids) > 1: return "a process has an open file or working directory inside"
    except (OSError, subprocess.SubprocessError):
        return "could not verify process use"
    return None


def census(run=subprocess.run):
    """Every process this account can see, with its working directory, open paths and arguments."""
    listing = run(["lsof", "-nP", "-w", "-F", "pcfn"], capture_output=True, text=True, timeout=600).stdout
    found, entry, descriptor = {}, None, None
    for line in listing.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p": entry = found.setdefault(int(value), {"command": "", "cwd": "", "paths": set()})
        elif entry is None: continue
        elif tag == "c": entry["command"] = value
        elif tag == "f": descriptor = value
        elif tag == "n" and value.startswith("/"):
            if descriptor == "cwd": entry["cwd"] = value
            else: entry["paths"].add(value)
    arguments, parents = {}, {}
    for line in run(["ps", "-Aww", "-o", "pid=,ppid=,args="], capture_output=True, text=True, timeout=120).stdout.splitlines():
        pid, parent, args = (line.split(None, 2) + ["", ""])[:3]
        if pid.isdigit():
            arguments[int(pid)] = args.strip()
            if parent.isdigit(): parents[int(pid)] = int(parent)
    # Without a census nothing can be shown unused, so fail rather than report candidates.
    if not found or not arguments: raise RuntimeError("could not list processes with lsof and ps")
    own = os.getpid()
    return [Process(pid, entry["command"], entry["cwd"], tuple(sorted(entry["paths"])), arguments.get(pid, ""),
                    parents.get(pid, 0))
            for pid, entry in found.items() if pid != own] + \
           [Process(pid, args=args, parent=parents.get(pid, 0)) for pid, args in arguments.items()
            if pid not in found and pid != own]


class Usage:
    """Answers which live process uses a path, from one census of the host."""

    def __init__(self, processes):
        self.by_path = {}
        self.arguments = [(process, process.args.upper()) for process in processes]
        for process in processes:
            uses = [(process.cwd, "working directory")] + [(name, "open file") for name in process.paths]
            uses += [(token, "argument") for token in SEPARATORS.split(process.args) if token.startswith("/")]
            for value, how in uses:
                value = canonical(value) if value else ""
                # Register every ancestor, so a lookup finds any use at or below a path.
                while value not in ("", "/") and value not in self.by_path:
                    self.by_path[value] = (process, how)
                    value = os.path.dirname(value)

    def of(self, path):
        return self.by_path.get(canonical(os.path.realpath(path))) or self.by_path.get(canonical(path))

    def naming(self, text):
        text = text.upper()
        return next((process for process, arguments in self.arguments if text in arguments), None)


def users(processes, path, apart=()):
    """The processes whose working directory, an open file or an argument is at or below path, and not
    below any of apart: what a process started from a checkout still holds there."""
    def inside(value):
        return bool(value) and within(value, path) and not any(within(value, other) for other in apart)
    return [process for process in processes
            if any(inside(value) for value in [process.cwd, *process.paths,
                                               *(token for token in SEPARATORS.split(process.args) if token.startswith("/"))])]


def runners(processes, root, apart=(), placed=lambda process: True):
    """(process, how, path) for each process that may run code from root's own tree: its working directory, an open
    file or an argument is below root, not at root itself and not below any of apart, where an argument relative to
    its working directory counts when it names a file there, or a folder by a path with a slash. A process whose only tie is root itself, a
    session's project root passed as an argument or a helper it started there, runs nothing from the tree; a run
    from root, such as `python3 scripts/qk`, names a file below it. A working directory
    counts only for a process placed says may load code from it; its relative arguments still resolve there. An
    open directory that holds a folder of apart, as `.claude` holds a session's worktrees, is passed over too: a
    handle on a directory, which is all `git fsmonitor--daemon` keeps on the folders above a worktree it watches,
    loads nothing from the tree, while an open file below it, a working directory or an argument still counts
    (vocaro/queuekeeper#538)."""
    top = canonical(root)
    above = [canonical(other).rstrip("/") + "/" for other in apart]
    def below(value):
        return bool(value) and canonical(value) != top and within(value, root) \
            and not any(within(value, other) for other in apart)
    found = []
    for process in processes:
        uses = [(process.cwd, "working directory")] if placed(process) else []
        uses += [(name, "open file") for name in process.paths
                 if not (any(own.startswith(canonical(name).rstrip("/") + "/") for own in above) and os.path.isdir(name))]
        for token in SEPARATORS.split(process.args):
            if token.startswith("/"): uses.append((token, "argument"))
            elif token and not token.startswith("-") and process.cwd and within(process.cwd, root):
                # A bare word that happens to name a folder there, as a session's options name `skills`, is not a path.
                named = os.path.join(process.cwd, token)
                if os.path.isfile(named) or ("/" in token and os.path.exists(named)): uses.append((named, "argument"))
        hit = next(((how, value) for value, how in uses if below(value)), None)
        if hit: found.append((process, *hit))
    return found


def described(use):
    process, how = use
    return f"PID {process.pid} ({process.command or process.args.split(' ')[0] or '?'}) has its {how} inside"


class Progress:
    """Progress lines on stderr while `qk disk` works, at most one each interval apart from the forced ones, which
    mark the start of a pass or a removal. On 2026-11-17 a separate cleanup command,
    ran for over half an hour with three lines in its log, and only its ledger showed how far it had got
    (vocaro/queuekeeper#212)."""
    INTERVAL = 10.0

    def __init__(self, write=None, interval=INTERVAL, clock=time.monotonic):
        self.write = write or (lambda line: print(line, file=sys.stderr, flush=True))
        self.interval, self.clock, self.last = interval, clock, None

    def __call__(self, line, force=False):
        now = self.clock()
        if not force and self.last is not None and now - self.last < self.interval: return
        self.last = now
        self.write(line)


def quiet(line, force=False):
    """No progress, for an inventory nobody watches."""


class Sizes:
    """Allocated sizes from du, primed by one pass over each large root. progress hears of each pass (begin), each
    du priming pass and, throttled, each item checked."""

    def __init__(self, run=subprocess.run, measure=True, progress=quiet):
        self.run, self.measure, self.known, self.unreadable = run, measure, {}, []
        self.progress, self.stage, self.checked = progress, "", 0

    def begin(self, stage):
        """Start a pass of the inventory, such as a category's, whose items checked are then counted."""
        self.stage, self.checked = stage, 0
        self.progress(f"Inventorying {stage}.", force=True)

    def prime(self, root, depth, place=""):
        if not self.measure or not os.path.isdir(root): return
        self.progress(f"Measuring {root} in one du pass{place}.", force=True)
        result = self.run(["du", "-k", "-x", "-d", str(depth), str(root)], capture_output=True, text=True)
        self._read(result)

    def _read(self, result):
        for line in result.stdout.splitlines():
            kilobytes, _, path = line.partition("\t")
            if kilobytes.isdigit(): self.known[canonical(path)] = int(kilobytes) * 1024
        # An iCloud placeholder answers "Resource deadlock avoided" and takes no local space.
        self.unreadable += [line[4:].rsplit(": ", 1)[0] for line in result.stderr.splitlines()
                            if line.startswith("du: ") and not line.endswith("Resource deadlock avoided")]

    def of(self, path):
        self.checked += 1
        self.progress(f"Inventorying {self.stage or 'the items'}: {self.checked} items checked, now {path}.")
        if not self.measure: return 0
        key = canonical(path)
        if key not in self.known:
            self._read(self.run(["du", "-skx", str(path)], capture_output=True, text=True))
            self.known.setdefault(key, 0)
        return self.known[key]


@dataclass
class Host:
    """Everything the inventory reads from the machine, so tests can supply it. A plugin's items read more,
    from a subclass it names in extend."""
    home: Path
    development: Path
    now: float
    min_idle: float
    processes: list
    temp_roots: list = field(default_factory=list)
    offload_host: str = None  # the first of the farm's Macs, when this Mac sends work to one
    offload_hosts: tuple = ()  # the farm's Macs that take work now, by their SSH destinations, in order
    run: object = subprocess.run
    # The idle limit, in seconds, the loosened rules use when the volume is short of space (loosen), or None for
    # the standard limits.
    cutoff: float = None
    scoped: bool = False  # the plugin checks use at the target instead of taking a host census
    target: str = None  # rechecking just this item before removing it
    critical: bool = False

    def window(self, standard, floor=IDLE_FLOOR):
        return window(self, standard, floor)

    @classmethod
    def current(cls, min_idle, development=None, run=subprocess.run):
        host = cls.local(min_idle, development, run)
        host.processes = census(run)
        host.offload_host, host.offload_hosts = farm_mac(), farm_macs()
        return host

    @classmethod
    def local(cls, min_idle, development=None, run=subprocess.run):
        home = account_home()
        temp = [(Path("/private/tmp"), 6)]
        user_temp = run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip()
        if user_temp: temp.append((Path(os.path.realpath(user_temp)), 2))
        return cls(home=home, development=Path(development or home / "Development"), now=time.time(),
                   min_idle=min_idle, processes=[], temp_roots=temp, run=run)


def window(host, standard, floor=IDLE_FLOOR):
    """The idle limit, in seconds, of a rule whose standard limit is standard: that, or under pressure the host's
    loosened cutoff, never above standard and never below floor (or standard, when that is lower). A host with no
    cutoff keeps the standard limits. Critical space waives the floor."""
    cutoff = getattr(host, "cutoff", None)
    if getattr(host, "critical", False): return 0.0
    if cutoff is None: return standard
    return max(min(floor, standard), min(standard, cutoff))


# What a plugin adds to the inventory (extend): the functions that list its items, those that name the
# folders one du pass measures, and the Host its items read.
PLUGIN_ITEMS, PLUGIN_PRIMES, PLUGIN_HOSTS = [], [], []
PLUGIN_CATEGORIES = {}  # each of PLUGIN_ITEMS, to the categories it lists, which its progress line names
SCOPED = set()  # categories that can check use independently, without the host census


def extend(categories, items, prime=None, host=None, scoped=()):
    """Add a plugin's disk items: `categories` maps each of its categories to its title; `items(host, usage,
    sizes, wanted)` lists the items of those in `wanted`; `prime(host)` gives the (folder, depth) pairs worth one
    du pass each; `host` is a subclass of Host that reads what its items need. Adding the same items twice
    changes nothing. Categories in scoped must check use themselves when host.scoped, and honor host.target
    for a fresh per-item check before removal."""
    if items in PLUGIN_ITEMS: return
    CATEGORIES.update(categories)
    SCOPED.update(scoped)
    PLUGIN_ITEMS.append(items)
    PLUGIN_CATEGORIES[items] = list(categories)
    if prime: PLUGIN_PRIMES.append(prime)
    if host: PLUGIN_HOSTS.append(host)


def host_class():
    """The Host the inventory reads: the last a plugin named, or this module's."""
    return PLUGIN_HOSTS[-1] if PLUGIN_HOSTS else Host


def git_environment():
    # A hook's exported GIT_DIR and its relatives would point every command at one repository.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["GIT_OPTIONAL_LOCKS"] = "0"  # status must not refresh another session's index
    return environment


def git(run, cwd, *arguments, timeout=300):
    return run(["git", "-C", str(cwd), *arguments], capture_output=True, text=True, timeout=timeout,
               env=git_environment())


def reflog_activity(path):
    """Read the event times, so a maintenance rewrite does not make an old reflog new."""
    try: info = path.lstat()
    except OSError: return 0
    if not stat.S_ISREG(info.st_mode): return info.st_mtime
    latest = 0
    try:
        with path.open("rb") as log:
            for line in log:
                header = line.rstrip(b"\n").split(b"\t", 1)[0]
                match = re.fullmatch(rb"[0-9a-f]{40,64} [0-9a-f]{40,64} .+> ([0-9]{1,12}) [+-][0-9]{4}",
                                     header)
                if not match: return info.st_mtime
                latest = max(latest, int(match[1]))
    except OSError:
        return info.st_mtime
    return latest or info.st_mtime


def last_activity(path):
    """The newest change to a directory, its top-level entries and, for a worktree, its Git state."""
    path = Path(path)
    paths = [path]
    times = []
    try: paths += list(path.iterdir())
    except OSError: pass
    try:
        text = (path / ".git").read_text()
        if text.startswith("gitdir:"):
            gitdir = Path(text.split(":", 1)[1].strip())
            gitdir = gitdir if gitdir.is_absolute() else path / gitdir
            paths += [gitdir / "HEAD", gitdir / "index"]
            times.append(reflog_activity(gitdir / "logs/HEAD"))
    except OSError: pass
    for candidate in paths:
        try: times.append(candidate.lstat().st_mtime)
        except OSError: pass
    return max(times) if times else 0.0


def main_checkouts(host):
    if not host.development.is_dir(): return []
    return sorted(path for path in host.development.iterdir() if (path / ".git").is_dir())


def cache_item(host, usage, sizes, category, path, reason):
    idle = host.now - last_activity(path)
    use = usage.of(path)
    if use: return Item(category, str(path), KEPT, "in use: " + described(use), sizes.of(path), None, idle)
    if idle < window(host, host.min_idle):
        return Item(category, str(path), KEPT, f"{reason}, but changed {age(idle)} ago", sizes.of(path), None, idle)
    return Item(category, str(path), CANDIDATE, f"{reason}; no process; idle {age(idle)}", sizes.of(path),
                ["rm", "-rf", "--", str(path)], idle)


def project_workspace(host, workspace):
    """Whether a workspace lies where the projects build: their checkouts or the temporary roots."""
    return any(within(workspace, root) for root in [host.development, *(root for root, _ in host.temp_roots)])


def kept_results(host, usage, sizes):
    """Each repository's lane results kept by commit beside its receipts, .git/queuekeeper/remote/COMMIT/
    LANE.results/ and earlier attempts' LANE.attempts/ (remote.keep), counted, with those past their rule
    (remote.KEPT_RESULTS_RULE) as one candidate, which `qk remote prune-results` removes, leaving every receipt
    (historical issue 218)."""
    from . import remote  # remote imports this module
    items = []
    for main in main_checkouts(host):
        base = main / ".git/queuekeeper/remote"
        found = remote.all_kept_results(base)
        if not found: continue
        counted = ", ".join(f"{lane} at {len(folders)} commit{'s' if len(folders) != 1 else ''}"
                            for lane, folders in sorted(found.items()))
        gone = remote.results_past_rule(base)
        idle = host.now - max(remote.kept_results_at(folder) for folders in found.values() for folder in folders)
        use = usage.of(base)
        if use:
            items.append(Item("kept-results", str(base), KEPT, f"{counted}; in use: {described(use)}", sizes.of(base),
                              None, idle))
        elif gone:
            items.append(Item("kept-results", str(base), CANDIDATE, f"{counted}; {len(gone)} past the rule, which "
                              f"{remote.KEPT_RESULTS_RULE}", sum(sizes.of(folder) for folder in gone),
                              ["python3", str(TOOLKIT_ROOT / "bin/qk"), "remote", "prune-results", str(main)], idle))
        else:
            items.append(Item("kept-results", str(base), KEPT, f"{counted}; none past the rule, which "
                              f"{remote.KEPT_RESULTS_RULE}", sum(sizes.of(part) for folders in found.values() for folder in folders
                                                       for part in remote.kept_folders(folder)),
                              None, idle))
    return items


def pinned_checkouts(host, usage, sizes):
    """This Mac's checkouts of the folders projects' plugins load from, one for each commit a run pinned
    (offload_host.pinned_checkout), counted, with those no run has used for offload_host.PIN_DAYS days and no process
    uses as one candidate, which `qk disk --prune-pins` removes. A commit's ready file left with no checkout beside
    it, once the checkout was removed some other way, is counted and offered too (vocaro/queuekeeper#360)."""
    from . import offload_host  # which imports nothing of the toolkit
    root = offload_host.pins_root()
    if not root.is_dir(): return []
    found = [path for path in sorted(root.glob("*/*")) if path.is_dir() and not path.is_symlink()]
    days = 0 if getattr(host, "critical", False) else offload_host.PIN_DAYS
    listed = offload_host.stale_pins(days=days, now=host.now)
    markers = [ready for checkout, ready, _ in listed if orphaned_pin(checkout)]
    if not found and not markers: return []
    stale = [checkout for checkout, _, _ in listed if not orphaned_pin(checkout) and not usage.of(checkout)]
    counted = f"{len(found)} checkout{'s' if len(found) != 1 else ''} of {len({path.parent for path in found})} folder(s)"
    if markers:
        counted += f", and {len(markers)} ready file{'s' if len(markers) != 1 else ''} with no checkout left"
    rule = f"one stays until no run has used it for {days} days" if days else "no idle wait at critical space"
    idle = host.now - max(path.stat().st_mtime for path in found + markers)
    if stale or markers:
        past = f"{len(stale) or 'none'} past the rule: {rule}"
        flags = ["--critical"] if not days else []
        return [Item("pinned-checkouts", str(root), CANDIDATE, f"{counted}; {past}",
                     sum(sizes.of(path) for path in stale + markers),
                     ["python3", str(TOOLKIT_ROOT / "bin/qk"), "disk", "--prune-pins", *flags], idle)]
    return [Item("pinned-checkouts", str(root), KEPT, f"{counted}; none past the rule: {rule}",
                 sum(sizes.of(path) for path in found), None, idle)]


def pull_request_checkouts(host, usage, sizes):
    """Each checkout qk pr check keeps for a pull request, .git/queuekeeper-pr-checks/NUMBER in a project's main
    checkout, with its build output (vocaro/queuekeeper#397). Each is kept: the next qk pr check removes one once GitHub
    says its pull request is merged or closed (pull_requests.dispose), which is no fact this inventory can read."""
    items = []
    for main in main_checkouts(host):
        folder = main / ".git/queuekeeper-pr-checks"
        if not folder.is_dir(): continue
        for path in sorted((path for path in folder.iterdir() if path.is_dir() and path.name.isdigit()),
                           key=lambda path: int(path.name)):
            use = usage.of(path)
            reason = (f"{main.name} pull request {path.name}'s checkout, kept so that its checks build warm; the next "
                      "qk pr check removes it once GitHub says the pull request is merged or closed"
                      + (f"; in use: {described(use)}" if use else ""))
            items.append(Item("pull-request-checkouts", str(path), KEPT, reason, sizes.of(path), None,
                              host.now - last_activity(path)))
    return items


def gitdir_of(checkout):
    """The Git directory a linked checkout's .git file names, or None when it has none."""
    try: text = (Path(checkout) / ".git").read_text()
    except OSError: return None
    if not text.startswith("gitdir:"): return None
    gitdir = Path(text.split(":", 1)[1].strip())
    return gitdir if gitdir.is_absolute() else Path(checkout) / gitdir


def common_of(gitdir):
    """The common Git directory of a linked checkout's Git directory, which its commondir file names."""
    try: named = Path((gitdir / "commondir").read_text().strip())
    except OSError: return Path(os.path.normpath(gitdir.parent.parent))
    return Path(os.path.normpath(named if named.is_absolute() else gitdir / named))


def waiting_entries(main):
    """The IDs of the entries in main's merge queue that still wait: queued, testing or passed."""
    from . import merge_queue  # which imports this module
    found = []
    for path in sorted((main / ".git/queuekeeper-queue/entries").glob("*.json")):
        try: state = json.loads(path.read_text()).get("state")
        except (OSError, ValueError, AttributeError): state = merge_queue.QUEUED  # unreadable: count it as waiting
        if state not in (merge_queue.LANDED, merge_queue.FAILED, merge_queue.CONFLICT, merge_queue.REMOVED):
            found.append(path.stem)
    return found


def remote_gone(run, main):
    """The words saying that main's origin names a repository that no longer exists, or None: when main has no origin,
    the remote answers, or the failure says nothing of the repository, such as a dropped connection or a refused
    key."""
    try:
        url = git(run, main, "remote", "get-url", "origin", timeout=30)
        if url.returncode != 0 or not url.stdout.strip(): return None
        listed = run(["git", "ls-remote", "--", url.stdout.strip(), "HEAD"], capture_output=True, text=True, timeout=60,
                     env={**git_environment(), "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError): return None
    if listed.returncode == 0 or not GONE_REMOTE.search(listed.stderr or ""): return None
    return f"its origin, {url.stdout.strip()}, says the repository is not found"


def queue_workers(host, usage, sizes):
    """The merge queue's checkouts of each project, DEVELOPMENT/queuekeeper-workers/NAME/ (merge_queue.Queue.home):
    the worker's checkout, the toolkit's copy and those beside them for a bisect's newer half, a stacked gate or a
    docs round. The queue locks each (merge_queue.CHECKOUT_REASON, BESIDE_REASON and TOOLKIT_REASON), so no sweep
    took them, and on 2026-11-27 the workers of four projects whose repositories were deleted stayed
    (vocaro/queuekeeper#407).

    A project's whole folder is a candidate when its repository is gone, no process uses the folder and it is idle:
    no checkout under DEVELOPMENT names the project and its own checkout's Git directory is gone, so no queue entry
    can wait in it, or its main checkout's origin says the repository is not found and no entry waits there. A
    project that is still there keeps its checkouts until they are proven landed, unused and idle for WORKER_IDLE, or
    for the ordinary idle window those beside its own (spare_worker).

    A project whose main checkout has another name now (renamed_project) needs the same proofs of each checkout, but
    not WORKER_IDLE. The checkout NAME/NAME goes last, and only once those beside it can go: its registration is all
    that ties them to the project, and without it the folder would read as a gone project's, which needs no proofs."""
    from . import merge_queue, worktree_links  # merge_queue imports this module
    root = host.development / merge_queue.QUEUES
    if not root.is_dir(): return []
    items = []
    for home in sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()):
        name, main = home.name, host.development / home.name
        children = sorted(path for path in home.iterdir() if path.is_dir() and not path.is_symlink())
        idle = host.now - max([last_activity(home), *map(last_activity, children)])
        use = usage.of(home)
        present = (main / ".git").is_dir()
        own = gitdir_of(home / name)
        gone = None
        # A .git file or a Git directory that cannot be read is not gone.
        if not present and worktree_links.missing(own or home / name / ".git"):
            gone = (f"no checkout under {host.development} names {name}, and its checkout's Git directory is gone, "
                    "so no queue entry can wait for it")
        elif present and not use and idle >= window(host, host.min_idle) and not waiting_entries(main):
            # Asked once a host, as loosen lists the inventory again at each limit it tries.
            remotes = host.__dict__.setdefault("gone_remotes", {})
            if main not in remotes: remotes[main] = remote_gone(host.run, main)
            gone = remotes[main]
            if gone: gone += ", and no entry waits in its queue"
        if gone:
            words = f"{name}'s merge queue checkouts, whose repository is gone: {gone}"
            if use:
                items.append(Item("queue-workers", str(home), KEPT, f"{words}; in use: {described(use)}",
                                  sizes.of(home), None, idle))
            elif idle < window(host, host.min_idle):
                items.append(Item("queue-workers", str(home), KEPT, f"{words}; but changed {age(idle)} ago",
                                  sizes.of(home), None, idle))
            else:
                items.append(Item("queue-workers", str(home), CANDIDATE, f"{words}; no process; idle {age(idle)}; "
                                  "`qk queue reclaim` in the toolkit then forgets its copy's registration",
                                  sizes.of(home), ["rm", "-rf", "--", str(home)], idle))
            continue
        renamed = renamed_project(home)
        if renamed: children.sort(key=lambda child: child.name == name)
        listed = [worker_checkout(host, usage, sizes, name, child, renamed) for child in children]
        if renamed:
            for item in listed: item.group = str(home)  # so that they go in this order under pressure too
            last, left = listed[-1], [Path(item.path).name for item in listed[:-1] if item.status != CANDIDATE]
            if last.status == CANDIDATE and left:
                last.status, last.command = KEPT, None
                last.reason += f"; but kept as long as {', '.join(left)} beside it, to show whose that is"
        items += listed
    return items


def renamed_project(home):
    """The main checkout of the project whose merge queue made home, DEVELOPMENT/queuekeeper-workers/NAME, when that
    checkout has another name now, or None when that is not proven. No checkout under DEVELOPMENT is called NAME, and
    NAME/NAME is registered, with the lock only the queue gives its own checkout, in a main checkout there.

    That project's queue never uses home again: it makes its checkouts in a folder of its main checkout's name
    (merge_queue.Queue.home), so home would be used again only by a project called NAME, whose checkout would be
    there. On 2026-12-26 two renamed projects had left 8 GiB so, which no rule reached."""
    from . import merge_queue, worktree_links, worktree_ownership
    development, checkout = home.parent.parent, home / home.name
    if not worktree_links.missing(development / home.name / ".git"): return None
    gitdir = gitdir_of(checkout)
    if gitdir is None or canonical(checkout) != canonical(checkout.resolve()): return None
    common = common_of(gitdir)
    if common.name != ".git" or canonical(common.parent.parent) != canonical(development): return None
    registration = worktree_ownership.registration(common, checkout)
    if (not registration or registration["admin"].resolve() != gitdir.resolve()
            or registration["reason"] != merge_queue.CHECKOUT_REASON): return None
    return common.parent


def worker_role(name, child):
    """What the merge queue of project name uses its checkout child for, and so when it makes it again."""
    from . import merge_queue  # which imports this module
    roles = {name: "every gate", f"{name}{merge_queue.BESIDE_SUFFIX}": "a bisect's newer half or a stacked gate",
             f"{name}{merge_queue.DOCS_SUFFIX}": "a docs round beside a code gate",
             f"{name}{merge_queue.ISOLATION_STACK_SUFFIX}": "an isolation stack's probes"}
    return roles.get(child.name, "its rounds, as the copy of the toolkit they run")


def spare_worker(child):
    """Whether child is one of the checkouts beside its queue's own, NAME/NAME: used only now and then, for a bisect's
    newer half, a stacked gate or a docs round, so its builds are worth less than those every gate comes back to."""
    from . import merge_queue  # which imports this module
    return child.name in {child.parent.name + suffix for suffix in (
        merge_queue.BESIDE_SUFFIX, merge_queue.DOCS_SUFFIX, merge_queue.ISOLATION_STACK_SUFFIX)}


def failure_evidence_in(main, child, since):
    """The ID of an entry of main's queue that failed at or after since and whose record names a file still in child,
    such as its gate's results, or None. An entry whose record cannot be read counts as waiting (waiting_entries)."""
    from . import merge_queue  # which imports this module
    within_child = re.compile(re.escape(str(child)) + r'/[^"\\\s]*')
    for path in sorted((main / ".git/queuekeeper-queue/entries").glob("*.json")):
        try:
            text = path.read_text()
            entry = json.loads(text)
            if entry.get("state") == merge_queue.FAILED and entry.get("settled", since) >= since \
                    and any(os.path.exists(name.rstrip(".,:;)")) for name in within_child.findall(text)): return path.stem
        except (OSError, ValueError, AttributeError, TypeError): continue
    return None


def untraced(host, main, child, head):
    """Why the commits of head that origin/main lacks are not all proven to come from settled entries of main's queue,
    or None when they are (vocaro/queuekeeper#695). The caller has found no entry waiting there, so each with a record
    is settled. The queue puts entries on origin/main in a spare checkout, and one
    that lands from another checkout or in another order gets another hash, so head never becomes an ancestor of main.

    The proof is the queue's own: its journal says which entries it gated at head, and at a commit below it, as for a
    stacked gate on the batch before it. Each commit must be one of those entries' own or, as Worker.matched tells a
    landing's commits, have the author, author date and subject of one, which a cherry-pick keeps. An original commit
    that Git no longer has proves nothing, and a pull request's merge is told by the head it merged."""
    from . import events
    form = "--format=%H%x00%P%x00%an%x00%ae%x00%at%x00%s"
    def commits(*arguments):
        listed = git(host.run, child, "log", "--no-show-signature", form, *arguments)
        if listed.returncode: raise OSError("its commits cannot be read")
        return {fields[0]: (fields[1].split(), tuple(fields[2:]))
                for fields in (line.split("\0") for line in listed.stdout.split("\n") if line)}
    directory = main / ".git/queuekeeper-queue"
    ahead = commits(f"refs/remotes/origin/main..{head}")
    gated = {}
    for event in events.read(directory, kinds=("round.began", "gate.began")):
        if event.get("head") in ahead: gated.setdefault(event["head"], set()).update(event.get("entries") or ())
    if not gated.get(head): return f"its queue's journal names no entry it gated at {head[:12]}"
    own, tips = set(), set()
    for identifier in sorted(set().union(*gated.values())):
        try: entry = json.loads((directory / "entries" / f"{identifier}.json").read_text())
        except (OSError, ValueError): return f"the record of {identifier} cannot be read"
        own.update(entry.get("commits") or ())
        if entry.get("pullRequest"): tips.add(entry.get("tip"))
    known = {identity for _, identity in commits("--no-walk", "--ignore-missing", *sorted(own)).values()} if own else set()
    for commit, (parents, identity) in ahead.items():
        merged = len(parents) == 2 and parents[1] in tips
        if commit not in own and not merged and (len(parents) != 1 or identity not in known):
            return f"{commit[:12]} is not traced to a settled entry of its queue"
    return None


def worker_project(child):
    """The main checkout whose queue owns this worker folder: that of the folder's name, or the one renamed since."""
    return renamed_project(child.parent) or child.parent.parent.parent / child.parent.name


def worker_proof(host, child):
    """(why an idle worker must be kept, None), or (None, what proves its commits need no keeping) when its ownership
    and that are proven."""
    from . import merge_queue, worktree_ownership
    main = worker_project(child)
    if (canonical(child) != canonical(child.resolve()) or canonical(main) != canonical(main.resolve())
            or (main / ".git").is_symlink() or not (main / ".git").is_dir()):
        return "the owning project cannot be proven", None
    name = child.parent.name  # which is not main's when the project was renamed
    gitdir = gitdir_of(child)
    if gitdir is None:
        return "its Git registration cannot be read", None
    common = common_of(gitdir)
    registration = worktree_ownership.registration(common, child)
    roles = {name, name + merge_queue.BESIDE_SUFFIX, name + merge_queue.DOCS_SUFFIX,
             name + merge_queue.ISOLATION_STACK_SUFFIX}
    if child.name in roles:
        # The worker's own checkout, or one beside it (merge_queue.Beside.prepare).
        expected = merge_queue.CHECKOUT_REASON if child.name == name else merge_queue.BESIDE_REASON
        if common.resolve() != (main / ".git").resolve():
            return "its registration belongs to another repository", None
    else:
        expected = merge_queue.TOOLKIT_REASON
        if child.name != (name + "-toolkit" if common.resolve() == (main / ".git").resolve() else common.parent.name):
            return "its toolkit role cannot be proven", None
    if not registration or registration["admin"].resolve() != gitdir.resolve() or registration["reason"] != expected:
        return "its queue ownership cannot be proven", None
    if not re.fullmatch(r"[0-9a-f]{40,64}", registration["head"]):
        return "its HEAD is not a detached commit", None
    directory = main / ".git/queuekeeper-queue"
    try:
        if waiting_entries(main):
            return "entries still wait in its queue", None
        if (directory / "worker.lock").exists():
            with (directory / "worker.lock").open("r") as lock:
                try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError: return "its queue worker is running", None
        if any((gitdir / name).exists() for name in (*worktree_ownership.IN_PROGRESS, "index.lock")):
            return "a Git operation is in progress", None
        status = git(host.run, child, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
        if status.returncode or status.stdout:
            return "its worktree has changes or its status cannot be read", None
        landed = git(host.run, child, "merge-base", "--is-ancestor", registration["head"], "refs/remotes/origin/main")
        if landed.returncode:
            unproven = "its HEAD is not proven landed on origin/main"
            if landed.returncode != 1 or not spare_worker(child): return unproven, None
            if why := untraced(host, main, child, registration["head"]): return f"{unproven}, and {why}", None
            return None, "each commit of its HEAD that origin/main lacks came from a settled entry of its queue"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "its queue or Git state cannot be read", None
    return None, "HEAD landed on origin/main"


def worker_checkout(host, usage, sizes, name, child, renamed=None):
    """One checkout of a living project's merge queue, disposable only with proof. renamed is the project's main
    checkout when it is no longer called name (renamed_project). WORKER_IDLE keeps the builds of a queue that may come
    back to them, which that project's queue never does, so its checkout waits only as long as any idle cache or a gone
    project's folder (Host.min_idle), counted from its repair too, which writes its .git file. A spare checkout
    (spare_worker) waits no longer either, but keeps for WORKER_IDLE what a failed entry's record names in it."""
    idle = host.now - last_activity(child)
    use = usage.of(child)
    words = f"{name}'s merge queue checkout for {worker_role(name, child)}"
    if renamed: words += f"; {name} is now {renamed.name}, whose queue has a folder of that name and never uses this one"
    if use: return Item("queue-workers", str(child), KEPT, f"{words}; in use: {described(use)}", sizes.of(child), None, idle)
    spare = spare_worker(child)
    limit = window(host, host.min_idle) if renamed or spare else window(host, WORKER_IDLE, 86400)
    if idle < limit:
        return Item("queue-workers", str(child), KEPT, f"{words}; changed {age(idle)} ago", sizes.of(child), None, idle)
    if spare and not renamed and (failed := failure_evidence_in(host.development / name, child, host.now - WORKER_IDLE)):
        return Item("queue-workers", str(child), KEPT, f"{words}; holds the results of {failed}, which failed less than "
                    f"{age(WORKER_IDLE)} ago", sizes.of(child), None, idle)
    why, proof = worker_proof(host, child)
    if why:
        return Item("queue-workers", str(child), KEPT, f"{words}; {why}", sizes.of(child), None, idle)
    command = ["git", "--git-dir", str(common_of(gitdir_of(child))), "worktree", "remove", "--force", "--force", str(child)]
    again = "" if renamed else "; the queue makes the checkout again for a cold build"
    return Item("queue-workers", str(child), CANDIDATE, f"{words}; unchanged for {age(idle)}, no process; "
                f"{proof}{again}", sizes.of(child), command, idle)


@contextlib.contextmanager
def worker_removal_lock(item):
    """Hold off the queue's worker and submissions while the fresh inventory and removal run."""
    if item.category != "queue-workers" or item.command[0] != "git":
        yield True
        return
    main = worker_project(Path(item.path))
    directory = main / ".git/queuekeeper-queue"
    if canonical(directory) != canonical(directory.resolve()) or not (main / ".git").is_dir():
        yield False
        return
    with contextlib.ExitStack() as stack:
        try:
            directory.mkdir(exist_ok=True)
            worker = stack.enter_context((directory / "worker.lock").open("a"))
            fcntl.flock(worker, fcntl.LOCK_SH | fcntl.LOCK_NB)
            state = stack.enter_context((directory / "state.lock").open("a"))
            fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def orphaned_pin(checkout):
    """Whether offload_host.stale_pins listed checkout only for its ready file, its commit's folder being gone."""
    return not checkout.parent.exists() and not checkout.parent.is_symlink()


def prune_pins(out=print, critical=False):
    """qk disk --prune-pins: remove the pinned checkouts past their rule that no process uses, and the ready files
    left with no checkout beside them."""
    from . import offload_host
    usage = Usage(host_class().current(0).processes)
    pruned = markers = 0
    days = 0 if critical else offload_host.PIN_DAYS
    for found in offload_host.stale_pins(days=days):
        orphan = orphaned_pin(found[0])
        if not orphan and usage.of(found[0]): continue
        if not offload_host.remove_pin(*found, days=days): continue
        if orphan:
            markers += 1
            out(f"pruned {found[1]}, which had no checkout beside it")
        else:
            pruned += 1
            out(f"pruned {found[0]}")
    out(f"{pruned} pinned checkout{'s' if pruned != 1 else ''} pruned, unused for {days} days, "
        f"in {offload_host.pins_root()}")
    if markers: out(f"{markers} ready file{'s' if markers != 1 else ''} with no checkout left pruned")
    return 0


def farm_macs():
    """The SSH destinations of the farm's Macs this Mac offloads to now, in order."""
    from . import farm
    try: return farm.destinations()
    except ValueError: return ()


def farm_mac():
    """Another Mac this Mac offloads to, or None: here alone, or on another Mac itself."""
    from . import remote  # remote imports this module
    try: return remote.configured()
    except ValueError: return None


def inventory(host, sizes, categories=None):
    usage = Usage(host.processes)
    wanted = set(categories or CATEGORIES)
    items = []
    if "kept-results" in wanted:
        sizes.begin("kept-results")
        items += kept_results(host, usage, sizes)
    if "pinned-checkouts" in wanted:
        sizes.begin("pinned-checkouts")
        items += pinned_checkouts(host, usage, sizes)
    if "pull-request-checkouts" in wanted:
        sizes.begin("pull-request-checkouts")
        items += pull_request_checkouts(host, usage, sizes)
    if "queue-workers" in wanted:
        sizes.begin("queue-workers")
        items += queue_workers(host, usage, sizes)
    for listed in PLUGIN_ITEMS:
        named = [category for category in PLUGIN_CATEGORIES.get(listed, ()) if category in wanted]
        if host.scoped and not named: continue
        if named: sizes.begin(", ".join(named))
        items += listed(host, usage, sizes, wanted)
    return items


# Loosening under pressure

@dataclass
class Pressure:
    """How short of space the volume is and how far loosen shortened the idle limits: free, low and goal in bytes;
    standard, what the standard rules' candidates take; needed, what more reaching goal needs; cutoff, the idle
    limit chosen (None when nothing was loosened); reached, what the candidates take at that limit."""
    free: int
    low: int
    goal: int
    standard: int = 0
    needed: int = 0
    cutoff: float = None
    reached: int = 0

    def words(self):
        """The reason for the idle limit, for the report and each item it made a candidate."""
        short = f"{human(self.free)} free is under {human(self.low)}"
        if self.cutoff is None:
            return f"{short}, but no rule's idle limit can shorten further"
        if self.free < CRITICAL_FREE:
            return f"{short} and below the critical {human(CRITICAL_FREE)}, so idle waits are waived"
        return f"{short}, so every idle limit shortens to its floor, toward {human(self.goal)} free"

    def report(self, out):
        """Name the basis of the plan: it lists everything up to the floors, and --delete stops on measured space."""
        allocated = self.standard if self.cutoff is None else self.reached
        out(f"Short of space: {self.words()}.")
        out(f"The plan lists every candidate down to the floors, {human(allocated)} of allocated space; "
            f"{human(max(0, self.goal - self.free))} must be freed to reach the {human(self.goal)} goal. "
            "--delete removes the items most likely to free space first and stops as soon as measured free space "
            "reaches the goal, not when allocated sizes add up to it. How much space the removals can free is unknown.")


def candidate_size(items):
    return sum(item.size for item in items if item.status == CANDIDATE)


def loosen(host, sizes, items, free, low, goal, categories=None):
    """When free is under low, the inventory again with each idle limit shortened to its floor (Host.window), and the
    Pressure; else items as they are. Allocated size overstates what APFS clones free, so no sum of it says when
    enough is listed: every item past its floor is a candidate, and --delete stops when measured free space reaches
    goal (vocaro/queuekeeper#386). When no rule's limit can shorten, the items as they are."""
    pressure = Pressure(free, low, goal, candidate_size(items))
    pressure.needed = max(0, goal - free - pressure.standard)
    if free >= low: return items, pressure
    progress, sizes.progress = sizes.progress, quiet
    try:
        known = {(item.category, item.path) for item in items if item.status == CANDIDATE}
        host.critical = free < CRITICAL_FREE
        host.cutoff = 0.0
        loosened = inventory(host, sizes, categories)
    finally:
        sizes.progress = progress
    if not any(item.status == CANDIDATE and (item.category, item.path) not in known for item in loosened):
        host.cutoff = None
        host.critical = False
        return items, pressure
    pressure.cutoff, pressure.reached = host.cutoff, candidate_size(loosened)
    for item in loosened:
        if item.status == CANDIDATE and (item.category, item.path) not in known:
            item.reason = f"{item.reason}; loosened: {pressure.words()}"
    return loosened, pressure


def deletion_order(items):
    """The candidates in the order --delete removes them under pressure: those most likely to free real space first,
    by Item.rank, then the longest idle first. A group (Item.group) goes together, in the inventory's order, at
    the idle of its longest-idle item."""
    chosen = [item for item in items if item.status == CANDIDATE]
    longest = {}
    for item in chosen:
        if item.group: longest[item.group] = max(longest.get(item.group, 0), item.idle or 0)
    def key(pair):
        index, item = pair
        return item.rank, -(longest[item.group] if item.group else item.idle or 0), item.group or "", index
    return [item for _, item in sorted(enumerate(chosen), key=key)]


def pressure_limits(args):
    """(low, goal) in bytes: the flags', else the variables', else the defaults; goal is never under low."""
    def setting(given, variable):
        if given is not None: return given
        try: return float(os.environ.get(variable[0], variable[1]))
        except ValueError: return variable[1]
    low = max(0.0, setting(args.low_free_gb, LOW_FREE))
    return int(low * GIB), int(max(low, setting(args.goal_free_gb, GOAL_FREE)) * GIB)


# Reporting

def report(items, volume, unreadable, min_size, out=print, pressure=None):
    from . import farm_copies  # which imports this module
    if volume:
        total, used, free = volume
        out(f"Data volume {DATA_VOLUME}: {human(used)} used of {human(total)}, {human(free)} free.")
    if pressure and pressure.free < pressure.low:
        pressure.report(out)
    out("This inventory changed nothing. Sizes are allocated sizes from du; APFS clones share blocks, "
        "so removing one can free less.\n")
    for category, title in CATEGORIES.items():
        group = sorted((item for item in items if item.category == category),
                       key=lambda item: (STATUS_ORDER[item.status],
                                         category == farm_copies.CATEGORY and not farm_copies.old(item), -item.size))
        if not group: continue
        out(title)
        if category == farm_copies.CATEGORY: out(f"  {farm_copies.total_said(group)}")
        hidden = {}
        for item in group:
            # A kept pull-request checkout is listed whatever its size, as the user guide says (vocaro/queuekeeper#400).
            if item.size < min_size and item.measured and category not in ALWAYS_LISTED:
                count, size = hidden.get(item.status, (0, 0))
                hidden[item.status] = (count + 1, size + item.size)
                continue
            size = human(item.size) if item.measured else f"over {human(item.size)}" if item.size else "unmeasured"
            out(f"  {item.status:9} {size:>10}  {item.path}")
            out(f"            {item.reason}")
            if item.command: out(f"            $ {shlex.join(item.command)}")
        for status, (count, size) in hidden.items():
            out(f"  {status:9} {human(size):>10}  and {count} smaller items")
        out("")
    if unreadable:
        roots = {}
        for path in unreadable:
            parts = Path(path).parts
            roots[str(Path(*parts[:5]))] = roots.get(str(Path(*parts[:5])), 0) + 1
        top = sorted(roots.items(), key=lambda pair: -pair[1])[:8]
        out("Unreadable during measurement: " + "; ".join(f"{root} ({count})" for root, count in top))
    for status, label in ((CANDIDATE, "Candidates"), (OWNER, "Owner decisions"), (KEPT, "Kept")):
        chosen = [item for item in items if item.status == status]
        out(f"{label}: {len(chosen)} items, {'' if all(item.measured for item in chosen) else 'at least '}"
            f"{human(sum(item.size for item in chosen))}.")


def plan(items, out=print, goal=None):
    """What --delete would remove, category by category: every candidate and its command."""
    chosen = [item for item in items if item.status == CANDIDATE]
    out("Dry run: nothing was removed. Each item is checked again before removal. "
        "Sizes are allocated sizes from du.")
    if goal is not None:
        out(f"The plan lists everything up to the floors. --delete removes the likeliest to free space first and "
            f"stops when measured free space reaches {human(goal)}, so it may remove only the first of these.")
    out("")
    for category, title in CATEGORIES.items():
        group = sorted((item for item in chosen if item.category == category), key=lambda item: -item.size)
        if not group: continue
        out(f"{title}: {len(group)} items, {human(sum(item.size for item in group))} allocated")
        for item in group:
            out(f"  {human(item.size):>10}  {item.path}")
            out(f"            $ {shlex.join(item.command)}")
        out("")
    out(f"In all: {len(chosen)} items, {human(sum(item.size for item in chosen))} allocated.")


def ledger_path(home):
    return Path(home) / "Library/Application Support/queuekeeper/disk-reclaimed.jsonl"


def outside_checkouts(path):
    """A removal target must be an absolute path, reached through no link, below no working tree."""
    path = Path(path)
    if not path.is_absolute() or canonical(os.path.realpath(path)) != canonical(path): return False
    return not any((ancestor / ".git").exists() for ancestor in [path, *path.parents])


def generated_in_worktree(path, worktree, run=subprocess.run):
    """Why --delete may not remove path, a folder a tool generates in the working tree worktree, or None when it may:
    an absolute path reached through no link, inside worktree and no repository nested in it, that git ignores and
    tracks nothing in. Such a folder holds no work a commit could keep, and the tool makes it again, so the rule
    that keeps --delete out of working trees, which guards their tracked and untracked work, does not keep it
    (vocaro/queuekeeper#291)."""
    path, worktree = Path(path), Path(worktree)
    if not path.is_absolute() or canonical(os.path.realpath(path)) != canonical(path): return "behind a link"
    if canonical(path) == canonical(worktree) or not within(path, worktree):
        return f"not inside the working tree {worktree}"
    nearest = next((ancestor for ancestor in [path, *path.parents] if (ancestor / ".git").exists()), None)
    if nearest is None or canonical(nearest) != canonical(worktree):
        return f"inside a working tree other than {worktree}"
    try:
        tracked = git(run, worktree, "ls-files", "-z", "--", str(path), timeout=120)
        ignored = git(run, worktree, "check-ignore", "-q", "--", str(path), timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        return f"git could not say whether it tracks or ignores it ({error})"
    if tracked.returncode != 0: return f"git could not list what it tracks in it: {tracked.stderr.strip()[:200]}"
    if tracked.stdout: return "git tracks files in it"
    if ignored.returncode != 0: return "git does not ignore it, so it may hold work"
    return None


def removal_refused(item, run=subprocess.run):
    """Why --delete may not run item's rm, or None: its target lies in no working tree and behind no link, or is a
    folder a tool generates in item.worktree that git ignores and tracks nothing in (generated_in_worktree)."""
    if item.command[0] != "rm": return None
    targets = item.command[item.command.index("--") + 1:] if "--" in item.command else item.command[-1:]
    if all(outside_checkouts(target) for target in targets): return None
    if item.worktree and targets == [item.path]:
        refused = generated_in_worktree(item.path, item.worktree, run)
        return refused and f"a generated folder in a working tree, but {refused}"
    return "inside a repository's working tree or behind a link"


def record_removal(ledger, entry, out):
    out(f"{entry['outcome']}: {entry['path']}")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a") as handle: handle.write(json.dumps(entry) + "\n")


def removal_entry(item, answered):
    entry = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(), "category": item.category,
             "path": item.path, "size": item.size, "reason": item.reason, "command": item.command}
    if answered: entry["approval"] = answered
    return entry


def free_space(path=DATA_VOLUME):
    """The free bytes of the volume that holds path, or None when it cannot be read."""
    usage = volume_usage(path)
    return usage[2] if usage else None


def delete(items, fresh, ledger, out=print, run=subprocess.run, approval=None, progress=quiet, free=free_space,
           goal=None, recheck=None):
    """Remove the candidates category by category, each checked again first, without asking: a
    candidate is what the rules prove nobody owns (the owner's decision, 2026-11-05). approval, the
    text given to --yes ("" when given bare), names in each ledger entry who asked for the run.
    progress hears of each category's check and of each removal before it starts.

    The space freed is measured, not summed: free() reads the volume's free bytes before and after each
    removal, which its ledger entry records, and around the whole run, which the last lines report beside the
    allocated size removed. On 2026-11-27 a run removed 46.8 GiB of allocated size and the volume's usage fell
    about 6 GiB: the simulators it removed were APFS clones of their templates, sharing most of their blocks,
    and a gate wrote meanwhile (vocaro/queuekeeper#377).

    With goal, the free bytes the volume is short of (the low-space trigger's), the candidates go in deletion_order,
    not by category, and the run stops once the measured free space reaches goal; if every candidate is gone and it
    has not, the last lines say so with the measured numbers (vocaro/queuekeeper#386)."""
    removed, allocated = 0, 0
    answered = None if approval is None else "--yes" + (f": {approval}" if approval else "")
    started = last = free()
    current = {}  # each category's items as the rules find them now
    def checked(category):
        if category in SCOPED: return  # a fresh check per target, below
        if category not in current:
            progress(f"Checking the {category} candidates again.", force=True)
            current[category] = {found.path: found for found in fresh(category)}
    def attempt(item):
        with worker_removal_lock(item) as locked:
            if not locked:
                entry = removal_entry(item, answered)
                entry["outcome"] = "skipped: queue locks unavailable"
                record_removal(ledger, entry, out)
                return
            if item.category in SCOPED:
                found = recheck(item) if recheck else fresh(item.category)
                current[item.category] = {entry.path: entry for entry in found}
            elif item.category == "queue-workers":
                current[item.category] = {found.path: found for found in fresh(item.category)}
            attempt_locked(item)
    def attempt_locked(item):
        nonlocal removed, allocated, last
        now = current[item.category].get(item.path)
        entry = removal_entry(item, answered)
        if item.location and not os.path.lexists(item.location):
            # Removed with an earlier item, as a pool's template goes with its kind's last member.
            entry["outcome"] = "skipped: already removed with an earlier item"
        elif now is None or now.status != CANDIDATE or now.command != item.command or now.worktree != item.worktree:
            entry["outcome"] = "skipped: " + (now.reason if now else "no longer present")
        elif now.identity != item.identity:
            entry["outcome"] = "skipped: the item changed since the inventory"
        elif refused := removal_refused(item, run):
            entry["outcome"] = "skipped: " + refused
        else:
            before = free()
            result = run(item.command, capture_output=True, text=True, timeout=3600, env=git_environment())
            after = free()
            entry["outcome"] = "removed" if result.returncode == 0 else f"failed ({result.returncode}): {result.stderr.strip()[:300]}"
            entry["freeBefore"], entry["freeAfter"] = before, after
            entry["freed"] = None if before is None or after is None else after - before
            if result.returncode == 0 and item.category == "queue-workers" and item.group:
                # A renamed project's folder goes with its last checkout; rmdir leaves one that still holds anything.
                with contextlib.suppress(OSError): Path(item.path).parent.rmdir()
            removed += result.returncode == 0
            allocated += item.size if result.returncode == 0 else 0
            if after is not None: last = after
        record_removal(ledger, entry, out)
    reached, left = False, 0
    if goal is None:
        for category, title in CATEGORIES.items():
            group = [item for item in items if item.category == category and item.status == CANDIDATE]
            if not group: continue
            out(f"Removing {len(group)} {title.lower()} candidates, {human(sum(item.size for item in group))}"
                + (f", on the approval {answered}." if answered else "."))
            checked(category)
            for place, item in enumerate(group, 1):
                progress(f"Removing {place} of {len(group)} {item.category} candidates: {item.path}", force=True)
                attempt(item)
    else:
        order = deletion_order(items)
        out(f"Removing up to {len(order)} candidates, {human(sum(item.size for item in order))} allocated, "
            "the likeliest to free space first, until measured free space reaches "
            f"{human(goal)}" + (f", on the approval {answered}." if answered else "."))
        for place, item in enumerate(order, 1):
            checked(item.category)
            progress(f"Removing {place} of {len(order)} candidates: {item.path}", force=True)
            attempt(item)
            if last is not None and last >= goal:
                reached, left = True, len(order) - place
                break
    out(f"Removed {removed} items; the record of every decision is in {ledger}.")
    ended = free()
    if started is not None and ended is not None:
        delta = ended - started
        change = f"{'-' if delta < 0 else '+'}{human(abs(delta))}"
        out(f"Measured change in free space was {change} ({human(started)} to {human(ended)} free). "
            f"The removed items' allocated size was {human(allocated)}. APFS clones share blocks, "
            "and other work can change free space during removal.")
    else:
        out(f"The volume's free space could not be read, so only the removed items' allocated size is known: "
            f"{human(allocated)}.")
    if goal is not None:
        if reached:
            out(f"Stopped at the goal: measured free space {human(last)} reached {human(goal)}; "
                f"{left} further candidates were left in place.")
        elif ended is None:
            out(f"Every candidate was tried and the free space could not be read, so whether the {human(goal)} goal "
                "was reached is unknown.")
        elif ended >= goal:
            out(f"Every candidate was tried and measured free space is {human(ended)}, at the {human(goal)} goal.")
        else:
            out(f"Every candidate was tried and measured free space is {human(ended)}, still {human(goal - ended)} short "
                f"of the {human(goal)} goal. Nothing more can be removed under the rules; free the rest by hand.")
    return removed


def add_arguments(parser):
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="list only what --delete would remove, and remove nothing")
    action.add_argument("--delete", action="store_true", help="remove every candidate, checking each again first, "
                        "without asking; owner items are only listed, with their commands")
    action.add_argument("--prune-pins", action="store_true", help="remove the checkouts runs were pinned to that no "
                        "run has used for a week and no process uses, and nothing else")
    parser.add_argument("--critical", action="store_true", help=argparse.SUPPRESS)
    parser.set_defaults(only=None)
    parser.add_argument("--only", choices=sorted(SCOPED | {"farm-copies"}),
                        help="inventory and check use only for this category")
    parser.add_argument("--yes", nargs="?", const="", metavar="WHO",
                        help="with --delete, name in each ledger entry who asked for this run (such as 'owner, "
                        "2026-11-05 chat'); --delete asks nobody since 2026-11-05, so this only records the ask")
    parser.add_argument("--json", action="store_true", help="print the items as JSON")
    parser.add_argument("--min-idle-hours", type=float,
                        help="count an item idle only after this many unchanged hours (default 24)")
    parser.add_argument("--min-size-mb", type=float, default=100.0, help="list smaller items only as totals")
    parser.add_argument("--low-free-gb", type=float, help="below this much free space, shorten the rules' idle "
                        f"limits to delete more, least recently used first (default ${LOW_FREE[0]} or "
                        f"{LOW_FREE[1]:g}; 0 keeps the standard limits)")
    parser.add_argument("--goal-free-gb", type=float, help="the free space the shortened limits aim for "
                        f"(default ${GOAL_FREE[0]} or {GOAL_FREE[1]:g})")
    parser.add_argument("--development", type=Path, help="directory holding the projects (default ~/Development)")


def prime_items(host, sizes):
    """One du pass over each folder that holds many small items; everything else is measured alone."""
    roots = [(root, depth) for prime in PLUGIN_PRIMES for root, depth in prime(host) if root]
    for place, (root, depth) in enumerate(roots, 1):
        sizes.prime(root, depth, f", {place} of {len(roots)}")


def execute(args, run=subprocess.run, out=print):
    if args.yes is not None and not args.delete:
        print("queuekeeper disk: --yes names who asked for --delete's removals, so it needs --delete", file=sys.stderr)
        return 2
    # A run whose output goes to a file or a pipe shows each line as it is printed, not when a block fills.
    if callable(getattr(sys.stdout, "reconfigure", None)): sys.stdout.reconfigure(line_buffering=True)
    if args.prune_pins and args.only:
        print("queuekeeper disk: --only cannot be combined with --prune-pins", file=sys.stderr)
        return 2
    if args.prune_pins: return prune_pins(out, args.critical)
    if args.critical: parser.error("--critical requires --prune-pins")
    progress = Progress()
    selected = [args.only] if args.only else None
    def collect(categories=None, measure=True, cutoff=None, target=None, critical=False):
        idle_hours = 24.0 if args.min_idle_hours is None else args.min_idle_hours
        if args.only or target:
            host = host_class().local(idle_hours * 3600, args.development, run)
            host.scoped, host.target = True, target
        else:
            if measure: progress("Listing the account's processes with lsof and ps.", force=True)
            host = host_class().current(idle_hours * 3600, args.development, run)
        host.cutoff, host.critical = cutoff, critical
        sizes = Sizes(run, measure, progress if measure else quiet)
        if measure and not host.scoped: prime_items(host, sizes)
        return host, sizes, inventory(host, sizes, categories)
    host, sizes, items = collect(selected)
    volume = volume_usage(DATA_VOLUME)
    pressure = None
    if volume:
        pressure = Pressure(volume[2], *pressure_limits(args))
        if pressure.free < pressure.low: progress(f"Short of space: {human(pressure.free)} free is under "
                                                  f"{human(pressure.low)}; finding how far to shorten idle limits.",
                                                  force=True)
        items, pressure = loosen(host, sizes, items, pressure.free, pressure.low, pressure.goal, selected)
    goal = pressure.goal if pressure and pressure.free < pressure.low else None
    from . import farm_copies  # which imports this module
    # Only a plain listing measures these: --delete, which a lane may run before it starts, never removes one.
    if not (args.delete or args.dry_run) and args.only in (None, farm_copies.CATEGORY):
        items += farm_copies.items(host, progress, None if args.only else farm_copies.MEASURE_SECONDS)
    if args.dry_run: items = [item for item in items if item.status == CANDIDATE]
    if args.json:
        out(json.dumps({"volume": volume, "pressure": pressure and {"basis": "allocated", **asdict(pressure)},
                        "items": [asdict(item) for item in items]}, indent=2))
    elif args.dry_run:
        if pressure and pressure.free < pressure.low: pressure.report(out)
        plan(items, out, goal)
    else:
        report(items, volume, sizes.unreadable, args.min_size_mb * 1024 * 1024, out, pressure)
    if args.delete:
        ledger = ledger_path(host.home)

        def fresh(category, target=None):
            return collect([category], False, host.cutoff, target, host.critical)[2]

        delete(items, fresh, ledger, out=out, run=run, approval=args.yes, progress=progress,
               goal=goal, recheck=lambda item: fresh(item.category, item.path))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="qk disk", description=__doc__.split("\n")[0])
    add_arguments(parser)
    try:
        return execute(parser.parse_args(argv))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"queuekeeper disk: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
