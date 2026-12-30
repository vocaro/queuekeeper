"""What the admission log and the Macs' capacity readings say, as `qk admissions log` and `qk admissions usage` print it.

Every function here is a calculation: it takes log entries (resources.read_entry), the period's boundaries and
capacity readings, and returns values or lines. Reading the logs, asking the Macs, the present time and printing are
the caller's (resources.report, resources.usage, resources.usage_main). Admission does not import this module, and
this module takes no lock, starts no process and reaches no other Mac (tests/architecture/test_admission_reporting.py).

A capacity reading is offload_host.capacity()'s dictionary, or a string saying why the Mac could not be read.
What a reading means is placement's to decide, so the caller passes its decisions as CapacityRules.
"""
from collections import Counter, namedtuple
from datetime import timedelta
import re

from . import backfill, slot_sources


# spare(reading, mac, whole_host=False) and settings_reading(reading) are remote's, kinds is offload_host.KINDS,
# pressure names the memory pressure levels (resources.PRESSURE), and most_headroom is placement.MOST_HEADROOM.
CapacityRules = namedtuple("CapacityRules", "spare settings_reading kinds pressure most_headroom")


def duration(seconds):
    seconds = round(seconds)
    if seconds < 60: return f"{seconds}s"
    if seconds < 3600: return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


# Why a one-slot request was refused backfill beside a waiting whole-host lane (Admission._backfill_refusal), as the
# journal's `wait.backfillRefusals` names it and `qk admissions log --wait-breakdown` says it.
BACKFILL_REFUSAL_WORDS = {
    "noTimingLane": "not a `qk run` lane with timing history",
    "tooLittleHistory": "too few passing runs of its lane to know its usual time",
    "holderEndUnknown": "a running job whose end cannot be estimated",
    "holderNoTimingLane": "a running job with no timing lane",
    "holderTooLittleHistory": "a running lane with too few passing runs",
    "holderPastEstimate": "a running lane past its usual time",
    "runsPastFree": "its usual time plus the margin runs past when the kept slots free",
}
BLOCKER_WORDS = {
    "ordinaryAhead": "one-slot work queued ahead",
    "wholeHostAhead": "whole-host work queued ahead",
    "wholeHostHolding": "whole-host work holding the Mac",
    "exclusiveAhead": "exclusive work queued ahead",
    "exclusiveHolding": "exclusive work holding the Mac",
    "guaranteedSlotsCpuUnder": "guaranteed slots busy (CPU under limit)",
    "guaranteedSlotsCpuAtLimit": "guaranteed slots busy (CPU at or over limit)",
    "guaranteedSlotsCpuUnknown": "guaranteed slots busy (CPU unread)",
    "extraSlots": "slots beyond the guaranteed ones busy",
    "environmentRecord": "slots or the model counted for a VM setup or guest record",
}
LEGACY_BLOCKERS = {"slots": "slots (detail unrecorded)",
                   "wholeHost": "whole-host work (queued or running)",
                   "exclusive": "exclusive work (queued or running)"}


def wait_scope(entry):
    """The scope a request's log establishes, including withdrawals written before scope was recorded."""
    if entry["kind"] == "exclusive": return "exclusive"
    if entry.get("wholeHost") is True: return "whole-host"
    if type(entry.get("width")) is int and entry["width"] > 1: return "wide"
    if entry["event"] == "admitted" or entry.get("wholeHost") is False: return "one-slot"
    return "scope unrecorded"


# What a summary calls each source of a request for the whole Mac (slot_sources).
SOURCE_WORDS = {slot_sources.EXCLUSIVE_OPTION: "`--exclusive`", slot_sources.EXCLUSIVE_LANE: "exclusive lane",
                slot_sources.WHOLE_HOST_OPTION: "`--whole-host`", slot_sources.WHOLE_HOST_LANE: "whole-host lane",
                slot_sources.LANE_WIDTH: "lane width at the slot limit",
                slot_sources.ENVIRONMENT_WIDTH: "VM width at the slot limit", slot_sources.VM_SETUP: "VM setup"}


def slot_source(entry):
    """What the summary calls the source of a request for the whole Mac, unrecorded when its line names none this
    version knows, or None for a request that takes less."""
    if wait_scope(entry) not in ("exclusive", "whole-host"): return None
    source = entry.get("slotSource")
    return SOURCE_WORDS.get(source, "unrecorded") if isinstance(source, str) else "unrecorded"


# A wait that places a request on other Macs is logged in slices: the request waits here for up to about 30 seconds,
# is offered to the other Macs, and waits again as a new request (#232). Slices of one process's wait for one label
# begin within this many seconds of the end of the one before.
SLICE_GAP = 60


def join_slices(entries):
    """The entries with each wait's timed-out slices joined into the request that ended it.

    Slices of one gate share its place identity. Without it, join slices a process logged for one label and scope
    within SLICE_GAP seconds of one another. The last slice carries the waits and refusals of all of them, so a gate
    that waited 12 minutes in 24 slices is one request that waited 12 minutes, not 24 requests that waited 30 seconds.
    Blocker counts are joined only when every slice has them.
    """
    def merged(earlier, last):
        entry = dict(last)
        entry["waited"] = earlier["waited"] + last["waited"]
        entry["slices"] = earlier.get("slices", 1) + 1
        before, after = earlier.get("wait"), last.get("wait")
        if before and after:
            both = {**after, "refusals": dict(before["refusals"]), "first": before["first"]}
            for kind, count in after["refusals"].items(): both["refusals"][kind] = both["refusals"].get(kind, 0) + count
            blockers = (before.get("blockers"), after.get("blockers"))
            if all(isinstance(each, dict) and each for each in blockers):
                both["blockers"] = dict(blockers[0])
                for kind, count in blockers[1].items(): both["blockers"][kind] = both["blockers"].get(kind, 0) + count
            else:
                both.pop("blockers", None)
            causes = [each["backfillRefusals"] for each in (before, after) if isinstance(each.get("backfillRefusals"), dict)]
            if causes:
                both["backfillRefusals"] = {}
                for each in causes:
                    for cause, count in each.items(): both["backfillRefusals"][cause] = both["backfillRefusals"].get(cause, 0) + count
            else:
                both.pop("backfillRefusals", None)
            for field in ("load", "busy"):
                peaks = [each[field]["max"] for each in (before, after)
                         if isinstance(each.get(field), dict) and each[field].get("max") is not None]
                if peaks and isinstance(after.get(field), dict): both[field] = {**after[field], "max": max(peaks)}
            entry["wait"] = both
        elif before:
            entry["wait"] = before
        return entry

    pending, out = {}, []
    for entry in sorted(entries, key=lambda each: each["time"]):
        if entry["event"] not in ("admitted", "withdrawn"):
            out.append(entry)
            continue
        entry = backfill.attributed(entry)
        gate = backfill.gate_id(entry)
        key = (gate or entry.get("pid"), entry["label"], wait_scope(entry))
        earlier = pending.pop(key, None)
        if earlier:
            began = entry["time"].timestamp() - entry["waited"]
            if not gate and began - earlier["time"].timestamp() > SLICE_GAP: out.append(earlier)
            else: entry = merged(earlier, entry)
        if entry["event"] == "withdrawn" and entry.get("outcome") == "timed-out": pending[key] = entry
        else: out.append(entry)
    return out + list(pending.values())


def summarize(entries, since=None, until=None, *, percentile, wait_breakdown=False, peers=()):
    """Lines that summarize the requests made in the period, for each kind and each label within it.

    A request counts in the period when its admitted or withdrawn line falls in it; its end may come
    later. One admitted before the log's first line, whose end alone the log keeps, counts in none.

    A request that waited counts behind each kind that refused it, and its wait is divided among those
    kinds in proportion to their refusals (#49). Where the log also has requests that say what they saw,
    those an older toolkit logged count as unrecorded, and so do the sources of requests for the whole Mac (slot_source).
    Requests for the Mac's foreground are counted apart from both. With wait_breakdown, group by slot scope rather than by
    kind or label, except for each whole-host label within its scope, join a wait's slices (join_slices), and show
    admitted wait percentiles and the coverage of the more specific blocker counts. percentile(values, share) is
    the nearest-rank one those waits are read by; peers are other Macs' lines that end this Mac's gates.
    """
    requests = {}
    for entry in join_slices(entries) if wait_breakdown else entries:
        requests.setdefault(entry["identity"], {})[entry["event"]] = entry
    groups = {}

    def saw(group, first):
        """Add what a request saw to its group: the kinds that refused it, with its wait, and its loads."""
        if "holders" not in first:
            group["behind"]["unrecorded"] += 1
            group["queued"]["unrecorded"] += first["waited"]
            return
        group["recorded"] += 1
        if first.get("load") is not None: group["loads"].append(first["load"])
        if isinstance(first.get("busy"), (int, float)): group["busies"].append(first["busy"])
        wait = first.get("wait")
        if wait is None: return
        refusals = wait["refusals"]
        blockers = wait.get("blockers")
        if (wait_breakdown and isinstance(blockers, dict) and blockers
                and all(type(count) is int and count > 0 for count in blockers.values())
                and sum(blockers.values()) == sum(refusals.values())):
            counted, words = blockers, BLOCKER_WORDS
            group["blockerCoverage"]["detailed"] += 1
        else:
            counted, words = refusals, LEGACY_BLOCKERS if wait_breakdown else {}
            if wait_breakdown: group["blockerCoverage"]["legacy"] += 1
        total = sum(counted.values())
        for kind, count in counted.items():
            name = words.get(kind, kind)
            group["behind"][name] += 1
            group["queued"][name] += first["waited"] * count / total
        causes = wait.get("backfillRefusals")
        if wait_breakdown and isinstance(causes, dict):
            counted_causes = {cause: count for cause, count in causes.items()
                              if cause in BACKFILL_REFUSAL_WORDS and type(count) is int and count > 0}
            if counted_causes and sum(refusals.values()):
                share = first["waited"] / sum(refusals.values())
                for cause, count in counted_causes.items():
                    group["backfillRefused"][cause] += 1
                    group["backfillWaited"][cause] += share * count
        if wait["load"]["max"] is not None: group["peaks"].append(wait["load"]["max"])
        busy = (wait.get("busy") or {}).get("max")
        if isinstance(busy, (int, float)): group["busyPeaks"].append(busy)

    for lines in requests.values():
        first, end = lines.get("admitted") or lines.get("withdrawn"), lines.get("ended")
        if first is None or (since and first["time"] < since) or (until and first["time"] >= until):
            continue
        scope = wait_scope(first)
        keys = ([(scope, None)] + ([(scope, first["label"])] if scope == "whole-host" else []) if wait_breakdown
                else [(first["kind"], None), (first["kind"], first["label"])])
        for key in keys:
            group = groups.setdefault(key, {"admitted": 0, "withdrawn": Counter(), "ends": Counter(),
                                            "waited": [], "admittedWaits": [], "held": [], "recorded": 0,
                                            "behind": Counter(), "blockerCoverage": Counter(),
                                            "queued": Counter(), "loads": [], "peaks": [], "busies": [],
                                            "busyPeaks": [], "backfills": 0, "backfillRefused": Counter(),
                                            "backfillWaited": Counter(), "overruns": [], "unmeasured": 0,
                                            "sources": Counter(), "foreground": 0})
            if source := slot_source(first): group["sources"][source] += 1
            if first.get("foreground") is True: group["foreground"] += 1
            group["waited"].append(first["waited"])
            saw(group, first)
            if first["event"] == "withdrawn":
                group["withdrawn"][first["outcome"]] += 1
                continue
            group["admitted"] += 1
            if wait_breakdown: group["admittedWaits"].append(first["waited"])
            if isinstance(first.get("backfill"), dict):
                # Backfill beside a waiting whole-host lane, and by how much it outran its usual time (#533).
                group["backfills"] += 1
                ended_as = (end or {}).get("backfill")
                overrun = ended_as.get("overrunSeconds") if isinstance(ended_as, dict) else None
                if type(overrun) not in (int, float): group["unmeasured"] += 1
                elif overrun > 0: group["overruns"].append(overrun)
            # An admission with no end logged is still held, or its process was killed and its entry
            # either awaits recovery or was recovered or reclaimed since (vocaro/queuekeeper#23).
            group["ends"][end["outcome"] if end else "recovered" if "recovered" in lines
                          else "reclaimed" if "reclaimed" in lines else "unlogged"] += 1
            if end: group["held"].append(end["held"])

    def counts(counter):
        return ", ".join(f"{name} {number}" for name, number in counter.most_common())

    def describe(group):
        withdrawn, waited, held = sum(group["withdrawn"].values()), group["waited"], group["held"]
        text = f"{group['admitted']} admitted"
        if withdrawn: text += f", {withdrawn} withdrawn ({counts(group['withdrawn'])})"
        if set(group["sources"]) - {"unrecorded"}: text += f"; whole Mac asked for by {counts(group['sources'])}"
        if group["foreground"]: text += f"; {group['foreground']} asked for the foreground"
        text += f"; waited mean {duration(sum(waited) / len(waited))}, max {duration(max(waited))}"
        behind, loads, peaks = group["behind"], group["loads"], group["peaks"]
        if group["recorded"] and behind:
            # The kind that refused the most requests first, and the requests an older toolkit logged last.
            kinds = sorted(behind, key=lambda kind: (kind == "unrecorded", -behind[kind], kind))
            text += "; waited behind " + ", ".join(f"{kind} {behind[kind]} ({duration(group['queued'][kind])})" for kind in kinds)
        if loads:
            text += f"; load when asked mean {sum(loads) / len(loads):.1f}, max {max(loads):.1f}"
            if peaks: text += f", while waiting max {max(peaks):.1f}"
        busies, busy_peaks = group["busies"], group["busyPeaks"]
        if busies:
            text += f"; CPU busy when asked mean {sum(busies) / len(busies):.0f}%, max {max(busies):.0f}%"
            if busy_peaks: text += f", while waiting max {max(busy_peaks):.0f}%"
        if held: text += f"; held mean {duration(sum(held) / len(held))}, max {duration(max(held))}, total {duration(sum(held))}"
        if group["ends"]: text += f"; ends {counts(group['ends'])}"
        if backfills := group["backfills"]:
            overruns = group["overruns"]
            text += f"; backfilled beside a waiting whole-host lane {backfills}"
            text += (f", {len(overruns)} overran their usual time by {duration(sum(overruns))} in all, max "
                     f"{duration(max(overruns))}" if overruns else
                     ", no known overrun" if group["unmeasured"] else ", none overran its usual time")
            if group["unmeasured"]: text += f", overrun unknown for {group['unmeasured']}"
            if wait_breakdown:
                seconds, unknown = backfill.blocking(entries, peers, since, until)
                text += (f"; gates blocked by backfill alone {len(seconds)} ({duration(sum(seconds))} in all, "
                         f"max {duration(max(seconds, default=0))} per gate), unknown {unknown}")
        if refused := group["backfillRefused"]:
            text += "; refused backfill by " + ", ".join(
                f"{BACKFILL_REFUSAL_WORDS[cause]} {refused[cause]} ({duration(group['backfillWaited'][cause])})"
                for cause in sorted(refused, key=lambda cause: (-refused[cause], cause)))
        if admitted_waits := group["admittedWaits"]:
            median = duration(percentile(admitted_waits, 50))
            p95 = duration(percentile(admitted_waits, 95))
            text += f"; admitted waits p50 {median}, p95 {p95}, max {duration(max(admitted_waits))}"
        if coverage := group["blockerCoverage"]:
            text += f"; detailed blockers for {coverage['detailed']} of {sum(coverage.values())} requests with refusals"
        return text

    order = {"exclusive": 0, "model": 1, "heavy": 2}
    if wait_breakdown: order = {"whole-host": 0, "wide": 1, "one-slot": 2, "exclusive": 3}
    summary = []
    for kind in sorted({kind for kind, _label in groups}, key=lambda kind: (order.get(kind, 3), kind)):
        summary.append(f"{kind}: {describe(groups[kind, None])}")
        labels = sorted((label for each, label in groups if each == kind and label is not None),
                        key=lambda label: (-len(groups[kind, label]["waited"]), label))
        summary += [f"  {label}: {describe(groups[kind, label])}" for label in labels]
    return summary


def shown(moment):
    """A moment as a report names it, in this Mac's time zone."""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M %Z")


def log_lines(entries, source, since=None):
    """What a report says of the log it read, source, before its requests."""
    if not entries: return [f"No admissions are logged in {source}."]
    oldest = min(entry["time"] for entry in entries)
    lines = [f"Admission log {source}, from {shown(oldest)} to {shown(max(entry['time'] for entry in entries))}."]
    if since and since < oldest:
        lines.append(f"The period begins before the log does: requests made before {shown(oldest)} are no longer in it.")
    return lines


def request_lines(entries, summary, since=None, until=None, *, wait_breakdown=False):
    """A report's requests made in the period: what they are, the notes a wait breakdown needs, and summary
    (summarize)."""
    period = " ".join(([f"from {shown(since)}"] if since else []) + ([f"until {shown(until)}"] if until else []))
    lines = [f"Requests made {period or 'at any time the log covers'}:" if summary else
             f"No requests were made {period or 'at any time the log covers'}."]
    if summary and wait_breakdown:
        lines.append("Wait time by blocker is estimated from the share of refused attempts. A wait that was offered to "
                     "other Macs between slices of about 30 s counts as one request.")
        if any(entry.get("backfill") and entry["event"] == "admitted" for entry in entries):
            lines.append("Backfill blocking measures time holding the last busy slots. Other admission checks and "
                         "polling can also affect when a gate starts.")
    return lines + summary


# An admission with no end logged that began longer than this before the window's end is taken as one whose process
# died unrecorded, and counts as running no longer: lanes' time limits are 2 h by default (processes.DEFAULT_LIMIT).
UNENDED_SECONDS = 12 * 3600
# Why work that queuekeeper never offered to another Mac runs here, as cli's placement reasons say it, by the category
# usage counts it under. Until the owner's decision of 2026-11-07, qk admit without --verify ran here, and log lines
# from then still say so; it goes to another Mac first now, unless one of cli.here_because's reasons keeps it here.
NOT_OFFERED = [("qk admit runs here without --verify", "qk admit without --verify"),
               ("qk admit --here", "qk admit --here"),
               ("a part of the self lane ", "a self lane's part"),
               ("foreground work runs on the Mac", "foreground work"),
               ("--here", "qk run --here"), ("--serial", "qk run --serial"),
               ("the lane says: ", "a lane that stays on this Mac"), ("its lane ", "a lane that stays on this Mac"),
               ("nested in the admission it inherits", "nested in an admission it inherits")]
# Older admissions marked local path exclusions as offered. Recognize the exact diagnostics written by
# remote.first_command and remote.local_paths, retaining the original reason for each admission.
LEGACY_LOCAL_PATH_REASONS = (
    ("it names /", ", a path outside the checkout, which another Mac does not have"),
    ("it names ~", ", under this Mac's home, which another Mac's checkout does not hold"),
    ("it names this checkout's path ", ", which another Mac's checkout is not"),
)
# A lane run's label, a project's name and its lane (cli.lane_label): two words with neither a path nor an option.
LANE_LABEL = re.compile(r"[A-Za-z0-9_.-]+ [A-Za-z0-9_.-]+")
# The labels usage names under each kind of unrecorded admission, those that held the longest.
LABELS_SHOWN = 3


def spans(entries, since, until):
    """The admissions of entries that overlap [since, until), each as (start, end, whole host) clipped to it, and how
    many admissions with no end logged are taken as ended. An admission is held from its admitted line to its ended or,
    without one, its recovered or reclaimed line; one admitted before the log's first line begins its held seconds
    before its end."""
    lines = {}
    for entry in entries:
        lines.setdefault(entry["identity"], {})[entry["event"]] = entry
    found, dead = [], 0
    for each in lines.values():
        admitted, end = each.get("admitted"), each.get("ended") or each.get("recovered") or each.get("reclaimed")
        if admitted is not None: start = admitted["time"]
        elif each.get("ended") is not None: start = end["time"] - timedelta(seconds=end["held"])
        else: continue
        if end is None and (until - start).total_seconds() > UNENDED_SECONDS:
            dead += 1
            continue
        low, high = max(start, since), min(end["time"] if end else until, until)
        if high > low: found.append((low, high, bool((admitted or {}).get("wholeHost"))))
    return found, dead


def occupancy(entries, since, until):
    """The seconds of [since, until) that a Mac spent at each count of admitted heavy jobs, the seconds a whole-host
    lane held it, and how many admissions with no end logged spans took as ended."""
    held, dead = spans(entries, since, until)
    changes = sorted([(start, 1, whole) for start, _end, whole in held] + [(end, -1, whole) for _start, end, whole in held],
                     key=lambda change: (change[0], change[1]))
    seconds, count, wholes, whole_seconds, moment = Counter(), 0, 0, 0.0, since
    for at, step, whole in changes:
        seconds[count] += (at - moment).total_seconds()
        if wholes: whole_seconds += (at - moment).total_seconds()
        count, wholes, moment = count + step, wholes + (step if whole else 0), at
    seconds[count] += (until - moment).total_seconds()
    if wholes: whole_seconds += (until - moment).total_seconds()
    return {count: value for count, value in seconds.items() if value > 0}, whole_seconds, dead


def placed(entry, most_headroom):
    """Where an admitted line's work stands with another Mac, as (group, reason): never offered to it, chosen for this
    Mac, whose reason says most_headroom (placement.MOST_HEADROOM) since it had the most headroom of the Macs with
    room (vocaro/queuekeeper#211), offered and declined by it, sent from another Mac, or unrecorded, for a line that
    names no placement, which an older toolkit and admission's other callers write. A chosen or declined reason's
    numbers read as N, so that like reasons count together."""
    placement = entry.get("placement")
    if not isinstance(placement, dict):
        return "unrecorded", "a lane" if LANE_LABEL.fullmatch(entry["label"]) else "a command"
    if placement.get("dispatchedFrom"): return "sent", f"sent by {placement['dispatchedFrom']}"
    because = str(placement.get("because") or "no reason given")
    if placement.get("offered") and not any(
            because.startswith(prefix) and because.endswith(suffix) for prefix, suffix in LEGACY_LOCAL_PATH_REASONS):
        return ("chosen" if f"this Mac {most_headroom}" in because else "declined"), re.sub(r"\d+(?:\.\d+)?", "N", because)
    return "never", next((name for prefix, name in NOT_OFFERED if because.startswith(prefix)), because)


def shares(seconds, total):
    return ", ".join(f"{count} {100 * value / total:.0f}%" for count, value in sorted(seconds.items()))


def window_lines(mac, entries, since, until):
    """What one Mac's admission log says of [since, until): its share of time at each count of admitted heavy jobs."""
    total = (until - since).total_seconds()
    seconds, whole, dead = occupancy(entries, since, until)
    mean = sum(count * value for count, value in seconds.items()) / total if total else 0
    begun = sum(1 for entry in entries if entry["event"] == "admitted" and since <= entry["time"] < until)
    text = (f"  {mac}: {begun} admitted; time at N heavy jobs: {shares(seconds, total)}; mean {mean:.1f}; "
            f"a whole-host lane held it {100 * whole / total:.0f}%")
    if dead: text += f"; {dead} admission(s) with no end logged, begun over {UNENDED_SECONDS // 3600} h before, not counted"
    return [text]


def placement_lines(entries, since, until, *, now, most_headroom):
    """This Mac's admissions made in [since, until) by where they stand with another Mac (placed), each with the
    admissions and the time they held, ended or not: one not ended is held until now or until, whichever comes
    first. most_headroom is placed's."""
    lines = {}
    for entry in entries:
        lines.setdefault(entry["identity"], {})[entry["event"]] = entry
    groups = {}
    for each in lines.values():
        admitted = each.get("admitted")
        if admitted is None or not since <= admitted["time"] < until: continue
        end = each.get("ended") or each.get("recovered") or each.get("reclaimed")
        held = ((end["time"] if end else min(until, now)) - admitted["time"]).total_seconds()
        group, reason = placed(admitted, most_headroom)
        counted = groups.setdefault(group, {}).setdefault(reason, [0, 0.0, Counter()])
        counted[0] += 1
        counted[1] += max(held, 0)
        # An unrecorded line says only its label, so the labels that held the longest stand in for the reason.
        counted[2][admitted["label"]] += max(held, 0)
    heads = {"never": "never offered to another Mac",
             "chosen": "placed here, the Mac with the most headroom of those with room",
             "declined": "offered to another Mac and declined",
             "sent": "sent here by another Mac", "unrecorded": "placement unrecorded (an older toolkit's line, or a "
             "caller's own admission, such as qk admit's before it logged placement)"}
    out = []
    for group in ["never", "chosen", "declined", "sent", "unrecorded"]:
        if group not in groups: continue
        reasons = groups[group]
        out.append(f"  {heads[group]}: {sum(each[0] for each in reasons.values())}, held "
                   f"{duration(sum(each[1] for each in reasons.values()))}")
        for reason, (count, held, labels) in sorted(reasons.items(), key=lambda item: (-item[1][1], item[0])):
            out.append(f"    {reason}: {count}, held {duration(held)}")
            if group == "unrecorded":
                out += [f"      {label[:80]}: held {duration(seconds)}" for label, seconds in labels.most_common(LABELS_SHOWN)]
    if not out: out.append("  none")
    out.append("  Light lanes take no admission and are not logged: each runs where it starts, never offered.")
    return out


def capacity_lines(readings, rules):
    """Each Mac's capacity side by side, readings being (column name, the name remote.spare's verdict gives the Mac,
    reading or why it is unavailable), with remote.spare's verdict for an ordinary heavy lane and for a whole-host
    lane on each, as rules (CapacityRules) give it."""
    def cells(name, short, reading):
        if isinstance(reading, str) or "error" in reading:
            why = reading if isinstance(reading, str) else reading["error"]
            return {"": name, "slots busy": f"unavailable: {why}"}
        busy = sorted(reading.get("busy") or [])
        cpu = reading.get("cpuBusy")
        memory = reading.get("memory")
        return {"": name,
                "slots busy": f"{len(busy)} of {reading['slots']} guaranteed, {reading['slotsMax']} at most"
                              + (f" (slots {', '.join(map(str, busy))})" if busy else ""),
                "CPU busy": (f"{cpu:.0f}%" if isinstance(cpu, (int, float)) else "unavailable")
                            + f" (limit {reading['busyLimit']:g}%)",
                "memory": rules.pressure.get(memory, "unread" if memory is None else f"level {memory}"),
                "whole-host": ", ".join(reading.get("wholeHost") or []) or "none",
                "exclusive": ", ".join(reading.get("exclusive") or []) or "none",
                "queued ahead": reading.get("kept") or reading.get("queuedExclusive") or "none",
                "heavy lane": rules.spare(reading, short) or "spare capacity",
                "whole-host lane": rules.spare(reading, short, whole_host=True) or "spare capacity",
                **settings_cells(reading, rules)}
    columns = [cells(name, short, reading) for name, short, reading in readings]
    rows = list(dict.fromkeys(key for column in columns for key in column))
    width = max(len(row) for row in rows)
    return [f"  {row:<{width}}  " + " | ".join(column.get(row, "-") for column in columns) for row in rows]


def settings_cells(reading, rules):
    """What a Mac's capacity reading says of its own settings, as rows of capacity_lines: the kinds of work it takes
    and declines, which of them its file sets, its labels, and the file with any key of it this toolkit passes over
    (offload_host.mac_settings, vocaro/queuekeeper#224). A reading that carries no settings, as an older toolkit's,
    says they are unknown, never that the Mac lacks them."""
    why = rules.settings_reading(reading)
    if why is not None: return {"takes": f"unknown: {why}", "labels": "unknown"}
    takes, chosen = reading["takes"], reading.get("takesSet") or []
    taken = [words for kind, words in rules.kinds.items() if takes.get(kind, kind != "foreground")]
    refused = [words for kind, words in rules.kinds.items() if not takes.get(kind, kind != "foreground")]
    whence = f"{', '.join(chosen)} set, the rest by default" if chosen else "all by default"
    ignored = reading.get("settingsIgnored") or []
    return {"takes": f"{', '.join(taken) or 'no kind of work'}" + (f"; not {', '.join(refused)}" if refused else "")
                     + f" ({whence})",
            "labels": ", ".join(label for label in reading["labels"] if isinstance(label, str)) or "none",
            "settings": str(reading.get("settingsFile") or "unnamed")
                        + (f" (ignored: {', '.join(map(str, ignored))})" if ignored else "")}


def foreground_line(readings, rules):
    """Where foreground lanes go, by the readings capacity_lines prints, as `qk farm foreground` says after it marks a
    Mac: each of the farm's Macs whose settings take foreground work, then this Mac when its own do. A Mac whose
    settings are unknown is named as unknown (vocaro/queuekeeper#224)."""
    taken, unknown = [], []
    for _name, short, reading in [*readings[1:], readings[0]]:
        if rules.settings_reading(reading) is not None: unknown.append(short)
        elif reading["takes"].get("foreground") is True: taken.append(short)
    return (f"Foreground lanes go to: {', '.join(taken) or 'no Mac'}"
            + (f"; unknown whether {' or '.join(unknown)} takes them, whose settings could not be read" if unknown else ""))


def usage_lines(here, there, since, until, *, rules, now, farm=True):
    """The usage report's lines: here, and each of there, the farm's other Macs in order (or the one of them), is
    (name, short name, capacity reading or why unavailable, admission log entries or why unavailable). Without farm,
    there says only why the farm has no other Mac to read. rules and now are capacity_lines' and placement_lines'."""
    others = there if isinstance(there, list) else [there]
    yield "Capacity now:"
    yield from capacity_lines([here[:3], *(other[:3] for other in others)], rules)
    # A farm with no other Mac has none to name, and the report says so above.
    yield foreground_line([here[:3], *(other[:3] for other in others)] if farm else [here[:3]], rules)
    yield f"Admitted heavy jobs from {shown(since)} to {shown(until)} (time at N heavy jobs at once):"
    for name, _short, _reading, entries in [here, *others]:
        if isinstance(entries, str): yield f"  {name}: log unavailable: {entries}"
        else: yield from window_lines(name, entries, since, until)
    yield "Why this Mac's admissions made in the period ran here:"
    if isinstance(here[3], str): yield f"  log unavailable: {here[3]}"
    else: yield from placement_lines(here[3], since, until, now=now, most_headroom=rules.most_headroom)
