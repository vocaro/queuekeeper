"""Live observations beside wait records; never a verdict or a reason to alter admission."""
import json
import fcntl
import hashlib
import re
from itertools import islice
import math
import os
from pathlib import Path
import subprocess
import stat
import time

from . import lane_wait, offload_host

LIMIT, MAX_BYTES, FRESH = 128, 65536, 15
# Seconds `ps` may take to name when processes started. It answers at once, and a Mac loaded by a gate's many test
# processes can still keep it waiting past one second, which made a live process look gone (vocaro/queuekeeper#516).
# The bound only ends a `ps` that hangs.
PS_SECONDS = 20
VARIABLE = "QUEUEKEEPER_LANE_PROGRESS_RUN"


def directory(wait, namespace=None):
    if namespace is None:
        record = read(wait)
        namespace = record.get("progressRun") if isinstance(record, dict) else None
    if not isinstance(namespace, str) or not re.fullmatch(r"[0-9a-f]{32}", namespace): return None
    return Path(str(wait) + ".progress") / namespace


def starts(pids):
    if not pids: return {}
    try:
        found = subprocess.run(["ps", "-p", ",".join(map(str, sorted(set(pids)))), "-o", "pid=,lstart="],
                               capture_output=True, text=True, timeout=PS_SECONDS, stdin=subprocess.DEVNULL)
        return {int(parts[0]): " ".join(parts[1:]) for line in found.stdout.splitlines()
                if len(parts := line.split()) == 6 and parts[0].isdigit()}
    except (OSError, ValueError, subprocess.SubprocessError): return {}


def start(pid):
    return starts([pid]).get(pid)


def write(path, record):
    path = Path(path)
    staged = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / ".gitignore").write_text("*\n")
        staged.write_text(json.dumps(record) + "\n")
        staged.replace(path)
    except OSError:
        try: staged.unlink()
        except OSError: pass
        raise


def read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): return None
            data = stream.read(MAX_BYTES + 1)
        return json.loads(data) if len(data) <= MAX_BYTES else None
    except (OSError, ValueError): return None


def valid(record, since=None, at=None):
    if not isinstance(record, dict) or record.get("phase") != "running": return False
    when = record.get("observedAt")
    now = time.time() if at is None else at
    return (type(when) in (int, float) and math.isfinite(when) and 0 <= now - when <= FRESH
            and (since is None or (type(record.get("startedAt")) in (int, float) and record["startedAt"] >= since)) and isinstance(record.get("run"), str)
            and type(record.get("reporter")) is int and record["reporter"] > 0
            and isinstance(record.get("reporterStart"), str)
            and all(record.get(key) is None or isinstance(record.get(key), str)
                    for key in ("lane", "host", "state", "wait"))
            and all(record.get(key) is None or type(record.get(key)) in (int, float)
                    for key in ("quietSeconds", "thresholdSeconds", "maximumQuietSeconds")))


def current(wait, since=None):
    folder = directory(wait)
    return in_directory(folder, since) if folder is not None else []


def in_directory(folder, since=None, *, verify=True, limit=LIMIT):
    records = []
    try:
        paths = Path(folder).iterdir()
        for index, path in enumerate(paths):
            if index >= 2 * limit + 1 or len(records) >= limit: break
            if path.suffix != ".json" or path.is_symlink(): continue
            record = read(path)
            if valid(record, since): records.append(record)
    except OSError: pass
    if verify:
        identities = starts([record["reporter"] for record in records])
        records = [record for record in records
                   if offload_host.same_start(record["reporterStart"], identities.get(record["reporter"])) is not False]
    return sorted(records, key=lambda record: (record.get("lane") or "", record["run"]))


def publish(record, paths, *, unavailable=None):
    """Mirror a record best effort, optionally reporting each failed destination to its publisher."""
    for path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.with_suffix(".lock").open("a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                previous = read(path)
                if not isinstance(previous, dict): previous = None
                if record.get("phase") != "running" and (previous is None or any(
                        previous.get(key) != record.get(key) for key in ("run", "reporter", "reporterStart"))): continue
                if previous and previous.get("run") != record.get("run"):
                    if record.get("phase") != "running" or previous.get("startedAt", 0) > record.get("startedAt", 0): continue
                if record.get("phase") != "running": path.unlink(missing_ok=True)
                else: write(path, record)
        except (OSError, TypeError) as error:
            if unavailable is not None: unavailable(error)


def destinations(run, leaf=None):
    paths = []
    key = hashlib.sha256(str(leaf if leaf is not None else run).encode()).hexdigest()
    wait = os.environ.get(lane_wait.VARIABLE)
    if wait:
        folder = directory(wait, os.environ.get(VARIABLE))
        if folder is not None: paths.append(folder / f"{key}.json")
    from . import resources
    try:
        token = json.loads(os.environ.get(resources.TOKEN) or "{}")
        identities = {lock["nonce"] for lock in token.get("locks", [])}
        guard = token.get("guard")
        guard = Path(guard) if isinstance(guard, str) and guard else resources.guard_path(os.environ)
        # Beside the guard only in a folder of this account's: another's could lead these writes anywhere.
        if identities and not offload_host.own_folder(str(guard) + ".progress", make=True): identities = set()
        for identity in identities:
            if isinstance(identity, str) and identity.isalnum():
                paths.append(Path(str(guard) + ".progress") / identity / f"{key}.json")
    except (ValueError, TypeError, KeyError, AttributeError): pass
    return paths


def relayed(records, host):
    wait = os.environ.get(lane_wait.VARIABLE)
    if not wait or not isinstance(records, list): return
    reporter, born = os.getpid(), start(os.getpid())
    if not born: return
    folder = directory(wait, os.environ.get(VARIABLE))
    if folder is None: return
    active = set()
    for record in records[:LIMIT]:
        if not valid(record): continue
        safe = {**record, "host": host, "reporter": reporter, "reporterStart": born, "relay": True}
        # Stable per host/leaf even when its dispatcher or supervised run is restarted. Hash all
        # remote content; none is a path component. Namespace already scopes this project/run.
        key = hashlib.sha256(json.dumps([host, record.get("lane")]).encode()).hexdigest()
        path = folder / f"relay-{key}.json"
        active.add(path.name)
        publish(safe, [path])
    # A snapshot's empty/end clears only copies still owned by this exact dispatcher. The
    # publication lock rechecks run/PID/start, so an old end cannot delete a new collector.
    try:
        for path in islice(folder.iterdir(), 2 * LIMIT + 1):
            if path.suffix != ".json" or not path.name.startswith("relay-") or path.name in active: continue
            previous = read(path)
            if (isinstance(previous, dict) and previous.get("relay") is True
                    and previous.get("reporter") == reporter and previous.get("reporterStart") == born):
                publish({**previous, "phase": "ended"}, [path])
    except OSError: pass


def blockers(guard, owners):
    candidates = []
    if not offload_host.own_folder(str(guard) + ".progress"): return candidates
    owners = dict(list(owners.items())[:LIMIT])
    identities = starts([owner["pid"] for owner in owners.values() if type(owner.get("pid")) is int])
    for identity, owner in owners.items():
        if (owner.get("uncertain") or type(owner.get("pid")) is not int or not isinstance(owner.get("start"), str)
                or offload_host.same_start(owner["start"], identities.get(owner["pid"])) is False): continue
        for record in in_directory(Path(str(guard) + ".progress") / identity,
                                   verify=False, limit=LIMIT - len(candidates)):
            candidates.append({**record, "admission": identity, "label": owner.get("label")})
        if len(candidates) >= LIMIT: break
    reporters = starts([record["reporter"] for record in candidates])
    return [record for record in candidates
            if offload_host.same_start(record["reporterStart"], reporters.get(record["reporter"])) is not False]


def words(record):
    quiet = record.get("quietSeconds")
    interval = "unobservable" if quiet is None else f"quiet {quiet:.1f}s / {record.get('thresholdSeconds')}s"
    label = f"{record['label']}: " if record.get("label") else ""
    last = record.get("lastProgressAt")
    last = f"{max(0, time.time() - last):.0f}s ago" if type(last) in (int, float) else "unknown"
    def seconds(key):
        value = record.get(key)
        return f"{value:.1f}s" if type(value) in (int, float) else "unknown"
    return (f"{label}{record.get('lane') or 'lane'} on {record.get('host')}: {record.get('state')}, {interval}; "
            f"phase {record.get('phase')}; last progress {last}; max quiet {seconds('maximumQuietSeconds')}; "
            f"samples {record.get('samples')} ({record.get('unobservableSamples')} unobservable); "
            f"observed {seconds('observedSeconds')}, max sampling gap {seconds('maximumObservationGapSeconds')}; "
            f"wait {record.get('wait', 'unknown')}")
