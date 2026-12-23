"""The mobile platforms switched on in this process, and what the shared device code asks each of them.

The device record, its bounded runs, the device pass and the reach of each Mac are the same for an iPhone and an
Android phone; what differs is how a device is named, how its notifications are silenced and watched, whether its
platform's own service answers for it, and how a Mac lists the devices it reaches. Each platform plugin registers one
Platform here, in its register(), and the shared code asks the platform that owns a device's identifier.

An identifier is owned by the first platform, in the order registered, whose `physical` or `virtual` takes it. Apple's
hardware UDIDs and Android's adb serials do not overlap: a UDID has a dash or is forty hex digits, which no adb serial
of a cable or network device has.
"""
import importlib
import importlib.util
from importlib.metadata import entry_points

from queuekeeper.checkout import components


class Platform:
    """A mobile platform: what the shared device code asks of it. This base knows no device."""

    # A short name, such as "apple" or "android", which the record's status and refusals use.
    name = "none"
    # The keys of the paired devices `devices take` waits in line for, such as ("iPad", "iPhone").
    paired = ()
    # What the platform's devices call a device's identifier in the words a command takes, such as "UDID".
    identifier_name = "identifier"
    # Where the owner reads how the platform keeps notifications out of a run.
    guide = "see the mobile plugin's README"

    def physical(self, identifier):
        """Whether identifier is a physical device of this platform's."""
        return False

    def virtual(self, identifier):
        """Whether identifier is a simulator or emulator of this platform's, as a pool's reservation records one."""
        return False

    def canonical(self, identifier):
        """The form of identifier the record keeps and a command names: an Apple UDID uppercased, an adb serial as
        adb prints it."""
        return identifier

    def named(self, text, root=None):
        """The physical devices of this platform that text, a command's words joined and uppercased, names by a
        pattern alone, in their canonical form; ones the record knows are found apart from this (devices.named).
        root is the checkout whose Git may say that a word is an object rather than a device (devices.git_object)."""
        return set()

    def health(self, identifier, key):
        """Why the platform's own service cannot work with the device now, or None when it can: asked once, bounded,
        before a device pass runs on it."""
        return None

    def unran(self, text):
        """Why a command that exited 0 still ran nothing on the device, read from its output, or None: a build tool
        that could not install the tests on the device and ended in success anyway."""
        return None

    def silence(self, record, key, entry, value, *, owner, revision, said):
        """Silence the owner's notifications on key's physical device for the caller's run, recording each step in
        its entry (record.notifications), the restore as pending before the device is changed; the entry, as
        devices.silence_notifications returns it. value is the whole record as read."""
        said(f"devices: {key}'s notifications are not silenced: the {self.name} platform cannot silence them")
        return entry

    def restore(self, key, entry, said):
        """Put back the owner's notifications on entry's device, whose run left a restore pending; what to record in
        its notifications: {"restore": "done" or "failed", "restoreDetail"}."""
        return {"restore": "failed", "restoreDetail": f"the {self.name} platform cannot put them back"}

    def silenced_words(self, notifications):
        """What the record's status says of a run's silencing that was requested (notifications["silence"])."""
        return "silenced" + ("" if notifications.get("confirmed") else ", not confirmed")

    def watch(self, identifier):
        """A watch of the device's log for a notification that reached it while a run lasts: an object whose stop()
        says {"watched", "presented", "first"?, "transport"?, "detail"?}."""
        return Unwatched(f"the {self.name} platform watches no device's log")

    def presented(self, seen):
        """What a session is told of the notifications a watch saw, without anything they said."""
        count = seen["presented"]
        first = f", the first {seen['first']}" if seen.get("first") else ""
        return f"{count} notification{'s' if count != 1 else ''} reached the device during the run{first}"

    def ask(self, key):
        """What to ask the owner when key's notifications could not be silenced."""
        return f"ask the owner to turn on Do Not Disturb on {key}"

    def setup(self, key, entry):
        """The fields a record of the owner's one-time notification setup on key's device keeps, or a ValueError
        when the platform needs none."""
        raise ValueError(f"the {self.name} platform needs no notification setup")

    def listing_here(self):
        """{identifier: {"way", "transport", "kind", "model", "name"}} of the physical devices this Mac reaches now,
        where way is "cable", "network" or None (reach.listed)."""
        return {}

    def listing_there(self, host):
        """The same for the Mac at the SSH destination host."""
        return {}

    def pool(self, root):
        """The project's pool of this platform's simulators or emulators, or None."""
        return None


class Unwatched:
    """A watch that read nothing, and says why."""

    def __init__(self, why):
        self.why = why

    def stop(self):
        return {"watched": False, "presented": 0, "detail": self.why}


class Together:
    """The watches of several devices' logs, {KEY: watch}, stopped as one for a run that uses them all, as a run
    sent to another Mac may (leases.Lease). Its stop says what one watch's stop does, over all of them: every
    device's notifications counted, the earliest first among them, watched only when each log was read, and what
    each saw under devices."""

    def __init__(self, watches):
        self.watches = dict(watches)

    def stop(self):
        each = {key: watch.stop() for key, watch in self.watches.items()}
        firsts = sorted(seen["first"] for seen in each.values() if seen.get("first"))
        seen = {"watched": all(seen["watched"] for seen in each.values()),
                "presented": sum(seen["presented"] for seen in each.values())}
        if firsts: seen["first"] = firsts[0]
        unread = [f"{key}: {seen.get('detail')}" for key, seen in each.items() if not seen["watched"]]
        if unread: seen["detail"] = "; ".join(unread)
        return {**seen, "devices": each}


PLATFORMS = []
# Every platform registered in this process, those adapters() switched off again too.
REGISTERED = []
NONE = Platform()
# The entry point group by which an installed distribution declares a platform adapter: NAME = the module that
# registers it when imported. A checkout, which installs no distribution metadata, declares the same under
# `mobile_platform` in queuekeeper-workspace.json. This plugin names no platform.
GROUP = "queuekeeper.mobile_platforms"


def available():
    """Each platform adapter declared here as name -> the module that registers it, in name order, without importing
    any. One whose package is not on the import path is left out."""
    found = {entry.name: entry.value for entry in entry_points(group=GROUP)}
    for item in components().values():
        for name, module in item.get("mobile_platform", {}).items(): found.setdefault(name, module)
    return {name: module for name, module in sorted(found.items())
            if importlib.util.find_spec(module.partition(".")[0]) is not None}


def unrecognized(identifier, *, held_physical=False):
    """What to say of an identifier no platform switched on owns, as a project that leaves a platform's plugin out
    finds its devices (vocaro/queuekeeper#593): {"platform", "plugin", "why"}, or None when a platform on owns it, when
    a declared adapter says it is a simulator or emulator, or when nothing says it is a physical device. Each declared
    adapter not switched on is asked, as data declares it (available), and none is switched on by the asking: the
    answer only words a diagnosis, and every refusal stays. platform and plugin are None unless exactly one adapter
    takes the identifier as a physical device's, and then only when held_physical, the record's own word, says it is
    one."""
    if not isinstance(identifier, str) or not identifier or known(identifier): return None
    enabled, takes, virtual = {type(each) for each in PLATFORMS}, [], False
    for adapter in adapters():
        if type(adapter) in enabled: continue
        if adapter.physical(identifier): takes.append((adapter.name, type(adapter).__module__.partition(".")[0]))
        elif adapter.virtual(identifier): virtual = True
    if not takes and (virtual or not held_physical): return None
    if len(takes) != 1:
        return {"platform": None, "plugin": None,
                "why": "its platform is unknown: no platform switched on here recognizes it, and the platform plugins "
                       "installed here do not identify one"}
    (platform, plugin), = takes
    return {"platform": platform, "plugin": plugin,
            "why": f"the {platform} platform's plugin, {plugin}, is missing from this project: add \"{plugin}\" to "
                   f"\"plugins\" in its queuekeeper.json"}


def discover():
    """Switch on every declared platform, for a process that loads no project's plugins, such as `python3 -m
    queuekeeper_mobile.devices defer` that another Mac runs before a dispatch, so that the record still knows each
    platform's devices it holds. A process that loads a project must not call this: its plugins register the
    platforms it lists, and one it does not list stays off however it is installed."""
    for platform in adapters(): register(platform)


def adapters():
    """The platform of each declared adapter, in name order, after importing its module, which registers it once per
    process. Importing switches nothing further on here: PLATFORMS is left as it was, and the platforms any import
    ever registered are remembered in REGISTERED, so that one imported before can still be found."""
    enabled, found = list(PLATFORMS), []
    for module in available().values():
        try: importlib.import_module(module)
        finally: PLATFORMS[:] = enabled
        found.extend(each for each in REGISTERED if type(each).__module__ == module)
    return found


def register(platform):
    """Switch platform on, once per type."""
    if not any(type(each) is type(platform) for each in REGISTERED): REGISTERED.append(platform)
    if not any(type(each) is type(platform) for each in PLATFORMS): PLATFORMS.append(platform)


def of(identifier):
    """The platform that owns identifier, or the base, which knows no device."""
    if isinstance(identifier, str) and identifier:
        for platform in PLATFORMS:
            if platform.physical(identifier) or platform.virtual(identifier): return platform
    return NONE


def physical(identifier):
    """Whether identifier is a physical device of any platform switched on."""
    return isinstance(identifier, str) and any(platform.physical(identifier) for platform in PLATFORMS)


def known(identifier):
    """Whether any platform switched on owns identifier, as a physical device or a simulator or emulator."""
    return of(identifier) is not NONE


def canonical(identifier):
    return of(identifier).canonical(identifier) if isinstance(identifier, str) else identifier


def paired():
    """The keys `devices take` waits in line for, every platform's."""
    return tuple(key for platform in PLATFORMS for key in platform.paired)


def identifier_names():
    """What the platforms switched on call a device's identifier: "UDID", "adb serial", or both."""
    return " or ".join(dict.fromkeys(platform.identifier_name for platform in PLATFORMS)) or "identifier"
