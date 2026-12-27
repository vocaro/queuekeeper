"""Delivery: the journal's events since the last delivery, each told through every channel that is on.

A delivery is a process of its own (`python3 -m queuekeeper_notify DIRECTORY`), which the process that
wrote an event starts apart from itself (spawn) and never waits for. It keeps where it stopped beside the journal:

    <common>/queuekeeper-queue/visibility-notify.json   the last event read, plus any pending owner-hold retry
    <common>/queuekeeper-queue/visibility-notify.lock   one delivery at a time

so a delivery that dies loses at most its own notices, the next one goes on from the same place, and no event is
replayed however many deliveries start. What a channel refuses is written to notify.log, beside the owner's
settings, and holds up neither the other channels nor the next notice. The checker retries an active owner hold
once, only through the channels that explicitly refused its original notice."""
import contextlib
import fcntl
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit

from queuekeeper import views, visibility
from . import channels, rules

CURSOR, LOCK, LOG, LOG_LIMIT = "visibility-notify.json", "visibility-notify.lock", "notify.log", 1 << 20
HOLD_RETRY = "ownerHoldRetry"
# A first delivery tells of nothing older than this many seconds: the journal's history is not news.
FIRST = 120
# The most notices one delivery sends as they are; the rest go as one that counts them.
MOST = 5
MODULE = __package__


def settings():
    found = visibility.settings().get("notify")
    return found if isinstance(found, dict) else {}


def log_path():
    return visibility.settings_path().parent / LOG


def log(words):
    """Append a line to the feature's log. Nothing here raises."""
    with contextlib.suppress(Exception):
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if path.stat().st_size > LOG_LIMIT: path.replace(path.with_name(LOG + ".1"))
        with path.open("a") as stream: stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {words}\n")


def repository_of(directory):
    """The name of the repository whose queue is kept in directory, <common>/queuekeeper-queue: the folder that
    holds its .git, or a bare repository's own name."""
    common = Path(directory).parent
    return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")


def spawn(directory, event):
    """Start a delivery for the queue kept in directory, apart from this process, when event is one a rule that is
    on tells of (plugins.AFTER_EVENT). It returns at once."""
    if visibility.switched_off() or rules.rule_of(event, rules.chosen(settings())) is None: return
    start(str(directory))


def start(*arguments):
    """Start this feature's process (`python3 -m queuekeeper_notify ARGUMENTS`) apart from this one, which
    does not wait for it."""
    package_root = str(Path(__file__).resolve().parents[1])
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [package_root, *filter(None, [os.environ.get("PYTHONPATH")])])}
    started = subprocess.Popen([sys.executable, "-m", MODULE, *arguments], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment,
                               start_new_session=True, cwd="/")
    # It outlives this process, which must not wait for it; one that ends first is reaped here.
    threading.Thread(target=started.wait, daemon=True).start()


def pending(directory, cursor, now):
    """The journal's events after the one cursor names, or, with no cursor, those of the last FIRST seconds. A
    cursor whose event the journal no longer holds stands for its time."""
    found = views.journal(None, directory=directory)["events"]
    if cursor:
        for index, event in enumerate(found):
            if event.get("id") == cursor.get("id"): return found[index + 1:]
    since = cursor.get("time", 0) if cursor else now - FIRST
    return [event for event in found if isinstance(event.get("time"), (int, float)) and event["time"] > since]


def read_cursor(directory):
    try: found = json.loads((Path(directory) / CURSOR).read_text())
    except (OSError, ValueError): return None
    return found if isinstance(found, dict) and isinstance(found.get("time"), (int, float)) else None


def write_cursor(directory, event, retry=None):
    path = Path(directory) / CURSOR
    staged = path.with_suffix(f".{os.getpid()}.tmp")
    cursor = {"id": event.get("id"), "time": event.get("time", 0)}
    if retry: cursor[HOLD_RETRY] = retry
    staged.write_text(json.dumps(cursor) + "\n")
    os.replace(staged, path)


def gathered(notices):
    """notices as they are sent: the first MOST - 1 of more than MOST, then one that counts the rest."""
    if len(notices) <= MOST: return notices
    rest = notices[MOST - 1:]
    urgent = any(notice["level"] == rules.URGENT for notice in rest)
    return [*notices[:MOST - 1], {
        "rule": "several", "level": rules.URGENT if urgent else rules.NORMAL, "title": f"{len(rest)} more notices",
        "body": rules.cut("; ".join(f"{notice['title']}: {notice['body']}" for notice in rest)),
        "repository": rest[0]["repository"], "event": None}]


def dashboard_origin(value):
    """Only an HTTPS origin, without a username, password, path, query or fragment."""
    if not isinstance(value, str) or any(character.isspace() for character in value):
        raise ValueError("dashboard URL must be an HTTPS origin")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment or not re.fullmatch(r"[A-Za-z0-9.\-]+(?::[0-9]+)?", url.netloc)):
        raise ValueError("dashboard URL must be an HTTPS origin")
    _ = url.port
    return f"https://{url.netloc}"


def with_dashboard_link(notice, settings):
    origin = settings.get("dashboardURL")
    if not origin:
        return notice
    try:
        origin = dashboard_origin(origin)
    except ValueError:
        return notice
    event = notice.get("event") or {}
    identifier = event.get("id")
    if notice.get("rule") == "test":
        url = origin + "/"
    elif isinstance(identifier, str) and identifier:
        url = origin + "/event/" + quote(identifier, safe="")
    else:
        url = origin + "/"
    return {**notice, "dashboardURL": url, "body": notice["body"] + "\n" + url}


def send(notice, found=None, *, only=None, skip=()):
    """Send through enabled channels. Return the accepted count, definite refusals and uncertain outcomes."""
    found = settings() if found is None else found
    notice = with_dashboard_link(notice, found)
    sent, refused, uncertain = 0, {}, {}
    for name, module, config in channels.on(found):
        if name in skip or (only is not None and name not in only): continue
        try:
            module.send(notice, config)
            sent += 1
        except channels.NotDelivered as error:
            refused[name] = f"{name} did not send \"{notice['title']}\": {error}"
        except Exception as error:  # noqa: BLE001
            uncertain[name] = f"{name} could not confirm delivery of \"{notice['title']}\": {error}"
    return sent, refused, uncertain


def last_hold_transition(records):
    return next((event for event in reversed(records) if event.get("kind") in {"queue.held", "queue.resumed"}), None)


def deliver(directory, now=None):
    """Tell of events since the last delivery. Move the cursor before sending each batch.

    Only an explicit refusal of the current hold, for the owner or for a broken main (rules.HOLDS), can earn a
    separate retry on the next check.
    """
    now = time.time() if now is None else now
    found = settings()
    with (Path(directory) / LOCK).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cursor = read_cursor(directory)
        fresh = pending(directory, cursor, now)
        if not fresh: return 0
        transition = last_hold_transition(fresh)
        retry = (cursor or {}).get(HOLD_RETRY) if transition is None else None
        write_cursor(directory, fresh[-1], retry)
        on, repository = rules.chosen(found), repository_of(directory)
        notices = [notice for notice in (rules.notice(event, on, repository) for event in fresh) if notice]
        # Keep such a hold distinct when a burst would otherwise fold it into the summary.
        if len(notices) > MOST:
            for index in range(MOST - 1, len(notices)):
                if notices[index]["rule"] in rules.HOLDS and notices[index]["event"] == transition:
                    notices.insert(MOST - 2, notices.pop(index))
                    break
        notices = gathered(notices)
        told = 0
        for notice in notices:
            sent, refused, uncertain = send(notice, found)
            told += bool(sent)
            if refused and notice["rule"] in rules.HOLDS and notice["event"] == transition:
                write_cursor(directory, fresh[-1], {"event": transition, "channels": list(refused)})
            for words in (*refused.values(), *uncertain.values()): log(words)
        if notices and not channels.on(found): log(f"{len(notices)} notice(s) of {repository} went nowhere: no channel is on")
        return told


def retry_owner_hold(directory, now):
    """Retry only explicit refusals of the same hold (rules.HOLDS), once under the event delivery lock."""
    if not (read_cursor(directory) or {}).get(HOLD_RETRY): return
    with (Path(directory) / LOCK).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cursor = read_cursor(directory) or {}
        retry = cursor.get(HOLD_RETRY)
        if not isinstance(retry, dict): return
        event, names = retry.get("event"), retry.get("channels")
        found = settings()
        on = rules.chosen(found)
        notice = None
        if (isinstance(event, dict) and isinstance(names, list)
                and rules.rule_of(event, on) in rules.HOLDS
                and last_hold_transition(pending(directory, cursor, now)) is None):
            current = views.hold(None, directory=directory)
            # A hold that cannot be read is not known to be gone: the retry is kept for the next look.
            if current["error"]: raise OSError(f"the hold could not be read: {current['error']}")
            original = event.get("why")
            if isinstance(original, str) and current["held"] == original.strip():
                notice = rules.notice(event, on, repository_of(directory))
        # Consume before sending, as for new events. Never repeat a channel after an uncertain result.
        write_cursor(directory, cursor)
        if notice:
            _, refused, uncertain = send(notice, found, only=names)
            for words in (*refused.values(), *uncertain.values()): log(words)


def main(argv):
    """The feature's process: a delivery for the queue kept in DIRECTORY, or with --check a look for a queue that
    is stuck in the repository at ROOT (check)."""
    checking = argv[:1] == ["--check"]
    if len(argv) != 1 + checking:
        print(f"usage: python3 -m {MODULE} DIRECTORY | --check ROOT", file=sys.stderr)
        return 2
    if visibility.switched_off() or "notify" not in visibility.enabled(): return 0
    try:
        if checking:
            from . import check  # the doctor-errors view loads the project's plugins for the checks `qk doctor` fails on
            findings, _ = check.check(argv[1])
            return int(any(finding["signal"] == rules.CHECK_FAILED for finding in findings))
        else: deliver(argv[0])
    except Exception as error:  # noqa: BLE001
        log(f"the {'check of' if checking else 'delivery for'} {argv[-1]} stopped: {error}")
        return 1
    return 0
