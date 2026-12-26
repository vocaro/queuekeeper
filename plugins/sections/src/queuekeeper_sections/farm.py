"""The Macs in one line, as the web dashboard's Farm tab and every dashboard's Needs attention say them."""
from . import flow, sources

ORDER = 20  # the Farm tab's place, which its line takes among the others
# What holds a Mac back (host_health.holding_back), said after its name.
HELD = {"cpu": "is over its CPU limit", "memory": "is under memory pressure", "shortage": "is short of memory",
        "screen": "has its screen locked"}


def summary(repository, source=None):
    fleet = (source or sources.LIVE).fleet()
    reading, error = fleet.reading, fleet.error
    if not reading: return {"title": "Farm", "text": error or "Reading the Macs…", "level": "warning" if error else "plain"}
    read_ = [found for found in reading.get("hosts", []) if found.get("state") == "observed"]
    slots = [flow.slots(found) for found in read_]
    unread, held = reading.get("unread") or [], reading.get("heldBack") or {}
    waiting = sum(len(found.get("waiters") or []) for found in read_)
    text = (f"{len(read_)} {'Mac' if len(read_) == 1 else 'Macs'} read, {sum(one['used'] for one in slots)} of "
            f"{sum(one['most'] for one in slots)} slots in use" + (f", {waiting} waiting" if waiting else ""))
    # What holds each Mac back (views.macs), as its card says it too.
    for name, why in held.items():
        text += f"; {name} " + " and ".join(HELD.get(one, one) for one in why)
    if unread: text += f"; {', '.join(map(str, unread))} could not be read"
    return {"title": "Farm", "text": text, "level": "warning" if unread or held else "plain"}
