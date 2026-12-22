"""The panels' readings of the Macs, the devices and doctor, and the queue view judged from them.

A panel is given a source and asks it: fleet() for the Macs' and devices' reading, findings(repository) for doctor's,
and unasked, whether the source reads nothing itself (views.queue). A source has nothing else a panel may use.

    LIVE    this process's own, which every panel of the server shares: it alone keeps the cache, its locks and the
            threads that refresh it, so that one reading serves them all
    Saved   what Queuekeeper keeps (views.kept), for one answer of `qk dashboard now` or a conversation pane: it
            starts no reading and shares nothing with LIVE"""
import threading
import time
from typing import NamedTuple

from queuekeeper import views

FRESH = 10.0  # seconds the Macs' reading serves before another is started
DOCTORED = 60.0  # seconds doctor's findings serve the verdict before they are read again, in a thread of their own


class Fleet(NamedTuple):
    """The Macs and devices as last read, all of one moment."""
    reading: dict | None  # the macs view (views.macs), None before the first
    at: float  # when it was last tried, 0 before the first
    error: str | None  # why the last try failed
    detail: dict  # each Mac's condition, by role
    devices: dict | None  # the devices view (views.devices)


def read_macs():
    """The macs view (queuekeeper.views.macs), which `qk view macs --json` prints: each Mac's admission reading and
    condition, with how the core judges it."""
    return views.macs()


def read_devices():
    """The devices view (queuekeeper.views.devices), which `qk view devices --json` prints."""
    return views.devices()


def aged(reading, *, lost=False):
    """reading with last-known guests shown as current only while they are (views.age_environment_hosts)."""
    return {**reading, "hosts": views.age_environment_hosts(reading.get("hosts", []), lost=lost)} if reading else reading


class Live:
    """Reading another Mac takes a second or more over SSH for each question, so the readings are made in threads of
    their own and kept: a request is answered at once with the last ones, and ones older than FRESH (doctor's,
    DOCTORED) seconds start others. Readings are made only while they are asked for."""
    unasked = False

    def __init__(self):
        self._lock = threading.Lock()
        self._state = {"reading": None, "detail": {}, "devices": None, "at": 0.0, "busy": False, "error": None}
        self._doctor_lock = threading.Lock()
        self._doctor = {}

    def refresh(self):
        with self._lock: last = self._state["detail"]
        # The fleet view reads the Macs and the devices, lets the last conditions stand when they cannot be read again,
        # and keeps them for every process, so that `qk dashboard now` has them while this server reads them.
        found = views.fleet(last, read_macs, read_devices)
        macs, devices = found["macs"], found["devices"]
        reading, error, detail = (macs if macs["read"] else None), macs["error"], macs["conditions"]
        with self._lock:
            self._state["devices"] = devices
            if reading is not None: self._state["reading"] = reading
            if detail is not None: self._state["detail"] = detail
            self._state.update(at=time.time(), busy=False, error=error)

    def fleet(self):
        """The last Fleet, starting a new reading in the background when it is old."""
        with self._lock:
            state = self._state
            if not state["busy"] and time.time() - state["at"] > FRESH:
                state["busy"] = True
                threading.Thread(target=self.refresh, daemon=True).start()
            return Fleet(aged(state["reading"], lost=bool(state["error"])), state["at"], state["error"],
                         dict(state["detail"] or {}), state["devices"])

    def findings(self, repository):
        """doctor's findings for repository's queue (views.doctor), as last read; None before the first reading.
        Reading them reads git and the gate logs, so it runs in a thread, at most every DOCTORED seconds."""
        def read():
            found = views.doctor(repository.root)
            with self._doctor_lock: self._doctor[repository.root] = {"findings": found, "at": time.time(), "busy": False}
        with self._doctor_lock:
            kept = self._doctor.setdefault(repository.root, {"findings": None, "at": 0.0, "busy": False})
            if not kept["busy"] and time.time() - kept["at"] > DOCTORED:
                kept["busy"] = True
                threading.Thread(target=read, daemon=True).start()
            return kept["findings"]


class Saved:
    """The readings Queuekeeper keeps, as views.kept gave them (found). Before any is kept, an idle queue's health is
    not left unknown for that (health.assess's unasked)."""
    unasked = True

    def __init__(self, found):
        fleet = found["fleet"] or {}
        self._fleet = Fleet({"hosts": fleet.get("environmentHosts") or []}, fleet.get("at") or 0.0, None,
                            fleet.get("detail") or {}, fleet.get("devices"))
        self._doctor = dict(found["doctor"])

    def fleet(self):
        return self._fleet._replace(reading=aged(self._fleet.reading), detail=dict(self._fleet.detail))

    def findings(self, repository):
        return self._doctor.get(str(repository.root))


LIVE = Live()


def view(repository, source):
    """repository's queue view (views.queue): its snapshot with the core's judgments of it, its health judged from
    source's readings of the Macs and devices and doctor's findings: the same verdict as `qk queue health`, without
    asking a Mac."""
    fleet = source.fleet()
    kept = {"at": fleet.at, "detail": fleet.detail, "devices": fleet.devices,
            "environmentHosts": (fleet.reading or {}).get("hosts") or []}
    return views.queue(repository.root, state=repository.snapshot(), journal=repository.events(), fleet=kept,
                       findings=source.findings(repository), unasked=source.unasked, kept=False)
