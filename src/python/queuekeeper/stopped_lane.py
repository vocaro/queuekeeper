"""What a lane stopped part way leaves in a worker's checkout, and what the worker does about it (vocaro/queuekeeper#438).

A worker's checkout keeps its ignored files from round to round, as the lanes' warm products. A lane the queue stops
(its entry withdrawn, its limit reached, a signal, the worker itself ending) can leave one of them half written, and
a tool that reads it back fails every later landing, each told its own commit is at fault. So each checkout records,
in `.build/queuekeeper/stopped-lanes.json`, the lane it is running and, once one stops, which lane stopped, when it
began and when it stopped. Until a whole gate passes there, a lane that fails in that checkout is run once more with
the ignored files written while the stopped lanes ran moved aside, before any entry is blamed.

Nothing is deleted: the files go to `.build/queuekeeper/set-aside/STAMP/` under their own paths, and only the KEPT
newest of those folders stay. Queuekeeper's own folder `.build/queuekeeper` is never touched, nor what the lane's
provision step wrote before the stopped lane's own work began, nor a symlink's target."""
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

OWN = ".build/queuekeeper"
RECORD = f"{OWN}/stopped-lanes.json"
SET_ASIDE = f"{OWN}/set-aside"
# How many set-aside folders stay, the newest: the files are evidence, but a checkout cannot keep them for ever.
KEPT = 2
# The most the stops of one record keep, the newest, so that a checkout nobody passes in for long has a bounded record.
STOPS = 20


def load(checkout):
    """{"running": {lane, began} or None, "stops": [{lane, began, stopped, how}]}, empty when nothing is recorded or
    the record cannot be read."""
    try: found = json.loads((Path(checkout) / RECORD).read_text())
    except (OSError, ValueError): return {"running": None, "stops": []}
    if not isinstance(found, dict): return {"running": None, "stops": []}
    return {"running": found.get("running") if isinstance(found.get("running"), dict) else None,
            "stops": [stop for stop in found.get("stops", []) if isinstance(stop, dict)]}


def save(checkout, record):
    """Write record, or remove the file when it holds nothing. A record that cannot be written is no failure: the
    worker only loses its chance to say a lane was stopped."""
    path = Path(checkout) / RECORD
    try:
        if not record["running"] and not record["stops"]:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps({"running": record["running"], "stops": record["stops"][-STOPS:]}))
        os.replace(temporary, path)
    except OSError: pass


def adopt(checkout, now=None):
    """Count a lane still recorded as running, when no lane runs here, as stopped by the worker's own end: the
    record says it began and nothing says it finished."""
    record = load(checkout)
    if record["running"]:
        record["stops"].append({**record["running"], "stopped": now or time.time(), "how": "the worker ended while it ran"})
        record["running"] = None
        save(checkout, record)


def begin(checkout, lane, began):
    """Record that lane runs here from began."""
    record = load(checkout)
    record["running"] = {"lane": str(lane), "began": began}
    save(checkout, record)


def finished(checkout):
    """Record that the lane that ran here ended with a verdict of its own."""
    record = load(checkout)
    record["running"] = None
    save(checkout, record)


def stopped(checkout, lane, began, how, now=None):
    """Record that lane, begun at began, was stopped, and how in words."""
    record = load(checkout)
    record["running"] = None
    record["stops"].append({"lane": str(lane), "began": began, "stopped": now or time.time(), "how": how})
    save(checkout, record)


def stops(checkout):
    """The stops recorded here since a whole gate last passed."""
    return load(checkout)["stops"]


def passed(checkout, lanes):
    """Forget the stops once a gate passed whose lanes, those that ran whole and here, hold every lane that stopped. One
    that ran on another Mac, in part or not at all, as a reused pass, read nothing that a stopped lane left here."""
    record = load(checkout)
    if record["running"] or not record["stops"]: return
    if not {stop.get("lane") for stop in record["stops"]} <= {str(lane) for lane in lanes}: return
    record["stops"] = []
    save(checkout, record)


def windows(checkout, record_stops):
    """[(from, to)] in which a stopped lane's own work wrote: from its start, or from the end of its provision step
    when that ran in it (the provision lane's log, last written then, is newer than the start), to its stop."""
    found = []
    for stop in record_stops:
        began, ended = stop.get("began"), stop.get("stopped")
        if not isinstance(began, (int, float)) or not isinstance(ended, (int, float)): continue
        with contextlib.suppress(OSError):
            provisioned = (Path(checkout) / OWN / "provision/run.log").stat().st_mtime
            if began <= provisioned <= ended: began = provisioned
        found.append((began, ended))
    return found


def written(checkout, record_stops):
    """The ignored files under checkout, by their paths from it, that a stopped lane wrote: one whose modification time
    falls in a window of a stop. Not under Queuekeeper's own folder, nor beneath a symlink; a symlink is itself judged
    by its own time, never its target's."""
    root = Path(checkout)
    real = Path(os.path.realpath(root))
    spans = windows(root, record_stops)
    if not spans: return []
    listing = subprocess.run(["git", "-C", str(root), "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
                             capture_output=True, check=False)
    found = []
    for name in listing.stdout.decode(errors="surrogateescape").split("\0"):
        if not name or name == OWN or name.startswith(OWN + "/") or name == ".git" or name.startswith(".git/"):
            continue
        path = root / name
        try:
            status = path.lstat()
            # A folder on the way that is a symlink leads out of the checkout, or back into it elsewhere.
            if Path(os.path.realpath(path.parent)) != real / Path(name).parent: continue
        except OSError: continue
        if any(start <= status.st_mtime <= end + 1 for start, end in spans): found.append(name)
    return found


def set_aside(checkout, record_stops, now=None):
    """Move the ignored files a stopped lane wrote (written) to a new folder of SET_ASIDE, keeping the paths under it,
    and return (folder, how many moved). Only the KEPT newest folders stay. A file that cannot be moved stays."""
    root = Path(checkout)
    names = written(root, record_stops)
    moved = 0
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now or time.time()))
    folder = root / SET_ASIDE / stamp
    for number in range(2, 100):
        if not folder.exists(): break
        folder = root / SET_ASIDE / f"{stamp}-{number}"
    for name in names:
        target = folder / name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(root / name, target)
            moved += 1
        except OSError: continue
    base = root / SET_ASIDE
    with contextlib.suppress(OSError):
        for old in sorted(item for item in base.iterdir() if item.is_dir())[:-KEPT]: shutil.rmtree(old, ignore_errors=True)
    return folder, moved


def words(record_stops):
    """The stopped lanes in a sentence's words: `gate, stopped as an entry left the queue`."""
    return "; ".join(f"{stop.get('lane')} ({stop.get('how')})" for stop in record_stops)
