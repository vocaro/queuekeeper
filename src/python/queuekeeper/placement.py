"""Which Macs may take a piece of work, and in what order, decided from readings already taken.

Everything here is given what it judges: each Mac's reading (offload_host.capacity, or why it could not be taken),
the farm's records and what the work needs. Nothing here surveys a Mac, reaches one, sends a tree or takes a slot;
remote does that, and Offer offers the work, retries and takes a decline. A decision is no reservation: the Mac that
is chosen admits the work, or declines it, by its own admission, which remains authoritative.

Ordinary and isolated placement differ, and are kept apart:

- Ordinary (Ranking): a Mac is judged by spare. A Mac with no room is still offered the work when none has room,
  whichever admits it first, and one that could not be read is a failure the caller reports, never ranked.
- Isolated (isolated): a Mac is judged by the registered environment first (candidate), then by spare. A Mac that is
  busy or unread is only waited for, never offered the work, and verified contracts that conflict refuse every Mac.

Both put the Macs with room in one order (most_headroom). tests/architecture/test_placement.py bounds what this
module imports.
"""
from dataclasses import dataclass, field

from .config import lane_width, needed_labels
from .farm import ACTIVE
from .offload_host import (KINDS, STRICT_MODE, environment_doctor_detail, environment_mode,
                           screen_line)
from .resources import BUSY, judged, limit_source
from .resources import limit_words as admission_limit_words
from .slot_sources import ENVIRONMENT_WIDTH, LANE_WIDTH, WHOLE_HOST_LANE, beside, words

# The status of work that no Mac takes by its own settings, as remote.MISCONFIGURED gives it.
MISCONFIGURED = 78
# What a placement's reason says of the Mac chosen among those with spare capacity (headroom_words), by which
# `qk admissions usage` knows it again (admission_reporting.placed).
MOST_HEADROOM = "has the most headroom of the Macs with spare capacity"


class Unfit(str):
    """Why a Mac does not take some work at all, by its own settings: a kind of work it declines, or a label the
    lane needs that it lacks (unfit). No wait changes it, so placement passes such a Mac over where it waits for
    one that is only busy."""


def screen_refusal(found, mac):
    """Why a Mac whose screen queuekeeper read as found (offload_host.screen) cannot take a lane that needs an unlocked
    screen, or None when its screen is unlocked. A reading that is missing or unknown refuses too: queuekeeper never
    guesses that a screen is unlocked."""
    if isinstance(found, dict) and found.get("state") == "unlocked": return None
    if not isinstance(found, dict) or found.get("state") not in ("locked", "unknown"):
        return f"the lane needs an unlocked screen, and {mac} did not report its screen"
    return f"the lane needs an unlocked screen, and {mac}'s is {found['state']} ({screen_line(found)})"


def unfit(reading, mac, whole_host=False, exclusive=False, model=False, labels=(), foreground=False, width=0,
          environment=None, guest_gui=False, parent_id=None, *, candidate=None):
    """Why mac, read as reading (offload_host.capacity), does not take the work by its own settings, as an Unfit, or
    None when it does (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): a Mac's settings say which kinds
    of work it takes, whole-host gates, exclusive work, model runs and foreground work, and which labels it has,
    and a lane says which labels it needs (offload_host.mac_settings). A reading that says neither, as an older
    toolkit's, declines nothing and has no label."""
    takes = reading.get("takes") if isinstance(reading.get("takes"), dict) else {}
    where = reading.get("settingsFile")
    whence = f", by its settings ({where})" if isinstance(where, str) and where else ", by its settings"
    wanted = (("exclusive", exclusive), ("wholeHost", whole_host and not exclusive), ("model", model),
              ("foreground", foreground and environment is None))
    for kind, asked in wanted:
        if asked and takes.get(kind) is False:
            return Unfit(f"{mac} takes no {KINDS[kind]}{whence}")
    has = [label for label in reading.get("labels") or [] if isinstance(label, str)] \
        if isinstance(reading.get("labels"), list) else []
    missing = [label for label in labels if label not in has]
    if missing:
        return Unfit(f"{mac} lacks the label{'s' if len(missing) > 1 else ''} {', '.join(missing)} that the work "
                     f"needs (its labels: {', '.join(has) or 'none'}{whence})")
    if environment is not None:
        _item, reason = candidate(reading, mac, environment, guest_gui or foreground, parent_id)
        if isinstance(reason, Unfit): return reason
    return None


def lane_needs(lanes, name):
    """What placement must know of the lane name beyond its slots, as unfit's keywords: whether it is a model run,
    the labels it and the lanes of its group need, and whether it takes a Mac's foreground."""
    lane = lanes.get(name, {})
    needs = {"model": bool(lane.get("model")), "labels": needed_labels(lanes, name),
             "foreground": bool(lane.get("foreground")), "width": lane_width(lane) or 0}
    if "isolation" in lane:
        needs.update(environment=lane["isolation"], guest_gui=any(lane.get(key) for key in
                     ("foreground", "display", "unlockedScreen", "apps", "holdReason")))
    return needs


def settings_reading(reading):
    """Why reading, a Mac's capacity reading or why it could not be taken, says nothing of what the Mac takes, or
    None when it says: a Mac that could not be read, or whose toolkit reports no settings, is unknown, never one
    that declines (vocaro/queuekeeper#224)."""
    if isinstance(reading, str): return reading
    if not isinstance(reading, dict) or "error" in reading: return str((reading or {}).get("error") or reading)
    if not isinstance(reading.get("takes"), dict) or not isinstance(reading.get("labels"), list):
        return "its toolkit does not report its settings"
    return None


def limit_from(reading, key):
    """(where the Mac whose reading this is, offload_host.capacity's or offload_host.pressure's, sets its limit key,
    that Mac's limits file), each None for an older toolkit's reading, which does not say
    (offload_host.limit_sources)."""
    sources, path = reading.get("limitsFrom"), reading.get("limitsFile")
    return (sources.get(key) if isinstance(sources, dict) else None), (path if isinstance(path, str) else None)


def limit_whence(reading, key):
    """Where the Mac whose reading this is sets its limit key, in words (resources.limit_source), or None."""
    return limit_source(*limit_from(reading, key))


def limit_words(reading, key, value, mac):
    """resources.limit_words for mac's limit key, value, from where its reading says it is set (limit_from), so
    that a line quoting it says that it is that Mac's and where to look (vocaro/queuekeeper#29)."""
    return admission_limit_words(key, value, *limit_from(reading, key), mac)


def spare(reading, mac, whole_host=False, exclusive=False, screen=False, model=False, labels=(), foreground=False,
          width=0, environment=None, guest_gui=False, parent_id=None, *, candidate=None):
    """Why mac, read as reading (offload_host.capacity), has no spare capacity now for the work, or None while
    it has. The work needs a guaranteed slot free there, every guaranteed slot for a
    whole-host lane and every slot up to the maximum for exclusive work, no whole-host lane or exclusive work
    running there, and no exclusive work queued ahead there (queuedExclusive), behind which admission holds every
    later request but one-slot work that may pass it (resources.Admission._pass, vocaro/queuekeeper#579): the
    reading does not say when that is, so such a Mac has none for one-slot work either, and the work passes only
    once it waits in that Mac's own queue. A Mac whose CPU reads at or above its own HEAVY_BUSY_LIMIT while
    admitted work runs there, read as a busy slot, has none: its limit bounds every admission but its first, as
    admission rules (resources.Admission._over_limit; the owner's decision, 2026-11-17, vocaro/queuekeeper#211).
    From 2026-11-07 until then a free guaranteed slot was spare capacity however busy the CPU. A Mac with nothing
    admitted has room for one job at any reading, and a reading with no busy share refuses nothing by it. While the
    Mac's admission keeps the guaranteed slots for a whole-host lane queued ahead (kept), a whole-host or
    exclusive lane waits its turn behind it and other work needs a slot beyond them free, as admission rules
    (historical issue 174, #186), and that slot only as admission takes one: while the CPU busy share is under
    the Mac's own HEAVY_BUSY_LIMIT, once the Mac has settled for
    HEAVY_SETTLE_SECONDS since its last admission (sinceAdmission, settle) and while its memory pressure is
    normal (memory), as resources.Admission._extra_refusal rules. The reason names the
    Mac and, for its CPU, the busy share read and the limit, and the request queued ahead; the receipt's hereBecause
    carries it. With screen, for a lane
    that needs an unlocked screen, a Mac whose screen is locked or unknown has none (screen_refusal).
    Ordinary work whose Mac has every guaranteed slot busy has room in a slot beyond them where admission would
    open one, by the same settle, CPU and memory tests. That is so on every Mac, the Mac that chooses included: no
    Mac has a test of room of its own, and none depends on how many Macs the farm has (vocaro/queuekeeper#211).
    Until then such a slot counted only on another Mac of several. A Mac that does not take the work at all, by its
    own settings, has none for it, said as an Unfit (unfit): model says the work is a model run, labels are those
    it needs, and foreground says it takes a Mac's foreground. width says the lane declares a width: it needs that many
    guaranteed slots free, and one that reaches this Mac's guaranteed slots is a whole-host lane here, as its admission
    rules (resources.Admission._widen, vocaro/queuekeeper#494). A whole-host lane needs every slot up to the maximum
    free, since it runs alone, and a whole-host lane queued ahead keeps every slot from other work, a wide one only the
    guaranteed slots (keptAll, the owner's decision, 2026-12-13, vocaro/queuekeeper#536)."""
    if reading.get("localPause") is True:
        return f"{mac} is paused by its operator"
    if reading.get("maintenance") is True:
        return f"{mac} has a pending farm restart"
    environment_refusal = None
    if environment is not None:
        item, environment_refusal = candidate(reading, mac, environment, guest_gui or foreground or screen,
                                                 parent_id)
        if isinstance(environment_refusal, Unfit): return environment_refusal
        key = f"{item['provider']}:{item['profile']}"
        costs = reading["environmentPlacement"]["profiles"][key]
        if costs["slots"] > reading["slotsMax"]:
            return Unfit(f"{mac}'s environment CPU width exceeds its maximum admission slots")
        width = max(width, costs["slots"])
        if width == 1: width = 0
        # A guest needs neither permission to use the physical desktop nor its screen state.
        screen = foreground = False
    slots_there, reaches = reading.get("slotsMax"), ""
    if width and not (whole_host or exclusive) and type(slots_there) is int and width >= slots_there:
        reaches = "; " + words({"slotSource": LANE_WIDTH, "askedWidth": width}) if environment is None else ""
        whole_host, width = True, 0
    declined = unfit(reading, mac, whole_host, exclusive, model, labels, foreground)
    if declined is not None: return declined
    if environment_refusal is not None: return environment_refusal
    if screen:
        refused = screen_refusal(reading.get("screen"), mac)
        if refused is not None: return refused
    slots, maximum, busy = reading["slots"], reading["slotsMax"], sorted(reading["busy"])
    # Each limit quoted with whose it is and where that Mac sets it; an older toolkit's reading says not where.
    said = lambda key, value: limit_words(reading, key, value, mac)
    running, holding = reading.get("wholeHost") or [], reading.get("exclusive") or []
    # Why the work named takes the whole Mac, which an older toolkit's reading does not say (vocaro/queuekeeper#735).
    sources = reading.get("sources") if isinstance(reading.get("sources"), dict) else {}
    def because(key):
        found = sources.get(key)
        return beside(found[0] if isinstance(found, list) and found else found)
    if running:
        return f"{mac} is running a whole-host lane: {running[0]}{because('wholeHost')}"
    if holding:
        return f"exclusive work holds {mac}: {holding[0]}{because('exclusive')}"
    # An older toolkit's reading has no queuedExclusive, and holds nothing back by it.
    queued = reading.get("queuedExclusive")
    if isinstance(queued, str) and queued:
        return f"exclusive work is queued ahead on {mac}: {queued}{because('queuedExclusive')}"
    if exclusive and busy:
        return (f"exclusive work needs every slot of {mac} up to {said('slotsMax', maximum)} free, and {len(busy)} "
                f"{'is' if len(busy) == 1 else 'are'} busy")
    # An older toolkit's reading has no kept, and keeps nothing by it.
    kept = reading.get("kept") if isinstance(reading.get("kept"), str) and reading.get("kept") else None
    held = None
    if kept is not None:
        # A whole-host lane keeps every slot while it waits (vocaro/queuekeeper#536). Work expected to end before
        # the lane can start may still backfill one there (#533), which only that Mac's admission can judge, from the
        # work's history there: placement counts no room for it. An older toolkit's reading has no keptAll.
        if reading.get("keptAll") is True:
            held = f"every slot of {mac} is kept for a whole-host lane queued ahead: {kept}{because('kept')}"
            return f"{held}, which the lane would wait behind" if exclusive or whole_host or width else held
        held = f"the guaranteed slots of {mac} are kept for a whole-host lane queued ahead: {kept}"
        if exclusive or whole_host or width:
            return f"{held}, which the lane would wait behind"
        if len([slot for slot in busy if slot >= slots]) >= maximum - slots:
            return f"{held}, and every slot beyond them up to {said('slotsMax', maximum)} is busy"
    taken = [slot for slot in busy if slot < slots]
    if whole_host and taken:
        return (f"a whole-host lane needs every guaranteed slot of {mac} (HEAVY_SLOTS={slots}) free, and {len(taken)} "
                f"{'is' if len(taken) == 1 else 'are'} busy{reaches}")
    # A whole-host lane runs alone: it waits for the slots beyond the guaranteed ones too (vocaro/queuekeeper#536).
    if whole_host and len(busy) > len(taken):
        beyond = len(busy) - len(taken)
        return (f"a whole-host lane runs alone and needs every slot of {mac} up to {said('slotsMax', maximum)} free, "
                f"and {beyond} beyond the guaranteed ones {'is' if beyond == 1 else 'are'} busy{reaches}")
    if width and slots - len(taken) < min(width, slots):
        return (f"a lane {width} slots wide needs {min(width, slots)} of the guaranteed slots of {mac} "
                f"(HEAVY_SLOTS={slots}) free, and {len(taken)} {'is' if len(taken) == 1 else 'are'} busy")
    beyond = len(busy) - len(taken)
    if width > slots and maximum - slots - beyond < width - slots:
        return (f"a lane {width} slots wide needs {width - slots} slots of {mac} beyond the guaranteed ones free, "
                f"and {beyond} of those up to {said('slotsMax', maximum)} {'is' if beyond == 1 else 'are'} busy")
    # Whether the work needs a slot beyond the guaranteed ones because they are all busy, which its reason then says.
    crowded = ""
    if not exclusive and not whole_host and not width and kept is None and len(taken) >= slots:
        held = f"every guaranteed slot of {mac} is busy (HEAVY_SLOTS={slots})"
        if len(busy) >= maximum: return held
        crowded = f"{held}, and "
    found, limit = reading.get("cpuBusy"), reading["busyLimit"]
    busy_share = found if isinstance(found, (int, float)) and not isinstance(found, bool) else None
    # The Mac's CPU limit bounds every admission but its first: at or over it, a Mac with admitted work running, read
    # as a busy slot, takes no more, as its admission rules (resources.Admission._over_limit, vocaro/queuekeeper#211).
    if busy and busy_share is not None and busy_share >= limit:
        whence = limit_whence(reading, "busyLimit")
        return (f"{mac} is busy (CPU {busy_share:.0f}% busy, at or above its HEAVY_BUSY_LIMIT={limit:g}%"
                f"{', ' + whence if whence else ''}) and admitted work runs there, so it takes no more")
    # Under its limit, or with nothing admitted, a guaranteed slot is admitted; memory and the settling time bound
    # only a slot beyond them.
    if held is None:
        return None
    # An older toolkit's reading has no sinceAdmission or settle, and withholds nothing by them.
    since, settle = reading.get("sinceAdmission"), reading.get("settle")
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (since, settle)) \
            and since < settle:
        return (f"{held}, and the CPU of {mac} does not yet show the job admitted {int(since)}s ago, within "
                f"HEAVY_SETTLE_SECONDS={settle:g}")
    busy = busy_share
    if busy is None:
        return f"{crowded}the CPU busy share of {mac}, which {said('busyLimit', limit)} bounds, is unavailable"
    if busy >= limit:
        whence = limit_whence(reading, "busyLimit")
        return (f"{mac} is busy (CPU {busy:.0f}% busy, at or above its HEAVY_BUSY_LIMIT={limit:g}%"
                f"{', ' + whence if whence else ''})")
    # Beyond the guaranteed slots, memory pressure that is not normal, or cannot be read, withholds the slot, judged
    # as admission judges it; an older toolkit's reading has no memory, and withholds nothing by it.
    if "memory" in reading:
        level = reading["memory"] if isinstance(reading["memory"], int) and not isinstance(reading["memory"], bool) else None
        refused = judged(busy, limit, lambda: level, said("busyLimit", limit))
        if refused is not None:
            return f"{held}, and on {mac} {refused[1]}"
    return None


def headroom(reading):
    """How far under its own CPU limit a Mac reads (offload_host.capacity): its HEAVY_BUSY_LIMIT less its CPU's busy
    share, in percent of its CPU's time, or None when the reading has no busy share. Among the Macs with spare
    capacity for work, the one with the most takes it (Offer.attempt; the owner's decision, 2026-11-17,
    vocaro/queuekeeper#211). The limit is each Mac's own, so a Mac whose owner set a lower one is the later choice at
    equal load, by its setting and by no rule that names it."""
    busy, limit = reading.get("cpuBusy"), reading.get("busyLimit")
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (busy, limit)): return None
    return round(limit - busy, 1)


def most_headroom(candidate):
    """The order of the Macs with spare capacity, each as (headroom, place in the farm's order, ...): the most headroom
    first, a Mac whose busy share is unavailable after those that gave one, and the farm's order between equals."""
    under, order = candidate[:2]
    return (under is None, -(under or 0.0), order)


def headroom_words(candidates):
    """Why the first of candidates, ordered by most_headroom and each ending in its Mac's name, was chosen over the
    rest: each Mac's headroom, for the line and the receipt that say where work runs."""
    def said(under):
        return ("its CPU unread" if under is None else f"{under:g} points under its CPU limit" if under >= 0
                else f"{-under:g} points over its CPU limit")
    (under, *_rest, name), others = candidates[0], candidates[1:]
    return (f"{name} {MOST_HEADROOM}, {said(under)}: "
            + ", ".join(f"{other} {said(less)}" for less, *_rest, other in others))


class Ranking:
    """The Macs of ordinary placement, judged one by one in the farm's order: those with room (roomy, each as
    (headroom, place in the order, SSH destination or None for this Mac, name)), those that only lack it now (full)
    and why each other Mac has none, by its reading, its settings or a failure the caller adds (said)."""

    def __init__(self):
        self.roomy, self.full, self.said = [], [], []

    def judge(self, reason, reading, order, host, name):
        """Count one of the farm's Macs by reason, spare's answer for it. A Mac whose settings decline the work
        (Unfit) is said, and is never one to offer it to or to wait for."""
        if reason is None:
            self.roomy.append((headroom(reading), order, host, name))
            return
        if not isinstance(reason, Unfit): self.full.append(host)
        self.said.append(reason)

    def here(self, reason, reading, order, name):
        """Count this Mac, which the farm does not list, and so comes after its Macs between equals. It ranks while it
        has room; what to say when it has none is the caller's."""
        if reason is None: self.roomy.append((headroom(reading), order, None, name))

    def order(self):
        """roomy, the Mac to take the work first."""
        self.roomy.sort(key=most_headroom)
        return self.roomy


def retry_choice(lane, ranking, here):
    """([each Mac a run of lane could use], why them, to follow "next on") from the judged Macs, of which one of the
    farm's at least has room or only lacks it now; here is why this Mac has none, or None while it has
    (remote.retry_macs)."""
    roomy, full, said = ranking.order(), ranking.full, ranking.said
    if len(roomy) > 1:
        return [roomy[0][2]], f"{roomy[0][3]}, where {lane} would go: {headroom_words(roomy)}"
    if roomy and roomy[0][2] is None: return [None], f"this Mac, the one with spare capacity for {lane}: {'; '.join(said)}"
    if roomy: return [roomy[0][2]], f"{roomy[0][3]}, the one with spare capacity for {lane}: {'; '.join([*said, here])}"
    return [*full, *([] if isinstance(here, Unfit) else [None])], (
        f"whichever Mac admits {lane} first, since none has spare capacity for it "
        f"({'; '.join(said)}; {here}), so each must settle")


def waiting_choice(hosts, judged_macs):
    """(the Mac that work which waits on one Mac goes to, []) or (None, why each declines it) when every Mac reached
    declines it by its settings. judged_macs gives (host, spare's answer) for each of hosts that could be reached, in
    order, and is read no further than the first Mac with room (None). Else it is the first that only lacks room, else
    the first of hosts, whose failure says why (remote.waiting_host)."""
    reached, declined = None, []
    for host, reason in judged_macs:
        if reason is None: return host, []
        if isinstance(reason, Unfit): declined.append(reason)
        else: reached = reached or host
    if reached is None and declined: return None, declined
    return reached or hosts[0], []


def takes_foreground(reading):
    """Whether a Mac's own settings, as its reading gives them, say that it takes foreground work."""
    return isinstance(reading.get("takes"), dict) and reading["takes"].get("foreground") is True


@dataclass
class EnvironmentPlacement:
    """Survey results only. The receiving Mac must recheck the selected registration before allocation."""
    ready: list
    waiting: list
    refusals: list
    observations: list = field(default_factory=list)
    # For each Mac of waiting that only its slots, CPU or memory keep the lane off, by SSH destination (None for this
    # Mac), the place the lane may hold in its queue meanwhile (environment_place).
    places: dict = field(default_factory=dict)
    # The Macs of waiting whose capacity could not be read, which may be only a slow answer.
    unread: list = field(default_factory=list)

    @property
    def status(self):
        return 0 if self.ready else BUSY if self.waiting else MISCONFIGURED

    def words(self):
        accepted = [f"{mac['name']} offers {item['profile']} (registration {item['revision']}, "
                    f"{environment_mode(item.get('contract'))} verification)"
                    for _headroom, _order, mac, item in self.ready]
        if len(self.ready) > 1:
            accepted.append(headroom_words([(room, order, mac["name"]) for room, order, mac, _ in self.ready]))
        return "; ".join([*accepted, *self.refusals]) or "no configured physical Mac is eligible"


def isolated_scope(lane, needs, hosts, here, vm_placement):
    """(the farm's SSH destinations asked, or None for all, and whether this Mac is) for an isolated lane: a lane that
    says "here" asks none, and the VM policy keeps a clean VM on this Mac ("local") or off it ("remote")."""
    if lane.get("here"): hosts = ()
    if needs["environment"]["kind"] == "clean-vm":
        if vm_placement == "local":
            hosts = ()
        elif vm_placement == "remote":
            here = False
    return hosts, here


def isolated_targets(parents, target):
    """Those of parents that target, a name or SSH destination in any case, names, or every one without a target."""
    if target is None: return parents
    return [mac for mac in parents if target.lower() in (mac["name"].lower(), (mac["ssh"] or "").lower())]


def readable(mac):
    """Whether isolated placement may read the Mac: it takes work now, and its hardware UUID is known."""
    return mac["state"] == ACTIVE and bool(mac.get("id"))


def environment_place(reading, item, lane, needs):
    """What the place of an isolated lane in a Mac's queue records of its slots, as the lane's own request there
    would (resources.Admission): the whole Mac, the width it takes, or one slot. It is judged from the Mac's reading
    and item, its registration there. None for exclusive work, which holds every later request back where it queues,
    and on a Mac about to restart (vocaro/queuekeeper#736)."""
    if lane.get("resource") == "exclusive" or reading.get("maintenance") is True or reading.get("localPause") is True: return None
    cost = reading["environmentPlacement"]["profiles"][f"{item['provider']}:{item['profile']}"]["slots"]
    width = max(needs.get("width") or 0, cost)
    if lane.get("wholeHost"): return {"slotSource": WHOLE_HOST_LANE}
    if width >= reading["slotsMax"]:
        return {"slotSource": ENVIRONMENT_WIDTH if cost > (needs.get("width") or 0) else LANE_WIDTH, "askedWidth": width}
    return {"width": width} if width > 1 else {"ordinary": True}


def isolated(lane, needs, parents, readings, *, wanted, screen=False, diagnostic=False, candidate, judge):
    """The EnvironmentPlacement of an isolated lane among parents, the physical Macs in order (isolated_scope,
    isolated_targets), from readings, keyed by SSH destination (None for this Mac): each readable Mac's capacity, or
    why it could not be read. needs is lane_needs', candidate judges a Mac's environment registrations
    (remote.environment_candidate) and judge its capacity (spare). wanted names what was asked for when no Mac
    matches."""
    if not parents: return EnvironmentPlacement([], [], [f"no configured physical Mac matches {wanted}"])
    ready, waiting, refusals, contracts, observations, places, unread = [], [], [], [], [], {}, []
    for order, mac in enumerate(parents):
        label, host = mac["name"], mac["ssh"]
        if not readable(mac):
            refusals.append(f"{label} is paused or its physical hardware UUID is unknown")
            if diagnostic: observations.append({"host": label, "state": "unavailable", "reason": refusals[-1]})
            continue
        reading = readings[host]
        if not isinstance(reading, dict) or reading.get("error"):
            refusals.append(f"{label}'s capacity cannot be read: {reading if not isinstance(reading, dict) else reading['error']}")
            waiting.append(host)
            unread.append(host)
            if diagnostic: observations.append({"host": label, "state": "unknown", "reason": refusals[-1]})
            continue
        item, reason = candidate(reading, label, needs["environment"], needs["guest_gui"] or screen, mac["id"])
        if item and item["verifiedAt"] and environment_mode(item["contract"]) == needs["environment"].get("mode", STRICT_MODE):
            contracts.append((label, (item["contract"], item.get("desktopProtocol"))))
        # While the VM itself has no room, as when another VM runs, a place would keep slots that cannot be used yet.
        roomy = reason is None
        if not isinstance(reason, Unfit):
            reason = judge(reading, label, bool(lane.get("wholeHost")), lane.get("resource") == "exclusive",
                           screen, parent_id=mac["id"], **needs)
        if diagnostic:
            details = environment_doctor_detail(reading, item)
            budget = reading.get("environmentPlacement")
            observations.append({"host": label, "state": "eligible" if reason is None else
                                 "unavailable" if isinstance(reason, Unfit) else "busy",
                                 "reason": str(reason) if reason else "matching registration and available capacity",
                                 "registration": item, "details": details,
                                 "diskMarginGiB": budget.get("diskMarginGiB") if isinstance(budget, dict) else None})
        if reason is None:
            ready.append((headroom(reading), order, mac, item))
        else:
            refusals.append(str(reason))
            if not isinstance(reason, Unfit):
                waiting.append(host)
                if roomy and (place := environment_place(reading, item, lane, needs)) is not None: places[host] = place
    if contracts and any(contract != contracts[0][1] for _, contract in contracts):
        conflict = "conflicting verified environment contracts on " + ", ".join(label for label, _ in contracts)
        for observation in observations:
            if observation["state"] in ("eligible", "busy"):
                observation.update(state="unavailable", reason=conflict)
        return EnvironmentPlacement([], [], [*refusals, conflict], observations)
    ready.sort(key=most_headroom)
    return EnvironmentPlacement(ready, waiting, refusals, observations, places, unread)
