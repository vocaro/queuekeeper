"""VoiceOver state belongs to the current foreground lease, never to a waiting run.

``preserved(owner)`` leaves the initial state in place and restores it on exit. A passive
test opts into ``preserved(owner, target=False)`` to run quietly. A speech driver can enable
VoiceOver inside either context; its inner restoration finishes before the outer lease ends.
No preference is written: a checked Command-F5 is sent only when a known state differs.

Every bound is stretched by the host's load (#137): on another Mac at a load average near 200 a fixed
5 s Command-F5 timed out, and the late key left VoiceOver on. A modest load beside a saturated CPU
is doubted and stretches by the limit (vocaro/queuekeeper#43). A transition that fails inside a
preserved() scope is not yet uncertainty: the scope restores the original state, watches it stay
there for a stretched settle window, and only an unverified restoration retains the lease.
"""
import contextlib
import contextvars
import json
import os
import subprocess
import time

from .. import devices
from queuekeeper import offload_host
from queuekeeper_mac_desktop import reservations
from queuekeeper import waiting
from . import guard

WAIT = 5
POLL = 0.1
QUIT_WAIT = 20  # Existing Mac speech-runner contract: a quitting VoiceOver ignores Command-F5.
# After a transition that failed or timed out, how long restoration watches the original state stay put, so that
# a key System Events delivers late is seen and undone under the same lease. Stretched by load like every bound.
SETTLE = 5
# How many times restoration sets the original state again when it did not hold.
RESTORE_ATTEMPTS = 3
# The most any bound stretches: 24 times, 120 s for a 5 s bound, at a load of 24 per core or more.
STRETCH_LIMIT = 24
# Each verified transition's seconds, from the key's return to the state read, kept beside the device record, one
# JSON line each: the verification waits MEASURED_MARGIN times the slowest of the last MEASURED_KEPT to the same state
# when that is longer than its stretched WAIT, never more than WAIT stretched to the limit (vocaro/queuekeeper#496).
MEASURED = "voiceover-transitions.jsonl"
MEASURED_KEPT = 50
MEASURED_MARGIN = 3
VOICEOVER = "/System/Library/CoreServices/VoiceOver.app/Contents/MacOS/VoiceOver"
_CURRENT = contextvars.ContextVar("voiceover_lease", default=None)
_STAGE_PATH = contextvars.ContextVar("voiceover_stage_path", default=None)
READ = """ObjC.import('AppKit');
var enabled = $.NSWorkspace.sharedWorkspace.isVoiceOverEnabled;
if (typeof enabled !== 'boolean') { throw new Error('VoiceOver state is not a boolean'); }
JSON.stringify(enabled);"""


class UnknownState(RuntimeError):
    """Neither on nor off is established; no toggle may be inferred from it."""


class NotReady(UnknownState):
    """VoiceOver is off, but its previous process has not finished quitting; no enable key is safe."""


class TransitionFailed(RuntimeError):
    """A state change was attempted but not verified. restored is True when the enclosing preserved() scope then
    verified the original state under the same lease, which then releases; otherwise the lease remains uncertain."""
    restored = False


def stretch_reading():
    """The reading this module's bounds stretch by now, as waiting.stretch_reading gives it, its factor at most
    STRETCH_LIMIT and the limit itself when the load cannot be read or reads alongside a saturated
    CPU: on 2026-11-12 worker's load read 10 or less on 10 cores, with the CPU 100% busy and the loads around
    it 490 to 630, and a 5 s Command-F5 bound ended KEY_LATE (vocaro/queuekeeper#43)."""
    reading = waiting.stretch_reading(foreground=True)
    factor = STRETCH_LIMIT if reading["load"] is None else min(STRETCH_LIMIT, reading["factor"])
    return {**reading, "factor": factor}


def stretched(seconds, reading=None):
    """seconds scaled by stretch_reading's factor, or by that of reading, a reading already taken: the recent peak load per core or CPU saturation, at most STRETCH_LIMIT times."""
    return seconds * (reading or stretch_reading())["factor"]


def _measured_path(lease):
    record = getattr(lease, "record", None)
    return record.path.with_name(MEASURED) if record is not None else None


def measured(path, desired):
    """The seconds of the last MEASURED_KEPT verified transitions to desired kept at path, oldest first."""
    try: lines = path.read_text().splitlines() if path is not None else []
    except OSError: return []
    found = []
    for line in lines:
        try: item = json.loads(line)
        except ValueError: continue
        if isinstance(item, dict) and item.get("to") is desired and isinstance(item.get("seconds"), (int, float)):
            found.append(float(item["seconds"]))
    return found[-MEASURED_KEPT:]


def _keep_measurement(path, desired, seconds, reading, *, bound, restoring):
    """Add one verified transition to path, keeping the file to a few times MEASURED_KEPT lines. A measurement that
    cannot be kept is lost, never a failure of the transition."""
    if path is None: return
    line = json.dumps({"at": reservations.now(), "to": desired, "seconds": round(seconds, 3),
                       "factor": round(reading["factor"], 3), "load": reading.get("load"), "reading": reading, "bound": bound, "restoring": restoring})
    try:
        with open(path, "a") as stream: stream.write(line + "\n")
        lines = path.read_text().splitlines()
        if len(lines) > 4 * MEASURED_KEPT:
            staged = path.with_name(path.name + f".{os.getpid()}")
            staged.write_text("\n".join(lines[-2 * MEASURED_KEPT:]) + "\n")
            os.replace(staged, path)
    except OSError:
        pass



def _stage_path(lease):
    path = _measured_path(lease)
    return path.with_name("voiceover-stages.jsonl") if path is not None else None


def _stage_bound(stage, reading, path):
    """Use up to three times the slowest recent successful command on this Mac."""
    bound = stretched(WAIT, reading)
    try:
        lines = path.read_text().splitlines() if path is not None else []
    except OSError:
        lines = []
    seconds = []
    for line in lines:
        try: item = json.loads(line)
        except ValueError: continue
        if (isinstance(item, dict) and item.get("stage") == stage and item.get("ok") is True
                and isinstance(item.get("seconds"), (int, float))):
            seconds.append(item["seconds"])
    return min(WAIT * STRETCH_LIMIT, max(bound, MEASURED_MARGIN * max(seconds[-MEASURED_KEPT:], default=0)))


def _keep_stage(path, stage, began, reading, bound, ok):
    if path is None: return
    item = {"at": reservations.now(), "stage": stage, "seconds": round(time.monotonic() - began, 3),
            "bound": bound, "reading": reading, "ok": ok}
    try:
        with path.open("a") as stream: stream.write(json.dumps(item) + "\n")
        lines = path.read_text().splitlines()
        if len(lines) > 20 * MEASURED_KEPT:
            staged = path.with_name(path.name + f".{os.getpid()}")
            staged.write_text("\n".join(lines[-10 * MEASURED_KEPT:]) + "\n")
            os.replace(staged, path)
    except OSError:
        pass


class _Deadline:
    """A stage never loses time already granted, and never exceeds its wall-clock ceiling."""
    def __init__(self, seconds, reading, bound=None):
        self.began = time.monotonic()
        self.seconds = seconds
        self.reading = reading
        self.bound = max(stretched(seconds, reading), bound or 0)

    def remaining(self):
        reading = stretch_reading()
        bound = stretched(self.seconds, reading)
        if bound > self.bound:
            self.bound, self.reading = bound, reading
        return self.began + self.bound - time.monotonic()


def _run(command, *, stage, timeout=None, check=False, reading=None):
    """Communicate with one child, resampling its hang guard between short waits.

    An explicit timeout belongs to an enclosing deadline. Never retry a command (especially a key).
    """
    path = _STAGE_PATH.get()
    reading = reading or stretch_reading()
    began = time.monotonic()
    deadline = _Deadline(WAIT, reading, _stage_bound(stage, reading, path)) if timeout is None else None
    bound = deadline.bound if deadline else timeout
    ok = False
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                while True:
                    remaining = deadline.remaining() if deadline else began + timeout - time.monotonic()
                    try:
                        output, errors = process.communicate(timeout=max(0, min(0.25, remaining)))
                        break
                    except subprocess.TimeoutExpired:
                        if remaining <= 0:
                            error = subprocess.TimeoutExpired(command, deadline.bound if deadline else timeout)
                            error.reading = deadline.reading if deadline else reading
                            raise error
            except BaseException:
                process.kill()
                process.wait()
                raise
            result = subprocess.CompletedProcess(command, process.returncode, output, errors)
            if check: result.check_returncode()
            ok = result.returncode == 0 or (stage == "pgrep" and result.returncode == 1 and not output.strip() and not errors)
            return result
    finally:
        _keep_stage(path, stage, began, deadline.reading if deadline else reading,
                    deadline.bound if deadline else bound, ok)

def verification_bound(desired, reading, path=None):
    """(seconds, words): how long a transition to desired is watched for after its key, the larger of WAIT stretched
    by reading and MEASURED_MARGIN times the slowest measured transition to desired on this Mac, at most WAIT stretched
    to the limit; and what the bound was, for a failure to say. On worker on 2026-12-10 a restoration to off
    under a load of 19 to 35 was given 9.6 s from one load reading and the lease was left uncertain (#496)."""
    stretched_wait = stretched(WAIT, reading)
    words = waiting.stretch_words(reading)
    found = measured(path, desired)
    if found:
        slowest = max(found)
        words += (f"; {MEASURED_MARGIN} times the slowest of {len(found)} measured transitions to "
                  f"{'on' if desired else 'off'} here, {slowest:g}s, is {MEASURED_MARGIN * slowest:g}s")
        return min(max(stretched_wait, MEASURED_MARGIN * slowest), WAIT * STRETCH_LIMIT), words
    return stretched_wait, words


def _public(timeout=None):
    """Public NSWorkspace.isVoiceOverEnabled, with exact boolean output and a bounded query."""
    try:
        result = _run(["osascript", "-l", "JavaScript", "-e", READ], stage="public state", timeout=timeout)
        if result.returncode: raise UnknownState("Public VoiceOver state query failed")
        value = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise UnknownState(f"Cannot read VoiceOver state: {error}") from error
    if type(value) is not bool: raise UnknownState("Public VoiceOver state query did not return a boolean")
    return value


def _process(query):
    """Whether this user's exact system VoiceOver executable runs: True, False when pgrep finds none, None when
    every process it found ended before ps read it (a fresh pgrep decides). UnknownState otherwise."""
    found = query(["pgrep", "-u", str(os.getuid()), "-x", "VoiceOver"])
    if found.returncode == 1 and found.stdout == "": return False
    pids = found.stdout.split()
    if found.returncode != 0 or not pids or any(not pid.isdigit() or int(pid) <= 0 for pid in pids):
        raise UnknownState("VoiceOver process query is unknown")
    running = None
    for pid in pids:
        process = query(["ps", "-p", pid, "-o", "comm="])
        if process.returncode == 1 and process.stdout == "":
            continue
        if process.returncode != 0 or process.stdout.strip() != VOICEOVER:
            raise UnknownState("VoiceOver process query found an unrecognized process")
        running = True
    return running


def _bounded(command):
    try:
        result = _run(command, stage=command[0])
    except (OSError, subprocess.SubprocessError) as error:
        raise UnknownState(f"VoiceOver process could not be read: {error}") from error
    if result.stderr: raise UnknownState("VoiceOver process query reported an error")
    return result


def _read(public=None, running=None, *, wait=None, poll=POLL):
    """The public getter's on/off, except that on needs VoiceOver's process too.

    isVoiceOverEnabled follows com.apple.universalaccess voiceOverOnOffKey, which quitting VoiceOver through
    AppleScript leaves at 1 (#137): the next run then took a VoiceOver that was not running as on and sent no
    Command-F5. An on that no VoiceOver process confirms within a stretched WAIT, which allows a process that is
    still starting, is that stale key, and reads off: nothing that is not running can speak. An off is the getter's alone; a
    process still quitting is the enable-readiness check's concern."""
    public = public or _public
    running = running or (lambda: _process(_bounded))
    if not public(): return False
    deadline = _Deadline(WAIT, stretch_reading()) if wait is None else None
    end = time.monotonic() + (wait or 0)
    while True:
        if running(): return True
        if (deadline.remaining() if deadline else end - time.monotonic()) <= 0: return False
        time.sleep(poll)


def _toggle():
    # Stretched: on a loaded Mac a fixed 5 s timed out and System Events delivered the key later (#137).
    reading = stretch_reading()
    try:
        _run(["osascript", "-e", 'tell application "System Events" to key code 96 using {command down}'],
             stage="Command-F5", check=True, reading=reading)
    except subprocess.TimeoutExpired as error:
        decisive = getattr(error, "reading", reading)
        words = waiting.stretch_words(decisive)
        if error.timeout > stretched(WAIT, decisive):
            words += "; increased by prior successful key durations"
        raise UnknownState(f"Command-F5 exceeded its {error.timeout:g}s bound ({words})") from error


class _Lease:
    def __init__(self, owner, record):
        self.owner = owner
        self.record = record or reservations.Record()
        entry = reservations.require_foreground(owner, self.record)
        self.identity = self._identity(entry)
        self.uncertainty_revision = None
        # One list per open preserved() scope, innermost last: its transitions that failed, which it restores.
        self.scopes = []

    @classmethod
    def adopting(cls, owner, record, entry):
        """A lease for entry's exact identity that adopts the uncertainty at entry's revision as its own, so that
        it may restore over it and nothing else: any later write to the entry ends that permission."""
        lease = cls.__new__(cls)
        lease.owner, lease.record = owner, record
        lease.identity = cls._identity(entry)
        lease.uncertainty_revision = entry["revision"]
        lease.scopes = []
        return lease

    @staticmethod
    def _identity(entry):
        return reservations.identity(entry)

    def check(self, *, restoring=False):
        if restoring:
            entry = self.record.entry(reservations.FOREGROUND)
            own_failure = entry is not None and self.uncertainty_revision is not None \
                and entry.get("revision") == self.uncertainty_revision \
                and entry.get("state") != "restoration-unverified" \
                and (not entry.get("activeRun") or offload_host.same_start(
                     entry.get("hostProcessStart"),
                     reservations.process_start(entry.get("hostProcessIdentifier"))) is not False)
            if entry is None or entry.get("ownerChatID") != self.owner \
                    or (reservations.condition(entry) not in ("held", "active") and not own_failure):
                raise reservations.Refused("The original foreground lease no longer permits VoiceOver restoration")
        else:
            entry = reservations.require_foreground(self.owner, self.record)
        identity = self._identity(entry)
        if identity != self.identity:
            raise reservations.Refused("The foreground lease changed before VoiceOver state access")
        return entry

    def adopt_restoration(self):
        """Adopt, for this lease's own restoration, the uncertainty a session of the same live run left when it could
        not verify its own VoiceOver restoration, and nothing else (devices.unrecoverable_restoration): the entry's
        revision, or None. On worker on 2026-12-10 the run's guard met that marker, refused to restore over it
        and left the lease uncertain with VoiceOver on, though its run was alive and held the lease (#496)."""
        if self.uncertainty_revision is not None: return None
        try: entry = self.record.entry(reservations.FOREGROUND)
        except (reservations.Refused, OSError): return None
        if entry is None or entry.get("ownerChatID") != self.owner or self._identity(entry) != self.identity:
            return None
        if devices.unrecoverable_restoration(entry) is not None: return None
        self.uncertainty_revision = entry["revision"]
        return entry["revision"]

    def uncertain(self, reason):
        # Never write into a subsequent holder's entry, even if a PID/owner string is reused.
        try:
            entry = self.record.entry(reservations.FOREGROUND)
            if entry is None or entry.get("ownerChatID") != self.owner or entry.get("state") == "released": return
            if self._identity(entry) != self.identity: return
            # Only this instance's own uncertainty may permit a restoration retry. Never
            # adopt a marker written by another state scope or any unrelated run failure.
            if reservations.condition(entry) == "uncertain" and entry["revision"] != self.uncertainty_revision: return
            # The marker names the revision it writes, so that recover_restoration can tell that nothing was
            # written to the entry after it.
            changed = self.record.update(reservations.FOREGROUND, owner=self.owner, revision=entry["revision"],
                                         uncertain=True, voiceOverRestoration={"verified": False, "reason": reason,
                                                                               "revision": entry["revision"] + 1})
            self.uncertainty_revision = changed["revision"]
        except (reservations.Refused, OSError, TimeoutError):
            # The enclosing foreground scope also retains an active/orphan entry if its
            # record could not accept the uncertainty marker. Never mask the state failure.
            return


def _lease(owner, record):
    owner = owner or os.environ.get(reservations.OWNER)
    record = record or reservations.Record()
    current = _CURRENT.get()
    if current is not None and current.owner == owner and current.record.path.resolve() == record.path.resolve():
        # Share restoration provenance only within this process/context's active scope.
        # A replaced reservation or uncertain entry still refuses all new work.
        current.check()
        return current
    return _Lease(owner, record)


def _known(lease, reader, *, restoring=False):
    lease.check(restoring=restoring)
    token = _STAGE_PATH.set(_stage_path(lease))
    try: value = reader()
    finally: _STAGE_PATH.reset(token)
    if type(value) is not bool:
        raise UnknownState("VoiceOver state is not a known boolean")
    lease.check(restoring=restoring)
    return value


def _ready_to_enable(lease, *, restoring=False, timeout=None):
    """Process absence is readiness to enable, never an inference of VoiceOver's on/off state.

    The public getter remains the state authority. Check only this user's exact system
    VoiceOver executable, and recheck the lease around every bounded lifecycle query.
    """
    deadline = time.monotonic() + (stretched(WAIT) if timeout is None else timeout)
    def query(command):
        lease.check(restoring=restoring)
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise NotReady("VoiceOver enable-readiness query exceeded its bound")
        try:
            token = _STAGE_PATH.set(_stage_path(lease))
            try: result = _run(command, stage=command[0], timeout=remaining)
            finally: _STAGE_PATH.reset(token)
        except (OSError, subprocess.SubprocessError) as error:
            lease.check(restoring=restoring)
            raise UnknownState(f"VoiceOver enable readiness could not be read: {error}") from error
        lease.check(restoring=restoring)
        if result.stderr: raise UnknownState("VoiceOver enable-readiness query reported an error")
        return result
    # A process that ended after pgrep (None) is not readiness: a fresh pgrep, in the next poll, proves absence.
    return _process(query) is False


def _wait_to_enable(lease, ready, *, restoring=False, wait=None, poll=POLL):
    adaptive = _Deadline(QUIT_WAIT, stretch_reading()) if wait is None else None
    wait = adaptive.bound if adaptive else wait
    deadline = time.monotonic() + wait
    while True:
        lease.check(restoring=restoring)
        remaining = adaptive.remaining() if adaptive else deadline - time.monotonic()
        if adaptive: wait = adaptive.bound
        if remaining <= 0:
            raise NotReady(f"VoiceOver is off but has not finished quitting within {wait:g}s; no enable key sent")
        value = ready(lease, restoring=restoring, timeout=min(stretched(WAIT), remaining))
        lease.check(restoring=restoring)
        if type(value) is not bool: raise UnknownState("VoiceOver enable readiness is not a known boolean")
        if value: return
        time.sleep(min(poll, max(0, adaptive.remaining() if adaptive else deadline - time.monotonic())))


def read(owner=None, *, record=None):
    """Known on/off under this owner's exact foreground lease; nothing is changed."""
    return _known(_lease(owner, record), _read)


def _set(lease, desired, reader, toggle, *, restoring=False, wait=None, poll=POLL, ready=None, ready_wait=None):
    """Reach desired with one checked Command-F5. A failure inside a preserved() scope, or while restoring,
    is the scope's to restore; only one with no scope to restore it marks the lease uncertain at once."""
    if type(desired) is not bool: raise ValueError("VoiceOver target must be on or off")
    if _known(lease, reader, restoring=restoring) == desired: return
    if desired:
        _wait_to_enable(lease, ready or _ready_to_enable, restoring=restoring, wait=ready_wait, poll=poll)
        # The state can change while the previous process quits. Never toggle an already-on state.
        if _known(lease, reader, restoring=restoring): return
    lease.check(restoring=restoring)
    try:
        token = _STAGE_PATH.set(_stage_path(lease))
        try: toggle()
        finally: _STAGE_PATH.reset(token)
        # A slow key command can outlast the conditions it started under. Sample at verification's start.
        reading, bound, path = (stretch_reading(), None, _measured_path(lease)) if wait is None else (None, None, None)
        if reading is not None: wait, bound = verification_bound(desired, reading, path)
        began = time.monotonic()
        deadline = _Deadline(WAIT, reading, wait) if reading is not None else None
        while True:
            try:
                if _known(lease, reader, restoring=restoring) == desired:
                    if deadline is not None:
                        _keep_measurement(path, desired, time.monotonic() - began, deadline.reading,
                                          bound=deadline.bound, restoring=restoring)
                    return
            except UnknownState:
                # A temporary query failure while the known transition settles is bounded.
                pass
            if (deadline.remaining() if deadline else began + wait - time.monotonic()) <= 0:
                if deadline and deadline.bound > wait:
                    wait = deadline.bound
                    bound = waiting.stretch_words(deadline.reading)
                evidence = f" ({bound})" if bound is not None else ""
                raise UnknownState(f"VoiceOver did not reach {'on' if desired else 'off'} within {wait:g}s{evidence}")
            time.sleep(poll)
    except Exception as error:
        said = str(error)
        reason = f"VoiceOver transition to {'on' if desired else 'off'} was not verified: {said}"
        if restoring or lease.scopes:
            if not restoring: lease.scopes[-1].append(reason)
            raise TransitionFailed(f"VoiceOver transition was not verified; the original state is restored under "
                                   f"the same lease: {said}") from error
        lease.uncertain(reason)
        raise TransitionFailed(f"VoiceOver transition was not verified; foreground lease retained: {said}") from error


def _steady(lease, desired, reader, *, wait=None, poll=POLL):
    """Whether desired holds through the settling window: a key that arrives late shows here."""
    reading = stretch_reading()
    deadline = _Deadline(SETTLE, reading) if wait is None else None
    began = time.monotonic()
    ok = False
    try:
        while True:
            if _known(lease, reader, restoring=True) != desired: return False
            remaining = deadline.remaining() if deadline else began + wait - time.monotonic()
            if remaining <= 0:
                ok = True
                return True
            time.sleep(min(poll, remaining))
    finally:
        _keep_stage(_stage_path(lease), "restoration settle", began, deadline.reading if deadline else reading,
                    deadline.bound if deadline else wait, ok)


def _restore(lease, original, reader, toggle, *, settle, attempts=None):
    """Set original again and, after any failed or ambiguous transition, see it hold for a stretched SETTLE.

    A lease that no longer permits restoration refuses at once; other failures try again, at most
    RESTORE_ATTEMPTS times in all, and the last is raised."""
    error = None
    for _ in range(RESTORE_ATTEMPTS if attempts is None else attempts):
        try:
            _set(lease, original, reader, toggle, restoring=True)
            if not settle or _steady(lease, original, reader): return
            error = UnknownState(f"VoiceOver left its original {'on' if original else 'off'} after restoration")
        except (TransitionFailed, UnknownState) as failure:
            # A restoration key that failed may also arrive late: watch the next attempt settle.
            error, settle = failure, True
    raise error


def set_enabled(desired, owner=None, *, record=None):
    """Choose a known state inside this process's preserved() scope for failure restoration.
    The outer queuekeeper process is a separate guard; it does not share a child driver's context.
    """
    _set(_lease(owner, record), desired, _read, _toggle)


def recover_restoration(owner=None, *, record=None, by=None, read_state=None, toggle=None):
    """Set VoiceOver back to the original the run's foreground guard recorded, over the uncertainty a session's own
    unverified restoration left, so that the run's next session can start (owner's decision, 2026-11-12,
    historical issue 416). Returns that original, True for on.

    Only the run that holds the lease may, and only once: it refuses with devices.Refused, changing nothing, unless
    owner holds mac-foreground and devices.unrecoverable_restoration finds nothing against it, which needs the run's
    host process alive, the same lease identity, the original recorded under that lease, and no uncertainty but the
    restoration's. It then restores the original as preserved() does after a failed transition, rechecking the lease
    before every query and key and watching the state hold for a stretched SETTLE, and on success clears the
    uncertainty, recording who recovered it and when. A restoration it cannot verify raises TransitionFailed and
    leaves the entry uncertain, recording the failed attempt, which ends this permission: attended recovery follows.
    """
    owner = owner or os.environ.get(devices.OWNER)
    record = record or devices.Record()
    by = by or f"{owner} through process {os.getpid()}"
    if not owner:
        raise devices.Refused(f"name the session whose {devices.FOREGROUND} reservation covers this work "
                              f"(--owner or {devices.OWNER})")
    entry = record.entry(devices.FOREGROUND)
    if entry is None or entry.get("ownerChatID") != owner or entry.get("state") == "released":
        raise devices.Refused(f"{devices.FOREGROUND} is not held by {owner}; VoiceOver was not changed")
    problem = devices.unrecoverable_restoration(entry)
    if problem:
        raise devices.Refused(f"{devices.FOREGROUND} cannot be recovered by its run: {problem}. It needs attended "
                              f"recovery; VoiceOver was not changed")
    original = entry["voiceOverOriginal"]["enabled"]
    lease = _Lease.adopting(owner, record, entry)
    try:
        with guard.restoring_signals():
            _restore(lease, original, read_state or _read, toggle or _toggle, settle=True)
    except (TransitionFailed, UnknownState, devices.Refused) as error:
        try:
            current = record.entry(devices.FOREGROUND)
            if current is not None and current.get("revision") == entry["revision"]:
                record.update(devices.FOREGROUND, owner=owner, revision=entry["revision"], voiceOverRestoration={
                    **entry["voiceOverRestoration"], "recoveryFailed": {"by": by, "at": devices.now(),
                                                                       "reason": str(error)}})
        except (devices.Refused, OSError, TimeoutError):
            pass
        if isinstance(error, devices.Refused): raise
        raise TransitionFailed(f"VoiceOver's original {'on' if original else 'off'} was not restored and verified; "
                               f"the foreground stays uncertain for attended recovery: {error}") from error
    devices.restoration_recovered(record, devices.FOREGROUND, owner=owner, revision=entry["revision"], by=by)
    return original


def abandoned_problem(entry):
    """Why VoiceOver cannot be put back by itself for this mac-foreground entry, whose run's process is gone
    (queuekeeper_mac_desktop.foreground.recover), or None: the original was recorded under this very lease, and any
    uncertainty is a VoiceOver restoration a session or the run could not verify, with nothing else (#496)."""
    original = entry.get("voiceOverOriginal")
    if not isinstance(original, dict) or type(original.get("enabled")) is not bool:
        return "it records no original VoiceOver state, so what to put back is not known"
    if (original.get("reservedAt"), original.get("hostProcessIdentifier"), original.get("hostProcessStart")) != \
            reservations.identity(entry):
        return "its original VoiceOver state was recorded under another lease"
    if entry.get("uncertain"):
        marker = entry.get("voiceOverRestoration")
        if not isinstance(marker, dict) or marker.get("verified") is not False:
            return "its uncertainty is not an unverified VoiceOver restoration"
    return None


class _Claimed(_Lease):
    """The lease of a run whose process is gone, as its automatic recovery claimed it: every query and key first
    checks, by check, that the entry is still the one claimed."""

    def __init__(self, entry, record, check):
        self.owner, self.record, self._held = entry.get("ownerChatID"), record, check
        self.identity, self.uncertainty_revision, self.scopes = self._identity(entry), entry["revision"], []

    def check(self, *, restoring=False):
        entry = self._held()
        if self._identity(entry) != self.identity:
            raise reservations.Refused("The foreground lease changed before VoiceOver state access")
        return entry

    def adopt_restoration(self):
        return None

    def uncertain(self, reason):
        """The recovery records its own failure (Record.recovery_failed)."""


def recover_abandoned(entry, *, check, said, record=None, read_state=None, toggle=None):
    """Put VoiceOver back to the original entry's run recorded, the run's process being gone and its work proven
    stopped (queuekeeper_mac_desktop.foreground.recover, which registers this through the plugin's lane hooks): read
    it, set the original again as a run's guard does after a failed transition, watching it hold for a stretched
    SETTLE, at most RESTORE_ATTEMPTS times, each key's verification bounded by measured transitions
    (verification_bound). Returns what it read and did, as sentences for the recovery's record; raises when the
    original is not restored and verified."""
    record = record or reservations.Record()
    original = entry["voiceOverOriginal"]["enabled"]
    lease = _Claimed(entry, record, check)
    reader, toggle = read_state or _read, toggle or _toggle
    words = lambda value: "on" if value else "off"
    with guard.restoring_signals():
        found = _known(lease, reader, restoring=True)
        said(f"VoiceOver read {words(found)}; the run recorded {words(original)} at its start")
        _restore(lease, original, reader, toggle, settle=True)
    said(f"VoiceOver restored to original {words(original)}")
    return [f"VoiceOver read {words(found)} and the run recorded {words(original)} at its start"
            + ("" if found == original else f"; Command-F5 put it back to {words(original)}")
            + ", which then held through a stretched settle window"]


@contextlib.contextmanager
def preserved(owner=None, *, target=None, record=None, read_state=None, toggle=None, said=None, settle=None):
    """Capture after acquisition; optionally choose target; restore before lease release.

    target=None preserves existing clients' initial on/off behavior. target=False is the
    explicit quiet-test opt-in. Dependencies are injectable for offline contract tests.
    settle=None watches the restored state hold for a stretched SETTLE only after this scope's own failed
    transition; settle=True always does, as queuekeeper's guard around a child driver must: a child killed between its
    failed toggle and its own restoration tells the parent nothing, and its late key may still arrive.
    An initial read failure acted on nothing and may release cleanly. A failed transition,
    unreadable final state or lost ownership retains uncertainty for attended recovery.
    Existing queuekeeper/driver signal handlers keep ownership; otherwise stop_signals handles stops.
    """
    if target is not None and type(target) is not bool: raise ValueError("VoiceOver target must be on or off")
    lease = _lease(owner, record)
    reader, toggle = read_state or _read, toggle or _toggle
    said = said or (lambda text: None)
    # Nothing has been changed if this strict initial read fails.
    original = _known(lease, reader)
    token = _CURRENT.set(lease)
    failures, failure = [], None
    lease.scopes.append(failures)
    try:
        with guard.stop_signals(only_unhandled=True):
            try:
                said(f"VoiceOver original {'on' if original else 'off'}")
                if target is not None: _set(lease, target, reader, toggle)
                yield original
            except TransitionFailed as error:
                failure = error
                raise
            finally:
                # The body and its supervised children have ended. A first stop arriving during
                # bounded restoration is delivered only after the original state is verified.
                with guard.restoring_signals():
                    try:
                        # A session of this live run that could not verify its own restoration leaves it to this one.
                        adopted = lease.adopt_restoration()
                        if adopted is not None:
                            said(f"VoiceOver restoring over a session's unverified restoration at revision {adopted}")
                        _restore(lease, original, reader, toggle,
                                 settle=True if adopted is not None else bool(failures) if settle is None else settle)
                        if adopted is not None:
                            devices.restoration_recovered(lease.record, reservations.FOREGROUND, owner=lease.owner,
                                                          revision=adopted, by=f"{lease.owner}'s VoiceOver guard")
                            lease.uncertainty_revision = None
                        said(f"VoiceOver restored to original {'on' if original else 'off'}")
                    except BaseException as error:
                        lease.uncertain(f"VoiceOver original state restoration was not verified: {error}")
                        raise TransitionFailed(f"VoiceOver original state was not restored; foreground lease retained: {error}") from error
                # Verified under the same lease, and nothing marked it uncertain: the failed transition is the
                # run's failure, not the lease's, and the lease releases.
                if failure is not None and lease.uncertainty_revision is None: failure.restored = True
    finally:
        # By identity: an outer scope's list can be equal to this one.
        lease.scopes[:] = [scope for scope in lease.scopes if scope is not failures]
        _CURRENT.reset(token)
