"""Queuekeeper's public read API: the answers every UI goes through.

A view is one question a dashboard, a conversation pane, a notifier or a script asks, answered with the core's
judgments as versioned JSON: no wording, order or tone, which each UI chooses for itself. `qk view NAME --json`
prints exactly what the view returns, so the command and every UI give the same answer by construction.

A UI in Queuekeeper's Python (the dashboard, notify, watch) reads the core through this module alone; the
architecture tests (tests/architecture/test_queuekeeper_imports.py) refuse any other import of the core, except
those listed as debt there while they move here. A UI in another process reads `qk view NAME --json`, or another
`qk ... --json` command, as the Claude pane and the MCP server do. A judgment a UI needs that no view gives is
added here, in the core, never made in the UI: a UI that judges for itself can disagree with `qk`, as the Farm tab
once called a cable-attached iPad disconnected while `qk devices status` said it was reached.

Each view takes no arguments it does not need and returns a dict with "schemaVersion". A field is added, never
renamed or removed, without raising SCHEMA."""
from . import health, plugins

SCHEMA = 1


def devices():
    """The physical devices the active device provider records (plugins.DEVICES.observations): each one's reservation
    condition (released, held, active, orphan or uncertain), how the farm's Macs reach it (connection: connected,
    undeclaredWay, unavailable, notDetected or unknown; transport; mac, the Mac that reaches it; here, whether that
    is this Mac), its kind and model, its declaration's absence when declared, and its standing (health.device_standing:
    good, reserved, warning, offline, bad, or None when not known). Beside them: deferredTo, the Mac that manages them
    when another does; error; connectionError; checkedAt; declared, each declared device's absence as the devices
    health sign reads it; and declaredError."""
    found = plugins.DEVICES.observations()
    return {"schemaVersion": SCHEMA, **found,
            "devices": [{**row, "standing": health.device_standing(row)} for row in found.get("devices") or []]}


# Each view by the name `qk view` takes.
VIEWS = {"devices": devices}


def lines(name, answer):
    """A view's answer as plain lines, for a person at a terminal: the same facts, no judgment of their own."""
    if name == "devices":
        if answer.get("error"): return [f"devices could not be read: {answer['error']}"]
        if answer.get("deferredTo"): return [f"devices are managed on {answer['deferredTo']}"]
        found = []
        for row in answer["devices"]:
            where = f" by {row['transport']}" if row.get("transport") else ""
            where += f" on {row['mac']}" if row.get("mac") and not row.get("here") else ""
            absence = f"; {row['absence']['said']}" if (row.get("absence") or {}).get("state") not in (None, "reached") else ""
            found.append(f"{row['name']}: {row['connection']}{where}; {row['state']}; standing {row['standing']}{absence}")
        if answer.get("connectionError"): found.append(f"connections could not be read: {answer['connectionError']}")
        return found or ["no physical devices recorded"]
    raise KeyError(name)
