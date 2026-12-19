"""The last readings of the Macs, the devices and each queue's doctor, kept on disk for every process to share.

Reading another Mac takes a second or more over SSH, and doctor a second or two for each repository, so a command
that must answer at once, such as `qk dashboard now`, cannot read them itself. Whoever reads them keeps them here
(store_fleet, store_doctor), and whoever needs them takes the last kept (ask), which starts a reading of its own in a
process apart when they are old: the next to ask has them. One reading runs at a time, under a lock, so that many
asking at once start no more than one. The dashboard's server keeps its own readings here too."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from . import farm, host_health, lane_wait, offload_host, plugins, remote, resources

# Seconds the Macs' and the devices' readings serve before they are read again: under health.STALE, after which a
# Mac's reading no longer says how it is now, by as long as reading them takes.
FRESH = 60.0
# Seconds a queue's doctor findings serve; they change as the queue does, more slowly than a Mac.
DOCTORED = 120.0
# The server writes doctor and inventory readings from separate threads sharing a staging path.
WRITING = threading.Lock()


def path():
    """The file they are kept in: in a HEAVY_SLOT_DIR namespace, as a test's, else in the account's durable state."""
    return offload_host.admission_directory() / "readings.json"


def kept():
    """What is kept: {"fleet": {"at", "detail", "devices"}, "doctor": {root: {"at", "findings"}}}, each part only once
    it has been read; {} when nothing is, or it cannot be read."""
    try: found = json.loads(path().read_text())
    except (OSError, ValueError): return {}
    return found if isinstance(found, dict) else {}


def write(change):
    """Apply change to what is kept and write it whole, so that a reader never sees half of it."""
    place = path()
    place.parent.mkdir(parents=True, exist_ok=True)
    with WRITING:
        found = kept()
        change(found)
        staged = place.with_name(f"{place.name}.{os.getpid()}.tmp")
        staged.write_text(json.dumps(found))
        os.replace(staged, place)


def store_fleet(detail, devices, at=None, environment_hosts=None):
    """Keep the Macs' readings, detail ({role: host_health.condition}, as read_detail gives them), and the devices'."""
    def store(found):
        previous = (found.get("fleet") or {}).get("environmentHosts")
        environments = previous if environment_hosts is None else environment_hosts
        found["fleet"] = {"at": time.time() if at is None else at, "detail": detail, "devices": devices,
                          **({"environmentHosts": environments} if environments else {})}
    write(store)


def store_doctor(root, findings, at=None):
    """Keep doctor's findings for the queue at root."""
    write(lambda found: found.setdefault("doctor", {}).__setitem__(str(root), {"at": time.time() if at is None else at, "findings": findings}))


def store_environments(hosts):
    """Keep an environment survey even if the other host conditions could not be read."""
    write(lambda found: found.setdefault("fleet", {"at": 0, "detail": None, "devices": None}).update(environmentHosts=hosts))


def read_detail():
    """{role: host_health.condition(...)} for this Mac, `here`, and each of the farm's Macs that take work now, by the
    role `qk admissions now` gives it (resources.farm_role). A Mac that cannot be asked has its reason as its error."""
    found = {"here": host_health.condition({**offload_host.pressure(), "health": offload_host.host_health()}, offload_host.screen())}
    macs = farm.active()
    for mac in macs:
        host, role = mac["ssh"], resources.farm_role(mac, len(macs))
        try: found[role] = host_health.condition(remote.reading_there(host, health=True)[0], remote.screen_there(host), host)
        except Exception as error:  # noqa: BLE001
            found[role] = {**host_health.condition({}, {}), "error": str(getattr(error, "problem", None) or error)}
    return found


def read_devices():
    """The devices view (views.devices): the active device provider's inventory with each device's standing, or an
    empty one without one. Kept as read, so that what the dashboard and the panes draw from a kept reading is the
    view's answer too."""
    from . import views
    return views.devices()


def for_health(fleet):
    """The Macs' kept readings as health.assess takes them, or None when none are kept."""
    detail = (fleet or {}).get("detail")
    if not detail: return None
    at = fleet.get("at")
    found = [{"name": lane_wait.HERE, "reading": detail.get("here"), "readAt": at}]
    macs = farm.active()
    for mac in macs:
        found.append({"name": lane_wait.farm_mac(mac["ssh"]), "reading": detail.get(resources.farm_role(mac, len(macs))), "readAt": at})
    return found


def stale(found, roots, now):
    """Whether what is kept is old enough to read again: the Macs' past FRESH, or any root's doctor past DOCTORED."""
    fleet, doctor = found.get("fleet") or {}, found.get("doctor") or {}
    return now - (fleet.get("at") or 0) > FRESH or any(now - ((doctor.get(str(root)) or {}).get("at") or 0) > DOCTORED for root in roots)


@contextlib.contextmanager
def lock():
    """Hold the lock that one reading runs under, yielding whether this process got it; it never waits."""
    place = path().with_name("readings.lock")
    place.parent.mkdir(parents=True, exist_ok=True)
    with open(place, "a") as held:
        try: fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try: yield True
        finally: fcntl.flock(held, fcntl.LOCK_UN)


def refresh(roots, now=None):
    """Read the Macs and the devices, then each root's doctor, keeping each as soon as it is read, unless another
    process is reading them already. Returns whether this one read them."""
    from . import merge_queue, views
    with lock() as got:
        if not got: return False
        found = kept()
        now = time.time() if now is None else now
        if now - ((found.get("fleet") or {}).get("at") or 0) > FRESH:
            try: detail = read_detail()
            except Exception: detail = None  # noqa: BLE001 - the Macs are then unknown, as unread
            try: devices = read_devices()
            except Exception as error: devices = {"error": str(error)}  # noqa: BLE001
            try: environments = views.environment_hosts(views.macs(read_conditions=lambda: detail))
            except Exception: environments = None  # noqa: BLE001 - retain the last observation
            store_fleet(detail, devices, environment_hosts=environments)
        for root in roots:
            if now - (((found.get("doctor") or {}).get(str(root)) or {}).get("at") or 0) <= DOCTORED: continue
            try: findings = merge_queue.diagnose(root)[0]
            except Exception: findings = None  # noqa: BLE001 - the verdict then goes without them
            store_doctor(root, findings)
        return True


def start(roots):
    """Start refresh(roots) in a process of its own, with the plugins of the first root's project loaded, so that
    the devices are read by the provider that project uses."""
    program = ("import sys; from queuekeeper import cli, readings; "
               "cli.load_plugins(['--project', sys.argv[1]]); readings.refresh(sys.argv[1:])")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, "-c", program, *map(str, roots)], cwd="/", env=environment,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def ask(roots, now=None, begin=None):
    """What is kept (kept), starting a reading in the background, by begin, when it is old for roots and no reading
    runs. The caller answers with what is kept; the next to ask has the new reading."""
    now = time.time() if now is None else now
    found = kept()
    if roots and stale(found, roots, now):
        with lock() as free:
            running = not free
        if not running: (begin or start)(list(roots))
    return found


def doctor_of(found, root):
    """root's kept doctor findings, or None when none are kept."""
    return ((found.get("doctor") or {}).get(str(root)) or {}).get("findings")

