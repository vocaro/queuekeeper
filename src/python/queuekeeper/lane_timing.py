"""Each lane's timing guidance: a baseline from its recent passing runs, a warning while a run goes past it, an optional
fail threshold relative to it, the notice an agent is shown when a limit stops a lane, and `qk timing`, which shows the
baselines and marks their history stale.

The budget (budgets.py) judges the gate after it lands, and stall detection (progress.py) a lane that goes quiet; a lane
that keeps printing but takes far longer than it used to said nothing until its timeout, which is a backstop for a
loaded host and not a measure of the lane. Here each passing whole run of a lane on this Mac appends its own work's
seconds, from its command's start to its end and without its wait for admission, to this Mac's timing history,
HISTORY beside the admission log (resources.log_path), by project and lane, with one previous generation as
wait_history keeps. A lane's baseline is the 90th percentile, by nearest rank, of its newest RECENT such runs since its
history was last marked stale, once it has FEWEST of them. Timeout advice uses the longest of each Mac's newest
eligible passing runs. Deliberately delayed diagnostics can record an exclusion reason with a pass, and
`qk timing exclude` can append a reason for one earlier pass. The ordinary baseline uses the full passing history.

At the start of a lane's work, a record beside its wait record (live_path) gives `qk queue status`, `qk queue wait`
and their JSON the baseline, which a run on another Mac sends back with its wait record. Past its baseline the lane
updates the live record and warns once in its log and on qk run's standard error, which the queue's gate log keeps.
A lane group has no timing of its
own: each of its members is timed against its own baseline as it runs in the group, records its own passing runs and
says its own warnings, which the group's live record holds together, one entry per member (vocaro/queuekeeper#284).
A direct run on another Mac also records here, on the Mac that sent it, its longest wait between progress lines
(record_step), whose slowest a later run's heartbeat names a longer quiet against (slowest_step, vocaro/queuekeeper#66).
A lane may also give a fail threshold
relative to its baseline ("timing": {"fail": "+25%"} or "+2m"), which applies once the baseline has the lane's
minSamples runs (MIN_SAMPLES by default): past it the lane is stopped, as a stall is, and fails, as a lane that got
slower is a change's to explain. A run on a loaded host can go past it too, which is why it is opt-in.

A lane may also state how long it is meant to take, "targetMinutes", the project's own word rather than the lane's
history, so that a lane that has always been slow, or that slows a little with each change, is still told apart from
its intended size (vocaro/queuekeeper#367). It never stops or fails a lane: a run that ends, passing or failing, past
its target says a warning naming the lane, its time and its target (Pace.ended), in its log, on qk run's standard
error and in the live record, where the p90's warning goes. A run that a limit stopped shows its limit's notice
instead, and a run inside its target says nothing. The gate's budget (budgets.py) stays apart: it judges the median
of the gate's landings, and a target each run. A target past the lane's timeout is refused (check).

A limit that stops a lane, its timeout, its stall bound or its fail threshold, shows the lane's notice (DEFAULT_NOTICE
unless the lane's "notice", or its stall's own, says otherwise), so that an agent fixes the slowness rather than
raises the limit.

`qk timing stale LANE --reason WHY` marks LANE's history, or every lane's with --all, stale as of now: a deliberate
change to a lane's workload then sets no warning or failure against runs before it, and the gate's budget median
(budgets.py) leaves out gate runs that settled before it. The marks travel with a dispatch to another Mac, whose own
history the lane's runs there are judged by (STALE_VARIABLE). Nothing here may stop or slow a lane: a history that
cannot be read or written is said on standard error and left as it is."""
import argparse
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time

from . import offload_host

PREVIOUS, HISTORY = offload_host.TIMING_LOGS
LOCK, LIMIT = "timings.lock", 2 << 20
# The newest passing runs a baseline is taken over, and the fewest that make one.
RECENT, FEWEST = 20, 5
# The runs a baseline needs before a fail threshold applies, unless the lane's minSamples says otherwise.
MIN_SAMPLES = 10
PERCENTILE = 90
# Every lane's history, in a stale mark.
EVERY_LANE = "*"
# The stale marks a dispatch carries to the Mac that runs it, as {LANE or "*": epoch time}.
STALE_VARIABLE = "QUEUEKEEPER_TIMING_STALE"
TIMEOUT_EXCLUDE_VARIABLE = offload_host.TIMEOUT_EXCLUDE_VARIABLE
# What a limit that stops a lane tells its reader, unless the lane says otherwise.
DEFAULT_NOTICE = ("do not raise the limit just to make the gate pass: find what made the lane slower, or, when the "
                  "work grew on purpose, mark its timing history stale (qk timing stale LANE --reason WHY) and have "
                  "the owner approve a new limit")
# The line a timing warning or failure starts with, in a lane's log, the queue's gate log and qk run's standard error,
# which agent_results finds there.
PREFIX = "queuekeeper timing: "
NOTICE_PREFIX = "queuekeeper notice: "
LINE = re.compile(r"^" + re.escape(PREFIX) + r"(.+)$", re.M)
NOTICE_LINE = re.compile(r"^" + re.escape(NOTICE_PREFIX) + r"(.+)$", re.M)
THRESHOLD = re.compile(r"^\+(\d+(?:\.\d+)?)(%|s|m|h)$")
UNITS = {"s": 1, "m": 60, "h": 3600}
# The suffix of the live record beside a lane's wait record (lane_wait.VARIABLE).
LIVE = ".timing"
# Held while a lane group's member updates the group's live record, which its other members write too.
SHARED = threading.Lock()


def path():
    """This Mac's timing history, beside its admission log, and so in a test's own HEAVY_SLOT_DIR namespace."""
    from queuekeeper import resources
    return resources.log_path().with_name(HISTORY)


def threshold(text):
    """A fail threshold's ("percent", 25.0) for "+25%", or ("seconds", 120.0) for "+2m"; ValueError for anything else."""
    matched = THRESHOLD.match(text) if isinstance(text, str) else None
    if not matched or float(matched.group(1)) <= 0:
        raise ValueError("must be a relative threshold such as \"+25%\", \"+90s\", \"+2m\" or \"+1h\"")
    amount, unit = float(matched.group(1)), matched.group(2)
    return ("percent", amount) if unit == "%" else ("seconds", amount * UNITS[unit])


def check(name, lane):
    """A lane's timing, target and notice settings, as config.parse checks them."""
    if "notice" in lane and (not isinstance(lane["notice"], str) or not lane["notice"].strip()):
        raise ValueError(f"{name}.notice must be the words shown when a limit stops the lane")
    if "targetMinutes" in lane:
        from . import processes
        target = lane["targetMinutes"]
        if not number(target) or target <= 0:
            raise ValueError(f"{name}.targetMinutes must be a positive number of minutes")
        # A target past the timeout could never be passed by a run that ends by itself: the timeout stops it first.
        timeout = lane.get("timeout", processes.DEFAULT_LIMIT)
        if number(timeout) and target * 60 > timeout:
            raise ValueError(f"{name}.targetMinutes {target:g} is past the lane's "
                             + ("timeout" if "timeout" in lane else "default timeout")
                             + f" of {timeout:g}s ({words(timeout)}): a target is the time the lane is meant to "
                             "take inside its timeout, so lower the target or give the lane a longer timeout")
    if "timing" not in lane: return
    settings = lane["timing"]
    if not isinstance(settings, dict) or set(settings) - {"warn", "fail", "minSamples"}:
        raise ValueError(f"{name}.timing supports warn, fail and minSamples")
    if "warn" in settings and type(settings["warn"]) is not bool:
        raise ValueError(f"{name}.timing.warn must be true or false")
    if "fail" in settings:
        try: threshold(settings["fail"])
        except ValueError as error: raise ValueError(f"{name}.timing.fail {error}") from None
    if "minSamples" in settings and (type(settings["minSamples"]) is not int or settings["minSamples"] < FEWEST):
        raise ValueError(f"{name}.timing.minSamples must be an integer of at least {FEWEST}")


def notice(lane, stall=False):
    """The words a limit that stops lane shows: its stall's own for a stall, else the lane's, else DEFAULT_NOTICE."""
    if stall and isinstance((lane.get("stall") or {}).get("notice"), str): return lane["stall"]["notice"].strip()
    return lane["notice"].strip() if isinstance(lane.get("notice"), str) else DEFAULT_NOTICE


def notice_line(lane_name, lane, limit, stall=False):
    return f"{NOTICE_PREFIX}{lane_name} reached its {limit}: {notice(lane, stall)}"


def append(entry):
    """Append entry to this Mac's history under its lock, the previous generation taking the history past LIMIT."""
    try:
        log = path()
        log.parent.mkdir(parents=True, exist_ok=True)
        text = (json.dumps(entry) + "\n").encode()
        with (log.parent / LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with contextlib.suppress(FileNotFoundError):
                size = log.stat().st_size
                if size and size + len(text) > LIMIT: log.replace(log.with_name(PREVIOUS))
            fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
            try: os.write(fd, text)
            finally: os.close(fd)
        return True
    except Exception as error:  # noqa: BLE001 - a history that cannot be written never stops a lane
        with contextlib.suppress(Exception):
            print(f"queuekeeper: the timing history was not written: {error}", file=sys.stderr, flush=True)
        return False


def read():
    """The history's lines, oldest first, from both generations; a line that is no object is left out."""
    return offload_host.timing_history(path().parent)


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def timeout_exclusion_fields():
    """The reason an explicitly diagnostic run leaves its timing out of timeout advice."""
    reason = os.environ.get(TIMEOUT_EXCLUDE_VARIABLE, "").strip()
    return {"timeoutCalibrationExcluded": reason} if reason else {}


def record(project, lane, seconds, commit=None, at=None):
    """A passing whole run of lane took seconds of its own work."""
    if not number(seconds) or seconds <= 0: return False
    return append({"event": "run", "time": round(time.time() if at is None else at, 3), "project": project,
                   "lane": lane, "seconds": round(seconds, 1), **({"commit": commit} if commit else {}),
                   **timeout_exclusion_fields()})


def record_step(project, lane, host, seconds, at=None):
    """A passing whole run of lane on another Mac, host, went at most seconds between the progress lines its log
    showed on this Mac, counting from its log's first line to its last (remote.Progress). It is kept rounded up to
    a tenth of a second, so that lines that came together still count as a measured run."""
    if not number(seconds) or seconds < 0 or not isinstance(host, str) or not host: return False
    return append({"event": "step", "time": round(time.time() if at is None else at, 3), "project": project,
                   "lane": lane, "host": host, "seconds": max(math.ceil(seconds * 10) / 10, 0.1)})


def slowest_step(project, lane, host, entries=None):
    """Lane's slowest measured step on host: {"seconds", "samples"}, the longest quiet interval between progress lines
    over its newest RECENT passing runs there since its last stale mark, or None with fewer than FEWEST of them."""
    entries = read() if entries is None else entries
    since = stale_since(stale_marks(project, entries), lane)
    steps = [entry["seconds"] for entry in entries
             if entry.get("event") == "step" and entry.get("project") == project and entry.get("lane") == lane
             and entry.get("host") == host and number(entry.get("seconds")) and entry["seconds"] > 0
             and (since is None or entry["time"] > since)][-RECENT:]
    return {"seconds": max(steps), "samples": len(steps)} if len(steps) >= FEWEST else None


def mark_stale(project, lanes, reason, at=None):
    """Mark the history of each of lanes, or EVERY_LANE's, stale as of at (now)."""
    when = round(time.time() if at is None else at, 3)
    return all(append({"event": "stale", "time": when, "project": project, "lane": lane, "reason": reason})
               for lane in lanes)


def carried():
    """The stale marks a dispatch brought from the Mac that sent it (STALE_VARIABLE), as {LANE: epoch time}."""
    try: marks = json.loads(os.environ.get(STALE_VARIABLE) or "{}")
    except ValueError: return {}
    return {lane: when for lane, when in marks.items() if isinstance(lane, str) and number(when)} \
        if isinstance(marks, dict) else {}


def stale_marks(project, entries=None, *, carried_marks=None):
    """The newest stale mark of each lane of project, EVERY_LANE's among them, as {LANE: epoch time}, with those a
    dispatch carried here or the supplied carried_marks for another lane."""
    marks = carried() if carried_marks is None else dict(carried_marks)
    for entry in read() if entries is None else entries:
        if entry.get("event") != "stale" or entry.get("project") != project or not isinstance(entry.get("lane"), str):
            continue
        marks[entry["lane"]] = max(marks.get(entry["lane"], 0), entry["time"])
    return marks


def stale_since(marks, lane):
    """When lane's history was last marked stale, by its own mark or every lane's, or None."""
    found = [marks[key] for key in (lane, EVERY_LANE) if number(marks.get(key))]
    return max(found) if found else None


def percentile(values, share=PERCENTILE):
    """The nearest-rank percentile of values."""
    ordered = sorted(values)
    return ordered[max(math.ceil(share / 100 * len(ordered)) - 1, 0)]


def baseline(project, lane, entries=None, *, carried_marks=None):
    """Lane's baseline on this Mac: {"p90", "median", "samples", "staleSince"} over its newest RECENT passing runs
    since its last stale mark, or None with fewer than FEWEST of them."""
    entries = read() if entries is None else entries
    since = stale_since(stale_marks(project, entries, carried_marks=carried_marks), lane)
    runs = recent_runs(project, lane, entries, since)
    if not runs: return None
    ordered = sorted(runs)
    return {"p90": percentile(runs), "median": ordered[len(ordered) // 2] if len(ordered) % 2
            else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2,
            "samples": len(runs), "staleSince": since}


def recorded_runs(project, lane, entries):
    """The retained passing runs of this project and lane, in journal order."""
    return [entry for entry in entries if entry.get("event") == "run" and entry.get("project") == project
            and entry.get("lane") == lane and number(entry.get("seconds"))]


def run_key(at, seconds, commit):
    return at, seconds, commit if isinstance(commit, str) else None


def timeout_exclusions(project, lane, entries):
    """Reasons appended to the history after the passing runs they cite."""
    return {run_key(entry["runTime"], entry["seconds"], entry.get("commit")): entry["reason"] for entry in entries
            if entry.get("event") == "timeout-exclusion" and entry.get("project") == project
            and entry.get("lane") == lane and number(entry.get("runTime")) and number(entry.get("seconds"))
            and isinstance(entry.get("reason"), str) and entry["reason"]}


def timeout_exclusion(entry, exclusions):
    return entry.get("timeoutCalibrationExcluded") or exclusions.get(
        run_key(entry["time"], entry["seconds"], entry.get("commit")))


def recent_runs(project, lane, entries, since, *, for_timeout=False):
    """The newest passing whole runs since the stale mark, once this Mac alone has enough for a baseline."""
    excluded = timeout_exclusions(project, lane, entries) if for_timeout else {}
    runs = [entry["seconds"] for entry in recorded_runs(project, lane, entries)
            if (since is None or entry["time"] > since)
            and (not for_timeout or not timeout_exclusion(entry, excluded))][-RECENT:]
    return runs if len(runs) >= FEWEST else []


def explicit_timeouts(config):
    return {name: config["lanes"][name]["timeout"] for name in lanes_of(config) if "timeout" in config["lanes"][name]}


def timeout_warnings(project, timeouts, remote_histories):
    """The lane's longest eligible passing run, with each Mac's sample count judged separately."""
    if not timeouts: return []
    here = read()
    marks = stale_marks(project, here)
    histories = [(offload_host.mac_name(), here, marks)]
    for host, there in remote_histories:
        there_marks = stale_marks(project, there)
        for lane, when in marks.items(): there_marks[lane] = max(there_marks.get(lane, when), when)
        histories.append((host, there, there_marks))
    warnings = []
    for name, timeout in timeouts.items():
        longest, mac, samples = max(
            ((max(runs), host, len(runs)) for host, entries, stale in histories
             if (runs := recent_runs(project, name, entries, stale_since(stale, name), for_timeout=True))),
            key=lambda run: run[0], default=(0, None, 0))
        if too_close(longest, timeout):
            warnings.append(f"{name} timeout is {timeout:g}s, less than twice its longest recent passing run of "
                            f"{longest:g}s on {mac} ({samples} passing runs)")
        elif too_far(longest, timeout):
            warnings.append(f"{name} timeout is {timeout:g}s, more than three times its longest recent passing run of "
                            f"{longest:g}s on {mac} ({samples} passing runs); the guide's sizing rule gives "
                            f"{sized_timeout(longest):g}s")
    return warnings


def too_close(seconds, timeout):
    """The guide's two-times rule, shared by doctor and the run summary."""
    return timeout is not None and timeout < 2 * seconds


def too_far(seconds, timeout):
    """The guide's three-times upper bound, never below what the sizing rule itself gives, so a timeout at the rule's
    60 s floor or rounded value is not too long; a lane with no eligible run (seconds 0) is never too far."""
    return timeout is not None and seconds > 0 and timeout > max(3 * seconds, sized_timeout(seconds))


def sized_timeout(seconds):
    """The guide's sizing rule: twice the slowest run, rounded up to a whole minute under 10 minutes, otherwise to the
    next 5 minutes, and at least 60 s."""
    step = 60 if 2 * seconds < 600 else 300
    return max(60, math.ceil(2 * seconds / step) * step)


def passing_timeout_warning(name, seconds, timeout):
    if too_close(seconds, timeout):
        return f"{name} passed in {seconds:.1f}s, using more than half of its {timeout:g}s timeout"


def fail_seconds(settings, found):
    """The seconds past which a lane with these timing settings fails, against the baseline found, or None: no fail
    threshold, no baseline, or fewer runs in it than its minSamples."""
    if not isinstance(settings, dict) or "fail" not in settings or found is None: return None
    if found["samples"] < settings.get("minSamples", MIN_SAMPLES): return None
    kind, amount = threshold(settings["fail"])
    return found["p90"] * (1 + amount / 100) if kind == "percent" else found["p90"] + amount


def target_seconds(lane):
    """The seconds lane is meant to take (targetMinutes), or None."""
    target = lane.get("targetMinutes") if isinstance(lane, dict) else None
    return target * 60 if number(target) and target > 0 else None


def words(seconds):
    seconds = int(round(seconds))
    if seconds < 60: return f"{seconds}s"
    if seconds < 3600: return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def minutes(seconds):
    """seconds as whole minutes, rounded to the nearest, a tie down (10m30s is 10m)."""
    return max(0, math.ceil(seconds / 60 - 0.5))


def estimate_words(seconds):
    """An estimated time to the nearest minute: <1m, 12m, 1h 5m. Only an estimate (a usual time, a time left) is said
    this way; a measurement keeps its seconds (words). Every renderer of an estimate rounds as this does
    (vocaro/queuekeeper#483)."""
    whole = minutes(seconds)
    if whole < 1: return "<1m"
    if whole < 60: return f"{whole}m"
    hours, rest = divmod(whole, 60)
    return f"{hours}h {rest}m" if rest else f"{hours}h"


def range_words(low, high, joiner="–"):
    """An estimated range as one value when its ends round to the same minute, else both joined by joiner."""
    first, last = estimate_words(low), estimate_words(high)
    return last if first == last else f"{first}{joiner}{last}"


def over_words(seconds):
    """"2m over", how far past an estimate's high end a run is, or "" while that rounds to less than 1m."""
    return f"{estimate_words(seconds)} over" if minutes(seconds) >= 1 else ""


class Pace:
    """A running lane's place against its baseline, which supervise asks every second or so (observe)."""

    def __init__(self, name, lane, project, entries=None, live=None, clock=time.monotonic, commit=None, group=None):
        """group, the name of the lane group name runs in, makes this one entry of the group's live record, which the
        group clears once as it starts (clear_live) rather than each member as it starts."""
        self.name, self.lane, self.clock, self.project, self.commit, self.group = name, lane, clock, project, commit, group
        settings = lane.get("timing") if isinstance(lane.get("timing"), dict) else {}
        self.warns = settings.get("warn", True)
        try: self.base = baseline(project, name, entries)
        except Exception:  # noqa: BLE001 - an unreadable history gives no baseline
            self.base = None
        try: self.limit = fail_seconds(settings, self.base)
        except ValueError: self.limit = None
        self.setting = settings.get("fail")
        self.target, self.overdue = target_seconds(lane), None
        self.live = live if live is not None else live_path()
        self.began, self.started, self.warned, self.failed = clock(), time.time(), None, None
        if self.live is not None and group is None: clear_live(self.live)
        if self.base is not None:
            self.publish("baseline")
        elif self.live is not None and group is None:
            # The receiver can attest to elapsed work even before it has enough passes for a baseline.
            write_live(self.live, {"lane": self.name, "state": "started", "startedMonotonic": self.began,
                                   "timingReporter": os.getpid()})

    def active(self):
        """Whether there is anything to watch: a baseline to warn against, or a threshold to fail past."""
        return self.base is not None and (self.warns or self.limit is not None)

    def summary(self):
        """What the receipt keeps of the run's timing: its baseline's and its target's, or None with neither."""
        target = {**({"targetSeconds": round(self.target, 1)} if self.target else {}),
                  **({"pastTarget": self.overdue} if self.overdue else {})}
        if self.base is None: return target or None
        return {"usualHighSeconds": round(self.base["p90"], 1), "usualLowSeconds": round(self.base["median"], 1),
                "samples": self.base["samples"], **({"failSeconds": round(self.limit, 1)} if self.limit else {}),
                **({"warned": self.warned} if self.warned else {}), **({"failed": self.failed} if self.failed else {}),
                **target}

    def ended(self):
        """The run ended by itself, passing or failing: the warning line to log once when it took longer than its
        target (targetMinutes), or None. A run that a limit stopped is not asked."""
        if self.target is None or self.overdue is not None: return None
        elapsed = self.clock() - self.began
        if elapsed <= self.target: return None
        self.overdue = (f"{self.name} took {words(elapsed)}, past its target of {words(self.target)} "
                        f"(targetMinutes {self.lane['targetMinutes']:g})")
        self.publish("slow", "; ".join(filter(None, (self.warned, self.overdue))))
        return PREFIX + "warning: " + self.overdue

    def said_ended(self, log):
        """ended's warning, if any, at the end of the lane's log and on standard error, as observe's are said."""
        said = self.ended()
        if said is None: return None
        with contextlib.suppress(OSError), Path(log).open("a") as written: written.write(said + "\n")
        print(said, file=sys.stderr, flush=True)
        return said

    def observe(self):
        """(the lines to log, or None; why the lane fails now, or None). A first look that finds the lane past both its
        p90 and its fail threshold, as a busy Mac's late poll can, says the warning and the failure together."""
        if self.base is None: return None, None
        elapsed = self.clock() - self.began
        said = None
        if self.warns and self.warned is None and elapsed > self.base["p90"]:
            over = over_words(elapsed - self.base["p90"])
            self.warned = (f"{self.name} is taking longer than usual (usually "
                           f"{range_words(self.base['median'], self.base['p90'])}{', ' + over if over else ''})"
                           + (f"; it fails past {words(self.limit)} ({self.setting})" if self.limit else ""))
            said = PREFIX + "warning: " + self.warned
            self.publish("slow", self.warned)
        if self.limit is not None and self.failed is None and elapsed > self.limit:
            self.failed = (f"{self.name} ran past {words(self.limit)}, its fail threshold {self.setting} over its p90 "
                           f"of {words(self.base['p90'])} over its last {self.base['samples']} passing runs on this Mac")
            self.publish("failed", self.failed)
            return "\n".join(filter(None, (said, PREFIX + "failed: " + self.failed))), self.failed
        return said, None

    def passed(self):
        """The run passed: one more in the lane's history, timed from its start (record)."""
        return record(self.project, self.name, self.clock() - self.began, self.commit)

    def publish(self, state, said=None):
        if self.live is None: return
        # A lane with a target and no baseline yet publishes its target's warning alone.
        base = {"usualLowSeconds": round(self.base["median"], 1), "usualHighSeconds": round(self.base["p90"], 1),
                "samples": self.base["samples"]} if self.base is not None else {}
        live = {"lane": self.name, "state": state, "startedAt": self.started, "written": time.time(), **base,
                **({"failSeconds": round(self.limit, 1)} if self.limit else {}),
                **({"targetSeconds": round(self.target, 1)} if self.target else {})}
        if said is not None: live["words"] = said
        if self.group is None:
            return write_live(self.live, {**live, "startedMonotonic": self.began, "timingReporter": os.getpid()})
        with SHARED:
            try: found = json.loads(Path(self.live).read_text())
            except (OSError, ValueError): found = None
            lanes = found.get("lanes") if isinstance(found, dict) and isinstance(found.get("lanes"), dict) else {}
            lanes[self.name] = live
            write_live(self.live, grouped(self.group, lanes))


def grouped(group, lanes):
    """A lane group's live record from its members' own, {NAME: record}: failed if any member failed, its words each
    member's warning or failure, a failure's first, and the members' own under "lanes"."""
    members = sorted(lanes.values(), key=lambda member: (member.get("state") != "failed", member.get("startedAt", 0)))
    warnings = [member for member in members if isinstance(member.get("words"), str)]
    record = {"lane": group, "state": warnings[0]["state"] if warnings else "baseline",
              "startedAt": min(member.get("startedAt", 0) for member in members), "written": time.time(), "lanes": lanes}
    if warnings: record["words"] = "; ".join(member["words"] for member in warnings)
    return record


def baseline_words(record):
    """The measured duration of the lane's work on the Mac that started it, or each group member's own."""
    lanes = record.get("lanes")
    members = lanes.values() if isinstance(lanes, dict) else [record]
    lines = []
    for member in members:
        if not isinstance(member, dict): continue
        name, low, high, samples = (member.get(key) for key in ("lane", "usualLowSeconds", "usualHighSeconds", "samples"))
        if isinstance(name, str) and number(low) and number(high) and 0 <= low <= high \
                and type(samples) is int and samples >= FEWEST:
            lines.append(f"{name}: usually {range_words(low, high)} over {samples} passing runs on that Mac")
    return "; ".join(lines) or None


def holder_baseline(identity):
    """Past own work of the configured lane an admission holds, on the Mac that holds it: {"lane", "median", "p90",
    "samples"}, or None without enough passing runs."""
    if not isinstance(identity, dict): return None
    project, lane, since = (identity.get(key) for key in ("project", "lane", "staleSince"))
    if not all(isinstance(name, str) and name for name in (project, lane)): return None
    # The waiter's dispatch may have carried marks for its own project. Use the marks the holder received.
    marks = {lane: since} if number(since) else {}
    try: history = baseline(project, lane, carried_marks=marks)
    except Exception: return None  # noqa: BLE001 - an unreadable history gives no baseline
    return None if history is None else {**history, "lane": lane}


def holder_baseline_words(identity):
    """holder_baseline in words, or None."""
    history = holder_baseline(identity)
    if history is None: return None
    return baseline_words({"lane": history["lane"], "usualLowSeconds": history["median"], "usualHighSeconds": history["p90"],
                           "samples": history["samples"]})


def remaining_work(record):
    """Seconds left to the lane's usual range, its median to its p90, using the same Mac's monotonic clock."""
    if record.get("state") != "baseline" or "lanes" in record: return None
    samples = record.get("samples")
    if type(samples) is not int or samples < FEWEST: return None
    began, usual_low, usual_high = (record.get(key) for key in ("startedMonotonic", "usualLowSeconds", "usualHighSeconds"))
    if not all(map(number, (began, usual_low, usual_high))) or not 0 <= usual_low <= usual_high: return None
    elapsed = time.monotonic() - began
    if not 0 <= elapsed < usual_high: return None
    low, high = round(max(0, usual_low - elapsed)), round(usual_high - elapsed)
    return {"low": low, "high": high} if high else None


def clear_live(where):
    """Remove an earlier run's live record at where, as a run starts."""
    with contextlib.suppress(OSError): Path(where).unlink()


def live_path():
    """Where this run's live timing record goes: beside the lane's wait record, which a run on another Mac sends back
    (offload_host.relay_wait), or None for a run that names none."""
    from . import lane_wait
    wait = os.environ.get(lane_wait.VARIABLE)
    return Path(wait + LIVE) if wait else None


def write_live(where, record):
    where = Path(where)
    staged = where.with_name(f".{where.name}.{os.getpid()}")
    try:
        where.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(json.dumps(record) + "\n")
        os.replace(staged, where)
    except OSError:
        with contextlib.suppress(OSError): staged.unlink()


def live(wait, since=None, lane=None):
    """The live timing record beside the wait record at wait, or None: absent, unreadable, or written before since,
    the run's start. A startup baseline is for the requested lane, which an earlier provision step can differ from."""
    try: found = json.loads(Path(str(wait) + LIVE).read_text())
    except (OSError, ValueError): return None
    if not live_record(found): return None
    if since is not None and (not number(found.get("written")) or found["written"] < since): return None
    if lane is not None and found.get("state") == "baseline" and found.get("lane") != lane: return None
    found.pop("timingReporter", None)
    return found


def relayed(record, wait):
    """A live timing record another Mac sent back with its wait record, written beside this Mac's record at wait."""
    if wait and live_record(record):
        here = {**record, "written": time.time()}
        here.pop("startedMonotonic", None)
        here.pop("timingReporter", None)
        write_live(Path(str(wait) + LIVE), here)


def live_record(record):
    return isinstance(record, dict) and (isinstance(record.get("words"), str) or record.get("state") == "baseline")


def found_in(text):
    """The timing lines and notices a log holds, in order, each once."""
    seen = {}
    for matched in (*LINE.finditer(text), *NOTICE_LINE.finditer(text)):
        seen.setdefault(matched.group(0).strip(), matched.start())
    return [line for line, _ in sorted(seen.items(), key=lambda item: item[1])]


def lanes_of(config):
    return sorted(name for name, lane in config.get("lanes", {}).items() if "command" in lane)


def show(project, config, as_json=False):
    """`qk timing show`: each lane's baseline on this Mac, its fail threshold, and when it was last marked stale."""
    entries = read()
    marks = stale_marks(project, entries)
    rows = []
    for name in lanes_of(config):
        lane = config["lanes"][name]
        found = baseline(project, name, entries)
        settings = lane.get("timing") if isinstance(lane.get("timing"), dict) else {}
        limit = fail_seconds(settings, found)
        rows.append({"lane": name, "baseline": found, "fail": settings.get("fail"),
                     "failSeconds": round(limit, 1) if limit else None, "warn": settings.get("warn", True),
                     "staleSince": stale_since(marks, name)})
    if as_json:
        print(json.dumps({"schemaVersion": 1, "project": project, "history": str(path()), "lanes": rows}, indent=2))
        return 0
    for row in rows:
        found = row["baseline"]
        since = " since it was marked stale" if row["staleSince"] else ""
        said = (f"usually {range_words(found['median'], found['p90'])} over {found['samples']} passing runs"
                if found else f"no baseline yet (fewer than {FEWEST} passing runs{since})")
        if row["fail"]: said += f"; fails past {words(row['failSeconds'])} ({row['fail']})" if row["failSeconds"] \
            else f"; fail threshold {row['fail']} waits for more runs"
        if row["staleSince"]: said += f"; marked stale {time.strftime('%Y-%m-%d %H:%M', time.localtime(row['staleSince']))}"
        print(f"{row['lane']}: {said}")
    print(f"history: {path()}")
    return 0


def show_runs(project, lane, entries, as_json):
    exclusions = timeout_exclusions(project, lane, entries)
    runs = []
    for entry in recorded_runs(project, lane, entries):
        reason = timeout_exclusion(entry, exclusions)
        runs.append({**entry, "timeoutCalibrationExcluded": reason} if reason else entry)
    mac = offload_host.mac_name()
    if as_json:
        print(json.dumps({"schemaVersion": 1, "mac": mac, "project": project, "lane": lane, "runs": runs}, indent=2))
        return 0
    print(f"{project} {lane} on {mac}:")
    for run in runs:
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(run["time"]))
        commit = f" at {run['commit']}" if run.get("commit") else ""
        reason = run.get("timeoutCalibrationExcluded")
        suffix = f" (excluded from timeout advice: {reason})" if reason else ""
        print(f"  {run['time']} ({when}): {run['seconds']:g}s{commit}{suffix}")
    if not runs: print("  no retained passing runs")
    return 0


def farm_macs(project, only=None):
    """This Mac's and each farm Mac's timing history, for `qk timing --all-macs` and `--host`: a list of
    {"mac", "local", "entries", "marks", "problem"} with this Mac first. A farm Mac is read as doctor reads it (its
    survey's timingHistory), judged under its own stale marks and this Mac's, as doctor does; one that cannot be
    reached, or reports none, has entries None and its problem. only names one Mac, this one or the farm's, or is
    None for all of them; ValueError says when the farm has no such Mac."""
    from . import farm, remote
    here, mine = offload_host.mac_name(), read()
    marks = stale_marks(project, mine)
    macs = [{"mac": here, "local": True, "entries": mine, "marks": marks, "problem": None}]
    if only is not None and only.lower() in (here.lower(), "local", "this"): return macs
    farmed = [found for found in farm.active() if found["name"].lower() != here.lower()]
    if only is not None: farmed = [farm.find(only)]
    remote.remember_unanswered()
    for host, entries, problem in remote.timing_histories(project, [found["ssh"] for found in farmed]):
        there = stale_marks(project, entries or [], carried_marks={})
        for lane, when in marks.items(): there[lane] = max(there.get(lane, when), when)
        macs.append({"mac": farm.named(host), "local": False, "entries": entries, "marks": there, "problem": problem})
    return macs if only is None else macs[1:]


def judged_runs(project, lane, entries, marks):
    """What doctor reads of lane's runs in entries: {"runs": each retained passing run, marked "stale" when before the
    lane's stale mark, "timeoutCalibrationExcluded" when left out of timeout advice and "countedForTimeout" when among
    the newest RECENT eligible ones, "samples" (those eligible), "judged" (FEWEST of them), and "longestSeconds"
    once judged}."""
    since, excluded = stale_since(marks, lane), timeout_exclusions(project, lane, entries)
    runs = []
    for entry in recorded_runs(project, lane, entries):
        reason = timeout_exclusion(entry, excluded)
        runs.append({**entry, **({"stale": True} if since is not None and entry["time"] <= since else {}),
                     **({"timeoutCalibrationExcluded": reason} if reason else {})})
    eligible = [run for run in runs if "stale" not in run and "timeoutCalibrationExcluded" not in run][-RECENT:]
    for run in eligible: run["countedForTimeout"] = True
    found = {"runs": runs, "samples": len(eligible), "judged": len(eligible) >= FEWEST}
    if found["judged"]: found["longestSeconds"] = max(run["seconds"] for run in eligible)
    return found


def show_runs_everywhere(project, lane, macs, as_json):
    """`qk timing runs LANE --all-macs` (or --host): each Mac's retained passing runs as doctor reads them."""
    report = []
    for mac in macs:
        found = judged_runs(project, lane, mac["entries"], mac["marks"]) if mac["entries"] is not None else {}
        report.append({"mac": mac["mac"], "local": mac["local"], **({"problem": mac["problem"]} if mac["problem"] else {}),
                       **found})
    if as_json:
        print(json.dumps({"schemaVersion": 1, "project": project, "lane": lane, "macs": report}, indent=2))
        return 0
    for mac in report:
        print(f"{project} {lane} on {mac['mac']}{' (this Mac)' if mac['local'] else ''}:")
        if "problem" in mac:
            print(f"  not read: {mac['problem']}")
            continue
        for run in mac["runs"]:
            when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(run["time"]))
            notes = [("before its stale mark" if "stale" in run else None),
                     (f"excluded from timeout advice: {run['timeoutCalibrationExcluded']}"
                      if "timeoutCalibrationExcluded" in run else None),
                     (None if "countedForTimeout" in run or "stale" in run or "timeoutCalibrationExcluded" in run
                      else f"older than doctor's newest {RECENT}")]
            notes = [note for note in notes if note]
            commit = f" at {run['commit']}" if run.get("commit") else ""
            print(f"  {run['time']} ({when}): {run['seconds']:g}s{commit}" + (f" ({'; '.join(notes)})" if notes else ""))
        if not mac["runs"]: print("  no retained passing runs")
        print("  doctor judges " + (f"its longest, {mac['longestSeconds']:g}s ({words(mac['longestSeconds'])}), over "
                                    f"{mac['samples']} passing runs" if mac["judged"] else
                                    f"nothing here yet: {mac['samples']} eligible passing runs, fewer than {FEWEST}"))
    return 0


def show_everywhere(project, config, macs, as_json):
    """`qk timing show --all-macs` (or --host): each lane's baseline on each Mac, with the longest run doctor judges."""
    rows = []
    for name in lanes_of(config):
        per_mac = []
        for mac in macs:
            if mac["entries"] is None:
                per_mac.append({"mac": mac["mac"], "problem": mac["problem"]})
                continue
            judged = judged_runs(project, name, mac["entries"], mac["marks"])
            per_mac.append({"mac": mac["mac"], "baseline": baseline(project, name, mac["entries"],
                                                                    carried_marks=mac["marks"]),
                            "samples": judged["samples"], "longestSeconds": judged.get("longestSeconds"),
                            "staleSince": stale_since(mac["marks"], name)})
        rows.append({"lane": name, "macs": per_mac})
    if as_json:
        print(json.dumps({"schemaVersion": 1, "project": project, "lanes": rows}, indent=2))
        return 0
    for row in rows:
        print(f"{row['lane']}:")
        for mac in row["macs"]:
            if "problem" in mac:
                print(f"  {mac['mac']}: not read: {mac['problem']}")
                continue
            found = mac["baseline"]
            said = (f"usually {range_words(found['median'], found['p90'])} over {found['samples']} passing runs"
                    if found else f"no baseline yet (fewer than {FEWEST} passing runs)")
            if mac["longestSeconds"] is not None: said += f"; longest eligible run {words(mac['longestSeconds'])}"
            print(f"  {mac['mac']}: {said}")
    return 0


def main(root, argv):
    """`qk timing show|runs|exclude|stale`."""
    from . import config as configuration, git_state
    parser = argparse.ArgumentParser(prog="qk timing", description="Each lane's timing baseline on this Mac, and "
                                     "its retained passing runs and their exclusions from timeout advice")
    actions = parser.add_subparsers(dest="action", required=True)
    shown = actions.add_parser("show", help="each lane's baseline, fail threshold and stale mark")
    shown.add_argument("--json", action="store_true")
    runs = actions.add_parser("runs", help="list a lane's retained passing runs on this Mac")
    runs.add_argument("lane")
    runs.add_argument("--json", action="store_true")
    for each in (shown, runs):
        where = each.add_mutually_exclusive_group()
        where.add_argument("--all-macs", action="store_true", help="this Mac and every Mac of the farm, each as "
                           "doctor reads it; a Mac that cannot be reached is named, with why")
        where.add_argument("--host", metavar="NAME", help="one Mac, this one or a farm Mac, by name")
    exclude = actions.add_parser("exclude", help="leave one passing run out of timeout advice")
    exclude.add_argument("lane")
    exclude.add_argument("--at", required=True, type=float, metavar="EPOCH_SECONDS",
                         help="the exact time of the passing run shown by qk timing runs")
    exclude.add_argument("--reason", required=True, help="what deliberately delayed this run")
    stale = actions.add_parser("stale", help="mark lanes' timing history stale as of now")
    stale.add_argument("lanes", nargs="*", metavar="LANE")
    stale.add_argument("--all", action="store_true", help="every lane's")
    stale.add_argument("--reason", required=True, help="what changed the lanes' work on purpose")
    args = parser.parse_args(argv)
    config = configuration.load(root)
    project = git_state.project_name(root, config)
    macs = None
    if args.action in ("show", "runs") and (args.all_macs or args.host):
        try: macs = farm_macs(project, args.host)
        except ValueError as error: parser.error(str(error))
    if args.action == "show":
        return show(project, config, args.json) if macs is None else show_everywhere(project, config, macs, args.json)
    if args.action in ("runs", "exclude"):
        if args.lane not in lanes_of(config): parser.error(f"no such single lane: {args.lane}")
        entries = read()
        if args.action == "runs" and macs is not None: return show_runs_everywhere(project, args.lane, macs, args.json)
        if args.action == "runs": return show_runs(project, args.lane, entries, args.json)
        if not number(args.at) or args.at <= 0: parser.error("--at must be a positive epoch time in seconds")
        reason = args.reason.strip()
        if not reason: parser.error("--reason must say what deliberately delayed the run")
        matches = [entry for entry in recorded_runs(project, args.lane, entries) if entry["time"] == args.at]
        if len(matches) != 1:
            parser.error(f"{args.lane} at {args.at} matches {len(matches)} retained runs on this Mac; "
                         f"see qk timing runs {args.lane}")
        run = matches[0]
        earlier = timeout_exclusion(run, timeout_exclusions(project, args.lane, entries))
        if earlier:
            print(f"{args.lane} at {args.at} is already excluded from timeout advice: {earlier}")
            return 0
        if not append({"event": "timeout-exclusion", "time": round(time.time(), 3), "project": project,
                       "lane": args.lane, "runTime": run["time"], "seconds": run["seconds"],
                       "commit": run.get("commit"), "reason": reason}):
            return 1
        print(f"excluded {args.lane} at {args.at} from timeout advice on this Mac: {reason}")
        return 0
    if bool(args.lanes) == args.all: parser.error("name the lanes, or give --all")
    unknown = [lane for lane in args.lanes if lane not in config.get("lanes", {})]
    if unknown: parser.error(f"no such lane: {', '.join(unknown)}")
    if not args.reason.strip(): parser.error("--reason must say what changed")
    lanes = [EVERY_LANE] if args.all else args.lanes
    if not mark_stale(project, lanes, args.reason.strip()): return 1
    print(f"marked {'every lane' if args.all else ', '.join(args.lanes)} of {project} stale on this Mac: their "
          f"baselines and fail thresholds start again from their next {FEWEST} passing runs, and the gate's budget "
          f"median leaves out gate runs that settled before now; runs sent to another Mac carry the mark")
    return 0
