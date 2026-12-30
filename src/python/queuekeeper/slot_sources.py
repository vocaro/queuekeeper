"""Why a request takes every slot of a Mac, and whether it takes the Mac's foreground, in words.

An admission's records carry both apart (vocaro/queuekeeper#735): `slotSource`, one of WHOLE_MAC's keys, for work that
takes the whole Mac, with `askedWidth`, the width declared, for one that does so by a width; and `foreground`, whether
the request itself asked for the Mac's foreground, which takes no slot. offload_host.source_of reads them from a record.

They report and decide nothing. A record an older Queuekeeper wrote has neither, and one a newer wrote may name a source
not listed here. Both leave the source unknown: it is never told from the record's kind, label or foreground.
Everything here only computes, so placement may use it (tests/architecture/test_placement.py).
"""
# What asked for the whole Mac: an option of the command, the lane's configuration, a width that reaches the Mac's
# slotsMax (resources.Admission._widen), which the lane or its VM's profile declares, or Queuekeeper's own VM setup.
EXCLUSIVE_OPTION, EXCLUSIVE_LANE = "exclusiveOption", "exclusiveLane"
WHOLE_HOST_OPTION, WHOLE_HOST_LANE = "wholeHostOption", "wholeHostLane"
LANE_WIDTH, ENVIRONMENT_WIDTH, VM_SETUP = "laneWidth", "environmentWidth", "vmSetup"
WHOLE_MAC = {
    EXCLUSIVE_OPTION: "asked for with `--exclusive`",
    EXCLUSIVE_LANE: "its lane is configured as exclusive",
    WHOLE_HOST_OPTION: "asked for with `--whole-host`",
    WHOLE_HOST_LANE: "its lane is configured as whole-host",
    LANE_WIDTH: "its configured width{of} reaches the Mac's slot limit",
    ENVIRONMENT_WIDTH: "its VM's width{of} reaches the Mac's slot limit",
    VM_SETUP: "setting up a VM takes the whole Mac",
}
UNKNOWN = "source unknown"
FOREGROUND = "it also takes the Mac's foreground"


def words(found):
    """Why the work of found, a record or a reading of one, takes the whole Mac, or None when it does not say."""
    source = found.get("slotSource") if isinstance(found, dict) else None
    said = WHOLE_MAC.get(source) if isinstance(source, str) else None
    if said is None: return None
    width = found.get("askedWidth")
    return said.format(of=f" of {width}" if type(width) is int and width > 1 else "")


def known(found):
    """What found says of the source and of the foreground, each a phrase, for work that takes the whole Mac."""
    taken = isinstance(found, dict) and found.get("foreground") is True
    return [said for said in (words(found), FOREGROUND if taken else None) if said]


def beside(found):
    """What follows the label of work that takes the whole Mac, in a message about it: known in parentheses, or
    nothing. It has no semicolon, at which resources.waiting_brief ends a reason."""
    said = known(found)
    return f" ({', and '.join(said)})" if said else ""
