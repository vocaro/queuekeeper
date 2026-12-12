"""Physical device observations contributed by the mobile plugins to host visibility.

Each recorded physical device's reservation is its condition (reservations.condition), as `qk devices status` reads
it, and how the farm reaches it is reach's judgment of every Mac's reading (reach.judged), the declaration's absence
included. Nothing here parses a platform's listing again or reads one Mac alone: a second reading would judge the same
device its own way, as the Farm tab once took an idle cable-attached iPad's closed tunnel for a disconnection."""
from queuekeeper import offload_host
from queuekeeper_mac_desktop.reservations import condition
from . import platforms, reach

# The kinds the dashboard draws an icon of; any other is other.
KINDS = {"iphone": "iphone", "ipad": "ipad"}
# The reservation conditions that need recovery: a run that ended holding it, or an entry whose restoration is unproven.
RECOVERING = ("orphan", "uncertain")


def connection(seen):
    """How the farm's Macs reach a device, from what each saw of it (reach.seen_on): (connection, transport, mac).
    connection is connected when a Mac reaches it by a declared way (any way, undeclared); undeclaredWay when a Mac
    lists it only by a way its declaration does not list; unavailable when a Mac lists it by no way at all; unknown
    when no Mac read lists it and a Mac was not read; else notDetected. mac is the first Mac that says so, this Mac
    first. A device its platform lists as unusable there, such as adb's unauthorized or offline, is unavailable
    on that Mac, though reach counts it as reached."""
    usable = [each for each in seen if each["state"] == "reached" and each.get("listed") in (None, "device")]
    if usable: return "connected", usable[0]["transport"], usable[0]["mac"]
    unusable = [each for each in seen if each["state"] == "reached"]
    if unusable: return "unavailable", unusable[0]["transport"], unusable[0]["mac"]
    other = [each for each in seen if each["state"] == "other"]
    if other:
        way = next((each for each in other if each["way"]), other[0])
        return "undeclaredWay" if way["way"] else "unavailable", way["transport"], way["mac"]
    if any(each["state"] == "unread" for each in seen): return "unknown", None, None
    return "notDetected", None, None


def listed_as(udid, found):
    """The kind and model the first Mac that lists udid gives it."""
    device = next((reading["devices"][udid] for reading in found if udid in (reading.get("devices") or {})), {})
    kind = device.get("kind")
    return KINDS.get(kind.lower(), "other") if isinstance(kind, str) else "other", device.get("model")


def read_devices(found=None):
    """Physical-device reservations alongside how the farm's Macs reach each, without changing either. found are the
    Macs' readings (reach.readings), read now when not given."""
    try:
        record = offload_host.device_record_whole()
        deferred = record.get(offload_host.DEFERRED)
        items, here, connection_error, judged_error, checked, declared = {}, None, None, None, None, []
        # A deferring Mac's record says nothing about the devices the Mac managing them reaches.
        if not deferred:
            try:
                found = reach.readings() if found is None else found
                here = found[0]["mac"] if found else None
                unread = [f"{reading['mac']}: {reading['error']}" for reading in found if "error" in reading]
                if found and len(unread) == len(found): connection_error = "; ".join(unread)
                answer = reach.judged(record, offload_host.record_path(), found)
                items = {item["key"]: item for item in answer["devices"]}
                checked = max(reading["readAt"] for reading in found) if found else None
                declared = [{"name": item["key"], **{name: item["absence"][name] for name in ("state", "absent", "since", "text")}}
                            for item in answer["devices"] if "absence" in item]
            except (OSError, ValueError, RuntimeError) as error:
                connection_error = judged_error = str(error) or type(error).__name__
        read = not deferred and judged_error is None
        rows = []
        for key, entry in record["devices"].items():
            if not isinstance(entry, dict) or not (
                    offload_host.physical_device_entry(entry) or platforms.physical(entry.get("device"))):
                continue
            state = condition(entry)
            held = state != "released"
            item = items.get(key) or {}
            udid = platforms.canonical(str(entry["device"]))
            if read:
                reached, transport, mac = connection(item.get("seen") or [])
                kind, model = listed_as(udid, found)
            else:
                reached, transport, mac, kind, model = "unknown", None, None, "other", None
            absence = item.get("absence")
            rows.append({"name": key, "state": state, "owner": entry.get("ownerChatID") if held else None,
                         "purpose": entry.get("purpose") if held else None,
                         "releaseBy": entry.get("expectedReleaseBy") if held else None,
                         "waiting": len(record.get("queues", {}).get(key, [])),
                         "connection": reached, "transport": transport, "mac": mac, "here": mac is not None and mac == here,
                         "kind": kind, "model": model,
                         "absence": {name: absence[name] for name in ("state", "absent", "since", "said")} if absence else None})
        return {"devices": sorted(rows, key=lambda row: row["name"]), "deferredTo": deferred, "error": None,
                "connectionError": connection_error, "checkedAt": checked,
                "declared": declared, "declaredError": judged_error}
    except Exception as error:  # noqa: BLE001
        return {"devices": [], "deferredTo": None, "error": str(error), "connectionError": None, "checkedAt": None,
                "declared": [], "declaredError": None}
