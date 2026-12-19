"""The lanes a project's queue.postflight names, which the merge queue starts in its main checkout after a landing.

Once a landing's follow has fast-forwarded the main checkout to origin/main (merge_queue.Worker.follow), the worker
records the commit each lane is wanted for (request) and starts a runner, a process of its own detached from the
worker, which runs each lane there as `qk run --here LANE` does, admitted like any lane, one after another, and
records how each ended. Nothing here holds, slows or fails the queue: a lane that fails is recorded for `qk queue
status`, and its entries stay landed.

Landings that come faster than the lanes coalesce: a lane wanted again while it runs is run once more when it ends,
for the newest commit wanted then, never once per landing. A runner holds RUNNER_LOCK while it runs lanes, so that
only one runs at a time; one started while another holds it leaves the work to that one, which looks again once it
lets the lock go. A lane running in the main checkout also holds that checkout back from the next follow until it
ends (Worker.stays), so the lane never finds its tree moved under it.

A landing whose follow left the checkout where it was starts none, and the record says why (skip): what ran there
would be some other tree than the landed commit's."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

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
        staged.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(staged, directory / STATE_FILE)


def pending(state, names=None):
    """(name, wanted commit) of the first lane wanted for a commit it has not run for yet, or None."""
    for name, lane in state["lanes"].items():
        if names is not None and name not in names: continue
        wanted = lane.get("wanted")
        if wanted and wanted != (lane.get("last") or {}).get("wanted"): return name, wanted
    return None


def request(directory, checkout, commit, names, environment=None, start=None):
    """After a landing that followed: want each of names run at commit in checkout, and start a runner unless every
    one has already run for it. Returns whether a runner was started. Never raises: the queue goes on regardless."""
    if not names: return False
    try:
        with changing(directory) as state:
            state["skipped"] = None
            for name in list(state["lanes"]):
                if name not in names: state["lanes"][name].pop("wanted", None)
            for name in names:
                lane = state["lanes"].setdefault(name, {})
                if lane.get("wanted") != commit: lane.update(wanted=commit, wantedAt=time.time())
            wanted = pending(state, names)
        if wanted is None: return False
        (start or spawn)(directory, checkout, environment)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def skip(directory, commit, names, reason, deferred=False):
    """After a landing whose follow left the main checkout where it was: start nothing, and record why for status.
    deferred says the worker tries the follow again, as it does while a run from the checkout holds it, so the lanes
    start once it moves."""
    if not names: return
    with contextlib.suppress(OSError, ValueError):
        with changing(directory) as state:
            state["skipped"] = {"commit": commit, "lanes": list(names), "reason": reason, "at": time.time(),
                                **({"deferred": True} if deferred else {})}


def forget(directory):
    """A main that names no postflight lane any longer: drop what is still wanted, keeping the record of runs."""
    if not (Path(directory) / STATE_FILE).exists(): return
    with contextlib.suppress(OSError, ValueError):
        with changing(directory) as state:
            state["skipped"] = None
            for lane in state["lanes"].values(): lane.pop("wanted", None)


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


def run_lane(checkout, name, log):
    """Run name in checkout as `qk run --here NAME` does, admitted like any lane, its output in log; its exit."""
    from . import isolation
    with Path(log).open("a") as handle:
        try: isolation.check(isolation.working_tree(checkout), [name], isolation.operator(checkout))
        except ValueError as error:
            print(f"queuekeeper: {error}", file=handle)
            return error.status if isinstance(error, isolation.Unavailable) else 2
        return subprocess.run([*launcher(checkout), "run", "--here", name], cwd=checkout, stdin=subprocess.DEVNULL,
                              stdout=handle, stderr=subprocess.STDOUT).returncode


def head(checkout):
    found = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
    return found.stdout.strip() if found.returncode == 0 else None


def say(words):
    print(f"postflight: {time.strftime('%H:%M:%S')} {words}", flush=True)


def drain(directory, checkout, run=None):
    """Run each lane wanted for a commit it has not run for, until none is, holding RUNNER_LOCK; return at once when
    another runner holds it, which looks again before it ends. Always 0: a lane's failure is in the record."""
    directory, run = Path(directory), run or run_lane
    lock = directory / RUNNER_LOCK
    while True:
        with lock.open("a") as handle:
            try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: return 0
            while (found := pending(read(directory))) is not None:
                name, wanted = found
                at = head(checkout) or wanted
                log = directory / "logs" / f"postflight-{name}-{at[:12]}.log"
                with changing(directory) as state:
                    state["lanes"].setdefault(name, {})["running"] = {
                        "commit": at, "wanted": wanted, "pid": os.getpid(), "started": time.time(), "log": str(log)}
                say(f"running {name} in {checkout} at {at[:12]}; see {log}")
                try: status = run(checkout, name, log)
                except OSError as error:
                    status = None
                    with contextlib.suppress(OSError), log.open("a") as written: written.write(f"{error}\n")
                with changing(directory) as state:
                    lane = state["lanes"].setdefault(name, {})
                    began = (lane.pop("running", None) or {}).get("started")
                    lane["last"] = {"commit": at, "wanted": wanted, "exit": status, "started": began,
                                    "ended": time.time(), "log": str(log)}
                say(f"{name} at {at[:12]} exited {status}")
            fcntl.flock(handle, fcntl.LOCK_UN)
        # A request made after the last look found nothing, while this runner still held the lock, started a runner
        # that left the work to this one.
        if pending(read(directory)) is None: return 0


def alive(pid):
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except (PermissionError, TypeError, OverflowError): return True
    return True


def snapshot(directory, names):
    """What `qk queue status --json` shows as postflight: each configured lane's record, with a run whose runner
    has gone marked as stopped, and the last skip; None when main names no such lane and nothing was recorded."""
    state = read(directory)
    if not names and not state["lanes"]: return None
    lanes = {}
    for name in dict.fromkeys([*names, *state["lanes"]]):
        lane = dict(state["lanes"].get(name) or {})
        running = lane.get("running")
        if running and not alive(running.get("pid")): lane["running"] = {**running, "stopped": True}
        if name not in names: lane["configured"] = False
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
        if last:
            ended = "passed" if last.get("exit") == 0 else f"failed (exit {last.get('exit')})"
            lines.append(f"postflight: {name} at {short(last.get('commit'))} {ended} {ago(last.get('ended'))}"
                         + ("" if last.get("exit") == 0 else f"; its log is {last.get('log')}"))
        if wanted and wanted != (last or {}).get("wanted") and wanted != (running or {}).get("wanted"):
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
