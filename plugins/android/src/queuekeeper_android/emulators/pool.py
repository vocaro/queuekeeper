"""A project's pool of Android emulators, each used only under a reservation in this Mac's device record.

Scripts that start an emulator by a fixed AVD name, or that rely on adb's one-device default, end up sharing one
emulator with another agent, as scripts that name a simulator or use `booted` do on iOS. The pool gives each run an
emulator of its own, as the Apple plugin's simulator pool does.

- A member is an Android Virtual Device named `POOL_LABEL_N`, such as `ExampleProject_Pixel_8_API_36_2`, whose kind is its
  system image and hardware profile. Its entry in the device record is keyed by that name and names the device as
  avd:NAME (android_platform.AVD), since the serial adb gives a running emulator lasts only while it runs.
- Each kind has a warmed template, `POOL_LABEL_template`, booted once to the end of its first boot, with the window,
  transition and animator animations off, as instrumented tests want them, and shut down. A first boot of a new
  image took minutes; a member made by cloning the template's folder with APFS's copy-on-write boots in seconds.
- Taking a member reserves a free one of the kind, or the next new one, resets it to the template unless the run
  keeps its state, and starts its emulator headless on a console port of its own, waiting for the boot to finish.
  A boot that fails or passes its limit releases the member and tries another, once.
- Releasing stops the emulator, confirms adb no longer lists it, and releases the reservation; when the stop cannot
  be confirmed, the reservation is kept for recovery, never released over a running emulator.
- A run that is killed before it can release leaves its members reserved. The next take releases each whose run and
  emulator are both shown to have ended (Pool.collect), without waiting for the reservation to expire.

Each Mac has its own pool and record: an emulator runs on the Mac that started it.
"""
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import time

from queuekeeper import offload_host, processes
from queuekeeper.resources import process_start
from queuekeeper_mobile import devices as device_record
from queuekeeper_mobile.holds import TAKE_HOLD, Holds
from .. import adb, android_platform, sdk, settings  # noqa: F401 -- android_platform switches the Android platform on
from . import avd

# How long a take reserves a member for unless the caller says otherwise, and the boot's limit.
HOLD = timedelta(hours=2)
BOOT_TIMEOUT = 600
# A template's first boot, which installs and optimizes the image's packages.
TEMPLATE_BOOT_TIMEOUT = 1200
# Seconds between looks at a template another run holds, which a take waits for up to the template's boot and its own.
TEMPLATE_POLL = 5
# The settings a template is given before it is shut down: animations off, as Espresso's guide asks for.
QUIET = (("global", "window_animation_scale", "0"), ("global", "transition_animation_scale", "0"),
         ("global", "animator_duration_scale", "0"))
# The file in a template's folder that says its first boot finished and its settings were made.
WARMED = "queuekeeper-template.json"
# The image and profile a take uses unless told otherwise.
IMAGE = "system-images;android-36;google_apis;arm64-v8a"
DEVICE = "pixel_8"
# A member's own number at the end of its name.
NUMBER = re.compile(r"_([1-9][0-9]*)")
ATTEMPTS = 2
# Keep a running member for at least as long as the simulator reaper keeps its counterpart.
REAP_AFTER = timedelta(hours=2).total_seconds()
PRUNE_AFTER = timedelta(hours=1)
REAP_QUERY_SECONDS = 5
REAP_STOP_SECONDS = 10
ADB_SERVER_OVERRIDES = ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT")
# The retention policy (owner's decision on vocaro/queuekeeper#245, 2026-11-24): delete a member unused for
# unusedDays, never the pool's last template, only on a Mac whose inventory reads as verified, recording every
# deletion. After live farm qualification it is on unless emulatorRetention.deleteUnused turns it off.
# A member's files may still settle a moment after its recorded release; a later change is a use outside the record.
SETTLE = timedelta(minutes=5)
# The deletion record, beside the AVD folder: one JSON line before each deletion and one after it.
DELETIONS = "queuekeeper-emulator-deletions.jsonl"
RETENTION_OWNER = "emulator-pool retention"


@dataclass(frozen=True)
class Retention:
    """Whether the retention policy deletes, and after how many days unused."""
    delete: bool = settings.DELETE_UNUSED
    unused_days: int = settings.UNUSED_DAYS


def _project(root):
    try:
        value = json.loads((Path(root) / "queuekeeper.json").read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def configured(root):
    """The pool a project's queuekeeper.json names, or None."""
    return _project(root).get("emulatorPool")


def configured_retention(root):
    """The project's policy, on and 14 days by default; an unreadable policy must not permit deletion."""
    try:
        config = json.loads((Path(root) / "queuekeeper.json").read_text())
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict): raise ValueError("queuekeeper.json must hold an object")
    value = settings.retention(config)
    return Retention(value["deleteUnused"], value["unusedDays"])


def word(text):
    """text as a word an AVD's name may hold: letters, digits, dots, underscores and dashes."""
    return re.sub(r"[^A-Za-z0-9.-]+", "_", text).strip("_")


def label(image, device):
    """The words a kind's members carry after the pool's name, such as Pixel_8_API_36 for a google_apis image, with
    the image's tag after them when it is another, such as Pixel_8_API_36_playstore."""
    parts = image.split(";")
    api = parts[1].removeprefix("android-") if len(parts) > 1 else "unknown"
    tag = parts[2] if len(parts) > 2 else ""
    profile = "_".join(piece.capitalize() if piece.isalpha() else piece for piece in device.split("_"))
    tail = "" if tag in ("google_apis", "") else "_" + tag.removeprefix("google_apis_")
    return word(f"{profile}_API_{api}{tail}")


@dataclass
class Lease:
    """A member this owner holds, and its emulator once started."""
    key: str
    revision: int
    serial: str = None
    port: int = None
    process: object = field(default=None, repr=False)
    created: bool = False


class Pool(Holds):
    """The pool name, whose reservations owner holds in record."""

    def __init__(self, name, owner, *, record=None, folder=None, logs=None, said=None, hold=HOLD,
                 retention=Retention(), deletions=None, clock=None, hold_log=None, alone=False):
        """alone says that this process alone uses the members it takes, as a run's own pool does, so that one may be
        released once this process has ended (device_record.ALONE); never for `qk android emulator-pool take`, whose
        session holds a member once that command has ended."""
        if not name: raise ValueError("name the pool: --pool, or emulatorPool in queuekeeper.json")
        self.name, self.owner, self.hold, self.retention = word(name), owner, hold, retention
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.hold_log, self.alone = hold_log, alone
        self.record = record or device_record.Record()
        self.folder = Path(folder) if folder else avd.home()
        self.logs = Path(logs) if logs else self.folder.parent / "queuekeeper-emulator-logs"
        self.deletions = Path(deletions) if deletions else self.folder.parent / DELETIONS
        self.said = said or (lambda text: print(f"emulator-pool: {text}", file=sys.stderr, flush=True))

    # Names.
    def template_name(self, image, device):
        return f"{self.name}_{label(image, device)}_template"

    def members(self, image, device, listed=None):
        """{number: AVD name} of the kind's members."""
        prefix = f"{self.name}_{label(image, device)}"
        listed = avd.listed(self.folder) if listed is None else listed
        return {int(found.group(1)): name for name in listed
                if name.startswith(prefix) and (found := NUMBER.fullmatch(name[len(prefix):]))}

    # Reservations.
    def _reserve(self, key, purpose, **details):
        if not self.owner: raise ValueError(f"name the owner whose reservation takes {key}")
        current = self.record.entry(key)
        try:
            start = process_start(os.getpid())
        except OSError:
            start = None
        if start is not None: details[device_record.HOLDER] = {"pid": os.getpid(), "start": start}
        if self.alone: details[device_record.ALONE] = True
        entry = self.record.reserve(key, owner=self.owner, revision=(current or {}).get("revision", 0),
                                    device=f"avd:{key}", purpose=purpose, release_by=self.release_by(),
                                    details=details)
        return entry["revision"]

    def _free(self, key, running):
        entry = self.record.entry(key)
        return key not in running and (entry is None or device_record.condition(entry) == "released")

    @staticmethod
    def _unless_stopped(what):
        """Raise processes.Interrupted when a stop has arrived, so that a stopped run starts no more emulators."""
        if processes.requested() is not None: raise processes.Interrupted(processes.requested(), f"while {what}")

    # The template.
    def template(self, image, device, *, purpose):
        """The kind's warmed template's name, made and warmed first when it has none: its first boot runs once, under
        a reservation of its own, so that two sessions never warm one together."""
        name = self.template_name(image, device)

        def ready_or_reserved():
            listed = avd.listed(self.folder)
            if name in listed and (Path(listed[name]["path"]) / WARMED).exists(): return None
            try:
                return self._reserve(name, f"warm the template for {purpose}")
            except device_record.Refused as error:
                # Another run warms it now, or copies it: wait for that to end, as a member's take waits for nothing.
                raise device_record.Held(str(error)) from None

        def sleep(seconds):
            self._unless_stopped(f"{name} was held")
            time.sleep(seconds)
        try:
            revision = device_record.await_template(ready_or_reserved, wait=TEMPLATE_BOOT_TIMEOUT + BOOT_TIMEOUT,
                                                    poll=TEMPLATE_POLL, sleep=sleep, clock=time.monotonic)
        except device_record.Held as error:
            raise TimeoutError(f"the template {name} stayed held: {error}") from None
        if revision is None: return name

        def create(_lease):
            if name not in avd.listed(self.folder):
                self.said(f"CREATE template {name} from {image} as {device}")
                avd.create(name, image, device, folder=self.folder)

        def warm(lease):
            self.said(f"WARM {name}: its first boot, limit {TEMPLATE_BOOT_TIMEOUT}s")
            started = self.start(lease, timeout=TEMPLATE_BOOT_TIMEOUT)
            if not started:
                raise RuntimeError(f"the template {name}'s first boot did not finish within {TEMPLATE_BOOT_TIMEOUT}s")
            # The settings service writes them to the disk a moment later; the sync and wait keep the stop from
            # losing them, as an immediate stop did (2026-11-18).
            time.sleep(3)
            if not self.stop(lease):
                raise RuntimeError(f"the template {name}'s emulator did not stop after its first boot")

        def ready(_lease, _warmth):
            (Path(avd.listed(self.folder)[name]["path"]) / WARMED).write_text(json.dumps(
                {"image": image, "device": device, "warmedAt": device_record.now(), "by": self.owner}) + "\n")

        lease = Lease(name, revision)
        device_record.prepare_template(lease, create=create, warm=warm, ready=ready,
                                       abandon=lambda lease, _error: self.release(
                                           lease, outcome=f"Warming failed for {purpose}"))
        self.release(lease, outcome=f"Warmed for {purpose}")
        return name

    # Starting and stopping.
    def start(self, lease, *, timeout=BOOT_TIMEOUT, window=False):
        """Start lease's emulator on a free port and wait for its boot; whether it booted. Its serial, port and
        process go in the lease and its entry."""
        self.logs.mkdir(parents=True, exist_ok=True)
        log = self.logs / f"{lease.key}.log"
        with avd.port_lock(self.folder):
            held = {entry.get("port") for entry in self.record.load()["devices"].values()
                    if isinstance(entry, dict) and entry.get("port") and device_record.condition(entry) != "released"}
            port = avd.free_port(held)
            lease.process = avd.start(lease.key, port, log=log, window=window, folder=self.folder)
            lease.port, lease.serial = port, f"emulator-{port}"
            avd.listening(port, lease.process)
        try: start = process_start(lease.process.pid)
        except OSError: start = None
        lease.revision = self.record.update(lease.key, owner=self.owner, revision=lease.revision, serial=lease.serial,
                                            port=port, emulatorProcess={"pid": lease.process.pid, "start": start},
                                            emulatorLog=str(log))["revision"]
        deadline = time.monotonic() + timeout
        # adb does not list the emulator until its console is up; the boot is waited for once it does.
        while time.monotonic() < deadline and lease.process.poll() is None:
            if adb.wait_booted(lease.serial, min(30, max(1, deadline - time.monotonic()))): break
        else:
            return False
        # The serial is this member's only when its own emulator answers there.
        answering = avd.name_of(lease.serial)
        if answering != lease.key:
            self.said(f"{lease.serial} answers as {answering or 'nothing'}, not {lease.key}: another emulator took "
                      "its port")
            return False
        self.quiet(lease.serial)
        return True

    def quiet(self, serial):
        """Animations off, as instrumented tests want them, written through to the disk."""
        for namespace, key, value in QUIET:
            adb.shell(serial, "settings", "put", namespace, key, value)
        adb.shell(serial, "sync", check=False)

    def stop(self, lease):
        """Stop lease's emulator; whether adb no longer lists it and no emulator of its AVD runs."""
        serial = lease.serial or next((serial for serial, name in avd.running().items() if name == lease.key), None)
        if serial is None: return lease.key not in avd.running().values()
        stopped = avd.stop(serial, lease.process)
        return stopped and lease.key not in avd.running().values()

    def release(self, lease, *, outcome):
        """Stop the emulator and release the reservation once the stop is confirmed; otherwise keep it for recovery
        and return False."""
        def stop(current):
            if lease.serial is None and current.get("serial"): lease.serial = current["serial"]
            return None if self.stop(lease) else "its emulator still runs"

        return device_record.release_confirmed(
            self.record, lease.key, owner=self.owner, outcome=outcome, restoration="Confirmed the emulator stopped",
            unchanged=lambda current: device_record.condition(current) != "released", stop=stop,
            kept=lambda error: self.said(f"{lease.key}: reservation kept for recovery: {error}"))

    # Taking.
    def take(self, image=IMAGE, device=DEVICE, *, purpose, keep_state=False, attempts=ATTEMPTS,
             boot_timeout=BOOT_TIMEOUT, window=False, exclude=()):
        """A member of the kind, reserved, reset from the template unless keep_state, started and booted; its lease.
        A member whose boot fails is released and another tried, attempts in all."""
        self._unless_stopped("taking an emulator")
        self.collect()
        template = self.template(image, device, purpose=purpose)
        tried = set(exclude)
        for attempt in range(attempts):
            self._unless_stopped("taking an emulator")
            lease = self._claim(image, device, template, purpose=purpose, keep_state=keep_state, exclude=tried)
            self.said(f"BOOT {lease.key}, limit {boot_timeout}s")
            started = time.monotonic()
            try:
                booted = self.start(lease, timeout=boot_timeout, window=window)
            except BaseException:
                self.release(lease, outcome=f"Stopped before {purpose}")
                raise
            if booted:
                self.said(f"TOOK {lease.key} as {lease.serial}, booted in {round(time.monotonic() - started)}s")
                return lease
            tried.add(lease.key)
            self.release(lease, outcome=f"Its boot failed or passed {boot_timeout}s before {purpose}")
            self.said(f"{lease.key} did not boot within {boot_timeout}s; "
                      + ("trying another member" if attempt + 1 < attempts else "no member left to try"))
        raise TimeoutError(f"no member of {label(image, device)} booted in {attempts} tries")

    def _claim(self, image, device, template, *, purpose, keep_state, exclude):
        listed = avd.listed(self.folder)
        running = set(avd.running().values())
        members = self.members(image, device, listed)
        candidates = (name for _, name in sorted(members.items()) if name not in exclude and self._free(name, running))

        def reset(lease):
            if not keep_state:
                avd.delete(lease.key, folder=self.folder)
                avd.clone(template, lease.key, folder=self.folder)

        chosen = next(device_record.reset_candidates(
            candidates, lambda name: self._reserve(name, purpose, keptState=bool(keep_state)), Lease, reset,
            abandon=lambda lease: self.release(lease, outcome=f"Its reset failed before {purpose}"),
        ), None)
        if chosen is not None:
            return chosen[0]
        occupied = set(members.values())

        def create(name, revision):
            avd.clone(template, name, folder=self.folder)
            return Lease(name, revision, created=True)

        lease = device_record.create_numbered(
            f"{self.name}_{label(image, device)}_",
            lambda name: name not in occupied and name not in exclude and self._free(name, running),
            lambda name: self._reserve(name, purpose, created=True), create,
            abandon=lambda name, revision, _error: self.record.release(
                name, owner=self.owner, revision=revision, outcome=f"Not created for {purpose}",
                restoration="Nothing was started"),
        )
        self.said(f"CREATED {lease.key} from {template}")
        return lease

    def held(self, key=None, serial=None):
        """This owner's lease on a member named by its AVD or its serial."""
        for name, entry in self.record.load()["devices"].items():
            if entry.get("ownerChatID") != self.owner or device_record.condition(entry) == "released": continue
            if name == key or (serial and entry.get("serial") == serial):
                return Lease(name, entry["revision"], entry.get("serial"), entry.get("port"))
        raise device_record.Refused(f"{self.owner} holds no member {key or serial}")

    def extend(self, key=None, serial=None, hold=TAKE_HOLD):
        """Move the expected release of this owner's live reservation of a member, named by its AVD or its serial, to
        hold from now; the new expected release (queuekeeper_mobile.holds)."""
        lease = self.held(key, serial)
        return self.extend_hold(lease.key, lease.revision, hold, udid=f"avd:{lease.key}")

    def release_mine(self, outcome):
        """Release every member of the pool this owner holds: [(key, whether released)]."""
        found = []
        for name, entry in sorted(self.record.load()["devices"].items()):
            if not name.startswith(self.name + "_") or entry.get("ownerChatID") != self.owner: continue
            if device_record.condition(entry) != "held": continue
            found.append((name, self.release(Lease(name, entry["revision"], entry.get("serial")), outcome=outcome)))
        return found

    def collect(self):
        """Release what runs that were killed left reserved in this pool: each member or template reserved by a run's
        own pool (device_record.ALONE) whose holder, emulator and every process naming it have ended (_reap_check). It
        stops nothing: one whose emulator still runs, or that cannot be checked, stays held. No failure here may stop
        the take that asked."""
        try:
            entries = self.record.load()["devices"]
            left = [(name, entry) for name, entry in sorted(entries.items())
                    if name.startswith(self.name + "_") and entry.get("device") == f"avd:{name}"
                    and entry.get(device_record.ALONE) is True and device_record.condition(entry) == "held"
                    and self._holder_ended(entry)]
        except (OSError, ValueError, RuntimeError) as error:
            return self.said(f"what earlier runs left reserved could not be read: {error}")
        for name, entry in left:
            try:
                if any(os.environ.get(key) for key in ADB_SERVER_OVERRIDES):
                    raise device_record.Refused("the check needs the default local adb server")
                booted, serial, _emulator = self._reap_check(name, entries)
                if booted: raise device_record.Refused("its emulator still runs")
                if self._reap_listed(serial): raise device_record.Refused(f"adb still lists {serial}")
                self.record.recover(name, by="emulator-pool take", revision=entry["revision"],
                                    verified="The run that held it and its emulator had ended")
            except (OSError, ValueError, RuntimeError) as error:
                self.said(f"{name}: kept, though the run that held it has ended: {error}")
            else:
                self.said(f"RELEASED {name}, which a run that has ended left reserved")

    @staticmethod
    def _holder_ended(entry):
        holder = entry.get(device_record.HOLDER)
        return (isinstance(holder, dict) and type(holder.get("pid")) is int
                and offload_host.process_state(holder, offload_host.census([holder["pid"]])) == "ended")

    def reap(self, *, dry_run=False):
        """Report stale reservations of this pool. Stop only an emulator proved to be the recorded run. Then apply
        the retention policy when it is on and this is no dry run, or report what it would delete."""
        if any(os.environ.get(key) for key in ADB_SERVER_OVERRIDES):
            raise ValueError("reap needs the default local adb server to identify this Mac's emulators")
        entries = self.record.load()["devices"]
        inventory = self._reap_inventory(entries)
        results = []
        for name, avd_entry in inventory.items():
            image = avd.image_package(avd_entry["image"])
            profile = avd_entry["device"]
            entry = entries.get(name)
            if not image or not profile or name not in self.members(image, profile, [name]).values():
                continue
            if not entry or entry.get("device") != f"avd:{name}" or entry.get("state") == "released":
                continue
            try:
                if dry_run:
                    booted, serial, emulator = self._reap_check(name, entries)
                    if booted: self._reap_console(name, serial, emulator)
                    elif self._reap_listed(serial):
                        raise device_record.Refused(f"adb still lists {serial}")
                    said = "would stop and release" if booted else "would release its stopped emulator"
                else:
                    self._reap_stop(name, entry)
                    self.record.recover(name, by="emulator-pool reap", revision=entry["revision"],
                                        verified="Recorded holder processes ended and emulator stopped")
                    said = "released after confirming its emulator stopped"
            except device_record.Refused as error:
                results.append((f"{name}: kept: {error}", False))
            except (OSError, adb.Failed, sdk.Missing, TimeoutError) as error:
                results.append((f"{name}: could not reap: {error}", True))
            else:
                results.append((f"{name}: {said}", False))
        if inventory:
            results.extend(self._retain(inventory, self.record.load()["devices"],
                                        apply=self.retention.delete and not dry_run, report_recent=dry_run))
        return results

    def _reap_inventory(self, entries):
        """This Mac's AVDs, or OSError when they cannot be verified. An empty result is a verified inventory: the
        folder was read and named no AVD, or it is absent and the record holds no unreleased member of the pool."""
        try:
            with os.scandir(self.folder): pass
        except FileNotFoundError:
            pending = sorted(key for key, entry in entries.items() if key.startswith(self.name + "_")
                             and isinstance(entry, dict) and device_record.condition(entry) != "released")
            if pending:
                raise OSError(f"the AVD folder {self.folder} is missing but the record holds {', '.join(pending)}")
            return {}
        except OSError as error:
            raise OSError(f"the AVD folder {self.folder} cannot be read: {error.strerror or error}") from error
        return avd.listed(self.folder)

    def _reap_check(self, name, entries):
        """Whether the recorded emulator runs, with its observed serial and identity, or why it is kept.

        A reservation is kept until it expires and its emulator is REAP_AFTER old, and while any process names its
        owner. A run's own (device_record.ALONE) needs none of that once its emulator has ended too: it held the member
        only while it ran, and its session, which may go on for days, never did (vocaro/queuekeeper#683)."""
        entry = entries[name]
        if device_record.condition(entry) != "held" or entry.get("activeRun"):
            raise device_record.Refused("its reservation is active or needs attended recovery")
        due = device_record.moment(entry.get("expectedReleaseBy"))
        alone, early = entry.get(device_record.ALONE) is True, None
        if due is None or due > datetime.now(timezone.utc):
            early = "its expected release has not passed or cannot be read"
            if not alone: raise device_record.Refused(early)
        serial, port = entry.get("serial"), entry.get("port")
        if type(port) is not int or port not in avd.PORTS or serial != f"emulator-{port}":
            raise device_record.Refused("its emulator serial and port cannot be verified")
        for key, other in entries.items():
            if key != name and (other.get("port") == port or other.get("device") == entry["device"]) and \
                    device_record.condition(other) != "released":
                raise device_record.Refused(f"reservation {key} also holds its AVD or port")
        emulator = entry.get("emulatorProcess")
        owner = entry.get("ownerChatID")
        owned = entry.get("ownedProcesses", [])
        if not isinstance(owned, list) or not isinstance(owner, str) or len(owner.strip()) < 8:
            raise device_record.Refused("its owner or recorded owned processes cannot be checked")
        holders = [entry.get(device_record.HOLDER), *owned]
        if any(not isinstance(item, dict) or type(item.get("pid")) is not int or item["pid"] <= 0
               or offload_host.started(item.get("start")) is None for item in [emulator, *holders]):
            raise device_record.Refused("its emulator or holder has no verifiable process identity")
        # The kernel's birth where it runs, which no zone moves; its recorded text otherwise.
        born = offload_host.born_of(emulator["pid"]) \
            if offload_host.same_process(emulator, process_start(emulator["pid"])) is not False else None
        if time.time() - (born or offload_host.started(emulator["start"])) < REAP_AFTER:
            early = early or "its recorded emulator is less than two hours old"
            if not alone: raise device_record.Refused(early)
        table = offload_host.process_table(offload_host.listing(list(offload_host.PS_ENVIRONMENTS), REAP_QUERY_SECONDS))
        own = table.get(os.getpid(), {})
        if "PATH=" not in own.get("args", ""):
            raise device_record.Refused("the process census could not verify which processes still use it")
        identities = {pid: row["start"] for pid, row in table.items()}
        if any(offload_host.process_state(item, identities) != "ended" for item in holders):
            raise device_record.Refused("one of its recorded holder processes is still running")
        booted = offload_host.process_state(emulator, identities) == "running"
        if booted and early: raise device_record.Refused(f"{early}, and its emulator still runs")
        names = (name, serial) if alone and not booted else (name, serial, owner)
        for pid, process in table.items():
            if process["uid"] != os.getuid() or pid == os.getpid() or \
                    (booted and emulator["pid"] in offload_host.lineage(table, pid)):
                continue
            if any(word in process["args"] for word in names):
                raise device_record.Refused(f"PID {pid} still names its AVD, serial or owner")
        if not booted and not self._reap_stopped(serial, emulator):
            raise device_record.Refused("its recorded process ended but its serial or ports cannot be shown stopped")
        return booted, serial, emulator

    def _reap_stopped(self, serial, emulator):
        return (avd.ports_stopped(adb.emulator_port(serial))
                and offload_host.process_state(emulator, offload_host.census([emulator["pid"]])) == "ended")

    def _reap_listed(self, serial):
        listing = adb.run(["devices", "-l"], timeout=REAP_QUERY_SECONDS).stdout
        if "List of devices attached" not in listing.splitlines():
            raise adb.Failed("adb did not list its devices")
        return serial in adb.listed(listing)

    def _reap_console(self, name, serial, emulator, *, stop=False):
        """Name and stop on the same connection to the recorded emulator process."""
        with avd.owned_console(adb.emulator_port(serial), emulator, REAP_QUERY_SECONDS) as (connection, stream):
            connection.sendall(b"avd name\n")
            if avd.console_reply(stream) != [name.encode()]:
                raise device_record.Refused(f"{serial} does not answer for {name}")
            if stop: connection.sendall(b"kill\n")

    def _reap_stop(self, name, entry):
        """Request shutdown under the record's lock and wait outside it. The reservation remains held."""
        with self.record.locked():
            entries = self.record.load()["devices"]
            if entries.get(name) != entry:
                raise device_record.Stale("its reservation changed before the stop")
            booted, serial, emulator = self._reap_check(name, entries)
            if booted: self._reap_console(name, serial, emulator, stop=True)
        deadline = time.monotonic() + REAP_STOP_SECONDS
        while not self._reap_stopped(serial, emulator) or self._reap_listed(serial):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{serial} did not confirm its stop")
            time.sleep(0.2)

    def prune_check(self, name):
        """Explain whether an explicit member passes the local, read-only idle and liveness checks."""
        if any(os.environ.get(key) for key in ADB_SERVER_OVERRIDES):
            return "kept: the check needs the default local adb server"
        listed = avd.listed(self.folder)
        item = listed.get(name)
        if item is None or not item["image"] or not item["device"]:
            return "kept: no readable AVD image and profile record"
        members = self.members(avd.image_package(item["image"]), item["device"], listed)
        if name not in members.values(): return "kept: not a numbered member of the selected pool"
        if name == members[min(members)]: return "kept: the lowest-numbered member of its kind"
        if not self._verified_directory(name, item): return "kept: cannot verify this member's AVD directory and name"
        entries = self.record.load()["devices"]
        entry = entries.get(name)
        if not entry or entry.get("device") != f"avd:{name}" or device_record.condition(entry) != "released":
            return "kept: no matching released reservation"
        if any(key != name and other.get("device") == entry["device"] for key, other in entries.items()):
            return "kept: another reservation names this AVD"
        if entry.get("keptState") is not False:
            return "kept: its last reservation kept state or did not record a reset"
        released = device_record.moment(entry.get("releasedAt"))
        if released is None or datetime.now(timezone.utc) - released <= PRUNE_AFTER:
            return "kept: its release was within one hour or could not be read"
        unused = self._unused_now(name, entry)
        if unused: return f"kept: {unused}"
        return "passes the read-only check: released more than one hour ago, no emulator or process naming this AVD found"

    def _verified_directory(self, name, item):
        """Whether the AVD's pointer and folder are its own, inside the AVD folder and naming it."""
        path, folder = Path(item["path"]), self.folder.resolve()
        pointer = self.folder / f"{name}.ini"
        if (pointer.is_symlink() or path.is_symlink() or not path.is_dir() or
                path.resolve() != folder / f"{name}.avd" or (path / "config.ini").is_symlink()):
            return False
        config = item["config"]
        if "AvdId" in config: return config["AvdId"] == name
        # Recent avdmanager writes neither AvdId nor the display name. After a boot, the emulator's
        # hardware-qemu.ini names its AVD. A copied or unwarmed AVD may have stale or missing names.
        hardware = path / "hardware-qemu.ini"
        if hardware.is_symlink() or not hardware.is_file() or avd.ini(pointer).get("path") != str(path): return False
        identity = avd.ini(hardware)
        return (config.get("avd.ini.displayname", name) == name and
                identity.get("avd.id") == name and identity.get("avd.name") == name)

    def _unused_now(self, name, entry):
        """None when the released entry's recorded emulator is shown stopped and no process names the AVD; otherwise
        why it is kept."""
        emulator, port, serial = entry.get("emulatorProcess"), entry.get("port"), entry.get("serial")
        if type(port) is not int or port not in avd.PORTS or serial != f"emulator-{port}" or \
                not isinstance(emulator, dict) or type(emulator.get("pid")) is not int or emulator["pid"] <= 0 or \
                offload_host.started(emulator.get("start")) is None:
            return "its recorded emulator process or port cannot be verified"
        running, complete = avd.running_inventory()
        if not complete or name in running.values() or self._reap_listed(serial) or not self._reap_stopped(serial, emulator):
            return "the emulator could not be confirmed stopped"
        table = offload_host.process_table(offload_host.listing(offload_host.PS, REAP_QUERY_SECONDS))
        if not table.get(os.getpid(), {}).get("args"):
            return "the process census could not verify the AVD is unused"
        if any(pid != os.getpid() and name in row["args"] for pid, row in table.items()):
            return "a process still names this AVD"
        return None

    # Retention.
    def _last_use(self, name, item, entry, now):
        """(when, evidence) of a released AVD's last recorded use, or (None, why it has no reliable one). The record's
        release is its last use when nothing in its folder changed after it; a later change is a use outside the
        record, and a release older than the reservation it ends is not this lease's."""
        if not entry or entry.get("device") != f"avd:{name}":
            return None, "no reservation records its last use"
        released = device_record.moment(entry.get("releasedAt"))
        reserved = device_record.moment(entry.get("reservedAt")) if "reservedAt" in entry else None
        if released is None or released > now + SETTLE or ("reservedAt" in entry and (reserved is None or reserved > released)):
            return None, "its recorded release time cannot be read or comes before its reservation"
        try:
            changed = max(os.lstat(path).st_mtime for path in self._files(name, item))
        except (OSError, ValueError) as error:
            return None, f"its files' modification times cannot be read: {getattr(error, 'strerror', None) or error}"
        changed = datetime.fromtimestamp(changed, timezone.utc)
        if changed > released + SETTLE:
            return None, f"its files changed at {changed.isoformat(timespec='seconds')}, after its recorded release"
        return max(released, changed), {"releasedAt": released.isoformat(timespec="seconds"),
                                        "filesChangedAt": changed.isoformat(timespec="seconds")}

    def _files(self, name, item):
        """The AVD's pointer, its folder and every file and folder inside it, never following a link."""
        yield self.folder / f"{name}.ini"
        top = Path(item["path"])
        yield top

        def failed(error): raise error
        for root, folders, files in os.walk(top, onerror=failed):
            for each in (*folders, *files): yield Path(root) / each

    def _retain(self, inventory, entries, *, apply, report_recent=False):
        """Apply the retention policy to this Mac's verified inventory, or report what it would delete: [(line,
        whether it failed)]. A member is deleted when its last recorded use is older than the policy's days, its
        evidence is reliable and its emulator is shown stopped; a template when it qualifies the same way, counting
        its kind's members' use as its own, and no member of its kind is left. The pool's last template stays.
        A dry run shows the last-use evidence of recently released members as well."""
        now = datetime.now(timezone.utc)
        window = timedelta(days=self.retention.unused_days)
        rows, due, templates, kinds = [], {}, {}, {}
        for name, item in sorted(inventory.items()):
            if not name.startswith(self.name + "_"): continue
            image, profile = avd.image_package(item["image"]), item["device"]
            if not image or not profile: continue
            if name == self.template_name(image, profile):
                templates[name] = item
                continue
            if name not in self.members(image, profile, [name]).values(): continue
            kinds.setdefault(self.template_name(image, profile), []).append(name)
            found = self._retention_check(name, item, entries, now, window, report_recent=report_recent)
            if isinstance(found, str): rows.append((f"{name}: retention keeps it: {found}", False))
            elif found: due[name] = ("member", *found)
        for name, item in templates.items():
            found = self._retention_check(name, item, entries, now, window, members=kinds.get(name, ()), due=due)
            if isinstance(found, str): rows.append((f"{name}: retention keeps it: {found}", False))
            elif found: due[name] = ("template", *found)
        doomed = [name for name in templates if name in due]
        if doomed and len(doomed) == len(templates):
            last = max(doomed, key=lambda name: (due[name][1], name))
            del due[last]
            rows.append((f"{last}: retention keeps it: the pool's last template", False))
        days = self.retention.unused_days
        for name, (kind, last, evidence, entry) in sorted(due.items(), key=lambda pair: pair[1][0] == "template"):
            unused = (now - last).total_seconds() / 86400
            reason = (f"unused for {unused:.1f} days, more than {days} (released {evidence['releasedAt']}, files last "
                      f"changed {evidence['filesChangedAt']})")
            if not apply:
                off = "" if self.retention.delete else "; emulatorRetention.deleteUnused is off"
                rows.append((f"{name}: retention would delete this {kind}: {reason}{off}", False))
                continue
            # Read again: a member another run made since, or one not deleted, keeps its template.
            prefix = name.removesuffix("_template")
            left = [member for member in avd.listed(self.folder)
                    if kind == "template" and member.startswith(prefix) and NUMBER.fullmatch(member[len(prefix):])]
            if left:
                rows.append((f"{name}: retention keeps it: its kind's member {left[0]} was not deleted", False))
                continue
            rows.append(self._delete(name, kind, entry, reason, {**evidence, "lastUsedAt": last.isoformat(timespec="seconds"),
                                                                 "unusedDays": round(unused, 2), "policyDays": days}))
        return rows

    def _retention_check(self, name, item, entries, now, window, *, members=None, due=None, report_recent=False):
        """(last use, evidence, entry) when the AVD qualifies for deletion, None when it is in use or used within
        the window, or why its evidence keeps it. A template counts its members' uses, and qualifies only when all
        of them do."""
        entry = entries.get(name)
        if entry and device_record.condition(entry) != "released": return None
        if entry and any(key != name and other.get("device") == entry.get("device") for key, other in entries.items()):
            return "another reservation names this AVD"
        if not self._verified_directory(name, item): return "cannot verify its AVD directory and name"
        last, evidence = self._last_use(name, item, entry, now)
        if last is None: return evidence
        if members is not None:
            waiting = [member for member in members if member not in due]
            if waiting: return None
            last = max([last, *(due[member][1] for member in members)])
        if now - last <= window:
            if report_recent:
                return (f"used within the {window.days}-day window (released {evidence['releasedAt']}, "
                        f"files last changed {evidence['filesChangedAt']})")
            return None
        unused = self._unused_now(name, entry)
        if unused: return unused
        return last, evidence, entry

    def _record_deletion(self, **fields):
        """Append one line to the deletion record and flush it to the disk before anything is deleted."""
        self.deletions.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": device_record.now(), "host": os.uname().nodename, "pool": self.name,
                           "folder": str(self.folder), "by": self.owner or RETENTION_OWNER, **fields})
        with open(self.deletions, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _delete(self, name, kind, entry, reason, evidence):
        """Delete one AVD under a reservation of its own, taken at the revision its evidence was read at, after
        checking again that its emulator is stopped and recording the deletion first. A deletion that cannot be
        confirmed keeps the reservation for recovery."""
        owner = self.owner or RETENTION_OWNER
        try:
            start = process_start(os.getpid())
        except OSError:
            start = None
        try:
            held = self.record.reserve(
                name, owner=owner, revision=entry["revision"], purpose="delete it under the emulator pool's retention policy",
                device=f"avd:{name}", release_by=self.release_by(timedelta(hours=1)),
                details={device_record.HOLDER: {"pid": os.getpid(), "start": start}} if start is not None else None)
        except (device_record.Refused, ValueError) as error:
            return f"{name}: retention keeps it: its reservation changed: {error}", False

        def release(outcome, restoration):
            self.record.release(name, owner=owner, revision=held["revision"], outcome=outcome, restoration=restoration)

        unused = self._unused_now(name, entry)
        if unused:
            release(f"Kept by the retention policy: {unused}", "Nothing was deleted")
            return f"{name}: retention keeps it: {unused}", False
        path = avd.listed(self.folder).get(name, {}).get("path")
        details = {"avd": name, "kind": kind, "path": path, "reason": reason, "lastUse": evidence}
        try:
            self._record_deletion(event="deleting", **details)
        except OSError as error:
            release("Kept by the retention policy: its deletion could not be recorded", "Nothing was deleted")
            return f"{name}: retention could not record the deletion, so kept it: {error}", True
        try:
            avd.delete(name, folder=self.folder)
            if name in avd.listed(self.folder) or (path and Path(path).exists()):
                raise OSError(f"{path} remains after the deletion")
        except OSError as error:
            try: self._record_deletion(event="failed", avd=name, kind=kind, path=path, error=str(error))
            except OSError: pass
            return f"{name}: retention could not confirm the deletion; its reservation is kept for recovery: {error}", True
        try:
            self._record_deletion(event="deleted", avd=name, kind=kind, path=path)
            release("Deleted under the retention policy", f"Deleted {path} and its pointer, and confirmed both gone")
        except (OSError, device_record.Refused) as error:
            return f"{name}: deleted this {kind} under the retention policy, but could not finish its record: {error}", True
        return f"{name}: deleted this {kind} under the retention policy: {reason}", False

    def status(self):
        """One line per member and template of the pool: its kind, whether its emulator runs, and who holds it."""
        listed = avd.listed(self.folder)
        running, complete = avd.running_inventory()
        names = {name: serial for serial, name in running.items()}
        unobserved = "not listed by adb" if complete else "emulator state unknown (incomplete adb inventory)"
        value = self.record.load()["devices"]
        lines = []
        for name, item in sorted(listed.items()):
            if not name.startswith(self.name + "_"): continue
            entry = value.get(name) or {}
            state = device_record.condition(entry) if entry else "never reserved"
            holder = f" by {entry.get('ownerChatID')}" if state != "released" and entry else ""
            image = avd.image_package(item["image"])
            lines.append(f"{name}: {image or 'unknown image'} as {item['device'] or 'unknown profile'}; "
                         f"{'running as ' + names[name] if name in names else unobserved}; {state}{holder}")
        return lines


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk android emulator-pool", description="Take, release, reap or list members "
                                     "of the project's emulator pool under device-record reservations.")
    parser.add_argument("--pool", default=configured(Path.cwd()) or (configured(project) if project else None),
                        help="the pool's name (default: the project's emulatorPool in queuekeeper.json)")
    parser.add_argument("--owner", default=device_record.default_owner(),
                        help=f"the session (default: {device_record.OWNER}, else the agent session)")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="every member and template, its kind, its emulator and its holder")
    take = actions.add_parser("take", help="reserve, reset and boot a member; prints its AVD and serial as JSON")
    take.add_argument("--image", default=IMAGE, help=f"the system image package (default {IMAGE})")
    take.add_argument("--device", default=DEVICE, help=f"the hardware profile, as avdmanager names it (default {DEVICE})")
    take.add_argument("--purpose", required=True)
    take.add_argument("--keep-state", action="store_true", help="boot the member as the last holder left it")
    take.add_argument("--boot-timeout", type=float, default=BOOT_TIMEOUT)
    take.add_argument("--window", action="store_true", help="show the emulator's window")
    template = actions.add_parser("template", help="make and warm the kind's template, if it has none")
    template.add_argument("--image", default=IMAGE)
    template.add_argument("--device", default=DEVICE)
    extend = actions.add_parser("extend", help="move a held member's expected release to a time from now")
    extend_target = extend.add_mutually_exclusive_group(required=True)
    extend_target.add_argument("--avd", help="the member's AVD name")
    extend_target.add_argument("--serial", help="its emulator's adb serial")
    extend.add_argument("--hold", type=float, default=TAKE_HOLD.total_seconds() / 60, metavar="MINUTES",
                        help="how long from now to expect the release (default %(default)g)")
    release = actions.add_parser("release", help="stop a member's emulator and release it")
    target = release.add_mutually_exclusive_group(required=True)
    target.add_argument("--avd", help="the member's AVD name")
    target.add_argument("--serial", help="its emulator's adb serial")
    release.add_argument("--outcome", required=True)
    mine = actions.add_parser("release-mine", help="stop and release every member the owner holds")
    mine.add_argument("--outcome", default="Released at the session's end")
    reap = actions.add_parser("reap", help="stop and release abandoned pool members on this Mac, and delete unused "
                              "ones when emulatorRetention.deleteUnused is on")
    reap.add_argument("--dry-run", action="store_true", help="report eligible members, and what the retention policy "
                      "would delete, without stopping, releasing or deleting them")
    reap.add_argument("--farm", action="store_true", help="include active farm Macs in a dry run")
    prune = actions.add_parser("prune", help="check one idle pool member without removing it")
    prune.add_argument("--avd", required=True, help="the exact member's AVD name")
    prune.add_argument("--dry-run", action="store_true", required=True, help="report only, without deleting any files")
    args = parser.parse_args(argv)
    if args.action == "reap" and args.farm and not args.dry_run:
        reap.error("--farm requires --dry-run")
    try:
        root = Path.cwd() if configured(Path.cwd()) else project or Path.cwd()
        pool = Pool(args.pool, args.owner, retention=configured_retention(root))
        if args.action == "list":
            for line in pool.status(): print(line)
        elif args.action == "template":
            print(pool.template(args.image, args.device, purpose="qk android emulator-pool template"))
        elif args.action == "take":
            lease = pool.take(args.image, args.device, purpose=args.purpose, keep_state=args.keep_state,
                              boot_timeout=args.boot_timeout, window=args.window)
            entry = pool.record.entry(lease.key) or {}
            pool.log_hold("take", lease.key, entry, after=entry.get("expectedReleaseBy"), expectedReleaseBefore=None,
                          udid=f"avd:{lease.key}")
            print(json.dumps({"avd": lease.key, "serial": lease.serial, "port": lease.port}))
        elif args.action == "extend":
            print(pool.extend(args.avd, args.serial, timedelta(minutes=args.hold)))
        elif args.action == "release":
            lease = pool.held(key=args.avd, serial=args.serial)
            entry = pool.record.entry(lease.key) or {}
            if not pool.release(lease, outcome=args.outcome): return 1
            pool.log_hold("release", lease.key, entry, after=None, ended=args.outcome, form="avd",
                          udid=f"avd:{lease.key}")
            return 0
        elif args.action == "release-mine":
            before = {name: entry for name, entry in pool.record.load()["devices"].items()}
            results = pool.release_mine(args.outcome)
            for key, released in results:
                if released:
                    pool.log_hold("release", key, before.get(key) or {}, after=None, ended=args.outcome, form="mine",
                                  udid=f"avd:{key}")
            for key, released in results: print(f"{key}: {'released' if released else 'kept for recovery'}")
            return 0 if all(released for _key, released in results) else 1
        elif args.action == "reap":
            if args.farm:
                from . import reap_report
                return reap_report.print_farm(pool)
            results = pool.reap(dry_run=args.dry_run)
            for line, _failed in results: print(line)
            if not results: print(f"{pool.name}: no recorded pool members to reap")
            return 1 if any(failed for _line, failed in results) else 0
        elif args.action == "prune":
            print(f"{args.avd}: {pool.prune_check(args.avd)}")
        return 0
    except (OSError, ValueError, RuntimeError, TimeoutError, sdk.Missing) as error:
        print(f"emulator-pool: {error}", file=sys.stderr)
        return 2
