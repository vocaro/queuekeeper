"""Detached, locally admitted lanes requested at confirmed landed revisions.

Each queue has one runner lock. Requests are durable and coalesce by lane; each
attempt has its own detached project worktree and log.
"""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

STATE_FILE = "postflight.json"
STATE_LOCK = "postflight.state.lock"
RUNNER_LOCK = "postflight.lock"
TOOLKIT_ROOT = Path(__file__).resolve().parents[3]


def configured(config):
    """The lanes queue.postflight names in config, in order."""
    return list((config.get("queue") or {}).get("postflight") or [])


def read(directory):
    """The record in the queue's directory: {"lanes": {name: {wanted, wantedAt, running, last}}, "skipped": ...}."""
    try: found = json.loads((Path(directory) / STATE_FILE).read_text())
    except (OSError, ValueError): return {"lanes": {}, "skipped": None}
    if not isinstance(found, dict): return {"lanes": {}, "skipped": None}
    found["lanes"] = found.get("lanes") if isinstance(found.get("lanes"), dict) else {}
    found.setdefault("skipped", None)
    return found


@contextlib.contextmanager
def changing(directory):
    """The record, to change in place, written back atomically when the block ends, under STATE_LOCK so that the
    worker and a runner never lose each other's changes."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / STATE_LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        state = read(directory)
        yield state
        staged = directory / f"{STATE_FILE}.{os.getpid()}.tmp"
        with staged.open("w") as output:
            output.write(json.dumps(state, indent=2) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(staged, directory / STATE_FILE)


def pending(state, names=None):
    """(name, wanted commit) of the first lane wanted for a commit it has not run for yet, or None."""
    for name, lane in state["lanes"].items():
        if names is not None and name not in names: continue
        wanted = lane.get("wanted")
        last = lane.get("last") or {}
        if wanted and (lane.get("running") or lane.get("retry") or
                       wanted != last.get("wanted") or wanted != last.get("commit")): return name, wanted
    return None


def request(directory, checkout, commit, names, environment=None, start=None):
    """After a confirmed landing: want each of names run at commit in checkout, and start a runner unless every
    one has already run for it. Returns whether a runner was started. Never raises: the queue goes on regardless."""
    if not names and not (Path(directory) / STATE_FILE).exists(): return False
    try:
        with changing(directory) as state:
            state["skipped"] = None
            state["requested"] = commit
            for name in list(state["lanes"]):
                if name not in names:
                    state["lanes"][name].pop("wanted", None)
                    state["lanes"][name].pop("retry", None)
            for name in names:
                lane = state["lanes"].setdefault(name, {})
                if lane.get("wanted") != commit:
                    lane.pop("retry", None)
                    lane.update(wanted=commit, wantedAt=time.time())
            state["lanes"] = {name: state["lanes"][name] for name in dict.fromkeys([*names, *state["lanes"]])}
            wanted = pending(state, names)
        if wanted is None: return False
        (start or spawn)(directory, checkout, environment)
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        say(f"could not request or start {commit[:12]}: {error}")
        return False


def recover(directory, checkout, environment=None):
    """Restart pending work, even when no new landing is waiting."""
    try:
        state = read(directory)
        if pending(state) or any(lane.get("running") for lane in state["lanes"].values()):
            spawn(directory, checkout, environment)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        say(f"could not restart pending work: {error}")


def retry(directory, checkout, name, environment=None):
    """Request another attempt of the latest unsuccessful revision."""
    with changing(directory) as state:
        lane = state["lanes"].get(name, {})
        wanted, last = lane.get("wanted"), lane.get("last") or {}
        if not wanted or lane.get("running") or last.get("wanted") != wanted or last.get("exit") == 0:
            raise ValueError(f"{name}: no completed unsuccessful postflight at the latest requested revision")
        lane["retry"] = True
    spawn(directory, checkout, environment)
    say(f"retry requested for {name} at {wanted[:12]}")


def spawn(directory, checkout, environment=None):
    """Start a runner for the queue's directory in a process group of its own, as the app's keep after landing is
    (plugins.AFTER_LANDING): it outlives the worker's round and holds none of its locks."""
    directory = Path(directory)
    log = directory / "logs" / "postflight.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    source = TOOLKIT_ROOT / "src/python"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from queuekeeper import postflight; "
            "sys.exit(postflight.main(sys.argv[2:]))")
    with log.open("a") as handle:
        return subprocess.Popen([sys.executable, "-c", code, str(source), str(directory), str(checkout)],
                                cwd=directory, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                                start_new_session=True, env=environment)


def launcher(checkout):
    """The `qk` that runs for checkout: its own launcher, or this Queuekeeper's naming it as the project."""
    own = Path(checkout) / "scripts/qk"
    if own.is_file(): return [sys.executable, str(own)]
    return [sys.executable, str(TOOLKIT_ROOT / "scripts/qk"), "--project", str(checkout)]


def run_lane(checkout, name, log, *, lock=None):
    """Run name in checkout as `qk run --here NAME` does, admitted like any lane, its output in log; its exit."""
    from . import isolation
    with Path(log).open("a") as handle:
        try: isolation.check(isolation.working_tree(checkout), [name], isolation.operator(checkout))
        except ValueError as error:
            print(f"queuekeeper: {error}", file=handle)
            return error.status if isinstance(error, isolation.Unavailable) else 2
        return subprocess.run([*launcher(checkout), "run", "--here", name], cwd=checkout, stdin=subprocess.DEVNULL,
                              stdout=handle, stderr=subprocess.STDOUT,
                              pass_fds=(lock,) if lock is not None else ()).returncode


def git(checkout, *arguments, check=True):
    return subprocess.run(["git", "-C", str(checkout), "-c", "core.hooksPath=/dev/null", *arguments],
                          capture_output=True, text=True, check=check)


def isolated(directory, checkout, commit, attempt):
    """Create a fresh, detached worktree; a failed attempt can retain its evidence."""
    worktrees = directory / "postflight-checkouts"
    worktrees.mkdir(exist_ok=True)
    worktree = worktrees / attempt
    git(checkout, "worktree", "add", "--detach", str(worktree), commit)
    return worktree


def retire(checkout, worktree):
    """Remove only a worktree containing no changes or generated evidence."""
    if git(worktree, "status", "--porcelain", "--ignored").stdout:
        say(f"kept checkout {worktree} with generated files or changes")
    else:
        git(checkout, "worktree", "remove", str(worktree))


def say(words):
    print(f"postflight: {time.strftime('%H:%M:%S')} {words}", flush=True)


def drain(directory, checkout, run=None):
    """Drain durable requests serially. The admitted child inherits the runner
    lock, preventing a replacement runner from overlapping it if its parent dies.
    """
    directory = Path(directory)
    (directory / "logs").mkdir(parents=True, exist_ok=True)
    lock = directory / RUNNER_LOCK
    while True:
        with lock.open("a") as handle:
            try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: return 0
            while True:
                with changing(directory) as state:
                    for lane in state["lanes"].values():
                        if stopped := lane.pop("running", None):
                            lane["interrupted"] = {**stopped, "stopped": True, "ended": time.time()}
                            if lane.get("wanted") == stopped.get("wanted"): lane["retry"] = True
                    found = pending(state)
                    if found is not None:
                        name, wanted = found
                        attempt = uuid.uuid4().hex
                        log = directory / "logs" / f"postflight-{quote(name, safe='')[:100]}-{wanted[:12]}-{attempt[:8]}.log"
                        lane = state["lanes"][name]
                        lane.pop("retry", None)
                        lane["running"] = {"commit": wanted, "wanted": wanted, "pid": os.getpid(),
                                           "started": time.time(), "log": str(log),
                                           "checkout": str(directory / "postflight-checkouts" / attempt)}
                if found is None: break
                worktree = None
                status = None
                say(f"running {name} at {wanted[:12]}; see {log}")
                try:
                    log.touch()
                    worktree = isolated(directory, checkout, wanted, attempt)
                    status = run(worktree, name, log) if run else run_lane(worktree, name, log, lock=handle.fileno())
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    with contextlib.suppress(OSError), log.open("a") as written:
                        written.write(f"{error}\n{getattr(error, 'stderr', '') or ''}\n")
                if worktree is not None:
                    try: retire(checkout, worktree)
                    except (OSError, subprocess.SubprocessError) as error:
                        say(f"kept checkout {worktree}: {error}")
                with changing(directory) as state:
                    lane = state["lanes"][name]
                    running = lane.pop("running")
                    lane["last"] = {**running, "exit": status, "ended": time.time()}
                say(f"{name} at {wanted[:12]} exited {status}")
            fcntl.flock(handle, fcntl.LOCK_UN)
        # A request may have arrived while the runner still held its lock.
        if pending(read(directory)) is None: return 0


def alive(pid):
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except (PermissionError, TypeError, OverflowError): return True
    return True


def snapshot(directory, names):
    """Each requested lane's record, with a stopped runner marked for status and any legacy skip retained."""
    state = read(directory)
    if not names and not state["lanes"]: return None
    lanes = {}
    for name in dict.fromkeys([*([] if state.get("requested") else names), *state["lanes"]]):
        lane = dict(state["lanes"].get(name) or {})
        running = lane.get("running")
        if running and not alive(running.get("pid")): lane["running"] = {**running, "stopped": True}
        if state.get("requested"):
            if not lane.get("wanted"): lane["configured"] = False
        elif name not in names: lane["configured"] = False
        lanes[name] = lane
    return {"lanes": lanes, "skipped": state["skipped"]}


def words(record, at=None):
    """The lines `qk queue status` prints for record (snapshot)."""
    if not record: return []
    at = time.time() if at is None else at
    def ago(when): return f"{max(0, round((at - when) / 60))}m ago" if isinstance(when, (int, float)) else "at a time not recorded"
    def short(commit): return (commit or "?")[:12]
    lines = []
    for name, lane in record["lanes"].items():
        if lane.get("configured") is False and not lane.get("running"): continue
        running, last, wanted = lane.get("running"), lane.get("last"), lane.get("wanted")
        if running and running.get("stopped"):
            lines.append(f"postflight: {name} at {short(running.get('commit'))} stopped without an exit; its log is "
                         f"{running.get('log')}")
        elif running:
            lines.append(f"postflight: {name} runs at {short(running.get('commit'))}, started "
                         f"{ago(running.get('started'))}; its log is {running.get('log')}")
        if interrupted := lane.get("interrupted"):
            lines.append(f"postflight: {name} at {short(interrupted.get('commit'))} stopped without an exit; its log is {interrupted.get('log')}")
        if last:
            ended = "passed" if last.get("exit") == 0 else f"failed (exit {last.get('exit')})"
            lines.append(f"postflight: {name} at {short(last.get('commit'))} {ended} {ago(last.get('ended'))}"
                         + ("" if last.get("exit") == 0 else f"; its log is {last.get('log')}"))
        if wanted and (lane.get("retry") or wanted != (last or {}).get("wanted")
                       or wanted != (last or {}).get("commit")) and wanted != (running or {}).get("wanted"):
            lines.append(f"postflight: {name} waits to run at {short(wanted)}"
                         + (", once the run under way ends" if running and not running.get("stopped") else ""))
    skipped = record.get("skipped")
    if skipped:
        named, commit = ", ".join(skipped.get("lanes") or []), short(skipped.get("commit"))
        lines.append(f"postflight: {named} wait to start at {commit} until the main checkout follows it: "
                     f"{skipped.get('reason')}" if skipped.get("deferred") else
                     f"postflight: {named} not started at {commit}, since the main checkout was left as it is: "
                     f"{skipped.get('reason')}")
    return lines


def main(arguments):
    directory, checkout = arguments
    return drain(directory, checkout)
